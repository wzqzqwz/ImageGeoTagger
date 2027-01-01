"""第四十三轮：「处理结果详情」与「文件预览」右键菜单新增「按顺序播放」回归测试

覆盖：
  - 图像解码辅助 load_slideshow_image 等比缩放/不放大/转 RGB
  - is_external_media 识别视频/音频
  - SlideshowWindow 自动播放状态机（定时切换、播完停在最后、暂停/继续、到头重播、
    边界步进、视频占位提示、后台解码结果回填、解码失败提示、外部打开、关闭幂等）
  - 结果窗口 _play_in_order 按显示顺序与当前项起始位置构造播放列表
  - 日期页右键菜单「按顺序播放」命令按预览树顺序与当前行起始位置启动播放
  - 语言包新增 5 个键在 6 种语言均存在且键集合一致
"""

import json
import os
from types import SimpleNamespace

import pytest
from PIL import Image

import ui.slideshow as sw
import ui.date_tab as dt
from ui.date_tab import _ROW_PATH_INDEX


# ---------------------------------------------------------------------------
# 辅助工具
# ---------------------------------------------------------------------------

def _make_png(path, size=(400, 200), color=(255, 0, 0)):
    img = Image.new('RGB', size, color)
    img.save(str(path), format='PNG')
    return str(path)


def _make_png_rgba(path, size=(100, 50)):
    img = Image.new('RGBA', size, (10, 20, 30, 128))
    img.save(str(path), format='PNG')
    return str(path)


class _Var:
    def __init__(self):
        self.value = None

    def set(self, v):
        self.value = v


class _FakeLabel:
    def __init__(self):
        self.configures = []

    def configure(self, **kwargs):
        self.configures.append(kwargs)


class _FakeAfterWindow:
    def __init__(self):
        self.jobs = {}
        self.next_id = 0
        self.cancelled = []
        self.destroyed = False

    def after(self, ms, fn=None):
        self.next_id += 1
        self.jobs[self.next_id] = (ms, fn)
        return self.next_id

    def after_cancel(self, job):
        self.cancelled.append(job)
        self.jobs.pop(job, None)

    def destroy(self):
        self.destroyed = True


class _SyncThread:
    """同步执行线程（测试用）"""
    started = 0

    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self.target = target
        self.args = args
        self.kwargs = kwargs or {}

    def start(self):
        _SyncThread.started += 1
        self.target(*self.args, **self.kwargs)


def _make_slideshow(paths, index=0, fake_show=True):
    sl = sw.SlideshowWindow.__new__(sw.SlideshowWindow)
    sl.paths = list(paths)
    sl.total = len(paths)
    sl.index = index
    sl.parent = None
    sl.app = None
    sl.playing = True
    sl._closed = False
    sl._job = None
    sl._resize_job = None
    sl._load_token = 0
    sl._loaded_size = None
    sl._photo = None
    sl._load_queue = __import__('queue').Queue()
    sl.window = _FakeAfterWindow()
    sl.display = _FakeLabel()
    sl._header_var = _Var()
    sl._hint_var = _Var()
    sl.shown = []
    if fake_show:
        def _fake_show(idx):
            sl.shown.append(idx)
            sl.index = idx
        sl._show_index = _fake_show
    return sl


# ---------------------------------------------------------------------------
# 图像解码辅助
# ---------------------------------------------------------------------------

def test_load_slideshow_image_scales_down_preserving_aspect(tmp_path):
    path = _make_png(tmp_path / 'big.png', size=(400, 200))
    img = sw.load_slideshow_image(path, 100, 100)
    assert img.size == (100, 50)
    assert img.mode == 'RGB'


def test_load_slideshow_image_upscales_to_fill_display(tmp_path):
    path = _make_png(tmp_path / 'small.png', size=(80, 40))
    img = sw.load_slideshow_image(path, 400, 400)
    # 需求更新：小图不放大，按文件实际尺寸显示
    assert img.size == (80, 40)


def test_load_slideshow_image_converts_rgba_to_rgb(tmp_path):
    path = _make_png_rgba(tmp_path / 'alpha.png', size=(60, 30))
    img = sw.load_slideshow_image(path, 200, 200)
    assert img.mode == 'RGB'
    assert img.size == (60, 30)


def test_load_slideshow_image_invalid_file_raises(tmp_path):
    bad = tmp_path / 'bad.jpg'
    bad.write_bytes(b'not an image')
    with pytest.raises(Exception):
        sw.load_slideshow_image(str(bad), 100, 100)


