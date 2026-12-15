"""Independent library and activity reads; no worker startup side effects."""
from collections import Counter
from threading import Lock, Thread
from time import monotonic, time

from flask import jsonify, request
from adapters import BooruSource, ADAPTERS
from library_groups import query_key
from rate_groups import group
import tag_index
import bulk_downloads

JOB_KINDS = ('download', 'crawl')
ACTIVITY_PAGE_SIZE = 40
RECENT_JOB_LIMIT = 20
ACTIVITY_REFRESH_SECONDS = 10
JOB_COLUMNS = """j.id,j.kind,j.search_id,j.status,j.progress,j.total,j.message,j.cancel,s.source_id,
    CASE WHEN j.kind='download' THEN (SELECT remote_id FROM posts WHERE id=j.download_post_id) END AS post_id"""


def activity_counts(db):
    totals = Counter()
    by_kind = {kind: {} for kind in JOB_KINDS}
    scope = ('searches s STRAIGHT_JOIN jobs j FORCE INDEX (jobs_search_queue)'
             if getattr(db, 'is_mysql', False) else 'searches s JOIN jobs j')
    for row in db.execute(f"""SELECT j.kind,j.status,COUNT(*) AS count
        FROM {scope} ON j.search_id=s.id
        WHERE s.deleted_at IS NULL AND j.status!='cleared' GROUP BY j.kind,j.status"""):
        totals[row['status']] += row['count']
        by_kind[row['kind']][row['status']] = row['count']
    return dict(activity=dict(totals), activity_by_kind=by_kind)


class ActivitySnapshot:
    """Share exact counts across readers and retain the last successful count."""

    def __init__(self, database, logger):
        self.database = database
        self.logger = logger
        self.lock = Lock()
        self.value = None
        self.refreshing = False
        self.failed = False
        self.refresh_after = 0

    def read(self):
        with self.lock:
            if not self.refreshing and monotonic() >= self.refresh_after:
                self.refreshing = True
                Thread(target=self.refresh, name='activity-counts', daemon=True).start()
            return self.value, self.failed

    def refresh(self):
        result = None
        try:
            with self.database() as db:
                result = activity_counts(db)
            result['activity_counted_at'] = time()
        except Exception:
            self.logger.exception('Could not refresh Activity totals')
        finally:
            with self.lock:
                self.failed = result is None
                if result is not None:
                    self.value = result
                self.refresh_after = monotonic() + ACTIVITY_REFRESH_SECONDS
                self.refreshing = False


def saved_source_attribution(db, record_ids):
    placeholders = ','.join(['%s'] * len(record_ids))
    rows = db.raw_execute(f"""
        SELECT p.id, l.url
        FROM posts p LEFT JOIN post_source_links l ON l.post_id=p.id
        WHERE p.id IN ({placeholders})
        ORDER BY p.id,l.position
    """, record_ids)
    links = {}
    for record_id, url in rows.fetchall():
        urls = links.setdefault(str(record_id), [])
        if url is not None:
            urls.append(url)
    return links


def attribution_request_ids(name, label):
    values = request.args.getlist(name)
    if not 1 <= len(values) <= 100 or any(not value.isascii() or not value.isdecimal() or len(value)>19
                                            or not 1 <= int(value) < 2**63 for value in values):
        raise ValueError(f'Supply between 1 and 100 valid {label}.')
    return tuple(dict.fromkeys(map(int, values)))


