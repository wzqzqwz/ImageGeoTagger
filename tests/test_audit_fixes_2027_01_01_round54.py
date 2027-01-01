"""第五十四轮审核修复回归测试（2027-01-01）

覆盖：
  - R54-1 tkinterdnd2 原生库加载失败回退普通 Tk 后，拖放注册安全降级不抛错，
         MainWindow 可在普通 tk.Tk() 根窗口上正常构造
  - R54-2 幻灯片在图片真正显示完成后再启动切换计时，慢解码不跳图
  - R54-3 结果窗口/日期页右键「打开」失败弹窗提示并记日志
  - R54-4 Tk 回调异常写入应用日志（打包版 stderr=None 不再静默丢失）
  - R54-5 GPX 坐标复制剪贴板异常兜底
  - R54-6 批量重命名生成名按当前平台规则校验（Windows 非法字符/保留设备名）
  - R54-7 README / spec 最低系统声明与 PyInstaller 6 工具链对齐
"""

import json
import os
import queue
import tkinter as tk
import types
from datetime import datetime

import pytest


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------------------
# R54-1：拖放注册安全降级
# ---------------------------------------------------------------------------

class _FakeDndWidget:
    def __init__(self, fail=None):
        self.fail = fail
        self.registered = []
        self.bound = []

    def drop_target_register(self, types_):
        if self.fail is not None:
            raise self.fail
        self.registered.append(types_)

    def dnd_bind(self, seq, cb):
        self.bound.append((seq, cb))


def test_register_drop_target_noop_when_dnd_types_none():
    from ui import tk_safe
    widget = _FakeDndWidget()
    assert tk_safe.register_drop_target(widget, None, lambda e: None) is False
    assert widget.registered == [] and widget.bound == []


def test_register_drop_target_swallows_tcl_error_and_logs(monkeypatch):
    from ui import tk_safe
    warnings = []
    monkeypatch.setattr(tk_safe, 'log_warning',
                        lambda *a, **k: warnings.append(a))
    widget = _FakeDndWidget(
        fail=tk.TclError('invalid command name "tkdnd::drop_target"'))
    ok = tk_safe.register_drop_target(widget, 'DND_Files', lambda e: None)
    assert ok is False
    assert warnings and 'tkdnd' in str(warnings[0][0])


def test_register_drop_target_binds_callback_on_success():
    from ui import tk_safe
    widget = _FakeDndWidget()
    cb = lambda e: None  # noqa: E731
    assert tk_safe.register_drop_target(widget, 'DND_Files', cb) is True
    assert widget.registered == ['DND_Files']
    assert widget.bound == [('<<Drop>>', cb)]


def test_mainwindow_builds_on_plain_tk_root(tmp_path):
    """普通 tk.Tk() 根窗口（tkdnd 未加载）下 MainWindow 构造不应抛 TclError"""
    try:
        root = tk.Tk()
        root.withdraw()
    except Exception:
        pytest.skip('无可用图形显示环境')
    try:
        from ui.main_window import MainWindow
        win = MainWindow(root)
        assert win is not None
    finally:
        try:
            root.destroy()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# R54-2：幻灯片慢解码不跳图
# ---------------------------------------------------------------------------

class _Var:
    def __init__(self, value=''):
        self.value = value

    def set(self, v):
        self.value = v

    def get(self):
        return self.value


class _FakeLabel:
    def __init__(self):
        self.configures = []

    def configure(self, **kw):
        self.configures.append(kw)


class _FakeWindow:
    def __init__(self):
        self.jobs = {}
        self.next_id = 0
        self.cancelled = []

    def after(self, ms, fn=None):
        self.next_id += 1
        self.jobs[self.next_id] = (ms, fn)
        return self.next_id

    def after_cancel(self, job):
        self.cancelled.append(job)
        self.jobs.pop(job, None)

    def title(self, *a):
        pass


def _make_slideshow(paths, playing=True):
    import ui.slideshow as sw
    sl = sw.SlideshowWindow.__new__(sw.SlideshowWindow)
    sl.paths = list(paths)
    sl.total = len(paths)
    sl.index = 0
    sl.parent = None
    sl.app = None
    sl.playing = playing
    sl._closed = False
    sl._job = None
    sl._resize_job = None
    sl._load_token = 0
    sl._loaded_size = None
    sl._photo = None
    sl._base_title = ''
    sl._load_queue = queue.Queue()
    sl.window = _FakeWindow()
    sl.display = _FakeLabel()
    sl._header_var = _Var()
    sl._hint_var = _Var()
    sl._update_hint = lambda: None
    sl._display_size = lambda: (800, 600)
    return sl


