"""处理按钮在处理期间变为「停止」、按停止后恢复原按钮形式的回归测试

覆盖：地理页「处理位置信息」、日期页「开始重命名」/「开始更改日期」。
"""

import threading
from datetime import datetime
from types import SimpleNamespace

import pytest

import ui.geo_tab as gt
import ui.date_tab as dt
from utils.i18n import _


class _Btn:
    def __init__(self):
        self.kwargs = {}
        self.history = []

    def config(self, **kw):
        self.kwargs.update(kw)
        self.history.append(kw)

    def invoke(self):
        fn = self.kwargs.get('command')
        assert fn is not None
        return fn()


class _Var:
    def __init__(self, value=''):
        self.value = value

    def get(self):
        return self.value

    def set(self, v):
        self.value = v


def _make_geo_tab():
    obj = gt.GeoTab.__new__(gt.GeoTab)
    obj.app = SimpleNamespace(lock=threading.Lock(), current_thread=None,
                              is_processing=False, post_to_ui=lambda fn: fn())
    obj.extract_btn = _Btn()
    obj.process_btn = _Btn()
    obj._btn_show = _Btn()
    obj._btn_export = _Btn()
    obj._raw_write_combo = _Btn()
    obj.status_var = _Var()
    obj._geo_process_active = False
    obj._stop_event = threading.Event()
    return obj


def test_geo_process_btn_turns_stop_and_reverts_on_press():
    tab = _make_geo_tab()
    tab.update_ui_state(True)  # 提取阶段：仍为禁用原按钮
    assert tab.process_btn.kwargs.get('state') == 'disabled'
    assert tab.process_btn.kwargs.get('text', '处理位置信息') != _('停止')

    # 处理位置信息阶段：转为可点击「停止」
    tab._geo_process_active = True
    tab.update_ui_state(True)
    assert tab.process_btn.kwargs['text'] == _('停止')
    assert tab.process_btn.kwargs['state'] == 'normal'
    assert tab.extract_btn.kwargs['state'] == 'disabled'
    assert tab._btn_show.kwargs['state'] == 'disabled'

    # 按下「停止」：立即停止标志置位，按钮文字恢复原按钮形式
    tab.process_btn.invoke()
    assert tab._stop_event.is_set() is True
    assert tab.process_btn.kwargs['text'] == _('处理位置信息')
    assert tab.process_btn.kwargs['command'] == tab.start_process_thread

    # 收尾回调结束后恢复为 normal 原按钮
    t = threading.current_thread()
    with tab.app.lock:
        tab.app.current_thread = t
        tab.app.is_processing = True
    tab.update_ui_state(False, t)
    assert tab.process_btn.kwargs['state'] == 'normal'
    assert tab.process_btn.kwargs['text'] == _('处理位置信息')
    assert tab.process_btn.kwargs['command'] == tab.start_process_thread


@pytest.mark.parametrize('mode,expected', [
    ('change_date', '开始更改日期'),
    ('rename_file', '开始重命名'),
])
def test_date_process_btn_turns_stop_and_reverts_on_press(mode, expected):
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.app = SimpleNamespace(post_to_ui=lambda fn: fn())
    tab.process_btn = _Btn()
    tab.scan_btn = _Btn()
    tab.dry_run_check = _Btn()
    tab._chk_skip_existing = _Btn()
    tab._chk_skip_date = _Btn()
    tab._rb_change_date = _Btn()
    tab._rb_rename = _Btn()
    tab.operation_mode = _Var(mode)
    tab._processing = True
    tab._main_task_running = True
    tab._stop_event = threading.Event()

    tab._set_ui_processing_state(True)
    assert tab.process_btn.kwargs['text'] == _('停止')
    assert tab.process_btn.kwargs['state'] == 'normal'
    assert tab.scan_btn.kwargs['state'] == 'disabled'

    tab.process_btn.invoke()
    assert tab._stop_event.is_set() is True
    assert tab.process_btn.kwargs['text'] == _(expected)
    assert tab.process_btn.kwargs['state'] == 'disabled'

    tab._processing = False
    tab._main_task_running = False
    tab._set_ui_processing_state(False)
    assert tab.process_btn.kwargs['text'] == _(expected)
    assert tab.process_btn.kwargs['state'] == 'normal'
    assert tab.process_btn.kwargs['command'] == tab.start_processing


def test_date_scan_state_keeps_process_btn_disabled_original_label():
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.app = SimpleNamespace(post_to_ui=lambda fn: fn())
    tab.process_btn = _Btn()
    tab.scan_btn = _Btn()
    tab.dry_run_check = _Btn()
    tab._chk_skip_existing = _Btn()
    tab._chk_skip_date = _Btn()
    tab._rb_change_date = _Btn()
    tab._rb_rename = _Btn()
    tab.operation_mode = _Var('change_date')
    tab._processing = False
    tab._scanning = True
    tab._main_task_running = False

    tab._set_ui_processing_state(True)
    assert tab.process_btn.kwargs['state'] == 'disabled'
    assert tab.process_btn.kwargs.get('text', '开始更改日期') == _('开始更改日期')


def test_geo_service_should_stop_skips_remaining_writes(monkeypatch, tmp_path):
    import services.geo_processor as gp

    class Img:
        def __init__(self, i):
            self.path = str(tmp_path / f'{i}.jpg')
            self.filename = f'{i}.jpg'
            self.dt = datetime(2024, 1, 1, 12, 0, 0)
            self.latitude = None
            self.longitude = None
            self.altitude = None

    b_list = [Img(i) for i in range(80)]
    a_list = []
    # 参考点提供 GPS（无 GPS 参考时不会进入写入阶段）
    ref = Img(999)
    ref.latitude, ref.longitude, ref.altitude = 31.2, 121.5, 10.0

    stop_flag = threading.Event()
    writes = []

    def fake_update(path, loc):
        writes.append(path)
        if len(writes) >= 3:
            stop_flag.set()

    monkeypatch.setattr(gp, '_update_file_location', fake_update)
    # 让每个 b_list 文件都能匹配到参考点：强制 _match_single_image 返回 (img, loc)
    monkeypatch.setattr(gp, '_match_single_image',
                        lambda img, sref, thr: (img, {'latitude': 31.2, 'longitude': 121.5, 'altitude': 10.0}))

    gp.process_location_info(
        a_list, b_list, [], max_iterations=1,
        should_stop=stop_flag.is_set)
    assert 0 < len(writes) < len(b_list), f'expected partial writes on stop, got {len(writes)}'


def test_date_process_single_file_honours_stop_event_without_changing_status(tmp_path, monkeypatch):
    fp = tmp_path / 'p.jpg'
    fp.write_bytes(b'x')
    ev = threading.Event()
    ev.set()
    monkeypatch.setattr(dt.DateTab, '_process_single_file_change_date',
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError('must not process')))

    tab = dt.DateTab.__new__(dt.DateTab)
    tab._stop_event = ev
    fi = {'path': str(fp), 'status': 'PENDING_SENTINEL', 'new_date': '2024-01-01 00:00:00'}
    kind, updates = tab._process_single_file(fi, 'change_date', False, False, '', '', stop_event=ev)
    assert kind == 'skipped'
    assert updates is None
    assert fi['status'] == 'PENDING_SENTINEL'


def test_stop_locale_key_present_in_all_locales():
    import json, glob
    for p in glob.glob('locales/*.json'):
        d = json.load(open(p, encoding='utf-8'))
        assert d.get('停止'), p
