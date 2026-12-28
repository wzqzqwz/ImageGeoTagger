"""日期页扫描/预览卡死修复回归测试（2026-12-28 第二十八轮）

背景：日期页「扫描文件」完成后主线程重建预览时，重命名模式会为每个
文件调用 os.path.exists 判断目标名是否存在。选中的是 SMB 网络盘大目录
时每个候选名都要一次网络 stat（冲突重名时还会连续 stat 多个候选），
主线程长时间卡在 stat 系统调用里，界面冻结、状态栏停在「正在扫描文件...」。
"""

import os
import threading
from datetime import datetime

import ui.date_tab as dt
from models.media_file import FileStatus


class _Var:
    def __init__(self, value=None):
        self.value = value

    def get(self):
        return self.value

    def set(self, v):
        self.value = v


class _FakeTree:
    def __init__(self):
        self.rows = []
        self._next = 0

    def get_children(self):
        return []

    def delete(self, *items):
        pass

    def insert(self, parent, index, values=None, **kwargs):
        self._next += 1
        self.rows.append(values)
        return f'I{self._next}'


def _make_preview_tab(mode='rename_file', pending_dir_entries=None):
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.date_tree = _FakeTree()
    tab.operation_mode = _Var(mode)
    tab.rename_prefix = _Var('')
    tab.rename_suffix = _Var('')
    tab.date_sort_column = None
    tab.date_sort_reverse = False
    tab.files_to_process = []
    tab._name_exists_cache = None
    tab._pending_preview_dir_entries = pending_dir_entries
    return tab


def test_preview_rename_uses_scan_dir_index_without_any_stat(tmp_path, monkeypatch):
    """扫描阶段已提供目录索引时，预览全程不应调用 stat/listdir。"""
    (tmp_path / '2024-01-01_00-00-00.jpg').write_bytes(b'x')
    tab = _make_preview_tab(
        pending_dir_entries={
            str(tmp_path): dt._make_dir_entries(['2024-01-01_00-00-00.jpg'])})
    tab.files_to_process = [
        {
            'path': str(tmp_path / 'a.jpg'),
            'filename': 'a.jpg',
            'original_date': '2024-01-01 00:00:00',
            'new_date': None,
            'status': FileStatus.PENDING_RENAME,
        },
        {
            'path': str(tmp_path / 'b.jpg'),
            'filename': 'b.jpg',
            'original_date': '2024-01-01 00:00:00',
            'new_date': None,
            'status': FileStatus.PENDING_RENAME,
        },
    ]

    def _forbidden(*a, **k):
        raise AssertionError('预览不应再逐文件访问磁盘')

    monkeypatch.setattr(dt.os.path, 'exists', _forbidden)
    monkeypatch.setattr(dt.os, 'listdir', _forbidden)
    dt.DateTab._update_preview(tab)

    # 已存在的目标名加 _001；批内第二个文件再冲突时递增到 _002
    assert [row[4] for row in tab.date_tree.rows] == [
        '2024-01-01_00-00-00_001.jpg',
        '2024-01-01_00-00-00_002.jpg',
    ]
    assert tab._pending_preview_dir_entries is None


def test_preview_without_seed_lists_dir_once_instead_of_stat_per_file(
        tmp_path, monkeypatch):
    """没有扫描预置索引时，同目录只 listdir 一次，候选名用集合查询。"""
    (tmp_path / '2024-01-01_00-00-00.jpg').write_bytes(b'x')
    (tmp_path / 'other.txt').write_bytes(b'x')
    tab = _make_preview_tab()
    tab.files_to_process = [
        {
            'path': str(tmp_path / f'{n}.jpg'),
            'filename': f'{n}.jpg',
            'original_date': '2024-01-01 00:00:00',
            'new_date': None,
            'status': FileStatus.PENDING_RENAME,
        }
        for n in ('a', 'b', 'c')
    ]

    real_listdir = os.listdir
    calls = []

    def _counting_listdir(path):
        calls.append(path)
        return real_listdir(path)

    def _forbidden_exists(*a, **k):
        raise AssertionError('不应逐文件调用 os.path.exists')

    monkeypatch.setattr(dt.os, 'listdir', _counting_listdir)
    monkeypatch.setattr(dt.os.path, 'exists', _forbidden_exists)
    dt.DateTab._update_preview(tab)

    assert calls == [str(tmp_path)]
    assert [row[4] for row in tab.date_tree.rows] == [
        '2024-01-01_00-00-00_001.jpg',
        '2024-01-01_00-00-00_002.jpg',
        '2024-01-01_00-00-00_003.jpg',
    ]


