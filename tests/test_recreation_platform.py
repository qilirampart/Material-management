import tempfile
import threading
import unittest
import requests
from pathlib import Path
from unittest.mock import Mock, patch

from src.recreation import RecreationBatch, RecreationStopped
from src.recreation_platform import (
    build_platform_job_script, collect_platform_materials, download_platform_materials, download_material,
    parse_material_page, validate_material_url,
    PlatformMaterialClient, PlatformRateLimited, RecreationPlatformError, _query_windows,
)
from src.media import run


class RecreationPlatformTests(unittest.TestCase):
    def test_prefetch_overlaps_transfer_but_skips_existing_and_filtered_material(self):
        with tempfile.TemporaryDirectory() as folder:
            batch = RecreationBatch.create(folder, [{'id':'4100','name':'测试剧'}], exclude_name='小方块')
            batch.record_page(batch.state['dramas'][0], [
                {'id':str(i),'name':('小方块' if i==2 else '二创')} for i in range(1,6)], 1)
            saved = batch.download_target(batch.state['sources'][2])
            saved.parent.mkdir(parents=True)
            saved.touch()
            requested = []
            ahead = threading.Event()
            client = Mock()
            def source(identity, **kwargs):
                requested.append(identity)
                if identity == '4':
                    ahead.set()
                return identity
            client.source_url.side_effect = source
            def transfer(url, partial, **kwargs):
                if url == '1':
                    if not ahead.wait(3) or requested != ['1', '4']:
                        raise AssertionError('one future source expected during the first transfer')
                partial.write_bytes(b'fixture')
            with patch('src.recreation.validate_video', return_value={}), \
                 patch('src.recreation_platform.validate_video', return_value={}):
                result = download_platform_materials(batch,client,transfer=transfer,prefetch_next=True)
            self.assertEqual(requested, ['1','4','5'])
            self.assertEqual(result['completed'], 4)
            self.assertEqual(result['excluded'], 1)
            self.assertFalse(result['remaining_ids'])

    def test_prefetched_login_failure_keeps_current_video_and_unstarted_items(self):
        from src.recreation_platform import DownloadQueueBlocked
        with tempfile.TemporaryDirectory() as folder:
            batch = RecreationBatch.create(folder, [{'id':'4100','name':'测试剧'}])
            batch.record_page(batch.state['dramas'][0], [{'id':str(i), 'name':'二创'} for i in (1,2,3)], 1)
            client = Mock()
            client.source_url.side_effect = ['first', DownloadQueueBlocked('重新登录')]
            with patch('src.recreation.validate_video', return_value={}):
                result = download_platform_materials(batch,client,prefetch_next=True,
                    transfer=lambda _url, partial, **kwargs: partial.write_bytes(b'first'))
            self.assertEqual(result['completed'],1)
            self.assertEqual(result['remaining_ids'],['4100_2','4100_3'])
            self.assertEqual(result['pause_reason'],'重新登录')
            self.assertEqual(client.source_url.call_count,2)

    def test_prefetched_cdn_rejection_refreshes_only_that_url_once(self):
        from src.recreation_platform import MaterialURLRejected
        with tempfile.TemporaryDirectory() as folder:
            batch = RecreationBatch.create(folder, [{'id':'4100','name':'测试剧'}])
            batch.record_page(batch.state['dramas'][0], [{'id':str(i), 'name':'二创'} for i in (1,2)], 1)
            client = Mock()
            client.source_url.side_effect = ['first', 'old', 'fresh']
            tries = []
            def transfer(url, partial, **kwargs):
                tries.append(url)
                if url == 'old':
                    raise MaterialURLRejected('HTTP 403')
                partial.write_bytes(b'valid')
            with patch('src.recreation.validate_video', return_value={}):
                result = download_platform_materials(batch,client,prefetch_next=True,transfer=transfer)
            self.assertEqual(tries,['first','old','fresh'])
            self.assertEqual([c.args[0] for c in client.source_url.call_args_list],['1','2','2'])
            self.assertEqual(result['completed'],2)

    def test_pausing_cancels_inflight_prefetch_before_return_and_does_not_start_next_file(self):
        with tempfile.TemporaryDirectory() as folder:
            batch = RecreationBatch.create(folder, [{'id':'4100','name':'测试剧'}])
            batch.record_page(batch.state['dramas'][0], [{'id':str(i), 'name':'二创'} for i in (1,2,3)], 1)
            paused, ahead, observed_stop = (threading.Event() for _ in range(3))
            client = Mock()
            def source(identity, *, cancelled=None):
                if identity == '2':
                    ahead.set()
                    if not paused.wait(3) or not cancelled():
                        raise AssertionError('pending request did not receive stop')
                    observed_stop.set()
                    raise RecreationStopped()
                return identity
            client.source_url.side_effect = source
            def transfer(_url, partial, **kwargs):
                if not ahead.wait(3):
                    raise AssertionError('next address fetch was not started')
                partial.write_bytes(b'valid')
            def progress(event):
                if event['phase'] == 'downloaded':
                    paused.set()
            with patch('src.recreation.validate_video', return_value={}):
                result = download_platform_materials(batch, client, transfer=transfer,
                    prefetch_next=True, should_stop=paused.is_set, progress=progress)
            self.assertTrue(observed_stop.is_set())
            self.assertTrue(result['stopped'])
            self.assertEqual(result['completed'],1)
            self.assertEqual(result['remaining_ids'],['4100_2','4100_3'])
            self.assertEqual([c.args[0] for c in client.source_url.call_args_list],['1','2'])
    def test_login_or_network_pause_keeps_incomplete_items_without_touching_later_files(self):
        from unittest.mock import Mock
        from src.recreation_platform import DownloadQueueBlocked
        for reason in ('请重新登录', '请检查网络'):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory() as folder:
                batch = RecreationBatch.create(folder, [{'id':'4100','name':'测试剧'}])
                batch.record_page(batch.state['dramas'][0], [{'id':str(i), 'name':str(i)} for i in (1,2,3)], 1)
                first = Path(folder)/'ready.mp4'
                first.touch()
                batch.state['sources'][0].update(path=str(first), download_status='downloaded')
                batch.save()
                client = Mock()
                client.source_url.side_effect = DownloadQueueBlocked(reason)
                result = download_platform_materials(batch, client)
                client.source_url.assert_called_once_with('2')
                self.assertEqual(result['remaining_ids'], ['4100_2', '4100_3'])
                self.assertEqual(result['pause_reason'], reason)
                self.assertEqual([x['download_status'] for x in RecreationBatch.load(batch.folder).state['sources']],
                                  ['downloaded','failed','pending'])

    def test_download_retries_connection_failure_and_replaces_partial_bytes(self):
        class Response:
            status_code = 200
            headers = {'content-length': '4'}
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def iter_content(self, size): yield b'done'
        with tempfile.TemporaryDirectory() as folder:
            partial = Path(folder) / 'video.mp4.part'
            partial.write_bytes(b'old partial bytes')
            with patch('src.recreation_platform.requests.get', side_effect=[requests.ConnectionError('private URL'), Response()]) as get, \
                    patch('src.recreation_platform.time.sleep'):
                download_material('https://material.wuread.cn/video', partial)
            self.assertEqual(get.call_count, 2)
            self.assertEqual(partial.read_bytes(), b'done')

    def test_stop_during_retry_does_not_issue_another_request(self):
        stopped = []
        with tempfile.TemporaryDirectory() as folder, \
                patch('src.recreation_platform.requests.get', side_effect=requests.Timeout('private URL')) as get, \
                patch('src.recreation_platform.time.sleep', side_effect=lambda _: stopped.append(True)):
            with self.assertRaises(RecreationStopped):
                download_material('https://material.wuread.cn/video', Path(folder) / 'video.part',
                                  should_stop=lambda: bool(stopped))
            self.assertEqual(get.call_count, 1)

    def test_permanent_http_failure_is_not_retried_and_does_not_overwrite_partial(self):
        class Response:
            status_code = 403
            def __enter__(self): return self
            def __exit__(self, *args): pass
        with tempfile.TemporaryDirectory() as folder:
            partial = Path(folder) / 'video.part'
            partial.write_bytes(b'previous attempt')
            with patch('src.recreation_platform.requests.get', return_value=Response()) as get:
                with self.assertRaisesRegex(RuntimeError, 'HTTP 403'):
                    download_material('https://material.wuread.cn/video', partial)
                self.assertEqual(get.call_count, 1)
            self.assertEqual(partial.read_bytes(), b'previous attempt')

    def test_retry_exhaustion_is_bounded_and_does_not_disclose_url(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch('src.recreation_platform.requests.get', side_effect=requests.Timeout('secret signed URL')) as get, \
                patch('src.recreation_platform.time.monotonic', side_effect=range(0, 1000, 20)):
            with self.assertRaisesRegex(RuntimeError, '3 次') as raised:
                download_material('https://material.wuread.cn/video', Path(folder) / 'video.part')
            self.assertNotIn('secret', str(raised.exception))
            self.assertEqual(get.call_count, 3)

    def test_changing_dates_requires_new_batch_instead_of_mixing_query_results(self):
        with tempfile.TemporaryDirectory() as folder:
            batch = RecreationBatch.create(folder, [{'id': '4100', 'name': '测试剧'}])
            batch.record_page(batch.state['dramas'][0], [{'id': '1', 'name': '二创'}], 1)
            batch.state['query_dates'] = {'start': '2014-01-01', 'end': '2026-11-12'}
            with self.assertRaisesRegex(ValueError, '新建批次'):
                collect_platform_materials(batch, object(), '2026-11-01', '2026-11-12')
            self.assertEqual(batch.state['query_dates']['start'], '2014-01-01')

    def test_rate_limit_is_retried_with_wait_not_immediate_repeated_requests(self):
        client = PlatformMaterialClient('ws://test')
        with patch.object(client, '_request_once', side_effect=[PlatformRateLimited(5), {'id':'4100'}]) as request, \
                patch.object(client, '_wait') as wait:
            self.assertEqual(client.lookup({'id':'4100'}), {'id':'4100'})
            self.assertEqual(request.call_count, 2)
            self.assertIn(5, [call.args[0] for call in wait.call_args_list])
    def test_page_checks_query_identity_and_explicit_total(self):
        payload = {'total': '101', 'rows': [{'id': str(i), 'name': '二创', 'book_id': '4100'} for i in range(100)]}
        result = parse_material_page(payload, '4100', 1, 100)
        self.assertTrue(result['has_next'])
        for invalid in ({'rows': []}, {'total': 1, 'rows': [{'id': '1', 'name': '二创', 'book_id': '4200'}]}):
            with self.assertRaises(ValueError):
                parse_material_page(invalid, '4100', 1, 100)

    def test_short_or_duplicate_page_cannot_silently_skip_materials(self):
        row = {'id': '1', 'name': '二创', 'book_id': '4100'}
        for payload in ({'total': 101, 'rows': [row]},
                        {'total': 2, 'rows': [row, row]}):
            with self.assertRaises(ValueError):
                parse_material_page(payload, '4100', 1)

    def test_recover_existing_video_without_requesting_expired_platform_url(self):
        with tempfile.TemporaryDirectory() as folder:
            batch = RecreationBatch.create(folder, [{'id': '4100', 'name': '测试剧'}])
            batch.record_page(batch.state['dramas'][0], [{'id': '1', 'name': '二创'}], 1)
            item = batch.state['sources'][0]
            target = batch.download_target(item)
            target.parent.mkdir(parents=True)
            target.write_bytes(b'existing validated video')
            with patch('src.recreation_platform.validate_video', return_value={'duration': 1}), \
                    patch('src.recreation_platform.download_material') as transfer:
                result = download_platform_materials(batch, object())
            self.assertEqual(result['completed'], 1)
            transfer.assert_not_called()
            self.assertEqual(RecreationBatch.load(batch.folder).state['sources'][0]['path'], str(target.resolve()))

    def test_reload_recovers_interrupted_query_but_read_only_snapshot_does_not(self):
        with tempfile.TemporaryDirectory() as folder:
            batch = RecreationBatch.create(folder, [{'id': '4100', 'name': '测试剧'}])
            batch.state['collection_status'] = 'in_progress'
            batch.save()
            self.assertEqual(RecreationBatch.load(batch.folder, recover_interrupted=False).state['collection_status'], 'in_progress')
            self.assertEqual(RecreationBatch.load(batch.folder).state['collection_status'], 'paused')

    def test_scripts_only_use_observed_read_endpoints_and_do_not_export_credentials(self):
        script = build_platform_job_script('job1', 'list', {
            'drama_id': '4100', 'keyword': '二创', 'page': 1,
            'start_date': '2014-01-01', 'end_date': '2026-11-12',
        })
        self.assertIn('/material/material/cardList', script)
        self.assertIn('uploadTimeBegin', script)
        self.assertNotIn('localStorage', script)
        self.assertNotIn('document.cookie', script)
        self.assertNotIn('window.open', script)

    def test_signed_material_url_is_preserved_but_arbitrary_targets_are_rejected(self):
        url = 'https://material.wuread.cn/path/video.mp4?signature=sample'
        self.assertEqual(validate_material_url(url), url)
        for url in ('http://127.0.0.1/video', 'https://evil.test/video',
                    'https://user:pass@material.wuread.cn/video'):
            with self.assertRaises(ValueError):
                validate_material_url(url)

    def test_query_windows_cover_leap_day_and_preserve_history_on_retry(self):
        self.assertEqual(_query_windows('2024-02-29', '2025-02-28'),
                         [('2024-03-01', '2025-02-28'), ('2024-02-29', '2024-02-29')])
        with tempfile.TemporaryDirectory() as folder:
            batch = RecreationBatch.create(folder, [{'id':'4100','name':'剧'}], include_name='')
            client = Mock()
            client.lookup.return_value = batch.state['dramas'][0]
            recent = dict(items=[dict(id='1', name='新')], total=1, has_next=False)
            old = dict(items=[dict(id='1', name='重复'), dict(id='2', name='旧')], total=2, has_next=False)
            client.fetch_page.side_effect = [recent, RecreationStopped(), recent, old]
            dates = ('2024-02-29', '2025-02-28')
            collect_platform_materials(batch, client, *dates)
            self.assertEqual(batch.state['collection_status'], 'paused')
            batch = RecreationBatch.load(batch.folder)
            self.assertEqual(batch.state['query_dates'], dict(zip(('start','end'), dates)))
            collect_platform_materials(batch, client, *dates)
            self.assertEqual([x['name'] for x in batch.state['sources']], ['新','旧'])
            self.assertEqual(batch.state['collection_status'], 'complete')
            self.assertEqual([x.args[2:] for x in client.fetch_page.call_args_list],
                             [(1,'2024-03-01','2025-02-28'), (1,'2024-02-29','2024-02-29')] * 2)

    def test_date_error_identifies_failed_page_without_login_advice(self):
        result = dict(error='请检查登录', status=400, date_limit=True)
        with patch('src.recreation_platform.evaluate_edge_page',
                   side_effect=[dict(started=True), dict(pending=False, result=result), None]):
            with self.assertRaisesRegex(RecreationPlatformError, '时间跨度不能超过366天.*4100.*第 2 页'):
                PlatformMaterialClient('test').fetch_page({'id':'4100'}, '', 2, '2014-01-01','2026-12-23')

    def test_collects_both_keywords_and_persists_union_without_changing_other_batch(self):
        class Client:
            def lookup(self, drama): return {'id': drama['id'], 'name': '测试剧'}
            def fetch_page(self, drama, keyword, page, start_date, end_date):
                return {'items': [{'id': '1', 'name': '二创'}, {'id': '2', 'name': '精剪原片'}],
                        'has_next': False, 'total': 2}

        with tempfile.TemporaryDirectory() as folder:
            batch = RecreationBatch.create(folder, [{'id': '4100', 'name': ''}])
            other = RecreationBatch.create(folder, [{'id': '4200', 'name': ''}])
            collect_platform_materials(batch, Client(), '2014-01-01', '2026-11-12')
            self.assertEqual(len(batch.state['sources']), 2)
            self.assertEqual(batch.state['collection_status'], 'complete')
            self.assertEqual(batch.state['dramas'][0]['name'], '测试剧')
            self.assertEqual(other.state['sources'], [])

    def test_download_validates_each_file_and_skips_successful_files_on_retry(self):
        class Client:
            def source_url(self, material_id): return 'https://material.wuread.cn/' + material_id

        with tempfile.TemporaryDirectory() as folder:
            batch = RecreationBatch.create(folder, [{'id': '4100', 'name': '测试剧'}])
            batch.record_page(batch.state['dramas'][0], [{'id': '1', 'name': '二创'}], 1)
            calls = []
            def transfer(url, partial, **kwargs):
                calls.append(url)
                run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i',
                     'testsrc2=size=160x240:rate=15:duration=1', '-c:v', 'libx264',
                     '-f', 'mp4', str(partial)])
            download_platform_materials(batch, Client(), transfer=transfer)
            self.assertEqual(batch.state['sources'][0]['download_status'], 'downloaded')
            download_platform_materials(batch, Client(), transfer=transfer)
            self.assertEqual(len(calls), 1)

    def test_cancelled_download_does_not_start_next_and_preserves_pending_state(self):
        class Client:
            def source_url(self, material_id): return 'https://material.wuread.cn/' + material_id
        with tempfile.TemporaryDirectory() as folder:
            batch = RecreationBatch.create(folder, [{'id': '4100', 'name': '测试剧'}])
            batch.record_page(batch.state['dramas'][0], [{'id': '1', 'name': '二创'},
                             {'id': '2', 'name': '二创'}], 1)
            with patch('src.recreation_platform.download_material', side_effect=RecreationStopped('stop')) as transfer:
                result = download_platform_materials(batch, Client())
                self.assertTrue(result['stopped'])
                self.assertEqual(transfer.call_count, 1)
                self.assertTrue(all(x['download_status'] == 'pending' for x in batch.state['sources']))
