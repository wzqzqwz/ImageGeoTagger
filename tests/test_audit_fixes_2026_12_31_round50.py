"""第五十轮回归测试：播放显示区在窗口中最大化显示。

覆盖：
- `_resize_to_fit` 适应显示区（只缩小不放大：小图保持原尺寸、大图等比缩小、
  不超过显示区、极小显示区不崩溃）
- `load_slideshow_image` 非 RAW / RAW 小图按实际尺寸显示
- `SlideshowWindow._maximize_window` 优先 state('zoomed')、失败回退整屏几何
- `_initial_geometry` / `_display_size` 基本几何计算与回退
"""

import sys

import pytest
from PIL import Image

from ui import slideshow as sw


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

def _make_png(path, size, color=(200, 30, 30)):
    Image.new('RGB', size, color).save(str(path))
    return path


class _FakeWindow:
    def __init__(self, state_raises=False):
        self.calls = []
        self.state_raises = state_raises

    def state(self, value):
        self.calls.append(('state', value))
        if self.state_raises:
            raise RuntimeError('zoomed not supported')

    def geometry(self, value):
        self.calls.append(('geometry', value))


class _FakeParent:
    def __init__(self, sw_=1920, sh=1080):
        self._sw = sw_
        self._sh = sh

    def winfo_screenwidth(self):
        return self._sw

    def winfo_screenheight(self):
        return self._sh


class _FakeDisplay:
    def __init__(self, w, h):
        self._w = w
        self._h = h

    def winfo_width(self):
        return self._w

    def winfo_height(self):
        return self._h


def _new_slideshow(window=None, parent=None, display=None):
    sl = sw.SlideshowWindow.__new__(sw.SlideshowWindow)
    sl.window = window
    sl.parent = parent
    sl.display = display
    return sl


# ---------------------------------------------------------------------------
# _resize_to_fit：铺满显示区
# ---------------------------------------------------------------------------

def test_resize_to_fit_upscales_small_image_to_fill():
    out = sw._resize_to_fit(Image.new('RGB', (80, 40)), 400, 400)
    assert out.size == (80, 40)
    assert out.mode == 'RGB'


def test_resize_to_fit_wide_image_fills_width():
    # 宽 100 < 800 且高 25 < 600：不放大，保持原尺寸
    out = sw._resize_to_fit(Image.new('RGB', (100, 25)), 800, 600)
    assert out.size == (100, 25)


def test_resize_to_fit_tall_image_fills_height():
    # 高 400 < 600 且宽 100 < 800：不放大，保持原尺寸
    out = sw._resize_to_fit(Image.new('RGB', (100, 400)), 800, 600)
    assert out.size == (100, 400)


def test_resize_to_fit_downscales_large_image_to_fill():
    out = sw._resize_to_fit(Image.new('RGB', (4000, 3000)), 800, 600)
    assert out.size == (800, 600)


def test_resize_to_fit_exact_size_stays_same():
    out = sw._resize_to_fit(Image.new('RGB', (800, 600)), 800, 600)
    assert out.size == (800, 600)


@pytest.mark.parametrize('size', [
    (1, 1), (17, 13), (1000, 1), (1, 1000), (333, 777), (640, 480),
])
def test_resize_to_fit_never_exceeds_display_and_touches_an_edge(size):
    w, h = 320, 240
    out = sw._resize_to_fit(Image.new('RGB', size), w, h)
    assert out.width <= w and out.height <= h
    if size[0] <= w and size[1] <= h:
        # 小于显示区的图按实际尺寸显示（不放大）
        assert (out.width, out.height) == size
    else:
        # 超出显示区的图等比缩小并至少一边贴边
        assert out.width == w or out.height == h


def test_resize_to_fit_handles_tiny_display_size():
    out = sw._resize_to_fit(Image.new('RGB', (100, 100)), 0, 0)
    assert out.size == (1, 1)


# ---------------------------------------------------------------------------
# load_slideshow_image：小图保持实际尺寸、大图缩小适应显示区
# ---------------------------------------------------------------------------

