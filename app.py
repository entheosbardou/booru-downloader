"""Single-process, durable search/download queue for multiple booru APIs."""
import csv
import hashlib
import io
import json
import os
import re
import threading
import time
import weakref
import math
from mimetypes import guess_extension
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError
from contextlib import contextmanager
from pathlib import Path
from itertools import batched
from urllib.parse import urlparse, urlunparse, parse_qs
from urllib.request import HTTPRedirectHandler, Request, build_opener

from flask import Flask, Response, abort, jsonify, request, send_from_directory, send_file
from pymysql.err import OperationalError
from crawler import FIELDS
from source import (DEFAULT_SOURCE_URL, SOURCE_URL, SOURCE_NAME, SOURCE_API, FILE_HOSTS, valid_file_url,
                    POST_PATH, RATING_LABELS, SAFE_RATING, USER_AGENT, post_url, rating_directory)
from adapters import (BooruSource, PRESETS, ADAPTERS, safe_subdir, media_extension, site_post_rating,
                      Redirects, XbooruOriginalRedirects, XbooruHotlinkRedirect, ESHUUSHUU_ALIAS_PREFIX)
from rate_limits import Deferred, DerpibooruLimits, governor
from rate_groups import group_sources, group
import tag_index
import purge_search
import download_counts
import bulk_downloads
from search_sites import prepare_sites
from relational import post_value, save_sankaku_session
from library_groups import query_key, register_collection, shared_folder, migrate_library_groups
from thumbnail_cache import cached_path, generate_isolated as generate_thumbnail, valid_original

MYSQL_ENABLED = bool(os.environ.get('MYSQL_HOST'))
DATA = Path(os.environ.get('DATA_DIR', '/data'))
ROOT = Path(os.environ.get('DOWNLOAD_ROOT', '/downloads')).resolve()
DATA.mkdir(parents=True, exist_ok=True)
app = Flask(__name__, static_folder='static')
app.config['MAX_CONTENT_LENGTH'] = 1024 * 1024
WAKE = threading.Event()
SEARCH_WORKERS = 3
DOWNLOAD_WORKERS = 10
DOWNLOADS_PER_SITE = 5
JOB_ACTION_BATCH = 1000
DOWNLOAD_EXTENSIONS = frozenset({
    'jpg', 'jpeg', 'png', 'gif', 'webp', 'avif', 'bmp', 'tif', 'tiff', 'svg',
    'jxl', 'zip', 'mp4', 'webm', 'swf',
})
MISSING_ORIGINAL = 'The site provided no original file URL. Check access to the original with the configured site account.'
PACING_GUARD = threading.Lock()
PACING = {}
FILE_GUARD = threading.Lock()
FILE_LOCKS = weakref.WeakValueDictionary()
PROGRESS_GUARD = threading.Lock()
TRANSFER_PROGRESS = {}
PURGE_DIR = DATA / 'purge-queue'


def pace_search(delay, source_id=1):
    with PACING_GUARD:
        state = PACING.setdefault(source_id, [threading.Lock(), 0.0])
    with state[0]:
        time.sleep(max(0, state[1] - time.monotonic()))
        state[1] = time.monotonic() + delay


def file_lock(path):
    with FILE_GUARD:
        key = str(path)
        lock = FILE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            FILE_LOCKS[key] = lock
        return lock


def search_folder(sid, tags):
    label = re.sub(r'[^A-Za-z0-9._-]+', '_', tags).strip('._-')[:64] or 'search'
    return label


@contextmanager
def database(*,wait_for_reads=False):
    if not MYSQL_ENABLED:raise RuntimeError('MYSQL_HOST is required for the relational application')
    from mysql_store import connect
    db = connect(read_timeout=None) if wait_for_reads else connect()
    try:
        with db:
            yield db
    finally:
        db.close()


def create_collection(db, tags, rating, created, deleted=None):
    grouped = 'query_key' in {r[1] for r in db.execute('PRAGMA table_info(collections)')}
    if grouped and deleted is None:
        existing = db.execute('SELECT id FROM collections WHERE query_key=? AND rating=? AND deleted_at IS NULL',(query_key(tags),rating)).fetchone()
        if existing:
            return existing[0]
    base = search_folder(0, tags)
    folder = base
    suffix = 1
    while db.execute('SELECT 1 FROM collections WHERE folder_name=?', (folder,)).fetchone():
        suffix += 1
        folder = f'{base}_{suffix}'
    db.raw_execute('INSERT IGNORE INTO library_folders(query_key,folder_name) VALUES(%s,%s)',(query_key(tags),folder))
    gid = db.execute('INSERT INTO collections(tags,rating,created,folder_name,deleted_at) VALUES (?,?,?,?,?)',
                     (tags,rating,created,folder,deleted)).lastrowid
    if grouped:
        register_collection(db,db.execute('SELECT * FROM collections WHERE id=?',(gid,)).fetchone())
    return gid



from mysql_store import startup
startup()


def get_source(db, source_id, require_enabled=False):
    row = db.execute('SELECT * FROM sources WHERE id=?', (source_id,)).fetchone()
    if not row:
        raise ValueError('Site profile not found.')
    client = source_client(db,row)
    if client.config.get('credential_error'):
        raise ValueError(client.config['credential_error'])
    if require_enabled and not client.enabled:
        raise ValueError('This site is disabled. Enable it under Sites first.')
    return client


def display_source(db, source_id):
    """Saved-result display needs site metadata, never credentials or API pacing."""
    row = db.execute('SELECT * FROM sources WHERE id=?',(source_id,)).fetchone()
    if not row:
        raise ValueError('Site profile not found.')
    return BooruSource(dict(row))


def source_client(db,row,config=None,peers=None):
    source_id = row['id']
    client = BooruSource(
        dict(db.source_config(source_id) if config is None else config, id=source_id, name=row['name'], url=row['url'],
             api=row['api'], enabled=bool(row['enabled']) and row['deleted_at'] is None),
        refresh_sankaku=lambda rejected, timeout: refresh_sankaku_session(source_id, rejected, timeout),
    )
    client.selected_min_delay = client.min_delay
    client.min_delay = max([client.min_delay] + [float(delay) for _,delay in (group_sources(db,row['id']) if peers is None else peers) if delay is not None])
    return client


def refresh_sankaku_session(source_id, rejected, timeout):
    # Another request may already have exchanged this refresh token and saved its replacement.
    with file_lock(f'sankaku-session-{source_id}'):
        with database() as db:
            client = get_source(db, source_id)
        ref = client.config.get('credential_ref')
        if not client.can_refresh_sankaku or not ref:
            raise ValueError('Sankaku session settings changed. Check the saved connection under Sites.')
        if client.sankaku_token != rejected and not client.sankaku_token_expired(client.sankaku_token):
            return client.sankaku_token
        access, cookie = client.exchange_sankaku_token(timeout)
        try:
            save_sankaku_session(ref, access, cookie)
        except OSError:
            raise ValueError('Could not save the renewed Sankaku session. Check credential storage under the downloader.') from None
        return access


def destination(value, create=False):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('Choose a default download folder in Settings first.')
    path = Path(value)
    if not path.is_absolute():
        raise ValueError('Use an absolute container folder under ' + str(ROOT))
    path = path.resolve()
    if path != ROOT and ROOT not in path.parents:
        raise ValueError('The download folder must stay under ' + str(ROOT))
    if not ROOT.is_dir():
        raise ValueError('The download mount is unavailable.')
    if create:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ('.write-test-' + os.urandom(8).hex())
        try:
            with probe.open('xb') as handle:
                handle.write(b'')
        finally:
            probe.unlink(missing_ok=True)
    return path



def search_display_name(search):
    labels={'sfw':'SFW','s':'SFW','sketchy':'Sketchy','q':'Sketchy','nsfw':'NSFW','e':'NSFW'}
    rating=search['rating'] or ''
    selection=' + '.join(labels.get(value,value) for value in rating.split(',') if value) if rating else 'All ratings'
    return search['tags']+' ('+selection+')'


def read_setting(db, key, default=''):
    row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
    return row[0] if row else default


def crawl_pending(db, search_id):
    return db.execute("SELECT 1 FROM jobs WHERE search_id=? AND kind='crawl' AND status IN ('queued','running') LIMIT 1", (search_id,)).fetchone() is not None


def add_job(db, kind, search_id, payload, total):
    if kind == 'crawl' and crawl_pending(db, search_id):
        raise ValueError('This search is already queued or running.')
    job = db.create_job(kind, search_id, payload, total)
    WAKE.set()
    return job


def positive(value, maximum):
    number = int(value)
    if not 1 <= number <= maximum:
        raise ValueError(f'Enter a number between 1 and {maximum}.')
    return number


@app.before_request
def same_origin():
    if (request.view_args and 'sid' in request.view_args
            and request.endpoint not in {'restore_search', 'posts_page', 'posts_count'}):
        with database() as db:
            if not db.execute('SELECT 1 FROM searches WHERE id=? AND deleted_at IS NULL', (request.view_args['sid'],)).fetchone():
                abort(404)
    if request.method == 'POST':
        if not request.is_json:
            abort(415)
        origin = request.headers.get('Origin')
        if origin and urlparse(origin).netloc != request.host:
            abort(403)


@app.errorhandler(Deferred)
def rate_limit_response(exc):
    return jsonify(error='Site rate limit: please wait before retrying.'),503,{'Retry-After':str(max(1,math.ceil(exc.until-time.time()))),'X-Preview-Busy':'1'}


@app.errorhandler(ValueError)
def bad_input(exc):
    return jsonify(error=str(exc)), 400


@app.errorhandler(tag_index.PlanningTimeout)
def saved_tag_lookup_timeout(exc):
    return jsonify(error='The saved-tag lookup timed out. Please retry.'), 503


@app.errorhandler(OSError)
def io_error(exc):
    return jsonify(error=str(exc)), 400


@app.get('/')
def index():
    return send_from_directory(app.static_folder, 'index.html')


@app.get('/api/health')
def health():
    with database() as db:
        db.execute('SELECT 1').fetchone()
    return jsonify(ok=True)


