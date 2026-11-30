import os
import time
import unittest
from datetime import datetime
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.media import run
from src.recreation import RecreationBatch
from src.recreation_bulk import open_bulk_batch, read_bulk, run_bulk, save_bulk
from src.recreation_platform import DownloadQueueBlocked
from src.recreation_schedule import DownloadHistory, make_schedule

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from src.recreation_workflow import RecreationWorkflowPage


class BulkRecreationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def plan(self):
        return {'dates': ['2026-11-01', '2026-11-29'], 'task': {'mode': 'md5'},
                'jobs': [{'id': str(i), 'name': str(i), 'folder': str(i), 'state': 'pending'}
                         for i in range(1, 4)]}

    def test_local_failure_does_not_block_later_drama_and_retry_skips_completed_drama(self):
        plan, save = self.plan(), Mock()
        batch = Mock()
        batch.state = {'dramas': [{'name': '已识别剧名'}]}
        with patch('src.recreation_bulk.run_schedule', side_effect=[
            {'done': True, 'selected': 2, 'retry_ids': ['failed'], 'message': '1 条待重试'},
            {'done': True, 'selected': 2, 'message': '成功'},
            {'done': False, 'attention': True, 'message': '加工失败'},
        ]) as stage:
            result = run_bulk(plan, object(), object(), lambda job: batch, save, lambda: False)
        self.assertFalse(result['paused'])
        self.assertEqual([job['state'] for job in plan['jobs']], ['failed', 'done', 'failed'])
        self.assertEqual(stage.call_count, 3)
        self.assertTrue(stage.call_args.kwargs['include_previously_downloaded'])
        with patch('src.recreation_bulk.run_schedule', return_value={'done': True, 'message': '恢复成功'}) as stage:
            run_bulk(plan, object(), object(), lambda job: batch, save, lambda: False)
        self.assertEqual([call.args[0]['drama'] for call in stage.call_args_list], ['1', '3'])

    def test_connection_block_keeps_current_and_following_drama_pending(self):
        plan = self.plan()
        with patch('src.recreation_bulk.run_schedule', side_effect=DownloadQueueBlocked('请重新登录')) as stage:
            result = run_bulk(plan, object(), object(), lambda job: Mock(), Mock(), lambda: False)
        self.assertTrue(result['paused'])
        self.assertIn('请重新登录', result['message'])
        self.assertEqual([job['state'] for job in plan['jobs']], ['pending'] * 3)
        stage.assert_called_once()

    def test_real_media_retry_reloads_plan_without_refetching_or_reprocessing_successes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            fixture = root/'source.mp4'
            run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i',
                 'testsrc2=size=160x240:rate=15:duration=1', '-c:v', 'libx264', str(fixture)])
            dramas = [{'id': '4100', 'name': 'Drama A'}, {'id': '4200', 'name': 'Drama B'}]
            batches = [RecreationBatch.create(root, [drama]) for drama in dramas]
            plan = {'schema': 1, 'root': str(batches[0].folder.parent),
                    'task': make_schedule('4100', '00:00', '小方块', 'md5', 'QA', 1, None,
                                          datetime(2026, 11, 29), include='二创'),
                    'dates': ['2026-11-01', '2026-11-29'],
                    'jobs': [{**drama, 'folder': str(batch.folder), 'state': 'pending'}
                             for drama, batch in zip(dramas, batches)]}
            path = root/'bulk.json'
            def persist(data):
                save_bulk(path, data)
            persist(plan)
            history = DownloadHistory(root)
            history.note('4100', '41001')  # a new explicitly requested run is independent of history
            queries, downloads, fail = [], [], {'41002'}
            def query(drama, keyword, page, *dates, **kwargs):
                queries.append((drama['id'], keyword, page))
                ids = (1, 2) if drama['id'] == '4100' else (1,)
                return {'total':len(ids), 'has_next': False,
                        'items': [{'id': drama['id']+str(i), 'name': '二创'} for i in ids]}
            def transfer(identity, target, **kwargs):
                downloads.append(identity)
                if identity in fail:
                    raise ValueError('素材暂不可用')
                copyfile(fixture, target)
            client = SimpleNamespace(lookup=lambda drama: drama, fetch_page=query, source_url=lambda identity: identity)
            with patch('src.recreation_platform.download_material', side_effect=transfer):
                run_bulk(plan, client, history, open_bulk_batch, persist, lambda: False)
                self.assertEqual([j['state'] for j in read_bulk(path)['jobs']], ['failed', 'done'])
                before = [RecreationBatch.load(batch.folder).state['outputs'][0]['path'] for batch in batches]
                fail.clear()
                result = run_bulk(read_bulk(path), client, history, open_bulk_batch, persist, lambda: False)
            self.assertFalse(result['attention'])
            self.assertEqual(downloads, ['41001', '41002', '42001', '41002'])
            self.assertEqual(len(queries), 2)
            after = [RecreationBatch.load(batch.folder).state for batch in batches]
            self.assertEqual([len(state['outputs']) for state in after], [2, 1])
            self.assertEqual([state['outputs'][0]['path'] for state in after], before)
            self.assertTrue(all(not state.get('uploads') for state in after))
            view = RecreationWorkflowPage({'output_root': str(root),
                    'recreation_preferences_path': str(root/'workspace.json')}, restore=False)
            try:
                for batch in batches:
                    view.workspace.register(batch, remember=False)
                view.refresh_outputs()
                self.assertEqual(len(view.catalog), 3)
                self.assertCountEqual([item['drama'] for item in view.catalog], ['Drama A', 'Drama A', 'Drama B'])
                self.assertTrue(all(item['upload_state'] == 'ready' for item in view.catalog))
            finally:
                view.close()


class BulkRecreationUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_create_preserves_manual_batch_then_does_not_touch_open_upload_form(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            page = RecreationWorkflowPage({'output_root': directory,
                    'recreation_preferences_path': str(root/'prefs.json')}, restore=False)
            manual = page.workspace.create('4000-手动批次')[0]
            page.batch = manual
            bulk = page.bulk
            bulk.button.click()
            def enter():
                setup = self.app.activeModalWidget()
                setup.drama.setPlainText('4100-剧 A\n4200-剧 B')
                setup.uploader.setText('QA')
                setup.check()
            QTimer.singleShot(0, enter)
            bulk.new_button.click()
            plan = read_bulk(bulk.path)
            self.assertEqual([job['id'] for job in plan['jobs']], ['4100', '4200'])
            self.assertIs(page.batch, manual)
            self.assertEqual(page.workspace.last_batch, str(manual.folder))
            self.assertIn('完成登录', bulk.status)
            page.platform.browser = Mock()
            page.platform.browser.page.return_value.devToolsId.return_value = 'example'
            with patch('src.recreation_bulk_ui.find_page_ws_url', return_value='ws://test'), \
                 patch('src.recreation_bulk_ui.evaluate_edge_page', return_value={'unsaved': True}), \
                 patch('src.recreation_bulk_ui.PlatformMaterialClient') as client:
                bulk.resume_button.click()
                deadline = time.monotonic()+4
                while bulk.working and time.monotonic()<deadline:
                    self.app.processEvents()
                    time.sleep(.015)
                self.assertFalse(bulk.working)
                client.assert_not_called()
            self.assertIn('关闭智投上传表单', bulk.status)
            self.assertEqual(read_bulk(bulk.path), plan)
            bulk.dialog.reject()
            page.platform.browser = None
            page.close()
