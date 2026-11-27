import json
import os
import tempfile
import threading
import zipfile
from concurrent.futures import CancelledError, FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path, PureWindowsPath
import ntpath
import struct

import numpy as np
from sweep_data import Curve, Loader, check_cancel


MIB = 1024 ** 2
MAX_ARRAY = 256 * MIB
MAX_TOTAL = 2 * 1024 * MIB
MAX_MANIFEST = 8 * MIB
MAX_MEMBERS = 65535
CHUNK = MIB


class _Cancel(threading.Event):
    def __init__(self):
        super().__init__()
        self.commit_lock = threading.RLock()

    def set(self):
        with self.commit_lock:
            super().set()


def pair(value):
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError('无效的缓存记录结构')
    return value


def read_array(archive, info, cancel, length=None):
    with archive.open(info) as entry:
        fmt = np.lib.format
        if fmt.read_magic(entry) != (1, 0):
            raise ValueError('不支持的 NPY 格式')
        shape, _, dtype = fmt.read_array_header_1_0(entry)
        if (dtype != np.dtype(np.float64) or len(shape) != 1 or type(shape[0]) is not int
                or not 0 < shape[0] <= MAX_ARRAY // 8 or (length is not None and shape[0] != length)
                or info.file_size - entry.tell() != shape[0] * 8):
            raise ValueError('无效的采样数组尺寸或类型')
        check_cancel(cancel)
        values = np.empty(shape, dtype=dtype)
        target = memoryview(values).cast('B')
        for offset in range(0, len(target), CHUNK):
            check_cancel(cancel)
            chunk = target[offset:offset + CHUNK]
            if entry.readinto(chunk) != len(chunk) or not np.isfinite(values[offset // 8:(offset + len(chunk)) // 8]).all():
                raise ValueError('无效的采样值')
        return values


class SweepCache:
    def __init__(self, sweep, root, names, relocate, workers=None):
        self.sweep = sweep
        self.root = str(Path(root).resolve())
        self.names = list(names)
        self.relocate = bool(relocate)
        self.results = {}
        self.completed = 0
        self.total = len(sweep.cases)
        self.workers = max(1, min(8, os.process_cpu_count() or 1, self.total))
        self.cancel = _Cancel()
        self._load_lock = threading.Lock()
        self.message = '准备预加载到内存'
        self.fallback = ''
        self.ready = self.can_save = False

    @property
    def snapshot_path(self):
        return self.sweep.path.with_name(self.sweep.path.name + '.waveforms.npz')

    def signature(self):
        return ['topologyexplorer.waveforms', 2, self.sweep.digest, self.root, self.names, self.relocate]

    def save_snapshot(self):
        with self.cancel.commit_lock:
            check_cancel(self.cancel)
            if not self.ready or not self.can_save:
                raise ValueError('未完整读取所有 case 和指定波形，不能保存缓存')
            results = self.results
        path = self.snapshot_path
        temp = tempfile.NamedTemporaryFile(dir=path.parent, suffix='.tmp', delete=False)
        try:
            with temp, zipfile.ZipFile(temp, 'w') as archive:
                cases, size = [], 0
                for i in range(self.total):
                    check_cancel(self.cancel)
                    curves, messages = results[i]
                    labels = []
                    for j, (source, curve) in enumerate(curves):
                        labels.append([source, curve.name])
                        for suffix, values in [('t', curve.time), ('v', curve.voltage)]:
                            if values.nbytes > MAX_ARRAY or len(archive.filelist) >= MAX_MEMBERS - 1:
                                raise ValueError('缓存数组或条目数超过限制')
                            with archive.open(f'{i}_{j}_{suffix}.npy', 'w', force_zip64=True) as entry:
                                np.lib.format.write_array_header_1_0(entry, np.lib.format.header_data_from_array_1_0(values))
                                for start in range(0, values.size, CHUNK // 8):
                                    check_cancel(self.cancel)
                                    entry.write(values[start:start + CHUNK // 8].tobytes())
                            size += archive.filelist[-1].file_size
                            if size > MAX_TOTAL:
                                raise ValueError('缓存总尺寸超过限制')
                    cases.append([labels, messages])
                manifest = json.dumps([self.signature(), cases], ensure_ascii=False).encode('utf-8')
                if len(manifest) > MAX_MANIFEST or size + len(manifest) > MAX_TOTAL:
                    raise ValueError('缓存清单或总尺寸超过限制')
                archive.writestr('manifest.json', manifest)
            with self.cancel.commit_lock:
                check_cancel(self.cancel)
                os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)
        return path

    def _restore(self):
        results = {}
        with self.snapshot_path.open('rb') as file:
            # ZipFile otherwise allocates the entire declared central directory on opening.
            end = zipfile._EndRecData(file)
            if (not end or end[zipfile._ECD_SIZE] > 8 * MIB or end[zipfile._ECD_ENTRIES_TOTAL] > MAX_MEMBERS
                    or os.fstat(file.fileno()).st_size > MAX_TOTAL + 32 * MIB):
                raise ValueError('缓存目录结构无效或超过限制')
            with zipfile.ZipFile(file) as archive:
                infos = archive.infolist()
                entries = {info.filename: info for info in infos}
                if (len(entries) != len(infos) or len(entries) > MAX_MEMBERS
                        or sum(info.file_size for info in infos) > MAX_TOTAL
                        or any(info.compress_type != zipfile.ZIP_STORED or info.compress_size != info.file_size
                               or info.flag_bits & 1 for info in infos)):
                    raise ValueError('缓存条目重复、尺寸超限或格式不支持')
                manifest = entries.pop('manifest.json')
                if manifest.file_size > MAX_MANIFEST:
                    raise ValueError('缓存清单过大')
                signature, cases = pair(json.loads(archive.read(manifest)))
                current = self.signature()
                legacy = [1, *current[2:]]
                if (json.dumps(signature) not in (json.dumps(current), json.dumps(legacy))
                        or not isinstance(cases, list) or len(cases) != self.total):
                    raise ValueError('缓存与 CSV 或读取条件不匹配')
                for i, record in enumerate(cases):
                    check_cancel(self.cancel)
                    labels, messages = pair(record)
                    if (not isinstance(labels, list) or not isinstance(messages, list)
                            or not all(isinstance(x, str) for x in messages)):
                        raise ValueError('无效的 case 清单')
                    curves, sources, found = [], set(), set()
                    for j, label in enumerate(labels):
                        source, name = pair(label)
                        if not all(isinstance(x, str) and x.strip() for x in (source, name)) or source in sources:
                            raise ValueError('无效或重复的曲线标识')
                        filename, sep, suffix = source.partition(' / ')
                        relative = PureWindowsPath(filename)
                        if (relative.anchor or not relative.parts or relative.name.casefold() not in self.names
                                or any(p == '..' or ':' in p or ntpath.isreserved(p) for p in relative.parts)
                                or (sep and suffix != name)):
                            raise ValueError('缓存曲线来源与读取条件不匹配')
                        sources.add(source)
                        found.add(relative.name.casefold())
                        t = read_array(archive, entries.pop(f'{i}_{j}_t.npy'), self.cancel)
                        v = read_array(archive, entries.pop(f'{i}_{j}_v.npy'), self.cancel, len(t))
                        if np.any(t[1:] < t[:-1]):
                            raise ValueError('无效的时间坐标')
                        curves.append((source, Curve(name, t, v)))
                    if found != set(self.names):
                        raise ValueError('快照缺少指定波形文件')
                    results[i] = curves, messages
                    self._progress(i + 1)
                if entries:
                    raise ValueError('缓存含有未声明的条目')
        # Legacy manifests carry diagnostics rather than a separate success bit.
        complete = all(curves and (not messages or (len(messages) == 1 and
                       messages[0].startswith('已按目录名重定位：'))) for curves, messages in results.values())
        return results, complete

    def _progress(self, count):
        with self.cancel.commit_lock:
            check_cancel(self.cancel)
            self.completed = count

    def _publish(self, batch, message):
        results, complete = batch
        with self.cancel.commit_lock:
            check_cancel(self.cancel)
            self.results = results
            self.can_save = complete
            self.message = message
            self.ready = True

    def restore_snapshot(self):
        self._run(True, False)

    def load(self, prefer_cache):
        self._run(prefer_cache, True)

    def preload(self):
        self._run(False, False)

    def _run(self, prefer_cache, fallback):
        with self._load_lock:
            if self.ready or self.cancel.is_set():
                return
            try:
                if prefer_cache:
                    self.message = '正在读取波形缓存'
                    try:
                        if fallback:
                            settings = self.sweep.path.with_name(self.sweep.path.name + '.settings.json')
                            with settings.open('rb') as src:
                                raw = src.read(MAX_MANIFEST + 1)
                            if len(raw) > MAX_MANIFEST or json.loads(raw)['csv'] != self.sweep.digest:
                                raise ValueError('设置文件与 CSV 不匹配或尺寸过大')
                        self._publish(self._restore(), '波形缓存已加载')
                        return
                    except CancelledError:
                        raise
                    except (ValueError, OSError, LookupError, TypeError, EOFError, zipfile.BadZipFile,
                            RuntimeError, OverflowError, struct.error, SyntaxError) as error:
                        if not fallback:
                            raise
                        self._progress(0)
                        self.fallback = f'缓存不可用（{error}），改读原始结果目录。'
                self._publish(self._read_cases(), '全部 case 已加载到内存')
            except CancelledError:
                return

    def _read_cases(self):
        check_cancel(self.cancel)
        if not Path(self.root).is_dir():
            raise ValueError('原始结果目录不存在，请选择包含 CUR 文件的结果目录。')
        self.message = f'{self.workers} 个后台线程读取波形到内存'
        loader = Loader(self.cancel)
        def load_case(index):
            check_cancel(self.cancel)
            try:
                return loader.load_checked(self.root, self.sweep.cases[index], self.names, self.relocate)
            except (ValueError, OSError) as error:
                return [], [str(error)], False

        results, pending = {}, {}
        complete = True
        indices = iter(range(self.total))
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            while True:
                check_cancel(self.cancel)
                while len(pending) < self.workers and (index := next(indices, None)) is not None:
                    pending[pool.submit(load_case, index)] = index
                if not pending:
                    return results, complete
                finished, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in finished:
                    curves, messages, ok = future.result()
                    results[pending.pop(future)] = curves, messages
                    complete = complete and ok
                    self._progress(len(results))

    def clear(self):
        with self.cancel.commit_lock:
            self.cancel.set()
            self.results = {}
            self.ready = self.can_save = False
            self.completed = 0
            self.message = '内存缓存已清空；点击重新加载数据'
