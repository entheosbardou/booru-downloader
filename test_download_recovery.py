"""Download regressions with synthetic media and no production database."""
import hashlib
import io
import json
import os
from contextlib import nullcontext
from email.message import Message
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.request import Request

from PIL import Image

from adapters import BooruSource, XbooruOriginalRedirects


class DownloadRecoveryTests(TestCase):
    def setUp(self):
        work = self.enterContext(TemporaryDirectory())
        with patch.dict(os.environ, {'DISABLE_WORKER': '1', 'DATA_DIR': work, 'DOWNLOAD_ROOT': work}), \
                patch('mysql_store.startup'):
            import app
        self.worker = app
        self.root = Path(work)
        self.enterContext(patch.object(app, 'ROOT', self.root))
        image = io.BytesIO()
        Image.new('RGB', (2, 2), 'blue').save(image, format='PNG')
        self.image = image.getvalue()
        self.md5 = hashlib.md5(self.image).hexdigest()

    def download(self, client, url, *, size_site=False, lookup=None, redirect=None):
        app = self.worker
        db = Mock()
        record = dict(remote_id='42', source_id=1, file_url=url, file_ext='png' if url else '',
                      md5=self.md5 if url else '')
        db.execute.return_value.fetchone.side_effect = [record, {'source_id': 1, 'tags': 'fixture'}, None]
        db.raw_execute.return_value.fetchone.return_value = None
        opener = Mock()
        build_opener = Mock(return_value=opener)

        def open_file(request, timeout):
            if redirect and request.full_url == url:
                handler = build_opener.call_args.args[0]
                handler.redirect_request(request, io.BytesIO(), 302, 'Found', Message(), redirect)
            response = io.BytesIO(self.image)
            response.headers = Message()
            response.headers['Content-Type'] = 'application/octet-stream' if size_site else 'image/png'
            response.headers['Content-Length'] = str(len(self.image))
            if size_site:
                response.headers['Content-Disposition'] = 'attachment; filename="original.png"'
            return response

        opener.open.side_effect = open_file
        with patch.multiple(app, database=lambda: nullcontext(db), get_source=Mock(return_value=client),
                            check_stop=Mock(), pace_search=Mock(), respect_download_backoff=Mock(),
                            read_setting=Mock(return_value='0'), governor=Mock(),
                            build_opener=build_opener, generate_thumbnail=Mock(),
                            report_transfer_progress=Mock()), patch.object(app.time, 'sleep'):
            app.download_new_file({'id': 3, 'search_id': 2, 'max_attempts': 3 if redirect else 1},
                                  {'id': 5, 'folder': str(self.root), 'collection_name': 'fixture'})
        path = Path(db.record_download.call_args.args[1])
        self.assertEqual(path.read_bytes(), self.image)
        self.assertEqual(path.suffix, '.png')
        if lookup:
            lookup.assert_called_once()
        return [(call.args[0].get_method(), call.args[0].full_url) for call in opener.open.call_args_list]

    def test_identical_download_reuses_verified_copy_across_collections_and_ratings(self):
        app = self.worker
        db = Mock()
        collection = self.root / 'collection'
        existing = collection / 'first-site' / 'nsfw' / 'original.png'
        existing.parent.mkdir(parents=True)
        existing.write_bytes(self.image)
        target = self.root / 'other-collection' / 'second-site' / 'sfw' / 'duplicate.png'
        staged = self.root / 'incoming.part'
        staged.write_bytes(self.image)
        db.raw_execute.return_value.fetchone.side_effect = [(10,), (20,)]
        db.raw_execute.return_value.fetchall.return_value = [(20, str(existing))]

        with patch.multiple(app, database=lambda: nullcontext(db), check_stop=Mock()):
            saved = app.finish_download({'id': 3}, {'id': 5}, Mock(id=1), target, staged)

        self.assertEqual(saved, existing)
        db.link_download_file.assert_called_once_with(5, 10)
        db.record_download.assert_not_called()
        self.assertFalse(target.exists())
        self.assertEqual(existing.read_bytes(), self.image)

    def test_download_ignores_unusable_candidates(self):
        app = self.worker
        collection = self.root / 'collection'
        target = collection / 'second-site' / 'nsfw' / 'new.png'
        target.parent.mkdir(parents=True)
        for index, (parent, contents) in enumerate([
            (collection / 'checksum error' / 'first-site' / 'nsfw', self.image),
            (collection / 'first-site' / 'nsfw', b'x' * len(self.image)),
        ]):
            with self.subTest(parent=parent):
                existing = parent / 'original.png'
                existing.parent.mkdir(parents=True)
                existing.write_bytes(contents)
                staged = self.root / f'incoming-{index}.part'
                staged.write_bytes(self.image)
                db = Mock()
                db.raw_execute.return_value.fetchone.side_effect = [(10,), (20,)]
                db.raw_execute.return_value.fetchall.return_value = [(20, str(existing))]

                with patch.multiple(app, database=lambda: nullcontext(db), check_stop=Mock()):
                    saved = app.finish_download({'id': 3}, {'id': 5}, Mock(id=1), target, staged)

                self.assertEqual(saved, target)
                self.assertEqual(target.read_bytes(), self.image)
                self.assertEqual(existing.read_bytes(), contents)
                db.link_download_file.assert_not_called()
                db.record_download.assert_called_once()

    def test_e621_legacy_and_current_originals(self):
        client = BooruSource({'api': 'e621', 'url': 'https://e621.net'})
        url = 'https://static1.e621.net/data/original.png'
        metadata = dict(ext='png', size=len(self.image), md5=self.md5)
        legacy = dict(file=dict(metadata, url=url, width=2, height=2))
        current = dict(files=dict(meta=metadata, original=dict(url=url, width=2, height=2)))
        for fields in (legacy, current):
            with self.subTest(fields=list(fields)):
                post, = client.parse(json.dumps({'posts': [dict(id=42, **fields)]}).encode())
                self.assertEqual((post['file_url'], post['file_ext'], post['checksum'], post['file_size']),
                                 (url, 'png', self.md5, len(self.image)))
        fresh = client.normalize(dict(id=42, **current))
        self.assertEqual(client.normalize({'id': 42, 'files': {'original': {'url': None}}})['file_url'], '')
        with patch.object(client, 'fetch', return_value=[dict(fresh, id=41), fresh]) as fetch:
            self.assertEqual(self.download(client, '', lookup=fetch), [('GET', url)])
            self.assertEqual(fetch.call_args.args, ('id:42',))

    def test_xbooru_uses_original_url_unchanged(self):
        client = BooruSource({'api': 'gelbooru', 'url': 'https://xbooru.com'})
        url = 'https://img.xbooru.com/images/original.png'
        self.assertEqual(self.download(client, url), [('GET', url)])

    def test_xbooru_retries_known_hotlink_redirect_over_https(self):
        client = BooruSource({'api': 'gelbooru', 'url': 'https://xbooru.com'})
        url = 'https://img.xbooru.com/images/original.png'
        redirect = 'http://xbooru.com/public/hotlink.php?id=42'
        page_url = 'https://img.xbooru.com//images/original.png?42'
        self.assertEqual(self.download(client, url, redirect=redirect), [('GET', url), ('GET', page_url)])

    def test_xbooru_rejects_other_http_redirects(self):
        client = BooruSource({'api': 'gelbooru', 'url': 'https://xbooru.com'})
        url = 'https://img.xbooru.com/images/original.png'
        handler = XbooruOriginalRedirects(client.valid_file_url, url)
        for redirect in ('http://xbooru.com/images/original.png', 'http://other.test/public/hotlink.php'):
            with self.subTest(redirect=redirect), self.assertRaisesRegex(ValueError, 'Image URLs must use HTTPS'):
                handler.redirect_request(Request(url), io.BytesIO(), 302, 'Found', Message(), redirect)

    def test_sizebooru_uses_attachment_filename_when_html_has_no_filename(self):
        client = BooruSource({'api': 'shimmie', 'url': 'https://sizebooru.com'})
        url = 'https://sizebooru.com/Picture/42'
        page = b'<img src="/Picture/42" alt="A title. Not a filename">'
        with patch.object(client, '_read', side_effect=lambda *args: args[-1](page)):
            self.assertEqual(self.download(client, '', size_site=True), [('HEAD', url), ('GET', url)])