def failure_source_attribution(db, source_ids):
    placeholders = ','.join(['%s'] * len(source_ids))
    cursor = db.raw_execute(f"""
        WITH requested AS (
            SELECT id, name FROM sources WHERE id IN ({placeholders})
        ), failed AS (
            SELECT s.source_id, j.download_post_id
            FROM jobs j JOIN collection_sources s ON s.id=j.search_id
            JOIN requested src ON src.id=s.source_id
            WHERE j.status='error' AND s.deleted_at IS NULL
        ), job_counts AS (
            SELECT source_id, COUNT(*) AS failed_jobs,
                   SUM(download_post_id IS NULL) AS jobs_without_post
            FROM failed GROUP BY source_id
        ), targets AS (
            SELECT DISTINCT source_id, download_post_id FROM failed WHERE download_post_id IS NOT NULL
        ), post_attribution AS (
            SELECT t.source_id, t.download_post_id,
                   MAX(CASE
                       WHEN REGEXP_LIKE(l.url,'[^[:space:]]') THEN 3
                       WHEN REGEXP_LIKE(l.url,'^[[:space:]]+$') THEN 2
                       WHEN CHAR_LENGTH(l.url)=0 THEN 1
                       ELSE 0
                   END) AS attribution_state,
                   MAX(COALESCE(LOCATE('baraag.net',LOWER(l.url))>0,0)) AS contains_baraag,
                   MAX(COALESCE(LOCATE('file://',LOWER(l.url))>0,0)) AS contains_file_uri
            FROM targets t JOIN posts p ON p.id=t.download_post_id AND p.source_id=t.source_id
            LEFT JOIN post_source_links l ON l.post_id=t.download_post_id
            GROUP BY t.source_id,t.download_post_id
        ), attribution_counts AS (
            SELECT source_id, COUNT(*) AS unique_posts,
                   SUM(attribution_state=0) AS missing_null,
                   SUM(attribution_state=1) AS blank,
                   SUM(attribution_state=2) AS whitespace_only,
                   SUM(attribution_state=3) AS source_present,
                   SUM(contains_baraag) AS contains_baraag,
                   SUM(contains_file_uri) AS contains_file_uri
            FROM post_attribution
            GROUP BY source_id
        )
        SELECT src.id AS source_id, src.name AS site_name,
               COALESCE(j.failed_jobs,0) AS failed_jobs,
               COALESCE(j.jobs_without_post,0) AS jobs_without_post,
               COALESCE(a.unique_posts,0) AS unique_posts,
               COALESCE(a.missing_null,0) AS missing_null, COALESCE(a.blank,0) AS blank,
               COALESCE(a.whitespace_only,0) AS whitespace_only,
               COALESCE(a.source_present,0) AS source_present,
               COALESCE(a.contains_baraag,0) AS contains_baraag,
               COALESCE(a.contains_file_uri,0) AS contains_file_uri
        FROM requested src LEFT JOIN job_counts j ON j.source_id=src.id
        LEFT JOIN attribution_counts a ON a.source_id=src.id
        ORDER BY src.name,src.id
    """, source_ids)
    columns = [column[0] for column in cursor.description]
    return [{key: (value if key == 'site_name' else int(value)) for key, value in zip(columns, row)}
            for row in cursor.fetchall()]


