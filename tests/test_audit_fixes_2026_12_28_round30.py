"""日期页批量重命名主线程卡死修复回归测试（2026-12-28 第三十轮）

背景：SMB 网络盘上 os.path.realpath 需逐级 lstat，实测单次 2.7~4.4 秒；
os.listdir 单次 0.8~6.4 秒。批量重命名点击后主线程逐文件调用
is_protected_backup_path / has_pending_restore（各自内部 realpath），再用
新建的空缓存调用 _gen_new_name（触发每目录 os.listdir），选中几十个文件
即可冻结界面数分钟，期间日志无任何记录。
"""

import os

import ui.date_tab as dt
import utils.cleanup_utils as cu
import utils.exif_utils as eu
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

    def exists(self, item):
        return True

    def item(self, item, option=None, **kwargs):
        return ('',) * 7

    def index(self, item):
        return 0


def _clear_registries(monkeypatch):
    """隔离进程级保护/待恢复登记表为空，避免其它用例残留影响。"""
    monkeypatch.setattr(cu, '_protected_backup_paths', set())
    monkeypatch.setattr(eu, '_PENDING_RESTORES', {})


def _count_realpath(monkeypatch):
    calls = []
    orig = os.path.realpath

    def _spy(p, *a, **k):
        calls.append(p)
        return orig(p, *a, **k)

    monkeypatch.setattr(os.path, 'realpath', _spy)
    return calls


# ---------------------------------------------------------------------------
# R30-1 保护/待恢复登记表为空时不得对路径调用 realpath
# ---------------------------------------------------------------------------

def test_is_protected_backup_path_skips_realpath_when_empty(tmp_path, monkeypatch):
    _clear_registries(monkeypatch)
    calls = _count_realpath(monkeypatch)
    p = str(tmp_path / 'IMG_0001.JPG')
    assert cu.is_protected_backup_path(p) is False
    assert calls == []


def test_has_pending_restore_skips_realpath_when_empty(tmp_path, monkeypatch):
    _clear_registries(monkeypatch)
    calls = _count_realpath(monkeypatch)
    p = str(tmp_path / 'IMG_0001.JPG')
    assert eu.has_pending_restore(p) is False
    assert calls == []


def test_registries_still_match_when_non_empty(tmp_path, monkeypatch):
    _clear_registries(monkeypatch)
    p = str(tmp_path / 'IMG_0001.JPG')
    other = str(tmp_path / 'IMG_0002.JPG')
    try:
        cu.protect_backup_path(p)
        assert cu.is_protected_backup_path(p) is True
        assert cu.is_protected_backup_path(other) is False
        eu._register_pending_restore(p, '', '')
        assert eu.has_pending_restore(p) is True
        assert eu.has_pending_restore(other) is False
    finally:
        cu.unprotect_backup_path(p)
        eu._drop_pending_restore(eu._restore_key(p))
    assert cu.is_protected_backup_path(p) is False
    assert eu.has_pending_restore(p) is False


# ---------------------------------------------------------------------------
# R30-2 批量重命名预检复用扫描目录索引，主线程零 SMB 访问
# ---------------------------------------------------------------------------

def _make_batch_tab(monkeypatch, dir_entries=None):
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.rename_prefix = _Var('')
    tab.rename_suffix = _Var('')
    tab._processing = False
    tab._scanning = False
    tab.app = type('_App', (), {'root': None})()
    if dir_entries is not None:
        tab._dir_entries_cache = dir_entries
    return tab


def test_batch_rename_precheck_reuses_dir_index_without_disk_calls(
        tmp_path, monkeypatch):
    _clear_registries(monkeypatch)
    tab = _make_batch_tab(
        monkeypatch,
        {str(tmp_path): dt._make_dir_entries(['2024-01-01_00-00-00.jpg'])},
    )
    fi = {
        'path': str(tmp_path / 'a.jpg'),
        'filename': 'a.jpg',
        'original_date': '2024-01-01 00:00:00',
        'status': FileStatus.PENDING_RENAME,
    }
    fi2 = dict(fi, path=str(tmp_path / 'b.jpg'), filename='b.jpg')

    realpath_calls = _count_realpath(monkeypatch)

    def _forbidden(*a, **k):
        raise AssertionError('主线程批量重命名不应访问网络盘')

    monkeypatch.setattr(dt.os, 'listdir', _forbidden)
    monkeypatch.setattr(dt.os.path, 'exists', _forbidden)
    monkeypatch.setattr(dt.messagebox, 'showinfo',
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError('应生成可重命名项')))

    class _Stop(Exception):
        pass

    def _stop(*a, **k):
        raise _Stop()

    monkeypatch.setattr(dt.messagebox, 'askyesno', _stop)
    try:
        dt.DateTab._batch_rename_items(tab, [], {}, files=[fi, fi2])
    except _Stop:
        pass
    else:
        raise AssertionError('应到达确认对话框')
    assert realpath_calls == []
    # 持久目录索引不能被本轮预留名污染
    assert '2024-01-01_00-00-00_001.jpg' not in tab._dir_entries_cache[str(tmp_path)][0]