@pytest.mark.parametrize('name, expected', [
    ('a.mp4', True), ('b.MOV', True), ('c.mp3', True), ('d.m4a', True),
    ('e.jpg', False), ('f.png', False), ('g.arw', False), ('noext', False),
    ('', False), (None, False),
])
def test_is_external_media(name, expected):
    assert sw.is_external_media(name) is expected


# ---------------------------------------------------------------------------
# SlideshowWindow 状态机
# ---------------------------------------------------------------------------

def test_schedule_next_uses_interval_and_replaces_previous_job():
    sl = _make_slideshow(['a.jpg', 'b.jpg'])
    sl._schedule_next()
    assert len(sl.window.jobs) == 1
    first_job = sl._job
    ms, fn = sl.window.jobs[first_job]
    assert ms == sw.SLIDESHOW_INTERVAL_MS
    assert fn == sl._advance
    sl._schedule_next()
    assert first_job in sl.window.cancelled
    assert len(sl.window.jobs) == 1


def test_advance_moves_to_next_file():
    sl = _make_slideshow(['a.jpg', 'b.jpg', 'c.jpg'], index=0)
    sl._schedule_next()
    sl._advance()
    assert sl.shown == [1]
    assert sl.playing is True


def test_advance_at_last_file_stops_without_wrapping():
    sl = _make_slideshow(['a.jpg', 'b.jpg'], index=1)
    sl._schedule_next()
    sl._advance()
    assert sl.shown == []
    assert sl.playing is False
    assert sl._job is None
    assert '已暂停' in sl._hint_var.value


def test_step_navigates_and_ignores_out_of_range():
    sl = _make_slideshow(['a.jpg', 'b.jpg', 'c.jpg'], index=1)
    sl.step(1)
    assert sl.shown == [2]
    sl.step(1)  # 已到最后一个：忽略
    assert sl.shown == [2]
    sl.step(-1)
    sl.step(-1)
    sl.step(-1)  # 已到第一个：忽略
    assert sl.shown == [2, 1, 0]


def test_toggle_play_pauses_and_resumes():
    sl = _make_slideshow(['a.jpg', 'b.jpg'], index=0)
    sl._schedule_next()
    job = sl._job
    sl.toggle_play()
    assert sl.playing is False
    assert job in sl.window.cancelled
    assert sl._hint_var.value.startswith(sw._("已暂停"))
    sl.toggle_play()
    assert sl.playing is True
    assert sl._job is not None
    assert not sl._hint_var.value.startswith(sw._("已暂停"))


def test_toggle_play_at_last_file_restarts_from_first():
    sl = _make_slideshow(['a.jpg', 'b.jpg', 'c.jpg'], index=2)
    sl.playing = False
    sl.toggle_play()
    assert sl.shown == [0]
    assert sl.playing is True


def test_toggle_play_single_file_does_not_restart_loop():
    sl = _make_slideshow(['a.jpg'], index=0)
    sl.playing = False
    sl.toggle_play()
    assert sl.shown == []
    assert sl.playing is True
    assert sl._job is not None


def test_external_media_shows_placeholder_without_starting_thread(monkeypatch):
    sl = _make_slideshow(['clip.mp4', 'song.mp3'], index=0, fake_show=False)
    monkeypatch.setattr(
        sw.threading, 'Thread',
        lambda *a, **k: (_ for _ in ()).throw(AssertionError('不应启动解码线程')))
    sl._show_index(0)
    assert sl.display.configures[-1].get('text') == sw._(
        "无法在程序内显示该文件，请按回车使用系统默认程序打开")
    assert sl.display.configures[-1].get('image') == ''
    assert sl._header_var.value == '1 / 2  clip.mp4'
    assert sl._job is not None


def test_show_index_loads_image_in_background_and_poll_displays_it(
        tmp_path, monkeypatch):
    path = _make_png(tmp_path / 'photo.png', size=(200, 100))
    sl = _make_slideshow([path], index=0, fake_show=False)
    monkeypatch.setattr(sw.threading, 'Thread', _SyncThread)
    sentinel = object()
    monkeypatch.setattr(sw.ImageTk, 'PhotoImage',
                        lambda img, master=None: sentinel)
    sl._show_index(0)
    assert sl.display.configures[-1].get('text') == sw._("正在加载...")
    sl._poll_loaded()
    assert sl._photo is sentinel
    assert sl.display.configures[-1] == {
        'image': sentinel, 'text': '', 'anchor': 'center'}
    assert sl._header_var.value == '1 / 1  photo.png'