@app.post('/api/sources')
@app.post('/api/sources/<int:source_id>')
def save_source(source_id=None):
    body = request.get_json()
    if not isinstance(body, dict):
        raise ValueError('Expected a site configuration object.')
    allowed = ('name', 'url', 'api', 'api_url', 'api_path', 'post_path', 'file_hosts', 'download_subdir',
               'user_agent', 'min_delay', 'download_interval', 'requires_credentials', 'enabled',
               'mapping', 'query_aliases', 'extra_params', 'response_path', 'auth_mode', 'api_key_name',
               'query_param', 'page_param', 'limit_param', 'page_base')
    reset_count = 0
    with file_lock(f'sankaku-session-{source_id}'), database() as db:
        db.execute('BEGIN IMMEDIATE')
        if source_id and db.execute('SELECT deleted_at FROM sources WHERE id=?',(source_id,)).fetchone() and db.execute('SELECT deleted_at FROM sources WHERE id=?',(source_id,)).fetchone()[0] is not None:
            raise ValueError('This site was removed. Restore it before editing.')
        old = get_source(db, source_id) if source_id else None
        config = dict(old.config) if old else {}
        config.update({key: body[key] for key in allowed if key in body})
        if old:
            config.setdefault('query_aliases', old.query_aliases)
        if not source_id and 'download_subdir' not in body:
            config['download_subdir'] = urlparse(str(config.get('url', ''))).hostname or 'site'
        if body.get('clear_credentials'):
            for key in ('username', 'api_key', 'cookie'):
                config.pop(key, None)
        for key in ('username', 'api_key', 'cookie'):
            if body.get(key):
                config[key] = str(body[key])
        client = BooruSource(config)
        if old and old.api == client.api == 'eshuushuu' and old.query_aliases != client.query_aliases:
            searches = db.raw_execute('''SELECT s.id, s.tags,
                    (s.complete=1 OR s.page_offset>0 OR s.cursor IS NOT NULL
                     OR EXISTS (SELECT 1 FROM crawl_refresh_checkpoints r WHERE r.search_id=s.id)) AS has_progress,
                    EXISTS (SELECT 1 FROM jobs j WHERE j.search_id=s.id AND j.kind='crawl'
                            AND j.status IN ('queued','running')) AS busy
                FROM collection_sources s WHERE s.source_id=%s''', (source_id,)).fetchall()
            changed = [(sid, has_progress, busy) for sid, tags, has_progress, busy in searches
                       if old.eshuushuu_query(tags) != client.eshuushuu_query(tags)]
            if any(busy for _, _, busy in changed):
                raise ValueError('Stop the queued or running E-Shuushuu crawls for the changed searches before saving.')
            reset_ids = [sid for sid, has_progress, _ in changed if has_progress]
            if reset_ids:
                if body.get('reset_alias_crawl_positions') is not True:
                    raise ValueError('Select “Reset crawl positions for changed aliases” to save. Saved posts are kept.')
                placeholders = ','.join('%s' for _ in reset_ids)
                db.raw_execute(f"""UPDATE collection_sources SET `cursor`=NULL, page_offset=0,
                    page_signature='', complete=0 WHERE id IN ({placeholders})""", reset_ids)
                db.raw_execute(f'DELETE FROM crawl_refresh_checkpoints WHERE search_id IN ({placeholders})', reset_ids)
                # Preserve job history while preventing retries from reusing a superseded crawl.
                db.raw_execute(f"""UPDATE jobs SET status='cleared' WHERE search_id IN ({placeholders})
                    AND kind='crawl' AND status IN ('error','stopped')""", reset_ids)
                reset_count = len(reset_ids)
        if old and old.api_url != client.api_url:
            if not body.get('api_key'):
                config.pop('api_key', None)
            if not body.get('cookie'):
                config.pop('cookie', None)
        if not source_id:
            duplicate = db.execute('SELECT id FROM sources WHERE url=? AND api=? AND deleted_at IS NULL', (client.url, client.api)).fetchone()
            if duplicate:
                raise ValueError('That website and API software already have a saved site. Select it under Edit saved site.')
        config.update(name=client.name, url=client.url, api=client.api, api_url=client.api_url,
                      file_hosts=client.file_hosts, download_subdir=client.subdir,
                      mapping={**client.mapping, **{ESHUUSHUU_ALIAS_PREFIX + key: value
                                                    for key, value in client.query_aliases.items()}})
        config.pop('last_test', None)
        source_id = db.save_source(source_id, config)
        if old and (old.url != client.url or old.api != client.api or old.api_url != client.api_url):
            db.execute('DELETE FROM source_checks WHERE source_id=?', (source_id,))
        if not client.enabled:
            db.execute("UPDATE jobs SET cancel=1,status=CASE WHEN status='queued' THEN 'stopped' ELSE status END WHERE status IN ('queued','running') AND search_id IN (SELECT id FROM searches WHERE source_id=?)", (source_id,))
    return jsonify(id=source_id, reset_alias_crawl_positions=reset_count)


@app.post('/api/sources/<int:source_id>/remove')
def remove_source(source_id):
    with file_lock(f'sankaku-session-{source_id}'), database() as db:
        db.execute('BEGIN IMMEDIATE')
        get_source(db,source_id)
        db.raw_execute("""UPDATE sources SET deleted_at=COALESCE(deleted_at,UTC_TIMESTAMP(6)),enabled=0,
          api_url=NULL,api_path=NULL,download_subdir=NULL,user_agent=NULL,min_delay=NULL,
          download_interval=NULL,requires_credentials=NULL,auth_mode=NULL,api_key_name=NULL,
          response_path=NULL,query_param=NULL,page_param=NULL,limit_param=NULL,page_base=NULL,
          notes=NULL,credential_ref=NULL WHERE id=%s""",(source_id,))
        db.execute("UPDATE jobs SET cancel=1,status=CASE WHEN status='queued' THEN 'stopped' ELSE status END WHERE status IN ('queued','running') AND search_id IN (SELECT id FROM searches WHERE source_id=?)",(source_id,))
        default = db.raw_execute('SELECT value FROM settings WHERE `key`=%s',('default_source_id',)).fetchone()
        if default and default[0]==str(source_id):
            replacement = db.raw_execute('SELECT id FROM sources WHERE deleted_at IS NULL ORDER BY id LIMIT 1').fetchone()
            if replacement:
                db.raw_execute('UPDATE settings SET value=%s WHERE `key`=%s',(str(replacement[0]),'default_source_id'))
            else:
                db.raw_execute('DELETE FROM settings WHERE `key`=%s',('default_source_id',))
        for table in ('source_allowed_hosts','source_field_mappings','source_options','source_checks','source_runtime'):
            db.raw_execute(f'DELETE FROM {table} WHERE source_id=%s',(source_id,))
    delete_site_credential_files(source_id)
    return jsonify(ok=True,archived=True)


def delete_site_credential_files(source_id):
    import shutil
    credential_root = Path(os.environ.get('BOORU_CREDENTIAL_DIR','/run/booru-credentials'))
    if credential_root.is_dir():
        for directory in credential_root.iterdir():
            if re.fullmatch(rf'source-{source_id}-[0-9a-f]{{32}}',directory.name):
                shutil.rmtree(directory)


def cleanup_archived_source(db, source_id):
    """Remove operational records after active workers have stopped."""
    active = db.raw_execute("""SELECT 1 FROM jobs j JOIN collection_sources s ON s.id=j.search_id
      WHERE s.source_id=%s AND j.status='running' LIMIT 1""",(source_id,)).fetchone()
    if active:
        return
    jobs = [row[0] for row in db.raw_execute("""SELECT j.id FROM jobs j JOIN collection_sources s ON s.id=j.search_id
      WHERE s.source_id=%s ORDER BY j.id LIMIT 500""",(source_id,)).fetchall()]
    if jobs:
        db.raw_execute('DELETE FROM jobs WHERE id IN ('+','.join(['%s']*len(jobs))+')',jobs)
        return
    for table in ('source_tags','tag_aliases','source_allowed_hosts','source_field_mappings','source_options','source_checks'):
        if db.raw_execute(f'DELETE FROM {table} WHERE source_id=%s LIMIT 1000',(source_id,)).rowcount:
            return
    db.raw_execute('DELETE FROM source_runtime WHERE source_id=%s',(source_id,))


def archived_source_cleanup_worker():
    while True:
        try:
            with database() as db:
                sources = [row[0] for row in db.raw_execute('SELECT id FROM sources WHERE deleted_at IS NOT NULL AND enabled=0 ORDER BY id').fetchall()]
                for source_id in sources:
                    cleanup_archived_source(db,source_id)
                    delete_site_credential_files(source_id)
        except Exception as exc:
            app.logger.exception('Archived site cleanup failed: %s',exc)
        time.sleep(2)


@app.post('/api/sources/<int:source_id>/restore')
def restore_source(source_id):
    with database() as db:
        get_source(db,source_id)
        db.execute('UPDATE sources SET deleted_at=NULL WHERE id=?',(source_id,))
    return jsonify(ok=True)


@app.post('/api/sources/<int:source_id>/test')
def test_source(source_id):
    with database() as db:
        client = get_source(db, source_id)
        delay = client.min_delay
    query = '' if client.api == 'animepictures' else 'Landscape' if client.api == 'zerochan' else 'safety:safe' if client.api == 'szurubooru' else 'safe' if client.api == 'philomena' else '*' if client.api in ('eshuushuu', 'zerochan', 'shimmie', 'json', 'unconfigured') else 'rating:g' if client.api == 'danbooru' else 'rating:safe' if client.api == 'gelbooru' else 'rating:s'
    try:
        records = client.fetch(query, limit=1, delay=delay,
                               before_request=lambda: pace_search(delay, source_id), retries=1, timeout=15)
        nsfw = False
        nsfw_note = ' NSFW access is unverified.'
        from adapters import SAFE_SITES
        if urlparse(client.url).hostname in SAFE_SITES:
            nsfw_note = ' SFW-only source; NSFW is not offered.'
        elif client.rating_labels and client.api != 'eshuushuu':
            try:
                sample = client.fetch('nude' if client.api == 'animepictures' else '*', limit=1, rating='nsfw', delay=delay,
                                      before_request=lambda: pace_search(delay,source_id),retries=1,timeout=15)
                nsfw = any(client.rating_directory(post.get('rating')) == 'nsfw' and post.get('file_url') and client.valid_file_url(post['file_url']) for post in sample)
                nsfw_note = ' NSFW metadata and an original URL are accessible.' if nsfw else ' NSFW access not confirmed: no accessible matching original was returned.'
            except Exception:
                nsfw_note = ' NSFW access was not confirmed; check account permissions or site restrictions.'
        result = dict(ok=True, message=f'Connected. {len(records)} sample post(s) returned.'+nsfw_note,
                      checked_at=time.time(),nsfw_available=nsfw)
    except Exception as exc:
        result = dict(ok=False, message=str(exc)[:300], checked_at=time.time())
    with database() as db:
        db.save_source_check(source_id,result)
    return jsonify(result)


@app.post('/api/settings')
def settings():
    body = request.get_json()
    path = body.get('default_path', '').strip()
    if path:
        destination(path, create=True)
    delay = float(body.get('delay', 2))
    if not math.isfinite(delay) or not 0 <= delay <= 6000:
        raise ValueError('File request rate must be between 0.01 and 60,000 per minute, or 0 for no manual limit.')
    with database() as db:
        for key, value in [('default_path', path), ('delay', str(delay))]:
            db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', (key, value))
    return jsonify(ok=True)


