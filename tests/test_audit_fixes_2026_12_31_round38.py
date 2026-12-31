"""第三十八轮审核修复回归测试（2026-12-31）

覆盖：
- R38-1：编辑对话框写盘完成回调在结果窗口/树控件已销毁后，不再直接操作
  已销毁控件（不产生 ERROR 日志），仍完成数据更新、失败提示与互斥锁释放
- R38-2：日期页切换操作模式后清除被隐藏列的排序状态；_update_preview 不再
  按当前模式隐藏的列排序
"""

import logging
import os
import threading
from types import SimpleNamespace

import ui.date_tab as dt
import ui.dialogs as dialogs
from models.media_file import FileStatus


# ---------------------------------------------------------------------------
# 公共替身
# ---------------------------------------------------------------------------

class _Var:
    def __init__(self, value=None):
        self.value = value

    def get(self):
        return self.value

    def set(self, v):
        self.value = v


class _Btn:
    def __init__(self):
        self.opts = {}

    def config(self, **k):
        self.opts.update(k)

    def pack(self, **k):
        pass

    def pack_forget(self):
        pass


class _Frame(_Btn):
    pass


class _FakeTree:
    def __init__(self):
        self.rows = {}
        self._order = []
        self._next = 0
        self.selected = set()
        self.headings = {}
        self.columns = {}

    def get_children(self, parent=''):
        return list(self._order)

    def delete(self, *items):
        for it in items:
            self.rows.pop(it, None)
            self.selected.discard(it)
            if it in self._order:
                self._order.remove(it)

    def insert(self, parent, index, values=None, **kwargs):
        self._next += 1
        iid = f'I{self._next}'
        self.rows[iid] = list(values)
        self._order.append(iid)
        return iid

    def exists(self, item):
        return item in self.rows

    def item(self, iid, option=None, **kwargs):
        if 'values' in kwargs:
            self.rows[iid] = list(kwargs['values'])
            return None
        if option == 'values':
            return tuple(self.rows[iid])
        return self.rows[iid]

    def selection(self):
        return tuple(self.selected)

    def selection_add(self, iid):
        self.selected.add(iid)

    def yview(self):
        return (0.0, 1.0)

    def yview_moveto(self, frac):
        pass

    def heading(self, cid, **kwargs):
        self.headings[cid] = kwargs.get('text')

    def column(self, cid, **kwargs):
        self.columns[cid] = kwargs


def _error_records(caplog):
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


def _make_tab(mode='change_date', files=None):
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.app = SimpleNamespace(root=None)
    tab.date_tree = _FakeTree()
    tab.operation_mode = _Var(mode)
    tab._applied_mode = mode
    tab._processing = False
    tab._scanning = False
    tab._main_task_running = False
    tab.process_btn = _Btn()
    tab.rename_frame = _Frame()
    tab._chk_skip_existing = _Btn()
    tab.rename_prefix = _Var('')
    tab.rename_suffix = _Var('')
    tab.skip_existing = _Var(False)
    tab.skip_files_with_date = _Var(False)
    tab.date_sort_column = None
    tab.date_sort_reverse = False
    tab.files_to_process = files or []
    tab._name_exists_cache = None
    tab._pending_preview_dir_entries = None
    tab.status_var = _Var()
    tab._append_log = lambda *a, **k: None
    tab._pulse_progress = lambda *a, **k: None
    tab._refilter_files_for_mode = (
        lambda preserve_processed=False: dt.DateTab._update_preview(tab))
    return tab


def _fi(tmp_path, name, orig, new):
    (tmp_path / name).write_bytes(b'x')
    return {
        'path': os.path.join(str(tmp_path), name),
        'filename': name,
        'original_date': orig,
        'new_date': new,
        'status': FileStatus.PENDING_DATE_CHANGE,
        'file_size': 1024,
    }


def _rows(tab):
    return [tab.date_tree.rows[iid] for iid in tab.date_tree.get_children()]


# ---------------------------------------------------------------------------
# R38-1：对话框写盘回调访问已销毁结果窗口/树控件
# ---------------------------------------------------------------------------

