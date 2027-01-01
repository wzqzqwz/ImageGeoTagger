"""第七十一轮全面审核（跨平台专项）确认问题的回归测试（R71-1～R71-6、O-1）

- R71-1：POSIX 宿主导入 Windows 导出的 .igtscan（反斜杠/盘符/UNC 路径）时，
  relocate_scan_result_paths 按宿主 os.path 判绝对路径全部跳过、重定位失效且
  无告警；修复后按 ntpath 求相对段并在宿主候选目录中做目录级匹配与告警。
- R71-2：按顺序播放窗口缩放触发 _reload_for_resize → _show_index 重复通知
  on_change，把结果列表/日期预览里用户手动选中的其它项拉回当前播放项。
- R71-3：日期页 _on_slideshow_change 每次切换全表扫描 Treeview 找路径；
  修复后优先查 path→iid 索引（失效自动回退扫描并修复索引），索引在预览
  重建/排序/单行刷新时同步维护。
- R71-4：SlideshowWindow 构造器接线（on_change 形参 → 首次 _show_index 通知
  首项）与 Windows 风格路径隐藏列的选中同步无测试覆盖。
- R71-5：Windows 上 os.kill(pid, 0) 会 TerminateProcess 目标进程，
  _pid_is_alive 必须改用 WinAPI。
- R71-6：README 功能说明补充播放切换时自动选中当前项。
- O-1：onefile 打包下 get_app_dir() 为 _MEIPASS，原逻辑把 _MEIPASS 父目录
  （Linux 为 /tmp）及其 exiftool 子目录当作内置工具位置搜索。
"""

import os
import sys

import pytest

import ui.slideshow as sw
import ui.date_tab as dt
from ui.date_tab import _ROW_PATH_INDEX, _ROW_VALUE_COUNT
from models.media_file import FileStatus


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _Var:
    def __init__(self, value=None):
        self.value = value

    def get(self):
        return self.value

    def set(self, v):
        self.value = v


class _Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, index, path):
        self.calls.append((index, path))


# ---------------------------------------------------------------------------
# R71-1：POSIX 宿主重定位 Windows 风格 .igtscan 记录
# ---------------------------------------------------------------------------

@pytest.mark.skipif(os.name == 'nt', reason='POSIX 宿主导入 Windows 导出场景；Windows 同系统分支由 R68 覆盖')
def test_r71_1_posix_host_relocates_windows_and_unc_records(tmp_path):
    from services import scan_result_service as srs
    from utils.i18n import _

    target = tmp_path / 'moved' / 'Photos'
    (target / 'sub').mkdir(parents=True)
    (target / 'a.jpg').write_bytes(b'x')
    (target / 'sub' / 'b.jpg').write_bytes(b'x')
    scan = str(tmp_path / 'moved' / 'result.igtscan')

    paths = [
        'D:\\Photos\\a.jpg',
        'd:/photos/SUB/B.JPG',
        '\\\\nas\\share\\Photos\\c.jpg',
        'D:\\Photos\\missing.jpg',
    ]
    out, info = srs.relocate_scan_result_paths(paths, 'D:\\Photos', scan)
    assert out[0] == os.path.join(str(target), 'a.jpg')
    # 真实大小写从目录列举结果回填
    assert out[1] == os.path.join(str(target), 'sub', 'b.jpg')
    # UNC 记录不属于 D:\Photos（跨挂载点）：跳过、不重定位也不计入 stale
    assert out[2] == '\\\\nas\\share\\Photos\\c.jpg'
    assert out[3] == 'D:\\Photos\\missing.jpg'
    assert info['rebased_count'] == 2
    assert info['stale_count'] == 1

    notice = srs.format_relocation_notice(info)
    assert _('导入时已按新目录重定位 {0} 条文件路径，目标目录: ').format(2) + \
        str(tmp_path / 'moved') in notice
    assert _('注意：原扫描文件夹不存在，仍有 {0} 条记录沿用原路径，写入前请确认目录是否正确').format(1) in notice

    # UNC 导出的记录在 UNC source_folder 下同样可重定位
    unc_paths = ['\\\\nas\\share\\Photos\\a.jpg', '\\\\nas\\share\\Photos\\zz.jpg']
    out2, info2 = srs.relocate_scan_result_paths(unc_paths, '\\\\nas\\share\\Photos', scan)
    assert out2[0] == os.path.join(str(target), 'a.jpg')
    assert out2[1] == unc_paths[1]
    assert info2['rebased_count'] == 1 and info2['stale_count'] == 1


