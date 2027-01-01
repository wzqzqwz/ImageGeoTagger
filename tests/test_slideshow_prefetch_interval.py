"""按顺序播放：显示后计时 + 预读取下一项 + +/- 调整显示时间 回归测试

覆盖：
  - 图像显示完成后启动切换计时，同时在后台预读取下一项
  - 预读取完成后切到下一项直接复用缓存，不重复启动解码线程
  - 计时到期时下一项仍在预读取中：直接等待该任务结果，不重复解码
  - 预读取失败结果缓存后，切到该项按不可显示提示并 1 秒跳过
  - 自定义显示时间作用于后续图像；暂停状态下不调度也不预读取
  - +/- 调整显示时间（步长 500ms、边界 500ms~60000ms），正在计时时立即重排
  - 播放窗口绑定 + / - 主键盘与小键盘按键
  - 新增提示文案键在 6 种语言齐全且键集合一致
"""

import json
import os
import queue

import pytest
from PIL import Image

import ui.slideshow as sw


class _Var:
    def __init__(self, value=''):
        self.value = value

    def set(self, v):
        self.value = v


class _FakeLabel:
    def __init__(self):
        self.configures = []
        self.placed = []
        self.forgotten = 0

    def configure(self, **kw):
        self.configures.append(kw)

    def place(self, **kw):
        self.placed.append(kw)

    def place_forget(self):
        self.forgotten += 1


class _FakeWindow:
    def __init__(self):
        self.jobs = {}
        self.next_id = 0
        self.cancelled = []
        self.titles = []

    def after(self, ms, fn=None):
        self.next_id += 1
        self.jobs[self.next_id] = (ms, fn)
        return self.next_id

    def after_cancel(self, job):
        self.cancelled.append(job)
        self.jobs.pop(job, None)

    def title(self, *a):
        self.titles.append(a)


def _install_deferred_thread(monkeypatch):
    started = []

    class _T:
        def __init__(self, target=None, args=(), kwargs=None, daemon=None):
            self.target = target
            self.args = args

        def start(self):
            started.append(self.args)

    monkeypatch.setattr(sw.threading, 'Thread', _T)
    return started


def _make_png(tmp_path, name, color=(10, 20, 30)):
    p = str(tmp_path / name)
    Image.new('RGB', (20, 10), color).save(p)
    return p


def _make_slideshow(paths, index=0, playing=True, interval=None):
    sl = sw.SlideshowWindow.__new__(sw.SlideshowWindow)
    sl.paths = list(paths)
    sl.total = len(paths)
    sl.index = index
    sl.parent = None
    sl.app = None
    sl.playing = playing
    sl._closed = False
    sl._job = None
    sl._resize_job = None
    sl._hint_job = None
    sl._load_token = 0
    sl._loaded_size = None
    sl._photo = None
    sl._load_queue = queue.Queue()
    sl._active_token = None
    sl._active_started = None
    sl._pending_index = None
    sl._abandoned_tokens = set()
    sl._interval_ms = (sw.SLIDESHOW_INTERVAL_MS
                       if interval is None else interval)
    sl._timer_kind = None
    sl._prefetch_inflight = None
    sl._prefetch_cache = None
    sl._base_title = '按顺序播放'
    sl.window = _FakeWindow()
    sl.display = _FakeLabel()
    sl.hint = _FakeLabel()
    sl._header_var = _Var()
    sl._hint_var = _Var()
    sl._display_size = lambda: (800, 600)
    return sl


def _show_first(sl, paths, started, monkeypatch, sentinel=None):
    """启动第 0 项并投递解码结果，返回显示完成后的轮询状态。"""
    if sentinel is None:
        sentinel = object()
    monkeypatch.setattr(sw.ImageTk, 'PhotoImage', lambda *a, **k: sentinel)
    sl._show_index(0)
    token0 = started[0][0]
    sl._load_queue.put((token0, paths[0],
                        Image.new('RGB', (20, 10)), None))
    sl._poll_loaded()
    return sentinel


def test_show_image_starts_timer_and_prefetches_next(tmp_path, monkeypatch):
    paths = [_make_png(tmp_path, 'a.png'), _make_png(tmp_path, 'b.png')]
    sl = _make_slideshow(paths)
    started = _install_deferred_thread(monkeypatch)
    sentinel = _show_first(sl, paths, started, monkeypatch)

    # 显示完成后：切换计时启动（默认 3000ms）
    assert sl._photo is sentinel
    assert sl._job is not None
    ms, fn = sl.window.jobs[sl._job]
    assert ms == sw.SLIDESHOW_INTERVAL_MS
    assert fn == sl._advance
    assert sl._timer_kind == 'interval'
    # 同时后台预读取下一项
    assert len(started) == 2
    pf_token, pf_path, _w, _h = started[1]
    assert pf_token[0] == 'prefetch'
    assert pf_path == paths[1]
    assert sl._prefetch_inflight is not None
    assert sl._prefetch_inflight[0] == pf_token
    assert sl._prefetch_inflight[1] == 1