class _DeadWin:
    def winfo_exists(self):
        return False

    def destroy(self):
        raise AssertionError('不应销毁已关闭的窗口')


class _DeadProgress:
    """已销毁的结果窗口进度控件：任何属性访问都抛错（模拟 TclError）"""

    def __setitem__(self, k, v):
        raise AssertionError('不应访问已销毁结果窗口进度条')

    def __getitem__(self, k):
        raise AssertionError('不应访问已销毁结果窗口进度条')

    def config(self, **k):
        raise AssertionError('不应访问已销毁结果窗口进度标签')


class _DeadResultsWindow:
    def __init__(self):
        self.window = _DeadWin()
        self.progress_bar = _DeadProgress()
        self.progress_label = _DeadProgress()
        self.calls = []

    def refresh(self):
        self.calls.append('refresh')

    def _append_log(self, msg):
        self.calls.append('append_log')

    def _pulse_progress(self):
        self.calls.append('pulse')


class _DeadTree:
    def winfo_exists(self):
        return False

    def get_children(self, *a, **k):
        raise AssertionError('不应遍历已销毁的树')

    def exists(self, *a, **k):
        raise AssertionError('不应访问已销毁的树')

    def delete(self, *a, **k):
        raise AssertionError('不应删除已销毁树的行')

    def sync_search(self, *a, **k):
        raise AssertionError('不应同步已销毁树的搜索')


class _DialogApp:
    root = None
    _closing = False

    def __init__(self):
        self.lock = threading.Lock()
        self.a = []
        self.b = []
        self.released = 0
        self.threads = []

    def acquire_processing(self):
        return True

    def release_processing(self):
        self.released += 1

    def post_to_ui(self, fn):
        fn()

    def register_thread(self, t):
        self.threads.append(t)


def _make_coord_dialog(fi):
    dlg = dialogs.EditCoordinatesDialog.__new__(dialogs.EditCoordinatesDialog)
    dlg.app = _DialogApp()
    dlg.file_info = fi
    dlg.tree = _DeadTree()
    dlg.item_id = 'I1'
    dlg.results_window = _DeadResultsWindow()
    dlg.window = _DeadWin()
    dlg._processing_acquired = True
    closed = []
    dlg._on_close = lambda: closed.append(1)
    return dlg, closed


def test_r38_1_finish_same_location_batch_dead_results_window(caplog):
    fi = SimpleNamespace(path='/tmp/igt-r38-a.jpg', latitude=1.0,
                         longitude=2.0, altitude=3.0)
    dlg, closed = _make_coord_dialog(fi)
    dlg.app.b = [fi]
    dlg._old_lat = None
    dlg._old_lon = None

    with caplog.at_level(logging.ERROR, logger='igt'):
        dialogs.EditCoordinatesDialog._finish_same_location_batch(
            dlg, 0, 3, [], [])

    assert not _error_records(caplog)
    assert dlg.app.released == 1
    assert fi in dlg.app.a and fi not in dlg.app.b
    assert dlg.results_window.calls == []
    assert closed == [1]


def test_r38_1_finish_same_location_batch_dead_window_still_warns(
        monkeypatch, caplog):
    shown = []
    monkeypatch.setattr(dialogs.messagebox, 'showwarning',
                        lambda *a, **k: shown.append((a, k)))
    fi = SimpleNamespace(path='/tmp/igt-r38-b.jpg', latitude=1.0,
                         longitude=2.0, altitude=3.0)
    dlg, _ = _make_coord_dialog(fi)
    dlg.app.b = [fi]
    dlg._old_lat = None
    dlg._old_lon = None

    with caplog.at_level(logging.ERROR, logger='igt'):
        dialogs.EditCoordinatesDialog._finish_same_location_batch(
            dlg, 1, 2, [], [('d.jpg', '文件已被移动或删除: d.jpg')])

    assert shown
    assert 'd.jpg - 文件已被移动或删除: d.jpg' in shown[0][0][1]
    assert not _error_records(caplog)
    assert dlg.app.released == 1