@app.post('/api/searches')
def new_search():
    body = request.get_json()
    tags = str(body.get('tags', '')).strip()
    if not tags or len(tags) > 512:
        raise ValueError('Enter search tags (up to 512 characters).')
    if any(tag.startswith(('id:', 'order:', 'sort:')) for tag in tags.split()):
        raise ValueError('ID and ordering operators are reserved for resumable searches.')
    batches = positive(body.get('batches', 10), 1000)
    with database() as db:
        source_ids = body['source_ids'] if 'source_ids' in body else [body.get('source_id') or int(read_setting(db, 'default_source_id', '1'))]
        if not isinstance(source_ids, list) or not source_ids or len(source_ids) > 100 or any(type(i) is not int for i in source_ids):
            raise ValueError('Choose one or more sites.')
        source_ids = list(dict.fromkeys(source_ids))
        ratings = body.get('ratings')
        if ratings is not None:
            if not isinstance(ratings,list) or not ratings or any(r not in ('any','sfw','sketchy','nsfw') for r in ratings):
                raise ValueError('Choose one or more valid rating groups.')
            rating = '' if 'any' in ratings else ','.join(r for r in ('sfw','sketchy','nsfw') if r in ratings)
        else:
            rating = str(body.get('rating') or '')
            if rating not in ('', 'sfw', 'sketchy', 'nsfw'):
                raise ValueError('Choose a valid rating group.')
        clients,unavailable=prepare_sites(db,source_ids,get_source,tags=tags,rating=rating)
        tag_checks = [
            cid for cid in source_ids if cid not in unavailable and clients[cid].api == 'eshuushuu'
            and not db.raw_execute('''SELECT 1 FROM collection_sources s
                JOIN collections c ON c.id=s.collection_id
                WHERE c.active_query=%s AND c.rating=%s AND s.source_id=%s
                  AND s.deleted_at IS NULL''', (query_key(tags), rating, cid)).fetchone()
        ]

    # Resolve site tags before taking the dispatcher lock or creating search rows.
    deadline = time.monotonic() + 20

    def check_tag_lookup_deadline():
        if time.monotonic() >= deadline:
            raise ValueError('Tag validation took too long. Try adding this site again.')

    for cid in tag_checks:
        try:
            clients[cid].resolve_eshuushuu_tags(tags, before_request=check_tag_lookup_deadline,
                                               retries=1, timeout=8)
        except (ValueError, OSError) as exc:
            unavailable[cid] = str(exc) if isinstance(exc, ValueError) else 'Could not check site tags.'
        except Deferred:
            unavailable[cid] = 'Site rate limit delayed tag validation. Try adding this site again.'

    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        if tag_checks:
            ready_ids = [sid for sid in source_ids if sid not in unavailable]
            current_clients, newly_unavailable = prepare_sites(db, ready_ids, get_source, tags=tags, rating=rating)
            clients.update(current_clients)
            unavailable.update(newly_unavailable)
        skipped=[dict(source_id=sid,site=clients[sid].name,reason=reason) for sid,reason in unavailable.items()]
        source_ids=[sid for sid in source_ids if sid not in unavailable]
        if not source_ids:
            raise ValueError('No selected sites are ready: '+ '; '.join(item['site']+': '+item['reason'] for item in skipped))
        gid = create_collection(db, tags, rating, time.time())
        searches, jobs = [], []
        parent = db.execute('SELECT * FROM collections WHERE id=?',(gid,)).fetchone()
        for source_id in source_ids:
            existing = db.execute('SELECT * FROM searches WHERE collection_id=? AND source_id=? ORDER BY deleted_at IS NOT NULL,id LIMIT 1',(gid,source_id)).fetchone()
            if existing:
                sid = existing['id']
                if existing['deleted_at'] is not None:
                    db.execute('UPDATE searches SET deleted_at=NULL WHERE id=?',(sid,))
                    if not existing['complete']:
                        jobs.append(add_job(db,'crawl',sid,{'batches':batches},batches))
                searches.append(sid)
                continue
            sid = db.execute('INSERT INTO searches(tags,source_id,rating,created,collection_id) VALUES (?,?,?,?,?)',
                             (parent['tags'], source_id, rating, time.time(), gid)).lastrowid
            jobs.append(add_job(db, 'crawl', sid, {'batches': batches}, batches))
            searches.append(sid)
    return jsonify(id=searches[0], collection_id=gid, ids=searches, jobs=jobs, skipped=skipped)


def scoped_searches(db, sid=None, gid=None, include_deleted=False):
    if gid is not None:
        parent = db.execute('SELECT * FROM collections WHERE id=?', (gid,)).fetchone()
        if not parent or (not include_deleted and parent['deleted_at'] is not None):
            abort(404)
        rows = db.execute('SELECT * FROM searches WHERE collection_id=?' + ('' if include_deleted else ' AND deleted_at IS NULL'), (gid,)).fetchall()
    else:
        rows = db.execute('SELECT * FROM searches WHERE id=?' + ('' if include_deleted else ' AND deleted_at IS NULL'), (sid,)).fetchall()
    if not rows:
        abort(404)
    return rows


def queue_saved_crawls(db, searches, clients, batches, refresh, unavailable):
    # Call under the dispatcher lock so the pending check and enqueue are serialized.
    jobs, skipped = [], []
    if not searches:
        return jobs, skipped
    search_ids = [search['id'] for search in searches]
    placeholders = ','.join('?' for _ in search_ids)
    # Read both checkpoints and pending jobs together so a finishing check cannot
    # leave us with stale refresh progress and a job that looks idle.
    states = db.execute(f"""SELECT s.id,s.source_id,s.complete,
          r.search_id IS NOT NULL AS refresh_pending,
          EXISTS(SELECT 1 FROM jobs j WHERE j.search_id=s.id AND j.kind='crawl'
                 AND j.status IN ('queued','running')) AS busy
        FROM searches s LEFT JOIN crawl_refresh_checkpoints r ON r.search_id=s.id
        WHERE s.id IN ({placeholders}) ORDER BY s.id""", search_ids).fetchall()
    for search in states:
        sid, source_id = search['id'], search['source_id']
        resume_refresh = bool(refresh or search['refresh_pending'])
        reason = 'already running' if search['busy'] else unavailable.get(source_id)
        if not reason and search['complete'] and not resume_refresh:
            reason = 'exhausted'
        if reason:
            skipped.append(dict(search_id=sid, site=clients[source_id].name, reason=reason))
            continue
        jobs.append(db.create_job('crawl', sid, {'batches': batches, 'refresh': resume_refresh}, batches))
    return jobs, skipped


@app.post('/api/collections/<int:gid>/resume')
@app.post('/api/searches/<int:sid>/resume')
def resume(sid=None, gid=None):
    body = request.get_json()
    batches = positive(body.get('batches', 10), 1000)
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        searches = scoped_searches(db, sid, gid)
        clients,unavailable=prepare_sites(db,{s['source_id'] for s in searches},get_source)
        jobs, skipped = queue_saved_crawls(db, searches, clients, batches, body.get('restart'), unavailable)
    if jobs:
        WAKE.set()
    return jsonify(jobs=jobs, queued=len(jobs), skipped=skipped)


@app.post('/api/searches/crawl-by-site')
def crawl_saved_searches_by_site():
    body = request.get_json()
    if not isinstance(body, dict):
        raise ValueError('Choose sites and a crawl mode.')
    source_ids = body.get('source_ids')
    if (not isinstance(source_ids, list) or not 1 <= len(source_ids) <= 100
            or any(type(i) is not int or i < 1 for i in source_ids)):
        raise ValueError('Choose between 1 and 100 sites.')
    source_ids = list(dict.fromkeys(source_ids))
    batches = body.get('batches', 10)
    if type(batches) is not int:
        raise ValueError('Enter a whole number of batches.')
    batches = positive(batches, 1000)
    mode = body.get('mode', 'resume')
    if mode not in ('resume', 'refresh'):
        raise ValueError('Choose Resume from saved progress or Check for newer posts.')
    placeholders = ','.join('?' for _ in source_ids)
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        clients,unavailable=prepare_sites(db,source_ids,get_source)
        searches = db.execute(f'''SELECT s.id
          FROM searches s JOIN collections c ON c.id=s.collection_id
          WHERE s.source_id IN ({placeholders}) AND s.deleted_at IS NULL AND c.deleted_at IS NULL
          ORDER BY s.id''', source_ids).fetchall()
        jobs, skipped = queue_saved_crawls(db, searches, clients, batches, mode == 'refresh', unavailable)
    if jobs:
        WAKE.set()
    return jsonify(jobs=jobs, queued=len(jobs), skipped=skipped)


@app.post('/api/collections/<int:gid>/delete')
@app.post('/api/searches/<int:sid>/delete')
def delete_search(sid=None, gid=None):
    search_ids = []
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        rows = scoped_searches(db,sid,gid)
        search_ids = [row['id'] for row in rows]
        stamp = time.time()
        if gid is not None:
            db.execute('UPDATE collections SET deleted_at=? WHERE id=?', (stamp,gid))
        for row in rows:
            db.execute('UPDATE searches SET deleted_at=? WHERE id=?', (stamp,row['id']))
            bulk_downloads.remove_search(db, row['id'])
            db.execute("UPDATE jobs SET cancel=1,status=CASE WHEN status='queued' THEN 'stopped' ELSE status END WHERE search_id=? AND status IN ('queued','running')", (row['id'],))
    purge_search.request(PURGE_DIR, search_ids)
    return jsonify(ok=True, purging=True)


def search_purge_worker():
    PURGE_DIR.mkdir(parents=True, exist_ok=True)
    while True:
        markers = list(PURGE_DIR.glob('*.pending'))
        if markers:
            marker = markers[0]
            try:
                search_id = int(marker.stem)
                with database() as db:
                    done = purge_search.step(db, search_id)
                if done:
                    marker.unlink(missing_ok=True)
            except Exception as exc:
                app.logger.exception('Search purge failed for %s: %s', marker.name, exc)
        time.sleep(0.25 if markers else 2)


@app.post('/api/collections/<int:gid>/restore')
@app.post('/api/searches/<int:sid>/restore')
def restore_search(sid=None, gid=None):
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        rows = scoped_searches(db,sid,gid,include_deleted=True)
        if any(purge_search.pending(PURGE_DIR,row['id']).exists() for row in rows):
            raise ValueError('This search is being permanently removed and cannot be restored.')
        restored_gid = gid if gid is not None else rows[0]['collection_id']
        restored_parent = db.execute('SELECT * FROM collections WHERE id=?',(restored_gid,)).fetchone()
        collision = db.execute('SELECT id FROM collections WHERE query_key=? AND rating=? AND deleted_at IS NULL AND id!=?',
                               (query_key(restored_parent['tags']),restored_parent['rating'],restored_gid)).fetchone()
        if collision:
            db.defer_active_keys=True
            db.raw_execute('UPDATE collections SET active_query=NULL WHERE query_key=%s AND rating=%s',(query_key(restored_parent['tags']),restored_parent['rating']))
            db.raw_execute('UPDATE collection_sources s JOIN collections c ON c.id=s.collection_id SET s.active_collection=NULL WHERE c.query_key=%s AND c.rating=%s',(query_key(restored_parent['tags']),restored_parent['rating']))
            db.execute("DELETE FROM settings WHERE key='shared_query_collections_v1'")
        if gid is not None:
            stamp = db.execute('SELECT deleted_at FROM collections WHERE id=?',(gid,)).fetchone()[0]
            db.execute('UPDATE collections SET deleted_at=NULL WHERE id=?',(gid,))
            # Do not restore children that had been independently removed earlier.
            db.execute('UPDATE searches SET deleted_at=NULL WHERE collection_id=? AND deleted_at=?',(gid,stamp))
        else:
            db.execute('UPDATE searches SET deleted_at=NULL WHERE id=?',(sid,))
            db.execute('UPDATE collections SET deleted_at=NULL WHERE id=?',(rows[0]['collection_id'],))
        if collision:
            migrate_library_groups(db)
            db.raw_execute('UPDATE collections SET active_query=IF(deleted_at IS NULL,query_key,NULL)')
            db.raw_execute('UPDATE collection_sources SET active_collection=IF(deleted_at IS NULL,collection_id,NULL)')
            db.defer_active_keys=False
    return jsonify(ok=True)


