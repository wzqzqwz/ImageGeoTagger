# -*- coding: utf-8 -*-
"""第六十六轮审核确认问题回归测试

覆盖：
- R66-1：9 个入口拿全局锁后至 thread.start() 的启动窗口异常回滚 + geo 阈值恢复分支回滚
- R66-3：README 幻灯片「小图不放大」与下载章节跨平台说明
- R66-4：跨页路由忙提示异常保护对称、启动成功后冗余 .set 异常不误判失败
- 跨平台 .igtscan：POSIX 平台导入 Windows 反斜杠路径的 basename 归一
- R66-5：可重现源码包打包脚本与构建依赖锁定文件
"""
import json
import os
import sys
import tarfile
import threading
import tkinter as tk
import zipfile
from types import SimpleNamespace

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import ui.date_tab as dt
import ui.geo_tab as gt
import ui.dialogs as dialogs
import ui.results_window as rw_mod
from services import scan_result_service as srs
from models.media_file import FileStatus


@pytest.fixture(autouse=True)
def _mute_messageboxes(monkeypatch):
    fake = SimpleNamespace(
        showwarning=lambda *a, **k: None,
        showerror=lambda *a, **k: None,
        showinfo=lambda *a, **k: None,
        askyesno=lambda *a, **k: True,
        askstring=lambda *a, **k: None,
    )
    for mod in (dt, gt, dialogs, rw_mod):
        monkeypatch.setattr(mod, 'messagebox', fake, raising=False)
    return fake


class _Var:
    def __init__(self, v=None):
        self.v = v

    def get(self):
        return self.v

    def set(self, v):
        self.v = v


class _BadGetVar(_Var):
    def get(self):
        raise tk.TclError('invalid command name ".!entry"')


class _BadSetVar(_Var):
    def set(self, v):
        raise tk.TclError('invalid command name ".!progressbar"')


class _Widget:
    def config(self, **k):
        pass

    configure = config

    def delete(self, *a):
        pass

    def insert(self, *a):
        pass

    def see(self, *a):
        pass


class _LockApp:
    """与 MainWindow 同构的普通 Lock 互斥（测试回滚放锁不得死锁）"""

    def __init__(self):
        self.lock = threading.Lock()
        self.is_processing = False
        self.current_thread = None
        self.root = None
        self.a, self.b, self.gps_data = [], [], []
        self.threads = []
        self.posted = []

    def acquire_processing(self):
        with self.lock:
            if self.is_processing:
                return False
            self.is_processing = True
            return True

    def release_processing(self):
        with self.lock:
            self.is_processing = False

    def register_thread(self, t):
        self.threads.append(t)

    def post_to_ui(self, fn):
        self.posted.append(fn)


class _FakeThread:
    instances = []

    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self.target = target
        self.args = args
        self.daemon = daemon
        self.started = False
        self._alive = False
        _FakeThread.instances.append(self)

    def start(self):
        # 只记录启动，不在主线程同步跑 worker：用于断言启动后锁仍由任务持有
        self.started = True
        self._alive = True

    def is_alive(self):
        return self._alive

    def join(self, timeout=None):
        pass