class _SyncThread:
    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


def test_show_index_does_not_schedule_timer_before_display(
        tmp_path, monkeypatch):
    from PIL import Image
    import ui.slideshow as sw
    path = str(tmp_path / 'photo.png')
    Image.new('RGB', (20, 10), (1, 2, 3)).save(path)
    sl = _make_slideshow([path, 'next.jpg'])
    monkeypatch.setattr(sw.threading, 'Thread', _SyncThread)
    sentinel = object()
    monkeypatch.setattr(sw.ImageTk, 'PhotoImage', lambda *a, **k: sentinel)
    sl._show_index(0)
    # 解码未完成、图片未显示前不启动切换计时
    assert sl._job is None
    assert sl.window.jobs == {}
    sl._poll_loaded()
    assert sl._photo is sentinel
    assert sl._job in sl.window.jobs
    ms, fn = sl.window.jobs[sl._job]
    assert ms == sw.SLIDESHOW_INTERVAL_MS
    assert fn == sl._advance


def test_slow_decode_shows_every_image_in_order(tmp_path, monkeypatch):
    """模拟慢解码：每次解码完成后才显示并开始计时，三张图全部依次显示"""
    from PIL import Image
    import ui.slideshow as sw
    paths = []
    for name in ('a.png', 'b.png', 'c.png'):
        p = str(tmp_path / name)
        Image.new('RGB', (20, 10), (1, 2, 3)).save(p)
        paths.append(p)
    sl = _make_slideshow(paths)
    monkeypatch.setattr(sw.threading, 'Thread', _SyncThread)
    sentinel = object()
    monkeypatch.setattr(sw.ImageTk, 'PhotoImage', lambda *a, **k: sentinel)
    shown = []

    def _record_show_image(pil_img):
        # 复刻真实 _show_image 的末尾调度，并记录显示顺序
        sl._photo = sentinel
        sl.display.configure(image=sentinel, text='', anchor='center')
        shown.append(sl.index)
        sl._schedule_next()

    monkeypatch.setattr(sl, '_show_image', _record_show_image)

    sl._show_index(0)
    assert shown == [] and sl._job is None
    for expected in (0, 1, 2):
        # 解码结果到达 → 显示当前图并启动计时
        sl._poll_loaded()
        assert shown[-1] == expected
        assert sl._job in sl.window.jobs
        ms, fn = sl.window.jobs[sl._job]
        assert ms == sw.SLIDESHOW_INTERVAL_MS
        # 定时器到期：切到下一张（最后一张切完后停止）
        sl.window.jobs.pop(sl._job, None)
        fn()
        if expected < 2:
            assert sl.index == expected + 1
            # 新图解码完成前没有待触发的切换计时
            assert sl._job is None
    assert shown == [0, 1, 2]
    assert sl.playing is False


def test_step_cancels_previous_timer(tmp_path, monkeypatch):
    from PIL import Image
    import ui.slideshow as sw
    p0 = str(tmp_path / 'a.png')
    p1 = str(tmp_path / 'b.png')
    Image.new('RGB', (20, 10), (1, 2, 3)).save(p0)
    Image.new('RGB', (20, 10), (1, 2, 3)).save(p1)
    sl = _make_slideshow([p0, p1])
    monkeypatch.setattr(sw.threading, 'Thread', _SyncThread)
    monkeypatch.setattr(sw.ImageTk, 'PhotoImage', lambda *a, **k: object())
    sl._show_index(0)
    sl._poll_loaded()
    first_job = sl._job
    assert first_job in sl.window.jobs
    sl.step(1)
    # 手动切换：旧计时被取消，新图显示前不启动新计时
    assert first_job in sl.window.cancelled
    assert sl._job is None
    sl._poll_loaded()
    assert sl._job is not None and sl._job != first_job


# ---------------------------------------------------------------------------
# R54-3：右键「打开」失败提示 + 记日志
# ---------------------------------------------------------------------------

