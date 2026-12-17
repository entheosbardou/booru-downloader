"""Integration checks for a fresh, isolated MySQL database named booru_bulk_test."""
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from time import monotonic
from unittest.mock import patch


def call(client, path, body=None, status=200):
    response = client.get(path) if body is None else client.post(path, json=body)
    assert response.status_code == status, (path, response.status_code, response.get_data(as_text=True))
    return response.get_json()


def seed_numbers(db):
    db.raw_execute('CREATE TABLE fixture_numbers (n INT PRIMARY KEY)')
    db.raw_execute('CREATE TABLE fixture_digits (n INT PRIMARY KEY)')
    db.raw_execute('INSERT INTO fixture_digits VALUES (0),(1),(2),(3),(4),(5),(6),(7),(8),(9)')
    db.raw_execute('''
        INSERT INTO fixture_numbers SELECT a.n+10*b.n+100*c.n+1000*d.n+10000*e.n
        FROM fixture_digits a CROSS JOIN fixture_digits b CROSS JOIN fixture_digits c
        CROSS JOIN fixture_digits d CROSS JOIN fixture_digits e
    ''')


def seed_site(db, collection_id, name, count):
    source_id = db.raw_execute('INSERT INTO sources(name,url,api) VALUES (%s,%s,%s)',
                               (name, f'https://{name}.example.test', 'danbooru')).lastrowid
    search_id = db.raw_execute('''
        INSERT INTO collection_sources (collection_id,active_collection,source_id,tags,created)
        VALUES (%s,%s,%s,'fixture',UTC_TIMESTAMP(6))
    ''', (collection_id, collection_id, source_id)).lastrowid
    db.raw_execute("INSERT INTO posts (source_id,remote_id,tags_text) SELECT %s,n,'' FROM fixture_numbers WHERE n<%s",
                   (source_id, count))
    db.raw_execute("INSERT INTO post_media (post_id,media_role) SELECT id,'original' FROM posts WHERE source_id=%s",
                   (source_id,))
    db.raw_execute('INSERT INTO collection_posts (search_id,post_id) SELECT %s,id FROM posts WHERE source_id=%s',
                   (search_id, source_id))
    db.raw_execute('''
        INSERT INTO result_order SELECT search_id,post_id,added_key,0,0,0 FROM collection_posts WHERE search_id=%s
    ''', (search_id,))
    db.raw_execute('INSERT INTO search_counts (search_id,total) VALUES (%s,%s)', (search_id, count))
    return search_id


def next_batch(app):
    with app.database() as db:
        return app.bulk_downloads.next_batch(db)


def step(app, batch=None):
    batch = batch or next_batch(app)
    assert batch is not None
    with app.database() as db:
        return app.bulk_downloads.commit_batch(db, *batch)


def progress(app, request_id):
    with app.database() as db:
        return next(row for row in app.bulk_downloads.activity(db) if row['id'] == request_id)


