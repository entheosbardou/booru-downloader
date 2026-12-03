"""Verify a collection's saved file locations and repair its download counts."""
from pathlib import Path
from stat import S_ISDIR, S_ISREG

from download_counts import downloaded_post, enqueue_files


BATCH_SIZE = 250


def file_status(root, relative_path, expected_size):
    relative = Path(relative_path)
    path = (root / relative).resolve()
    if relative.is_absolute() or '..' in relative.parts or root not in path.parents:
        raise ValueError('A saved file path is outside download storage.')
    try:
        info = path.stat()
    except FileNotFoundError:
        # Avoid treating an unavailable root as a collection of missing files.
        if not S_ISDIR(root.stat().st_mode):
            raise ValueError('Download storage is unavailable.')
        return 'missing'
    return ('present' if S_ISREG(info.st_mode) and info.st_size > 0
            and (expected_size is None or info.st_size == expected_size) else 'missing')


def check_batch_files(database, post_ids, root, checked):
    slots = ','.join(['%s'] * len(post_ids))
    with database() as db:
        locations = db.raw_execute(f"""
            SELECT DISTINCT l.id,l.file_id,l.relative_path,r.configured_path,l.status,
                   l.downloaded_at,f.size_bytes
            FROM post_media m JOIN media_files mf ON mf.media_id=m.id
            JOIN files f ON f.id=mf.file_id JOIN file_locations l ON l.file_id=f.id
            JOIN storage_roots r ON r.id=l.storage_root_id
            WHERE m.post_id IN ({slots}) ORDER BY l.id
        """, post_ids).fetchall()
    changes = []
    for location_id, file_id, relative, configured, previous, downloaded_at, size in locations:
        if location_id in checked:
            continue
        if Path(configured).resolve() != root:
            raise ValueError('A saved file uses a download root that is unavailable.')
        current = file_status(root, relative, size)
        checked.add(location_id)
        if current != previous:
            changes.append((current, location_id, file_id, previous, downloaded_at))
    if not changes:
        return
    with database() as db:
        affected = set()
        for current, location_id, file_id, previous, downloaded_at in changes:
            changed = db.raw_execute("""
                UPDATE file_locations SET status=%s,last_checked_at=UTC_TIMESTAMP(6)
                WHERE id=%s AND file_id=%s AND status=%s AND downloaded_at=%s
            """, (current, location_id, file_id, previous, downloaded_at)).rowcount
            if changed:
                affected.add(file_id)
        enqueue_files(db, affected)


def repair_batch_memberships(database, search_id, post_ids):
    slots = ','.join(['%s'] * len(post_ids))
    scope = f'cp.search_id=%s AND cp.post_id IN ({slots})'
    args = (search_id, *post_ids)
    with database() as db:
        # Match the tally worker's lock order. Keep file I/O outside this transaction.
        db.raw_execute(f"""
            SELECT cp.post_id FROM collection_posts cp WHERE {scope} ORDER BY cp.post_id FOR UPDATE
        """, args).fetchall()
        rows = db.raw_execute(f"""
            SELECT cp.post_id,cp.downloaded,{downloaded_post('cp.post_id')}
            FROM collection_posts cp WHERE {scope}
        """, args).fetchall()
        delta = 0
        for status in (0, 1):
            changed = [post_id for post_id, previous, present in rows if previous != present and present == status]
            if changed:
                changed_slots = ','.join(['%s'] * len(changed))
                db.raw_execute(f"""
                    UPDATE collection_posts SET downloaded=%s WHERE search_id=%s AND post_id IN ({changed_slots})
                """, (status, search_id, *changed))
                delta += len(changed) if status else -len(changed)
        if delta:
            db.raw_execute('UPDATE search_counts SET downloaded=downloaded+%s WHERE search_id=%s',
                           (delta, search_id))


def recount_search(database, search_id):
    with database() as db:
        # Serialize the exact recount with transactions that increment this tally.
        db.raw_execute("""
            INSERT INTO search_counts(search_id,total,downloaded)
            SELECT s.id,0,0 FROM collection_sources s WHERE s.id=%s AND s.deleted_at IS NULL
            ON DUPLICATE KEY UPDATE downloaded=search_counts.downloaded
        """, (search_id,))
        total, downloaded = db.raw_execute("""
            SELECT COUNT(*),COALESCE(SUM(downloaded),0) FROM collection_posts WHERE search_id=%s
        """, (search_id,)).fetchone()
        db.raw_execute('UPDATE search_counts SET total=%s,downloaded=%s WHERE search_id=%s',
                       (total, downloaded, search_id))


def verify_collection_downloads(database, ids, root):
    if not root.is_dir():
        raise ValueError('Download storage is unavailable.')
    checked = set()
    for search_id in sorted(ids):
        with database() as db:
            last_id = db.raw_execute('SELECT MAX(post_id) FROM collection_posts WHERE search_id=%s',
                                     (search_id,)).fetchone()[0]
        after = 0
        while last_id is not None and after < last_id:
            with database() as db:
                post_ids = [row[0] for row in db.raw_execute("""
                    SELECT post_id FROM collection_posts
                    WHERE search_id=%s AND post_id>%s AND post_id<=%s ORDER BY post_id LIMIT %s
                """, (search_id, after, last_id, BATCH_SIZE)).fetchall()]
            if not post_ids:
                break
            check_batch_files(database, post_ids, root, checked)
            repair_batch_memberships(database, search_id, post_ids)
            after = post_ids[-1]
        recount_search(database, search_id)
    return len(checked)
