import numpy as np


DEFAULT_ERROR_PERCENT = 50.0


def _states(samples, width, offsets):
    windows = np.lib.stride_tricks.sliding_window_view(samples, width)[offsets]
    low, middle, high = np.quantile(windows, (0.1, 0.5, 0.9), axis=1)
    # The midpoint of the occupied band stays useful when the duty cycle crosses 50%.
    return np.column_stack(((low + high) / 2, high - low, middle))


def _start_index(states, tolerance, excursion):
    n = len(states)
    minimum = max(5, (n + 9) // 10)
    tail = states[-minimum:]
    swing = np.median(tail[:, 1])
    jitter = np.median(np.abs(np.diff(tail, axis=0)), axis=0)
    scale = max(swing / 2, 0.025 * excursion)
    band = tolerance * (scale + 3 * jitter) + 16 * np.finfo(float).eps
    # Median level may switch rails in a stationary digital waveform.
    band[2] += tolerance * swing
    smoothed = np.median(np.lib.stride_tricks.sliding_window_view(states, 3, axis=0), axis=-1)
    # A directional tail is not random jitter. Test its total movement against
    # the swing, without letting the drift itself inflate the allowance.
    drift = np.abs(tail[-1] - tail[0])
    travel = np.sum(np.abs(np.diff(tail, axis=0)), axis=0)
    if np.any((drift[:2] > 0.9 * travel[:2]) &
              (drift[:2] > tolerance * scale + 16 * np.finfo(float).eps)):
        return None
    changes = np.flatnonzero(np.any(np.abs(smoothed[3:] - smoothed[:-3]) > band, axis=1))
    earliest = int(changes[-1] + 2) if changes.size else 0
    for start in range(earliest, n - minimum + 1):
        suffix = states[start:]
        reference = np.median(suffix, axis=0)
        thirds = [np.median(part, axis=0) for part in np.array_split(suffix, 3)]
        if np.any(np.ptp(thirds, axis=0) > band):
            continue
        # Compare persistent local states as well as the thirds: a brief second
        # plateau could otherwise disappear in the median of a long record.
        local = np.lib.stride_tricks.sliding_window_view(suffix, 3, axis=0)
        levels = np.median(local, axis=-1)
        if np.any(np.abs(levels - reference) > band):
            continue
        return start
    return None


def detect(curve, error_percent=DEFAULT_ERROR_PERCENT):
    t, y = np.asarray(curve.time, dtype=float), np.asarray(curve.voltage, dtype=float)
    if (t.ndim != 1 or t.shape != y.shape or not np.all(np.isfinite(t)) or
            not np.all(np.isfinite(y)) or np.any(t[1:] < t[:-1])):
        return {'start': None, 'reason': '采样无效或时间倒序'}
    group = np.r_[0, np.flatnonzero(t[1:] != t[:-1]) + 1]
    if len(group) < 24:
        return {'start': None, 'reason': '独立时间采样点不足'}
    t = t[group]
    # Scale by an exact power of two before subtracting opposite-sign endpoints.
    exponent = int(np.frexp(max(abs(t[0]), abs(t[-1])))[1])
    axis = np.ldexp(t, -exponent)
    dt = np.diff(axis)
    duration = axis[-1] - axis[0]
    gaps = np.flatnonzero(dt > max(16 * np.median(dt), duration / 32))
    first = int(gaps[-1] + 1) if len(gaps) else 0
    axis, t = axis[first:], t[first:]
    span = axis[-1] - axis[0]
    if len(t) < 24 or span < duration / 10:
        return {'start': None, 'reason': '尾部连续观测不足'}
    axis = (axis - axis[0]) / span
    if np.any(axis[1:] <= axis[:-1]):
        return {'start': None, 'reason': '时间跨度超过可分辨精度'}

    y = y[group[first]:]
    group = group[first:] - group[first]
    y = y / (float(np.max(np.abs(y))) or 1.0)
    low, high = np.minimum.reduceat(y, group), np.maximum.reduceat(y, group)
    count = min(len(t), 32768)
    grid = np.linspace(0.0, 1.0, count)
    right = np.clip(np.searchsorted(axis, grid), 1, len(axis) - 1)
    left = right - 1
    fraction = (grid - axis[left]) / (axis[right] - axis[left])
    # Interpolate from the last reading at the left time to the first at the right.
    # A rounded grid node can miss its coincident raw time by one ulp.
    rounding = np.spacing(grid)
    fraction[grid - axis[left] <= rounding] = 0.0
    fraction[axis[right] - grid <= rounding] = 1.0
    samples = (1 - fraction) * y[group[right] - 1] + fraction * y[group[right]]
    samples[0], samples[-1] = y[0], y[-1]
    bucket = np.searchsorted((grid[:-1] + grid[1:]) / 2, axis)
    bottom, top = samples.copy(), samples.copy()
    np.minimum.at(bottom, bucket, low)
    np.maximum.at(top, bucket, high)
    excursion = np.ptp(np.quantile(samples, (0.02, 0.98)))
    tolerance = error_percent / 100
    starts = []
    for width in (max(4, count // 48), max(6, count // 24)):
        step = max(1, width // 4)
        offsets = np.unique(np.r_[np.arange(0, count - width + 1, step), count - width])
        states = _states(samples, width, offsets)
        lows = np.min(np.lib.stride_tricks.sliding_window_view(bottom, width)[offsets], axis=1)
        highs = np.max(np.lib.stride_tricks.sliding_window_view(top, width)[offsets], axis=1)
        envelope = np.column_stack(((highs + lows) / 2, highs - lows, states[:, 2]))
        # Typical states and actual peaks must independently support the suffix.
        typical = _start_index(states, tolerance, excursion)
        peaks = _start_index(envelope, tolerance, np.ptp([bottom.min(), top.max()]))
        if typical is None or peaks is None:
            return {'start': None, 'reason': '尾段电平或摆幅仍有持续变化'}
        tail = envelope[-max(5, (len(offsets) + 9) // 10):, 1]
        delta = np.diff(tail)
        # A fixed-amplitude sinusoid can approach its true peak monotonically
        # as the sampled phase shifts. Require a material change in swing.
        noise = 32 * np.finfo(float).eps
        growth = tail[-1] - tail[0]
        if (np.count_nonzero(delta > noise) >= max(3, len(delta) // 2) and
                growth > max(0.9 * np.abs(delta).sum() + noise,
                             0.01 * tolerance * np.median(tail))):
            return {'start': None, 'reason': '原始峰值包络在尾段持续扩大'}
        index = max(typical, peaks)
        offset = 0 if index == 0 else offsets[index] + width // 2
        window = float(np.ldexp(span * grid[width - 1], exponent))
        if window <= 0 or not np.isfinite(window):
            return {'start': None, 'reason': '时间窗超出可表示范围'}
        starts.append((offset, window))
    offset, window = max(starts)
    pos = int(np.searchsorted(axis, grid[offset]))
    if len(t) - pos < 8:
        return {'start': None, 'reason': '候选起点后的独立采样点不足'}
    return {'start': float(t[pos]), 'end': float(t[-1]), 'window_seconds': window,
            'reason': '两个时间尺度均支持此后电平和摆幅稳定'}


def common_start(curves, error_percent=DEFAULT_ERROR_PERCENT):
    curves = list(curves)
    if not curves:
        return {'start': None, 'reason': '没有可见波形'}
    reserved = {name for name, _ in curves}
    results, occurrence = {}, {}
    for name, curve in curves:
        key = name
        number = occurrence.get(name, 0) + 1
        if number > 1:
            key = f'{name} [{number}]'
            while key in reserved or key in results:
                number += 1
                key = f'{name} [{number}]'
        occurrence[name] = number
        results[key] = detect(curve, error_percent)
    for name, result in results.items():
        if result['start'] is None:
            return {'start': None, 'curves': results, 'reason': f'{name}：{result["reason"]}'}
    start = max(result['start'] for result in results.values())
    end = min(result['end'] for result in results.values())
    if start >= end:
        return {'start': None, 'curves': results, 'reason': '各曲线没有共同有效时间区间'}
    for key, (_, curve) in zip(results, curves):
        t = np.asarray(curve.time)
        left, right = t.searchsorted(start), t.searchsorted(end, side='right')
        inside = t[left:right]
        if inside.size < 8 or np.count_nonzero(inside[1:] != inside[:-1]) < 7:
            return {'start': None, 'curves': results,
                    'reason': f'{key}：共同区间内独立采样点不足 8 个'}
    return {'start': start, 'end': end, 'curves': results}
