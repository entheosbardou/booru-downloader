"""Paged saved results and visible download status, independent of Activity."""
import re
from concurrent.futures import ThreadPoolExecutor, wait
from threading import Lock
from flask import Response, jsonify, request
from relational import post_value
from download_counts import downloaded_post
from download_check_queue import DownloadCheckQueue
from download_verification import verify_collection_downloads
import tag_index


SORT_FIELDS = {'post_newest':'post_sort','post_oldest':'post_sort','added_newest':'added_key','added_oldest':'added_key','score':'score','resolution':'pixels'}
MAX_SCOPED_WINDOW = 500
MAX_WINDOW_PARAMS = 10000
PREFIX_LIMIT_MS = 2500
SEARCH_HEARTBEAT_SECONDS = 10
_SEARCH_WORKERS = ThreadPoolExecutor(max_workers=4, thread_name_prefix='saved-tag-read')


def site_windows(ids, sort, size, join='', predicate='', args=(), *, mysql=False):
    field = SORT_FIELDS[sort]
    direction = 'ASC' if sort in ('post_oldest','added_oldest') else 'DESC'
    order = f'ro.{field} {direction},ro.post_id {direction}'
    if field != 'added_key':
        order += f',ro.added_key {direction}'
    columns = 'ro.post_id,ro.search_id,ro.added_key'
    if field != 'added_key':
        columns += f',ro.{field}'
    index = f'FORCE INDEX (result_order_{field})' if mysql else f'INDEXED BY result_order_{field}'
    pieces = [
        f'SELECT * FROM (SELECT {columns} FROM result_order ro {index}{join}'
        f' WHERE ro.search_id=?{predicate} ORDER BY {order} LIMIT ?) AS site_{i}'
        for i, _ in enumerate(ids)
    ]
    params = [value for sid in ids for value in (sid,*args,size)]
    return ' UNION ALL '.join(pieces), params


def fast_page_query(ids, sort, limit, offset):
    field = SORT_FIELDS[sort]
    direction = 'ASC' if sort in ('post_oldest','added_oldest') else 'DESC'
    windows, params = site_windows(ids, sort, limit+offset)
    sql = (f'SELECT post_id,search_id,added_key,{field} AS sort_value FROM ({windows}) AS site_windows'
           f' ORDER BY sort_value {direction},post_id {direction},added_key {direction} LIMIT ? OFFSET ?')
    return sql, [*params,limit,offset]


# Statement deadlines for the synchronous API and non-tag lookups.
PAGE_LIMIT_MS = 20000
COUNT_LIMIT_MS = 100000
DOWNLOAD_COUNT_LIMIT_MS = 20000

STATUS_COLUMNS = f""",
              {downloaded_post('p.id')} AS downloaded,
              EXISTS(SELECT 1 FROM jobs j WHERE j.kind='download' AND j.status IN ('queued','running') AND j.download_post_id=p.id) AS queued"""


def download_filter(state):
    if state == 'all':
        return ''
    if state == 'downloaded':
        return ' AND ' + downloaded_post('ro.post_id')
    if state == 'not_downloaded':
        return ' AND NOT ' + downloaded_post('ro.post_id')
    raise ValueError('Choose a supported download state.')


def downloaded_results(db, ids):
    """Use saved membership flags and reconcile posts still in the update queue."""
    slots = ','.join('?' for _ in ids)
    mysql = getattr(db, 'is_mysql', False)
    membership_index = ' FORCE INDEX (PRIMARY)' if mysql else ''
    ordered_join = 'STRAIGHT_JOIN' if mysql else 'JOIN'
    # DISTINCT materializes the small set of flagged memberships before checking
    # the queue or joining result_order. The primary-key range covers only this scope.
    return f"""SELECT ro.* FROM (
        SELECT flags.search_id,flags.post_id FROM (
            SELECT DISTINCT cp.search_id,cp.post_id FROM collection_posts cp{membership_index}
            WHERE cp.search_id IN ({slots}) AND cp.downloaded=1
        ) AS flags LEFT JOIN download_count_pending pending ON pending.post_id=flags.post_id
        WHERE pending.post_id IS NULL
        UNION ALL
        SELECT cp.search_id,cp.post_id FROM download_count_pending pending
        {ordered_join} collection_posts cp ON cp.post_id=pending.post_id
        WHERE cp.search_id IN ({slots}) AND {downloaded_post('pending.post_id')}
    ) AS saved {ordered_join} result_order ro ON ro.search_id=saved.search_id AND ro.post_id=saved.post_id""", [*ids,*ids]