def refresh_expiring_media(record_id, client, post, field, force=False):
    if client.api != 'sankaku':
        return post
    def expired(value):
        params = parse_qs(urlparse(value or '').query)
        expires = params.get('expires') or params.get('e')
        return bool(expires and expires[0].isdigit() and int(expires[0]) <= time.time()+30)
    if not force and not expired(post.get(field)):
        return post
    with file_lock('sankaku-media-'+str(record_id)):
        with database() as db:
            row = db.execute('SELECT * FROM post_records WHERE id=?',(record_id,)).fetchone()
            cached = post_value(row)
        if (not force or cached.get(field) != post.get(field)) and not expired(cached.get(field)):
            return cached
        lookup = 'md5:'+post['md5'] if re.fullmatch(r'[a-fA-F0-9]{32}',post.get('md5') or '') else 'id_range:'+str(post['id'])
        fresh = client.fetch(lookup, limit=1, delay=0, retries=1, timeout=20,
                             before_request=lambda: pace_search(client.min_delay,client.id))
        match = next((p for p in fresh if str(p['id']) == str(post['id'])),None)
        if not match:
            raise ValueError('Sankaku no longer provides this post. Open its source page to check access.')
        cached.update(match)
        with database() as db:
            db.save_post(cached,client.id,record_id=record_id)
        return cached


@app.get('/api/saved-posts/lookup')
def saved_post_lookup():
    remote_id=request.args.get('remote_id','').strip()
    job_text=request.args.get('job_id','').strip()
    if not remote_id and not job_text:
        raise ValueError('Enter a remote post ID or download job number.')
    if len(remote_id)>128 or (job_text and (not job_text.isdigit() or len(job_text)>19)):
        raise ValueError('Enter a valid remote post ID or download job number.')
    with database() as db:
        job=None
        if job_text:
            job=db.execute("""SELECT j.id,j.kind,j.status,j.message,j.created,j.search_id,j.download_post_id,
                s.tags,s.source_id,src.name AS site_name,p.remote_id,p.post_url,p.id AS post_record_id
                FROM jobs j JOIN searches s ON s.id=j.search_id JOIN sources src ON src.id=s.source_id
                LEFT JOIN posts p ON p.id=j.download_post_id WHERE j.id=?""",(int(job_text),)).fetchone()
        if remote_id:
            rows=db.execute("""SELECT p.*,p.id AS record_id,MIN(s.id) AS search_id,src.name AS site_name,src.id AS source_id,
                src.url,src.api,src.post_path,
                EXISTS(SELECT 1 FROM post_media saved_media JOIN media_files saved_link ON saved_link.media_id=saved_media.id JOIN file_locations saved_location ON saved_location.file_id=saved_link.file_id WHERE saved_media.post_id=p.id AND saved_location.status='present') AS downloaded,
                EXISTS(SELECT 1 FROM jobs j WHERE j.kind='download' AND j.status IN ('queued','running') AND j.download_post_id=p.id) AS queued
                FROM posts p JOIN matches m ON m.post_id=p.id JOIN searches s ON s.id=m.search_id
                JOIN sources src ON src.id=p.source_id JOIN collections c ON c.id=s.collection_id
                WHERE p.remote_id=? AND s.deleted_at IS NULL AND c.deleted_at IS NULL
                GROUP BY p.id ORDER BY p.first_seen_at DESC LIMIT 100""",(remote_id,)).fetchall()
        else:
            rows=[]
        found=[]
        for row in rows:
            value=post_value(row);base=(row['url'] or '').rstrip('/');path=row['post_path'] or '/post/show/'
            value['rating'] = site_post_rating(row['api'], row['url']) or value['rating']
            found.append(dict(value,record_id=row['record_id'],search_id=row['search_id'],source_id=row['source_id'],
                site_name=row['site_name'],post_url=base+path+str(value['id']),downloaded=bool(row['downloaded']),queued=bool(row['queued'])))
    return jsonify(posts=found,job=dict(job) if job else None,job_found=bool(job))


@app.get('/api/collections/<int:gid>/export.<fmt>')
@app.get('/api/searches/<int:sid>/export.<fmt>')
def export(fmt, sid=None, gid=None):
    if fmt not in ('json', 'csv'):
        abort(404)
    with database() as db:
        scoped_searches(db,sid,gid)
    def records():
        with database() as db:
            children = scoped_searches(db,sid,gid)
            ids = [row['id'] for row in children]
            slots = ','.join('?' for _ in ids)
            for row in db.execute(f'SELECT p.* FROM post_records p JOIN matches m ON m.post_id=p.id WHERE m.search_id IN ({slots}) ORDER BY p.sort_key DESC,p.id DESC',ids):
                client = get_source(db,row['source_id'])
                post = post_value(row)
                post['rating'] = client.default_post_rating or post['rating']
                post['post_url'] = client.post_url(post['id'])
                post['site'] = client.name
                post['site_url'] = client.url
                yield post
    def generate():
        if fmt == 'json':
            yield '['
            first = True
            for post in records():
                yield ('' if first else ',') + json.dumps(post, ensure_ascii=False)
                first = False
            yield ']'
        else:
            stream = io.StringIO()
            writer = csv.DictWriter(stream, ['site', 'site_url'] + FIELDS, extrasaction='ignore')
            writer.writeheader()
            yield '\ufeff' + stream.getvalue()
            for post in records():
                stream.seek(0)
                stream.truncate()
                writer.writerow({k: "'"+v if isinstance(v, str) and v.startswith(('=', '+', '-', '@', '\t', '\r')) else v for k,v in post.items()})
                yield stream.getvalue()
    return Response(generate(), mimetype='application/json' if fmt == 'json' else 'text/csv',
                    headers={'Content-Disposition': f"attachment; filename={'collection-'+str(gid) if gid else 'search-'+str(sid)}.{fmt}"})


@app.post('/api/collections/<int:gid>/download')
@app.post('/api/searches/<int:sid>/download')
def queue_downloads(sid=None, gid=None):
    body = request.get_json()
    if not isinstance(body, dict):
        raise ValueError('Send download options as an object.')
    ids = body.get('ids')
    if ids is None:
        return submit_bulk_download(sid, gid)
    if not isinstance(ids,list) or len(ids)>1000 or any(type(i) is not int for i in ids):
        raise ValueError('Select up to 1,000 posts per request.')
    chosen = set(ids)
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        searches = scoped_searches(db,sid,gid)
        folder = destination(read_setting(db,'default_path'),create=True)
        jobs=[]
        linked=0
        seen=set()
        for search in searches:
            client = get_source(db,search['source_id'])
            if not client.enabled:
                continue
            parent = db.execute('SELECT tags,folder_name FROM collections WHERE id=?',(search['collection_id'],)).fetchone()
            if not chosen:
                continue
            params=[search['id'], *chosen]
            selection=' AND m.post_id IN ('+','.join('?' for _ in chosen)+')'
            available=db.execute("""SELECT m.post_id,
              EXISTS(SELECT 1 FROM downloads d WHERE d.post_id=m.post_id) AS saved,
              EXISTS(SELECT 1 FROM jobs j WHERE j.kind='download' AND j.status IN ('queued','running')
                AND j.download_post_id=m.post_id) AS pending
              FROM matches m WHERE m.search_id=?"""+selection+' ORDER BY m.post_id DESC',params).fetchall()
            for row in available:
                pid=row['post_id']
                if pid in seen:
                    continue
                seen.add(pid)
                if row['saved']:
                    linked+=1
                    continue
                if not row['pending']:
                    jobs.append(add_job(db,'download',search['id'],dict(id=pid,folder=str(folder),collection_name=shared_folder(db,parent),source_subdir=client.subdir or urlparse(client.url).hostname),1))
    return jsonify(queued=len(jobs),linked=linked)


def submit_bulk_download(sid, gid):
    with database() as db:
        configured_folder = read_setting(db, 'default_path')
    folder = str(destination(configured_folder, create=True))
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        searches = scoped_searches(db, sid, gid)
        collection_id = searches[0]['collection_id']
        parent = db.execute('SELECT * FROM collections WHERE id=? AND deleted_at IS NULL', (collection_id,)).fetchone()
        if not parent:
            abort(404)
        request_id, reused = bulk_downloads.submit(
            db, collection_id, sid, search_display_name(parent if gid is not None else searches[0]),
            folder, shared_folder(db, parent), searches,
        )
    bulk_downloads.WAKE.set()
    return jsonify(bulk_download_id=request_id, reused=reused), 202


@app.post('/api/bulk-downloads/<int:request_id>/cancel')
def cancel_bulk_download(request_id):
    with database() as db:
        cancelled = bool(bulk_downloads.cancel(db, request_id))
    return jsonify(cancelled=cancelled)


@app.post('/api/jobs/<int:jid>/stop')
def stop(jid):
    with database() as db:
        db.execute("UPDATE jobs SET cancel=1,status=CASE WHEN status='queued' THEN 'stopped' ELSE status END WHERE id=? AND status IN ('queued','running')", (jid,))
    return jsonify(ok=True)


@app.post('/api/jobs/stop-downloads')
def stop_downloads():
    def start(db, through):
        cancelled = bulk_downloads.cancel(db)
        running = db.execute("""UPDATE jobs SET cancel=1
            WHERE id<=? AND kind='download' AND status='running' AND cancel=0
            ORDER BY id LIMIT ?""", (through, JOB_ACTION_BATCH)).rowcount
        return dict(cancelled_bulk=cancelled, changed=running)

    return job_action(('queued', 'running'), 'changed',
                      "cancel=1,status=CASE WHEN status='queued' THEN 'stopped' ELSE status END",
                      condition=" AND kind='download' AND (status='queued' OR cancel=0)",
                      start=start, ok=True)


@app.post('/api/jobs/clear-queue')
def clear_queue():
    return job_action(('queued',), 'cleared', "status='cleared',cancel=1,message='Removed from queue'",
                      start=lambda db, _: dict(cancelled_bulk=bulk_downloads.cancel(db)))


