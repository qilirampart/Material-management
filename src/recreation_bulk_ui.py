"""Opt-in UI for the serial, resumable multi-drama run."""
import threading
from datetime import date, datetime
from pathlib import Path

from PySide6.QtCore import QDate, QLockFile, QObject
from PySide6.QtWidgets import (QComboBox, QDateEdit, QDialog, QDialogButtonBox,
    QFormLayout, QHBoxLayout, QLineEdit, QMessageBox, QPlainTextEdit, QVBoxLayout)

from src.edge_cdp import evaluate_edge_page, find_page_ws_url
from src.micro_presets import RECOMMENDED, RECOMMENDED_NAME, preset_references, read_presets
from src.recreation import RecreationStopped, parse_dramas
from src.recreation_bulk import MAX_BULK_DRAMAS, open_bulk_batch, read_bulk, run_bulk, save_bulk
from src.recreation_platform import DownloadQueueBlocked, PlatformMaterialClient
from src.recreation_schedule import make_schedule
from src.recreation_upload import upload_script
from src.ui_design import Background, btn, label


class BulkSetup(QDialog):
    def __init__(self, owner):
        super().__init__(owner)
        self.setWindowTitle('多剧批量处理 · 到待上传')
        self.resize(570, 510)
        self.drama = QPlainTextEdit()
        self.drama.setPlaceholderText(f'每行一个 ID 或 ID-剧名，最多 {MAX_BULK_DRAMAS} 部')
        today = QDate.currentDate()
        self.start_date = QDateEdit(today.addDays(-6))
        self.end_date = QDateEdit(today)
        for field in (self.start_date, self.end_date):
            field.setDisplayFormat('yyyy-MM-dd')
            field.setCalendarPopup(True)
        self.include = QLineEdit(owner.include_name.text())
        self.exclude = QLineEdit(owner.exclude_name.text())
        self.mode = QComboBox()
        self.mode.addItem('改 MD5', 'md5')
        self.mode.addItem('微创新', 'micro')
        self.uploader = QLineEdit(owner.platform.uploader_initials.text())
        self.uploader.setPlaceholderText('例如 QA，用于成品命名')
        self.preset = QComboBox()
        self.preset.addItem(RECOMMENDED_NAME, RECOMMENDED)
        self.preset_error = ''
        try:
            presets = read_presets(owner.preferences_path.parent/'micro-presets.json')
        except (OSError, ValueError):
            presets = {}
            self.preset_error = '自定义微创新方案读取失败；可使用推荐方案或回微创新页检查。'
        for name, options in presets.items():
            self.preset.addItem(name, options)
        self.preset.setEnabled(False)
        self.mode.currentIndexChanged.connect(lambda: self.preset.setEnabled(self.mode.currentData() == 'micro'))
        self.error = label('')
        self.error.setWordWrap(True)
        if self.preset_error:
            self.preset.setToolTip(self.preset_error)
        form = QFormLayout(self)
        form.addRow('剧目 ID', self.drama)
        form.addRow('查询起始日期', self.start_date)
        form.addRow('查询截止日期', self.end_date)
        form.addRow('名称包含', self.include)
        form.addRow('名称排除', self.exclude)
        form.addRow('加工方式', self.mode)
        form.addRow('微创新方案', self.preset)
        form.addRow('上传人缩写', self.uploader)
        note = label('逐剧查询、下载并加工，每条生成 1 版。成品停在待上传，不上传、不送审。')
        note.setWordWrap(True)
        form.addRow(note)
        form.addRow(self.error)
        actions = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        actions.button(QDialogButtonBox.Ok).setText('建立并开始')
        actions.button(QDialogButtonBox.Cancel).setText('取消')
        actions.accepted.connect(self.check)
        actions.rejected.connect(self.reject)
        form.addRow(actions)

    def check(self):
        try:
            dramas = parse_dramas(self.drama.toPlainText())
            if len(dramas) > MAX_BULK_DRAMAS:
                raise ValueError(f'每轮最多处理 {MAX_BULK_DRAMAS} 部剧')
            dates = [field.date().toString('yyyy-MM-dd') for field in (self.start_date, self.end_date)]
            if date.fromisoformat(dates[0]) > date.fromisoformat(dates[1]):
                raise ValueError('查询起始日期不能晚于截止日期')
            mode = self.mode.currentData()
            preset = self.preset.currentData()
            if mode == 'micro' and any(not item['exists'] for item in preset_references(preset)):
                raise ValueError('微创新方案引用的文件已移动，请在微创新页更新方案后再试')
            task = make_schedule(dramas[0]['id'], '00:00', self.exclude.text(), mode,
                self.uploader.text(), 1, preset, datetime.now(), include=self.include.text())
            self.values = dramas, dates, task
        except ValueError as exc:
            self.error.setText(str(exc))
            return
        self.accept()


