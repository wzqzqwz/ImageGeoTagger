"""第三十七轮审核修复回归测试（2026-12-31）

覆盖：
- R36-1：日期页预览 _update_preview 支持「文件名日期」「新文件名」两列排序，
  点表头排序后刷新不再打回拍摄日期顺序，且箭头保留；「新文件名」排序下
  同名预留不重复登记（不出现 _002 错位）
- R36-2：字符串 datetime 在 TXT/CSV/GPX/统计/结果窗口 GPX 显示与统计链路
  统一经 parse_any_datetime 归一，不再抛 AttributeError
- R36-3：退出阶段 pool.submit 抛 IoPoolShutdownError 时两处调用点静默收敛
- R36-4：批量改日期 io_pool 构造失败/提交失败/异常路径均把 log_text 恢复只读
- R36-5：强制退出分支同样销毁 edit_windows 中的编辑对话框
- R37-1：结果窗口删除 worker 期间窗口被关闭后，完成回调跳过已销毁控件操作
  与弹窗，仅更新数据并释放互斥锁，不产生 ERROR 日志
"""

import logging
import os
import threading
import tkinter as tk
from datetime import datetime, timezone

import pytest

import services.export_service as es
import ui.date_tab as dt
import ui.main_window as mw
import ui.results_window as rw
import utils.gpx_utils as gu
import utils.io_pool as ip
from models.media_file import FileStatus
from utils.datetime_utils import parse_any_datetime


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


class _FakeTree:
    def __init__(self):
        self.rows = {}
        self._order = []
        self._next = 0
        self.selected = set()
        self.yview_value = (0.0, 1.0)
        self.headings = {}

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

    def index(self, iid):
        return self._order.index(iid)

    def selection(self):
        return tuple(self.selected)

    def selection_add(self, iid):
        self.selected.add(iid)

    def yview(self):
        return self.yview_value

    def yview_moveto(self, frac):
        pass

    def heading(self, cid, **kwargs):
        self.headings[cid] = kwargs.get('text')


class _SyncThread:
    """threading.Thread 替身：start() 同步执行 target，异常直接抛给调用方。"""

    def __init__(self, target=None, daemon=None, **kw):
        self._target = target

    def start(self):
        self._target()

    def is_alive(self):
        return False

    def join(self, timeout=None):
        pass


class _SubmitFailScope:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def submit(self, *a, **k):
        raise ip.IoPoolShutdownError('io pool is shutting down')


class _Log:
    def __init__(self):
        self.inserted = []
        self.states = []

    def config(self, **k):
        if 'state' in k:
            self.states.append(k['state'])

    def insert(self, idx, text):
        self.inserted.append(text)

    def see(self, idx):
        pass


class _AppBase:
    root = None
    _closing = False

    def __init__(self):
        self.lock = threading.Lock()
        self.threads = []
        self.released = 0

    def acquire_processing(self):
        return True

    def release_processing(self):
        self.released += 1

    def post_to_ui(self, fn):
        fn()

    def register_thread(self, t):
        self.threads.append(t)


def _error_records(caplog):
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


def _make_tab(mode='change_date', files=None):
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.date_tree = _FakeTree()
    tab.operation_mode = _Var(mode)
    tab.rename_prefix = _Var('')
    tab.rename_suffix = _Var('')
    tab.date_sort_column = None
    tab.date_sort_reverse = False
    tab.files_to_process = files or []
    tab._name_exists_cache = None
    tab._pending_preview_dir_entries = None
    tab.status_var = _Var()
    tab._append_log = lambda *a, **k: None
    tab._pulse_progress = lambda *a, **k: None
    return tab


def _fi(tmp_path, name, orig, new):
    return {
        'path': os.path.join(str(tmp_path), name),
        'filename': name,
        'original_date': orig,
        'new_date': new,
        'status': FileStatus.PENDING_DATE_CHANGE,
        'file_size': 1024,
    }


def _preview_rows(tab):
    return [(tab.date_tree.rows[iid][1], tab.date_tree.rows[iid][3])
            for iid in tab.date_tree.get_children()]


