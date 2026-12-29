"""第三十五轮审核修复回归测试（2026-12-29）

覆盖：
- R35-1：退出阶段 io_pool() 作用域构造抛 IoPoolShutdownError 时，各批量
  worker / 扫描 / 处理流程静默收敛（不写 ERROR 日志、不产生未捕获线程异常、
  不弹虚假完成提示、不提交写入任务）
- R35-2：export_to_json 兼容 dict 轨迹点 / 列表项的 datetime 为字符串
- R35-3：切换语言 rebuild_ui / 模式切换 _apply_mode_ui 后恢复排序指示，
  当前模式隐藏列保持空白表头
"""

import json
import logging
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest

import services.export_service as es_mod
import services.geo_processor as gp_mod
import services.media_scanner as ms_mod
import ui.date_tab as dt_mod
import ui.dialogs as dialogs_mod
import utils.io_pool as ip_mod
from models.media_file import FileStatus
from utils.i18n import _


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------

class _Btn:
    def __init__(self):
        self.kwargs = {}

    def config(self, **kw):
        self.kwargs.update(kw)

    def pack(self, **kw):
        pass

    def pack_forget(self):
        pass


class _Var:
    def __init__(self, value=None):
        self.value = value

    def get(self):
        return self.value

    def set(self, v):
        self.value = v


class _FakeText:
    def __init__(self, text=''):
        self.text = text
        self.state = 'normal'

    def config(self, **kw):
        if 'state' in kw:
            self.state = kw['state']

    def delete(self, *a):
        self.text = ''

    def insert(self, idx, s):
        self.text += s

    def see(self, *a):
        pass

    def get(self, *a):
        return self.text


class _Tree:
    def __init__(self):
        self.headings = {}
        self.columns = {}

    def heading(self, cid, **kw):
        self.headings[cid] = kw

    def column(self, cid, **kw):
        self.columns[cid] = kw


class _Frame:
    def pack(self, **kw):
        pass

    def pack_forget(self):
        pass


class _FakeRoot:
    """模拟 Tk root：收集 after 回调，由 _drain 手动推进事件循环。"""

    def __init__(self):
        self.callbacks = []

    def after(self, delay, fn):
        self.callbacks.append(fn)

    def winfo_exists(self):
        return True


def _drain(threads, root=None, max_rounds=200):
    for _ in range(max_rounds):
        for t in list(threads):
            if t.ident is not None:
                t.join(5)
        if root is None or not root.callbacks:
            break
        fns, root.callbacks[:] = list(root.callbacks), []
        for fn in fns:
            fn()
        if not any(t.is_alive() for t in threads) and not root.callbacks:
            break


class _SyncThread:
    """threading.Thread 替身：start() 同步执行 target。"""

    def __init__(self, target=None, daemon=None, **kw):
        self._target = target

    def start(self):
        self._target()

    def is_alive(self):
        return False


def _shutdown(monkeypatch):
    """模拟解释器退出阶段共享读写线程池已关闭。"""
    monkeypatch.setattr(ip_mod, '_shutting_down', True)


def _error_records(caplog):
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


# ---------------------------------------------------------------------------
# R35-1：io_pool 关闭态下各调用点静默收敛
# ---------------------------------------------------------------------------

