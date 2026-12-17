"""Expand durable Download all saved requests into ordinary download jobs."""
from collections import Counter
from threading import Event
from urllib.parse import urlparse

from pymysql.err import OperationalError

from adapters import safe_subdir


BATCH = 1000
WAKE = Event()


def submit(db, collection_id, search_id, label, folder, collection_name, searches):
    """Caller holds the dispatcher lock. Read one indexed boundary per site."""
    scope = f'search:{search_id}' if search_id is not None else f'collection:{collection_id}'
    existing = db.raw_execute('SELECT id FROM bulk_download_requests WHERE active_scope=%s', (scope,)).fetchone()
    if existing:
        return existing[0], True

    root_id = db.storage_root(folder)
    request_id = db.raw_execute('''
        INSERT INTO bulk_download_requests
          (collection_id,search_id,active_scope,label,storage_root_id,destination_folder,collection_name,status)
        VALUES (%s,%s,%s,%s,%s,%s,%s,'queueing')
    ''', (collection_id, search_id, scope, label, root_id, folder, collection_name)).lastrowid
    for search in searches:
        source = db.raw_execute('''
            SELECT url,download_subdir FROM sources WHERE id=%s AND enabled=1 AND deleted_at IS NULL
        ''', (search['source_id'],)).fetchone()
        if source is None:
            continue
        boundary = db.raw_execute('''
            SELECT added_key FROM result_order FORCE INDEX (result_order_added_key)
            WHERE search_id=%s ORDER BY added_key DESC LIMIT 1
        ''', (search['id'],)).fetchone()
        if boundary:
            subdir = safe_subdir(source[1]) or urlparse(source[0]).hostname or ''
            db.raw_execute('''
                INSERT INTO bulk_download_sources (request_id,search_id,source_subdir,through_key)
                VALUES (%s,%s,%s,%s)
            ''', (request_id, search['id'], subdir, boundary[0]))
    finish_if_done(db, request_id)
    return request_id, False


def finish_if_done(db, request_id):
    db.raw_execute('''
        UPDATE bulk_download_requests SET status='done',active_scope=NULL
        WHERE id=%s AND status='queueing' AND NOT EXISTS (
            SELECT 1 FROM bulk_download_sources WHERE request_id=%s AND done=0
        )
    ''', (request_id, request_id))


def cancel(db, request_id=None):
    scope = ' AND id=%s' if request_id is not None else ''
    return db.raw_execute('''
        UPDATE bulk_download_requests SET status='cancelled',active_scope=NULL
        WHERE status='queueing'
    ''' + scope, (request_id,) if request_id is not None else ()).rowcount


def dismiss_history(db, *, request_id=None, through=None):
    scope = ' AND id=%s' if request_id is not None else ' AND id<=%s ORDER BY id LIMIT %s'
    args = (request_id,) if request_id is not None else (through, BATCH)
    return db.raw_execute('''
        UPDATE bulk_download_requests SET dismissed_at=UTC_TIMESTAMP(6)
        WHERE dismissed_at IS NULL AND status IN ('done','cancelled')
    ''' + scope, args).rowcount


def remove_search(db, search_id):
    """Close checkpoints before the regular purge can cascade-delete them."""
    requests = db.raw_execute('''
        SELECT r.id FROM bulk_download_requests r JOIN bulk_download_sources b ON b.request_id=r.id
        WHERE b.search_id=%s AND b.done=0 AND r.status='queueing' ORDER BY r.id FOR UPDATE
    ''', (search_id,)).fetchall()
    for (request_id,) in requests:
        db.raw_execute('''
            UPDATE bulk_download_sources SET done=1 WHERE request_id=%s AND search_id=%s
        ''', (request_id, search_id))
        db.raw_execute('''
            UPDATE bulk_download_requests SET unavailable_sources=unavailable_sources+1 WHERE id=%s
        ''', (request_id,))
        finish_if_done(db, request_id)