# ---------------------------------------------------------------------------
# R36-1：_update_preview 支持「文件名日期」「新文件名」排序
# ---------------------------------------------------------------------------

def test_r36_1_new_date_sort_survives_preview_refresh(tmp_path):
    files = [
        _fi(tmp_path, 'a.jpg', '2021-01-01 00:00:00', '2019-01-01 00:00:00'),
        _fi(tmp_path, 'b.jpg', '2020-01-01 00:00:00', '2022-01-01 00:00:00'),
    ]
    tab = _make_tab('change_date', files)
    dt.DateTab._update_preview(tab)
    dt.DateTab._sort_tree(tab, '文件名日期')
    assert [r[0] for r in _preview_rows(tab)] == ['a.jpg', 'b.jpg']
    assert tab.date_tree.headings['文件名日期'] == dt._('文件名日期') + ' ↑'

    # 预览刷新后顺序与箭头保持一致，不再打回拍摄日期顺序
    dt.DateTab._update_preview(tab)
    assert [r[0] for r in _preview_rows(tab)] == ['a.jpg', 'b.jpg']
    assert [r[1] for r in _preview_rows(tab)] == [
        '2019-01-01 00:00:00', '2022-01-01 00:00:00']
    assert tab.date_tree.headings['文件名日期'] == dt._('文件名日期') + ' ↑'


def test_r36_1_new_date_sort_respects_reverse(tmp_path):
    files = [
        _fi(tmp_path, 'a.jpg', '2021-01-01 00:00:00', '2019-01-01 00:00:00'),
        _fi(tmp_path, 'b.jpg', '2020-01-01 00:00:00', '2022-01-01 00:00:00'),
    ]
    tab = _make_tab('change_date', files)
    tab.date_sort_column = '文件名日期'
    tab.date_sort_reverse = True
    dt.DateTab._update_preview(tab)
    assert [r[0] for r in _preview_rows(tab)] == ['b.jpg', 'a.jpg']


def test_r36_1_new_date_sort_placeholder_order(tmp_path):
    # 扫描失败行显示 '—'（排序键与显示文本一致）
    files = [
        _fi(tmp_path, 'a.jpg', '2021-01-01 00:00:00', '2020-01-01 00:00:00'),
        _fi(tmp_path, 'b.jpg', '2020-01-01 00:00:00', '2022-01-01 00:00:00'),
    ]
    files[0]['scan_error'] = True
    tab = _make_tab('change_date', files)
    tab.date_sort_column = '文件名日期'
    dt.DateTab._update_preview(tab)
    rows = _preview_rows(tab)
    # '2022-...' < '—'（U+2014）：有日期行在前，扫描失败占位符行在后
    assert rows[0][0] == 'b.jpg' and rows[1][1] == '—'


def test_r36_1_new_filename_sort_in_rename_mode(tmp_path):
    (tmp_path / 'x.jpg').write_bytes(b'x')
    (tmp_path / 'y.jpg').write_bytes(b'y')
    files = [
        {'path': os.path.join(str(tmp_path), 'x.jpg'), 'filename': 'x.jpg',
         'original_date': '2021-01-01 00:00:00', 'status': FileStatus.PENDING_RENAME},
        {'path': os.path.join(str(tmp_path), 'y.jpg'), 'filename': 'y.jpg',
         'original_date': '2020-01-01 00:00:00', 'status': FileStatus.PENDING_RENAME},
    ]
    tab = _make_tab('rename_file', files)
    tab.date_sort_column = '新文件名'
    tab.date_sort_reverse = False
    dt.DateTab._update_preview(tab)
    rows = [tab.date_tree.rows[iid] for iid in tab.date_tree.get_children()]
    names = [r[4] for r in rows]
    assert names == ['2020-01-01_00-00-00.jpg', '2021-01-01_00-00-00.jpg']
    assert [r[1] for r in rows] == ['y.jpg', 'x.jpg']

    # 再次刷新（不排序）顺序仍保持，且同名预留未重复登记
    tab.date_sort_column = None
    tab.date_sort_reverse = False
    dt.DateTab._update_preview(tab)
    rows2 = [tab.date_tree.rows[iid] for iid in tab.date_tree.get_children()]
    assert [r[4] for r in rows2] == names