def test_batch_rename_skips_item_without_parseable_date(tmp_path, monkeypatch):
    _clear_registries(monkeypatch)
    tab = _make_batch_tab(monkeypatch, {})
    fi = {
        'path': str(tmp_path / 'a.jpg'),
        'filename': 'a.jpg',
        'original_date': None,
        'status': FileStatus.PENDING_RENAME,
    }
    shown = []
    monkeypatch.setattr(dt.messagebox, 'showinfo',
                        lambda *a, **k: shown.append(a))
    monkeypatch.setattr(dt.messagebox, 'askyesno',
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError('无有效目标名不应进入确认')))
    dt.DateTab._batch_rename_items(tab, [], {}, files=[fi])
    assert shown, '应提示没有需要重命名的项'


# ---------------------------------------------------------------------------
# R30-3 预览重建复用持久目录索引，改名后同步索引
# ---------------------------------------------------------------------------

def test_repeated_preview_reuses_persistent_dir_index(tmp_path, monkeypatch):
    (tmp_path / '2024-01-01_00-00-00.jpg').write_bytes(b'x')
    tab = _make_batch_tab(monkeypatch)
    tab.date_tree = _FakeTree()
    tab.operation_mode = _Var('rename_file')
    tab.rename_prefix = _Var('')
    tab.rename_suffix = _Var('')
    tab.date_sort_column = None
    tab.date_sort_reverse = False
    tab._name_exists_cache = None
    tab._pending_preview_dir_entries = {
        str(tmp_path): dt._make_dir_entries(['2024-01-01_00-00-00.jpg'])}
    tab.files_to_process = [
        {
            'path': str(tmp_path / f'{n}.jpg'),
            'filename': f'{n}.jpg',
            'original_date': '2024-01-01 00:00:00',
            'new_date': None,
            'status': FileStatus.PENDING_RENAME,
        }
        for n in ('a', 'b')
    ]

    def _forbidden(*a, **k):
        raise AssertionError('预览不应再访问磁盘')

    monkeypatch.setattr(dt.os, 'listdir', _forbidden)
    monkeypatch.setattr(dt.os.path, 'exists', _forbidden)
    dt.DateTab._update_preview(tab)
    # 第二次预览（无 pending entries，模拟处理完成后刷新/切换模式）
    tab.date_tree.rows.clear()
    dt.DateTab._update_preview(tab)
    assert [row[4] for row in tab.date_tree.rows] == [
        '2024-01-01_00-00-00_001.jpg',
        '2024-01-01_00-00-00_002.jpg',
    ]


def test_apply_rename_results_updates_persistent_dir_index(
        tmp_path, monkeypatch):
    tab = _make_batch_tab(
        monkeypatch,
        {str(tmp_path): dt._make_dir_entries(['old.jpg', 'keep.jpg'])},
    )
    tab.date_tree = _FakeTree()
    tab.operation_mode = _Var('rename_file')
    tab.rename_prefix = _Var('')
    tab.rename_suffix = _Var('')
    tab.date_sort_column = None
    tab.date_sort_reverse = False
    old_path = str(tmp_path / 'old.jpg')
    new_path = str(tmp_path / '2024-01-01_00-00-00.jpg')
    fi = {
        'path': old_path,
        'filename': 'old.jpg',
        'original_date': '2024-01-01 00:00:00',
        'new_date': None,
        'status': FileStatus.MANUALLY_RENAMED,
        'manual_rename': True,
    }
    tab.files_to_process = [fi]

    def _forbidden(*a, **k):
        raise AssertionError('改名收尾不应访问磁盘')

    monkeypatch.setattr(dt.os, 'listdir', _forbidden)
    monkeypatch.setattr(dt.os.path, 'exists', _forbidden)
    dt.DateTab._apply_rename_results(tab, [(fi, new_path,
                                            '2024-01-01_00-00-00.jpg')])
    exact, lower = tab._dir_entries_cache[str(tmp_path)]
    assert 'old.jpg' not in exact and 'old.jpg' not in lower
    assert '2024-01-01_00-00-00.jpg' in exact
    assert '2024-01-01_00-00-00.jpg' in lower
    assert 'keep.jpg' in exact
    assert fi['path'] == new_path


