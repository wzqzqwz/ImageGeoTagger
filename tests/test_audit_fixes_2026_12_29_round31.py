"""批量重命名 SMB 慢速优化回归测试（2026-12-29 第三十一轮）

背景：SMB 共享上负向查找/rename 单次往返可达 0.4~2 秒，旧实现每个文件
顺序执行 exists(target) + os.link 失败 + exists(src) + exists(dst) + rename
+ isfile(.xmp) 共 6 次网络操作，141 个文件需数分钟。优化为：
- 去掉逐文件 exists(target) 预检、exists(src) 预检，sidecar 由目录索引判定；
- 记住目录不支持硬链接，不再逐文件白跑 os.link；
- 批量改名任务并发提交到全局 io_pool（上限 6），隐藏网络往返延迟。
"""

import os
import threading
import time

import pytest

import ui.date_tab as dt
import utils.cleanup_utils as cu
import utils.exif_utils as eu
from config import MAX_THREAD_WORKERS
from models.media_file import FileStatus


class _Var:
    def __init__(self, value=None):
        self.value = value
        self._lock = threading.Lock()

    def get(self):
        return self.value

    def set(self, v):
        with self._lock:
            self.value = v


def _clear_registries(monkeypatch):
    monkeypatch.setattr(cu, '_protected_backup_paths', set())
    monkeypatch.setattr(eu, '_PENDING_RESTORES', {})


class _App:
    def __init__(self, root=None):
        self.root = root
        self.threads = []

    def acquire_processing(self):
        return True

    def release_processing(self):
        pass

    def register_thread(self, t):
        self.threads.append(t)

    def post_to_ui(self, fn):
        fn()


class _Tab:
    pass


def _make_tab(monkeypatch, tmp_path, names):
    _clear_registries(monkeypatch)
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.rename_prefix = _Var('')
    tab.rename_suffix = _Var('')
    tab._processing = False
    tab._scanning = False
    tab.app = _App()
    tab.status_var = _Var('')
    tab.progress_var = _Var(0)
    tab._last_scan_folder = ''
    tab._set_ui_processing_state = lambda disabled: None
    tab._append_log = lambda s: None
    logs = []
    tab._log_capture = logs
    entries = sorted(names)
    tab._dir_entries_cache = {
        str(tmp_path): dt._make_dir_entries(entries)}
    files = []
    for i, n in enumerate(names):
        p = tmp_path / n
        p.write_bytes(b'x')
        fi = {
            'path': str(p),
            'filename': n,
            'original_date': f'2024-01-01 00:00:{i:02d}',
            'status': FileStatus.PENDING_RENAME,
        }
        files.append(fi)
    tab.files_to_process = files
    tab._apply_rename_results = lambda items: [
        fi.update(path=t, filename=nm) for fi, t, nm in items]
    monkeypatch.setattr(dt.messagebox, 'askyesno', lambda *a, **k: True)
    monkeypatch.setattr(dt.messagebox, 'showinfo', lambda *a, **k: None)
    monkeypatch.setattr(dt.messagebox, 'showwarning', lambda *a, **k: None)
    return tab, files


def _run_batch(tab, files):
    path_to_file = {f['path']: f for f in files}
    tab._batch_rename_items([], path_to_file, files=list(files))
    for t in list(tab.app.threads):
        t.join(timeout=10)
        assert not t.is_alive(), '批量重命名线程未按时结束'


# ---------------------------------------------------------------------------
# R31-1 批量重命名并发执行（受 io_pool 上限约束）
# ---------------------------------------------------------------------------