def test_r36_1_new_filename_sort_duplicate_target_no_double_reserve(tmp_path):
    # 同秒拍摄的两个文件：排序预计算与插入共用同一份显示名，不得出现 _002
    (tmp_path / 'x.jpg').write_bytes(b'x')
    (tmp_path / 'y.jpg').write_bytes(b'y')
    files = [
        {'path': os.path.join(str(tmp_path), 'x.jpg'), 'filename': 'x.jpg',
         'original_date': '2020-01-01 00:00:00', 'status': FileStatus.PENDING_RENAME},
        {'path': os.path.join(str(tmp_path), 'y.jpg'), 'filename': 'y.jpg',
         'original_date': '2020-01-01 00:00:00', 'status': FileStatus.PENDING_RENAME},
    ]
    tab = _make_tab('rename_file', files)
    tab.date_sort_column = '新文件名'
    dt.DateTab._update_preview(tab)
    rows = [tab.date_tree.rows[iid] for iid in tab.date_tree.get_children()]
    names = sorted(r[4] for r in rows)
    assert names == ['2020-01-01_00-00-00.jpg',
                     '2020-01-01_00-00-00_001.jpg']


def test_r36_1_new_filename_sort_reverse_rename_mode(tmp_path):
    (tmp_path / 'x.jpg').write_bytes(b'x')
    (tmp_path / 'y.jpg').write_bytes(b'y')
    files = [
        {'path': os.path.join(str(tmp_path), 'x.jpg'), 'filename': 'x.jpg',
         'original_date': '2021-01-01 00:00:00', 'status': FileStatus.PENDING_RENAME},
        {'path': os.path.join(str(tmp_path), 'y.jpg'), 'filename': 'y.jpg',
         'original_date': '2020-01-01 00:00:00', 'status': FileStatus.PENDING_RENAME},
    ]
    tab = _make_tab('rename_file', files)
    tab.date_sort_column = '新文件名'
    tab.date_sort_reverse = True
    dt.DateTab._update_preview(tab)
    rows = [tab.date_tree.rows[iid] for iid in tab.date_tree.get_children()]
    assert [r[1] for r in rows] == ['x.jpg', 'y.jpg']


def test_r36_1_new_filename_sort_hidden_in_change_date_mode(tmp_path):
    files = [
        _fi(tmp_path, 'a.jpg', '2021-01-01 00:00:00', '2019-01-01 00:00:00'),
        _fi(tmp_path, 'b.jpg', '2020-01-01 00:00:00', '2022-01-01 00:00:00'),
    ]
    tab = _make_tab('change_date', files)
    tab.date_sort_column = '新文件名'
    dt.DateTab._update_preview(tab)
    # 隐藏列不参与排序（change_date 模式下「新文件名」不可见）：
    # 忽略该排序状态，回退默认按拍摄日期升序
    assert [r[0] for r in _preview_rows(tab)] == ['b.jpg', 'a.jpg']


# ---------------------------------------------------------------------------
# R36-2：字符串 datetime 归一化
# ---------------------------------------------------------------------------

