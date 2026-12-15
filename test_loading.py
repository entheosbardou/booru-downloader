"""Isolated loading regressions: no production database, workers, or network.

Route handlers run through a tiny registrar with injected request/JSON boundaries;
this checks handler behavior, not Flask HTTP integration or MySQL query plans.
"""
import importlib.util
import io
import os
import sqlite3
import sys
import threading
import types
import unittest
from contextlib import closing, contextmanager, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from adapters import BooruSource
from download_check_queue import DownloadCheckQueue
from relational import Relational


def route_module(name):
    flask = types.ModuleType('flask')
    flask.jsonify = lambda *args, **kw: args[0] if args else kw
    flask.request = types.SimpleNamespace(args={},get_json=lambda: {})
    flask.abort = lambda status: (_ for _ in ()).throw(ValueError(str(status)))
    flask.Response = lambda body=None, **kw: types.SimpleNamespace(body=body,**kw)
    spec = importlib.util.spec_from_file_location('loading_test_'+name,Path(__file__).with_name(name+'.py'))
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules,{'flask':flask}):
        spec.loader.exec_module(module)
    return module


class Registrar:
    def __init__(self): self.routes={}; self.logger=Mock()
    def get(self,path): return self.register('GET',path)
    def post(self,path): return self.register('POST',path)
    def register(self,method,path):
        def decorator(fn): self.routes[method,path]=fn;return fn
        return decorator