@pytest.mark.skipif(os.name == 'nt', reason='POSIX 宿主导入 Windows 导出场景；Windows 同系统分支由 R68 覆盖')
def test_r71_1_posix_host_windows_scan_without_candidate_warns(tmp_path):
    from services import scan_result_service as srs
    from utils.i18n import _

    scan_dir = tmp_path / 'moved'
    scan_dir.mkdir()
    scan = str(scan_dir / 'result.igtscan')
    paths = ['D:\\Photos\\a.jpg', 'D:\\Photos\\b.jpg']
    out, info = srs.relocate_scan_result_paths(paths, 'D:\\Photos', scan)
    assert out == paths
    assert info['rebased_count'] == 0
    assert info['stale_count'] == 2
    notice = srs.format_relocation_notice(info)
    assert _('注意：原扫描文件夹不存在，仍有 {0} 条记录沿用原路径，写入前请确认目录是否正确').format(2) in notice
    # 无匹配时不能返回空提示（用户需要知道旧路径已失效）
    assert notice.strip() != ''


# ---------------------------------------------------------------------------
# R71-2：缩放重载不重复通知 on_change
# ---------------------------------------------------------------------------

class _VarLabel:
    def __init__(self):
        self.value = None

    def set(self, v):
        self.value = v


def _make_show_slideshow(paths, index=0, on_change=None):
    sl = sw.SlideshowWindow.__new__(sw.SlideshowWindow)
    sl._closed = False
    sl.paths = list(paths)
    sl.total = len(paths)
    sl.index = index
    sl._load_token = 0
    sl._header_var = _VarLabel()
    sl._base_title = ''
    sl.window = type('W', (), {'title': lambda self, *a, **k: None})()
    sl._cancel_timer = lambda: None
    sl._display_size = lambda: (100, 100)
    sl._photo = object()
    sl._active_token = 1
    sl._pending_index = None
    sl._on_change = on_change
    return sl


def test_r71_2_resize_reload_does_not_renotify_same_item():
    rec = _Recorder()
    sl = _make_show_slideshow(
        ['/p/a.jpg', '/p/b.jpg', '/p/c.jpg'], index=1, on_change=rec)
    sl._loaded_size = (100, 100)
    sl._resize_job = None
    sl._display_size = lambda: (50, 50)
    sl._reload_for_resize()
    assert rec.calls == [(1, '/p/b.jpg')]

    sl._loaded_size = (50, 50)
    sl._display_size = lambda: (60, 60)
    sl._reload_for_resize()
    assert rec.calls == [(1, '/p/b.jpg')]

    # 切到其它项仍然通知；再切回原项也通知
    sl._display_size = lambda: (60, 60)
    sl._loaded_size = (60, 60)
    sl.step(1)
    assert rec.calls[-1] == (2, '/p/c.jpg')
    sl.step(-1)
    assert rec.calls[-1] == (1, '/p/b.jpg')
    assert len(rec.calls) == 3


# ---------------------------------------------------------------------------
# R71-3：日期预览 path→iid 索引
# ---------------------------------------------------------------------------

class _SpyDateTree:
    """最小可观察的日期预览树替身：记录 item('values') 读取次数。"""

    def __init__(self, paths):
        self._rows = {}
        self._order = []
        for i, p in enumerate(paths):
            values = [''] * _ROW_VALUE_COUNT
            values[0] = str(i + 1)
            values[1] = os.path.basename(p)
            values[_ROW_PATH_INDEX] = p
            iid = 'I%03d' % i
            self._rows[iid] = tuple(values)
            self._order.append(iid)
        self.item_calls = []
        self.selected = []
        self.seen = []
        self.focused = None

    def winfo_exists(self):
        return True

    def get_children(self, parent=''):
        return tuple(self._order)

    def exists(self, iid):
        return iid in self._rows

    def item(self, iid, option=None, **kwargs):
        if option == 'values':
            self.item_calls.append(iid)
        if 'values' in kwargs:
            self._rows[iid] = tuple(kwargs['values'])
            return None
        if option == 'values':
            return self._rows[iid]
        return {'values': self._rows[iid]}

    def selection_set(self, iid):
        self.selected = [iid]

    def see(self, iid):
        self.seen.append(iid)

    def focus(self, iid):
        self.focused = iid


