"""第六十四轮审核确认问题回归测试（R64-1～R64-3）

覆盖：
- R64-1：跨标签路由在全局处理锁被外部任务（如导出 worker）占用时不提前切换标签页、
        不覆盖目标路径栏、给出明确忙碌提示；
- R64-2：地理页只读 .igtscan 导入维护 _importing 标志，关窗时与日期页导入一样提示
        「仅读取文件，不会修改文件」而非「数据损坏」，且标志在收尾/启动异常时正确复位；
- R64-3：只读导入失败经 format_write_error(..., action='read') 返回读取权限/读取失败
        文案而非写入文案；README 补充 Windows/Linux 浏览限制与重命名 FS 回退差异说明；
        新增语言键 6 语言齐全且键数 611→613。
"""

import json
import os
import threading
from types import SimpleNamespace

import pytest

import services.scan_result_service as srs
import ui.date_tab as dt
import ui.geo_tab as gt
import ui.main_window as mw_mod
from utils.exif_utils import format_write_error
from utils.i18n import _

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LANGS = ('zh', 'en', 'fr', 'ru', 'es', 'ar')
CORRUPT_CLOSE_KEY = '仍有任务正在处理中。\n强制退出可能中断文件写入并造成数据损坏。\n确定要强制退出吗？'
IMPORT_CLOSE_KEY = '当前正在导入扫描结果（仅读取文件，不会修改文件）。\n确定要退出吗？'
READ_PERM_KEY = '没有读取权限'
READ_FAIL_KEY = '读取失败（详情见日志）'


class _Var:
    def __init__(self, v=''):
        self.v = v
        self.set_calls = []

    def get(self):
        return self.v

    def set(self, v):
        self.v = v
        self.set_calls.append(v)


class _Widget:
    def __init__(self):
        self.configs = []

    def config(self, **kw):
        self.configs.append(kw)

    def delete(self, *a):
        pass

    def insert(self, *a):
        pass

    def see(self, *a):
        pass


@pytest.fixture(autouse=True)
def _mock_msgbox(monkeypatch):
    """统一 mock 所有涉及的 messagebox，严禁真实模态框阻塞测试"""
    rec = {'info': [], 'warning': [], 'error': [], 'askyesno': []}
    answer = {'askyesno': True}

    def _askyesno(*a, **k):
        rec['askyesno'].append((a, k))
        return answer['askyesno']

    mb = SimpleNamespace(
        showinfo=lambda *a, **k: rec['info'].append(a),
        showwarning=lambda *a, **k: rec['warning'].append(a),
        showerror=lambda *a, **k: rec['error'].append(a),
        askyesno=_askyesno,
    )
    monkeypatch.setattr(dt, 'messagebox', mb)
    monkeypatch.setattr(gt, 'messagebox', mb)
    monkeypatch.setattr(mw_mod, 'messagebox', mb)
    rec['_answer'] = answer
    return rec


@pytest.fixture
def geo_file(tmp_path):
    p = tmp_path / 'geo.igtscan'
    srs.export_scan_result(str(p), [], [], [], source_folder=str(tmp_path))
    raw = json.loads(p.read_text(encoding='utf-8'))
    raw['files_without_location'] = [{
        'path': str(tmp_path / 'g.jpg'), 'filename': 'g.jpg',
        'datetime': '2024-01-01T10:00:00', 'latitude': None,
        'longitude': None, 'altitude': None, 'file_size': 10,
    }]
    p.write_text(json.dumps(raw, ensure_ascii=False), encoding='utf-8')
    return str(p)


@pytest.fixture
def date_file(tmp_path):
    p = tmp_path / 'date.igtscan'
    srs.export_date_scan_result(str(p), [{
        'path': str(tmp_path / 'a.jpg'), 'filename': 'a.jpg',
        'original_date': '2024-01-01 10:00:00', 'new_date': '2024-01-01 10:00:00',
    }], source_folder=str(tmp_path))
    return str(p)