def test_poll_shows_unavailable_on_decode_error(tmp_path, monkeypatch):
    missing = str(tmp_path / 'missing.jpg')
    sl = _make_slideshow([missing], index=0, fake_show=False)
    monkeypatch.setattr(sw.threading, 'Thread', _SyncThread)
    warnings = []
    monkeypatch.setattr(sw, 'log_warning',
                        lambda *a, **k: warnings.append(a))
    sl._show_index(0)
    sl._poll_loaded()
    assert sl._photo is None
    assert sl.display.configures[-1].get('text') == sw._(
        "无法在程序内显示该文件，请按回车使用系统默认程序打开")
    assert warnings and 'missing.jpg' in warnings[0][0]


def test_poll_ignores_stale_load_result(tmp_path, monkeypatch):
    path = _make_png(tmp_path / 'photo.png')
    sl = _make_slideshow([path], index=0, fake_show=False)
    monkeypatch.setattr(sw.threading, 'Thread', _SyncThread)
    sentinel = object()
    monkeypatch.setattr(sw.ImageTk, 'PhotoImage',
                        lambda img, master=None: sentinel)
    sl._show_index(0)
    # 模拟切换文件后旧结果才到达：token 已过期，应丢弃
    sl._load_token += 1
    sl._poll_loaded()
    assert sl._photo is None


def test_open_current_externally_calls_system_open(monkeypatch):
    sl = _make_slideshow(['/tmp/a.mp4', '/tmp/b.mp4'], index=1)
    calls = []
    monkeypatch.setattr(sw, 'open_file_with_system',
                        lambda p: calls.append(p))
    sl.open_current_externally()
    assert calls == ['/tmp/b.mp4']


def test_open_current_externally_reports_error(monkeypatch):
    sl = _make_slideshow(['/tmp/a.mp4'], index=0)
    errors = []
    monkeypatch.setattr(sw, 'open_file_with_system',
                        lambda p: (_ for _ in ()).throw(Exception('打不开')))
    monkeypatch.setattr(sw.messagebox, 'showerror',
                        lambda title, msg, parent=None: errors.append((title, msg)))
    monkeypatch.setattr(sw, 'log_exc', lambda *a, **k: '')
    sl.open_current_externally()
    assert errors and '打不开' in errors[0][1]


def test_close_is_idempotent_and_cancels_timer():
    sl = _make_slideshow(['a.jpg', 'b.jpg'], index=0)
    sl._schedule_next()
    job = sl._job
    sl.close()
    assert sl._closed is True
    assert job in sl.window.cancelled
    assert sl.window.destroyed is True
    sl.close()  # 再次关闭不报错


def test_reload_for_resize_skips_when_size_unchanged(monkeypatch):
    sl = _make_slideshow(['a.jpg', 'b.jpg'], index=0)
    sl._loaded_size = sl._display_size()
    sl._reload_for_resize()
    assert sl.shown == []
    sl._loaded_size = None
    sl._reload_for_resize()
    assert sl.shown == [0]


def test_slideshow_window_requires_non_empty_paths():
    with pytest.raises(ValueError):
        sw.SlideshowWindow(None, [])


# ---------------------------------------------------------------------------
# 结果窗口：按当前显示顺序与起始位置播放
# ---------------------------------------------------------------------------

class _ResultItem:
    def __init__(self, path):
        self.path = path
        self.filename = os.path.basename(path)


def test_results_window_play_in_order_uses_display_order_and_start(monkeypatch):
    from ui import results_window as rw
    captured = []

    class _FakeSlideshow:
        def __init__(self, parent, paths, start_index=0, app=None, on_change=None):
            captured.append((parent, list(paths), start_index, app))

    monkeypatch.setattr(rw, 'SlideshowWindow', _FakeSlideshow)
    obj = rw.ResultsWindow.__new__(rw.ResultsWindow)
    obj.window = 'result-window'
    obj.app = 'app'
    items = [_ResultItem('/p/a.jpg'), _ResultItem('/p/b.jpg'),
             _ResultItem('/p/c.jpg')]
    obj._play_in_order(items, items[1])
    assert captured == [('result-window',
                         ['/p/a.jpg', '/p/b.jpg', '/p/c.jpg'], 1, 'app')]