def test_load_slideshow_image_upscales_small_png_to_fill(tmp_path, monkeypatch):
    f = _make_png(tmp_path / 'small.png', (100, 100))
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(
        sw, 'get_exiftool_cached',
        lambda: (_ for _ in ()).throw(AssertionError('非 RAW 不应调 ExifTool')))
    monkeypatch.setattr(
        sw.subprocess, 'run',
        lambda *a, **k: (_ for _ in ()).throw(AssertionError('不应调外部程序')))
    img = sw.load_slideshow_image(str(f), 800, 600)
    assert img.size == (100, 100)
    assert img.getpixel((50, 50)) == (200, 30, 30)


def test_load_slideshow_image_wide_small_png_fills_width(tmp_path, monkeypatch):
    f = _make_png(tmp_path / 'wide.png', (100, 25))
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Linux')
    img = sw.load_slideshow_image(str(f), 800, 600)
    assert img.size == (100, 25)


def test_raw_pillow_full_size_still_returns_without_extra_decoders(
        tmp_path, monkeypatch):
    f = tmp_path / 'full.nef'
    Image.new('RGB', (1600, 1200), (10, 150, 10)).save(str(f), format='TIFF')
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(
        sw, 'get_exiftool_cached',
        lambda: (_ for _ in ()).throw(AssertionError('RAW 原尺寸大图不应再调 ExifTool')))
    monkeypatch.setattr(
        sw.subprocess, 'run',
        lambda *a, **k: (_ for _ in ()).throw(AssertionError('不应调外部程序')))
    img = sw.load_slideshow_image(str(f), 800, 600)
    assert img.size == (800, 600)


def test_raw_pillow_small_thumbnail_fallback_is_upscaled_to_fill(
        tmp_path, monkeypatch):
    f = tmp_path / 'thumb.nef'
    Image.new('RGB', (180, 120), (10, 200, 10)).save(str(f), format='TIFF')
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(sw, 'get_exiftool_cached', lambda: (False, None))
    monkeypatch.setattr(sw.shutil, 'which', lambda name: None)
    img = sw.load_slideshow_image(str(f), 800, 600)
    # 180x120 小于显示区：保持原始尺寸不放大
    assert img.size == (180, 120)
    r, g, b = img.getpixel((90, 60))
    assert g > 150 and r < 80


# ---------------------------------------------------------------------------
# 窗口最大化
# ---------------------------------------------------------------------------

def test_maximize_window_prefers_zoomed_state():
    win = _FakeWindow()
    sl = _new_slideshow(window=win, parent=_FakeParent())
    sl._maximize_window()
    assert win.calls == [('state', 'zoomed')]


def test_maximize_window_falls_back_to_screen_geometry():
    win = _FakeWindow(state_raises=True)
    sl = _new_slideshow(window=win, parent=_FakeParent(1920, 1080))
    sl._maximize_window()
    assert win.calls == [('state', 'zoomed'), ('geometry', '1920x1080+0+0')]


def test_maximize_window_no_screen_size_skips_geometry():
    win = _FakeWindow(state_raises=True)
    sl = _new_slideshow(window=win, parent=_FakeParent(0, 0))
    sl._maximize_window()
    assert win.calls == [('state', 'zoomed')]


def test_maximize_window_parent_error_is_swallowed():
    win = _FakeWindow(state_raises=True)
    sl = _new_slideshow(window=win, parent=None)
    sl._maximize_window()  # 不抛异常
    assert win.calls == [('state', 'zoomed')]


def test_initial_geometry_large_screen_centered_default():
    sl = _new_slideshow(parent=_FakeParent(1920, 1080))
    assert sl._initial_geometry() == '1000x720+460+180'


def test_initial_geometry_small_screen_fits_screen():
    sl = _new_slideshow(parent=_FakeParent(800, 600))
    assert sl._initial_geometry() == '720x480+40+60'


def test_initial_geometry_without_screen_size_returns_size_only():
    sl = _new_slideshow(parent=_FakeParent(0, 0))
    assert sl._initial_geometry() == '1000x720'


