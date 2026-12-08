import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from src.update import UpdateError, check_for_update, download_update, version_key


class FakeResponse:
    def __init__(self, payload=None, chunks=(), headers=None, status=200, error=None):
        self.payload = payload
        self.chunks = chunks
        self.headers = headers or {}
        self.status_code = status
        self.error = error
        self.url = 'https://release-assets.githubusercontent.com/test'

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload

    def iter_content(self, chunk_size):
        yield from self.chunks
        if self.error:
            raise self.error


class HttpErrorResponse(FakeResponse):
    def __init__(self, status_code, url):
        super().__init__()
        self.status_code = status_code
        self.url = url

    def raise_for_status(self):
        import requests
        error = requests.HTTPError('failed')
        error.response = self
        raise error


class UpdateTests(unittest.TestCase):
    @staticmethod
    def asset(data=b'MZabcdefgh', *, digest=True):
        value = {'name':'update.exe', 'url':'https://github.com/example/releases/download/v9.0/update.exe',
                 'size':len(data)}
        if digest:
            value['digest'] = 'sha256:' + hashlib.sha256(data).hexdigest()
        return value

    def test_disconnect_retries_from_saved_offset_and_reports_resumed_progress(self):
        asset = self.asset()
        step1 = FakeResponse(chunks=[b'MZab'], headers={'Content-Length':'10', 'ETag':'"one"'},
                             error=requests.exceptions.ChunkedEncodingError())
        step2 = FakeResponse(chunks=[b'cdefgh'], headers={'Content-Length':'6', 'ETag':'"one"',
                             'Content-Range':'bytes 4-9/10'}, status=206)
        progress = []
        with tempfile.TemporaryDirectory() as folder, patch('src.update.time.sleep'), \
             patch('src.update.requests.get', side_effect=[step1,step2]) as get:
            file = download_update(asset, Path(folder), progress.append, request_get=get)
            self.assertEqual(file.read_bytes(), b'MZabcdefgh')
            self.assertEqual(get.call_args_list[1].kwargs['headers']['Range'],'bytes=4-9')
            self.assertEqual(get.call_args_list[1].kwargs['headers']['If-Range'],'"one"')
            self.assertTrue(any(x.get('phase') == 'retrying' for x in progress))
            self.assertTrue(any(x.get('resumed') for x in progress))
            self.assertEqual(list(Path(folder).iterdir()),[file])

    def test_saved_partial_survives_exhausted_retries_and_next_call_resumes_without_metadata_digest(self):
        asset = self.asset(digest=False)
        first = FakeResponse(chunks=[b'MZab'], headers={'Content-Length':'10','ETag':'"first"'},
                             error=requests.exceptions.ReadTimeout())
        resumed = FakeResponse(chunks=[b'cdefgh'], headers={'Content-Length':'6',
                    'Content-Range':'bytes 4-9/10','ETag':'"first"'}, status=206)
        with tempfile.TemporaryDirectory() as folder, patch('src.update.time.sleep'):
            root = Path(folder)
            with patch('src.update.requests.get', side_effect=[first,requests.Timeout(),requests.Timeout()]) as get:
                with self.assertRaisesRegex(UpdateError,'超时.*保留'):
                    download_update(asset, root, request_get=get)
            self.assertEqual((root/'update.exe.part').read_bytes(),b'MZab')
            self.assertFalse((root/'update.exe').exists())
            with patch('src.update.requests.get', return_value=resumed) as get:
                self.assertEqual(download_update(asset, root, request_get=get).read_bytes(), b'MZabcdefgh')
                self.assertEqual(get.call_args.kwargs['headers']['Range'],'bytes=4-9')

    def test_invalid_range_or_digest_is_never_installed(self):
        asset = self.asset()
        for final in [
            FakeResponse(chunks=[b'bcdefgh'],headers={'Content-Range':'bytes 3-9/10'},status=206),
            FakeResponse(chunks=[b'xxxxxx'],headers={'Content-Range':'bytes 4-9/10'},status=206),
        ]:
            first = FakeResponse(chunks=[b'MZab'], headers={'Content-Length':'10'},
                                 error=requests.exceptions.ChunkedEncodingError())
            with self.subTest(headers=final.headers), tempfile.TemporaryDirectory() as folder, \
                 patch('src.update.time.sleep'), patch('src.update.requests.get',side_effect=[first,final]) as get:
                root=Path(folder)
                with self.assertRaisesRegex(UpdateError,'续传位置|SHA-256'):
                    download_update(asset,root,request_get=get)
                self.assertFalse((root/'update.exe').exists())

    def test_range_ignored_restarts_without_appending_and_verifies(self):
        first=FakeResponse(chunks=[b'MZab'],headers={'Content-Length':'10','ETag':'"first"'},
                           error=requests.exceptions.ChunkedEncodingError())
        full=FakeResponse(chunks=[b'MZabcdefgh'],headers={'Content-Length':'10','ETag':'"second"'})
        with tempfile.TemporaryDirectory() as folder, patch('src.update.time.sleep'), \
             patch('src.update.requests.get',side_effect=[first,full]) as get:
            file=download_update(self.asset(),Path(folder),request_get=get)
            self.assertEqual(file.read_bytes(),b'MZabcdefgh')
            self.assertEqual(get.call_args.kwargs['headers']['Range'],'bytes=4-9')

    def test_large_resume_uses_bounded_successive_ranges(self):
        steps=[
            FakeResponse(chunks=[b'MZab'],headers={'Content-Length':'10'},
                         error=requests.exceptions.ChunkedEncodingError()),
            FakeResponse(chunks=[b'cde'],headers={'Content-Range':'bytes 4-6/10'},status=206),
            FakeResponse(chunks=[b'fgh'],headers={'Content-Range':'bytes 7-9/10'},status=206),
        ]
        with tempfile.TemporaryDirectory() as folder, patch('src.update.time.sleep'), \
             patch('src.update._RESUME_SEGMENT_BYTES',3), patch('src.update.requests.get',side_effect=steps) as get:
            file=download_update(self.asset(),Path(folder),request_get=get)
            self.assertEqual(file.read_bytes(),b'MZabcdefgh')
            self.assertEqual([c.kwargs['headers'].get('Range') for c in get.call_args_list],
                             [None,'bytes=4-6','bytes=7-9'])

    def test_network_failures_keep_recovering_if_each_failure_makes_meaningful_progress(self):
        drops=requests.exceptions.ChunkedEncodingError
        steps=[
            FakeResponse(chunks=[b'MZ'],headers={'Content-Length':'10'},error=drops()),
            FakeResponse(chunks=[b'ab'],headers={'Content-Range':'bytes 2-9/10'},status=206,error=drops()),
            FakeResponse(chunks=[b'cd'],headers={'Content-Range':'bytes 4-9/10'},status=206,error=drops()),
            FakeResponse(chunks=[b'ef'],headers={'Content-Range':'bytes 6-9/10'},status=206,error=drops()),
            FakeResponse(chunks=[b'gh'],headers={'Content-Range':'bytes 8-9/10'},status=206),
        ]
        with tempfile.TemporaryDirectory() as folder, patch('src.update.time.sleep'), \
             patch('src.update._RETRY_PROGRESS_BYTES',2), patch('src.update.requests.get',side_effect=steps) as get:
            self.assertEqual(download_update(self.asset(),Path(folder),request_get=get).read_bytes(),b'MZabcdefgh')
            self.assertEqual(get.call_count,5)

    def test_http_rejection_and_disk_write_error_have_distinct_messages(self):
        rejected=FakeResponse(status=403)
        full=FakeResponse(chunks=[b'MZabcdefgh'],headers={'Content-Length':'10'})
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            with self.assertRaisesRegex(UpdateError,'HTTP 403'):
                download_update(self.asset(),root,request_get=lambda *args,**kwargs:rejected)
            with patch('src.update.os.replace',side_effect=PermissionError(13,'Access denied')):
                with self.assertRaisesRegex(UpdateError,'文件无法读写.*errno 13'):
                    download_update(self.asset(),root,request_get=lambda *args,**kwargs:full)
            self.assertFalse((root/'update.exe').exists())

    def test_oversized_body_cannot_leave_a_complete_but_unverified_resume(self):
        full=b'MZabcdefgh'
        bad_response=FakeResponse(chunks=[full,b'overflow'],headers={'Content-Length':'10','ETag':'"one"'})
        next_response=FakeResponse(chunks=[full],headers={'Content-Length':'10','ETag':'"one"'})
        with tempfile.TemporaryDirectory() as folder, \
             patch('src.update.requests.get',side_effect=[bad_response,next_response]) as get:
            root=Path(folder)
            with self.assertRaisesRegex(UpdateError,'超过更新包大小'):
                download_update(self.asset(digest=False),root,request_get=get)
            target=download_update(self.asset(digest=False),root,request_get=get)
            self.assertEqual(target.read_bytes(),full)
            self.assertNotIn('Range',get.call_args.kwargs['headers'])
    def test_version_key_accepts_v_prefix(self):
        self.assertEqual(version_key("v0.3.7"), (0, 3, 7))
        with self.assertRaises(UpdateError):
            version_key("release-3")

    def test_check_selects_windows_installer(self):
        payload = {
            "tag_name": "v0.3.8",
            "html_url": "https://github.com/qilirampart/Material-management/releases/tag/v0.3.8",
            "assets": [
                {"name": "DianzhongMaterialAssistant-macos-0.3.8.zip", "size": 2, "browser_download_url": "https://github.com/qilirampart/Material-management/releases/download/v0.3.8/DianzhongMaterialAssistant-macos-0.3.8.zip"},
                {"name": "DianzhongMaterialAssistant-Setup-0.3.8.exe", "size": 3,
                 "digest": "sha256:" + "b" * 64,
                 "browser_download_url": "https://github.com/qilirampart/Material-management/releases/download/v0.3.8/DianzhongMaterialAssistant-Setup-0.3.8.exe"},
            ],
        }
        found = check_for_update(current_version="0.3.7", system="Windows", request_get=lambda *args, **kwargs: FakeResponse(payload))
        self.assertTrue(found["update_available"])
        self.assertEqual(found["asset"]["name"], "DianzhongMaterialAssistant-Setup-0.3.8.exe")
        self.assertEqual(found["asset"]["digest"], "sha256:" + "b" * 64)

    def test_check_skips_online_installer_for_windows_updates(self):
        payload = {
            "tag_name": "v0.3.8",
            "html_url": "https://github.com/qilirampart/Material-management/releases/tag/v0.3.8",
            "assets": [
                {"name": "DianzhongMaterialAssistant-OnlineInstaller-0.3.8.exe", "size": 2, "browser_download_url": "https://github.com/qilirampart/Material-management/releases/download/v0.3.8/DianzhongMaterialAssistant-OnlineInstaller-0.3.8.exe"},
                {"name": "DianzhongMaterialAssistant-Setup-0.3.8.exe", "size": 3, "browser_download_url": "https://github.com/qilirampart/Material-management/releases/download/v0.3.8/DianzhongMaterialAssistant-Setup-0.3.8.exe"},
            ],
        }
        found = check_for_update(current_version="0.3.7", system="Windows", request_get=lambda *args, **kwargs: FakeResponse(payload))
        self.assertEqual(found["asset"]["name"], "DianzhongMaterialAssistant-Setup-0.3.8.exe")

    def test_download_update_writes_atomically_and_reports_progress(self):
        updates = []
        with tempfile.TemporaryDirectory() as directory:
            target = download_update(
                {"name": "update.exe", "url": "https://github.com/qilirampart/Material-management/releases/download/v0.3.8/update.exe", "size": 3},
                Path(directory),
                progress=updates.append,
                request_get=lambda *args, **kwargs: FakeResponse(chunks=[b"M", b"Za"], headers={"Content-Length": "3"}),
            )
            self.assertEqual(target.read_bytes(), b"MZa")
            self.assertFalse(target.with_suffix(".exe.part").exists())
        self.assertEqual(updates[-1]["downloaded"], 3)

    def test_rate_limited_api_falls_back_to_public_release_redirect(self):
        calls = []

        def request_get(url, **kwargs):
            calls.append(url)
            if 'api.github.com' in url:
                return HttpErrorResponse(403, url)
            return FakeResponse()

        release_page = FakeResponse()
        release_page.url = 'https://github.com/qilirampart/Material-management/releases/tag/v0.3.8'

        def redirecting_get(url, **kwargs):
            if 'api.github.com' in url:
                return HttpErrorResponse(403, url)
            return release_page

        found = check_for_update(current_version='0.3.7', system='Windows', request_get=redirecting_get)
        self.assertTrue(found['update_available'])
        self.assertIn('DianzhongMaterialAssistant-Setup-0.3.8.exe', found['asset']['url'])