def test_r35_1_batch_rename_worker_aborts_silently_on_pool_shutdown(
        tmp_path, monkeypatch, caplog):
    f = tmp_path / 'a.jpg'
    f.write_bytes(b'x')
    infos = []
    cleaned = []
    monkeypatch.setattr(dt_mod.messagebox, 'askyesno', lambda *a, **k: True)
    monkeypatch.setattr(dt_mod.messagebox, 'showinfo',
                        lambda *a, **k: infos.append(a))
    monkeypatch.setattr(dt_mod.messagebox, 'showwarning', lambda *a, **k: None)
    monkeypatch.setattr(dt_mod, 'schedule_folder_cleanup',
                        lambda *a, **k: cleaned.append(a))
    monkeypatch.setattr(dt_mod.threading, 'Thread', _SyncThread)

    class _App:
        root = None
        _closing = False

        def acquire_processing(self):
            return True

        def release_processing(self):
            pass

        def post_to_ui(self, fn):
            fn()

        def register_thread(self, t):
            pass

    tab = dt_mod.DateTab.__new__(dt_mod.DateTab)
    tab.app = _App()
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
    fi = {'path': str(f), 'filename': 'a.jpg',
          'original_date': '2020-01-02 03:04:05',
          'status': FileStatus.PENDING_RENAME}

    _shutdown(monkeypatch)
    with caplog.at_level(logging.ERROR, logger='igt'):
        dt_mod.DateTab._batch_rename_items(tab, [], {}, files=[fi])

    assert not _error_records(caplog)
    assert f.exists()
    assert fi['status'] == FileStatus.PENDING_RENAME
    assert not infos, '退出阶段不应弹出批量重命名完成提示'
    assert tab._processing is False


def test_r35_1_batch_set_dates_aborts_silently_on_pool_shutdown(
        monkeypatch, caplog):
    updates = []
    inserted = []
    released = []
    monkeypatch.setattr(dt_mod, 'update_file_shooting_date',
                        lambda *a, **k: updates.append(a))
    monkeypatch.setattr(dt_mod, 'retry_pending_restores', lambda *a, **k: None)
    monkeypatch.setattr(dt_mod.messagebox, 'askyesno', lambda *a, **k: True)
    monkeypatch.setattr(dt_mod.messagebox, 'showwarning', lambda *a, **k: None)

    class _Log:
        def config(self, **k):
            pass

        def insert(self, idx, text):
            inserted.append(text)

        def see(self, idx):
            pass

    class _App:
        root = None
        _closing = False

        def __init__(self):
            self.threads = []

        def acquire_processing(self):
            return True

        def release_processing(self):
            released.append(1)

        def post_to_ui(self, fn):
            fn()

        def register_thread(self, t):
            self.threads.append(t)

    tab = dt_mod.DateTab.__new__(dt_mod.DateTab)
    tab.app = _App()
    tab._processing = False
    tab._scanning = False
    tab.log_text = _Log()
    tab.progress_var = _Var()
    tab.status_var = _Var()
    tab._set_ui_processing_state = lambda on: None
    tab._apply_batch_date_moves = lambda moves: None
    tab._update_preview = lambda: None
    tab._append_log = lambda s: None
    files = [{'path': '/tmp/x1.jpg',
              'status': FileStatus.PENDING_DATE_CHANGE,
              'new_date': '2020-01-02 03:04:05'}]

    _shutdown(monkeypatch)
    with caplog.at_level(logging.ERROR, logger='igt'):
        dt_mod.DateTab._batch_set_dates_from_filename(tab, [], {}, files=files)
    for t in tab.app.threads:
        t.join(5)

    assert not _error_records(caplog)
    assert updates == []
    assert not any('处理失败' in s for s in inserted)
    assert released
    assert tab._processing is False


def test_r35_1_scan_thread_aborts_silently_on_pool_shutdown(
        tmp_path, monkeypatch, caplog):
    (tmp_path / 'a.jpg').write_bytes(b'x')
    logs = []

    class _App:
        root = None
        _closing = False

        def post_to_ui(self, fn):
            fn()

        def release_processing(self):
            pass

    tab = dt_mod.DateTab.__new__(dt_mod.DateTab)
    tab.app = _App()
    tab._last_scan_folder = ''
    tab.status_var = _Var()
    tab.progress_var = _Var()
    tab._set_ui_processing_state = lambda on: None
    tab._append_log = lambda s: logs.append(s)
    monkeypatch.setattr(dt_mod, 'schedule_folder_cleanup',
                        lambda *a, **k: None)
    monkeypatch.setattr(
        dt_mod.os, 'walk',
        lambda folder, onerror=None: iter([(str(tmp_path), [], ['a.jpg'])]))

    _shutdown(monkeypatch)
    with caplog.at_level(logging.ERROR, logger='igt'):
        dt_mod.DateTab._scan_thread(tab, str(tmp_path), 'change_date', False, True)

    assert not _error_records(caplog)
    assert not any('扫描失败' in s for s in logs)
    assert tab.status_var.value != '扫描失败'