def test_display_size_returns_label_size_when_mapped():
    sl = _new_slideshow(display=_FakeDisplay(1280, 860))
    assert sl._display_size() == (1280, 860)


def test_display_size_falls_back_when_unmapped():
    sl = _new_slideshow(display=_FakeDisplay(1, 1))
    assert sl._display_size() == (960, 620)


# ---------------------------------------------------------------------------
# 图像居中铺满显示区：文件信息在标题栏，底部提示浮层不占用布局空间
# ---------------------------------------------------------------------------

class _OrderedWindow:
    def __init__(self, state_raises=False):
        self.calls = []
        self.state_raises = state_raises

    def update_idletasks(self):
        self.calls.append(('update_idletasks',))

    def state(self, value):
        self.calls.append(('state', value))
        if self.state_raises:
            raise RuntimeError('zoomed not supported')

    def geometry(self, value):
        self.calls.append(('geometry', value))


def test_maximize_window_flushes_layout_before_and_after_zoom():
    win = _OrderedWindow()
    sl = _new_slideshow(window=win, parent=_FakeParent())
    sl._maximize_window()
    # 先 update_idletasks 再 state('zoomed') 再 update_idletasks
    assert win.calls == [
        ('update_idletasks',), ('state', 'zoomed'), ('update_idletasks',)]


def test_maximize_window_unmapped_fallback_flushes_before_geometry():
    win = _OrderedWindow(state_raises=True)
    sl = _new_slideshow(window=win, parent=_FakeParent(1920, 1080))
    sl._maximize_window()
    assert win.calls == [
        ('update_idletasks',), ('state', 'zoomed'),
        ('geometry', '1920x1080+0+0')]


class _TitleWindow:
    def __init__(self):
        self.titles = []

    def title(self, text=None):
        if text is None:
            return self.titles[-1] if self.titles else ''
        self.titles.append(text)
        return text


class _RecordingLabel:
    def __init__(self):
        self.configures = []

    def configure(self, **kw):
        self.configures.append(kw)


class _Var:
    def __init__(self):
        self.value = ''

    def set(self, value):
        self.value = value


def _minimal_slideshow(paths):
    import queue
    sl = sw.SlideshowWindow.__new__(sw.SlideshowWindow)
    sl.paths = list(paths)
    sl.total = len(paths)
    sl.index = 0
    sl.playing = False
    sl._closed = False
    sl._job = None
    sl._load_token = 0
    sl._load_queue = queue.Queue()
    sl._base_title = '按顺序播放'
    sl.app = None
    sl.window = _TitleWindow()
    sl.display = _RecordingLabel()
    sl._header_var = _Var()
    sl._hint_var = _Var()
    return sl


def test_show_index_moves_counter_and_name_into_window_title():
    sl = _minimal_slideshow(['/x/clip.mp4', '/x/b.mp3'])
    sl._show_index(0)
    assert sl.window.titles[-1] == '按顺序播放 - 1 / 2  clip.mp4'
    assert sl._header_var.value == '1 / 2  clip.mp4'
    sl._show_index(1)
    assert sl.window.titles[-1] == '按顺序播放 - 2 / 2  b.mp3'


def test_show_image_centers_image_in_display_area():
    sl = _minimal_slideshow(['/x/a.png'])
    sentinel = object()
    old = sw.ImageTk.PhotoImage
    sw.ImageTk.PhotoImage = lambda img, master=None: sentinel
    try:
        sl._show_image(object())
    finally:
        sw.ImageTk.PhotoImage = old
    assert sl._photo is sentinel
    assert sl.display.configures[-1] == {
        'image': sentinel, 'text': '', 'anchor': 'center'}


def test_set_display_text_resets_anchor_to_center():
    sl = _minimal_slideshow(['/x/a.png'])
    sl._set_display_text('正在加载...')
    assert sl.display.configures[-1] == {
        'image': '', 'text': '正在加载...', 'anchor': 'center'}