def _build_pair(file_for_test):
    """构造绑定真实 start_scan_import 的两页轻量实例（外部线程锁环境）"""
    app_lock = threading.Lock()  # 与 MainWindow 一致的非重入 Lock
    state = {'is_processing': False, 'external_holds': False}
    ui = []

    def acquire():
        with app_lock:
            if state['is_processing']:
                return False
            state['is_processing'] = True
            return True

    def release():
        with app_lock:
            state['is_processing'] = False

    app = SimpleNamespace(
        root='root-win', lock=app_lock, _closing=False,
        is_processing=False,
        acquire_processing=acquire, release_processing=release,
        register_thread=lambda t: None, post_to_ui=lambda fn: None,
        notebook=SimpleNamespace(select=lambda f: ui.append(('select', f))),
        geo_tab=None, date_tab=None, current_thread=None,
        a=[], b=[], gps_data=[],
    )

    def set_busy(val):
        with app_lock:
            state['is_processing'] = val
            app.is_processing = val

    dt_tab = dt.DateTab.__new__(dt.DateTab)
    dt_tab.frame = 'date-frame'
    dt_tab.app = app
    dt_tab._scanning = False
    dt_tab._processing = False
    dt_tab._importing = False
    dt_tab.selected_directory = _Var('OLD_DATE_DIR')
    dt_tab.status_var = _Var('')
    dt_tab.progress_var = _Var(0)
    dt_tab.operation_mode = _Var('change_date')
    dt_tab.skip_files_with_date = _Var(True)
    dt_tab.skip_existing = _Var(True)
    dt_tab._set_ui_processing_state = lambda b: None
    dt_tab._append_log = lambda s: None

    gt_tab = gt.GeoTab.__new__(gt.GeoTab)
    gt_tab.frame = 'geo-frame'
    gt_tab.app = app
    gt_tab._geo_process_active = False
    gt_tab.geo_selected_directory = _Var('OLD_GEO_DIR')
    gt_tab.status_var = _Var('')
    gt_tab.progress_var = _Var(0)
    gt_tab.result_text = _Widget()
    gt_tab.extract_btn = _Widget()
    gt_tab.process_btn = _Widget()
    gt_tab._btn_show = _Widget()
    gt_tab._btn_export = _Widget()
    gt_tab._raw_write_combo = _Widget()
    gt_tab.is_thread_running = lambda: False

    app.date_tab = dt_tab
    app.geo_tab = gt_tab
    return app, dt_tab, gt_tab, ui, set_busy


class TestR64RouteExternalLock:
    def test_date_to_geo_external_lock_busy_no_switch_no_overwrite(
            self, geo_file, _mock_msgbox):
        app, dtab, gtab, ui, set_busy = _build_pair(geo_file)
        set_busy(True)  # 模拟外部导出任务等持有全局锁

        ret = dt.DateTab.start_scan_import(dtab, geo_file)

        assert ret is False
        assert ui == [], '全局锁被外部任务占用时不应先 notebook.select 切到地理页'
        assert gtab.geo_selected_directory.set_calls == []
        assert dtab.selected_directory.get() == 'OLD_DATE_DIR'
        assert dtab._scanning is False and dtab._importing is False
        assert len(_mock_msgbox['warning']) == 1, '应给用户明确锁占用提示'
        assert _mock_msgbox['info'] == []

    def test_geo_to_date_external_lock_busy_no_switch_no_overwrite(
            self, date_file, _mock_msgbox):
        app, dtab, gtab, ui, set_busy = _build_pair(date_file)
        set_busy(True)

        ret = gt.GeoTab.start_scan_import(gtab, date_file)

        assert ret is False
        assert ui == [], '全局锁被外部任务占用时不应先 notebook.select 切到日期页'
        assert dtab.selected_directory.set_calls == []
        assert gtab.geo_selected_directory.get() == 'OLD_GEO_DIR'
        assert len(_mock_msgbox['warning']) == 1
        assert _mock_msgbox['info'] == []

    def test_normal_route_still_switches_and_starts(self, geo_file, monkeypatch):
        app, dtab, gtab, ui, set_busy = _build_pair(geo_file)
        monkeypatch.setattr(dt.threading, 'Thread',
                            lambda target=None, args=(), daemon=None:
                            SimpleNamespace(start=lambda: None))
        # 地理页 start_scan_import 走真实逻辑但拦截 worker 线程不实际执行
        ret = dt.DateTab.start_scan_import(dtab, geo_file)
        assert ret is True
        assert ui == [('select', 'geo-frame')]
        assert gtab.geo_selected_directory.get() == geo_file