def activity(db):
    columns = ('id', 'label', 'status', 'scanned', 'enqueued', 'already_saved',
               'already_queued', 'errors', 'unavailable_sources')
    fields = ','.join(columns)
    rows = db.raw_execute(f'''
        (SELECT {fields} FROM bulk_download_requests WHERE status='queueing' ORDER BY id DESC)
        UNION ALL
        (SELECT {fields} FROM bulk_download_requests
         WHERE dismissed_at IS NULL AND status IN ('done','cancelled') ORDER BY id DESC LIMIT 10)
        ORDER BY (status='queueing') DESC,id DESC
    ''').fetchall()
    return [dict(zip(columns, row)) for row in rows]


def next_batch(db):
    work = db.execute('''
        SELECT b.id,b.request_id,b.search_id,b.after_key,b.through_key,
               (s.deleted_at IS NULL AND src.deleted_at IS NULL AND src.enabled=1) AS available
        FROM bulk_download_requests r JOIN bulk_download_sources b ON b.request_id=r.id AND b.done=0
        JOIN collection_sources s ON s.id=b.search_id JOIN sources src ON src.id=s.source_id
        WHERE r.status='queueing'
        ORDER BY r.last_batch_at,r.id,b.last_batch_at,b.id LIMIT 1
    ''').fetchone()
    if not work:
        return None
    rows = db.raw_execute('''
        SELECT added_key,post_id FROM result_order FORCE INDEX (result_order_added_key)
        WHERE search_id=%s AND added_key>%s AND added_key<=%s ORDER BY added_key LIMIT %s
    ''', (work['search_id'], work['after_key'], work['through_key'], BATCH)).fetchall() if work['available'] else []
    exhausted = len(rows) < BATCH or rows[-1][0] == work['through_key']
    return work, rows, exhausted


def eligible_posts(db, search_id, through_key, post_ids):
    marks = ','.join(['%s'] * len(post_ids))
    # Skip takes an exclusive post lock before removing membership and jobs. A
    # busy post is retried with the same checkpoint without holding up dispatch.
    locked = [row[0] for row in db.raw_execute(f'''
        SELECT id FROM posts WHERE id IN ({marks})
        AND availability_status NOT IN ('skipped','empty_redirect') ORDER BY id FOR SHARE NOWAIT
    ''', post_ids).fetchall()]
    if not locked:
        return []
    marks = ','.join(['?'] * len(locked))
    return db.execute(f'''
        SELECT m.post_id,media.id AS media_id,
            EXISTS(SELECT 1 FROM downloads d WHERE d.post_id=m.post_id) AS saved,
            EXISTS(SELECT 1 FROM jobs j WHERE j.kind='download' AND j.status IN ('queued','running')
                   AND j.download_post_id=m.post_id) AS pending
        FROM matches m LEFT JOIN post_media media ON media.post_id=m.post_id
            AND media.media_role='original' AND media.position=0
        WHERE m.search_id=? AND m.added_key<=? AND m.post_id IN ({marks})
    ''', (search_id, through_key, *locked)).fetchall()


def insert_jobs(db, request, checkpoint, posts):
    values = ','.join(["('download',%s,1,UTC_TIMESTAMP(6),'',%s,%s)"] * len(posts))
    args = [value for post_id in posts for value in (checkpoint['search_id'], post_id, checkpoint['id'])]
    first = db.raw_execute('''
        INSERT INTO jobs (kind,search_id,total,created,message,download_post_id,bulk_download_source_id)
        VALUES
    ''' + values, args).lastrowid
    # InnoDB returns the first generated ID. The checkpoint ID limits the join
    # to this batch even if an unrelated insert interleaves auto-increment IDs.
    inserted = db.raw_execute('''
        INSERT INTO download_jobs (job_id,media_id,storage_root_id,destination_folder,collection_name,source_subdir)
        SELECT j.id,m.id,%s,%s,%s,%s
        FROM jobs j JOIN post_media m ON m.post_id=j.download_post_id AND m.media_role='original' AND m.position=0
        WHERE j.bulk_download_source_id=%s AND j.id>=%s
    ''', (request['storage_root_id'], request['destination_folder'], request['collection_name'],
          checkpoint['source_subdir'], checkpoint['id'], first)).rowcount
    if inserted != len(posts):
        raise RuntimeError('Bulk download job payloads did not match the queued jobs.')


