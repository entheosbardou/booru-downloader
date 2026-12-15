"""Exercise real MySQL dispatch and optionally measure a two-million-job queue."""
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from statistics import median
from time import monotonic

from test_bulk_downloads import seed_numbers, seed_site


def insert_job(db, search, post, *, priority=0, delay=0):
    return db.raw_execute('''INSERT INTO jobs (kind,search_id,total,created,message,download_post_id,priority,available_at)
        VALUES ('download',%s,1,UTC_TIMESTAMP(6),'',%s,%s,TIMESTAMPADD(SECOND,%s,UTC_TIMESTAMP(6)))''',
        (search, post, priority, delay)).lastrowid


def fixture(app):
    with app.database() as db:
        assert not db.raw_execute('SELECT 1 FROM collections LIMIT 1').fetchone(), 'Use a fresh fixture database.'
        seed_numbers(db)
        collection = app.create_collection(db, 'dispatcher fixture', '', 1)
        searches = [seed_site(db, collection, name, 40) for name in ('first-site', 'second-site', 'cooldown-site')]
        for search in searches:
            posts = [r[0] for r in db.raw_execute('SELECT post_id FROM collection_posts WHERE search_id=%s ORDER BY post_id',
                                                  (search,)).fetchall()]
            for post in posts[:10]:
                insert_job(db, search, post, priority=10, delay=3600)
            for post in posts[10:]:
                insert_job(db, search, post)
        db.raw_execute('''INSERT INTO source_runtime (source_id,backoff_until)
            SELECT source_id,TIMESTAMPADD(HOUR,1,UTC_TIMESTAMP(6)) FROM collection_sources WHERE id=%s''', (searches[2],))

    with ThreadPoolExecutor(max_workers=10) as workers:
        first = list(workers.map(app.claim_job, ['download'] * 10))
        # A shortlisted snapshot can go stale. Give idle workers a fresh
        # snapshot, just as the app's normal worker loop does.
        second = list(workers.map(app.claim_job, ['download'] * first.count(None)))
    jobs = [job for job in first + second if job is not None]
    assert len(jobs) == len({job['id'] for job in jobs}) == 10, [dict(job) for job in jobs]
    assert all(job['search_id'] in searches[:2] and job['priority'] == 0 for job in jobs)
    assert sum(job['search_id'] == searches[0] for job in jobs) == 5
    assert app.claim_job('download') is None

    with app.database() as db:
        finished = [next(job['id'] for job in jobs if job['search_id'] == search) for search in searches[:2]]
        db.raw_execute("UPDATE jobs SET status='done' WHERE id IN (%s,%s)", finished)
        target = next(job for job in jobs if job['search_id'] == searches[0] and job['id'] not in finished)
        duplicate = insert_job(db, searches[1], target['download_post_id'], priority=100)
        db.raw_execute('''UPDATE sources SET enabled=0
            WHERE id=(SELECT source_id FROM collection_sources WHERE id=%s)''', (searches[0],))
    with app.database() as db:
        # A prepared candidate can be canceled while a worker waits for the lock.
        candidates = app.download_dispatch.candidates(db, app.DOWNLOAD_WORKERS, app.DOWNLOADS_PER_SITE)
        if candidates:
            marks = ','.join(['%s'] * len(candidates))
            db.raw_execute(f"UPDATE jobs SET cancel=1 WHERE id IN ({marks})", candidates)
        db.execute('BEGIN IMMEDIATE')
        assert app.download_dispatch.winner(db, [duplicate, *candidates], 10, 5) is None

    print('PASS: concurrent claims, site and global limits, delayed jobs, cooldown, duplicate exclusion and stale candidates')
    return collection, searches


def benchmark(app, collection, searches):
    with app.database() as db:
        db.raw_execute("UPDATE jobs SET status='done' WHERE status IN ('queued','running')")
        primary = seed_site(db, collection, 'large-queue', 256)
        first_post = db.raw_execute('SELECT MIN(post_id) FROM collection_posts WHERE search_id=%s', (primary,)).fetchone()[0]

    def add_jobs(chunks, search, *, delay=0):
        for _ in range(chunks):
            with app.database() as db:
                db.raw_execute('''INSERT INTO jobs(kind,search_id,total,created,message,download_post_id,available_at)
                    SELECT 'download',%s,1,UTC_TIMESTAMP(6),'',%s+MOD(n,256),TIMESTAMPADD(SECOND,%s,UTC_TIMESTAMP(6))
                    FROM fixture_numbers''', (search, first_post, delay))

    def stats(db):
        return sum(int(value) for _, value in db.raw_execute('''SHOW SESSION STATUS WHERE Variable_name IN
            ('Handler_read_first','Handler_read_key','Handler_read_next','Handler_read_prev',
             'Handler_read_rnd','Handler_read_rnd_next')''').fetchall())

    def measure(label):
        samples = []
        with app.database() as db:
            plan = db.raw_execute('EXPLAIN FORMAT=TREE ' + app.download_dispatch.HEAD_QUERY, (primary, 8)).fetchone()[0]
            assert 'jobs_dispatch_head' in plan and 'Sort:' not in plan, plan
            for _ in range(20):
                start_reads = stats(db)
                started = monotonic()
                ids = app.download_dispatch.candidates(db, 10, 5)
                db.execute('BEGIN IMMEDIATE')
                lock_started = monotonic()
                winner = app.download_dispatch.winner(db, ids, 10, 5)
                db.commit()
                finished = monotonic()
                assert winner is not None
                samples.append((stats(db) - start_reads, finished - started, finished - lock_started))
        reads = median(sample[0] for sample in samples)
        latency = median(sample[1] for sample in samples)
        locked = median(sample[2] for sample in samples)
        print(f'{label}: median {reads:.0f} handler reads, {latency*1000:.1f} ms lookup + claim, {locked*1000:.1f} ms final lock')
        return reads

    add_jobs(5, primary)
    baseline = measure('500,000 jobs in one search')
    add_jobs(15, primary)
    concentrated = measure('2,000,000 jobs in one search')
    assert concentrated <= max(250, baseline * 2), (baseline, concentrated)
    with app.database() as db:
        boundary = db.raw_execute('SELECT MAX(id) FROM jobs').fetchone()[0]
        # Split the fixture across sites in bounded transactions.
    for index, search in enumerate(searches[:2], start=1):
        lo = boundary - index * 500_000
        for after in range(lo, lo + 500_000, 50_000):
            with app.database() as db:
                db.raw_execute('UPDATE jobs SET search_id=%s WHERE id>%s AND id<=%s', (search, after, after + 50_000))
    with app.database() as db:
        db.raw_execute('''UPDATE sources SET enabled=1 WHERE id IN
            (SELECT source_id FROM collection_sources WHERE id IN (%s,%s))''', searches[:2])
    assert measure('2,000,000 jobs across three sites') <= 400


if __name__ == '__main__':
    if os.environ.get('MYSQL_DATABASE') != 'booru_bulk_test_dispatch' or os.environ.get('DISABLE_WORKER') != '1':
        raise SystemExit('Use a fresh synthetic booru_bulk_test_dispatch database with DISABLE_WORKER=1.')
    import app

    collection, searches = fixture(app)
    if '--large' in sys.argv:
        benchmark(app, collection, searches)