def test_advance_uses_cached_prefetch_without_new_decode(tmp_path, monkeypatch):
    paths = [_make_png(tmp_path, 'a.png'), _make_png(tmp_path, 'b.png')]
    sl = _make_slideshow(paths)
    started = _install_deferred_thread(monkeypatch)
    sentinel = _show_first(sl, paths, started, monkeypatch)

    pf_token = started[1][0]
    img1 = Image.new('RGB', (20, 10), (99, 99, 99))
    sl._load_queue.put((pf_token, paths[1], img1, None))
    sl._poll_loaded()
    assert sl._prefetch_inflight is None
    assert sl._active_token is None
    cache = sl._prefetch_cache
    assert cache is not None and cache[0] == 1 and cache[1] == paths[1]
    assert cache[4] is img1

    # 计时到期切到下一项：复用缓存，不启动新的解码线程
    sl._advance()
    assert sl.index == 1
    assert sl._job is None          # 结果在下次轮询显示后才重新开始计时
    assert len(started) == 2
    assert sl._prefetch_cache is None

    sl._poll_loaded()
    assert sl._photo is sentinel
    assert sl.index == 1
    assert sl._job is not None
    assert sl.window.jobs[sl._job][0] == sw.SLIDESHOW_INTERVAL_MS
    assert sl.window.jobs[sl._job][1] == sl._advance
    assert len(started) == 2        # 已是最后一项，不再预读取


def test_advance_while_prefetch_inflight_uses_running_result(
        tmp_path, monkeypatch):
    paths = [_make_png(tmp_path, 'a.png'), _make_png(tmp_path, 'b.png')]
    sl = _make_slideshow(paths)
    started = _install_deferred_thread(monkeypatch)
    _show_first(sl, paths, started, monkeypatch)
    assert len(started) == 2
    pf_token = sl._prefetch_inflight[0]

    # 预读取尚未完成时计时到期：不重复启动解码，等待在途结果直接显示
    sl._advance()
    assert sl.index == 1
    assert sl._pending_index is None
    assert sl._job is None
    assert len(started) == 2
    assert sl._prefetch_inflight is not None

    sl._load_queue.put((pf_token, paths[1],
                        Image.new('RGB', (20, 10)), None))
    sl._poll_loaded()
    assert sl._photo is not None
    assert sl.index == 1
    assert sl._job is not None
    assert sl.window.jobs[sl._job][0] == sw.SLIDESHOW_INTERVAL_MS
    assert len(started) == 2


def test_switch_keeps_current_image_without_loading_text(tmp_path, monkeypatch):
    paths = [_make_png(tmp_path, 'a.png'), _make_png(tmp_path, 'b.png')]
    sl = _make_slideshow(paths)
    started = _install_deferred_thread(monkeypatch)
    sentinels = [object(), object()]
    calls = []

    def _make_photo(*a, **k):
        calls.append(1)
        return sentinels[len(calls) - 1]

    monkeypatch.setattr(sw.ImageTk, 'PhotoImage', _make_photo)
    sl._show_index(0)
    # 首次加载（此前没有显示中的图像）允许显示「正在加载...」
    assert sl.display.configures[-1].get('text') == sw._("正在加载...")
    sl._load_queue.put((started[0][0], paths[0],
                        Image.new('RGB', (20, 10)), None))
    sl._poll_loaded()
    first_photo = sl._photo
    assert first_photo is sentinels[0]
    assert sl.display.configures[-1] == {
        'image': sentinels[0], 'text': '', 'anchor': 'center'}
    configures_before = len(sl.display.configures)

    # 正常显示过程中切到下一项（预读取仍在途）：不显示加载文字，保留旧图
    sl._advance()
    assert sl.index == 1
    assert len(sl.display.configures) == configures_before
    assert sl._photo is first_photo
    assert sl.display.configures[-1].get('image') is sentinels[0]

    # 新图解码完成后直接刷新替换
    pf_token = sl._prefetch_inflight[0]
    sl._load_queue.put((pf_token, paths[1],
                        Image.new('RGB', (20, 10)), None))
    sl._poll_loaded()
    assert sl._photo is sentinels[1]
    assert sl.display.configures[-1] == {
        'image': sentinels[1], 'text': '', 'anchor': 'center'}
    assert all(c.get('text') != sw._("正在加载...")
               for c in sl.display.configures[configures_before:])


def test_prefetch_failure_cached_then_shows_unavailable(tmp_path, monkeypatch):
    paths = [_make_png(tmp_path, 'a.png'),
             str(tmp_path / 'missing.jpg')]
    sl = _make_slideshow(paths)
    started = _install_deferred_thread(monkeypatch)
    monkeypatch.setattr(sw, 'log_warning', lambda *a, **k: None)
    _show_first(sl, paths, started, monkeypatch)

    pf_token = started[1][0]
    sl._load_queue.put((pf_token, paths[1], None, RuntimeError('boom')))
    sl._poll_loaded()
    assert sl._prefetch_cache is not None
    assert sl._prefetch_cache[4] is None
    assert isinstance(sl._prefetch_cache[5], RuntimeError)

    sl._advance()
    sl._poll_loaded()
    assert sl._photo is None
    assert sl.display.configures[-1].get('text') == sw._(
        "无法在程序内显示该文件，请按回车使用系统默认程序打开")
    ms, fn = sl.window.jobs[sl._job]
    assert ms == sw.UNAVAILABLE_ADVANCE_MS
    assert fn == sl._advance