def test_r35_1_execute_retry_loop_aborts_silently_on_pool_shutdown(
        monkeypatch, caplog):
    called = []

    class _App:
        root = None
        _closing = False

        def post_to_ui(self, fn):
            fn()

    tab = dt_mod.DateTab.__new__(dt_mod.DateTab)
    tab.app = _App()
    tab._process_single_file = lambda *a, **k: called.append(a) or ('skipped', None)
    tab._update_preview_row = lambda *a, **k: None
    tab._stop_event = threading.Event()
    files = [{'path': '/tmp/x.jpg', 'status': FileStatus.PENDING_DATE_CHANGE}]

    _shutdown(monkeypatch)
    with caplog.at_level(logging.ERROR, logger='igt'):
        out = dt_mod.DateTab._execute_retry_loop(
            tab, files, 'change_date', False, False, '', '')

    assert out == files
    assert called == []
    assert not _error_records(caplog)


def test_r35_1_same_location_batch_aborts_silently_on_pool_shutdown(
        tmp_path, monkeypatch, caplog):
    f = tmp_path / 'b.jpg'
    f.write_bytes(b'x')
    called = []
    captured = []
    monkeypatch.setattr(dialogs_mod, 'update_image_gps',
                        lambda *a, **k: called.append(a))
    monkeypatch.setattr(dialogs_mod, 'retry_pending_restores', lambda *a, **k: None)

    class _App:
        root = None
        _closing = False

        def __init__(self):
            self.threads = []

        def post_to_ui(self, fn):
            fn()

        def register_thread(self, t):
            self.threads.append(t)

        def release_processing(self):
            pass

    obj = dialogs_mod.EditCoordinatesDialog.__new__(dialogs_mod.EditCoordinatesDialog)
    obj.app = _App()
    obj.results_window = None
    obj._processing_acquired = False
    obj._finish_same_location_batch = lambda *a, **k: captured.append(a)

    _shutdown(monkeypatch)
    with caplog.at_level(logging.ERROR, logger='igt'):
        dialogs_mod.EditCoordinatesDialog._start_same_location_batch(
            obj, 30.0, 120.0, None, [SimpleNamespace(path=str(f))])
    for t in obj.app.threads:
        t.join(5)

    assert called == []
    assert captured == []
    assert not _error_records(caplog)


def test_r35_1_batch_date_dialog_aborts_silently_on_pool_shutdown(
        tmp_path, monkeypatch, caplog):
    real_file = tmp_path / 'a.jpg'
    real_file.write_bytes(b'x')
    calls = []
    released = []
    shown = []
    monkeypatch.setattr(dialogs_mod, 'retry_pending_restores', lambda *a, **k: None)
    monkeypatch.setattr(dialogs_mod, 'log_warning', lambda *a, **k: None)
    monkeypatch.setattr(dialogs_mod.messagebox, 'showwarning',
                        lambda *a, **k: shown.append(a))

    class _Entry:
        def __init__(self, v):
            self.v = v

        def get(self):
            return self.v

    class _Window:
        def destroy(self):
            pass

    class _App:
        geo_tab = SimpleNamespace(result_window=None)

        def __init__(self):
            self.root = _FakeRoot()
            self.threads = []
            self._closing = False

        def acquire_processing(self):
            return True

        def release_processing(self):
            released.append(1)

        def register_thread(self, t):
            self.threads.append(t)

        def post_to_ui(self, fn):
            fn()

    obj = dialogs_mod.BatchDateEditDialog.__new__(dialogs_mod.BatchDateEditDialog)
    obj.app = _App()
    obj.date_entry = _Entry('2024-01-02')
    obj.time_entry = _Entry('03:04:05')
    obj.window = _Window()
    obj.tree = None
    obj.refresh_callback = None
    obj._processing_acquired = False
    obj.selected_files = [{'path': str(real_file), 'filename': 'a.jpg'}]

    _shutdown(monkeypatch)
    with caplog.at_level(logging.ERROR, logger='igt'):
        dialogs_mod.BatchDateEditDialog._apply(obj)
        _drain(obj.app.threads, obj.app.root)

    assert not _error_records(caplog)
    assert shown == []
    assert released


