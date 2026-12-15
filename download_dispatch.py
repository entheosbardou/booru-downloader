"""Find each search's queue head before taking the dispatcher lock."""
from collections import Counter, defaultdict
from itertools import batched


HEAD_SIZE = 8
SEARCHES_PER_QUERY = 64
SEARCHES_PER_CLAIM = 16

HEAD_QUERY = '''SELECT id,search_id,priority,available_at FROM jobs FORCE INDEX (jobs_dispatch_head)
    WHERE search_id=%s AND kind='download' AND status='queued' AND cancel=0
    ORDER BY priority DESC,id LIMIT %s'''


def candidates(db, max_workers, per_site):
    running = db.raw_execute('''
        SELECT s.source_id,j.download_post_id FROM jobs j JOIN collection_sources s ON s.id=j.search_id
        WHERE j.kind='download' AND j.status='running' LIMIT %s
    ''', (max_workers,)).fetchall()
    if len(running) >= max_workers:
        return []
    active = Counter(site for site, _ in running)
    running_posts = {post for _, post in running if post is not None}
    searches = {search: (active[site], last_started) for search, site, last_started in db.raw_execute('''
        SELECT s.id,s.source_id,COALESCE(UNIX_TIMESTAMP(rt.last_download_started_at),0)
        FROM collection_sources s JOIN sources src ON src.id=s.source_id
        LEFT JOIN source_runtime rt ON rt.source_id=s.source_id
        WHERE s.deleted_at IS NULL AND src.deleted_at IS NULL AND src.enabled=1
        AND (rt.backoff_until IS NULL OR rt.backoff_until<=UTC_TIMESTAMP(6))
    ''').fetchall() if active[site] < per_site}

    ready = defaultdict(list)
    head_counts = Counter()
    for group in batched(searches, SEARCHES_PER_QUERY):
        heads = ' UNION ALL '.join(f'({HEAD_QUERY})' for _ in group)
        args = [value for search in group for value in (search, HEAD_SIZE)]
        # Each branch has a constant search ID, allowing MySQL to return index
        # order directly. Apply readiness after the bounded index lookup.
        rows = db.raw_execute(f'''
            SELECT h.search_id,h.id,h.priority,h.available_at<=UTC_TIMESTAMP(6),j.download_post_id
            FROM ({heads}) h JOIN jobs j ON j.id=h.id
        ''', args).fetchall()
        for search, jid, priority, is_ready, post in rows:
            head_counts[search] += 1
            if is_ready and post not in running_posts:
                ready[search].append((-priority, jid))

    # A future-dated or duplicate head must not hide ready jobs behind it.
    # The date index skips future rows entirely in this uncommon fallback.
    for search in searches:
        if head_counts[search] == HEAD_SIZE and not ready.get(search):
            post_filter = ''
            if running_posts:
                marks = ','.join(['%s'] * len(running_posts))
                post_filter = f' AND (download_post_id IS NULL OR download_post_id NOT IN ({marks}))'
            rows = db.raw_execute('''
                SELECT id,priority FROM jobs FORCE INDEX (jobs_claim)
                WHERE kind='download' AND status='queued' AND available_at<=UTC_TIMESTAMP(6)
                AND search_id=%s AND cancel=0
            ''' + post_filter + ' ORDER BY priority DESC,id LIMIT %s', (search, *running_posts, HEAD_SIZE))
            for jid, priority in rows.fetchall():
                ready[search].append((-priority, jid))

    order = sorted(ready, key=lambda search: (*searches[search], min(ready[search])[1]))
    return [jid for search in order[:SEARCHES_PER_CLAIM] for _, jid in ready[search]]


def winner(db, ids, max_workers, per_site):
    """Recheck only the shortlist while the caller holds the dispatcher lock."""
    marks = ','.join('?' for _ in ids)
    return db.execute(f'''
        WITH running AS (
            SELECT s.source_id,j.download_post_id
            FROM jobs j JOIN collection_sources s ON s.id=j.search_id
            WHERE j.kind='download' AND j.status='running'
        ), active AS (
            SELECT source_id,COUNT(*) AS total FROM running GROUP BY source_id
        ), ranked AS (
            SELECT j.id,COALESCE(a.total,0) AS active_count,rt.last_download_started_at,
                   ROW_NUMBER() OVER (PARTITION BY j.search_id ORDER BY j.priority DESC,j.id) AS search_rank
            FROM jobs j FORCE INDEX (PRIMARY)
            STRAIGHT_JOIN collection_sources s ON s.id=j.search_id
            STRAIGHT_JOIN sources src ON src.id=s.source_id
            LEFT JOIN source_runtime rt ON rt.source_id=s.source_id
            LEFT JOIN active a ON a.source_id=s.source_id
            WHERE j.id IN ({marks}) AND j.kind='download' AND j.status='queued'
            AND j.cancel=0 AND j.available_at<=UTC_TIMESTAMP(6) AND s.deleted_at IS NULL
            AND src.enabled=1 AND src.deleted_at IS NULL AND COALESCE(a.total,0)<?
            AND (rt.backoff_until IS NULL OR rt.backoff_until<=UTC_TIMESTAMP(6))
            AND NOT EXISTS (SELECT 1 FROM running r WHERE r.download_post_id=j.download_post_id)
        )
        SELECT j.* FROM ranked r JOIN jobs j ON j.id=r.id
        WHERE r.search_rank=1 AND (SELECT COUNT(*) FROM running)<?
        ORDER BY r.active_count,r.last_download_started_at,r.id LIMIT 1
    ''', (*ids, per_site, max_workers)).fetchone()