def _make_case(key, tmp_path):
    """为 9 个入口构造可到达 acquire_processing 的最小真实类实例。

    返回 (call, apply_ui_fault)：
    - call() 执行被测入口；
    - apply_ui_fault() 在拿锁后的 UI/登记步骤注入 TclError（start 之前，worker 不会运行）。
    """
    app = _LockApp()
    p = tmp_path / 'photo_a.jpg'
    p.write_bytes(b'x')
    fp = str(p)

    if key == 'date_delete_items':
        tab = dt.DateTab.__new__(dt.DateTab)
        tab.app = app
        tab._processing = False
        tab._scanning = False
        call = lambda: dt.DateTab._delete_items(tab, [], selected_paths=[fp])

        def ui_fault():
            # _delete_items 拿锁后仅做纯 Python 变量计算，故障点在 register/start
            raise AssertionError('使用 register 故障模式')

        return app, call, None

    if key == 'date_batch_rename':
        tab = dt.DateTab.__new__(dt.DateTab)
        tab.app = app
        tab._processing = False
        tab._scanning = False
        tab._last_scan_folder = str(tmp_path)
        tab._set_ui_processing_state = lambda on: None
        tab._new_name_cache = lambda: {}
        tab._gen_new_name = lambda *a, **k: '2024-01-02_03-04-05.jpg'
        fi = {'path': fp, 'filename': 'photo_a.jpg',
              'original_date': '2024-01-02 03:04:05',
              'status': FileStatus.PENDING_RENAME}
        call = lambda: dt.DateTab._batch_rename_items(
            tab, [], {}, files=[fi])
        return app, call, lambda: setattr(
            tab, '_set_ui_processing_state',
            lambda on: (_ for _ in ()).throw(tk.TclError('ui state failed')))

    if key == 'date_scan_files':
        tab = dt.DateTab.__new__(dt.DateTab)
        tab.app = app
        tab._processing = False
        tab._scanning = False
        tab.selected_directory = _Var(str(tmp_path))
        tab.operation_mode = _Var('change_date')
        tab.skip_files_with_date = _Var(False)
        tab.skip_existing = _Var(False)
        tab._set_ui_processing_state = lambda on: None
        call = lambda: dt.DateTab.scan_files(tab)
        return app, call, lambda: setattr(tab, 'operation_mode', _BadGetVar())

    if key == 'date_start_processing':
        tab = dt.DateTab.__new__(dt.DateTab)
        tab.app = app
        tab._processing = False
        tab._scanning = False
        tab.files_to_process = [{'path': fp}]
        tab.dry_run = _Var(False)
        tab.operation_mode = _Var('change_date')
        tab.skip_existing = _Var(False)
        tab.rename_prefix = _Var('')
        tab.rename_suffix = _Var('')
        tab.date_renamer = SimpleNamespace(dry_run=False)
        tab._set_ui_processing_state = lambda on: None
        call = lambda: dt.DateTab.start_processing(tab)
        return app, call, lambda: setattr(tab, 'dry_run', _BadGetVar())

    if key == 'date_batch_dates':
        tab = dt.DateTab.__new__(dt.DateTab)
        tab.app = app
        tab._processing = False
        tab._scanning = False
        tab._set_ui_processing_state = lambda on: None
        fi = {'path': fp, 'status': FileStatus.PENDING_DATE_CHANGE,
              'new_date': '2024-01-02 03:04:05'}
        call = lambda: dt.DateTab._batch_set_dates_from_filename(
            tab, [], {}, files=[fi])
        return app, call, lambda: setattr(
            tab, '_set_ui_processing_state',
            lambda on: (_ for _ in ()).throw(tk.TclError('ui state failed')))

    if key == 'dialog_batch_loc_apply':
        dlg = dialogs.BatchLocationEditDialog.__new__(
            dialogs.BatchLocationEditDialog)
        dlg.app = app
        dlg.window = SimpleNamespace(destroy=lambda: None)
        dlg.lat_entry = _Var('30.0')
        dlg.lon_entry = _Var('120.0')
        dlg.alt_entry = _Var('')
        dlg._get_coord_system = lambda: 'wgs84'
        dlg._processing_acquired = False
        call = lambda: dialogs.BatchLocationEditDialog._apply(dlg)
        return app, call, lambda: setattr(
            dlg, 'window',
            SimpleNamespace(destroy=lambda: (_ for _ in ()).throw(
                tk.TclError('window already destroyed'))))

    if key == 'geo_start_extract':
        tab = gt.GeoTab.__new__(gt.GeoTab)
        tab.app = app
        tab.geo_selected_directory = _Var(str(tmp_path))
        tab.only_process_with_date = _Var(False)
        tab.progress_var = _Var(0)
        tab.status_var = _Var('')
        tab._geo_process_active = False
        tab.update_ui_state = lambda *a: None
        tab.result_text = _Widget()
        call = lambda: gt.GeoTab.start_extract_thread(tab)
        return app, call, lambda: setattr(tab, 'progress_var', _BadSetVar())

    if key == 'geo_start_process':
        tab = gt.GeoTab.__new__(gt.GeoTab)
        tab.app = app
        tab.time_threshold = _Var('30')
        tab._threshold_min_cache = 30
        tab._geo_process_active = False
        tab.update_ui_state = lambda *a: None
        call = lambda: gt.GeoTab.start_process_thread(tab)
        return app, call, lambda: setattr(
            tab, 'update_ui_state',
            lambda processing, thread=None: (
                (_ for _ in ()).throw(tk.TclError('ui state failed'))
                if processing else None))

    if key == 'results_delete_items':
        rw = rw_mod.ResultsWindow.__new__(rw_mod.ResultsWindow)
        rw.app = app
        rw.window = None
        item = SimpleNamespace(path=fp)
        call = lambda: rw_mod.ResultsWindow._delete_items(
            rw, None, [item], None)
        return app, call, None

    raise ValueError(key)