def test_r38_1_finish_clear_dead_tree_and_results_window(
        tmp_path, monkeypatch, caplog):
    f = tmp_path / 'photo.jpg'
    f.write_bytes(b'1234')
    monkeypatch.setattr(dialogs, 'has_pending_restore', lambda p: False)
    monkeypatch.setattr(dialogs, 'remove_gps_info', lambda p: None)
    monkeypatch.setattr(dialogs.messagebox, 'askyesno', lambda *a, **k: True)
    info_calls = []
    monkeypatch.setattr(dialogs.messagebox, 'showinfo',
                        lambda *a, **k: info_calls.append(a))

    fi = SimpleNamespace(path=str(f), filename='photo.jpg', latitude=1.0,
                         longitude=2.0, altitude=3.0)
    dlg, closed = _make_coord_dialog(fi)
    dlg.app.a = [fi]
    cbs = []
    dlg._async_apply_to_file = lambda job, cb: cbs.append((job, cb))

    dialogs.EditCoordinatesDialog._clear_gps(dlg)
    assert cbs
    with caplog.at_level(logging.ERROR, logger='igt'):
        cbs[0][1]()

    assert not _error_records(caplog)
    assert dlg.app.released == 1
    assert fi.latitude is None and fi.longitude is None and fi.altitude is None
    assert fi in dlg.app.b and fi not in dlg.app.a
    assert dlg.results_window.calls == []
    assert info_calls == []
    assert closed == [1]


def test_r38_1_date_dialog_finish_apply_dead_tree_and_results_window(
        tmp_path, monkeypatch, caplog):
    f = tmp_path / 'photo.jpg'
    f.write_bytes(b'1234')
    monkeypatch.setattr(dialogs, 'has_pending_restore', lambda p: False)

    fi = {'path': str(f), 'filename': 'photo.jpg',
          'original_date': '2020-01-01 00:00:00',
          'status': FileStatus.PENDING_DATE_CHANGE}
    dlg = dialogs.EditShootingDateDialog.__new__(dialogs.EditShootingDateDialog)
    dlg.app = _DialogApp()
    dlg.file_info = fi
    dlg.file_path = str(f)
    dlg.file_ext = '.jpg'
    dlg.tree = _DeadTree()
    dlg.item_id = 'I1'
    dlg.is_date_tab = True
    dlg.results_window = _DeadResultsWindow()
    dlg.window = _DeadWin()
    dlg.date_entry = _Var('2024-01-02')
    dlg.time_entry = _Var('03:04:05')
    dlg._processing_acquired = True
    cbs = []
    dlg._async_apply_to_file = lambda job, cb: cbs.append((job, cb))

    dialogs.EditShootingDateDialog._save(dlg)
    assert cbs
    with caplog.at_level(logging.ERROR, logger='igt'):
        cbs[0][1]()

    assert not _error_records(caplog)
    assert fi['original_date'] == '2024-01-02 03:04:05'
    assert fi['manual_edit_date'] is True
    assert fi['status'] == FileStatus.MANUALLY_EDITED
    assert dlg.results_window.calls == []
    assert dlg.app.released == 1


# ---------------------------------------------------------------------------
# R38-2：模式切换后隐藏列排序状态残留
# ---------------------------------------------------------------------------

