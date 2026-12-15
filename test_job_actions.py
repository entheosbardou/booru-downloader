"""Check queue actions across multiple transactions on a fresh synthetic MySQL database."""
import os

from test_bulk_downloads import call, seed_numbers, seed_site


def check(app):
    client = app.app.test_client()
    with app.database() as db:
        assert not db.raw_execute('SELECT 1 FROM collections LIMIT 1').fetchone(), 'Use a fresh fixture database.'
        seed_numbers(db)
        collection = app.create_collection(db, 'job actions fixture', '', 1)
        search = seed_site(db, collection, 'job-actions', 2005)
        db.raw_execute('''INSERT INTO jobs (kind,search_id,total,created,message,download_post_id)
            SELECT 'download',search_id,1,UTC_TIMESTAMP(6),'',post_id FROM collection_posts WHERE search_id=%s''', (search,))
        root = db.storage_root('/downloads')
        db.raw_execute('''INSERT INTO download_jobs (job_id,media_id,storage_root_id,destination_folder,collection_name)
            SELECT j.id,m.id,%s,'/downloads','old folder' FROM jobs j JOIN post_media m ON m.post_id=j.download_post_id''', (root,))
        running = db.raw_execute('SELECT MAX(id) FROM jobs').fetchone()[0]
        db.raw_execute("UPDATE jobs SET status='running' WHERE id=%s", (running,))
        crawl = db.create_job('crawl', search, {'batches': 1}, 1)
        db.raw_execute("INSERT INTO settings (`key`,value) VALUES ('default_path','/downloads')")

    def batch(action, cursor=None):
        return call(client, f'/api/jobs/{action}?batch=1', {'cursor': cursor})

    req = call(client, f'/api/collections/{collection}/download', {}, 202)['bulk_download_id']
    first = batch('stop-downloads')
    assert first['cancelled_bulk'] == 1 and first['changed'] == 1001
    with app.database() as db:
        assert db.raw_execute("SELECT COUNT(*) FROM jobs WHERE status='stopped'").fetchone()[0] == 1000
        assert db.raw_execute('SELECT status,cancel FROM jobs WHERE id=%s', (running,)).fetchone() == ('running', 1)
        assert db.raw_execute('SELECT status FROM bulk_download_requests WHERE id=%s', (req,)).fetchone()[0] == 'cancelled'
    second = batch('stop-downloads', first['cursor'])
    third = batch('stop-downloads', second['cursor'])
    assert (second['changed'], third['changed'], third['cursor']) == (1000, 4, None)

    with app.database() as db:
        assert db.raw_execute('SELECT status,cancel FROM jobs WHERE id=%s', (crawl,)).fetchone() == ('queued', 0)
        db.raw_execute("UPDATE jobs SET status='stopped' WHERE id=%s", (running,))
        duplicate = db.raw_execute('''INSERT INTO jobs (kind,search_id,status,total,created,message,download_post_id)
            SELECT kind,search_id,'stopped',1,UTC_TIMESTAMP(6),'',download_post_id FROM jobs WHERE id=1''').lastrowid

    first = batch('restart-stopped')
    assert first['retried'] == 1000
    with app.database() as db:
        assert db.raw_execute("SELECT COUNT(*) FROM jobs WHERE kind='download' AND status='queued'").fetchone()[0] == 1000
        assert db.raw_execute('SELECT message,cancel FROM jobs WHERE id=1').fetchone() == ('Restart queued', 0)
        payload = db.raw_execute('SELECT destination_folder,collection_name,source_subdir FROM download_jobs WHERE job_id=1').fetchone()
        assert payload == ('/downloads', 'job_actions_fixture', 'job-actions.example.test'), payload
    second = batch('restart-stopped', first['cursor'])
    third = batch('restart-stopped', second['cursor'])
    assert (second['retried'], third['retried'], third['cursor']) == (1000, 5, None)
    assert third['skipped'] == [{'id': duplicate, 'reason': 'This download is already queued or running.'}]

    call(client, f'/api/collections/{collection}/download', {}, 202)
    first = batch('clear-queue')
    assert first['cleared'] == 1000 and first['cancelled_bulk'] == 1
    with app.database() as db:
        # This job was submitted after the first batch fixed its upper ID.
        later = db.create_job('crawl', search, {'batches': 1}, 1)
    second = batch('clear-queue', first['cursor'])
    third = batch('clear-queue', second['cursor'])
    assert (second['cleared'], third['cleared'], third['cursor']) == (1000, 6, None)
    with app.database() as db:
        assert db.raw_execute('SELECT status FROM jobs WHERE id=%s', (later,)).fetchone()[0] == 'queued'
        db.raw_execute("UPDATE jobs SET status=IF(MOD(id,2),'error','stopped') WHERE kind='download' AND status='cleared'")
    first = batch('clear-errors')
    second = batch('clear-errors', first['cursor'])
    third = batch('clear-errors', second['cursor'])
    assert (first['cleared'], second['cleared'], third['cleared'], third['cursor']) == (1000, 1000, 6, None)
    with app.database() as db:
        db.raw_execute("UPDATE jobs SET status='error',message='fixture error' WHERE id=1")
    assert call(client, '/api/jobs/1/retry', {})['retried'] == 1
    with app.database() as db:
        assert db.raw_execute('SELECT message FROM jobs WHERE id=1').fetchone()[0] == 'Retry queued: previous error: fixture error'
        db.raw_execute("UPDATE jobs SET status='done' WHERE status='cleared' AND (kind='download' OR id=%s)", (crawl,))
    first = batch('clear-completed')
    assert first['cleared'] == 1000
    with app.database() as db:
        assert db.raw_execute("SELECT COUNT(*) FROM jobs WHERE status='done'").fetchone()[0] == 1006
        db.raw_execute("UPDATE jobs SET status='error' WHERE id=1")
        new_done = db.create_job('crawl', search, {'batches': 1}, 1)
        db.raw_execute("UPDATE jobs SET status='done' WHERE id=%s", (new_done,))
    second = batch('clear-completed', first['cursor'])
    third = batch('clear-completed', second['cursor'])
    assert (second['cleared'], third['cleared'], third['cursor']) == (1000, 6, None)
    with app.database() as db:
        rows = dict(db.raw_execute('SELECT id,status FROM jobs WHERE id IN (%s,%s,%s,%s)', (1, crawl, later, new_done)).fetchall())
        assert rows == {1:'error', crawl:'cleared', later:'queued', new_done:'done'}, rows
    assert call(client, '/api/jobs/clear-completed', {}) == {'cleared': 1}


if __name__ == '__main__':
    if os.environ.get('MYSQL_DATABASE') != 'booru_bulk_test_jobs' or os.environ.get('DISABLE_WORKER') != '1':
        raise SystemExit('Use a fresh synthetic booru_bulk_test_jobs database with DISABLE_WORKER=1.')
    import app

    check(app)
    print('PASS: clear queue, stop downloads, restart stopped, clear errors and clear completed commit in bounded batches')
