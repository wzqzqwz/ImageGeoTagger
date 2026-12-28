"""第三十三轮审核修复回归测试（2026-12-29）

覆盖：
- R33-1：日期页主流程「按日期重命名」拦截待延迟恢复文件
- R33-2：结果窗口「从磁盘中删除」过滤待恢复/受保护备份文件（主线程 + worker 二次过滤）
- R33-3：地理页 rebuild_ui 有数据/处理中时保留状态栏文案
- R33-4：EditCoordinatesDialog._clear_gps 确认/加锁后复核待恢复状态
- R33-5：show_file_in_explorer 超时/命令缺失降级为 WARNING，不写 ERROR traceback
- R33-6：退出阶段 io_pool 关闭后不抛原始 RuntimeError；扫描线程在关闭时提前收敛
"""

import logging
import os
import subprocess
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest

import ui.date_tab as dt_mod
import ui.dialogs as dialogs_mod
import ui.geo_tab as gt_mod
import ui.main_window as mw_mod
import ui.results_window as rw_mod
import utils.cleanup_utils as cu
import utils.exif_utils as exif_utils
import utils.io_pool as ip_mod
import utils.platform_utils as pu_mod
from models.media_file import FileStatus
from ui.date_tab import DateTab
from ui.dialogs import EditCoordinatesDialog
from ui.geo_tab import GeoTab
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
    def __init__(self, value=''):
        self.value = value

    def get(self):
        return self.value

    def set(self, v):
        self.value = v


class _Combo:
    def __init__(self):
        self.data = {}
        self._cur = 0

    def __setitem__(self, k, v):
        self.data[k] = v

    def current(self, v=None):
        if v is not None:
            self._cur = v
        return self._cur

    def config(self, **kw):
        pass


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


class _SyncThread:
    """threading.Thread 替身：start() 同步执行 target，便于断言 worker 内行为。"""

    def __init__(self, target=None, daemon=None, **kw):
        self._target = target

    def start(self):
        self._target()

    def is_alive(self):
        return False


def _register_pending(path, tmp_path, content=b'ORIGINAL'):
    backup = tmp_path / 'bak.bin'
    backup.write_bytes(content)
    exif_utils._register_pending_restore(
        str(path), str(backup), orig_size=len(content))
    assert exif_utils.has_pending_restore(str(path))


def _make_geo_tab(a=None, b=None, gps=None, processed_count=0):
    tab = GeoTab.__new__(GeoTab)
    tab.app = SimpleNamespace(
        a=list(a or []), b=list(b or []), gps_data=list(gps or []),
        processed_count=processed_count)
    tab.extract_btn = _Btn()
    tab.process_btn = _Btn()
    tab._lbl_folder = _Btn()
    tab._btn_browse = _Btn()
    tab._lbl_threshold = _Btn()
    tab._lbl_default = _Btn()
    tab._chk_only_date = _Btn()
    tab._btn_show = _Btn()
    tab._btn_export = _Btn()
    tab._lbl_result = _Btn()
    tab._lbl_raw_write = _Btn()
    tab._raw_write_combo = _Combo()
    tab.raw_write_sidecar = _Var(True)
    tab.status_var = _Var()
    tab.result_text = _FakeText()
    tab._geo_process_active = False
    return tab


def _make_results_window(items_in_a):
    obj = rw_mod.ResultsWindow.__new__(rw_mod.ResultsWindow)
    released = []
    obj.window = None
    obj.app = SimpleNamespace(
        acquire_processing=lambda: True,
        release_processing=lambda: released.append(1),
        post_to_ui=lambda fn: fn(),
        register_thread=lambda t: None,
        lock=threading.Lock(),
        a=list(items_in_a),
        b=[],
        gps_data=[],
    )
    obj.refresh = lambda: None
    obj.progress_label = SimpleNamespace(config=lambda **k: None)
    obj.progress_bar = {}
    obj._released = released
    return obj


# ---------------------------------------------------------------------------
# R33-1：主流程重命名拦截待延迟恢复文件
# ---------------------------------------------------------------------------