def test_batch_rename_runs_concurrently_within_pool_limit(tmp_path, monkeypatch):
    names = [f'a{i}.jpg' for i in range(12)]
    tab, files = _make_tab(monkeypatch, tmp_path, names)
    lock = threading.Lock()
    active = {'now': 0, 'max': 0}
    real_rename = os.rename

    def slow_rename(src, dst):
        with lock:
            active['now'] += 1
            active['max'] = max(active['max'], active['now'])
        time.sleep(0.05)
        real_rename(src, dst)
        with lock:
            active['now'] -= 1

    monkeypatch.setattr(dt, '_no_clobber_rename', slow_rename)
    _run_batch(tab, files)

    assert active['max'] >= 2, '批量重命名应并发执行（串行则 max=1）'
    assert active['max'] <= MAX_THREAD_WORKERS
    for orig, f in zip(names, files):
        base = os.path.basename(f['path'])
        assert base.startswith('2024-01-01_00-00-')
        assert not (tmp_path / orig).exists()
        assert (tmp_path / base).exists()


# ---------------------------------------------------------------------------
# R31-2 批量重命名不再逐文件 exists(target) 预检、不逐文件 isfile(.xmp)
# ---------------------------------------------------------------------------

def test_batch_rename_no_per_file_exists_or_sidecar_stat(tmp_path, monkeypatch):
    names = [f'b{i}.jpg' for i in range(8)]
    tab, files = _make_tab(monkeypatch, tmp_path, names)
    # 目录索引已包含全部文件名，且无 .xmp sidecar
    def _forbidden(*a, **k):
        raise AssertionError('批量重命名不应逐文件 exists/isfile')

    monkeypatch.setattr(dt.os.path, 'exists', _forbidden)
    monkeypatch.setattr(dt.os.path, 'isfile', _forbidden)
    # 本地 APFS 支持硬链接路径（不依赖 exists）
    _run_batch(tab, files)

    for f in files:
        base = os.path.basename(f['path'])
        assert base.startswith('2024-01-01_00-00-')
        assert (tmp_path / base).is_file()


def test_batch_rename_moves_existing_sidecar(tmp_path, monkeypatch):
    names = ['c0.NEF']
    tab, files = _make_tab(monkeypatch, tmp_path, names)
    (tmp_path / 'c0.NEF.xmp').write_text('<xmp/>', encoding='utf-8')
    # 把 sidecar 写进目录索引（真实扫描会列出它）
    exact, lower = tab._dir_entries_cache[str(tmp_path)]
    exact.add('c0.NEF.xmp')
    lower.add('c0.nef.xmp')
    _run_batch(tab, files)

    new_path = files[0]['path']
    assert new_path.endswith('2024-01-01_00-00-00.NEF')
    assert os.path.isfile(new_path + '.xmp')
    assert not os.path.exists(str(tmp_path / 'c0.NEF.xmp'))


# ---------------------------------------------------------------------------
# R31-3 不支持硬链接的目录只探测一次 os.link
# ---------------------------------------------------------------------------

@pytest.mark.skipif(os.name == 'nt',
                    reason='Windows 走 os.rename 分支，不经过 os.link')
def test_hardlink_unsupported_probed_once_per_dir(tmp_path, monkeypatch):
    calls = []

    def fake_link(src, dst):
        calls.append((src, dst))
        raise OSError(45, 'Operation not supported')

    monkeypatch.setattr(dt.os, 'link', fake_link)
    a = tmp_path / 'a.bin'
    b = tmp_path / 'b.bin'
    a.write_bytes(b'a')
    b.write_bytes(b'b')
    dst_a = tmp_path / 'a2.bin'
    dst_b = tmp_path / 'b2.bin'
    dt._no_clobber_rename(str(a), str(dst_a))
    dt._no_clobber_rename(str(b), str(dst_b))

    assert len(calls) == 1, '同目录第二次改名不应再尝试 os.link'
    assert dst_a.exists() and dst_b.exists()
    assert not a.exists() and not b.exists()
    assert str(tmp_path) in dt._LINK_UNSUPPORTED_DIRS