def test_real_window_display_fills_client_area_and_hint_is_overlay(
        tmp_path, monkeypatch):
    tk = pytest.importorskip('tkinter')
    try:
        root = tk.Tk()
        root.withdraw()
    except Exception:
        pytest.skip('无可用图形显示环境')
    try:
        f = _make_png(tmp_path / 'a.png', (300, 200))
        monkeypatch.setattr(
            sw.SlideshowWindow, '_show_index', lambda self, idx: None)
        win = sw.SlideshowWindow(root, [str(f)], 0)
        root.update()
        if win.display.winfo_width() <= 1:
            pytest.skip('窗口未完成映射/布局（无桌面会话），跳过几何断言')
        # 启动时不自动最大化/全屏
        assert win.window.state() != 'zoomed'
        assert win.window.winfo_width() <= 1000
        ww, wh = win.window.winfo_width(), win.window.winfo_height()
        # 显示区铺满整个窗口内容区（不再为底部提示栏预留空间）
        assert win.display.winfo_width() == ww
        assert win.display.winfo_height() == wh
        assert win.display.winfo_manager() == 'pack'
        # 提示文字以 place 浮层方式叠加在显示区上，不参与 pack 布局
        assert win.hint.winfo_manager() == 'place'
        assert win.header.winfo_manager() == ''
        assert win._hint_job is not None
        # 浮层位于窗口底部内侧
        hint_bottom = win.hint.winfo_rooty() + win.hint.winfo_height()
        assert hint_bottom <= win.window.winfo_rooty() + wh + 1
        # 提示可自动隐藏，鼠标移动/按键后重新显示
        win._hide_hint()
        root.update_idletasks()
        assert win.hint.winfo_manager() == ''
        win._on_activity()
        root.update_idletasks()
        assert win.hint.winfo_manager() == 'place'
        win.close()
    finally:
        try:
            root.destroy()
        except Exception:
            pass


class _FakeHintLabel:
    def __init__(self):
        self.placed = 0
        self.forgotten = 0
        self.visible = False

    def place(self, **kw):
        self.placed += 1
        self.visible = True
        self.last_place = kw

    def place_forget(self):
        self.forgotten += 1
        self.visible = False


class _AfterWindow:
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


def _hint_slideshow():
    sl = sw.SlideshowWindow.__new__(sw.SlideshowWindow)
    sl._closed = False
    sl._hint_job = None
    sl._job = None
    sl._resize_job = None
    sl.window = _AfterWindow()
    sl.hint = _FakeHintLabel()
    sl._hint_var = _Var()
    return sl


def test_show_hint_places_overlay_and_schedules_auto_hide():
    sl = _hint_slideshow()
    sl._show_hint()
    assert sl.hint.visible is True
    assert sl.hint.last_place == {'relx': 0.5, 'rely': 1.0, 'anchor': 's'}
    assert sl._hint_job is not None
    delay, fn = sl.window.jobs[sl._hint_job]
    assert delay == sw.HINT_VISIBLE_MS
    assert fn == sl._hide_hint


def test_hide_hint_forgets_overlay():
    sl = _hint_slideshow()
    sl._show_hint()
    sl._hide_hint()
    assert sl.hint.visible is False
    assert sl.hint.forgotten == 1
    assert sl._hint_job is None


def test_on_activity_resets_hint_timer():
    sl = _hint_slideshow()
    sl._show_hint()
    first_job = sl._hint_job
    sl._on_activity()
    assert first_job in sl.window.cancelled
    assert sl._hint_job is not None and sl._hint_job != first_job
    assert sl.hint.placed == 2


def test_on_activity_after_close_does_nothing():
    sl = _hint_slideshow()
    sl._closed = True
    sl._on_activity()
    assert sl.hint.placed == 0
    assert sl._hint_job is None


def test_activity_then_runs_action_after_showing_hint():
    sl = _hint_slideshow()
    called = []
    sl._activity_then(lambda: called.append(sl.hint.visible))
    assert called == [True]


def test_close_cancels_hint_timer():
    sl = _hint_slideshow()
    sl._show_hint()
    job = sl._hint_job
    sl.window.destroy = lambda: None
    sl.close()
    assert job in sl.window.cancelled
    assert sl._hint_job is None
