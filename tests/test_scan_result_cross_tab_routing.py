"""跨标签页 .igtscan 自动识别、自动切换导入与适用说明提示测试（2027-01-01）

用户反馈：把日期页扫描结果拿去地理页导入（或反向）不应报「文件格式无效或已损坏」，
而应说明此文件如何适用；最佳体验是程序自动转到相应标签页并直接导入使用该文件。
"""

import json
import os
import threading
from types import SimpleNamespace

import pytest

import services.scan_result_service as srs
import ui.date_tab as dt
import ui.geo_tab as gt
from models.media_file import FileStatus

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LANGS = ('zh', 'en', 'fr', 'ru', 'es', 'ar')
USAGE_KEY = '此文件是「{0}」的扫描结果，请在「{0}」标签页导入'


class _Var:
    def __init__(self, v=''):
        self.v = v

    def get(self):
        return self.v

    def set(self, v):
        self.v = v


@pytest.fixture(autouse=True)
def _msgbox_rec(monkeypatch):
    """强制 mock 两页消息框：避免红测或异常分支弹出真实模态框阻塞/崩溃"""
    rec = {'info': [], 'warning': [], 'error': []}
    mb = SimpleNamespace(
        showinfo=lambda *a, **k: rec['info'].append(a),
        showwarning=lambda *a, **k: rec['warning'].append(a),
        showerror=lambda *a, **k: rec['error'].append(a),
        askyesno=lambda *a, **k: True,
        askokcancel=lambda *a, **k: True,
    )
    monkeypatch.setattr(dt, 'messagebox', mb)
    monkeypatch.setattr(gt, 'messagebox', mb)
    return rec


@pytest.fixture
def geo_scan_file(tmp_path):
    p = tmp_path / 'geo.igtscan'
    srs.export_scan_result(str(p), [], [], [], source_folder=str(tmp_path))
    return str(p)


@pytest.fixture
def date_scan_file(tmp_path):
    p = tmp_path / 'date.igtscan'
    srs.export_date_scan_result(str(p), [{
        'path': str(tmp_path / 'a.jpg'), 'filename': 'a.jpg',
        'original_date': '2024-01-01 10:00:00', 'new_date': None,
        'status': FileStatus.PENDING_DATE_CHANGE,
    }], source_folder=str(tmp_path))
    return str(p)


def _notebook():
    sels = []
    return SimpleNamespace(frame=None, select=lambda f: sels.append(f)), sels


def _make_date_host(geo_tab_obj, geo_scan_path):
    nb, sels = _notebook()
    lock_held = []
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.app = SimpleNamespace(
        root='root-win', lock=None, notebook=nb, geo_tab=geo_tab_obj,
        acquire_processing=lambda: lock_held.append(1) or True,
        release_processing=lambda: lock_held.append(-1),
        post_to_ui=lambda fn: fn(), register_thread=lambda t: None,
    )
    tab._scanning = False
    tab._importing = False
    tab._processing = False
    tab.selected_directory = _Var(geo_scan_path)
    tab.status_var = _Var('')
    tab.progress_var = _Var(0)
    tab.operation_mode = _Var('change_date')
    tab.skip_files_with_date = _Var(True)
    tab.skip_existing = _Var(True)
    tab._set_ui_processing_state = lambda b: None
    tab._append_log = lambda s: None
    tab._state_lock_held = lock_held
    return tab, sels


def _make_geo_host(date_tab_obj, date_scan_path):
    nb, sels = _notebook()
    lock_held = []
    tab = gt.GeoTab.__new__(gt.GeoTab)
    tab.app = SimpleNamespace(
        root='root-win', lock=threading.RLock(), notebook=nb, date_tab=date_tab_obj,
        acquire_processing=lambda: lock_held.append(1) or True,
        release_processing=lambda: lock_held.append(-1),
        current_thread=None, is_processing=False,
        register_thread=lambda t: None, post_to_ui=lambda fn: fn(),
    )
    tab.geo_selected_directory = _Var(date_scan_path)
    tab._lock_probe = lock_held
    return tab, sels


class TestDetectScanResultKind:
    def test_detects_geo_date_and_unknown(self, geo_scan_file, date_scan_file, tmp_path):
        assert srs.detect_scan_result_kind(geo_scan_file) == srs.SCAN_KIND_GEO
        assert srs.detect_scan_result_kind(date_scan_file) == srs.SCAN_KIND_DATE

        bad = tmp_path / 'bad.igtscan'
        bad.write_text('{not json', encoding='utf-8')
        unknown_fmt = tmp_path / 'unk.igtscan'
        unknown_fmt.write_text(json.dumps({'format': 'other', 'files': []}), encoding='utf-8')
        arr = tmp_path / 'arr.igtscan'
        arr.write_text('[1, 2]', encoding='utf-8')
        for p in (str(bad), str(unknown_fmt), str(arr),
                  str(tmp_path / 'missing.igtscan'), ''):
            assert srs.detect_scan_result_kind(p) is None


class TestServiceCrossFormatMessageExplainsUsage:
    def test_geo_loader_rejects_date_file_with_usage_not_corruption(
            self, date_scan_file):
        with pytest.raises(srs.ScanResultError) as ei:
            srs.load_scan_result(date_scan_file)
        msg = str(ei.value)
        assert dt._('日期处理') in msg
        assert msg == dt._(USAGE_KEY).format(dt._('日期处理'))
        assert dt._('扫描结果文件格式无效或已损坏') not in msg

    def test_date_loader_rejects_geo_file_with_usage_not_corruption(
            self, geo_scan_file):
        with pytest.raises(srs.ScanResultError) as ei:
            srs.load_date_scan_result(geo_scan_file)
        msg = str(ei.value)
        assert gt._('地理位置处理') in msg
        assert msg == gt._(USAGE_KEY).format(gt._('地理位置处理'))
        assert dt._('扫描结果文件格式无效或已损坏') not in msg