def _make_rename_tab():
    tab = DateTab.__new__(DateTab)
    tab.app = SimpleNamespace(root=None)
    tab._cached_original_dt = lambda fi: datetime(2020, 1, 2, 3, 4, 5)
    tab._gen_new_name = (
        lambda fp, existing, fi, prefix='', suffix='':
        '2020-01-02_03-04-05.jpg')
    return tab


def test_r33_1_rename_entry_blocked_pending_restore(tmp_path):
    f = tmp_path / '01.jpg'
    f.write_bytes(b'CORRUPT-NEW-CONTENT')
    _register_pending(f, tmp_path, content=b'ORIGINAL')
    tab = _make_rename_tab()
    fi = {
        'path': str(f), 'filename': f.name,
        'original_date': '2020-01-02 03:04:05', 'new_date': None,
    }

    updates = tab._process_single_file_rename(fi, False, '', '')

    assert updates['status'] == FileStatus.FAILED
    assert '无法恢复原文件' in updates.get('status_detail', '')
    assert sorted(p.name for p in tmp_path.iterdir()) == ['01.jpg', 'bak.bin']
    # 自动恢复后目录仅保留原文件，不会出现「旧文件 + 未恢复新名副本」双份
    restored, remaining = exif_utils.retry_pending_restores()
    assert (restored, remaining) == (1, 0)
    assert sorted(p.name for p in tmp_path.iterdir()) == ['01.jpg']
    assert f.read_bytes() == b'ORIGINAL'


def test_r33_1_rename_dry_run_not_blocked_by_pending(tmp_path):
    f = tmp_path / '01.jpg'
    f.write_bytes(b'ORIGINAL')
    _register_pending(f, tmp_path)
    tab = _make_rename_tab()
    fi = {
        'path': str(f), 'filename': f.name,
        'original_date': '2020-01-02 03:04:05', 'new_date': None,
    }

    updates = tab._process_single_file_rename(fi, True, '', '')

    assert updates['status'] == FileStatus.DRY_RUN
    assert f.exists() and not (tmp_path / '2020-01-02_03-04-05.jpg').exists()


def test_r33_1_rename_normal_file_still_renamed(tmp_path):
    f = tmp_path / '01.jpg'
    f.write_bytes(b'ORIGINAL')
    tab = _make_rename_tab()
    fi = {
        'path': str(f), 'filename': f.name,
        'original_date': '2020-01-02 03:04:05', 'new_date': None,
    }

    updates = tab._process_single_file_rename(fi, False, '', '')

    assert updates['status'] == FileStatus.RENAMED
    assert (tmp_path / '2020-01-02_03-04-05.jpg').exists()
    assert not f.exists()


# ---------------------------------------------------------------------------
# R33-2：结果窗口删除过滤待恢复/受保护备份
# ---------------------------------------------------------------------------

def test_r33_2_results_delete_blocked_pending_restore(tmp_path, monkeypatch):
    f = tmp_path / '02.jpg'
    f.write_bytes(b'ORIGINAL')
    _register_pending(f, tmp_path)
    item = SimpleNamespace(path=str(f))
    obj = _make_results_window([item])
    warns, asked, sent = [], [], []
    monkeypatch.setattr(rw_mod, 'send_to_recycle_bin',
                        lambda paths: sent.append(list(paths)) or (len(paths), []))
    monkeypatch.setattr(rw_mod.messagebox, 'showwarning',
                        lambda *a, **k: warns.append(a))
    monkeypatch.setattr(rw_mod.messagebox, 'askyesno',
                        lambda *a, **k: asked.append(a) or True)
    monkeypatch.setattr(rw_mod.threading, 'Thread', _SyncThread)
    monkeypatch.setattr(rw_mod, 'pulse_progress', lambda *a, **k: None)

    obj._delete_items(None, [item], None)

    assert not sent
    assert any('尚待自动恢复' in w[1] for w in warns)
    assert not asked
    assert item in obj.app.a
    assert obj._released == [1] or obj._released == []