def test_r36_2_parse_any_datetime_variants():
    assert parse_any_datetime(None) is None
    assert parse_any_datetime('') is None
    assert parse_any_datetime('not-a-date') is None
    assert parse_any_datetime(123) is None
    assert parse_any_datetime(datetime(2024, 1, 2, 3, 4, 5)) == datetime(2024, 1, 2, 3, 4, 5)
    assert parse_any_datetime('2024-01-02 03:04:05') == datetime(2024, 1, 2, 3, 4, 5)
    assert parse_any_datetime('2024/01/02 03:04:05') == datetime(2024, 1, 2, 3, 4, 5)
    assert parse_any_datetime('2024-01-02T03:04:05Z') == datetime(
        2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
    aware = datetime(2024, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    assert parse_any_datetime(aware) == aware.astimezone().replace(tzinfo=None)


def test_r36_2_exports_accept_string_datetime(tmp_path):
    pts = [{'datetime': '2024-01-01 10:00:00', 'latitude': 31.2,
            'longitude': 121.4, 'altitude': 10.0, 'source': 'GPX',
            'source_file': 't.gpx'}]
    items = [{'filename': 'a.jpg', 'path': '/tmp/a.jpg',
              'dt': '2024-01-01 10:00:00', 'latitude': 31.2,
              'longitude': 121.4, 'altitude': 10.0, 'file_size': 100}]

    txt = tmp_path / 'out.txt'
    es.export_to_txt(str(txt), items, [], pts, 'stats')
    txt_content = txt.read_text(encoding='utf-8')
    assert '2024-01-01 10:00:00' in txt_content

    stats = es.generate_statistics(items, [], pts)
    assert '2024-01-01 10:00:00' in stats
    assert '0001-01-01' not in stats

    csv_path = tmp_path / 'out.csv'
    es.export_to_csv(str(csv_path), items, [])
    assert '2024-01-01 10:00:00' in csv_path.read_text(encoding='utf-8-sig')

    gpx_path = tmp_path / 'out.gpx'
    es.export_to_gpx(str(gpx_path), items)
    assert '<time>' in gpx_path.read_text(encoding='utf-8')

    root = gu.create_gpx_element(pts, 'x')
    assert root.find('.//time') is not None

    # 无法解析的时间字符串不抛异常，仅按无时间处理
    bad_pts = [{'datetime': 'garbage', 'latitude': 31.2, 'longitude': 121.4}]
    assert gu.create_gpx_element(bad_pts, 'x').find('.//trkpt') is not None
    bad_stats = es.generate_statistics([], [], bad_pts)
    assert '时间跨度' not in bad_stats


def test_r36_2_results_window_gpx_stats_accept_string_datetime(monkeypatch):
    shown = []
    monkeypatch.setattr(rw.messagebox, 'showinfo',
                        lambda *a, **k: shown.append(a))
    obj = rw.ResultsWindow.__new__(rw.ResultsWindow)
    obj.app = _AppBase()
    obj.window = None
    points = [
        {'datetime': '2024-01-01 10:00:00', 'latitude': 31.2,
         'longitude': 121.4, 'altitude': 10.0},
        {'datetime': '2024-01-01 12:30:00', 'latitude': 31.5,
         'longitude': 121.6, 'altitude': 20.0},
    ]
    obj._show_gpx_stats(points)
    body = shown[0][1]
    assert '2024-01-01 10:00:00' in body and '2024-01-01 12:30:00' in body


# ---------------------------------------------------------------------------
# R36-3 / R36-4：退出阶段 submit 静默收敛 + log_text 恢复只读
# ---------------------------------------------------------------------------

def test_r36_3_batch_rename_submit_shutdown_is_silent(monkeypatch, caplog):
    infos = []
    monkeypatch.setattr(dt, 'io_pool', lambda: _SubmitFailScope())
    monkeypatch.setattr(dt.threading, 'Thread', _SyncThread)
    monkeypatch.setattr(dt.messagebox, 'askyesno', lambda *a, **k: True)
    monkeypatch.setattr(dt.messagebox, 'showinfo', lambda *a, **k: infos.append(a))
    monkeypatch.setattr(dt.messagebox, 'showwarning', lambda *a, **k: None)
    monkeypatch.setattr(dt, 'schedule_folder_cleanup', lambda *a, **k: None)

    tab = dt.DateTab.__new__(dt.DateTab)
    tab.app = _AppBase()
    tab.rename_prefix = _Var('')
    tab.rename_suffix = _Var('')
    tab._processing = False
    tab._scanning = False
    tab._last_scan_folder = ''
    tab._dir_entries_cache = {}
    tab._set_ui_processing_state = lambda on: None
    tab._append_log = lambda *a, **k: None
    tab._update_preview = lambda *a, **k: None
    tab.status_var = _Var()
    tab.progress_var = _Var()
    fi = {'path': '/tmp/igt-r37-x.jpg', 'filename': 'x.jpg',
          'original_date': '2020-01-02 03:04:05',
          'status': FileStatus.PENDING_RENAME}

    with caplog.at_level(logging.ERROR, logger='igt'):
        dt.DateTab._batch_rename_items(tab, [], {}, files=[fi])

    assert not _error_records(caplog)
    assert not infos, '退出阶段不应弹出批量重命名完成提示'
    assert tab._processing is False
    assert fi['status'] == FileStatus.PENDING_RENAME


def test_r36_3_batch_set_dates_submit_shutdown_is_silent(monkeypatch, caplog):
    monkeypatch.setattr(dt, 'io_pool', lambda: _SubmitFailScope())
    monkeypatch.setattr(dt.threading, 'Thread', _SyncThread)
    monkeypatch.setattr(dt.messagebox, 'askyesno', lambda *a, **k: True)
    monkeypatch.setattr(dt.messagebox, 'showwarning', lambda *a, **k: None)
    monkeypatch.setattr(dt, 'retry_pending_restores', lambda *a, **k: None)
    updates = []
    monkeypatch.setattr(dt, 'update_file_shooting_date',
                        lambda *a, **k: updates.append(a))

    tab = dt.DateTab.__new__(dt.DateTab)
    tab.app = _AppBase()
    tab._processing = False
    tab._scanning = False
    tab.log_text = _Log()
    tab.progress_var = _Var()
    tab.status_var = _Var()
    tab._set_ui_processing_state = lambda on: None
    tab._apply_batch_date_moves = lambda moves: None
    tab._update_preview = lambda: None
    tab._append_log = lambda s: None
    tab._retry_pending_restores_logged = lambda: None
    files = [{'path': '/tmp/igt-r37-y.jpg',
              'status': FileStatus.PENDING_DATE_CHANGE,
              'new_date': '2020-01-02 03:04:05'}]

    with caplog.at_level(logging.ERROR, logger='igt'):
        dt.DateTab._batch_set_dates_from_filename(tab, [], {}, files=files)

    assert not _error_records(caplog)
    assert updates == []
    assert not any('处理失败' in s for s in tab.log_text.inserted)
    assert tab.log_text.states and tab.log_text.states[-1] == 'disabled'
    assert tab._processing is False
    assert tab.app.released == 1


def test_r36_4_batch_set_dates_pool_construction_shutdown_restores_log(
        monkeypatch, caplog):
    def _raise_pool():
        raise ip.IoPoolShutdownError('io pool is shutting down')

    monkeypatch.setattr(dt, 'io_pool', _raise_pool)
    monkeypatch.setattr(dt.threading, 'Thread', _SyncThread)
    monkeypatch.setattr(dt.messagebox, 'askyesno', lambda *a, **k: True)
    monkeypatch.setattr(dt.messagebox, 'showwarning', lambda *a, **k: None)
    monkeypatch.setattr(dt, 'retry_pending_restores', lambda *a, **k: None)

    tab = dt.DateTab.__new__(dt.DateTab)
    tab.app = _AppBase()
    tab._processing = False
    tab._scanning = False
    tab.log_text = _Log()
    tab.progress_var = _Var()
    tab.status_var = _Var()
    tab._set_ui_processing_state = lambda on: None
    tab._apply_batch_date_moves = lambda moves: None
    tab._update_preview = lambda: None
    tab._append_log = lambda s: None
    tab._retry_pending_restores_logged = lambda: None
    files = [{'path': '/tmp/igt-r37-z.jpg',
              'status': FileStatus.PENDING_DATE_CHANGE,
              'new_date': '2020-01-02 03:04:05'}]

    with caplog.at_level(logging.ERROR, logger='igt'):
        dt.DateTab._batch_set_dates_from_filename(tab, [], {}, files=files)

    assert not _error_records(caplog)
    assert tab.log_text.states[0] == 'normal'
    assert tab.log_text.states[-1] == 'disabled'
    assert tab._processing is False
    assert tab.app.released == 1


# ---------------------------------------------------------------------------
# R36-5：强制退出分支销毁编辑对话框
# ---------------------------------------------------------------------------

def test_r36_5_force_close_destroys_edit_windows(monkeypatch):
    destroyed = []

    class _Win:
        def winfo_exists(self):
            return True

        def destroy(self):
            destroyed.append(1)

    class _Thread:
        def join(self, timeout=None):
            pass

    class _Root:
        def destroy(self):
            pass

    app = mw.MainWindow.__new__(mw.MainWindow)
    app.root = _Root()
    app.lock = threading.Lock()
    app.background_threads = [_Thread()]
    app.edit_windows = [_Win()]
    app._closing = False
    app._save_window_geometry = lambda: None
    monkeypatch.setattr(mw.messagebox, 'askyesno', lambda *a, **k: True)
    monkeypatch.setattr(mw, '_thread_is_alive', lambda t: True)
    import utils.cleanup_utils as cu
    monkeypatch.setattr(cu, 'wait_pending_cleanup_tasks',
                        lambda timeout=2.0: None)

    mw.MainWindow._on_window_close(app)

    assert destroyed == [1]
    assert app._closing is True


# ---------------------------------------------------------------------------
# R37-1：结果窗口关闭后删除完成回调跳过控件操作
# ---------------------------------------------------------------------------

class _DeadNotebook:
    def tabs(self):
        raise tk.TclError('bad window path name')


class _DeadLabel:
    def config(self, **k):
        raise tk.TclError('bad window path name')


def _make_delete_window(winfo_exists, notebook=None, label=None):
    obj = rw.ResultsWindow.__new__(rw.ResultsWindow)
    obj.app = _AppBase()
    obj.app.a = []
    obj.app.b = []
    obj.app.gps_data = []
    obj.window = type('_W', (), {'winfo_exists': lambda self: winfo_exists})()
    obj.notebook = notebook
    obj.progress_label = label
    obj.progress_bar = {}
    obj._tab_indices = {}
    obj._tab_trees = {}
    obj.geo_tab = None
    return obj


def test_r37_1_apply_delete_results_after_window_closed(monkeypatch, caplog):
    path = '/tmp/igt-r37-deleted.jpg'
    item = type('_Item', (), {'path': path})()
    warnings = []
    monkeypatch.setattr(rw.messagebox, 'showwarning',
                        lambda *a, **k: warnings.append(a))

    obj = _make_delete_window(False, _DeadNotebook(), _DeadLabel())
    obj.app.a = [item]
    with caplog.at_level(logging.ERROR, logger='igt'):
        obj._apply_delete_results(
            [item], 0, [(path, 'Permission denied')], [path])

    assert not _error_records(caplog)
    assert obj.app.released == 1
    # 删除失败项保留在列表（未移除），窗口已关闭时不再弹窗
    assert item in obj.app.a
    assert warnings == []


def test_r37_1_apply_delete_results_success_after_window_closed(monkeypatch, caplog):
    path = '/tmp/igt-r37-deleted2.jpg'
    item = type('_Item', (), {'path': path})()
    obj = _make_delete_window(False, _DeadNotebook(), _DeadLabel())
    obj.app.a = [item]
    with caplog.at_level(logging.ERROR, logger='igt'):
        obj._apply_delete_results([item], 1, [], [path])

    assert not _error_records(caplog)
    assert obj.app.released == 1
    assert item not in obj.app.a


def test_r37_1_refresh_after_window_closed_is_noop(caplog):
    obj = _make_delete_window(False, _DeadNotebook(), _DeadLabel())
    with caplog.at_level(logging.ERROR, logger='igt'):
        obj.refresh()
    assert not _error_records(caplog)