class TestAutoSwitchAndImport:
    def test_date_start_scan_import_auto_switches_to_geo_and_imports(
            self, geo_scan_file):
        imported = []
        geo_tab_obj = SimpleNamespace(
            frame='geo-tab-frame',
            geo_selected_directory=_Var(''),
            start_scan_import=lambda fp: imported.append(fp),
        )
        tab, sels = _make_date_host(geo_tab_obj, geo_scan_file)
        local_imports = []
        tab._import_scan_result_thread = lambda *a: local_imports.append(a)

        tab.start_scan_import(geo_scan_file)

        assert sels == ['geo-tab-frame']
        assert geo_tab_obj.geo_selected_directory.get() == geo_scan_file
        assert imported == [geo_scan_file]
        assert local_imports == [], '日期页不应在本地按日期格式启动 worker'
        assert tab._scanning is False
        assert tab._state_lock_held == [], '日期页不应为转发占用全局锁'

    def test_geo_start_scan_import_auto_switches_to_date_and_imports(
            self, date_scan_file):
        imported = []
        date_tab_obj = SimpleNamespace(
            frame='date-tab-frame',
            selected_directory=_Var(''),
            start_scan_import=lambda fp: imported.append(fp),
        )
        tab, sels = _make_geo_host(date_tab_obj, date_scan_file)
        tab.start_scan_import(date_scan_file)

        assert sels == ['date-tab-frame']
        assert date_tab_obj.selected_directory.get() == date_scan_file
        assert imported == [date_scan_file]
        assert tab._lock_probe == [], '地理页不应在本地占用全局锁'

    def test_date_button_scan_files_routes_to_geo_tab(self, geo_scan_file):
        imported = []
        geo_tab_obj = SimpleNamespace(
            frame='geo-tab-frame',
            geo_selected_directory=_Var(''),
            start_scan_import=lambda fp: imported.append(fp),
        )
        tab, sels = _make_date_host(geo_tab_obj, geo_scan_file)
        tab.scan_files()
        assert imported == [geo_scan_file]
        assert sels == ['geo-tab-frame']

    def test_geo_button_extract_thread_routes_to_date_tab(self, date_scan_file):
        imported = []
        date_tab_obj = SimpleNamespace(
            frame='date-tab-frame',
            selected_directory=_Var(''),
            start_scan_import=lambda fp: imported.append(fp),
        )
        tab, sels = _make_geo_host(date_tab_obj, date_scan_file)
        tab.start_extract_thread()
        assert imported == [date_scan_file]
        assert sels == ['date-tab-frame']

    def test_own_format_imports_in_place_without_switching(self, date_scan_file):
        imported = []
        geo_tab_obj = SimpleNamespace(
            frame='geo-tab-frame', start_scan_import=lambda fp: imported.append(fp))
        tab, sels = _make_date_host(geo_tab_obj, date_scan_file)
        # 替换 worker 线程启动为记录调用（同格式不应触发跨页切换）
        tab.operation_mode = _Var('change_date')
        started = []

        class _DummyThread:
            def __init__(self, target=None, args=(), daemon=None):
                self._t, self._a = target, args

            def start(self):
                started.append(self._a[0])

        orig_thread = dt.threading.Thread
        dt.threading.Thread = _DummyThread
        try:
            tab.start_scan_import(date_scan_file)
        finally:
            dt.threading.Thread = orig_thread
        assert sels == []
        assert imported == []
        assert started == [date_scan_file]
        assert tab._scanning is True  # 同格式正常进入本地导入状态


class TestAutoSwitchFallbackPrompt:
    def test_missing_target_tab_shows_usage_info_instead_of_corruption(
            self, geo_scan_file, _msgbox_rec):
        tab, sels = _make_date_host(None, geo_scan_file)
        tab.start_scan_import(geo_scan_file)
        assert len(_msgbox_rec['info']) == 1
        text = _msgbox_rec['info'][0][1]
        assert gt._('地理位置处理') in text
        assert text == gt._(USAGE_KEY).format(gt._('地理位置处理'))
        assert dt._('扫描结果文件格式无效或已损坏') not in text
        assert sels == []

    def test_notebook_select_exception_is_caught_and_prompted(
            self, date_scan_file, _msgbox_rec):
        def bad_select(_f):
            raise RuntimeError('notebook broken')

        date_tab_obj = SimpleNamespace(
            frame='date-frame', selected_directory=_Var(''),
            start_scan_import=lambda fp: None)
        nb = SimpleNamespace(select=bad_select)
        tab = gt.GeoTab.__new__(gt.GeoTab)
        tab.app = SimpleNamespace(
            root='root', lock=threading.RLock(), notebook=nb, date_tab=date_tab_obj,
            current_thread=None, is_processing=False,
            acquire_processing=lambda: True, release_processing=lambda: None)
        tab.geo_selected_directory = _Var(date_scan_file)

        tab.start_scan_import(date_scan_file)  # 不向外抛异常
        assert len(_msgbox_rec['info']) == 1
        assert dt._('日期处理') in _msgbox_rec['info'][0][1]


class TestNewUsageLocaleKey:
    def test_key_present_translated_and_formatted_in_all_six_languages(self):
        for lang in LANGS:
            data = json.load(open(os.path.join(ROOT, 'locales', lang + '.json'),
                                  encoding='utf-8'))
            assert USAGE_KEY in data and '{0}' in data[USAGE_KEY]
            filled = data[USAGE_KEY].format('TabX')
            assert '{0}' not in filled and 'TabX' in filled
            for tab_key in ('日期处理', '地理位置处理'):
                assert data.get(tab_key), (lang, tab_key)