def small_fixture(app, client):
    with app.database() as db:
        assert db.raw_execute('SELECT DATABASE()').fetchone()[0] == os.environ['MYSQL_DATABASE']
        assert db.raw_execute('SELECT 1 FROM collections LIMIT 1').fetchone() is None, 'Use a fresh fixture database.'
        seed_numbers(db)
        collection = app.create_collection(db, 'small fixture', '', 1)
        site = seed_site(db, collection, 'small', 6)
        other_site = seed_site(db, collection, 'secondary', 4)
        post_ids = [row[0] for row in db.raw_execute('''
            SELECT post_id FROM collection_posts WHERE search_id=%s ORDER BY added_key
        ''', (site,)).fetchall()]
        db.raw_execute('DELETE FROM post_media WHERE post_id=%s', (post_ids[2],))
        db.record_download(post_ids[0], '/downloads/already-saved.jpg', None, 1, size=1)
        db.raw_execute("INSERT INTO settings (`key`,value) VALUES ('default_path','/downloads')")

    url = f'/api/collections/{collection}/download'
    assert call(client, url, {'ids': [post_ids[1]]})['queued'] == 1
    req = call(client, url, {}, 202)['bulk_download_id']
    assert call(client, url, {}, 202) == {'bulk_download_id': req, 'reused': True}
    with app.database() as db:
        # Add a result beyond the captured boundary. Queueing must leave it for the next request.
        source = db.raw_execute('SELECT source_id FROM collection_sources WHERE id=%s', (site,)).fetchone()[0]
        late = db.raw_execute("INSERT INTO posts(source_id,remote_id,tags_text) VALUES (%s,'late','')", (source,)).lastrowid
        db.raw_execute("INSERT INTO post_media(post_id,media_role) VALUES (%s,'original')", (late,))
        db.execute('INSERT OR IGNORE INTO matches VALUES (?,?)', (site, late))

    assert step(app) == 3
    batch = next_batch(app)
    assert batch[0]['search_id'] == other_site
    try:
        with app.database() as db:
            assert app.bulk_downloads.commit_batch(db, *batch) == 4
            raise InterruptedError('fixture interrupt before commit')
    except InterruptedError:
        pass
    assert progress(app, req)['scanned'] == 6
    subprocess.run([sys.executable, '-c', '''
from test_bulk_downloads import step
import app
assert step(app) == 4
'''], check=True)
    row = progress(app, req)
    assert (row['status'], row['scanned'], row['enqueued'], row['already_saved'], row['already_queued'], row['errors']) == (
        'done', 10, 7, 1, 1, 1,
    ), row
    assert call(client, '/api/activity?paged=1')['bulk_downloads'][0] == row
    with app.database() as db:
        assert db.raw_execute('SELECT 1 FROM jobs WHERE download_post_id=%s', (late,)).fetchone() is None
        assert not db.raw_execute('''
            SELECT 1 FROM jobs j LEFT JOIN download_jobs d ON d.job_id=j.id
            WHERE j.bulk_download_source_id IS NOT NULL AND d.job_id IS NULL
        ''').fetchone()

    req = call(client, f'/api/searches/{site}/download', {}, 202)['bulk_download_id']
    batch = next_batch(app)
    assert call(client, f'/api/bulk-downloads/{req}/cancel', {})['cancelled']
    assert step(app, batch) == 0
    assert progress(app, req)['status'] == 'cancelled'
    pending = [call(client, path, {}, 202)['bulk_download_id'] for path in (url, f'/api/searches/{site}/download')]
    assert call(client, f'/api/bulk-downloads/{pending[0]}/dismiss', {})['dismissed'] == 0
    assert call(client, f'/api/bulk-downloads/{req}/dismiss', {})['dismissed'] == 1
    assert call(client, f'/api/bulk-downloads/{req}/dismiss', {})['dismissed'] == 0
    with app.database() as db:
        existing_jobs = db.raw_execute('SELECT id,status,cancel FROM jobs ORDER BY id').fetchall()
        db.raw_execute('''INSERT INTO bulk_download_requests
            (collection_id,label,storage_root_id,destination_folder,status)
            SELECT r.collection_id,r.label,r.storage_root_id,r.destination_folder,'done'
            FROM bulk_download_requests r CROSS JOIN fixture_numbers n WHERE r.id=%s AND n.n<12''', (req,))
    with patch.object(app.bulk_downloads, 'BATCH', 3):
        assert call(client, '/api/bulk-downloads/clear-history', {})['dismissed'] == 13
    assert call(client, '/api/bulk-downloads/clear-history', {})['dismissed'] == 0
    with app.database() as db:
        assert db.raw_execute('SELECT id,status,cancel FROM jobs ORDER BY id').fetchall() == existing_jobs
        assert {row['id'] for row in app.bulk_downloads.activity(db)} == set(pending)
    assert call(client, '/api/jobs/clear-queue', {})['cancelled_bulk'] == 2
    assert all(progress(app, value)['status'] == 'cancelled' for value in pending)

    # Rotate among site searches even while none of their downloads finish.
    with patch.object(app.bulk_downloads, 'BATCH', 2):
        req = call(client, url, {}, 202)['bulk_download_id']
        for expected in (site, other_site, site):
            batch = next_batch(app)
            assert batch[0]['search_id'] == expected
            step(app, batch)
        assert call(client, f'/api/searches/{other_site}/delete', {})['purging']
        assert progress(app, req)['unavailable_sources'] == 1
    call(client, '/api/jobs/clear-queue', {})
    print('PASS: Flask acceptance, deduplication, high-water mark, atomic rollback, restart, cancellation, clear, purge and site rotation')