class BulkController(QObject):
    def __init__(self, owner, layout):
        super().__init__(owner)
        self.owner = owner
        self.path = owner.preferences_path.parent/'recreation-bulk.json'
        self.lock = QLockFile(str(self.path.with_suffix('.lock')))
        self.lock.setStaleLockTime(0)
        self.working = False
        self.worker = self.dialog = None
        self.stop = threading.Event()
        self.status = ''
        self.button = btn('多剧批量处理…', self.open)
        layout.addWidget(self.button)

    def tell(self, message):
        self.status = message
        self.owner.message.setText(message)
        if self.dialog:
            self.detail.setText(message)

    def open(self):
        if self.dialog:
            self.dialog.show()
            self.dialog.raise_()
            return
        dialog = QDialog(self.owner)
        self.dialog = dialog
        dialog.setWindowTitle('多剧批量处理')
        dialog.resize(690, 410)
        layout = QVBoxLayout(dialog)
        layout.addWidget(label('按剧处理 · 成品进入待上传', 'section'))
        self.detail = label(self.status)
        self.detail.setWordWrap(True)
        layout.addWidget(self.detail)
        self.rows = QPlainTextEdit()
        self.rows.setReadOnly(True)
        layout.addWidget(self.rows)
        actions = QHBoxLayout()
        self.new_button = btn('新建批量处理…', self.create)
        self.resume_button = btn('继续未完成／重试', self.start, True)
        self.pause_button = btn('暂停', lambda: self.pause())
        for button in (self.new_button, self.resume_button, self.pause_button):
            actions.addWidget(button)
        actions.addStretch()
        actions.addWidget(btn('关闭', dialog.reject))
        layout.addLayout(actions)
        dialog.finished.connect(self.close_dialog)
        self.refresh()
        dialog.show()

    def close_dialog(self):
        if self.dialog:
            self.dialog.deleteLater()
            self.dialog = None

    def refresh(self):
        if not self.dialog:
            return
        try:
            plan = read_bulk(self.path)
            entries = plan['jobs'] if plan else []
            state = {'done': '已完成', 'pending': '待处理', 'failed': '待重试'}
            self.rows.setPlainText('\n'.join(
                f"{x['name'] or x['id']}（{x['id']}）｜{state[x['state']]}　{x.get('detail', '')}"
                for x in entries) or '尚无批量任务。点击“新建批量处理”开始。')
        except (OSError, ValueError) as exc:
            self.rows.setPlainText(str(exc))
            entries = []
        self.new_button.setEnabled(not self.working)
        self.resume_button.setEnabled(not self.working and any(x['state'] != 'done' for x in entries))
        self.pause_button.setEnabled(self.working and not self.stop.is_set())

    def create(self):
        if self.owner.work_in_progress():
            self.tell('请先完成或暂停当前任务，再新建批量处理。')
            return
        try:
            old = read_bulk(self.path)
        except (OSError, ValueError) as exc:
            self.tell(str(exc))
            return
        if old and any(x['state'] != 'done' for x in old['jobs']):
            if QMessageBox.question(self.dialog, '替换本轮计划？',
                    '仅替换继续处理的计划，不删除旧批次、下载文件或成品。确认新建？',
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
        setup = BulkSetup(self.owner)
        if setup.exec() != QDialog.Accepted:
            return
        if self.owner.work_in_progress():
            self.tell('已有任务正在使用批量处理，请稍后再试。')
            return
        try:
            if not self.take_lock():
                self.tell('批量任务正在另一窗口运行。')
                return
            if read_bulk(self.path) != old:
                self.tell('批量计划已在另一窗口更新，请刷新后再试。')
                self.refresh()
                return
            dramas, dates, task = setup.values
            batches = self.owner.workspace.create(setup.drama.toPlainText(),
                exclude_name=task['exclude'], include_name=task['include'], remember=False)
            jobs = [dict(id=drama['id'], name=drama['name'], folder=str(batch.folder.resolve()), state='pending')
                    for drama, batch in zip(dramas, batches)]
            save_bulk(self.path, dict(schema=1, root=str(batches[0].folder.parent.resolve()),
                                     dates=dates, task=task, jobs=jobs))
        except (OSError, ValueError) as exc:
            self.tell(str(exc))
            return
        finally:
            self.lock.unlock()
        self.owner.refresh_batch_list()
        self.refresh()
        self.start()

    def take_lock(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return self.lock.tryLock(0)

    def start(self):
        owner = self.owner
        if owner.work_in_progress() or owner.upload_groups or owner.upload_needs_review:
            self.tell('请先处理当前任务或结束现有上传队列。')
            return
        browser = owner.platform.browser
        target = browser.page().devToolsId() if browser is not None else ''
        if not target:
            self.tell('请先在「登录点众智投」完成登录，再点继续。批次计划已保留。')
            return
        try:
            if not self.take_lock():
                self.tell('批量任务正在另一窗口运行。')
                return
            plan = read_bulk(self.path)
            if not plan or all(job['state'] == 'done' for job in plan['jobs']):
                self.lock.unlock()
                self.refresh()
                return
        except (OSError, ValueError) as exc:
            self.lock.unlock()
            self.tell(str(exc))
            return
        port = owner.platform.internal_browser_debug_port
        url = owner.platform.config.get('platform_url') or owner.platform.address.text()
        prefetch = owner.platform.config.get('recreation_prefetch') is True
        history = owner.schedule.history
        folders = {Path(folder).resolve() for folder in owner.workspace.folders}
        self.stop.clear()
        self.working = True

        def load_batch(job):
            if Path(job['folder']).resolve() not in folders:
                raise ValueError('批次已移出工作区；原有文件未删除。')
            return open_bulk_batch(job)

        def work():
            try:
                ws = find_page_ws_url(url, port, target_id=target)
                form = evaluate_edge_page(ws, upload_script()) or {}
                if form.get('no_form') is not True:
                    raise DownloadQueueBlocked('请先处理并关闭智投上传表单，再继续；不会改动当前表单。')
                client = PlatformMaterialClient(ws, should_stop=self.stop.is_set, prefetch_next=prefetch)
                client.ensure_ready()
                return run_bulk(plan, client, history, load_batch,
                    lambda data: save_bulk(self.path, data), self.stop.is_set, progress=worker.progress.emit)
            except DownloadQueueBlocked as exc:
                return {'paused': True, 'message': str(exc)}
            except RecreationStopped:
                return {'paused': True, 'message': '已暂停；已完成的素材和成品保留。'}

        worker = self.worker = Background(work, self)
        worker.progress.connect(self.progress)
        worker.result.connect(self.result)
        worker.failed.connect(lambda message: self.result({'paused': True, 'message': message}))
        worker.finished.connect(self.finish)
        self.tell('正在检查智投登录和上传表单…')
        self.refresh()
        worker.start()

    def pause(self):
        if self.working:
            self.stop.set()
            self.tell('正在暂停；请等待本次读写结束。')
            self.refresh()

    def progress(self, event):
        phase = event['phase']
        if phase == 'job_result':
            self.refresh()
        elif not self.stop.is_set():
            if phase in ('job_start', 'lookup', 'page'):
                action = '查询素材'
            elif phase in ('resolving', 'downloading', 'validating', 'downloaded', 'failed', 'excluded'):
                action = f"下载 {event.get('index', 0)}/{event.get('total', 0)}"
            else:
                action = '加工素材'
            self.tell(f"{event['bulk_index']}/{event['bulk_total']} · {event['bulk_drama']} · {action}")

    def result(self, result):
        self.tell(result['message'])
        if not self.stop.is_set():
            self.owner.task_notice(1, '批量处理待继续' if result['paused'] else '批量处理本轮结束',
                                   result['message'], attention=result['paused'] or result.get('attention', False))

    def finish(self):
        self.working = False
        self.lock.unlock()
        self.owner.refresh_batch_list()
        self.owner.refresh_outputs()
        self.refresh()
        self.owner.task_finished.emit()
