"""Independent recreation workspace; shares browser login, not task state."""
import json
import threading
from pathlib import Path

from PySide6.QtCore import Qt, QDate, Signal
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QTabWidget, QPlainTextEdit, QComboBox,
    QTableWidget, QTableWidgetItem, QAbstractItemView, QHeaderView,
    QFileDialog, QInputDialog, QDateEdit, QProgressBar, QMessageBox,QLineEdit,
)
from src.batch import save_json
from src.material_variants import processing_io_detail
from src.desktop_widgets import PlatformPage, button, title, local_open
from src.paths import APP_RUNTIME_ROOT
from src.recreation import RecreationBatch, RecreationStopped, parse_dramas
from src.material_name_filter import DEFAULT_INCLUDE_NAME, NameFilter, normalize_name_terms
from src.task_input import local_files_to_rows
from src.ui_design import card, label, Background
from src.variant_dialog import VariantDialog
from src.edge_cdp import find_page_ws_url
from src.recreation_platform import (
    PlatformMaterialClient, RecreationPlatformError, collect_platform_materials, download_platform_materials,
)


class RecreationPage(QWidget):
    task_finished = Signal()
    def __init__(self, config, *, restore=True):
        super().__init__()
        self.output_root = Path(config['output_root'])
        self.preferences_path = Path(config.get('recreation_preferences_path',
                                                APP_RUNTIME_ROOT / 'recreation-workspace.json'))
        self.batch = None
        self.variant_dialog = None
        self.collection_task = None
        self.collection_busy = False
        self.collection_stop = threading.Event()
        self.selection_labels = {}
        outer = QVBoxLayout(self)
        outer.addWidget(title('素材再创作'))
        self.summary = label('独立批次 · 共用智投登录')
        outer.addWidget(self.summary)
        self.tabs = QTabWidget()
        outer.addWidget(self.tabs, 1)
        collect = QWidget()
        box = QVBoxLayout(collect)
        intro, form = card('选择剧目')
        self.input_card = intro
        self.drama_input = QPlainTextEdit()
        self.drama_input.setPlaceholderText('每行填写剧目 ID 或 ID-剧名\n41000329324-垃圾桶里捡到爹')
        self.drama_input.setMaximumHeight(100)
        form.addWidget(self.drama_input)
        actions = QHBoxLayout()
        actions.addWidget(button('创建批次', self.create_batch, True))
        actions.addWidget(button('历史批次', self.open_batch))
        actions.addWidget(button('打开智投登录', self.open_login))
        actions.addStretch()
        form.addLayout(actions)
        box.addWidget(intro)
        dates = QHBoxLayout()
        dates.addWidget(label('上传日期'))
        self.date_start = QDateEdit(QDate.currentDate().addDays(-364))
        self.date_end = QDateEdit(QDate.currentDate())
        for edit in (self.date_start, self.date_end):
            edit.setCalendarPopup(True)
            edit.setToolTip("默认最近 365 天；更长范围会从近到远分段查询并去重")
            edit.setDisplayFormat('yyyy-MM-dd')
            edit.setMinimumWidth(145)
            dates.addWidget(edit)
        dates.addStretch()
        box.addLayout(dates)
        exclusions=QHBoxLayout()
        exclusions.addWidget(label('名称包含'))
        self.include_name=QLineEdit(DEFAULT_INCLUDE_NAME)
        self.include_name.setMaxLength(160)
        self.include_name.setPlaceholderText('留空查全部')
        self.include_name.setToolTip('逗号或分号分隔；命中任意一个即可')
        exclusions.addWidget(self.include_name,1)
        exclusions.addWidget(label('名称排除'))
        self.exclude_name=QLineEdit('小方块');self.exclude_name.setMaxLength(160)
        self.exclude_name.setPlaceholderText('留空不排除')
        self.exclude_name.setToolTip('逗号或分号分隔；命中任意一个即排除')
        exclusions.addWidget(self.exclude_name,1)
        self.exclude_apply=button('应用',self.apply_name_exclusion);exclusions.addWidget(self.exclude_apply)
        box.addLayout(exclusions)
        self.exclusion_hint=label('多个关键词用逗号或分号分隔；排除优先。');box.addWidget(self.exclusion_hint)
        row = QHBoxLayout()
        self.drama_selector = QComboBox()
        row.addWidget(self.drama_selector, 1)
        self.query_button = button('查询本批次素材', self.query_materials, True)
        self.query_button.setToolTip('按名称筛选条件查询本批次所有剧目')
        row.addWidget(self.query_button)
        self.import_button = button('导入已有素材', self.import_sources)
        row.addWidget(self.import_button)
        box.addLayout(row)
        self.collection_status = label('默认覆盖历史上传日期')
        box.addWidget(self.collection_status)
        self.collection_bar = QProgressBar()
        self.collection_bar.setRange(0, 1)
        self.collection_bar.setValue(0)
        box.addWidget(self.collection_bar)
        self.source_table = self._table(['勾选', '剧目', '素材', '下载状态', '本地路径'])
        self.source_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.Interactive)
        self.source_table.setColumnWidth(1, 200)
        self.source_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.source_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.Interactive)
        self.source_table.setColumnWidth(4, 230)
        box.addLayout(self._selection_bar(self.source_table))
        box.addWidget(self.source_table, 1)
        downloads = QHBoxLayout()
        self.download_button = button('下载全部待处理素材', lambda: self.start_downloads(False))
        self.download_selected_button = button('下载勾选素材', lambda: self.start_downloads(True))
        self.stop_button = button('停止', self.stop_collection)
        self.stop_button.setEnabled(False)
        for control in (self.download_button, self.download_selected_button, self.stop_button):
            downloads.addWidget(control)
        downloads.addStretch()
        downloads.addWidget(button('加工勾选素材 →', self.process_selected, True))
        box.addLayout(downloads)
        self.tabs.addTab(collect, '1 采集下载')
        processing = QWidget()
        box = QVBoxLayout(processing)
        box.addWidget(label('勾选来源生成样片或批量加工；原视频保持不变'))
        row = QHBoxLayout()
        row.addWidget(button('加工勾选来源', self.process_selected, True))
        row.addWidget(button('打开本批次目录', self.open_folder))
        row.addStretch()
        box.addLayout(row)
        self.output_table = self._table(['勾选', '剧目', '处理方式', '成品', '码率 / 大小'])
        box.addLayout(self._selection_bar(self.output_table))
        box.addWidget(self.output_table, 1)
        row = QHBoxLayout()
        row.addWidget(button('播放选中成品', self.play_selected))
        self.upload_drama = QComboBox()
        row.addWidget(self.upload_drama, 1)
        row.addWidget(button('准备本剧上传 →', self.prepare_upload, True))
        box.addLayout(row)
        self.tabs.addTab(processing, '2 加工预览')
        isolated_config = dict(config)
        isolated_config['upload_preferences_path'] = str(APP_RUNTIME_ROOT / 'recreation-upload-preferences.json')
        isolated_config['developer_edge_mode'] = False
        self.platform = PlatformPage(isolated_config, workflow='recreation')
        self.tabs.addTab(self.platform, '3 上传准备')
        self.message = label('先创建批次或打开历史批次')
        self.message.setTextFormat(Qt.PlainText)
        self.message.setTextInteractionFlags(Qt.TextSelectableByMouse)
        status = QHBoxLayout()
        status.addWidget(self.message, 1)
        self.copy_error = button('复制上次错误', self._copy_error)
        self.copy_error.hide()
        status.addWidget(self.copy_error)
        outer.addLayout(status)
        if restore:
            self.restore_last_batch()

    @staticmethod
    def _table(headers):
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(headers)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        table.verticalHeader().hide()
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        table.setAlternatingRowColors(True)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Fixed)
        table.setColumnWidth(0, 66)
        return table

    def _selection_bar(self, table):
        row = QHBoxLayout()
        for text, action in (('全选', 'all'), ('反选', 'invert'), ('清除选择', 'clear')):
            row.addWidget(button(text, lambda checked=False, t=table, a=action: self.set_checked(t, a)))
        summary = label('已勾选 0 条 · 共 0 条')
        summary.setWordWrap(False)
        self.selection_labels[table] = summary
        row.addWidget(summary)
        row.addStretch()
        table.itemChanged.connect(lambda item, t=table: self._update_checked_count(t) if item.column() == 0 else None)
        return row

    @staticmethod
    def checked_rows(table):
        return [row for row in range(table.rowCount())
                if table.item(row, 0) and table.item(row, 0).checkState() == Qt.Checked]

    def _update_checked_count(self, table):
        self.selection_labels[table].setText(f'已勾选 {len(self.checked_rows(table))} 条 · 共 {table.rowCount()} 条')

    def set_checked(self, table, action):
        table.blockSignals(True)
        try:
            for row in range(table.rowCount()):
                item = table.item(row, 0)
                if not item.flags() & Qt.ItemIsUserCheckable:
                    item.setCheckState(Qt.Unchecked);continue
                checked = action == 'all' or (action == 'invert' and item.checkState() != Qt.Checked)
                item.setCheckState(Qt.Checked if checked else Qt.Unchecked)
        finally:
            table.blockSignals(False)
        self._update_checked_count(table)

    @staticmethod
    def _checked_identities(table):
        return {table.item(row, 0).data(Qt.UserRole) for row in RecreationPage.checked_rows(table)}

    @staticmethod
    def _check_item(identity, checked):
        item = QTableWidgetItem()
        item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
        item.setData(Qt.UserRole, identity)
        item.setCheckState(Qt.Checked if identity in checked else Qt.Unchecked)
        return item

    def active_background_tasks(self):
        tasks = self.platform.active_background_tasks()
        if self.collection_task and self.collection_task.isRunning():
            tasks.append(self.collection_task)
        if self.variant_dialog and self.variant_dialog.task and self.variant_dialog.task.isRunning():
            tasks.append(self.variant_dialog.task)
        return tasks

    def own_work_in_progress(self):
        # Keep ownership until queued progress/result/finished callbacks have run,
        # even if the worker thread has already returned.
        return self.collection_busy or bool(self.active_background_tasks())

    def work_in_progress(self):
        external = getattr(self, 'external_work_in_progress', None)
        return self.own_work_in_progress() or bool(external and external())

    def create_batch(self):
        if self.work_in_progress():
            self.message.setText('请先完成当前任务')
            return
        try:
            self.batch = RecreationBatch.create(self.output_root, parse_dramas(self.drama_input.toPlainText()),
                include_name=self.include_name.text(),exclude_name=self.exclude_name.text())
            self.load_batch_view()
            self.message.setText('批次已创建，查询素材后可下载')
            self.remember_batch()
        except (ValueError, OSError) as exc:
            self.message.setText(str(exc))

    def remember_batch(self):
        try:
            self.preferences_path.parent.mkdir(parents=True, exist_ok=True)
            save_json(self.preferences_path, {'last_batch': str(self.batch.folder)})
        except OSError:
            self.message.setText('批次可正常使用，但未能保存启动恢复设置；下次请通过“历史批次”打开：'
                                 + str(self.batch.folder))

    def restore_last_batch(self):
        try:
            saved = json.loads(self.preferences_path.read_text(encoding='utf-8'))
            if not isinstance(saved, dict) or not isinstance(saved.get('last_batch'), str) or not saved['last_batch'].strip():
                raise ValueError('启动恢复设置无效')
            self.batch = RecreationBatch.load(saved['last_batch'])
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError):
            self.message.setText('未能恢复上次批次；请通过“历史批次”选择原目录，现有文件不变')
            return
        self.load_batch_view()

    def open_batch(self):
        if self.work_in_progress():
            self.message.setText('请先完成当前任务')
            return
        folder = QFileDialog.getExistingDirectory(self, '打开再创作批次', str(self.output_root / '素材再创作'))
        if not folder:
            return
        try:
            self.batch = RecreationBatch.load(folder)
            self.load_batch_view()
            self.message.setText('批次已打开')
            self.remember_batch()
        except (ValueError, OSError) as exc:
            self.message.setText(str(exc))

    def load_batch_view(self):
        self.include_name.setText(self.batch.state.get('include_name',DEFAULT_INCLUDE_NAME))
        self.exclude_name.setText(self.batch.state.get('exclude_name',''))
        self.summary.setText('当前批次：' + self.batch.folder.name + ' · 独立于原素材任务')
        self.collection_status.setText('按名称筛选条件查询本批素材')
        self.collection_bar.setRange(0, 1)
        self.collection_bar.setValue(0)
        self.collection_bar.setFormat('%p%')
        self.drama_input.setPlainText('\n'.join(x['id'] + ('-' + x['name'] if x['name'] else '')
                                               for x in self.batch.state['dramas']))
        for selector in (self.drama_selector, self.upload_drama):
            selector.clear()
            for drama in self.batch.state['dramas']:
                selector.addItem(drama['id'] + ' · ' + (drama['name'] or '待确认剧名'), drama['id'])
        self.source_table.setRowCount(0)
        self.output_table.setRowCount(0)
        self.refresh_sources()
        self.refresh_outputs()
        self.platform.set_materials([], {}, {}, set(), self.batch.folder)
        dates = self.batch.state.get('query_dates', {})
        self.date_start.setDate(QDate.currentDate().addDays(-364))
        self.date_end.setDate(QDate.currentDate())
        for key, edit in (('start', self.date_start), ('end', self.date_end)):
            if dates.get(key):
                edit.setDate(QDate.fromString(dates[key], 'yyyy-MM-dd'))

    def query_materials(self):
        if self.work_in_progress():
            self.message.setText('请先完成当前任务')
            return
        if not self.batch:
            self.create_batch()
        if not self.batch:
            return
        if not self.apply_name_exclusion():return
        try:
            proposed = parse_dramas(self.drama_input.toPlainText())
        except ValueError as exc:
            self.message.setText(str(exc))
            return
        if [x['id'] for x in proposed] != [x['id'] for x in self.batch.state['dramas']]:
            self.message.setText('剧目已变更，请先创建新批次')
            return
        start = self.date_start.date().toString('yyyy-MM-dd')
        end = self.date_end.date().toString('yyyy-MM-dd')
        if start > end:
            self.message.setText('开始日期不能晚于结束日期')
            return
        self._start_browser_task('query', start_date=start, end_date=end)

    def start_downloads(self, selected_only):
        if not self.batch or self.work_in_progress():
            return
        if not self.apply_name_exclusion():return
        indices = set(self.checked_rows(self.source_table))
        filters=NameFilter.for_batch(self.batch.state)
        items = [x for i, x in enumerate(self.batch.state['sources']) if x.get('source_material_id')
                 and not filters.reason(x['name'])
                 and (not selected_only or i in indices)]
        pending = [x for x in items if not (x.get('path') and Path(x['path']).is_file()
                                            and x['download_status'] == 'downloaded')]
        if not pending:
            self.message.setText('没有待下载素材；可先查询或选择未完成项')
            return
        if len(pending) > 20 and QMessageBox.question(
                self, '确认批量下载', f'将下载 {len(pending)} 条视频，已成功项会跳过。继续？',
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        self._start_browser_task('download', identities=[x['video_id'] for x in pending])

    def _start_browser_task(self, operation, **kwargs):
        if self.platform.browser is None:
            self.platform.open_platform()
        if self.platform.browser is None:
            self.message.setText('请先打开智投登录')
            return
        target_id = self.platform.browser.page().devToolsId()
        if not target_id:
            self.message.setText('平台页面正在启动，请稍后重试')
            return
        port = self.platform.internal_browser_debug_port
        url = self.platform.config.get('platform_url') or self.platform.address.text()
        prefetch = operation == 'download' and self.platform.config.get('recreation_prefetch') is True
        folder = self.batch.folder
        self.collection_stop.clear()
        task = None
        def execute():
            try:
                batch = RecreationBatch.load(folder)
            except OSError as exc:
                detail = processing_io_detail(exc, folder / 'recreation.json')
                raise RecreationPlatformError(f'无法打开批次 {folder.name}：{detail}') from None
            except ValueError:
                raise RecreationPlatformError('当前批次记录无法读取，请检查目录后重新打开批次') from None
            try:
                ws_url = find_page_ws_url(url, port, target_id=target_id)
                client = PlatformMaterialClient(ws_url, should_stop=self.collection_stop.is_set,
                                                on_wait=task.progress.emit, prefetch_next=prefetch)
                client.ensure_ready()
            except RecreationStopped:
                return {'completed': 0, 'failed': 0, 'skipped': 0, 'stopped': True}
            except (OSError, TimeoutError):
                raise RecreationPlatformError('无法连接智投页面，请检查网络并确认已登录') from None
            common = {'progress': task.progress.emit, 'should_stop': self.collection_stop.is_set}
            try:
                if operation == 'query':
                    return collect_platform_materials(batch, client, **kwargs, **common)
                from src.recreation_schedule import DownloadHistory
                history = DownloadHistory(self.preferences_path.parent)
                return download_platform_materials(batch, client, **kwargs, **common,
                    on_saved=lambda item: history.note(item['drama_id'], item['source_material_id']))
            except ValueError as exc:
                raise RecreationPlatformError(str(exc)) from None
            except OSError as exc:
                detail = processing_io_detail(exc, folder / 'recreation.json')
                raise RecreationPlatformError(f'批次 {folder.name} 文件操作失败：{detail}') from None
        task = Background(execute, self)
        self.collection_task = task
        task.progress.connect(self.show_collection_progress)
        task.result.connect(self.collection_result)
        task.failed.connect(self.collection_failed)
        task.finished.connect(self.collection_finished)
        self._set_collection_busy(True)
        self.copy_error.hide()
        self.message.clear()
        self.collection_status.setText('正在连接智投素材管理…')
        self.collection_bar.setRange(0, 0)
        self.collection_bar.setFormat('%p%')
        task.start()

    def _set_collection_busy(self, busy):
        self.collection_busy = busy
        for control in (self.input_card, self.query_button, self.import_button, self.drama_selector,
                        self.download_button, self.download_selected_button, self.date_start, self.date_end):
            control.setEnabled(not busy)
        self.include_name.setEnabled(not busy);self.exclude_name.setEnabled(not busy);self.exclude_apply.setEnabled(not busy)
        self.stop_button.setEnabled(busy)

    def _sync_collection_state(self):
        try:
            updated = RecreationBatch.load(self.batch.folder, recover_interrupted=False)
        except (OSError, ValueError):
            self.message.setText('批次记录读取失败，暂保留上次显示；请检查保存目录和文件权限后重新打开批次')
            return False
        self.batch = updated
        self.refresh_sources(incremental=True)
        for drama in self.batch.state['dramas']:
            for selector in (self.drama_selector, self.upload_drama):
                index = selector.findData(drama['id'])
                if index >= 0:
                    selector.setItemText(index, drama['id'] + ' · ' + drama['name'])
        return True

    def show_collection_progress(self, event):
        phase = event['phase']
        if phase == 'query_retry':
            self.collection_status.setText(f"智投连接中断，正在重试查询 {event['retry']} / 2…")
            return
        if phase == 'rate_limited':
            self.collection_status.setText(f"平台限流，等待 {event['seconds']} 秒后重试…")
            return
        if phase == 'lookup':
            text = f"查找剧目 {event['index']} / {event['total']} · {event['drama_id']}"
        elif phase == 'page':
            segment = f"第 {event['window']}/{event['windows']} 段 · " if event.get('windows', 1) > 1 else ''
            text = segment + f"{event['drama']} · {event['keyword']} 第 {event['page']} 页 · 已收集 {event['matched']} 条"
        else:
            names = {'resolving': '读取原始视频地址', 'validating': '校验本地视频',
                     'downloaded': '下载完成', 'failed': '下载失败', 'downloading': '下载中','excluded':'名称已排除'}
            text = f"{event['index']} / {event['total']} · {event['drama']} · {names.get(phase, phase)}"
            if event.get('message'):
                text += ' · ' + event['message']
            if phase == 'downloading':
                received, size = event['bytes'], event['size']
                amount = f"{received / 1048576:.1f}" + (f" / {size / 1048576:.1f}" if size else '')
                text += f" · {amount} MB · {event['speed'] / 1048576:.1f} MB/s"
                self.collection_bar.setRange(0, 1000 if size else 0)
                self.collection_bar.setValue(int(received / size * 1000) if size else 0)
                if event.get('retry'):
                    text = f"{event['index']} / {event['total']} · {event['drama']} · 连接中断，正在重试 {event['retry']} / 2…"
            else:
                self.collection_bar.setRange(0, event['total'])
                self.collection_bar.setValue(event['index'] if phase in {'downloaded', 'failed'} else event['index'] - 1)
            if phase not in {'downloaded', 'failed'}:
                for row, item in enumerate(self.batch.state['sources']):
                    if item['video_id'] == event['video_id']:
                        self.source_table.item(row, 3).setText(names.get(phase, phase))
                        break
        self.collection_status.setText(text)
        if phase in {'page', 'downloaded', 'failed'}:
            self._sync_collection_state()

    def collection_result(self, result):
        if not self._sync_collection_state():
            return False
        if 'count' in result:
            message = f"已找到 {result['count']} 条素材，可以下载全部或选中项"
        else:
            message = f"完成 {result['completed']} 条 · 失败 {result['failed']} 条 · 跳过 {result['skipped']} 条"
        if result.get('excluded'):message+=f" · 名称排除 {result['excluded']} 条"
        reason = result.get('pause_reason')
        self.message.setText(message + (f' · 已暂停：{reason}' if reason else
                                        ' · 已停止' if result.get('stopped') else ''))
        return True

    def _copy_error(self):
        from PySide6.QtWidgets import QApplication
        QApplication.clipboard().setText(self._collection_error)

    def collection_failed(self, message):
        if self._sync_collection_state():
            self.message.setText(message)
        else:
            self.message.setText(message + '；' + self.message.text())
        self._collection_error = self.message.text()
        self.copy_error.show()

    def collection_finished(self):
        self._set_collection_busy(False)
        self.collection_bar.setRange(0, 1)
        self.collection_bar.setValue(1)
        self.collection_bar.setFormat('本轮已结束')
        self.collection_status.setText('本轮任务已结束')
        self.task_finished.emit()

    def stop_collection(self):
        self.collection_stop.set()
        self.stop_button.setEnabled(False)
        self.collection_status.setText('正在停止当前请求；已完成的文件和记录保留…')

    def open_login(self):
        self.tabs.setCurrentIndex(2)
        if self.platform.browser is None:
            self.platform.open_platform()

    def import_sources(self):
        if self.work_in_progress():
            self.message.setText('请先完成当前任务')
            return
        if not self.batch:
            self.message.setText('请先创建批次')
            return
        drama = next(x for x in self.batch.state['dramas'] if x['id'] == self.drama_selector.currentData())
        if not drama['name']:
            name, ok = QInputDialog.getText(self, '确认剧名', '剧名')
            if not ok or not name.strip():
                return
            drama['name'] = name.strip()
        paths, _ = QFileDialog.getOpenFileNames(self, '导入已有素材', '', '视频 (*.mp4 *.mov *.mkv *.avi *.webm)')
        if paths:
            try:
                self.batch.add_local_sources(paths, drama)
                for selector in (self.drama_selector, self.upload_drama):
                    index = selector.findData(drama['id'])
                    selector.setItemText(index, drama['id'] + ' · ' + drama['name'])
                self.refresh_sources()
                self.message.setText(f'已加入本剧素材，共 {len(self.batch.state["sources"])} 条来源')
            except (OSError, ValueError) as exc:
                self.message.setText(str(exc))

    def apply_name_exclusion(self):
        if not self.batch:return True
        old=(self.batch.state.get('include_name',DEFAULT_INCLUDE_NAME),self.batch.state.get('exclude_name',''))
        def show(values):
            self.include_name.setText(values[0]);self.exclude_name.setText(values[1])
        if self.work_in_progress():
            show(old);return False
        current=(self.include_name.text(),self.exclude_name.text())
        if current==old:
            return True
        try:
            values=tuple(', '.join(normalize_name_terms(text)) for text in current)
            if values!=old:
                updated=RecreationBatch.load(self.batch.folder)
                updated.state.update(include_name=values[0],exclude_name=values[1])
                updated.save();self.batch=updated
                self.refresh_sources()
                self.message.setText('已应用名称筛选；要获取更多素材，请重新查询本批次。')
            show(values);return True
        except (ValueError,OSError) as exc:
            show(old);self.message.setText('筛选条件未保存：'+str(exc));return False

    def refresh_sources(self, *, incremental=False):
        table = self.source_table
        blocked = table.blockSignals(True)
        updates = table.updatesEnabled()
        table.setUpdatesEnabled(False)
        try:
            self._render_sources(incremental=incremental)
        finally:
            table.blockSignals(blocked)
            table.setUpdatesEnabled(updates)

    def _render_sources(self, *, incremental=False):
        sources = self.batch.state['sources'] if self.batch else []
        checked = self._checked_identities(self.source_table)
        previous = getattr(self, '_source_render_signatures', {}) if incremental else {}
        signatures = {}
        self.source_table.setRowCount(len(sources))
        filters=NameFilter.for_batch(self.batch.state if self.batch else {})
        excluded=0
        for index, item in enumerate(sources):
            reason=filters.reason(item['name']) if item.get('source_material_id') else ''
            blocked=bool(reason)
            excluded += int(blocked)
            signature = tuple(item.get(key, '') for key in ('drama','name','path','download_status','download_error')) + (reason,)
            signatures[item['video_id']] = signature
            cell = self.source_table.item(index, 0)
            if cell is not None and cell.data(Qt.UserRole) == item['video_id']:
                if previous.get(item['video_id']) == signature:
                    continue
            else:
                cell = self._check_item(item['video_id'], checked)
                self.source_table.setItem(index, 0, cell)
            cell.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | (Qt.NoItemFlags if blocked else Qt.ItemIsUserCheckable))
            if blocked:
                cell.setCheckState(Qt.Unchecked)
            status = '本地可用' if item.get('path') and Path(item['path']).is_file() else {
                'pending': '待下载', 'downloading': '下载中', 'failed': '下载失败',
                'downloaded': '文件缺失', 'local': '文件缺失',
            }.get(item.get('download_status'), '待下载')
            if blocked:status=reason+('（本地文件保留）' if item.get('path') else '')
            for column, value in enumerate((item['drama'], item['name'],
                                           status, item.get('path', '')), 1):
                existing = self.source_table.item(index, column)
                if existing is None:
                    existing = QTableWidgetItem(value)
                    self.source_table.setItem(index, column, existing)
                elif existing.text() != value:
                    existing.setText(value)
                tooltip = item.get('download_error') or value
                if existing.toolTip() != tooltip:
                    existing.setToolTip(tooltip)
        self._source_render_signatures = signatures
        self.exclusion_hint.setText('多个关键词用逗号或分号分隔；排除优先。'
                                    +(f' 当前有 {excluded} 条不符合筛选条件。' if excluded else ''))
        self._update_checked_count(self.source_table)

    def refresh_outputs(self):
        outputs = self.batch.state['outputs'] if self.batch else []
        checked = self._checked_identities(self.output_table)
        self.output_table.blockSignals(True)
        self.output_table.setRowCount(len(outputs))
        for index, item in enumerate(outputs):
            self.output_table.setItem(index, 0, self._check_item(item['path'], checked))
            meta = item['metadata']
            info = f"{meta.get('video_bitrate_bps', 0) / 1000:.0f} kbps · {meta.get('file_size_bytes', 0) / 1048576:.1f} MB"
            for column, value in enumerate((item['drama'], '微创新' if item['mode'] == 'micro' else '改 MD5',
                                           Path(item['path']).name, info), 1):
                self.output_table.setItem(index, column, QTableWidgetItem(value))
                self.output_table.item(index, column).setToolTip(value)
        self.output_table.blockSignals(False)
        self._update_checked_count(self.output_table)

    def process_selected(self):
        if not self.batch or self.work_in_progress():
            return
        indices = self.checked_rows(self.source_table)
        sources = [self.batch.state['sources'][i] for i in indices]
        available = [x for x in sources if x.get('path') and Path(x['path']).is_file()]
        if len(available) != len(sources) or not available:
            self.message.setText('请在采集下载页勾选本地可用的来源素材')
            self.tabs.setCurrentIndex(0)
            return
        dialog = VariantDialog(available, self.batch.folder / '加工成品', self)
        self.variant_dialog = dialog
        dialog.import_button.setText('返回成品列表')
        dialog.result_ready.connect(self.receive_outputs)
        dialog.exec()
        self.variant_dialog = None
        dialog.deleteLater()
        self.refresh_outputs()
        self.tabs.setCurrentIndex(1)

    def receive_outputs(self, result):
        try:
            self.batch.add_outputs(result['outputs'])
        except OSError:
            self.message.setText('成品已生成，但批次记录保存失败；请保留处理记录：'
                                 + str(result.get('manifest') or self.batch.folder / '加工成品'))
        self.refresh_outputs()

    def prepare_upload(self):
        if not self.batch or self.work_in_progress():
            return
        drama_id = self.upload_drama.currentData()
        indices = self.checked_rows(self.output_table)
        outputs = [self.batch.state['outputs'][i] for i in indices
                   if self.batch.state['outputs'][i].get('upload_drama_info', {}).get('drama_platform_id') == drama_id]
        if not outputs:
            self.message.setText('请勾选成品，并选择相应的上传剧目')
            return
        rows, records = [], {}
        for output in outputs:
            try:
                row = local_files_to_rows([output['path']])[0]
            except ValueError as exc:
                self.message.setText(str(exc))
                return
            row.update(processing_mode=output['mode'], upload_drama_info=output['upload_drama_info'])
            row['source']['剧名'] = output['drama']
            rows.append(row)
            records[row['video_id']] = {
                'video_path': output['path'], 'metadata': output['metadata'], 'download': '已下载',
                'status': 'review_required', 'reason': '仅下载，未调用模型',
                'processing_mode': output['mode'],
            }
        self.platform.set_materials(rows, records, {}, set(records), self.batch.folder)
        self.tabs.setCurrentIndex(2)
        self.message.setText(f'本剧已选 {len(rows)} 个成品 · 尚未进行内容检测 · 可见范围：客户端二组')

    def play_selected(self):
        if not self.batch:
            return
        indices = self.checked_rows(self.output_table)
        if not indices:
            indices = [x.row() for x in self.output_table.selectionModel().selectedRows()]
        if indices:
            local_open(self.batch.state['outputs'][indices[0]]['path'])

    def open_folder(self):
        if self.batch:
            local_open(self.batch.folder)
