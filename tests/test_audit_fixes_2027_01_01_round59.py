"""第五十九轮审核修复回归测试（按顺序播放：预读取在看门狗/暂停恢复/重播提示）

覆盖：
  - 预读取任务卡死且用户已切到该预读取项：看门狗按当前文件解码超时处理
    （显示不可显示提示 + 1 秒后跳过），迟到结果被丢弃，不会永久停在旧图
  - 预读取任务卡死但当前项仍在正常显示：只放弃预读取任务，当前图及其
    计时不变
  - 预读取超时且已有待加载项：立即启动最新待加载项
  - 暂停中切换图像后恢复播放：补启动下一项预读取
  - 播放到末项停止后按空格从头重播：提示文案去掉「已暂停」前缀
"""

import queue
import time

from PIL import Image

import ui.slideshow as sw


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


def _make_slideshow(paths, index=0, playing=True):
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
    sl._interval_ms = sw.SLIDESHOW_INTERVAL_MS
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


def _show_first(sl, paths, started, monkeypatch, sentinel):
    monkeypatch.setattr(sw.ImageTk, 'PhotoImage', lambda *a, **k: sentinel)
    sl._show_index(0)
    token0 = started[0][0]
    sl._load_queue.put((token0, paths[0], Image.new('RGB', (20, 10)), None))
    sl._poll_loaded()
    return token0


def test_prefetch_timeout_for_current_item_shows_unavailable_and_advances(
        tmp_path, monkeypatch):
    paths = [str(tmp_path / 'a.png'), str(tmp_path / 'b.png')]
    sl = _make_slideshow(paths)
    started = _install_deferred_thread(monkeypatch)
    monkeypatch.setattr(sw, 'log_warning', lambda *a, **k: None)
    sentinel = object()
    _show_first(sl, paths, started, monkeypatch, sentinel)
    pf_token = sl._prefetch_inflight[0]
    assert sl._active_token == pf_token

    # 用户切到正在预读取的下一项：等待在途预取结果
    sl._show_index(1)
    assert sl.index == 1
    assert sl._pending_index is None
    assert sl._job is None

    # 预取任务超过看门狗时限：应按当前文件超时处理，而不是静默停住
    token_before = sl._load_token
    sl._active_started = (
        time.monotonic() - sw.LOAD_TIMEOUT_MS / 1000.0 - 1)
    sl._check_load_timeout()
    assert sl._active_token is None
    assert sl._prefetch_inflight is None
    assert pf_token in sl._abandoned_tokens
    assert sl._load_token == token_before + 1
    assert sl._photo is None
    assert sl.display.configures[-1].get('text') == sw._(
        "无法在程序内显示该文件，请按回车使用系统默认程序打开")
    assert sl._job is not None
    ms, fn = sl.window.jobs[sl._job]
    assert ms == sw.UNAVAILABLE_ADVANCE_MS
    assert fn == sl._advance
    assert sl._timer_kind == 'unavailable'

    # 迟到的预取结果被静默丢弃，不覆盖超时提示
    sl._load_queue.put(
        (pf_token, paths[1], Image.new('RGB', (20, 10)), None))
    sl._poll_loaded()
    assert sl._photo is None
    assert sl.display.configures[-1].get('text') == sw._(
        "无法在程序内显示该文件，请按回车使用系统默认程序打开")
    assert pf_token not in sl._abandoned_tokens


def test_prefetch_timeout_for_next_item_keeps_current_image(
        tmp_path, monkeypatch):
    paths = [str(tmp_path / 'a.png'), str(tmp_path / 'b.png')]
    sl = _make_slideshow(paths)
    started = _install_deferred_thread(monkeypatch)
    monkeypatch.setattr(sw, 'log_warning', lambda *a, **k: None)
    sentinel = object()
    _show_first(sl, paths, started, monkeypatch, sentinel)
    assert sl._photo is sentinel
    pf_token = sl._prefetch_inflight[0]
    job_before = sl._job
    assert job_before is not None

    # 当前项仍在正常显示与计时：预读取下一项超时只放弃该任务
    sl._active_started = (
        time.monotonic() - sw.LOAD_TIMEOUT_MS / 1000.0 - 1)
    sl._check_load_timeout()
    assert sl._active_token is None
    assert sl._prefetch_inflight is None
    assert pf_token in sl._abandoned_tokens
    assert sl._photo is sentinel
    assert sl._job == job_before
    assert sl._timer_kind == 'interval'
    assert all(
        c.get('text') != sw._(
            "无法在程序内显示该文件，请按回车使用系统默认程序打开")
        for c in sl.display.configures)


