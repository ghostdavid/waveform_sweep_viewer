import hashlib
import csv
import io
import math
import os
import ntpath
import re
import threading
from concurrent.futures import CancelledError
from collections import OrderedDict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path, PureWindowsPath

import numpy as np


def read_text(path, raw=None):
    if raw is None:
        raw = Path(path).read_bytes()
    for encoding in ('utf-8-sig', 'gb18030'):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            pass
    raise ValueError(f'无法识别文本编码：{path}')


def ordered_values(values):
    values = list(dict.fromkeys(values))
    try:
        numbers = [Decimal(v) for v in values]
        if all(n.is_finite() for n in numbers):
            return [v for _, v in sorted(zip(numbers, values))]
    except InvalidOperation:
        pass
    return values


@dataclass
class Case:
    number: str
    folder: str
    values: tuple
    line: int


class Sweep:
    def __init__(self, path):
        self.path = Path(path).resolve()
        with self.path.open('rb') as src:
            raw = src.read(64 * 1024 ** 2 + 1)
        if len(raw) > 64 * 1024 ** 2:
            raise ValueError('CSV 超过 64 MiB。')
        self.digest = hashlib.sha256(raw).hexdigest()
        commas = 0
        def physical_lines():
            nonlocal commas
            for number, text in enumerate(io.StringIO(read_text(path, raw), newline=''), 1):
                commas += text.count(',')
                if commas > 8192:
                    raise ValueError(f'CSV 第 {number} 行所在记录超过 8192 个逗号。')
                yield text
        reader = csv.reader(physical_lines(), strict=True)
        rows, used = [], set()
        try:
            header = next(reader, [])
            if len(header) < 2:
                raise ValueError('CSV 必须包含表头和至少两列。')
            if len(header) > 1024:
                raise ValueError('CSV 超过 1024 列。')
            while True:
                commas = 0
                line = reader.line_num + 1
                row = next(reader, None)
                if row is None:
                    break
                if len(row) > 1024:
                    raise ValueError(f'CSV 第 {line} 行超过 1024 列。')
                row = [s.strip() for s in row]
                if not any(row):
                    continue
                if len(row) < 2 or not row[0] or not row[1]:
                    raise ValueError(f'CSV 第 {line} 行缺少 case 编号或路径。')
                used.update(i for i in range(2, len(row)) if row[i])
                if (len(rows) + 1) * (2 + len(used)) > 4_000_000:
                    raise ValueError('CSV 展开后超过 400 万个单元格。')
                while len(row) > 2 and not row[-1]:
                    row.pop()
                rows.append((line, row))
        except csv.Error as error:
            raise ValueError(f'CSV 第 {reader.line_num} 行格式无效：{error}') from error
        columns = sorted(used)
        self.names = []
        for i in columns:
            base = (header[i].strip() if i < len(header) else '') or f'未命名参数（第 {i + 1} 列）'
            name = base
            while name in self.names:
                name += f'（第 {i + 1} 列）'
            self.names.append(name)
        self.cases = [Case(row[0], row[1], tuple(row[i] if i < len(row) else '' for i in columns), line)
                      for line, row in rows]
        if not self.cases:
            raise ValueError('CSV 中没有 case。')
        self.levels = [ordered_values(c.values[i] for c in self.cases)
                       for i in range(len(columns))]
        self.indices = [{v: j for j, v in enumerate(values)} for values in self.levels]

    def groups(self, linked=True):
        groups = []
        for i in range(len(self.names)):
            for group in groups if linked and len(self.levels[i]) > 1 else []:
                j = group[0]
                pairs = {(c.values[i], c.values[j]) for c in self.cases}
                if len(pairs) == len(self.levels[i]) == len(self.levels[j]):
                    group.append(i)
                    break
            else:
                groups.append([i])
        return groups

    def select(self, current, column, value):
        old = self.cases[current].values
        def score(item):
            index, case = item
            return (sum(a != b for a, b in zip(old, case.values)),
                    sum(abs(self.indices[i][a] - self.indices[i][b])
                        for i, (a, b) in enumerate(zip(old, case.values))),
                    index != current, index)
        return min(((i, c) for i, c in enumerate(self.cases)
                    if c.values[column] == value), key=score)[0]


@dataclass
class Curve:
    name: str
    time: np.ndarray
    voltage: np.ndarray

    def stats(self, selected=range(5)):
        v = self.voltage
        values = []
        for index in selected:
            if index == 4:
                scale = float(np.max(np.abs(v)))
                value = scale * float(np.sqrt(np.mean((v / scale) ** 2))) if scale else 0.0
            elif index == 3:
                try:
                    value = math.fsum(v) / len(v)
                except OverflowError:
                    from fractions import Fraction
                    value = float(sum(map(Fraction.from_float, v), Fraction()) / len(v))
            elif index == 2:
                value = float(v.max()) - float(v.min())
            else:
                value = (np.min, np.max)[index](v)
            values.append(float(value))
        return values


def check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise CancelledError('已取消')