def browse_args(positive):
    """Request arguments shared by the page, count and combined endpoints."""
    per_page = positive(request.args.get('per_page', 48), 500)
    chunk_size = min(per_page,positive(request.args.get('chunk_size',per_page),500))
    chunk_offset = int(request.args.get('chunk_offset',0))
    if not 0 <= chunk_offset < per_page:
        raise ValueError('Choose a valid page chunk offset.')
    sort = request.args.get('sort','post_newest')
    if sort not in SORT_FIELDS:
        raise ValueError('Choose a supported result sort order.')
    download_state = request.args.get('download_state', 'all')
    download_filter(download_state)
    return dict(page=positive(request.args.get('page', 1), 1000000), per_page=per_page, chunk_size=chunk_size,
                chunk_offset=chunk_offset, term=request.args.get('filter', '').strip(), sort=sort, download_state=download_state,
                direction='ASC' if sort in ('post_oldest','added_oldest') else 'DESC')


def stored_result_total(db, ids, download_state):
    column = {'all': 'total', 'downloaded': 'downloaded', 'not_downloaded': 'total-downloaded'}[download_state]
    slots = ','.join('?' for _ in ids)
    return db.execute(f'SELECT COALESCE(SUM({column}),0) FROM search_counts WHERE search_id IN ({slots})', ids).fetchone()[0]


def is_saved_tag_filter(term):
    return bool(term) and not term.casefold().startswith(('id:', 'job:'))


def search_response(app, operation, keepalive, *, label='Saved-tag search', stream_header='X-Saved-Tag-Stream'):
    if not keepalive:
        return jsonify(operation())

    def generate():
        future = _SEARCH_WORKERS.submit(operation)
        try:
            # Whitespace keeps the proxy connection open and leaves one valid JSON document.
            while not wait((future,), timeout=SEARCH_HEARTBEAT_SECONDS).done:
                yield b' ' * 4096 + b'\n'
            yield app.json.dumps(future.result())
        except Exception:
            app.logger.exception('%s failed', label)
            yield app.json.dumps({'error': f'{label} failed on the server. Please retry.'})
        finally:
            future.cancel()

    return Response(generate(), mimetype='application/x-ndjson',
                    headers={'Cache-Control':'no-store, no-transform', stream_header:'1'})