def commit_batch(db, work, rows, exhausted):
    """Write one batch and its checkpoint atomically, with bounded lock work."""
    db.execute('BEGIN IMMEDIATE')
    request = db.execute('SELECT * FROM bulk_download_requests WHERE id=? FOR UPDATE', (work['request_id'],)).fetchone()
    if not request or request['status'] != 'queueing':
        return 0
    checkpoint = db.execute('''
        SELECT b.*,(s.deleted_at IS NULL AND c.deleted_at IS NULL AND s.collection_id=r.collection_id
              AND src.deleted_at IS NULL AND src.enabled=1) AS available
        FROM bulk_download_sources b JOIN collection_sources s ON s.id=b.search_id
        JOIN bulk_download_requests r ON r.id=b.request_id JOIN collections c ON c.id=r.collection_id
        JOIN sources src ON src.id=s.source_id WHERE b.id=?
    ''', (work['id'],)).fetchone()
    if not checkpoint or checkpoint['done'] or checkpoint['after_key'] != work['after_key']:
        return 0
    if not checkpoint['available']:
        db.raw_execute('UPDATE bulk_download_sources SET done=1 WHERE id=%s', (checkpoint['id'],))
        db.raw_execute('''
            UPDATE bulk_download_requests SET unavailable_sources=unavailable_sources+1,last_batch_at=UTC_TIMESTAMP(6)
            WHERE id=%s
        ''', (request['id'],))
        finish_if_done(db, request['id'])
        return 0
    if not work['available']:
        return 0

    totals = Counter()
    posts = []
    if rows:
        eligible = eligible_posts(db, checkpoint['search_id'], checkpoint['through_key'], [row[1] for row in rows])
        for post_id, media_id, saved, pending in eligible:
            if saved:
                totals['saved'] += 1
            elif pending:
                totals['pending'] += 1
            elif media_id is None:
                totals['errors'] += 1
            else:
                posts.append(post_id)
        if posts:
            insert_jobs(db, request, checkpoint, posts)
    db.raw_execute('''
        UPDATE bulk_download_sources SET after_key=%s,done=%s,last_batch_at=UTC_TIMESTAMP(6) WHERE id=%s
    ''', (rows[-1][0] if rows else checkpoint['after_key'], exhausted, checkpoint['id']))
    db.raw_execute('''
        UPDATE bulk_download_requests SET scanned=scanned+%s,enqueued=enqueued+%s,already_saved=already_saved+%s,
            already_queued=already_queued+%s,errors=errors+%s,last_batch_at=UTC_TIMESTAMP(6) WHERE id=%s
    ''', (len(rows), len(posts), totals['saved'], totals['pending'], totals['errors'], request['id']))
    if exhausted:
        finish_if_done(db, request['id'])
    return len(posts)


def run(database, logger, downloads_wake):
    while True:
        WAKE.clear()
        try:
            with database() as db:
                batch = next_batch(db)
            if batch is None:
                WAKE.wait(2)
                continue
            with database() as db:
                enqueued = commit_batch(db, *batch)
            if enqueued:
                downloads_wake.set()
            # Give dispatchers and user actions a chance between transactions.
            WAKE.wait(0.05)
        except OperationalError as exc:
            if exc.args[0] not in (1205, 1213, 3572):
                logger.exception('Bulk download queue error')
            WAKE.wait(1)
        except Exception:
            logger.exception('Bulk download queue error')
            WAKE.wait(3)