def test_r35_1_batch_location_dialog_aborts_silently_on_pool_shutdown(
        tmp_path, monkeypatch, caplog):
    f = tmp_path / 'c.jpg'
    f.write_bytes(b'x')
    called = []
    done = []
    released = []
    monkeypatch.setattr(dialogs_mod, 'update_image_gps',
                        lambda *a, **k: called.append(a))
    monkeypatch.setattr(dialogs_mod, 'retry_pending_restores', lambda *a, **k: None)

    class _Entry:
        def __init__(self, v):
            self.v = v

        def get(self):
            return self.v

    class _Window:
        def destroy(self):
            pass

    class _App:
        root = None
        _closing = False

        def __init__(self):
            self.threads = []

        def acquire_processing(self):
            return True

        def release_processing(self):
            released.append(1)

        def post_to_ui(self, fn):
            fn()

        def register_thread(self, t):
            self.threads.append(t)

    obj = dialogs_mod.BatchLocationEditDialog.__new__(
        dialogs_mod.BatchLocationEditDialog)
    obj.app = _App()
    obj.lat_entry = _Entry('30.0')
    obj.lon_entry = _Entry('120.0')
    obj.alt_entry = _Entry('')
    obj.window = _Window()
    obj._processing_acquired = False
    obj._get_coord_system = lambda: 'wgs84'
    obj._update_results_progress = lambda *a, **k: None
    obj._on_loc_batch_done = lambda *a, **k: done.append(a)
    obj.selected_files = [SimpleNamespace(path=str(f), filename='c.jpg')]

    _shutdown(monkeypatch)
    with caplog.at_level(logging.ERROR, logger='igt'):
        dialogs_mod.BatchLocationEditDialog._apply(obj)
        for t in obj.app.threads:
            t.join(5)

    assert called == []
    assert done == []
    assert not _error_records(caplog)
    assert released


def test_r35_1_scan_folder_aborts_silently_on_pool_shutdown(
        tmp_path, monkeypatch, caplog):
    (tmp_path / 'a.jpg').write_bytes(b'x')
    called = []
    monkeypatch.setattr(ms_mod, '_extract_file_info',
                        lambda *a, **k: called.append(a))

    _shutdown(monkeypatch)
    with caplog.at_level(logging.ERROR, logger='igt'):
        a_list, b_list, gps, total, skipped = ms_mod.scan_folder(str(tmp_path))

    assert (a_list, b_list, gps, total, skipped) == ([], [], [], 0, 0)
    assert called == []
    assert not _error_records(caplog)


def test_r35_1_process_location_info_aborts_silently_on_pool_shutdown(
        monkeypatch, caplog):
    img = SimpleNamespace(dt=None, path='', filename='x.jpg')
    b_list = [img]

    _shutdown(monkeypatch)
    with caplog.at_level(logging.ERROR, logger='igt'):
        updated, a_out, b_out = gp_mod.process_location_info([], b_list, [])

    assert updated == 0
    assert a_out == []
    assert b_out is b_list
    assert not _error_records(caplog)


# ---------------------------------------------------------------------------
# R35-2：export_to_json 兼容字符串 datetime
# ---------------------------------------------------------------------------

def test_r35_2_export_to_json_accepts_string_datetime_for_dict_point(tmp_path):
    out = tmp_path / 'out.json'
    es_mod.export_to_json(
        str(out), [], [],
        [{'datetime': '2024-01-01 10:00:00', 'latitude': 1.0,
          'longitude': 2.0, 'altitude': 3.0, 'source_file': 'a.gpx'}])

    data = json.loads(out.read_text(encoding='utf-8'))
    point = data['gps_track_data'][0]
    assert point['datetime'] == '2024-01-01 10:00:00'
    assert point['latitude'] == 1.0
    assert point['longitude'] == 2.0
    assert point['source_file'] == 'a.gpx'


