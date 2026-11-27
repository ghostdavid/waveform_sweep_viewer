import math
import traceback
from pathlib import Path

from PySide6 import QtCore


def run_smoke(app, window, folder, screenshot, csv_path=None):
    def check(ok, message):
        if not ok:
            raise RuntimeError(message)

    if csv_path is None:
        csv_path = folder / 'sweep.csv'
        csv_path.write_text('Case,Path,Length\n1,case1,10\n', encoding='utf8')
        case = folder / 'case1'
        case.mkdir()
        for name, offset in [('Rx1_pos-neg.cur', 0.0), ('Rx_pos-neg.cur', 0.2)]:
            samples = '\n'.join(f'{i * 1e-11:.17g} {offset + math.sin(i / 5) * (1 + math.exp(-i / 50)):.12g}'
                                for i in range(1601))
            (case / name).write_text('* Curve\nVoltage\n' + samples + '\n* End\n', encoding='utf8')
    if not Path(csv_path).is_file():
        raise ValueError(f'找不到用于截图或验证的 CSV：{csv_path}')
    window.open_csv(csv_path)
    check(window.sweep and window.preload_future is None, '导入 CSV 不应启动后台加载')
    window.load_button.click()
    elapsed = QtCore.QElapsedTimer()
    elapsed.start()
    timer = QtCore.QTimer(window)
    result = 0

    def verify():
        nonlocal result
        if window.preload_future is not None or window.loaded_generation != window.generation:
            if elapsed.elapsed() < 30000:
                return
            timer.stop()
            result = 3
            window.close()
            return
        timer.stop()
        try:
            check(window.cache and window.cache.ready, '未完成加载')
            check(window.cache.completed == len(window.sweep.cases), 'case 数与 CSV 不符')
            check(window.isMaximized(), '启动时应最大化')
            curves = window.cache.results[window.current][0]
            check(curves and len(curves) == window.table.rowCount(), '曲线行数不符')
            check(len(window.lines) == len(curves), '绘图与统计数量不符')
            if screenshot:
                app.processEvents()
                check(window.grab().save(screenshot), '截图保存失败')
            window.auto_stable.setChecked(False)
            curve = curves[0][1]
            first, last = curve.time[len(curve.time) // 3], curve.time[len(curve.time) * 2 // 3]
            window.time_range = first, last
            window.schedule()
            window.debounce.stop()
            window.launch()
            cropped = window.current_curves[0][1].time
            check(len(cropped) == ((curve.time >= first) & (curve.time <= last)).sum(), '边界裁剪不符')
            window.stat_checks[-1].setChecked(False)
            check(window.table.isColumnHidden(8), '统计列未隐藏')
            window.auto_stable.setChecked(True)
            check(not window.start_time.isEnabled() and window.end_time.isEnabled(), '稳态起止控件状态不符')
            window.debounce.stop()
            window.launch()
            check(window.table.rowCount() == len(curves), '稳态暂停不应丢失勾选行')
            for name, clipped in window.current_curves:
                if name not in window.hidden_curves and len(clipped.time):
                    check(window.common_start <= clipped.time[0] <= clipped.time[-1] <= min(last, window.common_end),
                          '稳态曲线越过共同范围或手动终点')
        except Exception:
            traceback.print_exc()
            result = 2
        window.close()

    timer.timeout.connect(verify)
    timer.start(100)
    exit_code = app.exec()
    return result or exit_code