def test_r71_3_lookup_uses_path_index_without_scanning_all_rows():
    paths = ['/p/a.jpg', '/p/b.jpg', '/p/c.jpg']
    tree = _SpyDateTree(paths)
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.date_tree = tree
    tab._date_row_index = {
        '/p/a.jpg': 'I000', '/p/b.jpg': 'I001', '/p/c.jpg': 'I002'}
    dt.DateTab._on_slideshow_change(tab, 2, '/p/c.jpg')
    assert tree.selected == ['I002']
    assert tree.seen == ['I002']
    assert tree.focused == 'I002'
    # 只读取命中行一次做校验，不遍历其它行
    assert tree.item_calls == ['I002']


def test_r71_3_stale_index_falls_back_to_scan_and_repairs():
    paths = ['/p/a.jpg', '/p/b.jpg']
    tree = _SpyDateTree(paths)
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.date_tree = tree
    # 索引指向已不存在的 iid
    tab._date_row_index = {'/p/a.jpg': 'GONE', '/p/b.jpg': 'I000'}
    dt.DateTab._on_slideshow_change(tab, 0, '/p/a.jpg')
    assert tree.selected == ['I000']
    assert tab._date_row_index.get('/p/a.jpg') == 'I000'
    # 索引指向存在但路径不匹配的 iid（行内容已变化）
    dt.DateTab._on_slideshow_change(tab, 1, '/p/b.jpg')
    assert tree.selected == ['I001']
    assert tab._date_row_index.get('/p/b.jpg') == 'I001'


class _RowsTree:
    """支持 _update_preview/_sort_tree 的最小日期预览树替身。"""

    def __init__(self):
        self.rows = {}
        self._order = []
        self._next = 0
        self.selected = []
        self.item_reads = []

    def get_children(self, parent=''):
        return list(self._order)

    def insert(self, parent, index, values=None, **kwargs):
        self._next += 1
        iid = 'I%03d' % self._next
        self.rows[iid] = tuple(values)
        self._order.append(iid)
        return iid

    def delete(self, *items):
        for it in items:
            self.rows.pop(it, None)
            if it in self._order:
                self._order.remove(it)
            if it in self.selected:
                self.selected.remove(it)

    def exists(self, iid):
        return iid in self.rows

    def item(self, iid, option=None, **kwargs):
        if 'values' in kwargs:
            self.rows[iid] = tuple(kwargs['values'])
            return None
        if option == 'values':
            self.item_reads.append(iid)
            return self.rows[iid]
        return {'values': self.rows[iid]}

    def index(self, iid):
        return self._order.index(iid)

    def selection(self):
        return tuple(self.selected)

    def selection_set(self, iid):
        self.selected = [iid]

    def selection_add(self, iid):
        self.selected.append(iid)

    def yview(self):
        return (0.0, 1.0)

    def yview_moveto(self, frac):
        pass

    def heading(self, cid, **kwargs):
        pass

    def see(self, iid):
        pass

    def focus(self, iid):
        pass

    def winfo_exists(self):
        return True


def _make_preview_tab(files):
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.date_tree = _RowsTree()
    tab.operation_mode = _Var('change_date')
    tab.rename_prefix = _Var('')
    tab.rename_suffix = _Var('')
    tab.date_sort_column = None
    tab.date_sort_reverse = False
    tab.files_to_process = files
    tab._name_exists_cache = None
    tab._pending_preview_dir_entries = None
    tab.status_var = _Var()
    tab._append_log = lambda *a, **k: None
    tab._pulse_progress = lambda *a, **k: None
    return tab


def _fi(tmp_path, name):
    return {
        'path': str(tmp_path / name),
        'filename': name,
        'original_date': '2024-01-01 00:00:00',
        'new_date': '2024-01-02 03:04:05',
        'status': FileStatus.PENDING_DATE_CHANGE,
    }