CASE_KEYS = [
    'date_delete_items',
    'date_batch_rename',
    'date_scan_files',
    'date_start_processing',
    'date_batch_dates',
    'dialog_batch_loc_apply',
    'geo_start_extract',
    'geo_start_process',
    'results_delete_items',
]


@pytest.mark.parametrize('case_key', CASE_KEYS)
def test_r66_1_thread_start_failure_releases_global_lock(
        case_key, tmp_path, monkeypatch):
    app, call, _ = _make_case(case_key, tmp_path)
    monkeypatch.setattr(dt, 'is_protected_backup_path', lambda p: False, raising=False)
    monkeypatch.setattr(dt, 'has_pending_restore', lambda p: False, raising=False)
    monkeypatch.setattr(dialogs, '_convert_to_wgs84', lambda lat, lon, cs: (lat, lon))
    monkeypatch.setattr(srs.os.path, 'exists', srs.os.path.exists)

    def boom(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, 'start', boom)
    with pytest.raises(Exception):
        call()
    assert app.is_processing is False, f'{case_key} 启动失败后全局锁未释放'


@pytest.mark.parametrize('case_key', CASE_KEYS)
def test_r66_1_ui_or_register_failure_releases_global_lock(
        case_key, tmp_path, monkeypatch):
    app, call, ui_fault = _make_case(case_key, tmp_path)
    monkeypatch.setattr(dt, 'is_protected_backup_path', lambda p: False, raising=False)
    monkeypatch.setattr(dt, 'has_pending_restore', lambda p: False, raising=False)
    monkeypatch.setattr(dialogs, '_convert_to_wgs84', lambda lat, lon, cs: (lat, lon))

    if ui_fault is not None:
        ui_fault()
        err = (tk.TclError, RuntimeError)
    else:
        # 纯路径/循环型启动段：以 register_thread 失败作为启动前故障点
        def bad_register(t):
            raise RuntimeError('register_thread failed')
        monkeypatch.setattr(app, 'register_thread', bad_register)
        err = (RuntimeError,)

    with pytest.raises(err):
        call()
    assert app.is_processing is False, f'{case_key} UI/登记异常后全局锁未释放'
    # 可再次正常获取锁（真实语义下不会卡后续任务）
    assert app.acquire_processing() is True
    app.release_processing()


@pytest.mark.parametrize('case_key', CASE_KEYS)
def test_r66_1_normal_launch_keeps_lock_until_worker_finishes(
        case_key, tmp_path, monkeypatch):
    app, call, _ = _make_case(case_key, tmp_path)
    monkeypatch.setattr(dt, 'is_protected_backup_path', lambda p: False, raising=False)
    monkeypatch.setattr(dt, 'has_pending_restore', lambda p: False, raising=False)
    monkeypatch.setattr(dialogs, '_convert_to_wgs84', lambda lat, lon, cs: (lat, lon))
    _FakeThread.instances.clear()
    monkeypatch.setattr(threading, 'Thread', _FakeThread)

    call()
    assert any(t.started for t in _FakeThread.instances), f'{case_key} 未启动 worker'
    assert app.is_processing is True, f'{case_key} 正常启动后主线程提前释放了全局锁'
    app.release_processing()


def test_r66_1_geo_process_threshold_restore_failure_releases_lock(
        tmp_path, monkeypatch):
    tab = gt.GeoTab.__new__(gt.GeoTab)
    app = _LockApp()
    tab.app = app
    tab._threshold_min_cache = 30

    class _BadSetVar:
        def get(self):
            return 'not-an-int'

        def set(self, v):
            raise tk.TclError('entry destroyed during reset')

    tab.time_threshold = _BadSetVar()
    tab.update_ui_state = lambda *a: None

    # 现行代码在阈值解析失败分支先 showwarning + set() 再 release_processing()，
    # set() 抛 TclError 时 release_processing 被跳过导致全局锁永久卡死
    try:
        gt.GeoTab.start_process_thread(tab)
    except Exception:
        pass
    assert app.is_processing is False