def large_fixture(app, client):
    with app.database() as db:
        collection = app.create_collection(db, 'million-post fixture', '', 1)
    searches = []
    for site in range(12):
        with app.database() as db:
            searches.append(seed_site(db, collection, f'large-{site}', 100_000))
    verify_large(app, client, collection, searches)


def verify_large(app, client, collection, searches):
    started = monotonic()
    request = call(client, f'/api/collections/{collection}/download', {}, 202)['bulk_download_id']
    accepted = monotonic() - started
    assert accepted < 5, accepted

    batches = 0
    longest_write = 0

    def crawl_new_post():
        with app.database() as db:
            job_id = app.add_job(db, 'crawl', searches[-1], {'batches': 1}, 1)
        job = app.claim_job('crawl')
        assert job['id'] == job_id
        with app.database() as db:
            payload = db.job_payload(job)

        def fetch(client, *args, **kwargs):
            client.exhausted = True
            return [dict(id=100_000, tags='fixture', rating='s', width=1, height=1,
                         file_url='https://large-11.example.test/new.jpg')]

        with patch.object(app.BooruSource, 'fetch', fetch):
            app.crawl(job, payload)
        app.update(job_id, status='done')

    # Allow a normal crawl but leave every download active for the entire test.
    with ThreadPoolExecutor(max_workers=1) as executor:
        crawl = executor.submit(crawl_new_post)
        while (batch := next_batch(app)) is not None:
            started = monotonic()
            step(app, batch)
            longest_write = max(longest_write, monotonic() - started)
            batches += 1
            if batches in (6, 600):
                assert app.claim_job('download') is not None
        crawl.result()
    row = progress(app, request)
    assert (row['status'], row['scanned'], row['enqueued'], row['errors']) == ('done', 1_200_000, 1_200_000, 0), row
    with app.database() as db:
        jobs = db.raw_execute('''
            SELECT count(*),count(DISTINCT j.download_post_id),count(d.job_id),
                sum(j.status IN ('queued','running')) FROM jobs j
            JOIN bulk_download_sources b ON b.id=j.bulk_download_source_id
            LEFT JOIN download_jobs d ON d.job_id=j.id WHERE b.request_id=%s
        ''', (request,)).fetchone()
    assert jobs == (1_200_000, 1_200_000, 1_200_000, 1_200_000), jobs
    started = monotonic()
    job = app.claim_job('download')
    claim = monotonic() - started
    assert job is not None and claim < 5, claim
    with app.database() as db:
        assert db.job_payload(job)['id'] == job['download_post_id']
    activity = call(client, '/api/activity?paged=1')
    downloads = activity['activity_by_kind']['download']
    assert downloads.get('queued', 0) + downloads.get('running', 0) == 1_200_000, downloads
    print(f'PASS: 1,200,000 active jobs and payloads in {batches:,} batches without completing a download; '
          f'accepted in {accepted:.3f}s; final download claim in {claim:.3f}s; slowest batch {longest_write:.3f}s')


if __name__ == '__main__':
    name = os.environ.get('MYSQL_DATABASE', '')
    if (name != 'booru_bulk_test' and not name.startswith('booru_bulk_test_')) or os.environ.get('DISABLE_WORKER') != '1':
        raise SystemExit('Use a fresh isolated booru_bulk_test database and DISABLE_WORKER=1.')
    import app

    client = app.app.test_client()
    small_fixture(app, client)
    if '--large' in sys.argv:
        large_fixture(app, client)