def test_r71_3_update_preview_and_sort_keep_index_in_sync(tmp_path):
    files = [_fi(tmp_path, 'b.jpg'), _fi(tmp_path, 'a.jpg')]
    tab = _make_preview_tab(files)
    dt.DateTab._update_preview(tab)
    index = tab._date_row_index
    for fi in files:
        assert index[fi['path']] == fi['_tree_id']

    dt.DateTab._sort_tree(tab, '文件名')
    for fi in files:
        assert tab._date_row_index[fi['path']] == fi['_tree_id']
        assert tab.date_tree.exists(fi['_tree_id'])

    # 排序重建后按索引直接命中，读取次数仅为校验命中行一次
    tab.date_tree.item_reads.clear()
    target = files[0]
    dt.DateTab._on_slideshow_change(tab, 0, target['path'])
    assert tab.date_tree.selected == [target['_tree_id']]
    assert tab.date_tree.item_reads == [target['_tree_id']]


# ---------------------------------------------------------------------------
# R71-4：SlideshowWindow 构造器接线与 Windows 风格路径同步
# ---------------------------------------------------------------------------

def test_r71_4_slideshow_constructor_wires_on_change_and_notifies_initial(
        monkeypatch):
    tk = pytest.importorskip('tkinter')
    try:
        root = tk.Tk()
        root.withdraw()
    except Exception as exc:
        pytest.skip(f'无可用图形显示环境: {exc!r}')
    rec = _Recorder()
    monkeypatch.setattr(
        sw.SlideshowWindow, '_start_load', lambda self, *a, **k: None)
    monkeypatch.setattr(sw.SlideshowWindow, '_poll_loaded', lambda self: None)
    try:
        win = sw.SlideshowWindow(
            root, ['/p/a.jpg', '/p/b.jpg', '/p/c.jpg'], start_index=1,
            on_change=rec)
        # 构造完成后立即通知一次首播项
        assert rec.calls == [(1, '/p/b.jpg')]
        assert win._on_change is rec
        # 缩放重载不重复通知
        win._loaded_size = (10, 10)
        win._display_size = lambda: (20, 20)
        win._resize_job = None
        win._reload_for_resize()
        assert rec.calls == [(1, '/p/b.jpg')]
        # 切换仍正常通知
        win.step(1)
        assert rec.calls[-1] == (2, '/p/c.jpg')
        win.close()
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def test_r71_4_real_treeview_sync_with_windows_style_paths():
    tk = pytest.importorskip('tkinter')
    from tkinter import ttk
    try:
        root = tk.Tk()
        root.withdraw()
    except Exception as exc:
        pytest.skip(f'无可用图形显示环境: {exc!r}')
    try:
        paths = [
            'D:\\Photos\\a b.jpg',
            '\\\\nas\\share\\Photos\\c.jpg',
            'E:\\{braces}\\d.jpg',
            '/Users/me/照片 e.jpg',
        ]
        dtree = ttk.Treeview(
            root, columns=tuple('c%d' % i for i in range(_ROW_VALUE_COUNT)),
            show='headings')
        dids = []
        for i, p in enumerate(paths):
            values = [''] * _ROW_VALUE_COUNT
            values[0] = str(i + 1)
            values[1] = os.path.basename(p.replace('\\', '/'))
            values[_ROW_PATH_INDEX] = p
            dids.append(dtree.insert('', 'end', values=tuple(values)))
        tab = dt.DateTab.__new__(dt.DateTab)
        tab.date_tree = dtree
        # 建立路径索引后逐项模拟播放切换
        tab._date_row_index = {p: iid for p, iid in zip(paths, dids)}
        for idx, p in enumerate(paths):
            dt.DateTab._on_slideshow_change(tab, idx, p)
            assert tuple(dtree.selection()) == (dids[idx],), p
            assert dtree.focus() == dids[idx]
        # 索引缺失时回退扫描仍能定位 Windows 风格路径
        tab._date_row_index = {}
        dt.DateTab._on_slideshow_change(tab, 1, paths[1])
        assert tuple(dtree.selection()) == (dids[1],)
        assert tab._date_row_index.get(paths[1]) == dids[1]
    finally:
        try:
            root.destroy()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# R71-5：Windows 进程存活检测不使用 os.kill