def test_no_clobber_rename_link_success_path_runs_once(tmp_path, monkeypatch):
    calls = []

    def fake_link(src, dst):
        calls.append((src, dst))
        raise FileNotFoundError(2, 'No such file or directory')

    monkeypatch.setattr(dt.os, 'link', fake_link)
    src = str(tmp_path / 'missing.jpg')
    try:
        dt._no_clobber_rename(src, str(tmp_path / 'out.jpg'))
    except FileNotFoundError:
        pass
    else:
        raise AssertionError('源缺失应抛 FileNotFoundError')
    # 源缺失不能把目录误标为“不支持硬链接”
    assert str(tmp_path) not in dt._LINK_UNSUPPORTED_DIRS


# ---------------------------------------------------------------------------
# R31-4 并发安全：不覆盖既有文件、同目标名自动编号、单项失败不影响其它项
# ---------------------------------------------------------------------------

def test_batch_rename_does_not_overwrite_existing_target(tmp_path, monkeypatch):
    names = ['a.jpg']
    tab, files = _make_tab(monkeypatch, tmp_path, names)
    existing = tmp_path / '2024-01-01_00-00-00.jpg'
    existing.write_bytes(b'EXISTING')
    exact, lower = tab._dir_entries_cache[str(tmp_path)]
    exact.add(existing.name)
    lower.add(existing.name.lower())
    # 源文件内容用于区分
    (tmp_path / 'a.jpg').write_bytes(b'SOURCE')

    _run_batch(tab, files)

    assert existing.read_bytes() == b'EXISTING', '已存在目标文件必须原样保留'
    assert files[0]['path'].endswith('2024-01-01_00-00-00_001.jpg')
    assert (tmp_path / '2024-01-01_00-00-00_001.jpg').read_bytes() == b'SOURCE'


def test_batch_rename_same_timestamp_parallel_unique_and_intact(
        tmp_path, monkeypatch):
    names = ['a.jpg', 'b.jpg']
    tab, files = _make_tab(monkeypatch, tmp_path, names)
    # 两个文件同一拍摄秒：目标名冲突需自动编号；内容各自保留
    (tmp_path / 'a.jpg').write_bytes(b'CONTENT-A')
    (tmp_path / 'b.jpg').write_bytes(b'CONTENT-B')
    for fi in files:
        fi['original_date'] = '2024-01-01 00:00:00'

    _run_batch(tab, files)

    targets = [os.path.basename(f['path']) for f in files]
    assert len(set(targets)) == 2, '同秒文件必须得到不同的目标名'
    assert targets[0] == '2024-01-01_00-00-00.jpg'
    assert targets[1] == '2024-01-01_00-00-00_001.jpg'
    assert (tmp_path / targets[0]).read_bytes() == b'CONTENT-A'
    assert (tmp_path / targets[1]).read_bytes() == b'CONTENT-B'
    assert not (tmp_path / 'a.jpg').exists()
    assert not (tmp_path / 'b.jpg').exists()


def test_batch_rename_one_failure_keeps_other_results(tmp_path, monkeypatch):
    names = ['a0.jpg', 'a1.jpg']
    tab, files = _make_tab(monkeypatch, tmp_path, names)
    logs = []
    tab._append_log = lambda s: logs.append(s)
    warnings = []
    monkeypatch.setattr(dt, 'log_warning', lambda m: warnings.append(m))
    bad_src = str(tmp_path / 'a0.jpg')
    real_rename = os.rename

    def flaky_rename(src, dst):
        if src == bad_src:
            raise PermissionError('permission denied')
        real_rename(src, dst)

    monkeypatch.setattr(dt, '_no_clobber_rename', flaky_rename)
    _run_batch(tab, files)

    # 失败项保持原路径、不被标记为已重命名
    assert files[0]['path'] == str(tmp_path / 'a0.jpg')
    assert (tmp_path / 'a0.jpg').exists()
    # 其它项正常完成
    assert (tmp_path / os.path.basename(files[1]['path'])).exists()
    assert not (tmp_path / 'a1.jpg').exists()
    assert any('重命名失败' in s for s in logs)
    assert any('permission denied' in w for w in warnings)