# ---------------------------------------------------------------------------
# R30-4 右键菜单快照线性构建（不再 O(sel×N) 扫描 / dict 深比较去重）
# ---------------------------------------------------------------------------

class _CountingList(list):
    def __init__(self, items):
        super().__init__(items)
        self.iter_count = 0

    def __iter__(self):
        self.iter_count += 1
        return super().__iter__()


class _MenuTree:
    def __init__(self, rows):
        self.rows = rows

    def identify_row(self, y):
        return 'i1'

    def selection(self):
        return list(self.rows.keys())

    def item(self, iid, option=None):
        return self.rows[iid]


def test_context_menu_snapshot_is_linear_and_dedupes(monkeypatch):
    files = _CountingList([
        {'path': '/photos/a.jpg', 'filename': 'a.jpg'},
        {'path': '/photos/b.jpg', 'filename': 'b.jpg'},
    ])
    rows = {
        'i1': ('1', 'a.jpg', '2024-01-01 00:00:00', '', '', '待重命名', '',
               '1.0 KB', '/photos/a.jpg'),
        'i2': ('2', 'b.jpg', '2024-01-01 00:00:00', '', '', '待重命名', '',
               '1.0 KB', '/photos/b.jpg'),
    }
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.date_tree = _MenuTree(rows)
    tab.files_to_process = files
    captured = {}

    def _fake_batch(sel, ptf, files=None):
        captured['sel'] = sel
        captured['ptf'] = ptf
        captured['files'] = files

    tab._batch_rename_items = _fake_batch
    menus = []

    class _FakeMenu:
        def __init__(self, parent, tearoff=0):
            self.commands = {}
            menus.append(self)

        def add_command(self, label=None, command=None):
            self.commands[label] = command

        def add_separator(self):
            pass

        def tk_popup(self, x, y):
            pass

        def grab_release(self):
            pass

    monkeypatch.setattr(dt.tk, 'Menu', _FakeMenu)
    event = type('E', (), {'y': 5, 'x_root': 10, 'y_root': 20})()
    dt.DateTab._show_context_menu(tab, event)

    assert files.iter_count == 1, '应只遍历一次 files_to_process 建索引'
    cmd = menus[0].commands[dt._("批量重命名文件")]
    cmd()
    assert captured['sel'] == ['i1', 'i2']
    assert captured['ptf']['/photos/a.jpg'] is files[0]
    assert captured['ptf']['/photos/b.jpg'] is files[1]
    assert captured['files'] == files


# ---------------------------------------------------------------------------
# R30-5 硬链接回退路径源文件缺失必须报错而非静默成功
# ---------------------------------------------------------------------------

def test_no_clobber_rename_missing_source_raises(tmp_path, monkeypatch):
    src = str(tmp_path / 'missing.jpg')
    dst = str(tmp_path / 'target.jpg')
    monkeypatch.setattr(dt.os, 'link',
                        lambda *a, **k: (_ for _ in ()).throw(
                            OSError('hardlink unsupported')))
    try:
        dt._no_clobber_rename(src, dst)
    except FileNotFoundError:
        pass
    else:
        raise AssertionError('源文件不存在应抛 FileNotFoundError')


def test_no_clobber_rename_fallback_still_renames_existing_source(
        tmp_path, monkeypatch):
    src = tmp_path / 'src.jpg'
    dst = tmp_path / 'dst.jpg'
    src.write_bytes(b'x')
    monkeypatch.setattr(dt.os, 'link',
                        lambda *a, **k: (_ for _ in ()).throw(
                            OSError('hardlink unsupported')))
    dt._no_clobber_rename(str(src), str(dst))
    assert dst.exists() and not src.exists()