# ---------------------------------------------------------------------------

def test_r71_5_pid_is_alive_windows_uses_winapi_not_os_kill(monkeypatch):
    import main as main_mod
    calls = []

    def _forbidden(*_a, **_k):
        raise AssertionError(
            'os.kill(pid, 0) on Windows terminates the target process')

    monkeypatch.setattr(main_mod.os, 'name', 'nt')
    monkeypatch.setattr(main_mod.os, 'kill', _forbidden)
    monkeypatch.setattr(
        main_mod, '_pid_is_alive_windows',
        lambda pid: (calls.append(pid) or pid == 4242), raising=False)
    assert main_mod._pid_is_alive(4242) is True
    assert main_mod._pid_is_alive(4243) is False
    assert main_mod._pid_is_alive(0) is False
    assert main_mod._pid_is_alive(-5) is False
    assert main_mod._pid_is_alive('x') is False
    assert calls == [4242, 4243]


def test_r71_5_pid_is_alive_posix_keeps_signal_zero(monkeypatch):
    import main as main_mod
    if os.name == 'nt':
        pytest.skip('POSIX 分支')
    seen = []

    monkeypatch.setattr(
        main_mod.os, 'kill', lambda pid, sig: seen.append((pid, sig)))
    assert main_mod._pid_is_alive(1234) is True
    assert seen == [(1234, 0)]

    def _denied(_pid, _sig):
        raise PermissionError

    monkeypatch.setattr(main_mod.os, 'kill', _denied)
    assert main_mod._pid_is_alive(1234) is True

    def _missing(_pid, _sig):
        raise ProcessLookupError

    monkeypatch.setattr(main_mod.os, 'kill', _missing)
    assert main_mod._pid_is_alive(1234) is False


# ---------------------------------------------------------------------------
# R71-6：README 同步补充选中同步说明
# ---------------------------------------------------------------------------

def test_r71_6_readme_documents_selection_sync():
    with open(os.path.join(ROOT, 'README.md'), 'rb') as fh:
        raw = fh.read()
    # 保留 UTF-8 BOM
    assert raw.startswith(b'\xef\xbb\xbf')
    text = raw.decode('utf-8')
    date_line = [l for l in text.splitlines() if l.startswith('- **日期处理**')][0]
    gps_line = [l for l in text.splitlines() if l.startswith('- **GPS 处理（地理位置处理页）**')][0]
    assert '自动选中当前播放项' in date_line
    assert '自动选中当前播放项' in gps_line


# ---------------------------------------------------------------------------
# O-1：onefile 下不把 _MEIPASS 父目录当作 exiftool 搜索目录
# ---------------------------------------------------------------------------

def test_o1_onefile_exiftool_lookup_ignores_meipass_parent(
        monkeypatch, tmp_path):
    import config
    from utils import exif_utils as eu

    monkeypatch.setattr(eu.platform, 'system', lambda: 'Darwin')
    monkeypatch.setenv('PATH', '')
    monkeypatch.setattr(config, 'UNIX_EXIFTOOL_PATHS', [])
    meipass = tmp_path / '_MEI123'
    meipass.mkdir()
    # Linux onefile 场景：_MEIPASS 父目录即 /tmp，父目录下若有 exiftool 目录
    # （或 exiftool 可执行文件）不能被误当作内置工具
    trap_dir = tmp_path / 'exiftool'
    trap_dir.mkdir()
    trap = trap_dir / 'exiftool'
    trap.write_text('#!/bin/sh\n', encoding='utf-8')
    trap.chmod(0o755)
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    monkeypatch.setattr(sys, '_MEIPASS', str(meipass), raising=False)

    assert eu.get_exiftool_path() is None

    # 打包进 _MEIPASS 的内置 exiftool 仍应被找到
    bundled = meipass / 'exiftool' / 'exiftool'
    bundled.parent.mkdir()
    bundled.write_text('#!/bin/sh\n', encoding='utf-8')
    bundled.chmod(0o755)
    assert eu.get_exiftool_path() == str(bundled)