def test_custom_interval_applies_to_displayed_images(tmp_path, monkeypatch):
    paths = [_make_png(tmp_path, 'a.png'), _make_png(tmp_path, 'b.png')]
    sl = _make_slideshow(paths, interval=1500)
    started = _install_deferred_thread(monkeypatch)
    _show_first(sl, paths, started, monkeypatch)
    assert sl.window.jobs[sl._job][0] == 1500

    pf_token = started[1][0]
    sl._load_queue.put((pf_token, paths[1],
                        Image.new('RGB', (20, 10)), None))
    sl._poll_loaded()
    sl._advance()
    sl._poll_loaded()
    assert sl.index == 1
    assert sl.window.jobs[sl._job][0] == 1500


def test_paused_show_does_not_start_timer_or_prefetch(tmp_path, monkeypatch):
    paths = [_make_png(tmp_path, 'a.png'), _make_png(tmp_path, 'b.png')]
    sl = _make_slideshow(paths, playing=False)
    started = _install_deferred_thread(monkeypatch)
    sentinel = object()
    monkeypatch.setattr(sw.ImageTk, 'PhotoImage', lambda *a, **k: sentinel)
    sl._show_index(0)
    sl._load_queue.put((started[0][0], paths[0],
                        Image.new('RGB', (20, 10)), None))
    sl._poll_loaded()
    assert sl._photo is sentinel
    assert sl._job is None
    assert len(started) == 1
    assert sl._prefetch_inflight is None


def test_adjust_interval_changes_and_reschedules_active_timer(
        tmp_path, monkeypatch):
    paths = [_make_png(tmp_path, 'a.png'), _make_png(tmp_path, 'b.png')]
    sl = _make_slideshow(paths)
    started = _install_deferred_thread(monkeypatch)
    _show_first(sl, paths, started, monkeypatch)
    first_job = sl._job
    assert sl.window.jobs[first_job][0] == 3000

    sl.adjust_interval(1)
    assert sl._interval_ms == 3500
    assert first_job in sl.window.cancelled
    assert sl._job is not None and sl._job != first_job
    assert sl.window.jobs[sl._job][0] == 3500
    assert sl.window.jobs[sl._job][1] == sl._advance
    assert '3.5' in sl._hint_var.value

    sl.adjust_interval(-1)
    assert sl._interval_ms == 3000
    assert sl.window.jobs[sl._job][0] == 3000
    assert '3 ' in sl._hint_var.value


def test_adjust_interval_clamps_to_min_and_max():
    sl = _make_slideshow(['/x/a.jpg'], playing=False)
    sl._interval_ms = sw.SLIDESHOW_INTERVAL_MAX_MS
    sl.adjust_interval(1)
    assert sl._interval_ms == sw.SLIDESHOW_INTERVAL_MAX_MS
    sl._interval_ms = sw.SLIDESHOW_INTERVAL_MIN_MS
    sl.adjust_interval(-1)
    assert sl._interval_ms == sw.SLIDESHOW_INTERVAL_MIN_MS
    assert sw.SLIDESHOW_INTERVAL_STEP_MS == 500


def test_adjust_interval_invalid_delta_ignored():
    sl = _make_slideshow(['/x/a.jpg'], playing=False)
    sl._interval_ms = 3000
    sl.adjust_interval('bad')
    sl.adjust_interval(0)
    assert sl._interval_ms == 3000


def test_window_binds_plus_and_minus_keys(tmp_path, monkeypatch):
    tk = pytest.importorskip('tkinter')
    try:
        root = tk.Tk()
        root.withdraw()
    except Exception as exc:
        pytest.skip(f'无可用图形显示环境: {exc!r}')
    try:
        p = _make_png(tmp_path, 'a.png')
        monkeypatch.setattr(
            sw.SlideshowWindow, '_show_index', lambda self, idx: None)
        win = sw.SlideshowWindow(root, [p], 0)
        root.update_idletasks()
        # Tk 会把绑定序列规范化（如 <plus> -> '+'、<KP_Add> -> <Key-KP_Add>）
        seqs = set(win.window.bind())
        for seq in ('+', '=', '<Key-KP_Add>', '-', '<Key-KP_Subtract>'):
            assert seq in seqs, seq
        assert win.window.bind('+')
        assert win.window.bind('-')
        win.close()
    finally:
        try:
            root.destroy()
        except Exception:
            pass


def test_interval_hint_locale_key_in_all_locales():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    key = '+/- 调整显示时间: '
    data = {}
    for lang in ('zh', 'en', 'fr', 'ru', 'es', 'ar'):
        with open(os.path.join(root, 'locales', f'{lang}.json'),
                  encoding='utf-8') as f:
            data[lang] = json.load(f)
        assert data[lang].get(key), f'{lang} 缺少键或值为空: {key}'
    keys = set(data['zh'])
    for lang in ('en', 'fr', 'ru', 'es', 'ar'):
        assert set(data[lang]) == keys