# ---------------------------------------------------------------------------
# 跨平台：.igtscan 跨系统路径 basename 归一
# ---------------------------------------------------------------------------

def test_cross_platform_date_scan_windows_path_imported_on_posix(tmp_path):
    src = tmp_path / 'win_date.igtscan'
    rows = [{
        'path': 'C:\\Users\\alice\\Photos\\IMG_0001.NEF',
        'filename': 'should_be_overridden.jpg',
        'original_date': '2024-05-01 10:00:00',
        'new_date': '2024-05-01 10-00-00',
        'file_size': 123,
    }]
    srs.export_date_scan_result(str(src), rows, source_folder='C:\\Users\\alice\\Photos')
    records, meta = srs.load_date_scan_result(str(src))
    assert len(records) == 1
    assert records[0]['filename'] == 'IMG_0001.NEF', records[0]['filename']


def test_cross_platform_geo_scan_windows_path_imported_on_posix(tmp_path):
    from models.media_file import MediaFileInfo
    src = tmp_path / 'win_geo.igtscan'
    info = MediaFileInfo(
        'placeholder.jpg', filename='placeholder.jpg',
        datetime_val=None, latitude=31.2, longitude=121.5,
        altitude=10.0, file_size=100)
    srs.export_scan_result(str(src), [info], [], [], source_folder='C:\\Pics')
    # 改写成 Windows 反斜杠绝对路径（模拟 Windows 导出、macOS 导入）
    raw = json.loads(src.read_text(encoding='utf-8'))
    raw['files_with_location'][0]['path'] = 'D:\\DCIM\\100CANON\\IMG_1234.CR3'
    src.write_text(json.dumps(raw), encoding='utf-8')

    a_list, _b, _g, _m = srs.load_scan_result(str(src))
    assert len(a_list) == 1
    assert a_list[0].filename == 'IMG_1234.CR3', a_list[0].filename


# ---------------------------------------------------------------------------
# R66-4：跨页路由异常对称与启动后冗余 .set 保护
# ---------------------------------------------------------------------------

def _route_geo_tab(monkeypatch, warn_raises=False):
    app = _LockApp()
    app.lock = threading.Lock()
    app.notebook = SimpleNamespace(select=lambda frame: None)
    tab = gt.GeoTab.__new__(gt.GeoTab)
    tab.app = app
    tab.frame = 'geo-frame'
    warns = []
    def _warn(*a, **k):
        warns.append(a)
        if warn_raises:
            raise tk.TclError('messagebox destroyed')
    monkeypatch.setattr(gt, 'messagebox', SimpleNamespace(
        showwarning=_warn, showinfo=lambda *a, **k: None))
    return tab, app, warns


def test_r66_4_geo_route_busy_warning_failure_returns_handled(monkeypatch):
    tab, app, warns = _route_geo_tab(monkeypatch, warn_raises=True)
    target = SimpleNamespace(
        _scanning=True, _processing=False, frame='date-frame',
        _scan_busy_message=lambda: 'busy')
    app.date_tab = target
    res = gt.GeoTab._route_scan_result_to_date(tab, '/tmp/x.igtscan')
    assert res == 'handled'
    assert warns  # 尝试过提示


def test_r66_4_date_route_busy_warning_failure_returns_handled(monkeypatch):
    app = _LockApp()
    app.notebook = SimpleNamespace(select=lambda frame: None)
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.app = app
    tab.frame = 'date-frame'
    monkeypatch.setattr(dt, 'messagebox', SimpleNamespace(
        showwarning=lambda *a, **k: (_ for _ in ()).throw(
            tk.TclError('messagebox destroyed')),
        showinfo=lambda *a, **k: None))
    target = SimpleNamespace(
        is_thread_running=lambda: True, frame='geo-frame',
        start_scan_import=lambda p: True)
    app.geo_tab = target
    res = dt.DateTab._route_scan_result_to_geo(tab, '/tmp/x.igtscan')
    assert res == 'handled'