class TestR64GeoImportFlagAndClose:
    def _make_light_geo(self, app):
        g = gt.GeoTab.__new__(gt.GeoTab)
        g.app = app
        g._geo_process_active = False
        g._importing = False
        g.extract_btn = _Widget()
        g.process_btn = _Widget()
        g._btn_show = _Widget()
        g._btn_export = _Widget()
        g._raw_write_combo = _Widget()
        g.geo_selected_directory = _Var('x')
        g.progress_var = _Var(0)
        g.status_var = _Var('')
        g.result_text = _Widget()
        g.is_thread_running = lambda: False
        return g

    def test_geo_importing_flag_set_and_cleared_by_update_ui_state(
            self, tmp_path, monkeypatch):
        fp = tmp_path / 'g.igtscan'
        fp.write_text('{}', encoding='utf-8')
        lock = threading.RLock()
        app = SimpleNamespace(
            lock=lock, current_thread=None, is_processing=False,
            acquire_processing=lambda: True, release_processing=lambda: None,
            register_thread=lambda t: None, post_to_ui=lambda fn: fn(),
            root='root')
        # start_scan_import 内部 is_thread_running 读取 app.lock/is_processing
        g = self._make_light_geo(app)
        monkeypatch.setattr(gt.threading, 'Thread',
                            lambda target=None, args=(), daemon=None:
                            SimpleNamespace(start=lambda: None))

        ret = gt.GeoTab.start_scan_import(g, str(fp))
        assert ret is True
        assert g._importing is True, '地理页导入启动后应置 _importing=True'
        t = app.current_thread
        assert t is not None

        # 模拟主线程收尾回调
        gt.GeoTab.update_ui_state(g, False, t)
        assert g._importing is False, '地理页导入收尾后 _importing 应复位 False'

    def test_geo_importing_flag_reset_on_setup_exception(self, tmp_path):
        fp = tmp_path / 'g.igtscan'
        fp.write_text('{}', encoding='utf-8')
        lock = threading.RLock()
        released = []
        app = SimpleNamespace(
            lock=lock, current_thread=None, is_processing=True,
            acquire_processing=lambda: True,
            release_processing=lambda: released.append(True),
            register_thread=lambda t: None, post_to_ui=lambda fn: fn(),
            root='root')
        g = self._make_light_geo(app)
        # 在拿锁后 UI 初始化阶段制造异常
        def boom(*a, **k):
            raise RuntimeError('ui init failed')
        g.result_text.config = boom

        with pytest.raises(RuntimeError):
            gt.GeoTab.start_scan_import(g, str(fp))
        assert g._importing is False, '启动异常回滚后 _importing 必须复位 False'
        assert app.is_processing is False or released, '启动异常回滚必须释放全局锁'

    def _run_close(self, monkeypatch, gt_importing, dt_importing=False,
                   gt_active=False, answer=False):
        import utils.cleanup_utils as cu
        import utils.exif_utils as exu
        monkeypatch.setattr(cu, 'wait_pending_cleanup_tasks', lambda timeout=0: None)
        monkeypatch.setattr(exu, 'close_exiftool_pool', lambda: None)
        mw = mw_mod.MainWindow.__new__(mw_mod.MainWindow)
        destroyed = []
        stop_ev = threading.Event()
        mw.root = SimpleNamespace(destroy=lambda: destroyed.append(True))
        mw._save_window_geometry = lambda: None
        mw.lock = threading.RLock()
        mw._closing = False
        mw.edit_windows = []
        mw.geo_tab = SimpleNamespace(
            _stop_event=threading.Event(), _geo_process_active=gt_active,
            _importing=gt_importing)
        mw.date_tab = SimpleNamespace(
            _stop_event=stop_ev, _importing=dt_importing, _processing=False)
        t = threading.Thread(target=stop_ev.wait, args=(1.5,), daemon=True)
        t.start()
        mw.background_threads = [t]
        return mw, destroyed, t

    def test_geo_readonly_import_close_uses_non_corruption_prompt(
            self, monkeypatch, _mock_msgbox):
        monkeypatch.setitem(_mock_msgbox['_answer'], 'askyesno', True)
        mw, destroyed, t = self._run_close(monkeypatch, gt_importing=True, answer=True)
        mw._on_window_close()
        t.join(timeout=2.0)
        assert _mock_msgbox['askyesno']
        prompt = _mock_msgbox['askyesno'][0][0][1]
        assert prompt == _(IMPORT_CLOSE_KEY)
        assert '数据损坏' not in prompt
        assert mw._closing is True and destroyed == [True]

    def test_geo_non_import_busy_keeps_corruption_prompt(
            self, monkeypatch, _mock_msgbox):
        monkeypatch.setitem(_mock_msgbox['_answer'], 'askyesno', True)
        mw, destroyed, t = self._run_close(monkeypatch, gt_importing=False, answer=True)
        mw._on_window_close()
        t.join(timeout=2.0)
        assert _mock_msgbox['askyesno'][0][0][1] == _(CORRUPT_CLOSE_KEY)
        assert mw._closing is True and destroyed == [True]