def read_cur(path, cancel=None):
    curves, points = [], []
    label = ''
    active = False
    def flush():
        nonlocal points
        if points:
            data = np.asarray(points, dtype=np.float64)
            if np.any(data[1:, 0] < data[:-1, 0]):
                raise ValueError('时间坐标不是递增顺序')
            curves.append(Curve(f'{len(curves) + 1}: {label}', data[:, 0], data[:, 1]))
            points = []
    for line, text in enumerate(read_text(path).splitlines(), 1):
        if line % 1024 == 1:
            check_cancel(cancel)
        text = text.strip()
        if text.startswith('*'):
            directive = text[1:].strip().split(maxsplit=1)
            if any(dim != 'Voltage' for dim in re.findall(r'(?:^|\s)Dim\s*=\s*([^\s]*)', text[1:])):
                raise ValueError('文件不是电压波形')
            if directive[:1] == ['Curve']:
                flush()
                label, active = '', True
            elif directive[:1] == ['End']:
                flush()
                active = False
            continue
        if not text or not active:
            continue
        parts = text.split()
        try:
            values = tuple(float(p) for p in parts)
        except ValueError:
            if not points and not label:
                label = text
                continue
            raise ValueError(f'第 {line} 行不是有效数值') from None
        if len(values) != 2 or not all(math.isfinite(v) for v in values):
            raise ValueError(f'第 {line} 行需要两个有限数值')
        points.append(values)
    flush()
    if not curves:
        raise ValueError('文件没有有效波形采样点')
    return curves


def filenames(text):
    names = list(dict.fromkeys(s.strip().casefold() for s in text.replace('，', ',').split(',') if s.strip()))
    if not names or any('/' in n or '\\' in n or n in ('.', '..') or ':' in n or ntpath.isreserved(n) for n in names):
        raise ValueError('请输入逗号分隔的文件名，不要输入路径。')
    return names


def contained(path, root):
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(root):
        raise ValueError(f'路径超出所属目录：{path}')
    return resolved


class Loader:
    def __init__(self, cancel=None):
        self.cancel = cancel
        self.index_lock = threading.Lock()
        self.index_root = self.directory_index = self.index_error = None
        self.cache_lock = threading.Lock()
        self.cache = OrderedDict()
        self.cache_size = 0

    def candidates(self, root, name):
        with self.index_lock:
            check_cancel(self.cancel)
            if self.index_root != root:
                index = {root.name.casefold(): [root]}
                self.index_error = None
                def fail(error):
                    raise error
                try:
                    for parent, dirs, _ in os.walk(root, onerror=fail):
                        check_cancel(self.cancel)
                        dirs[:] = [d for d in dirs if not d.startswith('.') and d.casefold() not in ('build', 'dist', '__pycache__')
                                   and not (Path(parent) / d).is_junction() and not (Path(parent) / d).is_symlink()]
                        for d in dirs:
                            index.setdefault(d.casefold(), []).append(Path(parent) / d)
                except OSError as error:
                    self.index_error = str(error)
                self.index_root, self.directory_index = root, index
            if self.index_error:
                raise ValueError(self.index_error)
            return self.directory_index.get(name.casefold(), [])

    def resolve(self, root, relative, relocate):
        root = Path(root).resolve()
        parts = PureWindowsPath(relative)
        if parts.anchor or '..' in parts.parts or any(':' in p or ntpath.isreserved(p) for p in parts.parts):
            raise ValueError(f'case 路径必须为不含 .. 的相对路径：{relative}')
        direct = root.joinpath(*parts.parts)
        if direct.is_dir():
            return contained(direct, root), ''
        if not relocate:
            raise ValueError(f'找不到 case 目录：{direct}')
        candidates = self.candidates(root, parts.name)
        if len(candidates) != 1:
            raise ValueError(f'找不到唯一 case 目录：{relative}（候选 {len(candidates)} 个）')
        return contained(candidates[0], root), f'已按目录名重定位：{candidates[0]}'

    def load(self, root, case, names, relocate):
        result, messages, _ = self.load_checked(root, case, names, relocate)
        return result, messages

    def load_checked(self, root, case, names, relocate):
        folder, note = self.resolve(root, case.folder, relocate)
        messages = [note] if note else []
        paths = []
        def fail(error):
            messages.append(str(error))
        for parent, dirs, files in os.walk(folder, onerror=fail):
            check_cancel(self.cancel)
            contained(Path(parent), folder)
            dirs[:] = [d for d in dirs if not (Path(parent) / d).is_junction() and not (Path(parent) / d).is_symlink()]
            paths.extend(Path(parent) / name for name in files if name.casefold() in names)
        found = {p.name.casefold() for p in paths}
        messages.extend(f'缺少文件：{name}' for name in names if name not in found)
        result = []
        for path in sorted(paths):
            display = str(path.relative_to(folder))
            try:
                check_cancel(self.cancel)
                actual = contained(path, folder)
                stat = actual.stat()
                key = (str(actual), stat.st_mtime_ns, stat.st_size)
                with self.cache_lock:
                    cached = self.cache.get(key)
                    if cached is not None:
                        self.cache.move_to_end(key)
                if cached is not None:
                    curves, _ = cached
                else:
                    curves = read_cur(actual, self.cancel)
                    size = sum(c.time.nbytes + c.voltage.nbytes for c in curves)
                    with self.cache_lock:
                        if key not in self.cache and size <= 128 * 1024 ** 2:
                            self.cache[key] = curves, size
                            self.cache_size += size
                            while self.cache_size > 128 * 1024 ** 2:
                                _, (_, removed) = self.cache.popitem(last=False)
                                self.cache_size -= removed
                result.extend((display + (' / ' + c.name if len(curves) > 1 else ''), c) for c in curves)
            except (OSError, ValueError) as error:
                messages.append(f'{display}：{error}')
        return result, messages, bool(result) and len(messages) == int(bool(note))