def test_r38_2_switch_mode_clears_hidden_new_filename_sort(tmp_path):
    files = [
        {'path': os.path.join(str(tmp_path), 'x.jpg'), 'filename': 'x.jpg',
         'original_date': '2021-01-01 00:00:00', 'new_date': None,
         'status': FileStatus.PENDING_RENAME, 'file_size': 1024},
        {'path': os.path.join(str(tmp_path), 'y.jpg'), 'filename': 'y.jpg',
         'original_date': '2020-01-01 00:00:00', 'new_date': None,
         'status': FileStatus.PENDING_RENAME, 'file_size': 1024},
        {'path': os.path.join(str(tmp_path), 'z.jpg'), 'filename': 'z.jpg',
         'original_date': '2022-01-01 00:00:00', 'new_date': None,
         'status': FileStatus.PENDING_RENAME, 'file_size': 1024},
    ]
    for fi in files:
        open(fi['path'], 'wb').write(b'x')
    tab = _make_tab('rename_file', files)
    dt.DateTab._update_preview(tab)
    dt.DateTab._sort_tree(tab, '新文件名')
    dt.DateTab._sort_tree(tab, '新文件名')  # 第二次点击 → 降序
    assert [r[1] for r in _rows(tab)] == ['z.jpg', 'x.jpg', 'y.jpg']
    assert tab.date_sort_column == '新文件名'
    assert tab.date_sort_reverse is True

    tab.operation_mode.set('change_date')
    tab._on_mode_change()

    assert tab.date_sort_column is None
    assert tab.date_sort_reverse is False
    assert tab.date_tree.headings['新文件名'] == ' '
    assert [r[1] for r in _rows(tab)] == ['y.jpg', 'x.jpg', 'z.jpg']

    # 切回重命名模式后不恢复已清除的隐藏列排序
    tab.operation_mode.set('rename_file')
    tab._on_mode_change()
    assert tab.date_sort_column is None
    assert [r[1] for r in _rows(tab)] == ['y.jpg', 'x.jpg', 'z.jpg']


def test_r38_2_switch_mode_clears_hidden_filename_date_sort(tmp_path):
    files = [
        _fi(tmp_path, 'x.jpg', '2021-01-01 00:00:00', '2019-01-01 00:00:00'),
        _fi(tmp_path, 'y.jpg', '2020-01-01 00:00:00', '2023-01-01 00:00:00'),
        _fi(tmp_path, 'z.jpg', '2022-01-01 00:00:00', '2021-01-01 00:00:00'),
    ]
    tab = _make_tab('change_date', files)
    dt.DateTab._update_preview(tab)
    dt.DateTab._sort_tree(tab, '文件名日期')
    dt.DateTab._sort_tree(tab, '文件名日期')  # 第二次点击 → 降序
    assert [r[1] for r in _rows(tab)] == ['y.jpg', 'z.jpg', 'x.jpg']

    tab.operation_mode.set('rename_file')
    tab._on_mode_change()

    assert tab.date_sort_column is None
    assert tab.date_sort_reverse is False
    assert tab.date_tree.headings['文件名日期'] == ' '
    assert [r[1] for r in _rows(tab)] == ['y.jpg', 'x.jpg', 'z.jpg']


def test_r38_2_update_preview_ignores_hidden_filename_date_sort(tmp_path):
    files = [
        _fi(tmp_path, 'x.jpg', '2021-01-01 00:00:00', '2019-01-01 00:00:00'),
        _fi(tmp_path, 'y.jpg', '2020-01-01 00:00:00', '2023-01-01 00:00:00'),
        _fi(tmp_path, 'z.jpg', '2022-01-01 00:00:00', '2021-01-01 00:00:00'),
    ]
    tab = _make_tab('rename_file', files)
    # 残留的隐藏列排序状态（rename 模式下「文件名日期」不可见）
    tab.date_sort_column = '文件名日期'
    tab.date_sort_reverse = True
    dt.DateTab._update_preview(tab)
    assert [r[1] for r in _rows(tab)] == ['y.jpg', 'x.jpg', 'z.jpg']


def test_r38_2_update_preview_ignores_hidden_new_filename_sort(tmp_path):
    files = [
        _fi(tmp_path, 'a.jpg', '2021-01-01 00:00:00', '2019-01-01 00:00:00'),
        _fi(tmp_path, 'b.jpg', '2020-01-01 00:00:00', '2022-01-01 00:00:00'),
    ]
    tab = _make_tab('change_date', files)
    # 残留的隐藏列排序状态（change_date 模式下「新文件名」不可见）
    tab.date_sort_column = '新文件名'
    tab.date_sort_reverse = True
    dt.DateTab._update_preview(tab)
    # 回退默认按拍摄日期升序，不按已忽略的方向倒序
    assert [r[1] for r in _rows(tab)] == ['b.jpg', 'a.jpg']