def job_action(statuses, count_field, assignments=None, *, condition='', start=None, apply=None, **result):
    """Commit each page independently. HTTP clients can continue from the last job ID."""
    paged = request.args.get('batch') == '1'
    body = request.get_json(silent=True) if paged else None
    cursor = body.get('cursor') if isinstance(body, dict) else None
    if cursor is None:
        after = 0
        with database() as db:
            through = db.execute('SELECT COALESCE(MAX(id),0) FROM jobs').fetchone()[0]
            if start:
                result.update(start(db, through))
                # Bulk requests already committing when the action began may have added jobs.
                through = db.execute('SELECT COALESCE(MAX(id),0) FROM jobs').fetchone()[0]
    else:
        if not isinstance(cursor, dict):
            raise ValueError('Invalid job batch cursor.')
        after, through = cursor.get('after'), cursor.get('through')
        if type(after) is not int or type(through) is not int or not 0 < after <= through < 2**63:
            raise ValueError('Invalid job batch cursor.')

    result.setdefault(count_field, 0)
    if apply:
        result['skipped'] = []
    while True:
        with database() as db:
            # Each status gets its own index range, so MySQL can stop at LIMIT
            # without sorting all queued or failed jobs on each page.
            ids = sorted(row[0] for status in statuses for row in db.execute(
                'SELECT id FROM jobs FORCE INDEX (jobs_status) WHERE status=? AND id>? AND id<=?'
                + condition + ' ORDER BY id LIMIT ?', (status, after, through, JOB_ACTION_BATCH)
            ))[:JOB_ACTION_BATCH]
            if ids and apply:
                count, skipped = apply(db, ids)
                result['skipped'].extend(skipped)
            elif ids:
                marks = ','.join('?' for _ in ids)
                states = ','.join('?' for _ in statuses)
                count = db.execute(f'UPDATE jobs SET {assignments} WHERE id IN ({marks}) AND status IN ({states})'
                                   + condition, (*ids, *statuses)).rowcount
            else:
                count = 0
        result[count_field] += count
        if count and apply:
            WAKE.set()
        more = len(ids) == JOB_ACTION_BATCH and ids[-1] < through
        if paged:
            return jsonify(**result, cursor=dict(after=ids[-1], through=through) if more else None)
        if not more:
            return jsonify(**result)
        after = ids[-1]


@app.post('/api/jobs/clear-completed')
def clear_completed():
    with database() as db:
        count = db.execute("UPDATE jobs SET status='cleared' WHERE status='done'").rowcount
    return jsonify(cleared=count)