def test_results_window_open_file_failure_shows_error(monkeypatch, tmp_path):
    from ui import results_window as rw
    f = tmp_path / 'existing.jpg'
    f.write_bytes(b'x')
    errors, logs = [], []
    monkeypatch.setattr(
        rw, 'open_file_with_system',
        lambda p: (_ for _ in ()).throw(
            Exception('无法打开文件：没有关联的默认程序或文件已损坏')))
    monkeypatch.setattr(rw.messagebox, 'showerror',
                        lambda title, msg, parent=None: errors.append((title, msg)))
    monkeypatch.setattr(rw, 'log_exc', lambda *a, **k: logs.append(a))
    win = rw.ResultsWindow.__new__(rw.ResultsWindow)
    win.window = object()
    win._open_file_with_system(str(f))
    assert errors and '无法打开文件' in errors[0][1]
    assert 'open (' not in errors[0][1]
    assert logs


def test_results_window_open_file_success_no_error(monkeypatch, tmp_path):
    from ui import results_window as rw
    f = tmp_path / 'ok.jpg'
    f.write_bytes(b'x')
    calls, errors = [], []
    monkeypatch.setattr(rw, 'open_file_with_system', lambda p: calls.append(p))
    monkeypatch.setattr(rw.messagebox, 'showerror',
                        lambda *a, **k: errors.append(a))
    win = rw.ResultsWindow.__new__(rw.ResultsWindow)
    win.window = object()
    win._open_file_with_system(str(f))
    assert calls == [str(f)] and errors == []


def test_date_tab_open_file_failure_shows_error(monkeypatch, tmp_path):
    from ui import date_tab as dt
    f = tmp_path / 'existing.jpg'
    f.write_bytes(b'x')
    errors, logs = [], []
    monkeypatch.setattr(
        dt, 'open_file_with_system',
        lambda p: (_ for _ in ()).throw(Exception('当前系统不支持自动打开文件')))
    monkeypatch.setattr(dt.messagebox, 'showerror',
                        lambda title, msg, parent=None: errors.append((title, msg)))
    monkeypatch.setattr(dt, 'log_exc', lambda *a, **k: logs.append(a))
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.app = types.SimpleNamespace(root=object())
    tab._open_file_with_system(str(f))
    assert errors and ('无法打开' in errors[0][1] or '不支持' in errors[0][1])
    assert logs


# ---------------------------------------------------------------------------
# R54-4：Tk 回调异常写入应用日志
# ---------------------------------------------------------------------------

def test_tk_callback_exception_writes_app_log(monkeypatch):
    import main as main_mod
    from utils import logging_utils
    recorded = []

    class _Recorder:
        def error(self, msg, *args):
            recorded.append(msg % args if args else msg)

    monkeypatch.setattr(logging_utils, 'get_logger', lambda: _Recorder())
    try:
        raise ValueError('boom-in-callback')
    except ValueError:
        import sys
        exc, val, tb = sys.exc_info()
    main_mod._tk_callback_exception(exc, val, tb)
    assert recorded and 'Tk 回调异常' in recorded[0]
    assert 'boom-in-callback' in recorded[0]