def test_r35_2_export_to_json_accepts_string_datetime_for_file_item(tmp_path):
    out = tmp_path / 'out2.json'
    item = SimpleNamespace(
        filename='a.jpg', path='/tmp/a.jpg',
        dt='2024-01-02 03:04:05',
        latitude=31.2, longitude=121.4, altitude=10.0, file_size=1024)
    es_mod.export_to_json(str(out), [item], [], [])

    data = json.loads(out.read_text(encoding='utf-8'))
    rec = data['files_with_location'][0]
    assert rec['datetime'] == '2024-01-02 03:04:05'


def test_r35_2_export_to_json_keeps_datetime_object_and_none(tmp_path):
    out = tmp_path / 'out3.json'
    dt_obj = datetime(2024, 5, 6, 7, 8, 9)
    es_mod.export_to_json(
        str(out), [], [],
        [{'datetime': dt_obj, 'latitude': 1.0, 'longitude': 2.0},
         {'datetime': None, 'latitude': 3.0, 'longitude': 4.0}])

    data = json.loads(out.read_text(encoding='utf-8'))
    assert data['gps_track_data'][0]['datetime'] == dt_obj.isoformat()
    assert data['gps_track_data'][1]['datetime'] is None


# ---------------------------------------------------------------------------
# R35-3：排序指示恢复与隐藏列空白表头
# ---------------------------------------------------------------------------

def _make_rebuild_tab(mode='change_date'):
    tab = dt_mod.DateTab.__new__(dt_mod.DateTab)
    tab.app = SimpleNamespace(root=None)
    tab.status_var = _Var()
    tab.process_btn = _Btn()
    tab.scan_btn = _Btn()
    tab._lbl_folder = _Btn()
    tab._btn_browse = _Btn()
    tab._lbl_mode = _Btn()
    tab._rb_change_date = _Btn()
    tab._rb_rename = _Btn()
    tab._lbl_prefix = _Btn()
    tab._lbl_date_label = _Btn()
    tab._lbl_suffix = _Btn()
    tab._chk_skip_date = _Btn()
    tab.dry_run_check = _Btn()
    tab._chk_skip_existing = _Btn()
    tab._btn_clear = _Btn()
    tab._btn_export = _Btn()
    tab._preview_frame = _Btn()
    tab._log_frame = _Btn()
    tab.date_tree = _Tree()
    tab.rename_frame = _Frame()
    tab.operation_mode = _Var(mode)
    tab.log_text = _FakeText()
    tab.files_to_process = []
    tab._main_task_running = False
    tab._processing = False
    tab.date_sort_column = None
    tab.date_sort_reverse = False
    return tab


def test_r35_3_rebuild_ui_restores_sort_indicator_and_keeps_hidden_blank():
    tab = _make_rebuild_tab('change_date')
    tab.date_sort_column = _('文件大小')
    tab.date_sort_reverse = True

    tab.rebuild_ui()

    assert tab.date_tree.headings['文件大小']['text'] == _('文件大小') + ' ↓'
    assert tab.date_tree.headings['新文件名']['text'] == ' '
    assert tab.date_tree.headings['文件名日期']['text'] == _('文件名日期')


def test_r35_3_update_sort_indicators_keeps_hidden_column_blank():
    tab = _make_rebuild_tab('rename_file')
    tab.date_sort_column = _('文件名日期')
    tab.date_sort_reverse = False

    tab._update_sort_indicators()

    assert tab.date_tree.headings['文件名日期']['text'] == ' '
    assert tab.date_tree.headings['新文件名']['text'] == _('新文件名')


def test_r35_3_apply_mode_ui_restores_indicator_on_visible_column():
    tab = _make_rebuild_tab('rename_file')
    tab.date_sort_column = _('新文件名')
    tab.date_sort_reverse = False

    tab._apply_mode_ui()

    assert tab.date_tree.headings['新文件名']['text'] == _('新文件名') + ' ↑'
    assert tab.date_tree.headings['文件名日期']['text'] == ' '
