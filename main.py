import sys
sys.dont_write_bytecode = True

import argparse
import math
import json
from gui_settings import validated_settings
from contextlib import ExitStack
from decimal import Decimal
from tempfile import TemporaryDirectory
from stability import DEFAULT_ERROR_PERCENT, common_start
from concurrent.futures import CancelledError, ThreadPoolExecutor
from pathlib import Path

from PySide6 import QtCore, QtGui, QtWidgets
import pyqtgraph as pg

from sweep_data import Curve, Sweep, filenames
from sweep_cache import SweepCache
from app_info import APP_NAME, VERSION


class ValueSlider(QtWidgets.QSlider):
    def __init__(self, values):
        super().__init__(QtCore.Qt.Orientation.Horizontal)
        self.values = values
        self.setMinimumWidth(190)
        self.setFixedHeight(38)

    def wheelEvent(self, event):
        event.ignore()

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QtGui.QPainter(self)
        option = QtWidgets.QStyleOptionSlider()
        self.initStyleOption(option)
        handle = self.style().subControlRect(QtWidgets.QStyle.ComplexControl.CC_Slider, option,
                                            QtWidgets.QStyle.SubControl.SC_SliderHandle, self)
        span = self.width() - handle.width()
        painter.setPen(QtGui.QPen(QtGui.QColor('#475569'), 1.5))
        for i, value in enumerate(self.values):
            x = handle.width() / 2 + span * i / max(1, len(self.values) - 1)
            painter.drawLine(QtCore.QPointF(x, 19), QtCore.QPointF(x, 24))
            if i not in (0, len(self.values) - 1):
                continue
            width = painter.fontMetrics().horizontalAdvance(value or '空值') + 6
            x = max(0, min(self.width() - width, x - width / 2))
            painter.drawText(QtCore.QRectF(x, self.height() - 15, width, 15),
                             QtCore.Qt.AlignmentFlag.AlignCenter, value or '空值')


class ContentLineEdit(QtWidgets.QLineEdit):
    def __init__(self):
        super().__init__()
        self.textChanged.connect(self.fit_content)

    def fit_content(self, *_):
        text = self.text() or self.placeholderText()
        self.setFixedWidth(max(72, self.fontMetrics().horizontalAdvance(text) + 28))

    def setPlaceholderText(self, text):
        super().setPlaceholderText(text)
        self.fit_content()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QtCore.QEvent.Type.FontChange, QtCore.QEvent.Type.StyleChange):
            self.fit_content()


class StatusDetails(QtWidgets.QLabel):
    def setPlainText(self, text):
        self.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        self.setText('；'.join(text.splitlines()[-4:]))
        self.setToolTip(text)

    def appendPlainText(self, text):
        if text.strip():
            history = self.toolTip().splitlines()
            for line in text.splitlines():
                if line in history:
                    history.remove(line)
                history.append(line)
            self.setPlainText('\n'.join(history[-100:]))


class CasePicker(QtWidgets.QComboBox):
    def wheelEvent(self, event):
        event.ignore()


class Table(QtWidgets.QTableWidget):
    def copy(self, all_rows=False):
        indexes = self.selectedIndexes()
        if all_rows:
            rows, cols = range(self.rowCount()), range(self.columnCount())
        elif indexes:
            rows = range(min(i.row() for i in indexes), max(i.row() for i in indexes) + 1)
            cols = range(min(i.column() for i in indexes), max(i.column() for i in indexes) + 1)
        else:
            return
        cols = [c for c in cols if not self.isColumnHidden(c)]
        selected = {(i.row(), i.column()) for i in indexes}
        lines = ['\t'.join(self.horizontalHeaderItem(c).text() for c in cols)]
        for r in rows:
            lines.append('\t'.join(self.item(r, c).text() if self.item(r, c) and
                                   (all_rows or (r, c) in selected) else '' for c in cols))
        QtWidgets.QApplication.clipboard().setText('\n'.join(lines))

    def keyPressEvent(self, event):
        if event.matches(QtGui.QKeySequence.StandardKey.Copy):
            self.copy()
        else:
            super().keyPressEvent(event)


