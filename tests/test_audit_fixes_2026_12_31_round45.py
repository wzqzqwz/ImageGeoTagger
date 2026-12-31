"""第四十五轮：无法在程序内显示的文件 1 秒后快速切到下一项回归测试

覆盖：
  - UNAVAILABLE_ADVANCE_MS 常量 == 1000
  - 视频/音频（外部媒体）显示提示后按 1000ms 调度下一项（而非 3000ms）
  - 图像解码失败（_show_unavailable）把原 3000ms 定时替换为 1000ms，并取消旧任务
  - PhotoImage 创建失败同样按 1000ms 调度
  - 正常显示的图像仍按 3000ms 间隔
  - 暂停状态下不调度（保持暂停）
"""

import queue

import ui.slideshow as sw


class _Var:
    def set(self, v):
        self.v = v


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
    sl._load_token = 0
    sl._loaded_size = None
    sl._photo = None
    sl._load_queue = queue.Queue()
    sl.window = _FakeWindow()
    sl.display = _FakeLabel()
    sl._header_var = _Var()
    sl._hint_var = _Var()
    return sl


def test_unavailable_advance_constant_is_one_second():
    assert sw.UNAVAILABLE_ADVANCE_MS == 1000
    assert sw.SLIDESHOW_INTERVAL_MS == 3000


def test_external_media_schedules_quick_advance_one_second(monkeypatch):
    sl = _make_slideshow(['clip.mp4', 'next.jpg'])
    monkeypatch.setattr(
        sw.threading, 'Thread',
        lambda *a, **k: (_ for _ in ()).throw(AssertionError('不应启动解码线程')))
    sl._show_index(0)
    ms, fn = sl.window.jobs[sl._job]
    assert ms == sw.UNAVAILABLE_ADVANCE_MS == 1000
    assert fn == sl._advance
    assert sl.display.configures[-1].get('text') == sw._(
        "无法在程序内显示该文件，请按回车使用系统默认程序打开")


def test_decode_failure_replaces_timer_with_one_second(tmp_path, monkeypatch):
    missing = str(tmp_path / 'missing.jpg')
    sl = _make_slideshow([missing, 'next.jpg'])
    monkeypatch.setattr(sw, 'log_warning', lambda *a, **k: None)

    class _SyncThread:
        def __init__(self, target=None, args=(), kwargs=None, daemon=None):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(sw.threading, 'Thread', _SyncThread)
    sl._show_index(0)
    # 第五十四轮 R54-2：解码/显示完成前不再启动切换计时，
    # 避免慢解码时定时器先触发把图片跳过
    assert sl._job is None
    assert sl.window.jobs == {}

    sl._poll_loaded()
    assert sl._job in sl.window.jobs
    assert all(ms != sw.SLIDESHOW_INTERVAL_MS
               for ms, _fn in sl.window.jobs.values())
    ms, fn = sl.window.jobs[sl._job]
    assert ms == 1000
    assert fn == sl._advance
    assert sl.display.configures[-1].get('text') == sw._(
        "无法在程序内显示该文件，请按回车使用系统默认程序打开")


def test_photo_image_failure_schedules_one_second(tmp_path, monkeypatch):
    from PIL import Image
    path = str(tmp_path / 'photo.png')
    Image.new('RGB', (20, 10), (1, 2, 3)).save(path)
    sl = _make_slideshow([path, 'next.jpg'])

    class _SyncThread:
        def __init__(self, target=None, args=(), kwargs=None, daemon=None):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(sw.threading, 'Thread', _SyncThread)
    monkeypatch.setattr(sw.ImageTk, 'PhotoImage',
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError('boom')))
    monkeypatch.setattr(sw, 'log_exc', lambda *a, **k: '')
    sl._show_index(0)
    sl._poll_loaded()
    ms, _fn = sl.window.jobs[sl._job]
    assert ms == 1000


def test_normal_image_keeps_three_second_interval(tmp_path, monkeypatch):
    from PIL import Image
    path = str(tmp_path / 'photo.png')
    Image.new('RGB', (20, 10), (1, 2, 3)).save(path)
    sl = _make_slideshow([path, 'next.jpg'])
    sentinel = object()

    class _SyncThread:
        def __init__(self, target=None, args=(), kwargs=None, daemon=None):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    monkeypatch.setattr(sw.threading, 'Thread', _SyncThread)
    monkeypatch.setattr(sw.ImageTk, 'PhotoImage', lambda *a, **k: sentinel)
    sl._show_index(0)
    sl._poll_loaded()
    assert sl._photo is sentinel
    assert sl.window.jobs[sl._job][0] == sw.SLIDESHOW_INTERVAL_MS


def test_paused_does_not_schedule_quick_advance():
    sl = _make_slideshow(['clip.mp4', 'next.jpg'], playing=False)
    sl._show_index(0)
    assert sl._job is None
    assert sl.window.jobs == {}
    assert sl.display.configures[-1].get('text') == sw._(
        "无法在程序内显示该文件，请按回车使用系统默认程序打开")