def test_results_window_play_in_order_empty_items_does_nothing(monkeypatch):
    from ui import results_window as rw
    monkeypatch.setattr(rw, 'SlideshowWindow',
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
    obj = rw.ResultsWindow.__new__(rw.ResultsWindow)
    obj.window = None
    obj.app = None
    obj._play_in_order([], None)
    obj._play_in_order([_ResultItem('')], None)


def test_results_window_play_in_order_current_missing_falls_back_to_first(monkeypatch):
    from ui import results_window as rw
    captured = []
    monkeypatch.setattr(
        rw, 'SlideshowWindow',
        lambda parent, paths, start_index=0, app=None, on_change=None: captured.append(
            (paths, start_index)))
    obj = rw.ResultsWindow.__new__(rw.ResultsWindow)
    obj.window = None
    obj.app = None
    items = [_ResultItem('/p/a.jpg'), _ResultItem('/p/b.jpg')]
    obj._play_in_order(items, _ResultItem('/p/other.jpg'))
    assert captured == [(['/p/a.jpg', '/p/b.jpg'], 0)]


# ---------------------------------------------------------------------------
# 日期页：右键菜单项与播放列表构造
# ---------------------------------------------------------------------------

class _MenuTree:
    def __init__(self, rows, selected):
        self.rows = dict(rows)
        self.selected = list(selected)

    def identify_row(self, y):
        return self.selected[0]

    def selection(self):
        return tuple(self.selected)

    def selection_set(self, iid):
        self.selected = [iid]

    def item(self, iid, option=None):
        return self.rows[iid]

    def get_children(self):
        return list(self.rows.keys())


def _date_row(idx, path):
    name = os.path.basename(path)
    values = [''] * (dt._ROW_VALUE_COUNT)
    values[0] = str(idx)
    values[1] = name
    values[_ROW_PATH_INDEX] = path
    return tuple(values)


def test_date_tab_context_menu_play_in_order(monkeypatch):
    paths = ['/p/one.jpg', '/p/two.jpg', '/p/three.jpg']
    rows = {f'I{i + 1:03d}': _date_row(i + 1, p) for i, p in enumerate(paths)}
    tree = _MenuTree(rows, ['I002'])  # 右键选中第二个文件
    captured = []

    class _FakeSlideshow:
        def __init__(self, parent, paths, start_index=0, app=None, on_change=None):
            captured.append((parent, list(paths), start_index, app))

    class _FakeMenu:
        instances = []

        def __init__(self, parent=None, tearoff=0):
            self.commands = {}
            _FakeMenu.instances.append(self)

        def add_command(self, label=None, command=None):
            self.commands[label] = command

        def add_separator(self):
            pass

        def tk_popup(self, x, y):
            pass

        def grab_release(self):
            pass

    monkeypatch.setattr(dt.tk, 'Menu', _FakeMenu)
    monkeypatch.setattr(dt, 'open_file_with_system', lambda *a, **k: None)
    monkeypatch.setattr(dt, 'show_file_in_explorer', lambda *a, **k: None)
    monkeypatch.setattr(dt, 'SlideshowWindow', _FakeSlideshow)

    tab = dt.DateTab.__new__(dt.DateTab)
    tab.date_tree = tree
    tab.files_to_process = [{'path': p, 'filename': os.path.basename(p)}
                            for p in paths]
    tab.app = SimpleNamespace(root='root')
    dt.DateTab._show_context_menu(tab, SimpleNamespace(y=5, x_root=0, y_root=0))

    menu = _FakeMenu.instances[-1]
    assert dt._("按顺序播放") in menu.commands
    menu.commands[dt._("按顺序播放")]()
    assert captured == [('root', paths, 1, tab.app)]


def test_date_tab_play_in_order_empty_tree_does_nothing(monkeypatch):
    monkeypatch.setattr(dt, 'SlideshowWindow',
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.date_tree = _MenuTree({}, [])
    tab.app = SimpleNamespace(root=None)
    tab._play_in_order('/p/one.jpg')


# ---------------------------------------------------------------------------
# 语言包：新增键齐全且 6 语言键集合一致
# ---------------------------------------------------------------------------

def test_slideshow_locale_keys_present_in_all_locales():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    required = ['按顺序播放', '正在加载...', '已暂停',
                '←/→ 切换  空格 暂停/继续  回车 用系统程序打开  Esc 退出',
                '无法在程序内显示该文件，请按回车使用系统默认程序打开']
    data = {}
    for lang in ('zh', 'en', 'fr', 'ru', 'es', 'ar'):
        with open(os.path.join(root, 'locales', f'{lang}.json'),
                  encoding='utf-8') as f:
            data[lang] = json.load(f)
        for key in required:
            assert data[lang].get(key), f'{lang} 缺少键/值为空: {key}'
    keys = set(data['zh'])
    for lang in ('en', 'fr', 'ru', 'es', 'ar'):
        assert set(data[lang]) == keys