def test_scan_thread_passes_dir_entries_to_preview_for_rename_mode(
        tmp_path, monkeypatch):
    """rename 模式扫描后把目录文件名清单交给预览回调。"""
    (tmp_path / 'photo.jpg').write_bytes(b'x')
    monkeypatch.setattr(dt, 'log_exc', lambda *a, **k: '')
    monkeypatch.setattr(dt, 'log_warning', lambda *a, **k: '')
    monkeypatch.setattr(dt, 'schedule_folder_cleanup', lambda *a, **k: None)
    monkeypatch.setattr(dt, 'get_existing_datetime',
                        lambda *a, **k: datetime(2024, 1, 1, 0, 0, 0))
    monkeypatch.setattr(dt, 'get_file_creation_datetime', lambda *a, **k: None)

    class _App:
        def __init__(self):
            self.root = None

        def post_to_ui(self, fn):
            fn()

        def release_processing(self):
            pass

    tab = dt.DateTab.__new__(dt.DateTab)
    tab.app = _App()
    tab.status_var = _Var()
    tab.progress_var = _Var()
    tab.files_to_process = []
    tab._append_log = lambda s: None
    tab._set_ui_processing_state = lambda disabled: None
    seen = {}
    tab._update_preview = lambda: seen.setdefault(
        'entries', getattr(tab, '_pending_preview_dir_entries', None))

    dt.DateTab._scan_thread(tab, str(tmp_path), 'rename_file', False, True)

    entries = seen.get('entries')
    assert entries is not None
    exact, lower = entries[str(tmp_path)]
    assert 'photo.jpg' in exact and 'photo.jpg' in lower

    # 非 rename 模式不预置（避免无谓持有大目录清单）
    tab2 = dt.DateTab.__new__(dt.DateTab)
    tab2.app = _App()
    tab2.status_var = _Var()
    tab2.progress_var = _Var()
    tab2.files_to_process = []
    tab2._append_log = lambda s: None
    tab2._set_ui_processing_state = lambda disabled: None
    seen2 = {}
    tab2._update_preview = lambda: seen2.setdefault(
        'entries', getattr(tab2, '_pending_preview_dir_entries', 'missing'))
    dt.DateTab._scan_thread(tab2, str(tmp_path), 'change_date', False, True)
    assert seen2.get('entries') is None


def test_batch_rename_uses_shared_exists_cache(tmp_path, monkeypatch):
    """批量重命名预计算也共用存在性索引，不再逐文件 stat。"""
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.rename_prefix = _Var('')
    tab.rename_suffix = _Var('')
    tab._processing = False
    tab._scanning = False
    tab.app = type('_App', (), {'root': None})()
    fi = {
        'path': str(tmp_path / 'a.jpg'),
        'filename': 'a.jpg',
        'original_date': '2024-01-01 00:00:00',
        'status': FileStatus.PENDING_RENAME,
    }

    monkeypatch.setattr(dt.messagebox, 'showinfo',
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError('应生成可重命名项')))
    captured = {}

    class _Stop(Exception):
        pass

    def _fake_askyesno(*a, **k):
        raise _Stop()

    monkeypatch.setattr(dt.messagebox, 'askyesno', _fake_askyesno)
    monkeypatch.setattr(dt.os.path, 'exists',
                        lambda p: (_ for _ in ()).throw(
                            AssertionError('不应逐文件 os.path.exists')))

    real_listdir = os.listdir
    calls = []

    def _counting_listdir(p):
        calls.append(p)
        return real_listdir(p)

    monkeypatch.setattr(dt.os, 'listdir', _counting_listdir)
    try:
        dt.DateTab._batch_rename_items(
            tab, [], {}, files=[fi, dict(fi, path=str(tmp_path / 'b.jpg'),
                                         filename='b.jpg')])
    except _Stop:
        captured['reached_confirm'] = True
    assert captured.get('reached_confirm') is True
    assert calls == [str(tmp_path)]