def test_r33_2_results_delete_blocked_protected_backup(tmp_path, monkeypatch):
    bak = tmp_path / 'photo.igt_backup_2020.jpg'
    bak.write_bytes(b'backup')
    cu.protect_backup_path(str(bak))
    try:
        item = SimpleNamespace(path=str(bak))
        obj = _make_results_window([item])
        warns, asked, sent = [], [], []
        monkeypatch.setattr(rw_mod, 'send_to_recycle_bin',
                            lambda paths: sent.append(list(paths)) or (len(paths), []))
        monkeypatch.setattr(rw_mod.messagebox, 'showwarning',
                            lambda *a, **k: warns.append(a))
        monkeypatch.setattr(rw_mod.messagebox, 'askyesno',
                            lambda *a, **k: asked.append(a) or True)
        monkeypatch.setattr(rw_mod.threading, 'Thread', _SyncThread)
        monkeypatch.setattr(rw_mod, 'pulse_progress', lambda *a, **k: None)

        obj._delete_items(None, [item], None)

        assert not sent
        assert any('延迟恢复保护中' in w[1] for w in warns)
        assert not asked
        assert item in obj.app.a
    finally:
        cu.unprotect_backup_path(str(bak))


def test_r33_2_results_delete_filters_pending_and_keeps_normal(tmp_path, monkeypatch):
    pending_f = tmp_path / 'p.jpg'
    pending_f.write_bytes(b'P')
    _register_pending(pending_f, tmp_path)
    normal_f = tmp_path / 'n.jpg'
    normal_f.write_bytes(b'N')
    p_item = SimpleNamespace(path=str(pending_f))
    n_item = SimpleNamespace(path=str(normal_f))
    obj = _make_results_window([p_item, n_item])
    warns, asked, sent = [], [], []

    def fake_send(paths):
        sent.append(list(paths))
        for p in paths:
            if os.path.exists(p):
                os.remove(p)
        return len(paths), []

    monkeypatch.setattr(rw_mod, 'send_to_recycle_bin', fake_send)
    monkeypatch.setattr(rw_mod.messagebox, 'showwarning',
                        lambda *a, **k: warns.append(a))
    monkeypatch.setattr(rw_mod.messagebox, 'askyesno',
                        lambda *a, **k: asked.append(a) or True)
    monkeypatch.setattr(rw_mod.threading, 'Thread', _SyncThread)
    monkeypatch.setattr(rw_mod, 'pulse_progress', lambda *a, **k: None)

    obj._delete_items(None, [p_item, n_item], None)

    assert sent == [[str(normal_f)]]
    assert any('尚待自动恢复' in w[1] for w in warns)
    assert asked
    assert p_item in obj.app.a
    assert n_item not in obj.app.a


def test_r33_2_results_delete_worker_second_filter(tmp_path, monkeypatch):
    f = tmp_path / '03.jpg'
    f.write_bytes(b'ORIGINAL')
    item = SimpleNamespace(path=str(f))
    obj = _make_results_window([item])
    warns, sent = [], []
    monkeypatch.setattr(rw_mod, 'send_to_recycle_bin',
                        lambda paths: sent.append(list(paths)) or (len(paths), []))
    monkeypatch.setattr(rw_mod.messagebox, 'showwarning',
                        lambda *a, **k: warns.append(a))

    def _ask(*a, **k):
        # 确认框打开期间文件进入延迟恢复状态
        _register_pending(f, tmp_path)
        return True

    monkeypatch.setattr(rw_mod.messagebox, 'askyesno', _ask)
    monkeypatch.setattr(rw_mod.threading, 'Thread', _SyncThread)
    monkeypatch.setattr(rw_mod, 'pulse_progress', lambda *a, **k: None)

    obj._delete_items(None, [item], None)

    assert not sent
    assert item in obj.app.a
    assert any('尚待自动恢复' in w[1] for w in warns)


# ---------------------------------------------------------------------------
# R33-3：地理页 rebuild_ui 状态栏保留
# ---------------------------------------------------------------------------

def test_r33_3_geo_rebuild_ui_preserves_status_with_data():
    tab = _make_geo_tab(a=[object()], processed_count=1)
    tab.status_var.value = '提取进度: 3/3'
    GeoTab.rebuild_ui(tab)
    assert tab.status_var.value == '提取进度: 3/3'