def test_main_installs_report_callback_exception(monkeypatch, tmp_path):
    import main as main_mod

    class _FakeRoot:
        def withdraw(self):
            pass

        def mainloop(self):
            pass

        def iconbitmap(self, *a, **k):
            pass

        def iconphoto(self, *a, **k):
            pass

    fake_root = _FakeRoot()
    shown = []
    monkeypatch.setattr(main_mod, 'hide_console_window', lambda: None)
    monkeypatch.setattr(main_mod, 'setup_logging', lambda: None)
    monkeypatch.setattr(main_mod, 'purge_backup_cache_async', lambda: None)
    monkeypatch.setattr(main_mod, '_apply_macos_system_dialog_language',
                        lambda: None)
    monkeypatch.setattr(main_mod, 'get_app_dir', lambda: str(tmp_path))
    monkeypatch.setattr(main_mod, 'log_exc', lambda *a, **k: None)
    monkeypatch.setattr(main_mod, 'MainWindow',
                        lambda root: shown.append(root))
    monkeypatch.setattr(main_mod.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(main_mod.tk, 'Tk', lambda: fake_root)
    monkeypatch.setattr(main_mod, '_HAS_DND', False)
    main_mod.main()
    assert shown == [fake_root]
    assert fake_root.report_callback_exception is main_mod._tk_callback_exception


# ---------------------------------------------------------------------------
# R54-5：GPX 坐标复制剪贴板异常兜底
# ---------------------------------------------------------------------------

def _make_results_window():
    from ui import results_window as rw
    win = rw.ResultsWindow.__new__(rw.ResultsWindow)
    win.window = object()
    return win


def test_copy_gpx_coords_clipboard_error_shows_error(monkeypatch):
    from ui import results_window as rw
    infos, errors, logs = [], [], []

    class _BadRoot:
        def clipboard_clear(self):
            raise tk.TclError('no display name')

        def clipboard_append(self, text):
            pass

    win = _make_results_window()
    win.app = types.SimpleNamespace(root=_BadRoot())
    monkeypatch.setattr(rw.messagebox, 'showinfo',
                        lambda *a, **k: infos.append(a))
    monkeypatch.setattr(rw.messagebox, 'showerror',
                        lambda title, msg, parent=None: errors.append((title, msg)))
    monkeypatch.setattr(rw, 'log_exc', lambda *a, **k: logs.append(a))
    win._copy_gpx_coords({'latitude': 31.2, 'longitude': 121.5, 'altitude': 5})
    assert errors and errors[0][1] == rw._('复制到剪贴板失败')
    assert infos == []
    assert logs


def test_copy_gpx_coords_success_shows_copied(monkeypatch):
    from ui import results_window as rw
    infos, errors = [], []

    class _GoodRoot:
        def __init__(self):
            self.copied = []

        def clipboard_clear(self):
            self.copied.append(None)

        def clipboard_append(self, text):
            self.copied.append(text)

    root = _GoodRoot()
    win = _make_results_window()
    win.app = types.SimpleNamespace(root=root)
    monkeypatch.setattr(rw.messagebox, 'showinfo',
                        lambda title, msg, parent=None: infos.append((title, msg)))
    monkeypatch.setattr(rw.messagebox, 'showerror',
                        lambda *a, **k: errors.append(a))
    win._copy_gpx_coords({'latitude': 31.2, 'longitude': 121.5, 'altitude': None})
    assert errors == []
    assert infos and infos[0][0] == rw._('已复制')
    assert any(isinstance(x, str) and '31.2' in x for x in root.copied)


# ---------------------------------------------------------------------------
# R54-6：批量重命名生成名的平台命名校验
# ---------------------------------------------------------------------------

def test_validate_new_filename_platform_rules():
    from ui import date_tab as dt
    illegal = dt._('文件名包含非法字符')
    sep = dt._('文件名不能包含路径分隔符')
    # 通用：路径分隔符
    assert dt._validate_new_filename('a/b.jpg', system='Linux') == sep
    # Linux：':' 合法
    assert dt._validate_new_filename('a:b.jpg', system='Linux') == ''
    # macOS：':' 非法
    assert dt._validate_new_filename('a:b.jpg', system='Darwin') == illegal
    # Windows：非法字符 / 结尾空格点 / 保留设备名
    for bad in ('a:b.jpg', 'a*b.jpg', 'a?b.jpg', 'a<b>.jpg', 'a|b.jpg',
                'a"b.jpg', 'trail ', 'trail.', 'CON.jpg', 'con', 'NUL.txt',
                'COM1.jpg', 'LPT9'):
        assert dt._validate_new_filename(bad, system='Windows') == illegal, bad
    assert dt._validate_new_filename('IMG_2024-01-02_03-04-05.jpg',
                                     system='Windows') == ''
    # 反斜杠在 Windows 上是非法路径字符（真机 Windows 上由 basename 判为分隔符，
    # POSIX 宿主上由 Windows 非法字符正则拦截），在 Linux 上是普通字符
    assert dt._validate_new_filename('a\\b.jpg', system='Windows') in (sep, illegal)
    assert dt._validate_new_filename('a\\b.jpg', system='Linux') == ''
    # 空名
    assert dt._validate_new_filename('', system='Linux') == illegal


def test_validate_new_filename_does_not_depend_on_host_basename(monkeypatch):
    """分隔符判断按目标平台语义而非宿主 os.path.basename。

    Windows 宿主上 ntpath.basename('a:b.jpg') 会把 ':' 当盘符分隔符剥掉，
    导致按 Linux 规则校验时误报路径分隔符；这里固定宿主 basename 返回
    固定值，验证实现不依赖宿主路径模块语义。
    """
    from ui import date_tab as dt
    monkeypatch.setattr(dt.os.path, 'basename', lambda p: 'b.jpg')
    assert dt._validate_new_filename('a:b.jpg', system='Linux') == ''
    assert dt._validate_new_filename('a:b.jpg', system='Darwin') == dt._('文件名包含非法字符')
    assert dt._validate_new_filename('a/b.jpg', system='Linux') == dt._('文件名不能包含路径分隔符')
    assert dt._validate_new_filename('a\\b.jpg', system='Windows') == dt._('文件名不能包含路径分隔符')


def _make_rename_tab(prefix='', suffix=''):
    from ui import date_tab as dt
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.rename_prefix = _Var(prefix)
    tab.rename_suffix = _Var(suffix)
    tab._path_exists = lambda path, cache=None: False
    tab._reserve_target_name = lambda path, cache=None: None
    return tab


def test_gen_new_name_rejects_windows_illegal_prefix(monkeypatch):
    from ui import date_tab as dt
    monkeypatch.setattr(dt.platform, 'system', lambda: 'Windows')
    tab = _make_rename_tab(prefix='a:b')
    name = tab._gen_new_name(
        '/tmp/IMG_0001.jpg', datetime(2024, 1, 2, 3, 4, 5))
    assert name is None
    # 合法前缀仍正常生成
    ok_tab = _make_rename_tab(prefix='IMG_')
    ok = ok_tab._gen_new_name(
        '/tmp/IMG_0001.jpg', datetime(2024, 1, 2, 3, 4, 5))
    assert ok == 'IMG_2024-01-02_03-04-05.jpg'


def test_gen_new_name_rejects_windows_reserved_suffix(monkeypatch):
    from ui import date_tab as dt
    monkeypatch.setattr(dt.platform, 'system', lambda: 'Windows')
    # 无扩展名且后缀为空格 → 结尾空格（Windows 资源管理器会截断）
    tab = _make_rename_tab(prefix='', suffix=' ')
    name = tab._gen_new_name(
        '/tmp/photo', datetime(2024, 1, 2, 3, 4, 5))
    assert name is None


def test_process_single_file_rename_invalid_name_reports_failed(monkeypatch):
    from ui import date_tab as dt
    from models.media_file import FileStatus
    monkeypatch.setattr(dt.platform, 'system', lambda: 'Windows')
    tab = _make_rename_tab()
    dt_dt = datetime(2024, 1, 2, 3, 4, 5)
    tab._cached_original_dt = lambda fi: dt_dt
    fi = {'path': '/tmp/IMG_0001.jpg', 'filename': 'IMG_0001.jpg',
          'original_date': dt_dt}
    res = tab._process_single_file_rename(
        fi, dry_run=True, prefix_val='a:b', suffix_val='')
    assert res['status'] == FileStatus.FAILED
    assert res['status_detail'] == dt._('文件名包含非法字符')


# ---------------------------------------------------------------------------
# R54-7：README / spec 平台声明对齐
# ---------------------------------------------------------------------------

def test_readme_platform_requirements_updated():
    text = open(os.path.join(ROOT, 'README.md'), encoding='utf-8').read()
    assert 'Windows 8+' in text
    # 源码运行最低版本与官方 arm64 发布产物最低版本分别声明
    assert 'macOS 10.15+' in text
    assert 'macOS 11' in text
    assert 'Windows 7+' not in text


def test_spec_ls_minimum_system_version_matches_toolchain():
    text = open(os.path.join(ROOT, 'ImageGeoTagger.spec'),
                encoding='utf-8').read()
    # R58-3 起按是否内置 Perl 动态取 11.0/10.15（官方产物内置 Perl → 11.0），
    # 并可用 IGT_LS_MINIMUM_SYSTEM_VERSION 覆盖
    assert "'LSMinimumSystemVersion': _ls_min_system" in text
    assert "'11.0' if _has_bundled_perl else '10.15'" in text
    assert 'IGT_LS_MINIMUM_SYSTEM_VERSION' in text


# ---------------------------------------------------------------------------
# 新增语言包键（R54-5）同步 6 语言
# ---------------------------------------------------------------------------

def test_new_clipboard_error_key_in_all_locales():
    langs = ('zh', 'en', 'fr', 'ru', 'es', 'ar')
    key = '复制到剪贴板失败'
    key_sets = []
    for lang in langs:
        with open(os.path.join(ROOT, 'locales', lang + '.json'),
                  encoding='utf-8') as f:
            data = json.load(f)
        assert key in data and data[key], lang
        key_sets.append(set(data))
    assert all(ks == key_sets[0] for ks in key_sets)
