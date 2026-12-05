"""Exercise Derpibooru's request limits without contacting the site."""
import io
from http.client import HTTPResponse
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import HTTPSHandler, ProxyHandler, build_opener

from adapters import BooruSource
from media_api import _post_page_status
from rate_limits import Deferred, DerpibooruLimits, Governor


SITE = 'https://derpibooru.org'
SEARCH = SITE + '/api/v1/json/search/images'
CDN = 'https://cdn.derpicdn.net/image.png'


class FixtureHTTPS(HTTPSHandler):
    def https_open(self, request):
        wire_response = self.reply(request)
        socket = Mock(makefile=Mock(return_value=io.BufferedReader(io.BytesIO(wire_response))))
        response = HTTPResponse(socket, method=request.get_method())
        response.begin()
        response.url = request.full_url
        response.msg = response.reason
        return response


class DerpibooruTests(TestCase):
    def setUp(self):
        self.now = 1000
        governor = Governor(clock=lambda: self.now)
        self.enterContext(patch('rate_limits.governor', governor))
        self.transport = FixtureHTTPS()
        self.transport.reply = Mock(return_value=b'HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n')
        self.opener = self.build_opener(DerpibooruLimits())

    def build_opener(self, *handlers):
        return build_opener(self.transport, ProxyHandler({}), *handlers)

    def assert_deferred(self, until, call, *args, **kwargs):
        with self.assertRaises(Deferred) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.until, until)

    def test_separate_rolling_request_budgets(self):
        for index in range(20):
            self.opener.open(f'{SEARCH}?page={index}').close()
        self.assert_deferred(1010, self.opener.open, SITE + '/api/v1/json/search/tags')
        for index in range(30):
            self.opener.open(CDN if index % 2 else SITE + '/images/10').close()
        self.assert_deferred(1005, self.opener.open, CDN)
        self.assertEqual(self.transport.reply.call_count, 50)
        self.now = 1005
        self.opener.open(CDN).close()
        self.assert_deferred(1010, self.opener.open, SEARCH)
        self.now = 1010
        self.opener.open(SEARCH).close()

    def test_search_challenge_defers_other_paths_without_retrying(self):
        self.transport.reply.return_value = b'HTTP/1.1 501 Challenge\r\nContent-Type: text/html; charset=utf-8\r\n\r\n'
        client = BooruSource(dict(name='Derpibooru', url=SITE, api='philomena'))
        with patch('adapters.build_opener', self.build_opener):
            self.assert_deferred(1005, client.fetch, 'safe', delay=0)
        self.assert_deferred(1005, self.opener.open, CDN)
        self.transport.reply.assert_called_once()
        self.transport.reply.return_value = b'HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n'
        self.opener.open('https://furbooru.org/api/v1/json/search/images').close()
        self.now = 1005
        self.opener.open(CDN).close()

    def test_post_page_challenge_prevents_head_to_get_fallback(self):
        self.transport.reply.return_value = b'HTTP/1.1 501 Challenge\r\nContent-Type: text/html\r\n\r\n'
        client = BooruSource(dict(name='Derpibooru', url=SITE, api='philomena'))
        with patch('media_api.build_opener', self.build_opener):
            self.assert_deferred(1005, _post_page_status, SITE + '/images/10', client, {}, 0)
        self.transport.reply.assert_called_once()
        self.assertEqual(self.transport.reply.call_args.args[0].get_method(), 'HEAD')

    def test_empty_500_on_redirected_request_blocks_search_for_15_minutes(self):
        self.transport.reply.side_effect = [
            f'HTTP/1.1 302 Found\r\nLocation: {CDN}\r\nContent-Length: 0\r\n\r\n'.encode(),
            b'HTTP/1.1 500 Blocked\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n',
        ]
        self.assert_deferred(1900, self.opener.open, SITE + '/images/10')
        self.now = 1899
        self.assert_deferred(1900, self.opener.open, SEARCH)
        self.assertEqual(self.transport.reply.call_count, 2)

    def test_nonempty_500_and_non_html_501_remain_regular_errors(self):
        for status in (500, 501):
            with self.subTest(status=status):
                self.transport.reply.return_value = (
                    f'HTTP/1.1 {status} Error\r\nContent-Type: text/plain\r\nContent-Length: 5\r\n\r\nerror'.encode()
                )
                with self.assertRaises(HTTPError) as caught:
                    self.opener.open(SEARCH)
                with caught.exception as response:
                    self.assertEqual(response.code, status)
                    self.assertEqual(response.read(), b'error')