@app.get('/api/jobs/failures')
def failures():
    page = positive(request.args.get('page', 1), 1000000)
    size = positive(request.args.get('per_page', 20), 100)
    export_all = request.args.get('all') == '1'
    kind = request.args.get('kind', '')
    if kind not in ('', 'download', 'crawl'):
        raise ValueError('Choose downloads, crawls, or all failures.')
    scope = "FROM jobs j JOIN searches s ON s.id=j.search_id WHERE j.status='error' AND s.deleted_at IS NULL"
    if kind:
        scope += ' AND j.kind=?'
    params = (kind,) if kind else ()
    with database() as db:
        total = db.execute("SELECT count(*) " + scope, params).fetchone()[0]
        pages = max(1, (total + size - 1) // size)
        page = min(page, pages)
        query = """SELECT j.id,j.kind,j.search_id,j.message,j.created,s.source_id,s.tags,
          j.download_post_id AS post_record_id,
          CASE WHEN j.kind='download' THEN (SELECT remote_id FROM posts WHERE id=j.download_post_id) END AS post_id
          """ + scope + " ORDER BY j.id DESC"
        rows = db.execute(query if export_all else query + ' LIMIT ? OFFSET ?',
                          params if export_all else (*params, size, (page-1)*size)).fetchall()
        result = []
        clients = {}
        for row in rows:
            source_id=row['source_id']
            if source_id not in clients:clients[source_id]=display_source(db,source_id)
            client=clients[source_id]
            result.append(dict(row, site_name=client.name, site_api=client.api,
                               post_url=client.post_url(row['post_id']) if row['post_id'] else None))
    return jsonify(failures=result, total=total, page=page, total_pages=pages)


def remove_skipped_post_files(db, record_id, skip_targets):
    file_ids = db.raw_execute("""
        SELECT DISTINCT mf.file_id FROM media_files mf JOIN post_media m ON m.id=mf.media_id
        WHERE m.post_id=%s ORDER BY mf.file_id
    """, (record_id,)).fetchall()
    files = []
    paths_to_delete = []
    shared = 0
    for (file_id,) in file_ids:
        # Serialize with downloads that are linking another post to this file.
        db.raw_execute('SELECT id FROM files WHERE id=%s FOR UPDATE', (file_id,)).fetchone()
        other_posts = db.raw_execute("""
            SELECT DISTINCT m.post_id FROM media_files mf JOIN post_media m ON m.id=mf.media_id
            WHERE mf.file_id=%s AND m.post_id<>%s
        """, (file_id, record_id)).fetchall()
        if skip_targets is not None and any(post_id not in skip_targets for (post_id,) in other_posts):
            raise ValueError('Shared file links changed during the skip. Retry to include the newly linked posts.')
        locations = db.raw_execute("""
            SELECT CONCAT(TRIM(TRAILING '/' FROM r.configured_path),'/',l.relative_path),l.status
            FROM file_locations l JOIN storage_roots r ON r.id=l.storage_root_id
            WHERE l.file_id=%s
        """, (file_id,)).fetchall()
        if other_posts:
            shared += sum(status == 'present' for _, status in locations)
        else:
            for stored_path, status in locations:
                if skip_targets is None and status != 'present':
                    continue
                path = destination(stored_path)
                if path == ROOT or path != Path(stored_path):
                    raise ValueError('A saved file path is unsafe. The post could not be skipped.')
                paths_to_delete.append(path)
        files.append((file_id, bool(other_posts)))

    deleted = 0
    for path in paths_to_delete:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        else:
            deleted += 1
    for file_id, shared_with_other_posts in files:
        if not shared_with_other_posts:
            db.raw_execute("""
                UPDATE file_locations SET status='missing',last_checked_at=UTC_TIMESTAMP(6)
                WHERE file_id=%s AND status='present'
            """, (file_id,))
        db.raw_execute("""
            DELETE mf FROM media_files mf JOIN post_media m ON m.id=mf.media_id
            WHERE mf.file_id=%s AND m.post_id=%s
        """, (file_id, record_id))
    return deleted, shared


@app.post('/api/posts/<int:record_id>/skip')
def skip_post(record_id):
    targets = linked_removal_posts([record_id])
    target_ids = set(targets)
    totals = dict(removed_results=0, cleared_downloads=0, stopping_downloads=0, deleted_files=0)
    removed = []
    result = None
    # Keep the starting post and bridge posts linked until their descendants have been handled.
    for target in reversed(targets):
        try:
            result = skip_saved_post(target, skip_targets=target_ids)
        except (OperationalError, OSError, ValueError) as error:
            app.logger.warning('Linked skip interrupted at post %s', target)
            message = str(error) if isinstance(error, ValueError) else 'Could not finish skipping a post. Retry from the starting post.'
            return jsonify(skipped=False, removed=removed, error=message, **totals)
        if result is not None:
            removed.append(target)
            for field in totals:
                totals[field] += result[field]
    if result is None and not removed:
        abort(404)
    return jsonify(skipped=True, already_skipped=bool(result and result['already_skipped']),
                   removed=removed, shared_files=0, **totals)


def skip_saved_post(record_id, *, skip_targets=None):
    lock = file_lock('shared-download-'+str(record_id))
    if lock.locked():
        with database() as db:
            db.execute("""
                UPDATE jobs SET cancel=1 WHERE kind='download' AND download_post_id=? AND status='running'
            """, (record_id,))
    with lock, database() as db:
        post = db.execute('SELECT availability_status FROM posts WHERE id=? FOR UPDATE',(record_id,)).fetchone()
        if not post:
            return None
        already_skipped = post['availability_status'] in ('empty_redirect','skipped')
        if not already_skipped:
            db.execute("UPDATE posts SET availability_status='skipped' WHERE id=?",(record_id,))
        linked = db.execute('SELECT search_id,downloaded FROM matches WHERE post_id=? ORDER BY search_id FOR UPDATE',
                            (record_id,)).fetchall()
        db.execute('DELETE FROM result_order WHERE post_id=?',(record_id,))
        db.execute('DELETE FROM matches WHERE post_id=?',(record_id,))
        for row in linked:
            db.raw_execute('UPDATE search_counts SET total=total-1,downloaded=downloaded-%s WHERE search_id=%s',
                           (row['downloaded'],row['search_id']))
        cleared = db.execute("""UPDATE jobs SET status='cleared',cancel=1,message='Post skipped by user'
          WHERE kind='download' AND download_post_id=? AND status IN ('queued','error','stopped')""",(record_id,)).rowcount
        stopping = db.execute("""UPDATE jobs SET cancel=1,message='Post skipped by user; stopping download'
          WHERE kind='download' AND download_post_id=? AND status='running'""",(record_id,)).rowcount
        deleted_files, shared_files = remove_skipped_post_files(db, record_id, skip_targets)
    WAKE.set()
    return dict(skipped=True,already_skipped=already_skipped,
                removed_results=len(linked),cleared_downloads=cleared,
                stopping_downloads=stopping,deleted_files=deleted_files,shared_files=shared_files)


def selected_post_ids():
    body = request.get_json(silent=True)
    ids = body.get('ids') if isinstance(body, dict) else None
    if (not isinstance(ids, list) or not 1 <= len(ids) <= 20
            or any(type(record_id) is not int or record_id <= 0 for record_id in ids)):
        raise ValueError('Select between 1 and 20 valid post IDs per request.')
    return list(dict.fromkeys(ids))


@app.post('/api/posts/removal-targets')
def removal_targets():
    return jsonify(ids=sorted(linked_removal_posts(selected_post_ids())))


def linked_removal_posts(record_ids):
    posts = dict.fromkeys(record_ids)
    pending_posts = set(posts)
    files = set()
    with database() as db:
        while pending_posts:
            linked_files = set()
            for batch in batched(pending_posts, 500):
                marks = ','.join(['%s'] * len(batch))
                rows = db.raw_execute(f"""
                    SELECT DISTINCT mf.file_id FROM post_media pm
                    JOIN media_files mf ON mf.media_id=pm.id WHERE pm.post_id IN ({marks})
                """, batch).fetchall()
                linked_files.update(file_id for (file_id,) in rows)
            new_files = linked_files - files
            files.update(new_files)

            linked_posts = set()
            for batch in batched(new_files, 500):
                marks = ','.join(['%s'] * len(batch))
                rows = db.raw_execute(f"""
                    SELECT DISTINCT pm.post_id FROM media_files mf
                    JOIN post_media pm ON pm.id=mf.media_id WHERE mf.file_id IN ({marks})
                """, batch).fetchall()
                linked_posts.update(post_id for (post_id,) in rows)
            pending_posts = linked_posts.difference(posts)
            posts.update(dict.fromkeys(sorted(pending_posts)))
    return list(posts)


@app.post('/api/posts/remove-selected')
def remove_selected_posts():
    ids = selected_post_ids()
    removed = []
    deleted_files = 0
    for record_id in ids:
        try:
            result = skip_saved_post(record_id)
        except (OperationalError, OSError, ValueError):
            app.logger.warning('Bulk removal interrupted at post %s', record_id)
            return jsonify(removed=removed, deleted_files=deleted_files,
                           error='Could not finish skipping a post. Please retry the remaining posts.')
        removed.append(record_id)
        if result is not None:
            deleted_files += result['deleted_files']
    return jsonify(removed=removed, deleted_files=deleted_files)


@app.post('/api/jobs/restart-stopped')
@app.post('/api/jobs/<int:jid>/restart')
@app.post('/api/jobs/retry-failed')
@app.post('/api/jobs/<int:jid>/retry')
def retry_failed(jid=None):
    wanted = 'stopped' if request.path.endswith(('/restart-stopped','/restart')) else 'error'
    if jid is None:
        return job_action((wanted,), 'retried', apply=lambda db, ids: retry_job_batch(db, ids, wanted))
    with database() as db:
        retried, skipped = retry_job_batch(db, [jid], wanted)
    if retried:
        WAKE.set()
    return jsonify(retried=retried,skipped=skipped)


def retry_job_batch(db, ids, wanted):
    marks = ','.join('?' for _ in ids)
    # Read site profiles and resolve paths before taking the dispatcher lock.
    searches = db.execute(f'''SELECT DISTINCT s.id,s.source_id,c.id AS collection_id,c.tags,c.folder_name
      FROM jobs j JOIN searches s ON s.id=j.search_id JOIN collections c ON c.id=s.collection_id
      WHERE j.id IN ({marks}) AND j.status=? AND s.deleted_at IS NULL''', (*ids, wanted)).fetchall()
    if not searches:
        return 0, []
    clients = {source: get_source(db, source) for source in {search['source_id'] for search in searches}}
    parents = {search['collection_id']: search for search in searches}
    folders = {key: shared_folder(db, parent) for key, parent in parents.items()}
    destinations = {search['id']: (folders[search['collection_id']], clients[search['source_id']].subdir
                    or urlparse(clients[search['source_id']].url).hostname) for search in searches}

    db.execute('BEGIN IMMEDIATE')
    rows = db.execute(f'''SELECT j.id,j.kind,j.search_id,j.download_post_id,s.source_id,
      (src.deleted_at IS NULL AND src.enabled=1) AS enabled,
      CASE WHEN j.kind='crawl' THEN EXISTS(SELECT 1 FROM jobs q WHERE q.search_id=j.search_id
        AND q.kind='crawl' AND q.status IN ('queued','running'))
      ELSE EXISTS(SELECT 1 FROM jobs q WHERE q.download_post_id=j.download_post_id
        AND q.kind='download' AND q.status IN ('queued','running')) END AS pending
      FROM jobs j JOIN searches s ON s.id=j.search_id JOIN sources src ON src.id=s.source_id
      WHERE j.id IN ({marks}) AND j.status=? AND s.deleted_at IS NULL
      ORDER BY j.id FOR UPDATE OF j''', (*ids, wanted)).fetchall()
    selected = set()
    retried = []
    downloads = {}
    skipped = []
    for job in rows:
        jid = job['id']
        if job['search_id'] not in destinations:
            skipped.append(dict(id=jid, reason='The saved search changed. Retry this task again.'))
        elif not job['enabled'] or not clients[job['source_id']].enabled:
            skipped.append(dict(id=jid, reason='Enable this site before retrying.'))
        else:
            is_download = job['kind'] == 'download'
            target = (job['kind'], job['download_post_id'] if is_download else job['search_id'])
            if job['pending'] or target in selected:
                reason = ('This download is already queued or running.' if is_download
                          else 'This search already has queued or running work.')
                skipped.append(dict(id=jid, reason=reason))
                continue
            selected.add(target)
            retried.append(jid)
            if is_download:
                downloads[jid] = destinations[job['search_id']]

    if not retried:
        return 0, skipped
    if downloads:
        # Only the collection and fallback site subfolder are refreshed. The
        # original destination, media reference and filename stay on the job.
        cases = ' '.join('WHEN ? THEN ?' for _ in downloads)
        download_marks = ','.join('?' for _ in downloads)
        folder_args = [value for jid, (folder, _) in downloads.items() for value in (jid, folder)]
        subdir_args = [value for jid, (_, subdir) in downloads.items() for value in (jid, subdir)]
        db.execute(f'''UPDATE download_jobs SET collection_name=CASE job_id {cases} END,
          source_subdir=COALESCE(NULLIF(source_subdir,''),CASE job_id {cases} END)
          WHERE job_id IN ({download_marks})''', (*folder_args, *subdir_args, *downloads))
    marks = ','.join('?' for _ in retried)
    count = db.execute(f'''UPDATE jobs SET
      message=CASE WHEN status='stopped' THEN 'Restart queued' ELSE CONCAT('Retry queued: previous error: ',LEFT(message,420)) END,
      status='queued',cancel=0
      WHERE id IN ({marks}) AND status=?''', (*retried, wanted)).rowcount
    return count, skipped


@app.post('/api/jobs/<int:jid>/clear-error')
def clear_error(jid):
    with database() as db:
        changed = db.execute("UPDATE jobs SET status='cleared' WHERE id=? AND status='error'", (jid,)).rowcount
    return jsonify(cleared=changed)


@app.post('/api/jobs/clear-errors')
def clear_errors():
    return job_action(('error', 'stopped'), 'cleared', "status='cleared'")


def report_transfer_progress(jid, message):
    with PROGRESS_GUARD:
        TRANSFER_PROGRESS[jid] = message


def clear_transfer_progress(jid):
    with PROGRESS_GUARD:
        TRANSFER_PROGRESS.pop(jid,None)


def update(jid, **values):
    with database() as db:
        db.execute('UPDATE jobs SET ' + ','.join(k+'=?' for k in values) + ' WHERE id=?', [*values.values(), jid])
    if 'status' in values or 'progress' in values:
        clear_transfer_progress(jid)


class Stopped(Exception):
    pass


def check_stop(jid):
    with database() as db:
        row = db.execute('SELECT cancel FROM jobs WHERE id=?', (jid,)).fetchone()
    if row[0]:
        raise Stopped()


def save_crawl_batch(job, client, posts, batch, next_cursor, offset, signature, complete, saved_through=None):
    for attempt in range(3):
        try:
            with database() as db:
                search_id = job['search_id']
                finished = complete
                message = f'{client.name}: batch {batch+1}, {len(posts)} posts saved'
                if saved_through is not None:
                    handled = db.handled_refresh_posts(search_id, client.id, [str(post['id']) for post in posts])
                    reached_saved = bool(posts) and len(handled) == len(posts) and all(
                        added_key is None or added_key <= saved_through for added_key in handled.values())
                    posts_to_save = [post for post in posts if str(post['id']) not in handled]
                    if reached_saved or complete:
                        db.execute('DELETE FROM crawl_refresh_checkpoints WHERE search_id=?', (search_id,))
                        db.execute('UPDATE crawl_refresh_jobs SET complete=1 WHERE job_id=?', (job['id'],))
                    else:
                        db.execute('''INSERT INTO crawl_refresh_checkpoints(search_id,cursor,page_offset,page_signature,saved_through)
                            VALUES (?,?,?,?,?) ON DUPLICATE KEY UPDATE cursor=VALUES(cursor),
                            page_offset=VALUES(page_offset),page_signature=VALUES(page_signature)''',
                            (search_id, next_cursor, offset + 1, signature, saved_through))
                    message = f'{client.name}: batch {batch+1}, {len(posts_to_save)} new results'
                    if reached_saved:
                        message += '; reached saved results'
                    elif complete:
                        message += '; reached the end of site results'
                    elif batch + 1 == job['total']:
                        message += '; resume from saved progress to continue'
                    finished = reached_saved or complete
                else:
                    posts_to_save = posts
                indexed_posts = []
                for post in posts_to_save:
                    if client.api == 'animepictures' and not post.get('tags'):
                        cached = db.execute('SELECT * FROM post_records WHERE source_id=? AND remote_id=?',
                                            (client.id, str(post['id']))).fetchone()
                        if cached:
                            post = {**post, 'tags': post_value(cached).get('tags') or ''}
                    sort_key = post.get('_sort') or (post['id'] if isinstance(post['id'], int) else time.time())
                    record_id = db.save_post(post, client.id, sort_key, indexed_posts=indexed_posts)
                    if record_id is not None:
                        db.execute('INSERT OR IGNORE INTO matches VALUES (?,?)', (search_id, record_id))
                if saved_through is None:
                    db.execute('UPDATE searches SET cursor=?,offset=offset+1,page_signature=?,complete=? WHERE id=?',
                               (next_cursor, signature, int(complete), search_id))
                db.execute('UPDATE jobs SET progress=?,message=? WHERE id=?',
                           (batch+1, message, job['id']))
                # All crawls share this row. Take its lock after the page's other writes.
                if indexed_posts:
                    db.update_post_index_progress(sum(created for _, created in indexed_posts),
                                                  max(record_id for record_id, _ in indexed_posts))
            return finished
        except OperationalError as exc:
            if exc.args[0] not in (1205, 1213) or attempt == 2:
                raise
            time.sleep(0.2 * (attempt + 1))
            check_stop(job['id'])


def crawl(job, payload):
    if payload.get('refresh_complete'):
        return
    refresh = payload.get('refresh', False)
    for batch in range(int(job['progress']), int(payload['batches'])):
        check_stop(job['id'])
        saved_through = None
        with database() as db:
            search = db.execute('SELECT * FROM searches WHERE id=?', (job['search_id'],)).fetchone()
            client = get_source(db, search['source_id'], require_enabled=True)
            delay = client.min_delay
            if refresh:
                checkpoint = db.execute('SELECT cursor,page_offset,page_signature,saved_through FROM crawl_refresh_checkpoints WHERE search_id=?',
                                        (job['search_id'],)).fetchone()
                if checkpoint:
                    cursor, offset, previous_signature, saved_through = checkpoint
                else:
                    cursor, offset, previous_signature = None, 0, ''
                    saved_through = db.execute('SELECT COALESCE(MAX(added_key),0) FROM matches').fetchone()[0]
            else:
                if search['complete']:
                    return
                cursor, offset, previous_signature = search['cursor'], search['offset'], search['page_signature']
        respect_download_backoff(job,client)
        def paced():
            check_stop(job['id'])
            pace_search(delay, client.id)
            check_stop(job['id'])
        batch_posts = client.fetch(search['tags'], cursor=cursor, offset=offset, rating=search['rating'],
                                   limit=100, delay=delay, before_request=paced)
        check_stop(job['id'])
        multi_rating = ',' in search['rating']
        ids = client.page_ids if multi_rating and client.page_ids is not None else [post['id'] for post in batch_posts]
        if len(ids) != len(set(map(str, ids))):
            raise ValueError('The site returned duplicate IDs in a batch. Checkpoint retained.')
        if client.cursor_kind == 'id' and ids:
            if any(not isinstance(pid, int) for pid in ids) or ids != sorted(ids, reverse=True) or (cursor and any(pid >= int(cursor) for pid in ids)):
                raise ValueError('The site did not honor ID ordering/cursor. Checkpoint retained; check its adapter.')
        signature = hashlib.sha256(json.dumps(client.page_ids if client.api == 'animepictures' and client.page_ids is not None else ids).encode()).hexdigest()
        if (ids or client.page_ids) and client.cursor_kind == 'page' and signature == previous_signature:
            raise ValueError('The site repeated the previous page. Check its pagination settings.')
        next_cursor = min(ids) if ids and client.cursor_kind == 'id' else client.next_cursor if client.cursor_kind == 'token' else None
        complete = client.exhausted if client.api == 'animepictures' or multi_rating else not ids or client.exhausted
        if save_crawl_batch(job, client, batch_posts, batch, next_cursor, offset, signature, complete, saved_through):
            return


def digest(path, algorithm='md5'):
    hasher = hashlib.new(algorithm)
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024*1024), b''):
            hasher.update(chunk)
    return hasher.hexdigest()


