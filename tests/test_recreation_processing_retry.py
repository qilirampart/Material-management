import errno
import os
import tempfile
import time
import unittest
from pathlib import Path
from shutil import copyfile
from threading import Barrier, Event
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QMessageBox
from src.media import run
from src.recreation import RecreationBatch
from src.recreation_workflow import RecreationWorkflowPage


class ProcessingRetryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def fixture(self, root):
        page = RecreationWorkflowPage({'output_root': str(root),
            'recreation_preferences_path': str(root/'prefs.json')}, restore=False)
        batch = page.workspace.create('4100-测试剧')[0]
        good = root/'first.mp4'
        run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i',
             'testsrc2=size=160x240:rate=15:duration=1', '-c:v', 'libx264', str(good)])
        bad, third = root/'second.mp4', root/'third.mp4'
        bad.write_bytes(b'bad input')
        copyfile(good, third)
        batch.add_local_sources([str(good), str(bad), str(third)], batch.state['dramas'][0])
        page.workspace.add_inputs('md5', batch.folder, [i['video_id'] for i in batch.state['sources']])
        page.md5.uploader.setText('TEST')
        page.md5.refresh()
        page.set_checked(page.md5.table, 'all')
        return page, batch, good, bad

    @staticmethod
    def aliased_root(folder):
        alias = Path(folder)/'alias'
        alias.mkdir()
        return alias/'..'

    def wait(self, panel, timeout=10):
        until = time.monotonic()+timeout
        while panel.busy and time.monotonic()<until:
            self.app.processEvents()
            time.sleep(.01)
        self.assertFalse(panel.busy)

    def test_failed_middle_item_is_the_only_input_retried(self):
        with tempfile.TemporaryDirectory() as folder:
            page, batch, good, bad = self.fixture(self.aliased_root(folder))
            panel = page.md5
            panel.start()
            self.wait(panel)
            self.assertEqual(len(RecreationBatch.load(batch.folder).state['outputs']), 2)
            self.assertEqual([(x['name'], x['stage'], x['version']) for x in panel.failures],
                             [(bad.name, '读取原片', 1)])
            self.assertTrue(panel.failure_button.isEnabled())
            self.assertTrue(panel.retry_button.isEnabled())
            self.assertIn('1 版失败', panel.table.item(1, 3).text())
            self.assertIn('MP4 文件不完整', panel.table.item(1, 3).toolTip())
            copyfile(good, bad)
            panel.count.setValue(3)  # retry uses the original options, not the edited count
            panel.retry_button.click()
            self.wait(panel)
            outputs = RecreationBatch.load(batch.folder).state['outputs']
            self.assertEqual(len(outputs), 3)
            self.assertEqual([x['version'] for x in outputs if Path(x['source_path']).resolve() == bad.resolve()], [1])
            self.assertEqual(panel.failures, [])
            self.assertFalse(panel.retry_button.isEnabled())
            page.close()

    def test_only_opted_in_manual_upload_allows_other_drama_md5_and_keeps_records_separate(self):
        from src.recreation_processing import generate_variants
        from src.recreation_upload import record_upload
        with tempfile.TemporaryDirectory() as folder:
            page, batch, good, bad = self.fixture(Path(folder))
            copyfile(good, bad)
            uploading = page.workspace.create('4200-正在上传')[0]
            group = {'number': 1, 'folder':str(uploading.folder), 'drama_id':'4200',
                     'drama':'正在上传', 'outputs':[{'path':str(good)}], 'auto_submit':False}
            record_upload(group, 'acceptance', 'review', names=['upload-frozen.mp4'])
            page.upload_groups = [group]
            page.current_upload = group
            page.upload_attempt = 'acceptance'
            page.upload_task = Mock()
            page.upload_busy = True
            page.upload_transfer_active = True
            page.speed_config['md5_lanes'] = 2
            self.assertTrue(page.md5_start_blocked())
            page.speed_config['md5_upload_overlap'] = True
            group['auto_submit'] = True
            self.assertTrue(page.md5_start_blocked())
            group['auto_submit'] = False
            page.upload_transfer_active = False
            self.assertTrue(page.md5_start_blocked())
            page.upload_transfer_active = True
            same_drama = {**page.md5.items[0], 'drama_id':'4200'}
            self.assertTrue(page.md5_upload_overlap_conflict([same_drama]))
            same_folder = {**page.md5.items[0], 'batch_folder':str(uploading.folder)}
            self.assertTrue(page.md5_upload_overlap_conflict([same_folder]))
            with patch('src.recreation_processing.resource_issue', return_value='当前可用内存不足'):
                page.md5.start()
                self.assertFalse(page.md5.busy)
                self.assertIn('内存不足', page.md5.status.text())
                self.assertTrue(page.upload_busy)
            with patch('src.recreation_processing.resource_issue', return_value=''), \
                 patch('src.recreation_processing.generate_variants', wraps=generate_variants) as generate:
                page.md5.start()
                self.assertTrue(page.md5.busy)
                self.assertTrue(page.upload_busy)
                page.upload_task.isRunning.return_value = False
                page.upload_completed({'uploaded':1,'stopped':False})
                self.wait(page.md5)
                generate.assert_called_once()
            self.assertEqual(len(RecreationBatch.load(batch.folder).state['outputs']),3)
            entry = RecreationBatch.load(uploading.folder).state['uploads'][0]
            self.assertEqual(entry['status'],'uploaded')
            self.assertEqual(entry['platform_names'],{str(good):'upload-frozen.mp4'})
            self.assertFalse(entry['submitted'])
            page.close()

    def test_manual_transfer_progress_opens_and_closes_overlap_window(self):
        with tempfile.TemporaryDirectory() as folder:
            page, _, source, _ = self.fixture(Path(folder))
            batch = page.workspace.create('4200-上传测试')[0]
            group = {'number':1, 'folder':str(batch.folder), 'drama_id':'4200', 'drama':'上传测试',
                     'outputs':[{'path':str(source)}], 'auto_submit':False}
            page.speed_config['md5_upload_overlap'] = True
            page.upload_groups = [group]
            page.current_upload = group
            page.upload_busy = page.auto_upload_pending = True
            page.upload_ws = 'ws://fixture'
            page.platform.upload_batches = [{'items':[{'original_path':str(source), 'upload_name':'sample.mp4'}]}]
            release = Event()
            def transfer(*args, progress, **kwargs):
                progress({'running':True, 'uploaded':0, 'failed':0})
                if not release.wait(8):
                    raise TimeoutError
                return {'stopped':False, 'uploaded':1, 'failed':0}
            def wait_for(predicate):
                deadline = time.monotonic()+4
                while not predicate() and time.monotonic()<deadline:
                    self.app.processEvents()
                    time.sleep(.01)
                self.assertTrue(predicate())
            try:
                self.assertTrue(page.md5_start_blocked())
                with patch('src.recreation_workflow.upload_files', side_effect=transfer):
                    page.files_for_upload_ready({})
                    try:
                        wait_for(page.only_manual_upload_active)
                    finally:
                        release.set()
                        wait_for(lambda: not page.upload_busy and not page.upload_task.isRunning())
                self.assertFalse(page.upload_transfer_active)
                self.assertEqual(RecreationBatch.load(batch.folder).state['uploads'][0]['status'], 'uploaded')
            finally:
                release.set()
                page.close()

    def test_outputs_with_record_save_failure_are_not_retried(self):
        with tempfile.TemporaryDirectory() as folder:
            page, batch, good, bad = self.fixture(self.aliased_root(folder))
            panel = page.md5
            for row in range(panel.table.rowCount()):
                panel.table.item(row, 0).setCheckState(
                    Qt.Checked if Path(panel.items[row]['path']).resolve() == good.resolve() else Qt.Unchecked)
            with patch.object(RecreationBatch, 'add_outputs', side_effect=OSError('write failed')):
                panel.start()
                self.wait(panel)
            self.assertEqual(len(panel.failures), 1)
            self.assertEqual(panel.failures[0]['stage'], '保存批次')
            self.assertIn('找回加工成品', panel.failures[0]['error'])
            self.assertTrue(Path(panel.failures[0]['manifest']).is_file())
            self.assertEqual(len(list((batch.folder/'加工成品').rglob('*.mp4'))), 1)
            self.assertTrue(panel.failure_button.isEnabled())
            self.assertFalse(panel.retry_button.isEnabled())
            page.close()

    def test_manifest_interruption_ingests_verified_products_and_retries_only_pending(self):
        from src.batch import save_json
        with tempfile.TemporaryDirectory() as folder:
            page, batch, good, bad = self.fixture(self.aliased_root(folder))
            copyfile(good, bad)
            panel = page.md5
            err = PermissionError(errno.EACCES, 'Sharing violation')
            err.winerror = 32
            def save(path, payload):
                if len(payload['outputs']) == 2:
                    raise err
                save_json(path, payload)
            with patch('src.material_variants.save_json', side_effect=save):
                panel.start()
                self.wait(panel, timeout=45)
            self.assertIn('已入库 2 个', panel.status.text())
            self.assertIn('WinError 32', panel.last_stop_reason)
            self.assertIn('manifest.json', panel.last_stop_reason)
            self.assertEqual([(x['name'], x['stage']) for x in panel.failures], [('third.mp4','尚未处理')])
            self.assertTrue(panel.retry_button.isEnabled())
            self.assertEqual(len(RecreationBatch.load(batch.folder).state['outputs']), 2)
            panel.retry_button.click()
            self.wait(panel, timeout=45)
            self.assertEqual(len(RecreationBatch.load(batch.folder).state['outputs']), 3)
            self.assertFalse(panel.failures)
            page.close()

    def test_parallel_work_preserves_finished_output_and_exposes_unstarted_items_on_write_failure(self):
        from src.material_variants import VariantOptions
        with tempfile.TemporaryDirectory() as folder:
            page, batch, _, _ = self.fixture(self.aliased_root(folder))
            sources = batch.state['sources']
            orphan = {'path': 'verified.mp4', 'source_video_id': sources[0]['video_id'], 'version': 1}
            interrupted = {'outputs': [orphan], 'failed': [], 'stopped': True, 'write_interrupted': True,
                           'stop_reason': 'WinError 32', 'manifest_unrecorded': ['verified.mp4']}
            with patch('src.recreation_processing.generate_variants', return_value=interrupted) as generate, \
                    patch('src.recreation_processing.resource_issue', return_value='资源不足'):
                result = page.md5.parallel_folder(sources, batch.folder/'加工成品', VariantOptions(mode='md5'),
                                                {}, {}, Event(), None, {}, lambda _: None)
            generate.assert_called_once()
            self.assertEqual(result['outputs'], [orphan])
            self.assertEqual(result['manifest_unrecorded'], ['verified.mp4'])
            self.assertEqual([x['video_id'] for x in result['failed']], [s['video_id'] for s in sources[1:]])
            self.assertTrue(all(x['retryable'] for x in result['failed']))
            page.close()

    def test_dual_run_processes_two_sources_concurrently_and_persists_both(self):
        from src.recreation_processing import generate_variants
        with tempfile.TemporaryDirectory() as folder:
            page, batch, good, bad = self.fixture(self.aliased_root(folder))
            panel = page.md5
            page.speed_config['md5_lanes'] = 2
            for row, item in enumerate(panel.items):
                if Path(item['path']).resolve() == bad.resolve():
                    panel.table.item(row, 0).setCheckState(Qt.Unchecked)
            barrier = Barrier(2, timeout=5)

            def generate(sources, *args, **kwargs):
                self.assertEqual(len(sources), 1)
                barrier.wait()
                return generate_variants(sources, *args, **kwargs)

            with patch('src.recreation_processing.resource_issue', return_value=''), \
                 patch('src.recreation_processing.generate_variants', side_effect=generate) as calls, \
                 patch('src.recreation_processing.QMessageBox') as warning, \
                 patch.object(page, 'task_notice') as notice:
                panel.start()
                self.wait(panel)
                warning.assert_not_called()
                notice.assert_called_once()
                self.assertEqual(calls.call_count, 2)
            outputs = RecreationBatch.load(batch.folder).state['outputs']
            self.assertEqual(len(outputs), 2)
            self.assertTrue(all(Path(item['path']).is_file() for item in outputs))
            self.assertFalse(panel.failures)
            page.close()

    def test_active_download_warning_offers_single_default_and_explicit_dual(self):
        from src.recreation_processing import generate_variants
        for use_dual in (False, True):
            with self.subTest(use_dual=use_dual), tempfile.TemporaryDirectory() as folder:
                page, batch, good, bad = self.fixture(self.aliased_root(folder))
                copyfile(good, bad)
                page.speed_config.update(md5_lanes=2, md5_overlap=True)
                page.legacy_download_active.set()
                panel = page.md5
                choices = []

                def choose():
                    dialog = self.app.activeModalWidget()
                    if not isinstance(dialog, QMessageBox):
                        return
                    default = dialog.defaultButton()
                    choices.append(default.text())
                    button = next((b for b in dialog.buttons() if '2 路' in b.text()), default)
                    (button if use_dual else default).click()

                with patch('src.recreation_processing.resource_issue', return_value=''), \
                     patch('src.recreation_processing.generate_variants', wraps=generate_variants) as calls:
                    QTimer.singleShot(0, choose)
                    panel.start()
                    self.wait(panel)
                    self.assertEqual(calls.call_count, 3 if use_dual else 1)
                self.assertEqual(choices, ['本轮用 1 路'])
                self.assertEqual(len(RecreationBatch.load(batch.folder).state['outputs']), 3)
                page.close()

    def test_hard_resource_limit_refuses_dual_and_coexistence(self):
        with tempfile.TemporaryDirectory() as folder:
            page, _, _, _ = self.fixture(self.aliased_root(folder))
            page.speed_config.update(md5_lanes=2, md5_overlap=True)
            page.legacy_download_active.set()
            with patch('src.recreation_processing.resource_issue', return_value='内存不足'), \
                 patch('src.recreation_processing.QMessageBox.warning') as warning:
                page.md5.start()
                warning.assert_called_once()
                self.assertIn('内存不足', warning.call_args.args[2])
                self.assertFalse(page.md5.busy)
            page.close()