def register_state_routes(app, *, database, source_client, search_display_name,
                          read_setting, root, progress_guard, transfer_progress):
    snapshot = ActivitySnapshot(database, app.logger)
    @app.get('/api/saved-posts/source-attribution')
    def saved_post_attribution():
        record_ids = attribution_request_ids('record_id', 'local post record IDs')
        with database() as db:
            links = saved_source_attribution(db, record_ids)
        return jsonify(source_attribution_by_record_id=links)

    @app.get('/api/jobs/failures/source-attribution')
    def failed_job_attribution():
        source_ids = attribution_request_ids('source_id', 'source IDs')
        with database() as db:
            rows = failure_source_attribution(db, source_ids)
        found = {row['source_id'] for row in rows}
        return jsonify(sites=rows, unknown_source_ids=[source_id for source_id in source_ids if source_id not in found],
                       count_basis='post_source_links.url for distinct posts with currently failed jobs',
                       missing_basis='missing_null counts posts with no saved attribution link rows')

    def legacy_jobs(db):
        return db.execute(f'''SELECT {JOB_COLUMNS}
          FROM jobs j JOIN searches s ON s.id=j.search_id
          JOIN (
            SELECT id FROM jobs WHERE status IN ('queued','running')
            UNION ALL
            SELECT id FROM (
              SELECT recent.id FROM jobs recent JOIN searches rs ON rs.id=recent.search_id
              WHERE recent.status NOT IN ('queued','running','cleared') AND rs.deleted_at IS NULL
              ORDER BY recent.id DESC LIMIT 20
            ) AS recent_finished
          ) AS visible_jobs ON visible_jobs.id=j.id
          WHERE s.deleted_at IS NULL
          ORDER BY CASE j.status WHEN 'running' THEN 0 WHEN 'queued' THEN 1 ELSE 2 END, j.id DESC''')

    def activity_pages(db, counts):
        queues = {}
        jobs = []
        for kind in JOB_KINDS:
            running = counts[kind].get('running', 0)
            queued = counts[kind].get('queued', 0)
            total = running + queued
            pages = max(1, (total + ACTIVITY_PAGE_SIZE - 1) // ACTIVITY_PAGE_SIZE)
            page = min(pages, max(1, request.args.get(f'{kind}_page', 1, type=int)))
            queues[kind] = dict(page=page, total_pages=pages)
            offset = (page - 1) * ACTIVITY_PAGE_SIZE
            running_limit = min(ACTIVITY_PAGE_SIZE, max(0, running - offset))
            # MySQL otherwise sorts the largest download queues before applying LIMIT.
            mysql = getattr(db, 'is_mysql', False)
            index = 'jobs_status' if kind == 'download' else 'jobs_claim'
            job_scope = (f'jobs j FORCE INDEX ({index}) STRAIGHT_JOIN searches s'
                         if mysql else 'jobs j JOIN searches s')
            for status, limit, skip in (
                ('running', running_limit, offset),
                ('queued', min(ACTIVITY_PAGE_SIZE - running_limit, queued), max(0, offset - running)),
            ):
                if limit:
                    jobs.extend(db.execute(f"""SELECT {JOB_COLUMNS}
                        FROM {job_scope} ON s.id=j.search_id
                        WHERE j.status=? AND j.kind=? AND s.deleted_at IS NULL
                        ORDER BY j.id DESC LIMIT ? OFFSET ?""", (status, kind, limit, skip)))
            if sum(counts[kind].values()) > total:
                # Read a small head per terminal status. Walking newest IDs
                # across every status can cross the entire download backlog.
                recent = []
                for status in counts[kind].keys() - {'queued', 'running'}:
                    recent.extend(db.execute(f"""SELECT {JOB_COLUMNS}
                        FROM {job_scope} ON s.id=j.search_id
                        WHERE j.kind=? AND j.status=? AND s.deleted_at IS NULL
                        ORDER BY j.id DESC LIMIT ?""", (kind, status, RECENT_JOB_LIMIT)))
                jobs.extend(sorted(recent, key=lambda row: row['id'], reverse=True)[:RECENT_JOB_LIMIT])
        return jobs, queues

    def activity_records(db, clients, counts=None):
        rows, queues = activity_pages(db, counts) if counts is not None else (legacy_jobs(db), None)
        jobs = [dict(row) for row in rows]
        with progress_guard:
            for job in jobs:
                if job['status'] == 'running' and job['id'] in transfer_progress:
                    job['message'] = transfer_progress[job['id']]
        for job in jobs:
            client = clients[job['source_id']]
            job['site_name'] = client.name
            job['post_url'] = client.post_url(job['post_id']) if job['post_id'] else None
        return dict(jobs=jobs, activity_pages=queues) if queues is not None else dict(jobs=jobs)

    def load_activity(db, clients, *, paged=False):
        summary = activity_counts(db)
        payload = activity_records(db, clients, summary['activity_by_kind'] if paged else None)
        revision = list(db.execute("SELECT (SELECT count(*) FROM file_locations WHERE status='present'), (SELECT max(downloaded_at) FROM file_locations WHERE status='present'), count(*), sum(CASE WHEN kind='download' AND status IN ('queued','running') THEN 1 ELSE 0 END) FROM jobs").fetchone())
        payload.update(activity=summary['activity'], download_revision=revision)
        if getattr(db, 'is_mysql', False):
            payload['bulk_downloads'] = bulk_downloads.activity(db)
        if paged:
            payload['activity_by_kind'] = summary['activity_by_kind']
        return payload


    def load_sites(db):
        source_rows = list(db.execute('SELECT * FROM sources ORDER BY id'))
        configs = db.source_configs()
        peers = {}
        for row in source_rows:
            if row['enabled'] and row['deleted_at'] is None:
                cfg = configs[row['id']]
                peers.setdefault(group(cfg.get('api_url') or row['url']),[]).append((row['id'],cfg.get('min_delay')))
        public = {}
        for row in source_rows:
            sid = row['id']
            try:
                client = source_client(db,row,configs[sid],
                         peers.get(group(configs[sid].get('api_url') or row['url']),[]) if row['enabled'] and row['deleted_at'] is None else [])
                public[sid] = client.public()
            except (ValueError,OSError):
                # A malformed profile must not hide the remaining site catalog.
                public[sid] = dict(id=sid,name=row['name'],url=row['url'],api=row['api'],
                                  enabled=False,needs_setup=True,needs_credentials=False,
                                  config_error='Site settings could not be loaded. Edit this profile to repair it.')
        archived = {row['id'] for row in source_rows if row['deleted_at'] is not None}
        configured_default = read_setting(db, 'default_source_id', '')
        default_id = int(configured_default) if configured_default.isdigit() and int(configured_default) in public else next(iter(public),None)
        return dict(source=public.get(default_id),sources=[site for sid,site in public.items() if sid not in archived],
                    archived_sources=[site for sid,site in public.items() if sid in archived],
                    default_source_id=default_id,adapters=ADAPTERS)

    def load_library(db):
        # No credentials or filesystem calls on the initial saved-library path.
        source_rows = {row['id']:row for row in db.execute('SELECT id,name,enabled,deleted_at FROM sources')}
        searches = [dict(row) for row in db.execute("""WITH pending AS (
          SELECT j.search_id,count(DISTINCT j.download_post_id) AS total FROM jobs j
          WHERE j.kind='download' AND j.status IN ('queued','running')
          AND EXISTS(SELECT 1 FROM matches m WHERE m.search_id=j.search_id AND m.post_id=j.download_post_id)
          GROUP BY j.search_id)
          SELECT s.*,COALESCE(c.total,0) AS count,COALESCE(c.downloaded,0) AS downloaded,max(0,COALESCE(c.total,0)-COALESCE(p.total,0)) AS available,
                 r.search_id IS NOT NULL AS refresh_pending
          FROM searches s LEFT JOIN search_counts c ON c.search_id=s.id LEFT JOIN pending p ON p.search_id=s.id
          LEFT JOIN crawl_refresh_checkpoints r ON r.search_id=s.id
          WHERE s.deleted_at IS NULL ORDER BY s.id DESC""")]
        latest_crawls = {row['search_id']:row for row in db.execute("SELECT j.search_id,j.status,j.message FROM jobs j JOIN (SELECT search_id,max(id) AS id FROM jobs WHERE kind='crawl' GROUP BY search_id) latest ON latest.id=j.id")}
        busy_crawls = {row[0] for row in db.execute("SELECT DISTINCT search_id FROM jobs WHERE kind='crawl' AND status IN ('queued','running')")}
        for search in searches:
            search['older_complete'] = search['complete']
            search['complete'] = int(search['older_complete'] and not search['refresh_pending'])
            search['display_name'] = search_display_name(search)
            search['site_name'] = source_rows[search['source_id']]['name']
            recent = latest_crawls.get(search['id'])
            search['last_crawl'] = dict(recent) if recent else None
            search['busy'] = search['id'] in busy_crawls
            search['enabled'] = bool(source_rows[search['source_id']]['enabled']) and source_rows[search['source_id']]['deleted_at'] is None
        collections = []
        folders = {row['query_key']:row['folder_name'] for row in db.execute('SELECT query_key,folder_name FROM search_roots')}
        children_by_parent = {}
        for child in searches:
            children_by_parent.setdefault(child['collection_id'],[]).append(child)
        for parent in db.execute('SELECT * FROM collections WHERE deleted_at IS NULL ORDER BY id DESC'):
            children = children_by_parent.get(parent['id'],[])
            if not children:
                continue
            collections.append(dict(parent, display_name=search_display_name(parent), folder_name=folders.get(query_key(parent['tags']),parent['folder_name']), children=[child['id'] for child in children],
                                    count=sum(child['count'] for child in children), downloaded=sum(child['downloaded'] for child in children),
                                    available=sum(child['available'] for child in children),
                                    complete=all(child['complete'] for child in children),
                                    older_complete=all(child['older_complete'] for child in children),
                                    busy=any(child['busy'] for child in children),
                                    exhausted=sum(bool(child['complete']) for child in children)))
        return dict(tag_index=tag_index.status(db),searches=searches,collections=collections,settings={
                    'default_path':read_setting(db,'default_path'),'download_root':str(root),
                    'delay':float(read_setting(db,'delay','2'))})

    @app.get('/api/library')
    def library_state():
        with database() as db:
            return jsonify(load_library(db))

    @app.get('/api/sites')
    def site_state():
        with database() as db:
            return jsonify(load_sites(db))

    @app.get('/api/storage')
    def storage_state():
        return jsonify(root_available=root.is_dir())

    @app.get('/api/state')
    def state():
        # Preserve the aggregate endpoint for existing API clients.
        with database() as db:
            payload=load_library(db)
            payload.update(load_sites(db))
            payload['settings']['root_available']=root.is_dir()
            if request.args.get('activity') != '0':
                payload.update(load_activity(db,activity_clients(db)))
            return jsonify(payload)

    def activity_clients(db):
        return {row['id']:BooruSource(dict(row)) for row in db.execute('SELECT id,name,url,api,api_url,post_path FROM sources')}

    @app.get('/api/activity')
    def activity_state():
        if request.args.get('records') == '1':
            summary, _ = snapshot.read()
            if summary is None:
                return jsonify(activity_pages=None)
            with database() as db:
                return jsonify(activity_records(db, activity_clients(db), summary['activity_by_kind']))
        with database() as db:
            clients = activity_clients(db)
            return jsonify(load_activity(db, clients, paged=request.args.get('paged') == '1'))

    @app.get('/api/activity/summary')
    def activity_summary():
        summary, failed = snapshot.read()
        with database() as db:
            bulk = bulk_downloads.activity(db) if getattr(db, 'is_mysql', False) else []
        return jsonify(**(summary or {}), activity_counts_failed=failed, bulk_downloads=bulk)


