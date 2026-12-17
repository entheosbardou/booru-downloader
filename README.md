# Booru Downloader

Source for the currently deployed Booru collection and download app. The Python application and `static/` files were copied from the running Docker image on November 4, 2026. The repository includes a standalone Docker build and a Compose configuration.

## Requirements

- Docker Engine with Compose
- MySQL 8 with the `booru` database reachable by hostname over TLS
- A writable downloads directory mounted on the Docker host
- A MySQL password file named `mysql-password` and CA certificate named `mysql-ca.pem` in a host secrets directory
- A writable host directory for saved site credentials

The application stores searches, posts, jobs, and file records in MySQL. It stores site credentials as files in the credentials mount. Downloaded media stays in the downloads mount. None of those values are included in this repository.

## Deploy with the existing database

1. Copy `.env.example` to `.env` on the Docker host and set each host path. `MYSQL_HOST` must be the MySQL server's hostname.
2. Point `BOORU_CREDENTIALS_HOST_PATH` at the **existing** saved-credentials directory if retaining current site profiles. Their database records refer to files in that directory. The live deployment currently mounts `/opt/yandere-web/backups/relational-20261028_185449/credentials` at `/run/booru-credentials`; copying that directory to a new host path also works if permissions are preserved.
3. To reuse the current `/data` volume, set `DATA_VOLUME_NAME=yandere-web_yandere-data`. Set `DOWNLOADS_HOST_PATH=/mnt/nas-data/wallpapers` to retain the current `/downloads` layout.

### Existing thumbnail backfill

The web app serves only thumbnails already cached in `/downloads/thumbnails`; it does not generate them during page views. Thumbnail generation reads originals only from `/downloads/booru/`. It supports image files, MP4, WebM, and SWF files with an embedded decodable video stream. SWFs without such a stream use the source preview. New downloads there generate their thumbnails after the file is saved. To prepare thumbnails for older saved files, run the one-time command in the deployed application container:

```sh
docker exec <container-name> python backfill_thumbnails.py --workers 4
```

The command generates up to four thumbnails in parallel by default, with no artificial delay, and skips thumbnails already cached. Each uncached thumbnail runs in a short-lived process, so decoder memory is returned to the operating system after that file. Change `--workers` to fit available CPU and memory; process isolation does not prevent high peak memory use when multiple huge images run together. It does not run automatically on startup. Re-running it resumes by skipping cached thumbnails. For a small trial, add `--limit 20`.

For a large-image warning, use the pixel count printed by Pillow to find the saved post and see whether its thumbnail exists:

```sh
docker exec <container-name> python thumbnail_lookup.py --pixels 90326016
```

You can also look up a post with `--post-id 1306690`. The lookup prints every recorded file location, whether that file is present, and whether its current thumbnail is cached. The backfill also prints the post ID and chosen file path before processing an image whose recorded dimensions exceed Pillow's warning threshold.
4. Stop the existing container or stack so port 9190 is available. Keep its MySQL database, credentials directory, downloads mount, and `/data` volume.
5. From this repository on the Docker host, run:

   ```sh
   docker compose up -d --build
   docker compose ps
   ```

The app listens on port 9190 by default. The container health check calls `/api/health`.

### Bulk download migration

**Download all saved** adds eligible posts directly to the active download queue as it finds them. It commits up to 1,000 posts at a time and can finish adding the whole collection while the download workers are still handling earlier jobs. Site limits and cooldowns continue to govern transfers.

An existing database needs [bulk_downloads_migration.sql](bulk_downloads_migration.sql) before starting this version. It creates `bulk_download_requests` and `bulk_download_sources`, adds the nullable `jobs.bulk_download_source_id` foreign key and the `jobs_dispatch_head` worker index, and records `bulk_downloads_v1` in `schema_migrations`. Existing jobs keep their payloads and receive a `NULL` origin. There is no application data backfill. MySQL may rebuild `jobs` while adding its foreign key.