def test_prefetch_timeout_with_pending_starts_pending_load(
        tmp_path, monkeypatch):
    paths = [str(tmp_path / 'a.png'), str(tmp_path / 'b.png'),
             str(tmp_path / 'c.png')]
    sl = _make_slideshow(paths)
    started = _install_deferred_thread(monkeypatch)
    monkeypatch.setattr(sw, 'log_warning', lambda *a, **k: None)
    sentinel = object()
    _show_first(sl, paths, started, monkeypatch, sentinel)
    sl._show_index(1)       # 命中在途预取
    sl._show_index(2)       # 再切到第 3 项：记录待加载索引，等预取结束
    assert sl._pending_index == 2
    assert len(started) == 2

    sl._active_started = (
        time.monotonic() - sw.LOAD_TIMEOUT_MS / 1000.0 - 1)
    sl._check_load_timeout()
    # 旧预取任务被放弃，并立即启动最新待加载项（第 3 项）
    assert sl._prefetch_inflight is None
    assert sl._pending_index is None
    assert len(started) == 3
    tok, path, _w, _h = started[2]
    assert path == paths[2]
    assert sl._active_token == tok
    assert not isinstance(sl._active_token, tuple)
    assert sl._photo is sentinel   # 旧图保留，等待第 3 项解码完成


def test_toggle_play_resume_after_paused_step_starts_prefetch(
        tmp_path, monkeypatch):
    paths = [str(tmp_path / 'a.png'), str(tmp_path / 'b.png'),
             str(tmp_path / 'c.png')]
    sl = _make_slideshow(paths, playing=False)
    started = _install_deferred_thread(monkeypatch)
    sentinel = object()
    monkeypatch.setattr(sw.ImageTk, 'PhotoImage', lambda *a, **k: sentinel)

    sl._show_index(0)
    sl._load_queue.put(
        (started[0][0], paths[0], Image.new('RGB', (20, 10)), None))
    sl._poll_loaded()
    assert sl._photo is sentinel
    assert sl._job is None
    assert len(started) == 1

    # 暂停中切到下一项：加载并显示，但不计时也不预取
    sl.step(1)
    assert sl.index == 1
    assert len(started) == 2
    sl._load_queue.put(
        (started[1][0], paths[1], Image.new('RGB', (20, 10)), None))
    sl._poll_loaded()
    assert sl._photo is sentinel
    assert sl._job is None
    assert sl._prefetch_inflight is None
    assert len(started) == 2

    # 恢复播放：重新计时，并补启动下一项（第 3 项）的预读取
    sl.toggle_play()
    assert sl.playing is True
    assert sl._job is not None
    assert sl.window.jobs[sl._job][0] == sw.SLIDESHOW_INTERVAL_MS
    assert sl._prefetch_inflight is not None
    assert len(started) == 3
    pf_token, pf_path, _w, _h = started[2]
    assert pf_token[0] == 'prefetch'
    assert pf_path == paths[2]
    assert not sl._hint_var.value.startswith(sw._("已暂停"))


def test_toggle_play_restart_last_clears_paused_hint(tmp_path, monkeypatch):
    paths = [str(tmp_path / 'a.png'), str(tmp_path / 'b.png'),
             str(tmp_path / 'c.png')]
    sl = _make_slideshow(paths, index=2, playing=True)
    started = _install_deferred_thread(monkeypatch)
    monkeypatch.setattr(sw.ImageTk, 'PhotoImage', lambda *a, **k: object())

    # 播到末项后 _advance 停止播放并提示「已暂停」
    sl._advance()
    assert sl.playing is False
    assert sl._hint_var.value.startswith(sw._("已暂停"))

    # 按空格从头重播：提示文案应立即去掉「已暂停」前缀
    sl.toggle_play()
    assert sl.playing is True
    assert sl.index == 0
    assert not sl._hint_var.value.startswith(sw._("已暂停"))
    assert sl._job is None
    assert len(started) == 1