def build_filter(db, ids, term, *, download_state='all', scoped_page=None, wait_for_result=False):
    """SQL for the result_order rows a saved-result filter keeps; (None, None, None) when unfiltered."""
    slots = ','.join('?' for _ in ids)
    post_predicate = download_filter(download_state)
    if not term:
        if not post_predicate:
            return None, None, None
        if download_state == 'downloaded':
            return (*downloaded_results(db, ids), None)
        page = scoped_page('', post_predicate, []) if scoped_page else None
        if page is not None:
            return (*page, None)
        return f'SELECT ro.* FROM result_order ro WHERE ro.search_id IN ({slots}){post_predicate}', ids, None
    if term[:3].casefold() == 'id:':
        return ('SELECT ro.* FROM result_order ro JOIN posts p ON p.id=ro.post_id WHERE ro.search_id IN ('+slots+') AND p.remote_id=?'+post_predicate,
                [*ids,term[3:].strip()], None)
    if term[:4].casefold() == 'job:':
        number = term[4:].strip()
        if not re.fullmatch(r'[0-9]{1,19}',number):
            raise ValueError('Use job: followed by a download job number.')
        job = db.execute("""SELECT j.id,j.kind,j.status,j.message,j.created,j.search_id,j.download_post_id,
            s.tags,src.name AS site_name,p.remote_id,p.post_url FROM jobs j
            JOIN searches s ON s.id=j.search_id JOIN sources src ON src.id=s.source_id
            LEFT JOIN posts p ON p.id=j.download_post_id
            WHERE j.id=? AND j.kind='download' AND j.search_id IN ("""+slots+")",(int(number),*ids)).fetchone()
        if job and job['download_post_id']:
            return 'SELECT ro.* FROM result_order ro WHERE ro.search_id=? AND ro.post_id=?'+post_predicate, [job['search_id'],job['download_post_id']], job
        return 'SELECT * FROM result_order WHERE 1=0', [], job
    sql, params = tag_index.filter_query(db,ids,term,scoped_page=scoped_page,wait_for_result=wait_for_result,
                                        post_predicate=post_predicate)
    return sql, params, None


def fetch_page(db, *, ids, args, filtered_sql, filtered_params, limit, offset, with_status, with_total=False,
               time_limit_ms=PAGE_LIMIT_MS):
    """One page of saved posts. Status and total are optional so callers pay only for what they show."""
    field, direction = SORT_FIELDS[args['sort']], args['direction']
    if filtered_sql is None:
        page_sql, page_params = fast_page_query(ids,args['sort'],limit,offset)
        extra_select = ''
    else:
        counted = ',COUNT(*) OVER() AS total_rows' if with_total else ''
        extra_select = ',page.total_rows' if with_total else ''
        page_sql = f"SELECT post_id,search_id,added_key,{field} AS sort_value{counted} FROM ({filtered_sql}) AS filtered ORDER BY sort_value {direction},post_id {direction},added_key {direction} LIMIT ? OFFSET ?"
        page_params = [*filtered_params,limit,offset]
    limit_hint = f'/*+ MAX_EXECUTION_TIME({time_limit_ms}) */ ' if filtered_sql is not None and time_limit_ms is not None else ''
    return db.execute(f"""WITH page AS ({page_sql})
      SELECT {limit_hint}p.*,p.id AS record_id,page.search_id{extra_select}{STATUS_COLUMNS if with_status else ''}
      FROM page JOIN post_records p ON p.id=page.post_id
      ORDER BY page.sort_value {direction},page.post_id {direction},page.added_key {direction}""",page_params).fetchall()


def fetch_results_page(db, ids, args, limit, offset, *, wait_for_result=False):
    sort = args['sort']
    mysql = getattr(db, 'is_mysql', False)
    window = limit + offset
    prefix = None

    def scoped_page(join, predicate, params):
        nonlocal prefix
        # Take a bounded slice of the collection in display order before checking tags.
        # A dense match fills the page without scanning every site's less relevant rows.
        prefix_size = min(2048, max(256, window*8))
        raw_sql, raw_params = fast_page_query(ids, sort, prefix_size, 0)
        field = SORT_FIELDS[sort]
        projection = 'post_id,search_id,added_key'
        if field != 'added_key':
            projection += f',sort_value AS {field}'
        prefix = (f'SELECT ro.* FROM (SELECT {projection} FROM ({raw_sql}) AS raw_page) AS ro'
                  f'{join} WHERE 1=1{predicate}', [*raw_params, *params])
        if len(ids)*(len(params)+2) <= MAX_WINDOW_PARAMS:
            return site_windows(ids, sort, window, join, predicate, params, mysql=mysql)
        return None

    filtered_sql, filtered_params, job = build_filter(
        db, ids, args['term'], download_state=args['download_state'], scoped_page=scoped_page if window <= MAX_SCOPED_WINDOW else None,
        wait_for_result=wait_for_result)
    read_args = dict(ids=ids,args=args,limit=limit,offset=offset,with_status=False)
    remaining_ms = None if wait_for_result else PAGE_LIMIT_MS
    if prefix is not None:
        prefix_sql, prefix_params = prefix
        try:
            rows = fetch_page(db,filtered_sql=prefix_sql,filtered_params=prefix_params,
                              time_limit_ms=PREFIX_LIMIT_MS,**read_args)
            # The extra row is part of the limit. A shorter prefix needs the full query
            # to distinguish a sparse page from the true end of the results.
            if len(rows) == limit:
                return rows, job
        except Exception as exc:
            if not mysql:
                raise
            from pymysql.err import OperationalError
            if not isinstance(exc, OperationalError) or exc.args[0] != 3024:
                raise
        if remaining_ms is not None:
            remaining_ms -= PREFIX_LIMIT_MS
    rows = fetch_page(db,filtered_sql=filtered_sql,filtered_params=filtered_params,
                      time_limit_ms=remaining_ms,**read_args)
    return rows, job