Once `bulk_downloads_v1` is installed, apply [bulk_download_history_migration.sql](bulk_download_history_migration.sql) before starting a build with bulk request dismissal. It adds `bulk_download_requests.dismissed_at` and its history index, then records `bulk_download_history_v1`. Existing requests retain their visibility until dismissed.

Before an approved production migration, check the size of `jobs`, free space, and the expected backup size. Take a verified database backup, stop the existing worker-bearing stack, and apply the migration once. Confirm the tables, keys, and marker, then start one worker-bearing stack, check `/api/health`, and verify that a small bulk request returns `202` and progresses in Activity.

To roll back the app, stop the new stack and restore the prior image on the same stack. The prior image can use the additive schema, including jobs already queued by bulk requests. If the schema also needs to be reverted, preserve the bulk tables if their history is needed, drop `jobs_bulk_download_source_fk`, remove the new indexes and column, drop `bulk_download_sources` and then `bulk_download_requests`, and remove the `bulk_downloads_v1` marker. Restore from the verified backup if the migration leaves unexpected schema or data changes.

## Deploy with a new empty database

The included `schema.sql` is the table structure exported from the live MySQL database. It contains no application rows or credentials. It ends with the schema version marker required at app startup. It targets MySQL 8's `utf8mb4_0900_bin` collation.

Create an empty `booru` database, import `schema.sql` into it, and grant the app user read/write access to that database. For example, from a MySQL client with administrative access:

```sql
CREATE DATABASE booru CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin;
CREATE USER 'booru_app'@'%' IDENTIFIED BY 'choose-a-password' REQUIRE SSL;
GRANT SELECT, INSERT, UPDATE, DELETE ON booru.* TO 'booru_app'@'%';
```

Then import the schema once:

```sh
mysql -h mysql.thelinclan.com -u root -p booru < schema.sql
```

Put the app user's password alone in the host `mysql-password` file, put the issuing CA certificate in `mysql-ca.pem`, and set the paths in `.env`. Create the download and credential directories before `docker compose up -d --build`. Add site profiles through the app after it starts.

**Do not import `schema.sql` into an existing populated database.** It contains `CREATE TABLE` statements.

## Repository contents

- `app.py`, adapter and storage modules: current application code
- `static/`: current browser interface
- `schema.sql`: current table definitions for a new database
- `Dockerfile`, `compose.yaml`, `.env.example`: container build and deployment
- `test_relational.py`: relational storage tests from the live image

`.env`, credentials, secrets, downloads, and database dumps are ignored by Git and excluded from the image build context.

## Data loading modules

The browser requests the saved library, site configuration, Activity, and storage availability independently. Library and saved-post reads do not depend on credential files or NAS availability. One unavailable site is reported separately when starting or resuming a batch search. Existing API clients can still use the combined `/api/state` response.

- `state_api.py`: library, sites, Activity, and storage read endpoints.
- `browse_api.py`: paged saved results and visible download status.
- `media_api.py`: bounded remote preview requests and signed-preview renewal.
- `search_sites.py`: independent site readiness checks for batch searches.
- `static/api.js`, `static/browse.js`, and `static/media.js`: request transport, saved-result navigation, and preview scheduling.

Run the isolated regression checks with `python -m unittest test_loading test_sankaku -v` and `node scripts/test_loading.js`. They use fixtures and do not need production credentials. `test_loading.py` injects its HTTP/JSON boundary and uses in-memory SQL fixtures for browsing; these checks do not replace Flask/MySQL integration or a deployed performance check. Keep `test_relational.py` restricted to a configured synthetic MySQL test environment.

Run `python test_bulk_downloads.py` against a fresh, isolated MySQL database initialized from `schema.sql`, with `MYSQL_DATABASE=booru_bulk_test`, `DISABLE_WORKER=1`, and a writable `/downloads`. Add `--large` to verify that all 1.2 million synthetic posts enter the active queue without a download finishing.