def test_r33_3_geo_rebuild_ui_preserves_status_when_processing():
    tab = _make_geo_tab()
    tab._geo_process_active = True
    tab.status_var.value = '处理进度: 1/2'
    GeoTab.rebuild_ui(tab)
    assert tab.status_var.value == '处理进度: 1/2'


def test_r33_3_geo_rebuild_ui_resets_status_when_empty():
    tab = _make_geo_tab()
    tab.status_var.value = '提取进度: 3/3'
    GeoTab.rebuild_ui(tab)
    assert tab.status_var.value == _('就绪：请选择文件夹')


# ---------------------------------------------------------------------------
# R33-4：_clear_gps 确认/加锁后复核待恢复状态
# ---------------------------------------------------------------------------

def test_r33_4_clear_gps_rechecks_pending_after_confirm(tmp_path, monkeypatch):
    f = tmp_path / 'photo.jpg'
    f.write_bytes(b'1234')
    dlg = EditCoordinatesDialog.__new__(EditCoordinatesDialog)
    released = []
    dlg.app = SimpleNamespace(acquire_processing=lambda: True,
                              release_processing=lambda: released.append(1))
    dlg.file_info = SimpleNamespace(path=str(f), filename='photo.jpg')
    dlg._processing_acquired = False
    dlg.window = None
    warns = []
    applied = []

    def _ask(*a, **k):
        _register_pending(f, tmp_path)
        return True

    monkeypatch.setattr(dialogs_mod.messagebox, 'askyesno', _ask)
    monkeypatch.setattr(dialogs_mod.messagebox, 'showwarning',
                        lambda *a, **k: warns.append(a))
    dlg._async_apply_to_file = lambda *a, **k: applied.append(a)

    dlg._clear_gps()

    assert warns and '尚待自动恢复' in warns[0][1]
    assert not applied
    assert released == [1]
    assert dlg._processing_acquired is False


# ---------------------------------------------------------------------------
# R33-5：show_file_in_explorer 超时降级日志
# ---------------------------------------------------------------------------

def test_r33_5_show_file_in_explorer_timeout_warns_not_error(tmp_path, monkeypatch, caplog):
    target = tmp_path / 'secret_user_dir' / '2018-04-29_09-35-24.NEF'
    monkeypatch.setattr(pu_mod.platform, 'system', lambda: 'Darwin')

    def _timeout(*a, **k):
        raise subprocess.TimeoutExpired(cmd=['open', '-R', str(target)], timeout=5)

    monkeypatch.setattr(pu_mod.subprocess, 'run', _timeout)
    with caplog.at_level(logging.WARNING, logger='igt'):
        status = pu_mod.show_file_in_explorer(str(target))

    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert status == 'timeout'
    assert not errors
    assert warnings
    msg = warnings[0].getMessage()
    assert '2018-04-29_09-35-24.NEF' in msg
    assert 'secret_user_dir' not in msg