class AspectPlot(QtWidgets.QWidget):
    def __init__(self, plot):
        super().__init__()
        self.plot = plot
        plot.setParent(self)
        self.setMinimumSize(160, 100)
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Expanding)

    def resizeEvent(self, event):
        width = min(self.width(), int(self.height() * 16 / 9))
        height = int(width * 9 / 16)
        self.plot.setGeometry((self.width() - width) // 2, (self.height() - height) // 2, width, height)
        super().resizeEvent(event)


class Window(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f'{APP_NAME} v{VERSION}')
        self.setWindowIcon(QtGui.QIcon(str(Path(__file__).resolve().parent / 'assets' / 'systemsi-sweep.ico')))
        self.resize(1380, 900)
        self.sweep = None
        self.current = 0
        self.cache = None
        self.preload_future = None
        self.save_future = None
        self.saving_cache = None
        self.closing = False
        self.load_dialog = None
        self.current_curves = []
        self.time_scale = None
        self.time_range = None
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.generation = 0
        self.loaded_generation = -1
        self.sliders = []
        self.lines = []
        self.pending_note = ''
        self.stable_results = {}
        self.hidden_curves = set()
        self.stable_marker = None
        self.common_start = None
        self.common_end = None
        self.restore_view = None
        self.loading_settings = False
        base = QtWidgets.QWidget()
        self.setCentralWidget(base)
        layout = QtWidgets.QVBoxLayout(base)
        top = QtWidgets.QGridLayout()
        layout.addLayout(top)
        self.csv_path = QtWidgets.QLineEdit()
        self.csv_path.setReadOnly(True)
        self.root = QtWidgets.QLineEdit()
        self.names = QtWidgets.QLineEdit('Rx1_pos-neg.cur,Rx_pos-neg.cur')
        for row, label, widget, button, callback in (
            (0, 'Sweep CSV', self.csv_path, '选择 CSV…', self.choose_csv),
            (1, '结果根目录', self.root, '选择文件夹…', self.choose_root),
            (2, '波形文件名', self.names, '加载波形', self.reload)):
            top.addWidget(QtWidgets.QLabel(label), row, 0)
            top.addWidget(widget, row, 1)
            btn = QtWidgets.QPushButton(button)
            if row == 2:
                self.load_button = btn
                btn.setEnabled(False)
            btn.clicked.connect(callback)
            top.addWidget(btn, row, 2)
        split = self.main_split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
        split.setChildrenCollapsible(False)
        split.setHandleWidth(7)
        layout.addWidget(split, 1)
        settings_scroll = QtWidgets.QScrollArea()
        settings_scroll.setWidgetResizable(True)
        settings_scroll.setMinimumWidth(200)
        settings = QtWidgets.QWidget()
        settings_layout = QtWidgets.QVBoxLayout(settings)
        settings_layout.setContentsMargins(10, 10, 10, 10)
        settings_layout.setSpacing(12)
        settings_scroll.setWidget(settings)
        split.addWidget(settings_scroll)
        center = QtWidgets.QWidget()
        center.setMinimumWidth(360)
        center_layout = QtWidgets.QVBoxLayout(center)
        center_layout.setContentsMargins(4, 0, 4, 0)
        split.addWidget(center)
        options_box = QtWidgets.QGroupBox('基本设置')
        options = QtWidgets.QVBoxLayout(options_box)
        settings_layout.addWidget(options_box)
        self.linked = QtWidgets.QCheckBox('合并联动参数')
        self.linked.setChecked(True)
        self.linked.toggled.connect(self.build_sliders)
        self.relocate = QtWidgets.QCheckBox('按 case 目录名定位')
        self.relocate.setToolTip('相对路径不存在时，在结果目录中查找唯一同名 case 文件夹')
        self.relocate.setChecked(True)
        self.prefer_cache = QtWidgets.QCheckBox('优先加载缓存')
        self.relocate.toggled.connect(self.mark_pending)
        self.auto = QtWidgets.QCheckBox('自动缩放')
        self.auto.setChecked(True)
        self.auto.toggled.connect(self.set_auto)
        for widget in (self.linked, self.relocate, self.prefer_cache):
            options.addWidget(widget)
        cache_row = options
        self.progress = QtWidgets.QLabel('尚未加载 CSV')
        self.statusBar().addWidget(self.progress)
        self.regenerate_button = QtWidgets.QPushButton('重新加载数据')
        self.regenerate_button.clicked.connect(lambda: self.reload(force=True))
        cache_row.addWidget(self.regenerate_button)
        self.save_cache_button = QtWidgets.QPushButton('保存缓存')
        self.save_cache_button.setEnabled(False)
        self.save_cache_button.clicked.connect(self.save_cache)
        cache_row.addWidget(self.save_cache_button)
        self.save_settings_button = QtWidgets.QPushButton('保存设置')
        self.save_settings_button.clicked.connect(self.save_settings)
        self.save_settings_button.setEnabled(False)
        cache_row.addWidget(self.save_settings_button)
        reset_settings = QtWidgets.QPushButton('重置设置')
        reset_settings.clicked.connect(self.reset_settings)
        cache_row.addWidget(reset_settings)
        for button in (self.regenerate_button, self.save_cache_button, self.save_settings_button, reset_settings):
            button.setSizePolicy(QtWidgets.QSizePolicy.Policy.Fixed, QtWidgets.QSizePolicy.Policy.Fixed)
            cache_row.setAlignment(button, QtCore.Qt.AlignmentFlag.AlignLeft)
        algorithm_box = QtWidgets.QGroupBox('稳定起始时间识别')
        algorithm_layout = QtWidgets.QVBoxLayout(algorithm_box)
        parameter_row = QtWidgets.QHBoxLayout()
        parameter_row.addWidget(QtWidgets.QLabel('最大允许误差 (%)'))
        self.error_percent = QtWidgets.QDoubleSpinBox()
        self.error_percent.setRange(0, 100)
        self.error_percent.setValue(DEFAULT_ERROR_PERCENT)
        self.error_percent.setKeyboardTracking(False)
        self.error_percent.valueChanged.connect(self.schedule)
        parameter_row.addWidget(self.error_percent)
        parameter_row.addStretch()
        algorithm_layout.addLayout(parameter_row)
        self.auto_stable = QtWidgets.QCheckBox('从稳定起点开始')
        self.auto_stable.setToolTip('开启后绘图与统计都从当前 case 自动识别的稳定起始时间开始')
        self.auto_stable.toggled.connect(self.schedule)
        settings_layout.addWidget(algorithm_box)
        self.stable_status = QtWidgets.QLabel('稳定起始时间：—')
        self.stable_status.setWordWrap(True)
        algorithm_layout.addWidget(self.stable_status)
        self.show_stable_marker = QtWidgets.QCheckBox('显示共同稳定起点')
        self.show_stable_marker.setChecked(True)
        self.show_stable_marker.setToolTip('仅显示或隐藏共同稳定起点虚线及文字，不影响稳定识别、时间范围或统计')
        self.show_stable_marker.toggled.connect(self.update_stable_marker_visibility)
        algorithm_layout.addWidget(self.show_stable_marker)
        time_row = QtWidgets.QHBoxLayout()
        time_row.setSpacing(4)
        center_layout.addLayout(time_row)
        self.time_label = QtWidgets.QLabel('时间范围')
        self.start_time = ContentLineEdit()
        self.end_time = ContentLineEdit()
        self.start_time.setPlaceholderText('起始时间')
        self.end_time.setPlaceholderText('结束时间')
        for field in (self.start_time, self.end_time):
            field.setToolTip('留空表示不限；单位见时间范围标签')
        apply_time = self.apply_time_button = QtWidgets.QPushButton('应用范围')
        apply_time.clicked.connect(self.apply_time_range)
        reset_time = QtWidgets.QPushButton('恢复默认')
        reset_time.clicked.connect(self.reset_time_range)
        for widget in (self.time_label, self.start_time, self.end_time, apply_time,
                       reset_time, self.auto_stable, self.auto):
            time_row.addWidget(widget)
        time_row.addStretch()
        self.auto_stable.toggled.connect(self.sync_time_controls)
        settings_layout.addStretch()
        left = QtWidgets.QWidget()
        left.setMinimumWidth(230)
        left.setMaximumWidth(380)
        left_layout = QtWidgets.QVBoxLayout(left)
        self.case_picker = CasePicker()
        self.case_picker.setSizePolicy(QtWidgets.QSizePolicy.Policy.Fixed, QtWidgets.QSizePolicy.Policy.Fixed)
        self.case_picker.currentTextChanged.connect(lambda text: self.case_picker.setFixedWidth(
            self.case_picker.fontMetrics().horizontalAdvance(text) + 42))
        self.case_picker.currentIndexChanged.connect(self.select_case)
        nav = QtWidgets.QHBoxLayout()
        nav.addWidget(self.case_picker)
        for label, delta in (('上一条', -1), ('下一条', 1)):
            button = QtWidgets.QPushButton(label)
            button.clicked.connect(lambda checked=False, d=delta: self.step(d))
            nav.addWidget(button)
        nav.addStretch()
        center_layout.addLayout(nav)
        self.scroll = QtWidgets.QScrollArea()
        self.scroll.setWidgetResizable(True)
        left_layout.addWidget(self.scroll)
        split.insertWidget(0, left)
        split.insertWidget(2, settings_scroll)
        right = self.plot_split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Vertical)
        right.setChildrenCollapsible(False)
        center_layout.addWidget(right, 1)
        pg.setConfigOptions(antialias=True, background='w', foreground='#243247')
        self.plot = pg.PlotWidget()
        self.plot.setLabel('bottom', '时间', units='s')
        self.plot.getViewBox().sigXRangeChanged.connect(self.sync_time_unit)
        self.plot.setLabel('left', '电压', units='V')
        self.plot.showGrid(x=True, y=True, alpha=0.2)
        self.plot.addLegend()
        self.aspect_plot = AspectPlot(self.plot)
        right.addWidget(self.aspect_plot)
        bottom = QtWidgets.QWidget()
        bottom_layout = QtWidgets.QVBoxLayout(bottom)
        row = QtWidgets.QHBoxLayout()
        row.addWidget(QtWidgets.QLabel('区间统计'))
        self.stat_checks = []
        for title in ('最小值', '最大值', 'pk-pk值', '平均值', 'RMS值'):
            check = QtWidgets.QCheckBox(title)
            check.setChecked(True)
            check.toggled.connect(self.update_units)
            self.stat_checks.append(check)
            row.addWidget(check)
        row.addWidget(QtWidgets.QLabel('统计单位'))
        self.unit = QtWidgets.QComboBox()
        self.unit.addItems(['V', 'mV', 'uV'])
        self.unit.currentTextChanged.connect(self.update_units)
        row.addWidget(self.unit)
        copy = QtWidgets.QPushButton('复制全部统计')
        copy.clicked.connect(lambda: self.table.copy(True))
        row.addWidget(copy)
        row.addStretch()
        bottom_layout.addLayout(row)
        self.table = Table(0, 9)
        self.table.setHorizontalHeaderLabels(['显示', 'Case', '文件 / 曲线', '点数', '最小值',
                                             '最大值', 'pk-pk值', '平均值', 'RMS值'])
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.itemChanged.connect(self.visibility)
        bottom_layout.addWidget(self.table)
        right.addWidget(bottom)
        split.setSizes([270, 850, 300])
        for index, stretch in enumerate((2, 7, 2)):
            split.setStretchFactor(index, stretch)
        right.setSizes([500, 260])
        self.messages = StatusDetails()
        self.messages.setMinimumWidth(0)
        self.messages.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
        self.statusBar().addWidget(self.messages, 1)
        self.debounce = QtCore.QTimer(self)
        self.debounce.setSingleShot(True)
        self.debounce.setInterval(180)
        self.debounce.timeout.connect(self.launch)
        self.poll = QtCore.QTimer(self)
        self.poll.setInterval(50)
        self.poll.timeout.connect(self.check_result)
        self.poll.start()
        self.root.textEdited.connect(self.mark_pending)
        self.names.textEdited.connect(self.mark_pending)
        self.set_auto(self.auto.isChecked())
        self.sync_time_controls()

    def settings_path(self):
        return self.sweep.path.with_name(self.sweep.path.name + '.settings.json')

    def algorithm_config(self):
        return {'error_percent': self.error_percent.value()}

    def restore_algorithm(self, config=None):
        raw = config.get('error_percent') if isinstance(config, dict) else None
        try:
            value = float(raw) if not isinstance(raw, bool) else DEFAULT_ERROR_PERCENT
        except (TypeError, ValueError, OverflowError):
            value = DEFAULT_ERROR_PERCENT
        if not math.isfinite(value) or not 0 <= value <= 100:
            value = DEFAULT_ERROR_PERCENT
        with QtCore.QSignalBlocker(self.error_percent):
            self.error_percent.setValue(value)

    def settings_data(self):
        return {'version': 2, 'csv': self.sweep.digest,
                'root': self.root.text(), 'names': self.names.text(), 'case': self.current,
                'prefer_cache': self.prefer_cache.isChecked(), 'linked': self.linked.isChecked(), 'relocate': self.relocate.isChecked(),
                'auto': self.auto.isChecked(), 'unit': self.unit.currentText(),
                'start_text': self.start_time.text(), 'end_text': self.end_time.text(),
                'time_scale': self.time_scale, 'time_range': self.time_range,
                'algorithm': self.algorithm_config(), 'auto_stable': self.auto_stable.isChecked(),
                'show_stable_marker': self.show_stable_marker.isChecked(),
                'statistics': [check.isChecked() for check in self.stat_checks],
                'hidden': sorted(self.hidden_curves),
                'main_split': self.main_split.sizes(), 'plot_split': self.plot_split.sizes(),
                'view': self.restore_view if self.restore_view is not None else self.plot.viewRange()}

    def save_settings(self):
        if not self.sweep or self.loading_settings:
            return
        filename = str(self.settings_path())
        try:
            data = self.settings_data()
            validated_settings(data, data, len(self.sweep.cases))
            text = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False)
            target = QtCore.QSaveFile(filename)
            target.setDirectWriteFallback(False)
            if not target.open(QtCore.QIODevice.OpenModeFlag.WriteOnly):
                raise OSError(target.errorString())
            payload = text.encode('utf-8')
            if target.write(payload) != len(payload):
                target.cancelWriting()
                raise OSError(target.errorString())
            if not target.commit():
                raise OSError(target.errorString())
            self.messages.appendPlainText('设置已保存：' + filename)
        except (OSError, ValueError, OverflowError, TypeError) as error:
            self.messages.appendPlainText('设置保存失败：' + str(error))

    def load_settings(self, path=None):
        previous = self.settings_data()
        was_loading = self.loading_settings
        self.loading_settings = True
        applying = False
        try:
            if path is None:
                path = self.settings_path()
                if not path.is_file():
                    path = self.sweep.path.parent / (self.sweep.path.stem + '_data') / 'settings.json'
            if not path.is_file():
                return
            with path.open('rb') as stream:
                payload = stream.read(8 * 1024 * 1024 + 1)
            if len(payload) > 8 * 1024 * 1024:
                raise ValueError('设置文件超过 8 MiB')
            raw = json.loads(payload)
            data = validated_settings(raw, previous, len(self.sweep.cases))
            applying = True
            self.apply_settings(data)
        except Exception as error:
            if applying:
                self.apply_settings(previous)
            self.messages.appendPlainText('设置恢复失败：' + str(error))
        finally:
            self.loading_settings = was_loading

    def apply_settings(self, data):
        with ExitStack() as stack:
            for key in ('linked', 'relocate', 'prefer_cache', 'auto', 'auto_stable', 'show_stable_marker'):
                widget = getattr(self, key)
                stack.enter_context(QtCore.QSignalBlocker(widget))
                widget.setChecked(data[key])
            for check, enabled in zip(self.stat_checks, data['statistics']):
                stack.enter_context(QtCore.QSignalBlocker(check))
                check.setChecked(enabled)
            stack.enter_context(QtCore.QSignalBlocker(self.unit))
            self.unit.setCurrentText(data['unit'])
        self.root.setText(data['root'])
        self.names.setText(data['names'])
        self.current = data['case']
        self.time_scale = data['time_scale']
        self.time_range = data['time_range']
        self.start_time.setText(data['start_text'])
        self.end_time.setText(data['end_text'])
        self.restore_algorithm(data['algorithm'])
        self.hidden_curves = set(data['hidden'])
        self.main_split.setSizes(data['main_split'])
        self.plot_split.setSizes(data['plot_split'])
        self.restore_view = data['view'] if not data['auto'] else None
        self.sync_time_controls()
        self.set_auto(data['auto'])
        self.update_units()
        self.stable_results.clear()

    def update_stability(self):
        if self.stable_marker is not None:
            self.plot.removeItem(self.stable_marker)
            self.stable_marker = None
        self.common_start = None
        self.common_end = None
        if not self.cache or self.current not in self.cache.results:
            return
        curves = self.cache.results[self.current][0]
        visible = [(name, c) for name, c in curves if name not in self.hidden_curves]
        error_percent = self.error_percent.value()
        key = (error_percent, tuple((name, id(curve)) for name, curve in visible))
        cached = self.stable_results.get(self.current)
        if cached is None or cached[0] != key:
            cached = (key, common_start(visible, error_percent))
            self.stable_results[self.current] = cached
        result = cached[1]
        self.stable_status.setToolTip(json.dumps(result, ensure_ascii=False))
        if result['start'] is None:
            reason = result.get('reason') or '无法确认稳定起点'
            details = [f"{name}：{item['reason']}" for name, item in result.get('curves', {}).items()
                       if item.get('start') is None and item.get('reason')]
            self.stable_status.setText('；'.join([reason, *details]))
            return
        start, end = result['start'], result['end']
        if start >= end:
            self.stable_status.setText('共同稳定起点：没有共同有效时间段')
            return
        self.common_start = start
        self.common_end = end
        self.stable_status.setText('稳定起始时间：' + pg.siFormat(start, suffix='s'))
        self.stable_marker = pg.InfiniteLine(start, angle=90, movable=False,
            pen=pg.mkPen('#6d28d9', width=2, style=QtCore.Qt.PenStyle.DashLine),
            label='共同稳定起点', labelOpts={'position': 0.9, 'color': '#6d28d9'})
        self.plot.addItem(self.stable_marker, ignoreBounds=True)
        self.update_stable_marker_visibility()

    def update_stable_marker_visibility(self):
        if self.stable_marker is not None:
            self.stable_marker.setVisible(self.show_stable_marker.isChecked())

    def reset_defaults(self):
        previous = self.loading_settings
        self.loading_settings = True
        try:
            self.apply_defaults()
        finally:
            self.loading_settings = previous

    def apply_defaults(self):
        for key, value in [('prefer_cache', False), ('linked', True), ('relocate', True), ('auto', True), ('auto_stable', False)]:
            widget = getattr(self, key)
            widget.blockSignals(True)
            widget.setChecked(value)
            widget.blockSignals(False)
        self.show_stable_marker.setChecked(True)
        self.restore_algorithm()
        self.names.setText('Rx1_pos-neg.cur,Rx_pos-neg.cur')
        if self.sweep:
            self.root.setText(str(self.sweep.path.parent))
        for check in self.stat_checks:
            check.blockSignals(True)
            check.setChecked(True)
            check.blockSignals(False)
        self.unit.setCurrentText('V')
        self.update_units()
        self.current = 0
        self.time_range = None
        self.time_scale = None
        self.time_label.setText('时间范围')
        self.start_time.clear()
        self.end_time.clear()
        self.hidden_curves = set()
        self.stable_results = {}
        self.restore_view = None
        self.main_split.setSizes([270, 850, 300])
        self.plot_split.setSizes([500, 260])
        self.set_auto(True)
        self.sync_time_controls()

    def reset_settings(self):
        if not self.sweep:
            return
        self.reset_defaults()
        self.build_sliders()
        self.mark_pending()

    def choose_csv(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, '选择 Sweep CSV', '', 'CSV 文件 (*.csv);;所有文件 (*)')
        if path:
            self.open_csv(path)

    def open_csv(self, path):
        if self.preload_future is not None or self.save_future is not None:
            return
        try:
            sweep = Sweep(path)
        except Exception as error:
            QtWidgets.QMessageBox.warning(self, 'CSV 导入失败', str(error))
            return
        self.cache = None
        self.load_button.setEnabled(True)
        self.sweep = sweep
        self.messages.setPlainText('')
        self.save_settings_button.setEnabled(True)
        self.reset_defaults()
        self.current = 0
        self.csv_path.setText(str(sweep.path))
        self.root.setText(str(sweep.path.parent))
        self.case_picker.blockSignals(True)
        self.case_picker.clear()
        self.case_picker.addItems([f'Case {c.number} · CSV 行 {c.line}' for c in sweep.cases])
        self.case_picker.blockSignals(False)
        self.stable_results = {}
        self.hidden_curves = set()
        self.time_scale = None
        self.time_range = None
        self.start_time.clear()
        self.end_time.clear()
        self.load_settings()
        self.build_sliders()
        self.mark_pending()

    def choose_root(self):
        path = QtWidgets.QFileDialog.getExistingDirectory(self, '选择结果根目录', self.root.text())
        if path:
            self.root.setText(path)
            self.mark_pending()

    def mark_pending(self, *_):
        if not self.sweep or self.loading_settings or self.preload_future is not None:
            return
        self.cache = None
        self.stable_results.clear()
        self.save_cache_button.setEnabled(False)
        self.progress.setText('待加载波形')
        self.schedule()

    def can_save_snapshot(self):
        cache = self.cache
        return bool(cache and cache.ready and cache.can_save and not cache.cancel.is_set())

    def save_cache(self):
        if self.can_save_snapshot() and self.save_future is None:
            self.save_cache_button.setEnabled(False)
            self.saving_cache = self.cache
            self.save_future = self.executor.submit(self.cache.save_snapshot)
            self.begin_io_dialog('正在保存波形缓存', 0, self.cache)
            self.messages.appendPlainText('正在保存波形缓存…')

    def reload(self, *_, force=False):
        if not self.sweep or self.loading_settings or self.preload_future is not None or self.save_future is not None:
            return
        try:
            names = filenames(self.names.text())
            if not self.root.text().strip():
                raise ValueError('请选择结果根目录。')
            root = str(Path(self.root.text()).resolve())
            sweep = Sweep(self.sweep.path) if force else self.sweep
            prefer = not force and self.prefer_cache.isChecked()
            if not prefer and not Path(root).is_dir():
                raise ValueError('原始结果目录不存在，请选择包含 CUR 文件的结果目录。')
            cache = SweepCache(sweep, root, names, self.relocate.isChecked(), None)
        except (ValueError, OSError) as error:
            self.messages.appendPlainText('重新加载失败：' + str(error))
            return
        if self.cache:
            self.cache.cancel.set()
        if force:
            current = self.sweep.cases[self.current]
            self.current = next((i for i, case in enumerate(sweep.cases)
                                 if (case.number, case.folder) == (current.number, current.folder)), 0)
            self.sweep = sweep
            self.case_picker.blockSignals(True)
            self.case_picker.clear()
            self.case_picker.addItems([f'Case {c.number} · CSV 行 {c.line}' for c in sweep.cases])
            self.case_picker.blockSignals(False)
            self.build_sliders()
            self.stable_results = {}
        self.cache = cache
        self.stable_results.clear()
        self.save_cache_button.setEnabled(False)
        cache.message = '正在读取波形缓存' if prefer else '正在读取原始波形'
        self.preload_future = self.executor.submit(cache.load, prefer)
        self.begin_io_dialog(cache.message, cache.total, cache)
        self.progress.setText(f'正在加载：0/{cache.total}')
        self.schedule()

    def begin_io_dialog(self, title, maximum, cache):
        dialog = self.load_dialog = QtWidgets.QProgressDialog(title, '取消', 0, maximum, self)
        dialog.setWindowTitle(title)
        dialog.setWindowModality(QtCore.Qt.WindowModality.WindowModal)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        dialog.canceled.connect(cache.cancel.set)
        dialog.setValue(0)
        dialog.show()

    def finish_io_dialog(self):
        if self.load_dialog is not None:
            self.load_dialog.hide()
            self.load_dialog.deleteLater()
            self.load_dialog = None

    def build_sliders(self, *_):
        self.sliders = []
        container = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(container)
        layout.setContentsMargins(3, 3, 3, 3)
        layout.setSpacing(3)
        if self.sweep:
            for group in self.sweep.groups(self.linked.isChecked()):
                if self.sliders:
                    separator = QtWidgets.QFrame()
                    separator.setFrameShape(QtWidgets.QFrame.Shape.HLine)
                    separator.setFrameShadow(QtWidgets.QFrame.Shadow.Plain)
                    layout.addWidget(separator)
                box = QtWidgets.QFrame()
                inner = QtWidgets.QVBoxLayout(box)
                inner.setContentsMargins(4, 3, 4, 3)
                inner.setSpacing(0)
                label = QtWidgets.QLabel()
                label.setWordWrap(True)
                label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
                inner.addWidget(label)
                slider = ValueSlider(self.sweep.levels[group[0]])
                slider.setRange(0, len(self.sweep.levels[group[0]]) - 1)
                slider.setEnabled(slider.maximum() > 0)
                slider.setTickPosition(QtWidgets.QSlider.TickPosition.TicksBelow)
                slider.setTickInterval(1)
                slider.valueChanged.connect(lambda value, col=group[0]: self.slide(col, value))
                inner.addWidget(slider)
                self.sliders.append((group, label, slider))
                layout.addWidget(box)
            self.sync_sliders()
        layout.addStretch()
        previous = self.scroll.takeWidget()
        if previous:
            previous.deleteLater()
        self.scroll.setWidget(container)

    def sync_sliders(self):
        case = self.sweep.cases[self.current]
        for group, label, slider in self.sliders:
            label.setText('\n'.join(f'{self.sweep.names[i]} = {case.values[i] or "（空值）"}' for i in group))
            slider.blockSignals(True)
            slider.setValue(self.sweep.indices[group[0]][case.values[group[0]]])
            slider.blockSignals(False)
        self.case_picker.blockSignals(True)
        self.case_picker.setCurrentIndex(self.current)
        self.case_picker.blockSignals(False)
        self.case_picker.setFixedWidth(self.case_picker.fontMetrics().horizontalAdvance(
            self.case_picker.currentText()) + 42)

    def slide(self, col, level):
        index = self.sweep.select(self.current, col, self.sweep.levels[col][level])
        old, new = self.sweep.cases[self.current], self.sweep.cases[index]
        changes = [self.sweep.names[i] for i in range(len(old.values)) if i != col and old.values[i] != new.values[i]]
        self.pending_note = '同步调整：' + '、'.join(changes) if changes else ''
        self.select_case(index)

    def step(self, delta):
        if self.sweep:
            self.select_case(max(0, min(len(self.sweep.cases) - 1, self.current + delta)))

    def select_case(self, index):
        if not self.sweep or index < 0:
            return
        self.current = index
        self.sync_sliders()
        self.schedule()

    def schedule(self, *_):
        if not self.sweep:
            return
        self.generation += 1
        self.plot.clear()
        self.stable_marker = None
        self.common_start = None
        self.common_end = None
        self.stable_status.setText('稳定起始时间：—')
        self.stable_status.setToolTip('')
        self.lines = []
        self.current_curves = []
        self.table.setRowCount(0)
        self.messages.appendPlainText(self.pending_note)
        self.pending_note = ''
        self.debounce.start()

    def sync_time_unit(self, *_):
        result = self.cache.results.get(self.current) if self.cache else None
        if not result or not result[0]:
            self.time_label.setText('时间范围')
            return
        axis = self.plot.getAxis('bottom')
        scale = 1 / axis.autoSIPrefixScale
        if self.time_scale is not None and self.time_scale != scale:
            for field in (self.start_time, self.end_time):
                try:
                    value = Decimal(field.text()) * Decimal(str(self.time_scale)) / Decimal(str(scale))
                except ArithmeticError:
                    continue
                if value.is_finite():
                    field.setText(str(value.normalize()))
        self.time_scale = scale
        self.time_label.setText(f'时间范围（{axis.labelUnitPrefix}{axis.labelUnits}）')

    def apply_time_range(self):
        if not self.cache or not self.cache.results.get(self.current, ([], []))[0] or self.time_scale is None:
            self.messages.appendPlainText('请先加载有效波形。')
            return
        try:
            if self.auto_stable.isChecked():
                start = self.time_range[0] if self.time_range else None
            else:
                start = float(Decimal(self.start_time.text()) * Decimal(str(self.time_scale))) if self.start_time.text().strip() else None
            end = float(Decimal(self.end_time.text()) * Decimal(str(self.time_scale))) if self.end_time.text().strip() else None
            if any(v is not None and not math.isfinite(v) for v in (start, end)):
                raise ValueError('时间必须是有限数值。')
            if not self.auto_stable.isChecked() and start is not None and end is not None and start >= end:
                raise ValueError('起始时间必须小于结束时间。')
        except (ValueError, ArithmeticError) as error:
            self.messages.appendPlainText('时间范围无效：' + str(error))
            return
        self.time_range = (start, end) if start is not None or end is not None else None
        self.schedule()

    def sync_time_controls(self, *_):
        enabled = not self.auto_stable.isChecked()
        self.start_time.setEnabled(enabled)
        self.end_time.setEnabled(True)
        self.apply_time_button.setEnabled(True)

    def reset_time_range(self):
        self.auto_stable.setChecked(False)
        self.start_time.clear()
        self.end_time.clear()
        self.time_range = None
        self.schedule()

    def launch(self):
        if self.preload_future is not None or not self.cache or not self.cache.ready or self.current not in self.cache.results:
            return
        if self.loaded_generation == self.generation:
            return
        curves, messages = self.cache.results[self.current]
        self.sync_time_unit()
        self.update_stability()
        effective_range = self.time_range
        stable = self.auto_stable.isChecked()
        reason = ''
        if stable:
            if self.common_start is None:
                reason = self.stable_status.text()
            else:
                manual_end = self.time_range[1] if self.time_range else None
                end = self.common_end if manual_end is None else min(self.common_end, manual_end)
                effective_range = self.common_start, end
        selected = []
        range_messages = []
        for name, curve in curves:
            start, end = effective_range or (None, None)
            lo = curve.time.searchsorted(start, side='left') if start is not None else 0
            hi = curve.time.searchsorted(end, side='right') if end is not None else len(curve.time)
            if hi <= lo and name not in self.hidden_curves:
                range_messages.append(f'{name}：所选时间范围没有采样点')
            if lo or hi != len(curve.time):
                curve = Curve(curve.name, curve.time[lo:hi], curve.voltage[lo:hi])
            selected.append((name, curve))
        if reason or stable and range_messages:
            selected = [(name, Curve(c.name, c.time[:0], c.voltage[:0])) for name, c in curves]
            range_messages.append((reason or '共同区间并非每条可见曲线都有采样点') + '；已暂停绘图与统计')
        self.render(selected)
        self.messages.appendPlainText('\n'.join([*messages, *range_messages]))
        if self.restore_view is not None and any(len(c.time) and n not in self.hidden_curves for n, c in selected):
            self.plot.setRange(xRange=self.restore_view[0], yRange=self.restore_view[1], padding=0)
            self.restore_view = None
        self.loaded_generation = self.generation

    def check_result(self):
        if self.cache:
            self.progress.setText(f'{self.cache.message}：{self.cache.completed}/{self.cache.total}')
        if self.save_future is not None and self.save_future.done():
            try:
                self.messages.appendPlainText('缓存已保存：' + str(self.save_future.result()))
            except CancelledError:
                self.messages.appendPlainText('保存已取消，保留原快照')
            except Exception as error:
                self.messages.appendPlainText('缓存保存失败：' + str(error))
            self.save_future = None
            if self.saving_cache.cancel.is_set() and not self.closing:
                self.saving_cache.cancel.clear()
            self.saving_cache = None
            self.finish_io_dialog()
            self.save_cache_button.setEnabled(self.can_save_snapshot())
        if self.load_dialog and self.preload_future is not None:
            self.load_dialog.setLabelText(self.progress.text())
            self.load_dialog.setValue(self.cache.completed)
        if self.preload_future is not None and self.preload_future.done():
            future, self.preload_future = self.preload_future, None
            self.finish_io_dialog()
            if getattr(self.cache, 'fallback', ''):
                self.messages.appendPlainText(self.cache.fallback)
            try:
                future.result()
            except CancelledError:
                self.messages.appendPlainText('加载已取消')
            except Exception as error:
                self.cache.message = '加载失败'
                self.messages.appendPlainText('加载失败：' + str(error))
            if self.cache.cancel.is_set() or not self.cache.ready:
                cancelled = self.cache.cancel.is_set()
                self.mark_pending()
                self.progress.setText('加载已取消' if cancelled else '加载失败')
            elif self.cache.ready:
                available = sum(bool(result[0]) for result in self.cache.results.values())
                complete = self.can_save_snapshot()
                self.save_cache_button.setEnabled(complete)
                note = '' if complete else '；数据不完整，已禁用保存以保护现有快照'
                self.messages.appendPlainText(f'加载完成：{available}/{self.cache.total} 个 case 有波形{note}')
        if self.closing and self.preload_future is None and self.save_future is None:
            self.close()
            return
        if not self.debounce.isActive():
            self.launch()

    def render(self, curves):
        self.stat_results = {}
        self.current_curves = curves
        self.table.blockSignals(True)
        self.table.setRowCount(len(curves))
        for row, (name, curve) in enumerate(curves):
            color = pg.intColor(row, hues=max(len(curves), 6), maxValue=190)
            line = self.plot.plot(curve.time, curve.voltage, pen=pg.mkPen(color, width=1.5), name=name,
                                  symbol='o' if len(curve.time) == 1 else None, symbolSize=5)
            line.setDownsampling(ds=1, auto=False)
            line.setClipToView(False)
            self.lines.append(line)
            line.setVisible(bool(len(curve.time)) and name not in self.hidden_curves)
            values = ['否' if name in self.hidden_curves else '是', self.sweep.cases[self.current].number, name, str(len(curve.time))]
            values += [''] * 5
            for col, value in enumerate(values):
                item = QtWidgets.QTableWidgetItem(value)
                if col == 0:
                    item.setFlags(item.flags() | QtCore.Qt.ItemFlag.ItemIsUserCheckable)
                    item.setCheckState(QtCore.Qt.CheckState.Unchecked if name in self.hidden_curves else QtCore.Qt.CheckState.Checked)
                self.table.setItem(row, col, item)
        self.table.blockSignals(False)
        self.update_units()
        self.set_auto(self.auto.isChecked())

    def update_units(self, *_):
        unit = self.unit.currentText()
        factor = {'V': 1, 'mV': 1000, 'uV': 1000000}[unit]
        self.table.blockSignals(True)
        selected = [i for i, check in enumerate(self.stat_checks) if check.isChecked()]
        for index, check in enumerate(self.stat_checks):
            col = index + 4
            self.table.horizontalHeaderItem(col).setText(check.text())
            self.table.setColumnHidden(col, index not in selected)
        for row, (_, curve) in enumerate(self.current_curves):
            for index in range(5):
                self.table.item(row, index + 4).setText('')
            if not len(curve.time) or self.current_curves[row][0] in self.hidden_curves:
                continue
            for index, value in zip(selected, self.curve_statistics(curve, selected)):
                self.table.item(row, index + 4).setText(f'{value * factor:.3f}')
        self.table.blockSignals(False)
        self.table.resizeColumnsToContents()

    def curve_statistics(self, curve, selected):
        key = id(curve)
        memo = self.stat_results.setdefault(key, {})
        missing = [i for i in selected if i not in memo]
        if missing:
            memo.update(zip(missing, curve.stats(missing)))
        return [memo[i] for i in selected]

    def visibility(self, item):
        if item.column() == 0 and item.row() < len(self.lines):
            visible = item.checkState() == QtCore.Qt.CheckState.Checked
            name = self.current_curves[item.row()][0]
            if visible:
                self.hidden_curves.discard(name)
            else:
                self.hidden_curves.add(name)
            self.schedule()

    def set_auto(self, enabled):
        if enabled:
            self.restore_view = None
        self.plot.setMouseEnabled(x=not enabled, y=not enabled)
        self.plot.setMenuEnabled(not enabled)
        self.plot.hideButtons()
        self.plot.enableAutoRange(x=enabled, y=enabled)
        if enabled and self.lines:
            self.plot.getViewBox().updateAutoRange()

    def closeEvent(self, event):
        if self.preload_future is not None or self.save_future is not None:
            self.closing = True
            self.debounce.stop()
            for cache in (self.cache, self.saving_cache):
                if cache:
                    cache.cancel.set()
            self.setEnabled(False)
            self.messages.appendPlainText('正在取消后台任务，结束后自动关闭')
            event.ignore()
            return
        self.poll.stop()
        self.debounce.stop()
        if self.cache:
            self.cache.cancel.set()
        self.executor.shutdown(wait=False, cancel_futures=True)
        super().closeEvent(event)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('csv', nargs='?')
    parser.add_argument('--smoke-check', action='store_true')
    parser.add_argument('--smoke-screenshot')
    args = parser.parse_args()
    app = QtWidgets.QApplication(sys.argv[:1])
    app.setStyle('Fusion')
    window = Window()
    window.showMaximized()
    if args.smoke_check or args.smoke_screenshot:
        from gui_smoke import run_smoke
        with TemporaryDirectory(prefix='sweep-smoke-') as folder:
            return run_smoke(app, window, Path(folder), args.smoke_screenshot, args.csv)
    if args.csv:
        window.open_csv(args.csv)
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())
