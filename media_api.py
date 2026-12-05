"""Bounded remote preview requests, isolated from saved-result queries."""
import re
import threading
from urllib.error import HTTPError
from urllib.parse import urljoin, urlparse
from urllib.request import ProxyHandler, Request, build_opener
from flask import Response, abort, jsonify, request
from adapters import NoRedirects, Redirects
from rate_limits import DerpibooruLimits, governor
from relational import post_value


def _post_page_status(url, client, headers, interval):
    opener = build_opener(ProxyHandler({}), NoRedirects(), DerpibooruLimits())

    def summarize(response):
        status = response.getcode()
        governor.observe(client.url, url, response.headers, status, api=False)
        content_type = response.headers.get('Content-Type', '').split(';', 1)[0].lower()
        location = response.headers.get('Location') or ''
        redirect_path = urlparse(urljoin(url, location)).path if location else ''
        login_redirect = any(part in ('login', 'log_in', 'signin', 'sign_in') for part in redirect_path.lower().split('/'))
        return dict(http_status=status, responded_with_html=content_type in ('text/html', 'application/xhtml+xml'),
                    redirected=300 <= status < 400, login_redirect=login_redirect)

    for method in ('HEAD', 'GET'):
        governor.before(client.url, url, api=False, interval=interval)
        try:
            with opener.open(Request(url, headers=headers, method=method), timeout=6) as response:
                return summarize(response)
        except HTTPError as exc:
            with exc:
                summary = summarize(exc)
            if method == 'HEAD' and exc.code in (405, 501):
                continue
            return summary


def _original_page_url(client, remote_id):
    url = client.valid_file_url(client.post_url(remote_id))
    if urlparse(url).hostname not in {urlparse(client.url).hostname, urlparse(client.api_url).hostname}:
        raise ValueError('The original page is outside the configured site.')
    return url


def _saved_page_headers(url, client):
    client.valid_api_url(url)
    headers = client.download_headers(url)
    if client.api_key and client.auth_mode == 'header':
        name = client.api_key_name
        if not name or name.casefold() in {'host', 'connection', 'content-length', 'transfer-encoding', 'proxy-authorization'}:
            raise ValueError('The configured API key header cannot be used for post pages.')
        headers[name] = client.api_key
    return headers


def register_media_routes(app, *, database, get_source, read_setting, refresh_expiring_media, display_source=None):
    PREVIEW_SLOTS = threading.BoundedSemaphore(2)
    ORIGINAL_STATUS_SLOTS = threading.BoundedSemaphore(2)

    @app.get('/api/posts/<int:record_id>/original-status')
    def original_status(record_id):
        auth = request.args.get('auth', 'never')
        if auth not in ('never', 'if_needed'):
            raise ValueError('Choose anonymous or credential-assisted verification.')
        if not ORIGINAL_STATUS_SLOTS.acquire(blocking=False):
            return jsonify(verification='Other original post checks are running.'), 503
        try:
            return jsonify(check_original_status(record_id, auth))
        finally:
            ORIGINAL_STATUS_SLOTS.release()

    def check_original_status(record_id, auth):
        with database() as db:
            post = db.execute('SELECT source_id,remote_id FROM posts WHERE id=?', (record_id,)).fetchone()
            if not post:
                abort(404)
            client = (display_source or get_source)(db, post['source_id'])
            interval = client.download_interval or float(read_setting(db, 'delay', '2'))
        try:
            url = _original_page_url(client, post['remote_id'])
            headers = {'Accept': 'text/html', 'User-Agent': client.user_agent}
            result = _post_page_status(url, client, headers, interval)
        except (OSError, ValueError):
            return dict(verification='The original page did not return a usable HTTP response.', credential_status='not_sent')
        if auth == 'never' or not (result['http_status'] in (401, 403) or result['login_redirect']):
            return dict(result, credential_status='not_sent')

        if urlparse(url).hostname != urlparse(client.api_url).hostname:
            return dict(result, credential_status='page_host_differs_from_api_host')
        try:
            with database() as db:
                client = get_source(db, post['source_id'])
            if _original_page_url(client, post['remote_id']) != url:
                return dict(result, credential_status='site_changed_during_check')
            headers = _saved_page_headers(url, client)
            has_auth = ({key.casefold() for key in headers} & {'cookie', 'authorization'}
                        or (client.api_key and client.auth_mode == 'header'))
            if not has_auth:
                return dict(result, credential_status='no_compatible_saved_session')
        except (OSError, ValueError):
            return dict(result, credential_status='saved_session_unavailable')
        headers['Accept'] = 'text/html'
        try:
            return dict(_post_page_status(url, client, headers, interval), credential_status='sent')
        except (OSError, ValueError):
            return dict(result, credential_status='authenticated_request_failed')

    @app.get('/api/posts/<int:record_id>/preview')
    def proxy_preview(record_id):
        if not PREVIEW_SLOTS.acquire(blocking=False):
            return Response(status=503,headers={'Retry-After':'1','X-Preview-Busy':'1','Cache-Control':'no-store'})
        try:
            return fetch_preview(record_id)
        finally:
            PREVIEW_SLOTS.release()


    def fetch_preview(record_id):
        with database() as db:
            record = db.execute('SELECT * FROM post_records WHERE id=?',(record_id,)).fetchone()
            if not record:
                abort(404)
            client = get_source(db,record['source_id'])
            post = post_value(record)
            media_interval = client.download_interval or float(read_setting(db, 'delay', '2'))
        post = refresh_expiring_media(record_id, client, post, 'preview_url')
        for attempt in range(2):
            try:
                return read_preview(client,post,media_interval)
            except HTTPError as exc:
                if attempt == 0 and client.api == 'sankaku' and exc.code in (401,403):
                    post = refresh_expiring_media(record_id,client,post,'preview_url',force=True)
                    continue
                raise ValueError('The source preview is currently unavailable.') from None


    def read_preview(client,post,media_interval):
        url = client.valid_file_url(client.absolute(post.get('preview_url') or ''))
        req = Request(url,headers=client.preview_headers(url))
        governor.before(client.url,url,api=False,interval=media_interval)
        try:
            with build_opener(Redirects(client.valid_file_url), DerpibooruLimits()).open(req,timeout=12) as response:
                governor.observe(client.url,url,response.headers,api=False)
                kind = response.headers.get('Content-Type','').split(';')[0].lower()
                untyped_rule34hentai = (not kind and client.web_post_site == 'rule34hentai.net'
                                        and re.fullmatch(r'/_thumbs/[a-f0-9]{32}/thumb\.jpg', urlparse(response.geturl()).path)
                                        and urlparse(response.geturl()).hostname == client.web_post_site)
                if not kind.startswith('image/') and not untyped_rule34hentai:
                    raise ValueError('The source did not provide an image preview.')
                body = response.read(4*1024*1024+1)
                if len(body)>4*1024*1024 or not body:
                    raise ValueError('The preview is empty or too large.')
                if untyped_rule34hentai:
                    if not body.startswith(b'\xff\xd8\xff'):
                        raise ValueError('The source did not provide a JPEG preview.')
                    kind = 'image/jpeg'
                cache = 'no-store' if 'no-store' in response.headers.get('Cache-Control','') else 'private, max-age=300'
        except HTTPError as exc:
            try:
                governor.observe(client.url,url,exc.headers,exc.code,api=False)
            finally:
                exc.close()
            raise
        except OSError:
            raise ValueError('The source preview is currently unavailable.') from None
        return Response(body,content_type=kind,headers={'Cache-Control':cache,'X-Content-Type-Options':'nosniff'})