def build_posts(db, rows, get_source, with_status):
    clients = {}
    result = []
    for row in rows:
        if row['source_id'] not in clients:
            clients[row['source_id']] = get_source(db,row['source_id'])
        client = clients[row['source_id']]
        post = post_value(row)
        post['rating'] = client.default_post_rating or post['rating']
        result.append(dict(post,record_id=row['record_id'],search_id=row['search_id'],source_id=client.id,site_name=client.name,
                           post_url=client.post_url(post['id']),
                           downloaded=bool(row['downloaded']) if with_status else False,
                           queued=bool(row['queued']) if with_status else False,
                           status_pending=not with_status))
    return result


def register_browse_routes(app, *, database, scoped_searches, get_source, positive,
                           tag_database=None, download_root=None, download_check_directory=None):
    verification_slot = Lock()
    tag_database = tag_database or database

    download_count_slot = Lock()

    def download_count_response(read):
        if not download_count_slot.acquire(blocking=False):
            return jsonify(error='Another download count is running. Please retry.'), 503
        try:
            return jsonify(read())
        except tag_index.PlanningTimeout:
            return jsonify(error='The download count timed out. Please retry.'), 503
        except Exception as exc:
            # Import only on an error. The lightweight route fixtures do not require PyMySQL.
            if getattr(exc, 'args', ()) and exc.args[0] == 3024:
                from pymysql.err import OperationalError
                if isinstance(exc, OperationalError):
                    return jsonify(error='The download count timed out. Please retry.'), 503
            raise
        finally:
            download_count_slot.release()

    def collection_download_totals(gid):
        with database() as db:
            ids = [search['id'] for search in scoped_searches(db, gid=gid)]
            slots = ','.join('?' for _ in ids)
            row = db.execute(f"""SELECT COALESCE(SUM(c.total),0) AS total,
                COALESCE(SUM(c.downloaded),0) AS downloaded,
                MIN(s.complete AND r.search_id IS NULL) AS exhausted
                FROM searches s LEFT JOIN search_counts c ON c.search_id=s.id
                LEFT JOIN crawl_refresh_checkpoints r ON r.search_id=s.id
                WHERE s.id IN ({slots}) AND s.deleted_at IS NULL""", ids).fetchone()
        return dict(total=int(row['total']), downloaded=int(row['downloaded']), exhausted=bool(row['exhausted']))

    @app.get('/api/collections/<int:gid>/download-status')
    def collection_download_status(gid):
        return jsonify(collection_download_totals(gid))

    def collection_search_ids(gid):
        with database() as db:
            return [search['id'] for search in scoped_searches(db, gid=gid)]

    def verify_downloads(gid, ids):
        try:
            checked = verify_collection_downloads(database, ids, download_root)
            return dict(collection_download_totals(gid), checked_files=checked)
        except ValueError as exc:
            return dict(error=str(exc))
        except OSError:
            app.logger.exception('Could not read download storage during verification')
            return dict(error='Could not read download storage. Check the storage connection and retry.')

    @app.post('/api/collections/<int:gid>/download-status')
    def check_collection_downloads(gid):
        ids = collection_search_ids(gid)

        def check():
            if not verification_slot.acquire(blocking=False):
                return dict(error='A collection download check is already running.')
            try:
                return verify_downloads(gid, ids)
            finally:
                verification_slot.release()

        return search_response(app, check, True, label='Download verification', stream_header='X-Download-Check-Stream')

    if download_check_directory is not None:
        def run_download_check(gid):
            with verification_slot:
                return verify_downloads(gid, collection_search_ids(gid))

        download_checks = DownloadCheckQueue(download_check_directory, run_download_check, app.logger)

        @app.route('/api/collections/<int:gid>/download-check', methods=['GET', 'POST'])
        def collection_download_check(gid):
            collection_search_ids(gid)
            if request.method == 'POST':
                return jsonify(download_checks.enqueue(gid)), 202
            response = jsonify(download_checks.status(gid))
            response.cache_control.no_store = True
            return response
    else:
        download_checks = None

    @app.get('/api/collections/<int:gid>/posts/page')
    @app.get('/api/searches/<int:sid>/posts/page')
    def posts_page(sid=None, gid=None):
        """Posts only. The total, download state and index status load through their own requests."""
        args = browse_args(positive)
        limit = min(args['chunk_size'],args['per_page']-args['chunk_offset'])
        offset = (args['page']-1)*args['per_page']+args['chunk_offset']
        wait_for_result = is_saved_tag_filter(args['term'])

        def read():
            with (tag_database if wait_for_result else database)() as db:
                ids = [row['id'] for row in scoped_searches(db,sid,gid)]
                # One extra row says whether anything follows without counting the whole result set.
                rows, lookup_job = fetch_results_page(db,ids,args,limit+1,offset,wait_for_result=wait_for_result)
                more = len(rows) > limit
                posts = build_posts(db,rows[:limit],get_source,False)
            last_chunk = args['chunk_offset']+limit >= args['per_page']
            return dict(posts=posts,page=args['page'],per_page=args['per_page'],job=dict(lookup_job) if lookup_job else None,
                        more_on_page=more and not last_chunk,has_next=more and last_chunk)

        return search_response(app, read, wait_for_result and request.args.get('keepalive') == '1')

    @app.get('/api/collections/<int:gid>/posts/count')
    @app.get('/api/searches/<int:sid>/posts/count')
    def posts_count(sid=None, gid=None):
        """Total matching posts only; slow filters cannot hold up the page itself."""
        per_page = positive(request.args.get('per_page', 48), 500)
        term = request.args.get('filter', '').strip()
        download_state = request.args.get('download_state', 'all')
        download_predicate = download_filter(download_state)
        wait_for_result = not download_predicate and is_saved_tag_filter(term)

        def read():
            with (tag_database if wait_for_result else database)() as db:
                ids = [row['id'] for row in scoped_searches(db,sid,gid)]
                if not term:
                    total = stored_result_total(db, ids, download_state)
                else:
                    filtered_sql, filtered_params, _ = build_filter(db,ids,term,download_state=download_state,wait_for_result=wait_for_result)
                    limit = DOWNLOAD_COUNT_LIMIT_MS if download_predicate else COUNT_LIMIT_MS
                    hint = '' if wait_for_result else f'/*+ MAX_EXECUTION_TIME({limit}) */ '
                    total = db.execute('SELECT '+hint+'count(*) FROM ('+filtered_sql+') AS filtered',filtered_params).fetchone()[0]
            total = int(total)
            return dict(total=total,per_page=per_page,total_pages=max(1,(total+per_page-1)//per_page))

        if download_predicate and term:
            return download_count_response(read)
        return search_response(app, read, wait_for_result and request.args.get('keepalive') == '1')

    @app.get('/api/collections/<int:gid>/posts')
    @app.get('/api/searches/<int:sid>/posts')
    def posts(sid=None, gid=None):
        """Combined response kept for existing clients: page, total, status and index status together."""
        args = browse_args(positive)
        page, per_page = args['page'], args['per_page']
        page_limit = min(args['chunk_size'],per_page-args['chunk_offset'])
        with database() as db:
            ids = [row['id'] for row in scoped_searches(db,sid,gid)]
            filtered_sql, filtered_params, lookup_job = build_filter(db,ids,args['term'],download_state=args['download_state'])
            if not args['term']:
                total = stored_result_total(db, ids, args['download_state'])
            elif args['term'][:3].casefold() in ('id:',) or args['term'][:4].casefold() == 'job:':
                total = db.execute('SELECT count(*) FROM ('+filtered_sql+') AS filtered',filtered_params).fetchone()[0]
            else:
                total = None
            rows = None
            if total is None:
                # COUNT(*) OVER() returns the total from the same evaluation, so the filter runs once.
                rows = fetch_page(db,ids=ids,args=args,filtered_sql=filtered_sql,filtered_params=filtered_params,
                                  limit=page_limit,offset=(page-1)*per_page+args['chunk_offset'],with_status=True,with_total=True)
                if rows:
                    total = int(rows[0]['total_rows'])
                else:
                    total = db.execute('SELECT count(*) FROM ('+filtered_sql+') AS filtered',filtered_params).fetchone()[0]
            total_pages = max(1, (total+per_page-1)//per_page)
            clamped = min(page,total_pages)
            if rows is None or clamped != page:
                page = clamped
                rows = fetch_page(db,ids=ids,args=args,filtered_sql=filtered_sql,filtered_params=filtered_params,
                                  limit=page_limit,offset=(page-1)*per_page+args['chunk_offset'],with_status=True)
            result = build_posts(db,rows,get_source,True)
            index_status = tag_index.status(db)
        for post in result:
            post.pop('status_pending',None)
        chunk_offset = args['chunk_offset']
        return jsonify(tag_index=index_status, posts=result,page=page,per_page=per_page,total=total,total_pages=total_pages,
                       job=dict(lookup_job) if lookup_job else None,
                       page_length=min(per_page,max(0,total-(page-1)*per_page)),
                       more_on_page=chunk_offset+len(result)<min(per_page,max(0,total-(page-1)*per_page)))


    @app.post('/api/collections/<int:gid>/posts/status')
    @app.post('/api/searches/<int:sid>/posts/status')
    def visible_post_status(sid=None,gid=None):
        ids = request.get_json().get('ids')
        if not isinstance(ids,list) or len(ids)>500 or any(type(i) is not int for i in ids):
            raise ValueError('Choose up to 500 visible posts.')
        with database() as db:
            searches = scoped_searches(db,sid,gid)
            if not ids:
                return jsonify(posts=[])
            search_ids = [s['id'] for s in searches]
            rows = db.execute(f"""SELECT p.id AS record_id,
              {downloaded_post('p.id')} AS downloaded,
              EXISTS(SELECT 1 FROM jobs j WHERE j.kind='download'
                AND j.status IN ('queued','running') AND j.download_post_id=p.id) AS queued
              FROM posts p JOIN matches m ON m.post_id=p.id WHERE m.search_id IN ("""+
              ','.join('?' for _ in search_ids)+') AND p.id IN ('+','.join('?' for _ in ids)+')',
              (*search_ids,*ids)).fetchall()
        return jsonify(posts=[dict(record_id=r['record_id'],downloaded=bool(r['downloaded']),queued=bool(r['queued'])) for r in rows])

    return download_checks


