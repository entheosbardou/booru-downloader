"""Persist downloaded membership and update per-search totals from changed posts."""
from threading import Event

VERSION = 'stored_download_counts_v1'
WAKE = Event()


def downloaded_post(post_id):
    return f"""EXISTS(SELECT 1 FROM post_media saved_media
              JOIN media_files saved_link ON saved_link.media_id=saved_media.id
              JOIN file_locations saved_location ON saved_location.file_id=saved_link.file_id
              WHERE saved_media.post_id={post_id} AND saved_location.status='present')"""


def enqueue_memberships(db, search_id, post_id=None):
    scope = ' AND cp.post_id=%s' if post_id is not None else ''
    args = (search_id, post_id) if post_id is not None else (search_id,)
    result = db.raw_execute(f"""INSERT IGNORE INTO download_count_pending(post_id)
        SELECT cp.post_id FROM collection_posts cp WHERE cp.search_id=%s{scope}
          AND {downloaded_post('cp.post_id')} ORDER BY cp.post_id""", args)
    if result.rowcount:
        db.download_counts_dirty = True


def enqueue_files(db, file_ids):
    if not file_ids:
        return
    slots = ','.join(['%s'] * len(file_ids))
    result = db.raw_execute(f"""INSERT IGNORE INTO download_count_pending(post_id)
        SELECT DISTINCT m.post_id FROM media_files mf JOIN post_media m ON m.id=mf.media_id
        WHERE mf.file_id IN ({slots}) ORDER BY m.post_id""", sorted(file_ids))
    if result.rowcount:
        db.download_counts_dirty = True


def step(db):
    candidate = db.raw_execute('SELECT post_id FROM download_count_pending ORDER BY post_id LIMIT 1').fetchone()
    if candidate is None:
        return False
    post_id = candidate[0]
    # Membership writers also lock their rows before touching the pending marker or totals.
    memberships = db.raw_execute("""SELECT search_id,downloaded FROM collection_posts
        WHERE post_id=%s ORDER BY search_id FOR UPDATE""", (post_id,)).fetchall()
    pending = db.raw_execute('SELECT post_id FROM download_count_pending WHERE post_id=%s FOR UPDATE', (post_id,)).fetchone()
    if not pending:
        return True
    present = int(db.raw_execute(f"SELECT {downloaded_post('%s')}", (post_id,)).fetchone()[0])
    for search_id, previous in memberships:
        if previous == present:
            continue
        db.raw_execute('UPDATE collection_posts SET downloaded=%s WHERE search_id=%s AND post_id=%s',
                       (present, search_id, post_id))
        db.raw_execute('UPDATE search_counts SET downloaded=downloaded+%s WHERE search_id=%s',
                       (present-previous, search_id))
    db.raw_execute('DELETE FROM download_count_pending WHERE post_id=%s', (post_id,))
    return True


def run(database, logger):
    while True:
        WAKE.clear()
        try:
            with database() as db:
                pending = step(db)
        except Exception:
            logger.exception('Download count update failed')
            WAKE.wait(2)
        else:
            if not pending:
                # The durable queue also handles restarts or changes committed by another process.
                WAKE.wait(2)


def backfill(db):
    """Backfill and verify the projection while application writers are stopped."""
    searches = db.raw_execute('SELECT id,deleted_at FROM collection_sources ORDER BY id').fetchall()
    for search_id, deleted_at in searches:
        after = 0
        while True:
            with db:
                rows = db.raw_execute(f"""SELECT cp.post_id,cp.downloaded,{downloaded_post('cp.post_id')}
                    FROM collection_posts cp WHERE cp.search_id=%s AND cp.post_id>%s
                    ORDER BY cp.post_id LIMIT 500""", (search_id, after)).fetchall()
                if not rows:
                    break
                delta = 0
                for present in (0, 1):
                    ids = [post_id for post_id, old, actual in rows if old != actual and actual == present]
                    if ids:
                        slots = ','.join(['%s'] * len(ids))
                        db.raw_execute(f'UPDATE collection_posts SET downloaded=%s WHERE search_id=%s AND post_id IN ({slots})',
                                       (present, search_id, *ids))
                        delta += len(ids) if present else -len(ids)
                if delta:
                    db.raw_execute('UPDATE search_counts SET downloaded=downloaded+%s WHERE search_id=%s',
                                   (delta, search_id))
                after = rows[-1][0]
        with db:
            count = db.raw_execute(f"""SELECT COUNT(*),COALESCE(SUM(cp.downloaded),0),
                COALESCE(SUM({downloaded_post('cp.post_id')}),0),
                COALESCE(SUM(p.source_id<>s.source_id),0)
                FROM collection_posts cp JOIN posts p ON p.id=cp.post_id
                JOIN collection_sources s ON s.id=cp.search_id WHERE cp.search_id=%s""", (search_id,)).fetchone()
            stored = db.raw_execute('SELECT total,downloaded FROM search_counts WHERE search_id=%s', (search_id,)).fetchone()
            saved, downloaded = stored or (0, 0)
            if (deleted_at is None and saved != count[0]) or downloaded != count[1] or count[1] != count[2] or count[3]:
                raise RuntimeError(f'Saved totals, download flags, or source ownership failed validation for search {search_id}')
    with db:
        duplicate_site = db.raw_execute("""SELECT 1 FROM collection_sources WHERE deleted_at IS NULL
            GROUP BY collection_id,source_id HAVING COUNT(*)>1 LIMIT 1""").fetchone()
        if duplicate_site:
            raise RuntimeError('A collection contains multiple active searches for the same site')
        db.raw_execute('INSERT IGNORE INTO schema_migrations(version) VALUES(%s)', (VERSION,))
    return len(searches)


if __name__ == '__main__':
    import argparse
    from mysql_store import connect

    parser = argparse.ArgumentParser(description=backfill.__doc__)
    parser.add_argument('--writers-stopped', action='store_true', required=True)
    parser.parse_args()
    connection = connect(read_timeout=None)
    try:
        searched = backfill(connection)
        print(f'Backfilled and verified download counts across {searched} site searches.')
    finally:
        connection.close()