class TestR64ReadActionErrorsAndLocales:
    def test_format_write_error_read_action_defaults_and_overrides(self):
        assert format_write_error(PermissionError()) == _('没有写入权限')
        assert format_write_error(PermissionError(), action='read') == _(READ_PERM_KEY)
        # 非权限通用异常：read 模式给读取失败兜底，write 模式保持写入失败
        assert format_write_error(Exception('x')) == _('写入失败（详情见日志）')
        assert format_write_error(Exception('x'), action='read') == _(READ_FAIL_KEY)
        # 带 user_message 的具体错误优先透传
        e = ValueError('bad')
        e.user_message = '文件格式无效'
        assert format_write_error(e, action='read') == '文件格式无效'

    def test_date_import_permission_error_reports_read_permission(
            self, tmp_path, monkeypatch, _mock_msgbox):
        fp = tmp_path / 'unreadable.igtscan'
        fp.write_text('{}', encoding='utf-8')
        tab = dt.DateTab.__new__(dt.DateTab)
        tab.app = SimpleNamespace(
            _closing=False, post_to_ui=lambda fn: fn(),
            release_processing=lambda: None)
        tab.files_to_process = [{'path': '/keep.jpg'}]
        tab.status_var = _Var('')
        tab._finish_scan_import_ui = lambda: None
        monkeypatch.setattr(dt, 'load_date_scan_result',
                            lambda p: (_ for _ in ()).throw(PermissionError()))

        tab._import_scan_result_thread(str(fp), 'change_date', True, True)
        assert len(_mock_msgbox['error']) == 1
        msg = _mock_msgbox['error'][0][1]
        assert _(READ_PERM_KEY) in msg
        assert _('没有写入权限') not in msg
        assert tab.files_to_process == [{'path': '/keep.jpg'}]

    def test_geo_import_permission_error_reports_read_permission(
            self, tmp_path, monkeypatch, _mock_msgbox):
        g = gt.GeoTab.__new__(gt.GeoTab)
        g.app = SimpleNamespace(a=[], b=[], gps_data=[], lock=threading.RLock())
        g.status_var = _Var('')
        g.progress_var = _Var(0)
        g.result_text = _Widget()
        g.root_after = lambda fn: fn()
        g.update_ui_state = lambda *a, **k: None
        monkeypatch.setattr(gt, 'load_scan_result',
                            lambda p: (_ for _ in ()).throw(PermissionError()))

        g._import_wrapper('/no/read/perm.igtscan')
        assert len(_mock_msgbox['error']) == 1
        msg = _mock_msgbox['error'][0][1]
        assert _(READ_PERM_KEY) in msg
        assert _('没有写入权限') not in msg

    def test_locales_synced_keys_and_read_keys_translated(self):
        packs = [json.load(open(os.path.join(ROOT, 'locales', f'{l}.json'),
                                 encoding='utf-8')) for l in LANGS]
        assert all(packs), '语言包不应为空'
        keys = set(packs[0].keys())
        for p in packs:
            assert set(p.keys()) == keys
            assert p[READ_PERM_KEY] and p[READ_FAIL_KEY]

    def test_readme_clarifies_windows_browse_and_rename_fs_fallback(self):
        text = open(os.path.join(ROOT, 'README.md'), encoding='utf-8').read()
        assert '同样支持浏览混选/填入/拖放' not in text
        assert 'Windows' in text and '文件系统' in text