class DownloadCheckQueueTests(unittest.TestCase):
    def test_reopens_queue_in_order_and_deduplicates_active_checks(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            checked = []

            def check(collection_id):
                checked.append(collection_id)
                running = worker.enqueue(collection_id)
                self.assertEqual(running['status'], 'running')
                if collection_id == 2:
                    return dict(error='Storage unavailable.')
                return dict(checked_files=1)

            original = DownloadCheckQueue(root, check, Mock())
            first = original.enqueue(2)
            original.enqueue(1)
            self.assertEqual(original.enqueue(2), first)
            # Simulate a shutdown after claiming the first entry.
            original._save(2, dict(first, status='running'))

            worker = DownloadCheckQueue(root, check, Mock())
            self.assertTrue(worker.run_next())
            self.assertEqual(worker.status(2), dict(status='failed', error='Storage unavailable.'))
            self.assertTrue(worker.run_next())
            self.assertEqual(worker.status(1), dict(status='done', checked_files=1))
            self.assertFalse(worker.run_next())
            self.assertEqual(checked, [2, 1])
            self.assertEqual(worker.enqueue(2)['status'], 'queued')


class SearchIsolationTests(unittest.TestCase):
    def test_bad_site_does_not_cancel_other_searches(self):
        from search_sites import prepare_sites
        def source(db,sid):
            if sid==2:raise ValueError('credentials unavailable')
            return BooruSource(dict(id=sid,name=str(sid),api='json',url='https://example.test'))
        clients,unavailable=prepare_sites(None,[1,2,3],source,tags='test')
        self.assertEqual(set(clients)-set(unavailable),{1,3})
        self.assertEqual(unavailable,{2:'credentials unavailable'})


class PixelHashTests(unittest.TestCase):
    def test_normalizes_upstream_original_hashes_across_adapters(self):
        danbooru = BooruSource(dict(api='danbooru', url='https://danbooru.donmai.us'))
        post = danbooru.normalize({'id': 1, 'md5': 'a' * 32, 'media_asset': {'pixel_hash': 'b' * 32}})
        self.assertEqual(post['remote_pixel_hash'], 'b' * 32)
        self.assertEqual(post['remote_pixel_hash_algorithm'], 'danbooru-pixel-hash')
        self.assertEqual(post['checksum'], 'a' * 32)

        generic = BooruSource(dict(api='json', url='https://fixture.test',
                                   mapping={'pixel_hash': 'image.digest', 'pixel_hash_algorithm': 'image.version'}))
        post = generic.normalize({'id': 2, 'image': {'digest': 'opaque-123', 'version': 'example-v3'}})
        self.assertEqual((post['remote_pixel_hash'], post['remote_pixel_hash_algorithm']), ('opaque-123', 'example-v3'))

        e621 = BooruSource(dict(api='e621', url='https://fixture.test'))
        post = e621.normalize({'id': 3, 'files': {'original': {'pixel_sha256': 'c' * 64}}})
        self.assertEqual((post['remote_pixel_hash'], post['remote_pixel_hash_algorithm']), ('c' * 64, 'sha256'))
        post = e621.normalize({'id': 4, 'file': {'pixel_hash': 'opaque-456'}})
        self.assertEqual(post['remote_pixel_hash'], 'opaque-456')
        self.assertNotIn('remote_pixel_hash_algorithm', post)

    def test_excludes_preview_and_invalid_hashes(self):
        source = BooruSource(dict(api='json', url='https://fixture.test'))
        post = source.normalize({'id': 5, 'remote_pixel_hash': 'x' * 257, 'phash': 'abcd',
                                 'files': {'preview': {'pixel_hash': 'preview-digest'}}})
        self.assertNotIn('remote_pixel_hash', post)


class FailureAttributionTests(unittest.TestCase):
    def test_summary_deduplicates_posts_and_preserves_source_categories(self):
        import re

        module = route_module('state_api')
        with closing(sqlite3.connect(':memory:')) as connection:
            connection.row_factory = sqlite3.Row
            connection.create_function('CHAR_LENGTH', 1, lambda value: len(value) if value is not None else None)
            connection.create_function('REGEXP_LIKE', 2, lambda value, pattern: (
                int(bool(re.search(pattern.replace('[[:space:]]', r'\s').replace('[^[:space:]]', r'\S'), value)))
                if value is not None else None
            ))
            connection.create_function('LOCATE', 2, lambda text, value: value.find(text) + 1 if value is not None else None)
            connection.executescript("""
                CREATE TABLE sources (id INTEGER, name TEXT);
                CREATE TABLE collection_sources (id INTEGER, source_id INTEGER, deleted_at TEXT);
                CREATE TABLE jobs (search_id INTEGER, download_post_id INTEGER, status TEXT);
                CREATE TABLE posts (id INTEGER, source_id INTEGER, source_text TEXT);
                CREATE TABLE post_source_links (post_id INTEGER, position INTEGER, url TEXT NOT NULL);
                INSERT INTO sources VALUES (2,'Example'),(3,'Empty');
                INSERT INTO collection_sources VALUES (10,2,NULL),(11,2,'deleted');
                INSERT INTO posts VALUES (1,2,'unrelated text'),(2,2,''),(3,2,char(9)),
                    (4,2,NULL),(5,2,'https://baraag.net/unlinked'),(6,2,'ignored');
                INSERT INTO post_source_links VALUES (1,2,'https://baraag.net/two'),(1,0,'https://baraag.net/one'),
                    (1,1,'file:///example'),(2,0,''),(3,0,''),(3,1,char(9)),(4,0,'file:///other'),(6,0,'ignored');
                INSERT INTO jobs VALUES (10,1,'error'),(10,1,'error'),(10,2,'error'),(10,3,'error'),
                    (10,4,'error'),(10,5,'error'),(10,NULL,'error'),(10,6,'done'),(11,6,'error');
            """)
            db = types.SimpleNamespace(raw_execute=lambda sql, params: connection.execute(sql.replace('%s', '?'), params))
            rows = module.failure_source_attribution(db, (2, 3))
            links = module.saved_source_attribution(db, (1, 2, 3, 5, 99))
        by_site = {row['site_name']: row for row in rows}
        self.assertEqual(by_site['Empty']['unique_posts'], 0)
        self.assertEqual(by_site['Example'], dict(source_id=2, site_name='Example', failed_jobs=7,
            jobs_without_post=1, unique_posts=5, missing_null=1, blank=1, whitespace_only=1,
            source_present=2, contains_baraag=1, contains_file_uri=2))
        self.assertEqual(links, {
            '1': ['https://baraag.net/one', 'file:///example', 'https://baraag.net/two'],
            '2': [''], '3': ['', '\t'], '5': [],
        })


class CatalogTests(unittest.TestCase):
    def test_catalog_is_five_queries_and_options_remain_typed(self):
        db=Relational()
        db.raw_execute=Mock(side_effect=[
            Mock(description=[('id',),('api',)],fetchall=lambda:[(i,'json') for i in range(1,151)]),
            Mock(fetchall=lambda:[(1,'id','post.id')]),
            Mock(fetchall=lambda:[(1,'limit',23,'int'),(2,'enabled','1','bool')]),
            Mock(fetchall=lambda:[(1,'cdn.example.test')]),
            Mock(fetchall=lambda:[(1,1,'ok',100,0)]),
        ])
        result=db.source_configs()
        self.assertEqual(len(result),150)
        self.assertEqual(db.raw_execute.call_count,5)
        self.assertEqual(result[1]['extra_params']['limit'],23)
        self.assertIs(result[2]['extra_params']['enabled'],True)
        self.assertEqual(result[1]['file_hosts'],['cdn.example.test'])
        self.assertFalse(result[1]['last_test']['nsfw_available'])

    def test_one_unreadable_credential_does_not_hide_other_sites(self):
        db=Relational()
        db.raw_execute=Mock(side_effect=[Mock(description=[('id',),('api',)],fetchall=lambda:[(1,'json'),(2,'json')])]+[Mock(fetchall=lambda:[]) for _ in range(4)])
        def credentials(cfg):
            if cfg['id']==1: raise PermissionError('private filesystem detail')
        with patch('relational.load_source_credentials',side_effect=credentials):
            configs=db.source_configs()
        self.assertIn('credential_error',configs[1])
        self.assertNotIn('private filesystem detail',configs[1]['credential_error'])
        self.assertNotIn('credential_error',configs[2])


class LibraryTests(unittest.TestCase):
    def test_activity_summary_shares_one_count_and_keeps_the_last_good_result(self):
        module=route_module('state_api');app=Registrar();db=Mock(is_mysql=False)
        db.execute.return_value=[dict(kind='download',status='queued',count=1_200_000)]
        @contextmanager
        def database():yield db
        module.register_state_routes(app,database=database,source_client=Mock(),
            search_display_name=Mock(),read_setting=Mock(),root=Mock(),
            progress_guard=threading.Lock(),transfer_progress={})
        summary=app.routes['GET','/api/activity/summary']
        with patch.object(module,'Thread') as thread, patch.object(module,'monotonic',return_value=100) as clock:
            self.assertNotIn('activity',summary())
            self.assertNotIn('activity',summary())
            thread.assert_called_once()
            db.execute.assert_not_called()
            thread.call_args.kwargs['target']()
            value=summary()
            self.assertEqual(value['activity_by_kind']['download']['queued'],1_200_000)
            db.execute.assert_called_once()
            clock.return_value=111
            db.execute.side_effect=RuntimeError('fixture timeout')
            self.assertEqual(summary(),value)
            thread.call_args.kwargs['target']()
            self.assertEqual(summary(),dict(value,activity_counts_failed=True))

    def test_library_does_not_read_credentials_storage_or_activity(self):
        module=route_module('state_api'); app=Registrar();db=Mock()
        db.execute.side_effect=[
            [dict(id=1,name='Fixture',enabled=1,deleted_at=None)],
            [dict(id=7,source_id=1,collection_id=3,tags='test',rating='',count=11,downloaded=7,
                  available=11,complete=1,refresh_pending=1)],
            [],[],[dict(query_key='test',folder_name='shared')],
            [dict(id=3,tags='test',rating='',folder_name='test')],
        ]
        @contextmanager
        def database():yield db
        root=Mock();root.is_dir.side_effect=AssertionError('NAS check blocked library')
        source_client=Mock(side_effect=AssertionError('credentials blocked library'))
        module.register_state_routes(app,database=database,source_client=source_client,
            search_display_name=lambda row:row['tags'],read_setting=lambda db,key,default='':default,
            root=root,progress_guard=threading.Lock(),transfer_progress={})
        with patch.object(module.tag_index,'status',return_value=dict(ready=True)):
            result=app.routes['GET','/api/library']()
        self.assertEqual(result['collections'][0]['count'],11)
        self.assertEqual(result['collections'][0]['downloaded'],7)
        self.assertEqual(result['collections'][0]['folder_name'],'shared')
        self.assertEqual(result['searches'][0]['complete'],0)
        self.assertEqual(result['searches'][0]['older_complete'],1)
        self.assertEqual(result['collections'][0]['exhausted'],0)
        self.assertFalse(result['collections'][0]['complete'])
        self.assertTrue(result['collections'][0]['older_complete'])
        db.source_configs.assert_not_called();source_client.assert_not_called();root.is_dir.assert_not_called()
        self.assertNotIn('jobs',result)

    def test_bad_site_does_not_hide_valid_profile(self):
        module=route_module('state_api');app=Registrar();db=Mock()
        rows=[dict(id=i,name=str(i),url='https://example.test',api='json',enabled=1,deleted_at=None) for i in (1,2)]
        db.execute.return_value=rows;db.source_configs.return_value={1:{},2:{}}
        @contextmanager
        def database():yield db
        def source_client(db,row,*args):
            if row['id']==1: raise ValueError('invalid profile')
            return BooruSource(row)
        module.register_state_routes(app,database=database,source_client=source_client,
            search_display_name=lambda row:row['tags'],read_setting=lambda db,key,default='':default,
            root=Mock(),progress_guard=threading.Lock(),transfer_progress={})
        result=app.routes['GET','/api/sites']()
        self.assertEqual(len(result['sources']),2)
        self.assertTrue(result['sources'][0]['config_error'])
        self.assertTrue(result['sources'][1]['enabled'])


class SearchTagValidationTests(unittest.TestCase):
    def test_eshuushuu_query_alias_targets_are_used_as_native_ids(self):
        source = BooruSource(dict(
            api='eshuushuu', url='https://example.test',
            mapping={'eshuushuu-tag:character (series)': '18,22', 'id': 'post.id'},
        ))
        self.assertEqual(source.public()['mapping'], {'id': 'post.id'})
        self.assertEqual(source.public()['query_aliases'], {'character (series)': '18,22'})
        with patch.object(source, '_read', return_value=[]) as read:
            source.fetch('Character_(series)', rating='sfw')
        read.assert_called_once()
        self.assertIn('tags=18%2C22', read.call_args.args[0].full_url)
        with self.assertRaisesRegex(ValueError, 'positive tag IDs'):
            BooruSource(dict(api='eshuushuu', url='https://example.test', query_aliases={'character': '*'}))

    def test_eshuushuu_alias_change_resets_only_confirmed_idle_crawls(self):
        work = self.enterContext(TemporaryDirectory())
        with patch.dict(os.environ, {'DISABLE_WORKER': '1', 'DATA_DIR': work}), patch('mysql_store.startup'):
            import app

        profile = BooruSource(dict(id=2, api='eshuushuu', url='https://example.test',
                                  mapping={'id': 'post.id'}))
        class Connection(sqlite3.Connection):
            save_source = Mock(return_value=2)

            def raw_execute(self, sql, params):
                return self.execute(sql.replace('%s', '?'), params)

        with closing(sqlite3.connect(':memory:', factory=Connection)) as db:
            db.executescript("""
                CREATE TABLE sources(id, deleted_at);
                INSERT INTO sources VALUES(2,NULL);
                CREATE TABLE collection_sources(id, source_id, tags, cursor, page_offset, page_signature, complete);
                INSERT INTO collection_sources VALUES
                    (1,2,'character_(series)','10',3,'old',1),
                    (2,2,'unrelated','20',4,'other',1),
                    (3,3,'character_(series)','30',5,'other site',1);
                CREATE TABLE crawl_refresh_checkpoints(search_id);
                INSERT INTO crawl_refresh_checkpoints VALUES(1),(2);
                CREATE TABLE jobs(search_id, kind, status);
                INSERT INTO jobs VALUES(1,'crawl','running'),(1,'download','error'),(2,'crawl','error');
                CREATE TABLE collection_posts(search_id,post_id);
                INSERT INTO collection_posts VALUES(1,100);
            """)

            @contextmanager
            def database():
                with db:
                    yield db

            request = {'query_aliases': {'Character_(series)': '18'}}
            confirmed = {**request, 'reset_alias_crawl_positions': True}
            with patch.object(app, 'database', database), patch.object(app, 'get_source', return_value=profile):
                client = app.app.test_client()
                result = client.post('/api/sources/2', json=confirmed)
                self.assertEqual(result.status_code, 400)
                self.assertIn('running', result.json['error'])

                with db:
                    db.execute("UPDATE jobs SET status='stopped' WHERE status='running'")
                result = client.post('/api/sources/2', json=request)
                self.assertEqual(result.status_code, 400)
                self.assertIn('Reset crawl positions', result.json['error'])
                self.assertEqual(db.execute("SELECT page_offset FROM collection_sources WHERE id=1").fetchone(), (3,))
                db.save_source.assert_not_called()

                result = client.post('/api/sources/2', json=confirmed)
                self.assertEqual(result.status_code, 200, result.get_data(as_text=True))
                self.assertEqual(result.json['reset_alias_crawl_positions'], 1)
                saved = db.save_source.call_args.args[1]
                self.assertEqual(saved['mapping'], {'id': 'post.id', 'eshuushuu-tag:character (series)': '18'})
                self.assertEqual(db.execute("SELECT cursor,page_offset,page_signature,complete FROM collection_sources ORDER BY id").fetchall(),
                                 [(None,0,'',0), ('20',4,'other',1), ('30',5,'other site',1)])
                self.assertEqual(db.execute("SELECT * FROM crawl_refresh_checkpoints").fetchall(), [(2,)])
                self.assertEqual(db.execute("SELECT * FROM collection_posts").fetchall(), [(1,100)])
                self.assertEqual(db.execute("SELECT * FROM jobs ORDER BY search_id,kind").fetchall(),
                                 [(1,'crawl','cleared'), (1,'download','error'), (2,'crawl','error')])

    def test_eshuushuu_checks_new_searches_and_does_not_block_other_sites(self):
        work = self.enterContext(TemporaryDirectory())
        with patch.dict(os.environ, {'DISABLE_WORKER': '1', 'DATA_DIR': work}), patch('mysql_store.startup'):
            import app

        class Connection(sqlite3.Connection):
            def raw_execute(self, sql, params):
                return self.execute(sql.replace('%s', '?'), params)

        for existing, resolved, expected in (
            (False, False, [1]),
            (False, True, [1, 2]),
            (True, False, [1, 2]),
        ):
            with self.subTest(existing=existing, resolved=resolved), closing(
                sqlite3.connect(':memory:', factory=Connection)
            ) as db:
                db.row_factory = sqlite3.Row
                db.executescript("""
                    CREATE TABLE collections(id, active_query, rating, tags);
                    CREATE TABLE searches(id INTEGER PRIMARY KEY, collection_id,
                        source_id, tags, rating, created, deleted_at);
                    CREATE VIEW collection_sources AS SELECT * FROM searches;
                    INSERT INTO collections VALUES (1, 'test', '', 'test');
                """)
                if existing:
                    db.execute("INSERT INTO searches(collection_id,source_id) VALUES (1,2)")
                    db.commit()
                site = BooruSource({'id': 2, 'name': 'E-Shuushuu', 'api': 'eshuushuu', 'url': 'https://example.test'})
                sites = {1: BooruSource({'id': 1, 'api': 'json', 'url': 'https://example.test'}), 2: site}
                response_tags = [{'title': 'test', 'tag_id': 14, 'aliased_tag_id': 42}] if resolved else []
                with patch.object(app, 'database', lambda: nullcontext(db)), \
                     patch.object(app, 'get_source', side_effect=lambda db, sid: sites[sid]), \
                     patch.object(app, 'create_collection', return_value=1), \
                     patch.object(app, 'add_job', return_value=10), \
                     patch.object(site, '_read', return_value={'tags': response_tags}) as lookup:
                    result = app.app.test_client().post('/api/searches', json={'tags': 'test', 'source_ids': [1, 2]})
                self.assertEqual(result.status_code, 200, result.get_data(as_text=True))
                self.assertEqual([row[0] for row in db.execute('SELECT source_id FROM searches ORDER BY source_id')], expected)
                self.assertEqual(lookup.call_count, 0 if existing else 1)
                if not existing and not resolved:
                    self.assertIn('No exact tag match', result.json['skipped'][0]['reason'])
                    self.assertEqual(len(result.json['jobs']), 1)
                else:
                    self.assertEqual(result.json['skipped'], [])


class CrawlResumeTests(unittest.TestCase):
    def test_saved_resume_prefers_pending_refresh_and_skips_exhausted_or_busy_searches(self):
        work = self.enterContext(TemporaryDirectory())
        with patch.dict(os.environ, {'DISABLE_WORKER':'1','DATA_DIR':work}), patch('mysql_store.startup'):
            import app

        class Connection(sqlite3.Connection):
            def create_job(self, kind, search_id, payload, total):
                return self.execute('INSERT INTO jobs(kind,search_id,status,refresh,total) VALUES (?,?,?,?,?)',
                                    (kind,search_id,'queued',payload['refresh'],total)).lastrowid

        for path, body, expected in (
            ('/api/searches/crawl-by-site', {'source_ids':[1],'mode':'resume'}, [(1,1),(2,0),(5,1)]),
            ('/api/collections/1/resume', {}, [(1,1),(2,0),(5,1)]),
            ('/api/searches/1/resume', {}, [(1,1)]),
        ):
            with self.subTest(path=path), closing(sqlite3.connect(':memory:',factory=Connection)) as db:
                db.row_factory=sqlite3.Row
                db.executescript("""
                    CREATE TABLE collections(id,deleted_at);
                    CREATE TABLE searches(id,source_id,collection_id,complete,deleted_at);
                    CREATE TABLE jobs(id INTEGER PRIMARY KEY,kind,search_id,status,refresh,total);
                    CREATE TABLE crawl_refresh_checkpoints(search_id PRIMARY KEY);
                    INSERT INTO collections VALUES(1,NULL);
                    INSERT INTO searches VALUES(1,1,1,1,NULL),(2,1,1,0,NULL),(3,1,1,1,NULL),
                        (4,1,1,1,NULL),(5,1,1,0,NULL);
                    INSERT INTO crawl_refresh_checkpoints VALUES(1),(4),(5);
                    INSERT INTO jobs VALUES(1,'crawl',4,'running',1,10);
                """)
                with patch.object(app,'database',lambda: nullcontext(db)), \
                     patch.object(app,'prepare_sites',return_value=({1:types.SimpleNamespace(name='Fixture')},{})):
                    response=app.app.test_client().post(path,json={**body,'batches':10})
                self.assertEqual(response.status_code,200,response.get_data(as_text=True))
                self.assertEqual(response.json['queued'],len(expected))
                self.assertEqual([tuple(row) for row in db.execute(
                    'SELECT search_id,refresh FROM jobs WHERE id>1 ORDER BY id')],expected)
                if path != '/api/searches/1/resume':
                    self.assertEqual({row['search_id']:row['reason'] for row in response.json['skipped']},
                                     {3:'exhausted',4:'already running'})


class CollectionDownloadStatusTests(unittest.TestCase):
    def test_reads_stored_totals_across_active_site_searches(self):
        module = route_module('browse_api')
        app = Registrar()
        db = sqlite3.connect(':memory:')
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        db.executescript("""
          CREATE TABLE searches(id,complete,deleted_at);
          CREATE TABLE search_counts(search_id,total,downloaded);
          CREATE TABLE crawl_refresh_checkpoints(search_id PRIMARY KEY);
          INSERT INTO searches VALUES (7,1,NULL),(8,0,NULL),(9,1,'deleted'),(99,1,NULL);
          INSERT INTO search_counts VALUES (7,2,1),(8,1,0),(9,1,1),(99,1,1);
        """)

        @contextmanager
        def database():
            yield db

        module.register_browse_routes(app, database=database,
            scoped_searches=lambda db, gid: [dict(id=7), dict(id=8), dict(id=9)],
            get_source=None, positive=None)
        check = app.routes['GET', '/api/collections/<int:gid>/download-status']
        self.assertEqual(check(gid=1), dict(total=3, downloaded=1, exhausted=False))
        db.executescript("""
          UPDATE search_counts SET downloaded=total WHERE search_id IN (7,8);
          UPDATE searches SET complete=1 WHERE id=8;
        """)
        self.assertEqual(check(gid=1), dict(total=3, downloaded=3, exhausted=True))
        db.execute('INSERT INTO crawl_refresh_checkpoints VALUES (7)')
        self.assertEqual(check(gid=1), dict(total=3, downloaded=3, exhausted=False))
        db.execute('DELETE FROM crawl_refresh_checkpoints WHERE search_id=7')
        db.execute('DELETE FROM search_counts WHERE search_id IN (7,8)')
        self.assertEqual(check(gid=1), dict(total=0, downloaded=0, exhausted=True))


class BrowseTests(unittest.TestCase):
    def setUp(self):
        self.module=route_module('browse_api');self.app=Registrar()
        self.db=sqlite3.connect(':memory:');self.db.row_factory=sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.executescript("""
          CREATE TABLE result_order(post_id,search_id,added_key,post_sort,score,pixels);
          CREATE INDEX result_order_post_sort ON result_order(search_id,post_sort,post_id,added_key);
          CREATE INDEX result_order_added_key ON result_order(search_id,added_key,post_id);
          CREATE INDEX result_order_score ON result_order(search_id,score,post_id,added_key);
          CREATE INDEX result_order_pixels ON result_order(search_id,pixels,post_id,added_key);
          CREATE TABLE post_records(id,source_id,remote_id,tags,sort_key);
          CREATE TABLE post_media(id,post_id);
          CREATE TABLE media_files(media_id,file_id);
          CREATE TABLE file_locations(file_id,status);
          CREATE TABLE jobs(kind,status,download_post_id);
          CREATE TABLE search_counts(search_id,total,downloaded);
          CREATE TABLE collection_posts(search_id,post_id,downloaded,PRIMARY KEY(search_id,post_id));
          CREATE TABLE download_count_pending(post_id PRIMARY KEY);
          INSERT INTO result_order VALUES(1,7,1,10,1,20),(2,7,2,20,2,30),(3,8,3,30,3,40),(4,99,4,40,4,50);
          INSERT INTO collection_posts VALUES(7,1,0),(7,2,1),(8,3,0),(99,4,1);
          INSERT INTO post_records VALUES(1,1,'100','one',10),(2,1,'200','two',20),(3,1,'300','three',30),(4,1,'400','outside',40);
          INSERT INTO post_media VALUES(12,2); INSERT INTO media_files VALUES(12,22);
          INSERT INTO file_locations VALUES(22,'present');
          INSERT INTO jobs VALUES('download','queued',3);
          INSERT INTO search_counts VALUES(7,2,1),(8,1,0),(99,1,0);
        """)
        @contextmanager
        def database():yield self.db
        client=BooruSource(dict(id=1,name='Fixture',api='json',url='https://example.test'))
        self.module.register_browse_routes(self.app,database=database,
            scoped_searches=lambda db,sid,gid:[dict(id=7),dict(id=8)],get_source=lambda *args:client,
            positive=lambda value,maximum:int(value))
        self.index_patch=patch.object(self.module.tag_index,'status',return_value=dict(ready=True))
        self.index_patch.start();self.addCleanup(self.index_patch.stop)

    def browse(self,**args):
        self.module.request.args=args
        return self.app.routes['GET','/api/collections/<int:gid>/posts'](gid=1)

    def test_every_sort_and_download_state_stay_scoped(self):
        for sort in ('post_newest','post_oldest','added_newest','added_oldest','score','resolution'):
            result=self.browse(sort=sort)
            self.assertEqual(result['total'],3)
            self.assertEqual({p['record_id'] for p in result['posts']},{1,2,3})
            by_id={p['record_id']:p for p in result['posts']}
            self.assertTrue(by_id[2]['downloaded']);self.assertTrue(by_id[3]['queued'])
            self.assertEqual(result['posts'][0]['record_id'],1 if sort.endswith('oldest') else 3)

    def test_chunked_page_merges_site_windows_without_skips(self):
        first=self.browse(per_page=3,chunk_size=2)
        second=self.browse(per_page=3,chunk_size=2,chunk_offset=2)
        self.assertTrue(first['more_on_page']);self.assertFalse(second['more_on_page'])
        self.assertEqual([p['record_id'] for p in first['posts']+second['posts']],[3,2,1])
        page=self.browse(per_page=2,page=2)
        self.assertEqual([p['record_id'] for p in page['posts']],[1])


class BrowseFilterTests(BrowseTests):
    def setUp(self):
        super().setUp()
        self.db.executescript("""
          CREATE TABLE post_tag_text(post_id PRIMARY KEY,tags);
          CREATE TABLE tag_terms(id INTEGER PRIMARY KEY,signature,name);
          CREATE TABLE tag_grams(gram,tag_id,PRIMARY KEY(gram,tag_id));
          CREATE TABLE post_tags(post_id,tag_id,PRIMARY KEY(post_id,tag_id));
          INSERT INTO post_tag_text VALUES(1,'blue_hair red_eyes'),(2,'blue_hair'),(3,'green_eyes'),(4,'blue_hair');
          INSERT INTO tag_terms VALUES(1,'a','blue_hair'),(2,'b','red_eyes'),(3,'c','green_eyes');
          INSERT INTO post_tags VALUES(1,1),(1,2),(2,1),(3,3),(4,1);
        """)
        for tid,name in ((1,'blue_hair'),(2,'red_eyes'),(3,'green_eyes')):
            for i in range(len(name)-2):
                self.db.execute('INSERT OR IGNORE INTO tag_grams VALUES(?,?)',(name[i:i+3],tid))

    def each_route(self):
        """Run a check through both planner routes: walk the tag's posting list, or probe the collection."""
        ti=self.module.tag_index
        for tag_posts,scope in ((1,100),(10**9,100)):
            with patch.object(ti,'posting_count',return_value=tag_posts),patch.object(ti,'scope_size',return_value=scope):
                yield tag_posts,scope

    def planned_sql(self,tag_posts,scope,term='blue_hair'):
        ti=self.module.tag_index
        with patch.object(ti,'posting_count',return_value=tag_posts),patch.object(ti,'scope_size',return_value=scope):
            return ti.filter_query(self.db,[1],term)[0]

    def test_rare_tag_walks_postings_and_common_tag_probes_the_collection(self):
        walk=self.planned_sql(50,2000);probe=self.planned_sql(5000000,2000)
        self.assertIn('SELECT DISTINCT post_id FROM post_tags',walk)
        self.assertNotIn('SELECT DISTINCT post_id FROM post_tags',probe)
        self.assertIn('FROM post_tags px0 WHERE px0.post_id=ro.post_id',probe)

    def test_route_never_reads_a_tag_list_longer_than_the_collection(self):
        # A tag with more posts than the collection holds must be checked from the collection side.
        self.assertIn('px0',self.planned_sql(2001,2000));self.assertNotIn('SELECT DISTINCT post_id',self.planned_sql(2001,2000))
        self.assertIn('SELECT DISTINCT post_id',self.planned_sql(2000,2000))
        for sql in (self.planned_sql(10**9,10**9),self.planned_sql(1,10)):
            self.assertNotIn('JOIN_ORDER',sql)

    def test_posting_probe_is_capped_by_collection_size(self):
        ti=self.module.tag_index;caps=[]
        def fake(db,ids,cap):
            caps.append(cap);return 1
        with patch.object(ti,'posting_count',side_effect=fake),patch.object(ti,'scope_size',return_value=1500):
            ti.filter_query(self.db,[1],'blue_hair')
        self.assertEqual(caps,[1500])
        with patch.object(ti,'posting_count',side_effect=fake),patch.object(ti,'scope_size',return_value=10**9):
            ti.filter_query(self.db,[1],'blue_hair')
        self.assertEqual(caps[-1],ti.POSTING_CAP)

    def test_filter_counts_and_pages_once_per_route(self):
        for _ in self.each_route():
            result=self.browse(filter='blue_hair')
            self.assertEqual(result['total'],2)
            self.assertEqual([p['record_id'] for p in result['posts']],[2,1])
            second=self.browse(filter='blue_hair',per_page=1,page=2)
            self.assertEqual([p['record_id'] for p in second['posts']],[1])
            self.assertEqual(second['total_pages'],2)

    def test_filter_clamps_page_past_the_end(self):
        for _ in self.each_route():
            result=self.browse(filter='blue_hair',per_page=1,page=9)
            self.assertEqual(result['page'],2);self.assertEqual(result['total'],2)
            self.assertEqual([p['record_id'] for p in result['posts']],[1])

    def test_filter_without_matches_and_literal_phrase(self):
        for _ in self.each_route():
            empty=self.browse(filter='purple_hair')
            self.assertEqual(empty['total'],0);self.assertEqual(empty['posts'],[])
            self.assertEqual(self.browse(filter='blue_hair red_eyes')['total'],1)
            self.assertEqual(self.browse(filter='red_eyes blue_hair')['total'],0)


    def endpoint(self,suffix,**args):
        self.module.request.args=args
        return self.app.routes['GET','/api/collections/<int:gid>/posts'+suffix](gid=1)

    def test_page_endpoint_has_no_total_and_defers_status(self):
        result=self.endpoint('/page',sort='post_newest')
        self.assertNotIn('total',result);self.assertNotIn('tag_index',result)
        self.assertEqual([p['record_id'] for p in result['posts']],[3,2,1])
        self.assertTrue(all(p['status_pending'] and not p['downloaded'] and not p['queued'] for p in result['posts']))

    def test_page_endpoint_reports_next_without_counting(self):
        first=self.endpoint('/page',per_page=2);second=self.endpoint('/page',per_page=2,page=2)
        self.assertTrue(first['has_next']);self.assertFalse(second['has_next'])
        self.assertEqual([p['record_id'] for p in first['posts']+second['posts']],[3,2,1])
        past=self.endpoint('/page',per_page=2,page=9)
        self.assertEqual(past['posts'],[]);self.assertFalse(past['has_next'])

    def test_page_endpoint_chunks_stream_the_same_page(self):
        first=self.endpoint('/page',per_page=3,chunk_size=2);second=self.endpoint('/page',per_page=3,chunk_size=2,chunk_offset=2)
        self.assertTrue(first['more_on_page']);self.assertFalse(second['more_on_page'])
        self.assertEqual([p['record_id'] for p in first['posts']+second['posts']],[3,2,1])

    def test_count_endpoint_is_separate_and_filter_aware(self):
        self.assertEqual(self.endpoint('/count',per_page=2),dict(total=3,per_page=2,total_pages=2))
        for _ in self.each_route():
            self.assertEqual(self.endpoint('/count',filter='blue_hair')['total'],2)
            self.assertEqual(self.endpoint('/count',filter='purple_hair')['total'],0)

    def test_download_filter_applies_before_pagination_and_in_counts(self):
        self.db.execute("INSERT INTO post_media VALUES (13,3)")
        self.db.execute("INSERT INTO media_files VALUES (13,23)")
        self.db.execute("INSERT INTO file_locations VALUES (23,'missing')")
        self.db.execute("INSERT INTO file_locations VALUES (22,'present')")
        for mode, expected in (('downloaded', [2]), ('not_downloaded', [3, 1]), ('all', [3, 2, 1])):
            args = dict(download_state=mode, per_page=1)
            self.assertEqual(self.endpoint('/count', **args)['total'], len(expected))
            self.assertEqual(self.browse(**args)['total'], len(expected))
            for index, post_id in enumerate(expected):
                result = self.endpoint('/page', page=index+1, **args)
                self.assertEqual([p['record_id'] for p in result['posts']], [post_id])
                self.assertEqual(result['has_next'], index+1 < len(expected))
        for suffix in ('', '/page', '/count'):
            with self.assertRaisesRegex(ValueError, 'supported download state'):
                self.endpoint(suffix, download_state='invalid')

    def test_downloaded_page_reconciles_pending_additions_and_removals(self):
        self.db.executescript("""
          INSERT INTO post_media VALUES (11,1),(13,3),(14,4);
          INSERT INTO media_files VALUES (11,21),(13,23),(14,24);
          UPDATE file_locations SET status='missing' WHERE file_id=22;
          INSERT INTO file_locations VALUES (21,'present'),(23,'present'),(23,'present'),(24,'present');
          INSERT INTO download_count_pending VALUES (1),(2),(3),(4);
        """)
        for sort in self.module.SORT_FIELDS:
            with self.subTest(sort=sort):
                args = dict(sort=sort, per_page=1, download_state='downloaded')
                first = self.endpoint('/page', **args)
                second = self.endpoint('/page', page=2, **args)
                expected = [1, 3] if sort in ('post_oldest', 'added_oldest') else [3, 1]
                self.assertEqual([p['record_id'] for p in first['posts'] + second['posts']], expected)
                self.assertTrue(first['has_next'])
                self.assertFalse(second['has_next'])
                self.assertEqual([p['record_id'] for p in self.browse(**args)['posts']], expected[:1])

    def test_download_count_admission_leaves_page_and_normal_counts_available(self):
        build_filter = self.module.build_filter
        def while_count_running(db, ids, term, **kwargs):
            with patch.object(self.module, 'build_filter', wraps=build_filter):
                busy, status = self.endpoint('/count', filter='blue_hair', download_state='not_downloaded')
                self.assertEqual(status, 503)
                self.assertIn('running', busy['error'])
                self.assertEqual(self.endpoint('/count', download_state='downloaded')['total'], 1)
                page = self.endpoint('/page', download_state='downloaded')
                self.assertEqual([post['record_id'] for post in page['posts']], [2])
                self.assertEqual(self.endpoint('/count')['total'], 3)
            return build_filter(db, ids, term, **kwargs)
        with patch.object(self.module, 'build_filter', side_effect=while_count_running):
            self.assertEqual(self.endpoint('/count', filter='blue_hair', download_state='downloaded')['total'], 1)
        self.assertEqual(self.endpoint('/count', filter='blue_hair', download_state='not_downloaded')['total'], 1)

    def test_download_filtered_count_has_a_deadline_even_with_tags(self):
        statements = []
        self.db.set_trace_callback(statements.append)
        self.assertEqual(self.endpoint('/count', filter='blue_hair', download_state='downloaded', keepalive='1')['total'], 1)
        self.assertTrue(any('SELECT /*+ MAX_EXECUTION_TIME(20000) */ count(*)' in sql for sql in statements))

    def test_download_filter_combines_with_tags_in_each_query_plan(self):
        for _ in self.each_route():
            for mode, expected in (('downloaded', [2]), ('not_downloaded', [1])):
                args = dict(filter='blue_hair', download_state=mode, per_page=1)
                self.assertEqual(self.endpoint('/count', **args)['total'], 1)
                for sort in self.module.SORT_FIELDS:
                    fast = self.endpoint('/page', sort=sort, **args)
                    with patch.object(self.module, 'MAX_SCOPED_WINDOW', 0):
                        full = self.endpoint('/page', sort=sort, **args)
                    self.assertEqual(fast, full)
                    self.assertEqual([p['record_id'] for p in full['posts']], expected)
                    self.assertFalse(full['has_next'])

    def test_download_filter_combines_with_id_and_job_lookups(self):
        self.db.executescript('''
          CREATE TABLE posts(id,remote_id,post_url);
          CREATE TABLE searches(id,tags,source_id);
          CREATE TABLE sources(id,name);
          ALTER TABLE jobs ADD COLUMN id;
          ALTER TABLE jobs ADD COLUMN message;
          ALTER TABLE jobs ADD COLUMN created;
          ALTER TABLE jobs ADD COLUMN search_id;
          INSERT INTO posts VALUES (2,'200',''), (3,'300','');
          INSERT INTO searches VALUES (8,'fixture',1);
          INSERT INTO sources VALUES (1,'Fixture');
          UPDATE jobs SET id=10,search_id=8 WHERE download_post_id=3;
        ''')
        for term, matching_mode, excluded_mode, post_id in (
            ('id:200', 'downloaded', 'not_downloaded', 2),
            ('job:10', 'not_downloaded', 'downloaded', 3),
        ):
            matched = dict(filter=term, download_state=matching_mode)
            excluded = dict(filter=term, download_state=excluded_mode)
            self.assertEqual([p['record_id'] for p in self.endpoint('/page', **matched)['posts']], [post_id])
            self.assertEqual(self.endpoint('/count', **matched)['total'], 1)
            self.assertEqual(self.endpoint('/page', **excluded)['posts'], [])
            self.assertEqual(self.endpoint('/count', **excluded)['total'], 0)

    def test_filtered_page_matches_through_every_route(self):
        for _ in self.each_route():
            result=self.endpoint('/page',filter='blue_hair')
            self.assertEqual([p['record_id'] for p in result['posts']],[2,1])
            self.assertEqual(self.endpoint('/page',filter='blue_hair red_eyes')['posts'][0]['record_id'],1)

    def test_site_windows_match_the_full_filter_for_every_sort_and_page(self):
        for _ in self.each_route():
            for term in ('hair', 'eyes', 'blue_hair red_eyes', 'ey'):
                for sort in self.module.SORT_FIELDS:
                    for page in (1, 2):
                        args=dict(filter=term,sort=sort,per_page=1,page=page)
                        fast=self.endpoint('/page',**args)
                        with patch.object(self.module,'MAX_SCOPED_WINDOW',0):
                            baseline=self.endpoint('/page',**args)
                        self.assertEqual(fast,baseline)

    def test_timed_out_posting_estimate_keeps_index_matches(self):
        ti=self.module.tag_index
        with patch.object(ti,'posting_count',side_effect=ti.PlanningTimeout):
            result=self.endpoint('/page',filter='blue_hair')
        self.assertEqual([p['record_id'] for p in result['posts']],[2,1])

    def test_ordered_prefix_can_fill_a_page_without_the_full_filter(self):
        for _ in self.each_route():
            with patch.object(self.module,'fetch_page',wraps=self.module.fetch_page) as fetch:
                result=self.endpoint('/page',filter='blue_hair',per_page=1)
            self.assertEqual(fetch.call_count,1)
            self.assertIn('AS raw_page',fetch.call_args.kwargs['filtered_sql'])
            self.assertEqual([p['record_id'] for p in result['posts']],[2])
            self.assertTrue(result['has_next'])

    def test_ordered_prefix_falls_back_when_its_matches_are_too_sparse(self):
        original=self.module.fast_page_query
        with patch.object(self.module,'fast_page_query',side_effect=lambda ids,sort,limit,offset:original(ids,sort,1,offset)):
            for _ in self.each_route():
                result=self.endpoint('/page',filter='blue_hair',per_page=1)
                self.assertEqual([p['record_id'] for p in result['posts']],[2])
                self.assertTrue(result['has_next'])

    def test_saved_tag_page_and_count_have_no_final_statement_deadline(self):
        statements=[]
        self.db.set_trace_callback(statements.append)
        self.endpoint('/page',filter='blue_hair',per_page=48)
        page_reads=[sql for sql in statements if 'WITH page AS' in sql]
        self.assertEqual(len(page_reads),2)
        self.assertIn('MAX_EXECUTION_TIME(2500)',page_reads[0])
        self.assertNotIn('MAX_EXECUTION_TIME',page_reads[1])
        statements.clear()
        self.assertEqual(self.endpoint('/count',filter='blue_hair')['total'],2)
        final_count=next(sql for sql in statements if 'AS filtered' in sql)
        self.assertNotIn('MAX_EXECUTION_TIME',final_count)
        statements.clear()
        self.db.execute('CREATE TEMP VIEW posts AS SELECT id,remote_id FROM post_records')
        self.endpoint('/page',filter='id:100')
        self.assertTrue(any('MAX_EXECUTION_TIME(20000)' in sql for sql in statements))

    def test_tag_expansion_cache_respects_index_revision(self):
        ti=self.module.tag_index
        with patch.object(ti,'_TERM_CACHE',ti.OrderedDict()), \
             patch.object(ti,'matching_term_ids',side_effect=[[1],[1,2]]) as lookup:
            self.assertEqual(ti.cached_term_ids(self.db,'hair',1),[1])
            self.assertEqual(ti.cached_term_ids(self.db,'hair',1),[1])
            self.assertEqual(ti.cached_term_ids(self.db,'hair',2),[1,2])
        self.assertEqual(lookup.call_count,2)


class PreviewTests(unittest.TestCase):
    def test_rejected_signed_preview_renews_once(self):
        module=route_module('media_api');app=Registrar();db=Mock()
        db.execute.return_value.fetchone.return_value=dict(id=1,source_id=4,remote_id='23',preview_url='https://cdn.example.test/old.jpg')
        @contextmanager
        def database():yield db
        client=BooruSource(dict(id=4,url='https://example.test',api='sankaku',api_url='https://example.test',file_hosts=['cdn.example.test']))
        def renew(record_id,client,post,field,force=False):
            return dict(post,preview_url='https://cdn.example.test/fresh.jpg') if force else post
        renew=Mock(side_effect=renew)
        module.register_media_routes(app,database=database,get_source=lambda *args:client,
            read_setting=lambda *args:'0',refresh_expiring_media=renew)
        class Reply(io.BytesIO):
            headers={'Content-Type':'image/jpeg'}
        opener=Mock();opener.open.side_effect=[HTTPError('https://cdn.example.test/old.jpg',403,'expired',{},None),Reply(b'jpeg-fixture')]
        with patch.object(module,'build_opener',return_value=opener),patch.object(module.governor,'before'),patch.object(module.governor,'observe'):
            result=app.routes['GET','/api/posts/<int:record_id>/preview'](1)
        self.assertEqual(result.body,b'jpeg-fixture')
        self.assertEqual(opener.open.call_count,2)
        self.assertTrue(renew.call_args.kwargs['force'])
        self.assertTrue(opener.open.call_args.args[0].full_url.endswith('/fresh.jpg'))


class OriginalPostTests(unittest.TestCase):
    def check_original(self, api_url, auth, responses):
        module = route_module('media_api')
        module.request.args = {'auth': auth}
        app = Registrar()
        db = Mock()
        db.execute.return_value.fetchone.return_value = dict(source_id=7, remote_id='23')

        @contextmanager
        def database():
            yield db

        config = dict(id=7, url='https://posts.example.test', api='danbooru', api_url=api_url)
        display_source = Mock(return_value=BooruSource(config))
        get_source = Mock(return_value=BooruSource(dict(config, auth_mode='bearer', api_key='fixture-key', cookie='session=fixture')))
        module.register_media_routes(app, database=database, display_source=display_source, get_source=get_source,
                                     read_setting=lambda *args: '0', refresh_expiring_media=Mock())
        opener = Mock()
        opener.open.side_effect = responses
        with (patch.object(module, 'build_opener', return_value=opener) as build,
              patch.object(module.governor, 'before'), patch.object(module.governor, 'observe')):
            result = app.routes['GET', '/api/posts/<int:record_id>/original-status'](9)
        return result, opener.open.call_args_list, get_source, build

    def test_protected_page_uses_saved_auth_on_its_api_host(self):
        url = 'https://posts.example.test/posts/23'
        success = Mock(headers={'Content-Type': 'text/html'}, getcode=Mock(return_value=200))
        response = Mock()
        response.__enter__ = Mock(return_value=success)
        response.__exit__ = Mock(return_value=False)
        result, calls, get_source, build = self.check_original(
            'https://posts.example.test', 'if_needed', [HTTPError(url, 401, 'Unauthorized', {}, None), response])
        self.assertEqual(result['http_status'], 200)
        self.assertEqual(result['credential_status'], 'sent')
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0].args[0].full_url, url)
        self.assertIsNone(calls[0].args[0].get_header('Cookie'))
        self.assertIsNone(calls[0].args[0].get_header('Authorization'))
        self.assertEqual(calls[1].args[0].get_header('Cookie'), 'session=fixture')
        self.assertEqual(calls[1].args[0].get_header('Authorization'), 'Bearer fixture-key')
        self.assertNotIn('fixture', repr(result))
        get_source.assert_called_once()
        self.assertTrue(all(type(call.args[1]).__name__ == 'NoRedirects' for call in build.call_args_list))

    def test_credentials_stay_off_site_when_page_and_api_hosts_differ(self):
        result, calls, get_source, _ = self.check_original('https://api.example.test', 'if_needed', [
            HTTPError('https://posts.example.test/posts/23', 302, 'Login', {'Location': 'https://login.example.test/login'}, None),
        ])
        self.assertEqual(result['http_status'], 302)
        self.assertTrue(result['redirected'])
        self.assertEqual(result['credential_status'], 'page_host_differs_from_api_host')
        self.assertEqual(len(calls), 1)
        get_source.assert_not_called()


if __name__=='__main__':unittest.main()