def test_r66_4_route_redundant_set_failure_after_started_keeps_started(monkeypatch):
    # geo -> date
    tab_g, app_g, _ = _route_geo_tab(monkeypatch, warn_raises=False)
    app_g.notebook = SimpleNamespace(select=lambda frame: None)
    select_calls = []
    app_g.notebook = SimpleNamespace(select=lambda f: select_calls.append(f))
    bad_var = SimpleNamespace(set=lambda v: (_ for _ in ()).throw(
        tk.TclError('var destroyed')))
    app_g.date_tab = SimpleNamespace(
        _scanning=False, _processing=False, frame='date-frame',
        start_scan_import=lambda p: True, selected_directory=bad_var)
    assert gt.GeoTab._route_scan_result_to_date(
        tab_g, '/tmp/x.igtscan') == 'started'
    assert select_calls == ['date-frame'], select_calls  # 不应回切源页

    # date -> geo
    app_d = _LockApp()
    select_calls_d = []
    app_d.notebook = SimpleNamespace(select=lambda f: select_calls_d.append(f))
    tab_d = dt.DateTab.__new__(dt.DateTab)
    tab_d.app = app_d
    tab_d.frame = 'date-frame'
    monkeypatch.setattr(dt, 'messagebox', SimpleNamespace(
        showwarning=lambda *a, **k: None, showinfo=lambda *a, **k: None))
    app_d.geo_tab = SimpleNamespace(
        frame='geo-frame',
        is_thread_running=lambda: False,
        start_scan_import=lambda p: True,
        geo_selected_directory=bad_var)
    assert dt.DateTab._route_scan_result_to_geo(
        tab_d, '/tmp/y.igtscan') == 'started'
    assert select_calls_d == ['geo-frame'], select_calls_d


# ---------------------------------------------------------------------------
# R66-3 / R66-2a / R66-5：文档口径、源码包脚本与构建依赖锁定
# ---------------------------------------------------------------------------

def test_r66_3_readme_slideshow_and_windows_delivery_wording():
    text = open(os.path.join(ROOT, 'README.md'), encoding='utf-8').read()
    assert '小图也会放大显示' not in text, 'README 仍保留小图放大铺开的旧描述'
    dl_start = text.index('## 下载安装')
    dl_end = text.index('## 快速开始')
    dl = text[dl_start:dl_end]
    assert 'Windows' in dl and ('源码' in dl or 'win64.zip' in dl), (
        '下载安装章节未说明 Windows 无官方预编译包时的获取方式')


def test_r66_5_build_src_archive_script_reproducible(tmp_path):
    script = os.path.join(ROOT, 'scripts', 'build_src_archive.py')
    assert os.path.isfile(script), '缺少 scripts/build_src_archive.py 可重现源码包脚本'
    import importlib.util
    spec = importlib.util.spec_from_file_location('build_src_archive', script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    out_dir = tmp_path / 'out'
    zpath, tpath = mod.build_src_archives(ROOT, out_dir=str(out_dir))
    assert os.path.isfile(zpath) and os.path.isfile(tpath)

    with zipfile.ZipFile(zpath) as zf:
        names = set(zf.namelist())
        assert 'ImageGeoTagger/ui/slideshow.py' in names
        assert 'ImageGeoTagger/scripts/build_src_archive.py' in names
        assert 'ImageGeoTagger/requirements.txt' in names
        assert 'ImageGeoTagger/tests/test_audit_fixes_2027_01_01_round66.py' in names
        assert not any('/exiftool/' in n or n.startswith('ImageGeoTagger/exiftool') for n in names)
        assert not any('/__pycache__/' in n or '/.git/' in n or '/dist/' in n for n in names)
        init_text = zf.read('ImageGeoTagger/__init__.py').decode('utf-8')
        assert init_text == open(os.path.join(ROOT, '__init__.py'), encoding='utf-8').read()

    with tarfile.open(tpath, 'r:gz') as tf:
        tnames = set(tf.getnames())
        assert 'ImageGeoTagger/ui/slideshow.py' in tnames


def test_r66_5_requirements_build_pins_pyinstaller():
    p = os.path.join(ROOT, 'requirements-build.txt')
    assert os.path.isfile(p), '缺少 requirements-build.txt'
    text = open(p, encoding='utf-8').read()
    import re
    assert re.search(r'^pyinstaller==\d+\.\d+\.\d+', text, re.M), text