def saved_file(post_id):
    with database() as db:
        rows=db.execute('SELECT path FROM downloads WHERE post_id=? ORDER BY completed,path',(post_id,)).fetchall()
    for row in rows:
        original=Path(row['path'])
        if original.is_symlink():
            continue
        try:
            path=destination(str(original))
        except ValueError:
            continue
        if path.is_file() and path.stat().st_size>0:
            return path
        # A missing file must be recoverable by downloading again.
        with database() as db:
            db.missing_download(post_id,row['path'])
    return None


@app.get('/api/posts/<int:record_id>/thumbnail')
def local_thumbnail(record_id):
    path = saved_file(record_id)
    if path is None or not valid_original(path):
        abort(404)
    cached = cached_path(path)
    if not cached.is_file():
        abort(404)
    response = send_file(cached, mimetype='image/jpeg', conditional=True)
    response.headers['Cache-Control'] = 'private, max-age=300'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


@app.get('/api/posts/<int:record_id>/file')
def open_saved_file(record_id):
    path=saved_file(record_id)
    if path is None:
        return jsonify(error='The saved file is missing. Reload the results to download it again.'),404
    response=send_file(path,conditional=True,as_attachment=path.suffix.lower() in ('.svg','.swf','.zip'))
    response.headers['X-Content-Type-Options']='nosniff'
    response.headers['Cache-Control']='private, no-cache'
    return response


def download(job, payload):
    # Internal post IDs are already unique by site + remote post ID.
    with file_lock('shared-download-'+str(payload['id'])):
        check_stop(job['id'])
        with database() as db:
            scope=db.execute('SELECT p.source_id AS post_source,s.source_id AS search_source,p.availability_status FROM posts p JOIN searches s ON s.id=? WHERE p.id=?',(job['search_id'],payload['id'])).fetchone()
            if not scope or scope['post_source']!=scope['search_source']:
                raise ValueError('Post and search do not belong to the same site.')
            if scope['availability_status'] in ('empty_redirect','skipped'):
                raise Stopped()
        path=saved_file(payload['id'])
        if path is not None:
            try:
                generate_thumbnail(path)
            except OSError as exc:
                app.logger.warning('Could not generate thumbnail for saved post %s: %s', payload['id'], exc)
            with database() as db:
                db.execute("UPDATE jobs SET status='done',progress=1,message=? WHERE id=?",
                           ('Linked to saved file: '+path.name,job['id']))
            return
        return download_new_file(job,payload)


def original_extension_from_headers(job, client, url, delay):
    url = client.valid_file_url(url)
    respect_download_backoff(job, client)
    pace_search(delay, ('download', client.id))
    check_stop(job['id'])
    request = Request(url, headers=client.download_headers(url), method='HEAD')
    governor.before(client.url, url, api=False, interval=delay)
    try:
        with build_opener(Redirects(client.valid_file_url), DerpibooruLimits()).open(request, timeout=25) as response:
            governor.observe(client.url, url, response.headers, api=False)
            extension = media_extension(Path(response.headers.get_filename() or '').suffix)
            if extension in DOWNLOAD_EXTENSIONS:
                return extension
            return media_extension(guess_extension(response.headers.get_content_type()))
    except HTTPError as exc:
        with exc:
            governor.observe(client.url, url, exc.headers, exc.code, api=False)
        raise


def download_new_file(job, payload):
    check_stop(job['id'])
    with database() as db:
        record = db.execute('SELECT * FROM post_records WHERE id=?', (payload['id'],)).fetchone()
        search = db.execute('SELECT * FROM searches WHERE id=?', (job['search_id'],)).fetchone()
        if not record or record['source_id'] != search['source_id']:
            raise ValueError('Post and search do not belong to the same site.')
        post = post_value(record)
        client = get_source(db, search['source_id'], require_enabled=True)
        delay = client.download_interval or float(read_setting(db, 'delay', '2'))
    if not post.get('file_url') and (client.web_post_site or client.api == 'e621'):
        respect_download_backoff(job, client)

        def pace_post_lookup():
            check_stop(job['id'])
            pace_search(client.min_delay, client.id)
            check_stop(job['id'])

        if client.web_post_site:
            post = client.web_original(post, pace_post_lookup)
        else:
            # Older saved e621 records can be missing all media fields.
            matches = client.fetch(f"id:{post['id']}", limit=1, before_request=pace_post_lookup, retries=1, timeout=20)
            fresh = next((item for item in matches if item['id'] == post['id']), None)
            if fresh:
                post = fresh
    rating_folder = client.rating_directory(post.get('rating'))
    subdir = safe_subdir(payload.get('source_subdir', client.subdir))
    grouped = payload.get('collection_name')
    if grouped:
        collection = destination(str(Path(payload['folder']) / safe_subdir(grouped)),create=True)
    else:
        # Jobs queued before this change retain their original destination.
        collection = destination(str(Path(payload['folder']) / subdir / search_folder(job['search_id'], search['tags'])), create=True)
    info_folder = destination(str(collection / '_download-info'))
    info_folder.mkdir(parents=True, exist_ok=True)
    folder = destination(str(collection / subdir / rating_folder if grouped else collection / rating_folder), create=True)
    algorithm = str(post.get('checksum_algorithm') or 'md5').lower()
    expected = str(post.get('checksum') or post.get('md5') or '').lower()
    lengths = {'md5':32, 'sha1':40, 'sha256':64, 'sha512':128}
    if algorithm not in lengths or (expected and (len(expected) != lengths[algorithm] or any(c not in '0123456789abcdef' for c in expected))):
        raise ValueError('The site provided an invalid file checksum.')
    ext = media_extension(post.get('file_ext'))
    if ext not in DOWNLOAD_EXTENSIONS and post.get('file_url') and (
            client.web_post_site == 'sizebooru.com' or urlparse(client.url).hostname == 'rule34.paheal.net'):
        ext = original_extension_from_headers(job, client, post['file_url'], delay)
    if ext not in DOWNLOAD_EXTENSIONS:
        if not post.get('file_url'):
            raise ValueError(MISSING_ORIGINAL)
        raise ValueError('The original file type is unsupported.')
    remote = str(post['id'])
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', remote):
        raise ValueError('The post has an invalid file identifier.')
    target = folder / f"{remote}_{expected[:32] if expected else 'original'}.{ext}"
    with file_lock(target):
        try:
            transfer_file(job, payload, post, client, target, algorithm, expected, delay)
        except ValueError as exc:
            if str(exc) != 'Downloaded file failed checksum/size verification.':
                raise
            # Keep unverifiable originals in a clearly marked area while
            # preserving the collection's source and rating subdirectories.
            error_folder = destination(str(collection / 'checksum error' / subdir / rating_folder), create=True)
            error_target = error_folder / target.name
            with file_lock(error_target):
                transfer_file(job, payload, post, client, error_target, algorithm, expected, delay, verify=False)


def reuse_verified_download(db, post_id, sha256, size):
    file_record = db.raw_execute('SELECT id FROM files WHERE sha256=%s FOR UPDATE', (sha256,)).fetchone()
    if file_record is None:
        return None
    file_id = file_record[0]
    locations = db.raw_execute("""
        SELECT l.id,CONCAT(TRIM(TRAILING '/' FROM r.configured_path),'/',l.relative_path)
        FROM file_locations l JOIN storage_roots r ON r.id=l.storage_root_id
        WHERE l.file_id=%s AND l.status='present' AND r.enabled=1 ORDER BY l.id
    """, (file_id,)).fetchall()
    for location_id, stored_path in locations:
        path = Path(stored_path)
        if not path.is_relative_to(ROOT):
            continue
        relative = path.relative_to(ROOT)
        if any(part.casefold() == 'checksum error' for part in relative.parts[:-1]):
            continue
        current = db.raw_execute("""
            SELECT id FROM file_locations WHERE id=%s AND file_id=%s AND status='present' AND relative_path=%s
            FOR UPDATE
        """, (location_id, file_id, relative.as_posix())).fetchone()
        if current is None:
            continue
        try:
            if path.resolve() != path or not path.is_file() or path.stat().st_size != size:
                continue
            if digest(path, 'sha256') != sha256:
                continue
        except OSError:
            continue
        db.link_download_file(post_id, file_id)
        return path
    return None


def finish_download(job, payload, client, target, staged, *, verify=True):
    check_stop(job['id'])
    incoming = staged or target
    local_md5 = digest(incoming)
    sha256 = digest(incoming, 'sha256')
    size = incoming.stat().st_size
    with file_lock(('download-content', sha256)):
        if staged is not None and verify:
            with database() as db:
                reused = reuse_verified_download(db, payload['id'], sha256, size)
                if reused is not None:
                    complete_download_job(db, job, client, reused, transferred=True, linked=True)
                    return reused
        if staged is not None:
            staged.replace(target)
        with database() as db:
            db.record_download(payload['id'], str(target), local_md5, time.time(), sha256=sha256, size=size)
            complete_download_job(db, job, client, target, transferred=staged is not None)
    return target


def complete_download_job(db, job, client, path, *, transferred, linked=False):
    if transferred:
        db.raw_execute('UPDATE source_runtime SET backoff_until=NULL,consecutive_failures=0 WHERE source_id=%s AND backoff_until<=UTC_TIMESTAMP(6)', (client.id,))
    message = f'Linked to saved file: {path.name}' if linked else f'Saved {path.name}'
    db.execute("UPDATE jobs SET status='done',progress=1,message=? WHERE id=?", (message, job['id']))


