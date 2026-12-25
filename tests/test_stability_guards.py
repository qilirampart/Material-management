import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtWidgets import QApplication
from src.recreation import RecreationBatch
from src.recreation_platform import (DownloadQueueBlocked, PlatformMaterialClient,
                                      PlatformDisconnected, collect_platform_materials)
from src.ui_design import SettingsPage
from src.vision import load_profile


class StabilityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_reconnect_only_reads_and_redacts_connection_errors(self):
        client = PlatformMaterialClient('test')
        client._wait = Mock()
        drama = {'id': '4100'}
        client._request_once = Mock(side_effect=[ConnectionResetError(), PlatformDisconnected('HTTP 503'), drama])
        self.assertEqual(client.lookup(drama), drama)
        client._request_once = Mock(side_effect=ConnectionResetError('secret-url'))
        with self.assertRaisesRegex(DownloadQueueBlocked, '智投连接中断.*4100.*第 2 页') as caught:
            client.fetch_page(drama, '', 2, '2026-01-01', '2026-12-25')
        self.assertNotIn('secret-url', str(caught.exception))
        self.assertEqual(client._request_once.call_count, 3)
        with self.assertRaises(DownloadQueueBlocked):
            client.source_url('123')
        self.assertEqual(client._request_once.call_count, 4)

    @unittest.skipUnless(os.name == 'nt', 'Windows file sharing')
    def test_native_lock_released_during_retry(self):
        batch = RecreationBatch.create(self.root, [{'id':'4100','name':'A'}])
        with (batch.folder/'recreation.json').open('rb') as held:
            release = threading.Timer(0.09, held.close)
            release.start()
            try:
                batch.record_page(batch.state['dramas'][0], [{'id':'1','name':'A'}], 1)
            finally:
                release.join()
        self.assertEqual(len(RecreationBatch.load(batch.folder).state['sources']), 1)

    def test_interrupted_replace_recovers_only_same_query_and_never_imports_paths(self):
        for variant in ('valid', 'stale', 'path', 'partial'):
            with self.subTest(variant=variant):
                batch = RecreationBatch.create(self.root, [{'id':'4100','name':'A'}], include_name='')
                client = Mock()
                client.lookup.return_value = {'name':'A'}
                path = batch.folder/'recreation.json'
                pending = path.with_suffix('.json.tmp')
                replace = Path.replace
                def fail_page(source, target):
                    if batch.state['sources']:
                        raise PermissionError('locked')
                    return replace(source, target)
                client.fetch_page.return_value = dict(items=[dict(id='23',name='A')], total=1, has_next=False)
                with patch.object(Path, 'replace', fail_page), self.assertRaises(PermissionError):
                    collect_platform_materials(batch, client, '2026-01-01', '2026-12-25')
                self.assertEqual(RecreationBatch.load(batch.folder, recover_interrupted=False).state['sources'], [])
                data = json.loads(pending.read_text(encoding='utf8'))
                if variant == 'stale':
                    data['query_run'] = 'other'
                if variant == 'path':
                    data['sources'][0]['path'] = 'external.mp4'
                pending.write_text('{' if variant == 'partial' else json.dumps(data), encoding='utf8')
                reopened = RecreationBatch.load(batch.folder)
                self.assertEqual(reopened.state['collection_status'], 'paused')
                self.assertEqual(len(reopened.state['sources']), int(variant == 'valid'))
                collect_platform_materials(reopened, client, '2026-01-01', '2026-12-25')
                self.assertEqual(len(reopened.state['sources']), 1)

    def test_model_save_isolated_and_backup_can_be_restored(self):
        self.app = QApplication.instance() or QApplication([])
        path = self.root/'model_profiles.json'
        config = dict(output_root=str(self.root), model_config_path=str(path), model_profile_id='p')
        path.write_text('{', encoding='utf8')
        with patch('src.ui_design.APP_RUNTIME_ROOT', self.root):
            page = SettingsPage(config)
            page.save_dialog(page.dialogs['updates'])
            self.assertFalse(page.save(save_models=True))
            self.assertEqual(path.read_text(encoding='utf8'), '{')
            profile = dict(id='p', model='original', api_base='test', api_key='placeholder')
            path.write_text(json.dumps({'llm': {'profiles':[profile]}}), encoding='utf8')
            page.save_dialog(page.dialogs['storage'])
            self.assertEqual(load_profile(config)['model'], 'original')
            page = SettingsPage(config)
            page.model_fields['model'].setText('new')
            page.save_dialog(page.dialogs['model'])
            self.assertEqual(load_profile(config)['model'], 'new')
            page.restore_profiles()
            self.assertEqual(load_profile(config)['model'], 'new')
            page.save_dialog(page.dialogs['model'])
            self.assertEqual(load_profile(config)['model'], 'original')