def test_r33_5_show_file_in_explorer_missing_command_warns_not_error(tmp_path, monkeypatch, caplog):
    target = tmp_path / 'photo.jpg'
    monkeypatch.setattr(pu_mod.platform, 'system', lambda: 'Darwin')

    def _missing(*a, **k):
        raise FileNotFoundError('open')

    monkeypatch.setattr(pu_mod.subprocess, 'run', _missing)
    with caplog.at_level(logging.WARNING, logger='igt'):
        status = pu_mod.show_file_in_explorer(str(target))

    assert status == 'unavailable'
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_r33_5_show_file_in_explorer_success(tmp_path, monkeypatch):
    target = tmp_path / 'photo.jpg'
    calls = []
    monkeypatch.setattr(pu_mod.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(pu_mod.subprocess, 'run',
                        lambda cmd, **k: calls.append(cmd))
    assert pu_mod.show_file_in_explorer(str(target)) == 'ok'
    assert calls and calls[0][:2] == ['open', '-R']


# ---------------------------------------------------------------------------
# R33-6：退出阶段 io_pool 关闭与扫描线程收敛
# ---------------------------------------------------------------------------

def test_r33_6_io_pool_submit_after_shutdown_raises_specific(monkeypatch):
    monkeypatch.setattr(ip_mod, '_shutting_down', True)
    with pytest.raises(ip_mod.IoPoolShutdownError):
        ip_mod.io_pool()


def test_r33_6_schedule_cleanup_skips_silently_when_shutting_down(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(ip_mod, '_shutting_down', True)
    with caplog.at_level(logging.ERROR, logger='igt'):
        fut = cu.schedule_folder_cleanup(str(tmp_path))
    assert fut is None
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_r33_6_purge_backup_cache_skips_when_shutting_down(monkeypatch):
    monkeypatch.setattr(ip_mod, '_shutting_down', True)
    assert cu.purge_backup_cache_async() is None


def test_r33_6_scan_thread_exits_when_closing(tmp_path, monkeypatch):
    (tmp_path / 'a.jpg').write_bytes(b'x')
    tab = DateTab.__new__(DateTab)
    tab.app = SimpleNamespace(root=None, _closing=True,
                              post_to_ui=lambda fn: None,
                              release_processing=lambda: None)
    cleaned = []
    monkeypatch.setattr(dt_mod, 'schedule_folder_cleanup',
                        lambda *a, **k: cleaned.append(a))
    monkeypatch.setattr(dt_mod, 'io_pool',
                        lambda: (_ for _ in ()).throw(AssertionError('不应提交任务')))

    dt_mod.DateTab._scan_thread(tab, str(tmp_path), 'change_date', False, True)

    assert not cleaned


def test_r33_6_scan_thread_stops_mid_walk_when_closing(tmp_path, monkeypatch):
    (tmp_path / 'a.jpg').write_bytes(b'x')
    (tmp_path / 'b.jpg').write_bytes(b'x')
    tab = DateTab.__new__(DateTab)
    tab.app = SimpleNamespace(root=None, _closing=False,
                              post_to_ui=lambda fn: None,
                              release_processing=lambda: None)
    tab._last_scan_folder = ''
    tab.status_var = _Var()
    tab.progress_var = _Var()

    def fake_walk(folder, onerror=None):
        yield (str(tmp_path), [], ['a.jpg'])
        tab.app._closing = True
        yield (str(tmp_path), [], ['b.jpg'])

    monkeypatch.setattr(dt_mod.os, 'walk', fake_walk)
    cleaned = []
    monkeypatch.setattr(dt_mod, 'schedule_folder_cleanup',
                        lambda *a, **k: cleaned.append(a))
    monkeypatch.setattr(dt_mod, 'io_pool',
                        lambda: (_ for _ in ()).throw(AssertionError('不应提交任务')))

    dt_mod.DateTab._scan_thread(tab, str(tmp_path), 'change_date', False, True)

    assert not cleaned


def test_r33_6_force_close_sets_closing_and_signals_tabs(monkeypatch):
    mw = mw_mod.MainWindow.__new__(mw_mod.MainWindow)
    destroyed = []
    mw.root = SimpleNamespace(destroy=lambda: destroyed.append(True))
    mw._save_window_geometry = lambda: None
    mw.lock = threading.Lock()
    mw._closing = False
    mw.edit_windows = []
    mw.geo_tab = SimpleNamespace(_stop_event=threading.Event())
    mw.date_tab = SimpleNamespace(_stop_event=threading.Event())

    def _worker():
        mw.date_tab._stop_event.wait(timeout=1.0)

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    mw.background_threads = [t]

    monkeypatch.setattr(mw_mod.messagebox, 'askyesno', lambda *a, **k: True)
    monkeypatch.setattr(cu, 'wait_pending_cleanup_tasks', lambda timeout=0: None)
    monkeypatch.setattr(exif_utils, 'close_exiftool_pool', lambda: None)

    mw._on_window_close()

    assert mw._closing is True
    assert mw.date_tab._stop_event.is_set()
    assert mw.geo_tab._stop_event.is_set()
    assert not t.is_alive()
    assert destroyed == [True]