def transfer_file(job, payload, post, client, target, algorithm, expected, delay, verify=True):
    check_stop(job['id'])
    if target.is_symlink():
        raise ValueError('Download target cannot be a symbolic link.')
    with database() as db:
        previous = db.execute('SELECT md5 FROM downloads WHERE post_id=? AND path=?', (payload['id'], str(target))).fetchone()
    reusable = target.is_file() and ((expected and digest(target, algorithm) == expected) or (not expected and previous and digest(target) == previous[0]))
    staged = None
    if not reusable:
        if not post.get('file_url'):
            raise ValueError(MISSING_ORIGINAL)
        post = refresh_expiring_media(payload['id'], client, post, 'file_url')
        url = client.valid_file_url(post.get('file_url') or '')
        xbooru = urlparse(client.url).hostname == 'xbooru.com' and re.fullmatch(r'[0-9]+', str(post['id']))
        partial = target.with_suffix(target.suffix + '.part-' + str(job['id']))
        for attempt in range(int(job['max_attempts'])):
            check_stop(job['id'])
            respect_download_backoff(job,client)
            if attempt:
                time.sleep(max(delay, 2**attempt))
            pace_search(delay, ('download', client.id))
            try:
                respect_download_backoff(job,client)
                hasher = hashlib.new(algorithm)
                size = 0
                last_progress = 0.0
                last_stop_check = 0.0
                req = Request(url, headers=client.download_headers(url))
                partial.unlink(missing_ok=True)
                governor.before(client.url,url,api=False,interval=delay)
                redirects = (XbooruOriginalRedirects(client.valid_file_url, url) if xbooru
                             else Redirects(client.valid_file_url))
                with build_opener(redirects, DerpibooruLimits()).open(req, timeout=45) as response, partial.open('xb') as out:
                    governor.observe(client.url,url,response.headers,api=False)
                    kind = response.headers.get('Content-Type', '').lower()
                    verified_untyped = (not kind and verify and expected and client.web_post_site == 'rule34hentai.net'
                                        and urlparse(response.geturl()).hostname == client.web_post_site)
                    if not verified_untyped and not kind.startswith(('image/', 'video/', 'application/zip', 'application/octet-stream', 'application/x-shockwave-flash')):
                        if kind.startswith('text/html'):
                            raise ValueError('The original file URL returned a web page instead of media. Retry the download or check site access.')
                        raise ValueError('The site did not return an original image or supported media file.')
                    length = int(response.headers.get('Content-Length') or 0)
                    while True:
                        now = time.monotonic()
                        if now-last_stop_check >= 0.5:
                            check_stop(job['id'])
                            last_stop_check = now
                        chunk = response.read(1024*1024)
                        if not chunk:
                            break
                        out.write(chunk)
                        hasher.update(chunk)
                        size += len(chunk)
                        now = time.monotonic()
                        if now-last_progress >= 1:
                            report_transfer_progress(job['id'],f"{client.name} #{post['id']}: {size//1024:,} KB")
                            last_progress = now
                if (verify and ((expected and hasher.hexdigest() != expected) or (post.get('file_size') and size != post['file_size']) or (length and size != length))) or size == 0:
                    raise ValueError('Downloaded file failed checksum/size verification.')
                staged = partial
                break
            except (Stopped,RateLimited,Deferred):
                raise
            except XbooruHotlinkRedirect:
                if attempt == int(job['max_attempts'])-1:
                    raise
                # Xbooru post pages use a doubled slash and the post ID for the original.
                original = urlparse(url)
                original_path = '/' + original.path
                url = client.valid_file_url(urlunparse(original._replace(path=original_path, query=str(post['id']))))
            except HTTPError as exc:
                governor.observe(client.url,url,exc.headers,exc.code,api=False)
                if exc.code == 429 or (exc.code == 503 and exc.headers.get('Retry-After')):
                    defer_rate_limited_download(job,client,exc.headers.get('Retry-After'))
                if client.api == 'sankaku' and exc.code in (401,403,404,410) and attempt < int(job['max_attempts'])-1:
                    post = refresh_expiring_media(payload['id'],client,post,'file_url',force=True)
                    url = client.valid_file_url(post.get('file_url') or '')
                if attempt == int(job['max_attempts'])-1:
                    raise
            except Exception:
                if attempt == int(job['max_attempts'])-1:
                    raise
            finally:
                if staged is None:
                    partial.unlink(missing_ok=True)
    try:
        target = finish_download(job, payload, client, target, staged, verify=verify)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)
    clear_transfer_progress(job['id'])
    try:
        generate_thumbnail(target)
    except OSError as exc:
        app.logger.warning('Could not generate thumbnail for post %s: %s', payload['id'], exc)


def claim_job(kind):
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        if kind == 'download':
            if db.execute("SELECT count(*) FROM jobs WHERE kind='download' AND status='running'").fetchone()[0] >= DOWNLOAD_WORKERS:
                return None
            # Probe the oldest pending item per search, rather than scanning a large
            # queue belonging to a site that already has an active transfer.
            job = db.execute("""WITH active AS (
                SELECT rs.source_id,count(*) AS count FROM jobs running JOIN searches rs ON rs.id=running.search_id
                WHERE running.kind='download' AND running.status='running' GROUP BY rs.source_id)
              SELECT j.* FROM searches s JOIN sources src ON src.id=s.source_id AND src.deleted_at IS NULL LEFT JOIN active a ON a.source_id=s.source_id
              LEFT JOIN download_dispatch d ON d.source_id=s.source_id JOIN jobs j ON j.id=(
                SELECT q.id FROM jobs q FORCE INDEX (jobs_dispatch_head) WHERE q.search_id=s.id AND q.kind='download'
                AND q.status='queued' AND q.cancel=0 AND q.available_at<=UTC_TIMESTAMP(6) ORDER BY q.priority DESC,q.id LIMIT 1)
              WHERE COALESCE(a.count,0)<?
              AND NOT EXISTS(SELECT 1 FROM download_backoff b WHERE b.source_id=s.source_id AND b.until>?)
              AND NOT EXISTS(SELECT 1 FROM jobs same WHERE same.kind='download' AND same.status='running'
                AND same.download_post_id=j.download_post_id)
              ORDER BY COALESCE(a.count,0),COALESCE(d.last_started,0),j.id LIMIT 1""",
              (DOWNLOADS_PER_SITE,time.time())).fetchone()
        else:
            job = db.execute("""SELECT j.* FROM jobs j JOIN searches s ON s.id=j.search_id JOIN sources src ON src.id=s.source_id AND src.deleted_at IS NULL WHERE j.status='queued' AND j.cancel=0 AND j.available_at<=UTC_TIMESTAMP(6) AND j.kind=?
              AND NOT EXISTS(SELECT 1 FROM download_backoff b WHERE b.source_id=s.source_id AND b.until>?)
              AND NOT EXISTS(SELECT 1 FROM jobs running WHERE running.status='running'
                AND running.kind=j.kind AND running.search_id=j.search_id)
              ORDER BY j.id LIMIT 1""", (kind,time.time())).fetchone()
        if job:
            if not db.raw_execute("""UPDATE jobs SET status='running',started_at=UTC_TIMESTAMP(6),finished_at=NULL,
              attempt_count=attempt_count+1 WHERE id=%s AND status='queued' AND cancel=0""", (job['id'],)).rowcount:
                return None
            db.raw_execute('INSERT INTO job_attempts(job_id,attempt_number,started_at) SELECT id,attempt_count,started_at FROM jobs WHERE id=%s',(job['id'],))
            if kind == 'download':
                db.set_dispatch(job['search_id'],time.time())
        return job


class RateLimited(Exception):
    pass


def retry_after_seconds(value, now=None):
    now = time.time() if now is None else now
    try:
        seconds = float(value)
        return max(0,seconds) if math.isfinite(seconds) and seconds <= 31536000 else 0
    except (TypeError,ValueError):
        try:
            return max(0,parsedate_to_datetime(str(value)).timestamp()-now)
        except (TypeError,ValueError,OverflowError):
            return 0


def respect_download_backoff(job, client):
    with database() as db:
        row = db.execute('SELECT until FROM download_backoff WHERE source_id=? AND until>?',(client.id,time.time())).fetchone()
        if row:
            db.execute("UPDATE jobs SET status=CASE WHEN cancel=1 THEN 'stopped' ELSE 'queued' END,message=? WHERE id=?",
                       (f'{client.name}: waiting for site rate-limit cooldown.',job['id']))
    if row:
        raise RateLimited()


def defer_rate_limited_download(job, client, retry_after):
    now = time.time()
    with database() as db:
        old = db.execute('SELECT failures,until FROM download_backoff WHERE source_id=?',(client.id,)).fetchone()
        failures = (old['failures'] if old else 0)+1
        wait = max(min(900,30*2**min(failures-1,5)),retry_after_seconds(retry_after,now))
        until = max(now+wait,old['until'] if old else 0)
        db.set_backoff(client.id,until,failures)
        db.execute("UPDATE jobs SET status=CASE WHEN cancel=1 THEN 'stopped' ELSE 'queued' END,message=? WHERE id=?",
                   (f'{client.name}: rate limited; retrying after {time.strftime("%H:%M:%S UTC",time.gmtime(until))}. Other sites continue.',job['id']))
    raise RateLimited()


def defer_site_job(job, until):
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        source = db.execute('SELECT source_id FROM searches WHERE id=?',(job['search_id'],)).fetchone()[0]
        old = db.execute('SELECT until FROM download_backoff WHERE source_id=?',(source,)).fetchone()
        until = max(until,old[0] if old else 0)
        db.set_backoff(source,until,1)
        db.execute("UPDATE jobs SET status=CASE WHEN cancel=1 THEN 'stopped' ELSE 'queued' END,message=? WHERE id=?",
                   (f'Site cooldown; automatically retrying after {time.strftime("%H:%M:%S UTC",time.gmtime(until))}. Other sites continue.',job['id']))


def worker(kind):
    while True:
        try:
            job = claim_job(kind)
            if not job:
                WAKE.wait(2)
                WAKE.clear()
                continue
            try:
                with database() as db:
                    payload = db.job_payload(job)
                (crawl if kind == 'crawl' else download)(job, payload)
                if kind != 'download':
                    check_stop(job['id'])
                    update(job['id'], status='done')
            except Deferred as exc:
                defer_site_job(job,exc.until)
            except RateLimited:
                pass
            except Stopped:
                update(job['id'], status='stopped', message='Stopped; saved work retained')
            except Exception as exc:
                update(job['id'], status='error', message=str(exc)[:500])
            finally:
                with database() as db:
                    db.raw_execute("UPDATE jobs SET finished_at=IF(status IN ('done','error','stopped'),UTC_TIMESTAMP(6),NULL) WHERE id=%s",(job['id'],))
                    db.raw_execute("UPDATE job_attempts a JOIN jobs j ON j.id=a.job_id AND j.attempt_count=a.attempt_number SET a.finished_at=UTC_TIMESTAMP(6),a.outcome=j.status,a.error_message=IF(j.status='error',j.message,NULL) WHERE j.id=%s",(job['id'],))
                clear_transfer_progress(job['id'])
        except Exception as exc:
            app.logger.exception('Queue worker error: %s', exc)
            time.sleep(3)


from media_api import register_media_routes
register_media_routes(app, database=database, get_source=get_source,
                      read_setting=read_setting, refresh_expiring_media=refresh_expiring_media,
                      display_source=display_source)
from browse_api import register_browse_routes
download_checks = register_browse_routes(
    app, database=database, scoped_searches=scoped_searches, get_source=display_source,
    positive=positive, tag_database=lambda:database(wait_for_reads=True), download_root=ROOT,
    download_check_directory=DATA / 'download-check-queue',
)
from state_api import register_state_routes
register_state_routes(app, database=database, source_client=source_client,
                      search_display_name=search_display_name, read_setting=read_setting,
                      root=ROOT, progress_guard=PROGRESS_GUARD, transfer_progress=TRANSFER_PROGRESS)


if os.environ.get('DISABLE_WORKER') != '1':
    threading.Thread(target=search_purge_worker,name='search-purge',daemon=True).start()
    threading.Thread(target=archived_source_cleanup_worker,name='archived-site-cleanup',daemon=True).start()
    threading.Thread(target=tag_index.run,args=(database,app.logger),name='saved-tag-index',daemon=True).start()
    threading.Thread(target=download_counts.run,args=(database,app.logger),name='download-counts',daemon=True).start()
    threading.Thread(target=download_checks.run, name='download-checks', daemon=True).start()
    threading.Thread(target=bulk_downloads.run,args=(database,app.logger,WAKE),name='bulk-downloads',daemon=True).start()
    for kind, count in [('crawl', SEARCH_WORKERS), ('download', DOWNLOAD_WORKERS)]:
        for index in range(count):
            threading.Thread(target=worker, args=(kind,), name=f'{kind}-worker-{index+1}', daemon=True).start()

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 8080)), threaded=True)
