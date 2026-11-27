import math

from sweep_data import filenames


def validated_settings(raw, defaults, case_count):
    def require(ok, field):
        if not ok:
            raise ValueError(f'无效的设置：{field}')

    def finite(value):
        return type(value) in (int, float) and math.isfinite(value)

    require(isinstance(raw, dict), 'JSON 对象')
    require(raw.get('csv') == defaults['csv'], 'CSV 内容不匹配')
    version = raw.get('version', 1)
    require(type(version) is int and version in (1, 2), 'version')
    data = {key: raw.get(key, value) for key, value in defaults.items()}
    for key in ('linked', 'relocate', 'prefer_cache', 'auto', 'auto_stable', 'show_stable_marker'):
        require(type(data[key]) is bool, key)
    for key in ('root', 'names', 'start_text', 'end_text'):
        require(isinstance(data[key], str) and '\x00' not in data[key], key)
    require(data['root'].strip(), 'root')
    filenames(data['names'])
    require(type(data['case']) is int and 0 <= data['case'] < case_count, 'case')
    require(data['unit'] in ('V', 'mV', 'uV'), 'unit')
    require(isinstance(data['statistics'], list) and len(data['statistics']) == 5 and
            all(type(x) is bool for x in data['statistics']), 'statistics')
    require(isinstance(data['hidden'], list) and all(isinstance(x, str) for x in data['hidden']), 'hidden')
    for key, size in [('main_split', 3), ('plot_split', 2)]:
        sizes = data[key]
        require(isinstance(sizes, list) and len(sizes) == size and
                all(type(n) is int and 0 <= n <= 2**31 - 1 for n in sizes) and any(sizes), key)
    scale = data['time_scale']
    require(scale is None or finite(scale) and scale > 0, 'time_scale')
    for key in ('start_text', 'end_text'):
        if data[key].strip():
            require(scale is not None and math.isfinite(float(data[key]) * scale), key)
    bounds = data['time_range']
    if bounds is not None:
        require(isinstance(bounds, (list, tuple)) and len(bounds) == 2 and
                all(x is None or finite(x) for x in bounds), 'time_range')
        require(data['auto_stable'] or None in bounds or bounds[0] < bounds[1], 'time_range')
    view = data['view']
    require(isinstance(view, (list, tuple)) and len(view) == 2 and
            all(isinstance(axis, (list, tuple)) and len(axis) == 2 and
                all(finite(x) for x in axis) and axis[0] < axis[1] and
                math.isfinite(axis[1] - axis[0]) for axis in view), 'view')
    require(isinstance(data['algorithm'], dict), 'algorithm')
    value = data['algorithm'].get('error_percent', defaults['algorithm']['error_percent'])
    require(type(value) in (int, float, str) and math.isfinite(float(value)) and 0 <= float(value) <= 100,
            'error_percent')
    data['algorithm'] = {'error_percent': float(value)}
    return data
