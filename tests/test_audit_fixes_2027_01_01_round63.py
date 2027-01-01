"""第六十三轮审核确认问题回归测试（R63-1～R63-4 + 工程加固项）

覆盖：
- R63-1：跨标签路由在目标页忙碌/扫描中/全局锁冲突时不覆盖目标路径栏、不静默无响应；
- R63-2：detect_scan_result_kind 只读文件头部少量字节，不在主线程全量 json.load；
- R63-3：导入目录 listdir 循环响应 _closing 退出、慢目录循环有节流进度反馈；
       纯读取导入关窗提示不误导为「文件写入损坏风险」；
- R63-4：导入 filename 与 path basename 强一致；
- 工程加固：.igtscan 导出原子替换（写失败保留原文件且无临时残留）、语言包末尾换行、
  日期页导出保存框 initialdir 传递。
"""

import builtins
import json
import os
import threading
from types import SimpleNamespace

import pytest

import services.scan_result_service as srs
import ui.date_tab as dt
import ui.geo_tab as gt
import ui.main_window as mw_mod
from models.media_file import FileStatus
from utils.i18n import _

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LANGS = ('zh', 'en', 'fr', 'ru', 'es', 'ar')
CORRUPT_CLOSE_KEY = '仍有任务正在处理中。\n强制退出可能中断文件写入并造成数据损坏。\n确定要强制退出吗？'
IMPORT_CLOSE_KEY = '当前正在导入扫描结果（仅读取文件，不会修改文件）。\n确定要退出吗？'


class _Var:
    def __init__(self, v=''):
        self.v = v

    def get(self):
        return self.v

    def set(self, v):
        self.v = v


class _FakeText:
    def config(self, **kw):
        pass

    def delete(self, *a):
        pass

    def insert(self, *a):
        pass

    def see(self, *a):
        pass


@pytest.fixture(autouse=True)
def _mock_msgbox(monkeypatch):
    """统一 mock 三处模块级 messagebox，防止任何分支弹真实模态框阻塞全量测试"""
    rec = {'info': [], 'warning': [], 'error': [], 'askyesno': []}
    mb = SimpleNamespace(
        showinfo=lambda *a, **k: rec['info'].append(a),
        showwarning=lambda *a, **k: rec['warning'].append(a),
        showerror=lambda *a, **k: rec['error'].append(a),
        askyesno=lambda *a, **k: rec['askyesno'].append((a, k)) or True,
    )
    monkeypatch.setattr(dt, 'messagebox', mb)
    monkeypatch.setattr(gt, 'messagebox', mb)
    monkeypatch.setattr(mw_mod, 'messagebox', mb)
    return rec


@pytest.fixture
def date_file(tmp_path):
    p = tmp_path / 'date.igtscan'
    srs.export_date_scan_result(str(p), [{
        'path': str(tmp_path / 'a.jpg'), 'filename': 'a.jpg',
        'original_date': '2024-01-01 10:00:00', 'new_date': '2024-01-01 10:00:00',
        'status': FileStatus.PENDING_DATE_CHANGE,
    }], source_folder=str(tmp_path))
    return str(p)


@pytest.fixture
def geo_file(tmp_path):
    p = tmp_path / 'geo.igtscan'
    srs.export_scan_result(str(p), [], [], [], source_folder=str(tmp_path))
    # load_scan_result 允许 files_with_location 为空？导出空列表若 loader 拒绝则补一条
    raw = json.loads(open(p, encoding='utf-8').read())
    if not raw.get('files_with_location') and not raw.get('files_without_location'):
        raw['files_without_location'] = [{
            'path': str(tmp_path / 'g.jpg'), 'filename': 'g.jpg',
            'datetime': '2024-01-01T10:00:00', 'latitude': None,
            'longitude': None, 'altitude': None, 'file_size': 10,
        }]
        p.write_text(json.dumps(raw, ensure_ascii=False), encoding='utf-8')
    return str(p)


class _DummyThread:
    instances = []

    def __init__(self, target=None, args=(), daemon=None):
        self.target, self.args, self.daemon = target, args, daemon
        _DummyThread.instances.append(self)

    def start(self):
        pass


def _make_date_tab(tmp_path, mode='change_date', lock_ok=True):
    tab = dt.DateTab.__new__(dt.DateTab)
    state = {'lock': False}

    def acquire():
        if not lock_ok or state['lock']:
            return False
        state['lock'] = True
        return True

    def release():
        state['lock'] = False

    sels = []
    app = SimpleNamespace(
        root='root-win', lock=threading.RLock(), _closing=False,
        acquire_processing=acquire, release_processing=release,
        register_thread=lambda t: None, post_to_ui=lambda fn: fn(),
        notebook=SimpleNamespace(select=lambda f: sels.append(f)),
        geo_tab=None, date_tab=None,
    )
    tab.app = app
    tab._state = state
    tab._sels = sels
    tab._scanning = False
    tab._importing = False
    tab._processing = False
    tab.files_to_process = []
    tab._dir_entries_cache = {}
    tab._pending_preview_dir_entries = None
    tab._last_scan_folder = str(tmp_path)
    tab.selected_directory = _Var(str(tmp_path / 'orig_date_dir'))
    tab.status_var = _Var('')
    tab.progress_var = _Var(0)
    tab.operation_mode = _Var(mode)
    tab.skip_files_with_date = _Var(True)
    tab.skip_existing = _Var(True)
    tab._set_ui_processing_state = lambda b: None
    tab._append_log = lambda s: None
    tab._preview_calls = []
    tab._update_preview = lambda: tab._preview_calls.append(1)
    return tab


def _make_geo_tab(tmp_path, lock_ok=True):
    tab = gt.GeoTab.__new__(gt.GeoTab)
    state = {'lock': False}

    def acquire():
        if not lock_ok or state['lock']:
            return False
        state['lock'] = True
        return True

    def release():
        state['lock'] = False

    sels = []
    app = SimpleNamespace(
        root='root-win', lock=threading.RLock(), is_processing=False,
        current_thread=None, _closing=False,
        acquire_processing=acquire, release_processing=release,
        register_thread=lambda t: None, post_to_ui=lambda fn: fn(),
        notebook=SimpleNamespace(select=lambda f: sels.append(f)),
        geo_tab=None, date_tab=None,
    )
    tab.app = app
    tab._state = state
    tab._sels = sels
    tab._geo_process_active = False
    tab._stop_event = threading.Event()
    tab.geo_selected_directory = _Var(str(tmp_path / 'orig_geo_dir'))
    tab.status_var = _Var('')
    tab.progress_var = _Var(0)
    tab.result_text = _FakeText()
    tab.update_ui_state = lambda b, t=None: None
    tab._busy = False
    tab.is_thread_running = lambda: tab._busy
    tab.frame = 'geo-frame'
    return tab


# ---------------------------------------------------------------------------
# R63-1：跨标签路由忙碌守卫与路径保护
# ---------------------------------------------------------------------------

class TestR63CrossTabRoutingGuards:
    def test_date_start_scan_import_while_scanning_warns_not_silent(
            self, tmp_path, date_file, _mock_msgbox, monkeypatch):
        tab = _make_date_tab(tmp_path)
        tab._scanning = True
        monkeypatch.setattr(dt.threading, 'Thread', _DummyThread)
        ret = tab.start_scan_import(date_file)
        assert ret is False
        assert _mock_msgbox['warning'], '扫描中重复导入不得静默 return，必须给出忙碌提示'
        assert not _DummyThread.instances

    def test_route_to_scanning_date_tab_keeps_path_and_no_switch(
            self, tmp_path, date_file, _mock_msgbox, monkeypatch):
        _DummyThread.instances = []
        monkeypatch.setattr(dt.threading, 'Thread', _DummyThread)
        monkeypatch.setattr(gt.threading, 'Thread', _DummyThread)
        gtab = _make_geo_tab(tmp_path)
        dtab = _make_date_tab(tmp_path)
        dtab._scanning = True
        dtab.selected_directory.set('/original/date/folder')
        dtab.frame = 'date-frame'
        shared_app = gtab.app
        dtab.app = shared_app
        shared_app.date_tab = dtab
        shared_app.geo_tab = gtab

        ret = gtab.start_scan_import(date_file)
        assert ret is False or ret is None
        assert gtab._sels == [], '目标扫描中不应先切标签再把用户路径覆盖掉'
        assert dtab.selected_directory.get() == '/original/date/folder'
        assert _mock_msgbox['warning'], '必须给出明确忙碌提示而非完全静默'
        assert not _DummyThread.instances, '不得启动重复导入线程'
        assert gtab._state['lock'] is False

    def test_route_to_lock_busy_date_tab_does_not_overwrite_path(
            self, tmp_path, date_file, _mock_msgbox, monkeypatch):
        _DummyThread.instances = []
        monkeypatch.setattr(dt.threading, 'Thread', _DummyThread)
        monkeypatch.setattr(gt.threading, 'Thread', _DummyThread)
        gtab = _make_geo_tab(tmp_path)
        dtab = _make_date_tab(tmp_path, lock_ok=False)
        dtab.selected_directory.set('/keep/this/date/folder')
        dtab.frame = 'date-frame'
        gtab.app.date_tab = dtab
        # 两页共用同一个全局锁语义
        dtab.app.acquire_processing = lambda: False
        dtab.app.notebook = gtab.app.notebook

        gtab.start_scan_import(date_file)
        assert dtab.selected_directory.get() == '/keep/this/date/folder', \
            '目标获取全局锁失败时不得把其路径栏覆盖为 .igtscan 路径'
        assert _mock_msgbox['warning']
        assert not _DummyThread.instances

    def test_route_to_busy_geo_tab_keeps_path_and_no_switch(
            self, tmp_path, geo_file, _mock_msgbox, monkeypatch):
        _DummyThread.instances = []
        monkeypatch.setattr(dt.threading, 'Thread', _DummyThread)
        monkeypatch.setattr(gt.threading, 'Thread', _DummyThread)
        dtab = _make_date_tab(tmp_path)
        gtab = _make_geo_tab(tmp_path)
        gtab._busy = True
        gtab.geo_selected_directory.set('/keep/this/geo/folder')
        dtab.app.geo_tab = gtab
        gtab.app.notebook = dtab.app.notebook

        dtab.start_scan_import(geo_file)
        assert dtab._sels == []
        assert gtab.geo_selected_directory.get() == '/keep/this/geo/folder'
        assert _mock_msgbox['warning']
        assert not _DummyThread.instances

    def test_successful_route_syncs_path_and_starts_real_target_import(
            self, tmp_path, date_file, monkeypatch):
        _DummyThread.instances = []
        monkeypatch.setattr(dt.threading, 'Thread', _DummyThread)
        gtab = _make_geo_tab(tmp_path)
        dtab = _make_date_tab(tmp_path)
        dtab.selected_directory.set('/old/date/folder')
        dtab.frame = 'date-frame'
        gtab.app.date_tab = dtab
        dtab.app.notebook = gtab.app.notebook

        gtab.start_scan_import(date_file)
        assert gtab._sels == ['date-frame']
        assert dtab.selected_directory.get() == date_file
        assert dtab._scanning is True and dtab._importing is True
        assert len(_DummyThread.instances) == 1


# ---------------------------------------------------------------------------
# R63-2：detect_scan_result_kind 只读头部
# ---------------------------------------------------------------------------

class TestR63DetectReadsHeadOnly:
    def test_detect_does_not_full_read_or_full_parse_large_file(
            self, tmp_path, monkeypatch):
        rows = [{'path': f'/tmp/d{i}/IMG_{i:05d}.jpg',
                 'filename': f'IMG_{i:05d}.jpg'} for i in range(40000)]
        p = tmp_path / 'big.igtscan'
        p.write_text(json.dumps({
            'format': srs.DATE_SCAN_RESULT_FORMAT, 'version': 1, 'files': rows,
        }), encoding='utf-8')
        assert os.path.getsize(p) > 500 * 1024

        real_open = builtins.open
        stats = {'max_read_size': 0, 'bytes_read': 0}

        class _GuardedFile:
            def __init__(self, fp):
                self._fp = fp

            def __enter__(self):
                self._fp.__enter__()
                return self

            def __exit__(self, *a):
                return self._fp.__exit__(*a)

            def read(self, size=-1):
                stats['max_read_size'] = max(
                    stats['max_read_size'], size if size is not None else -1)
                if size is None or size < 0 or size > 65536:
                    raise AssertionError(f'主线程探测不应全量读取文件: size={size}')
                data = self._fp.read(size)
                stats['bytes_read'] += len(data.encode('utf-8'))
                return data

        def guarded_open(path, *a, **kw):
            f = real_open(path, *a, **kw)
            if os.fspath(path) == str(p):
                return _GuardedFile(f)
            return f

        monkeypatch.setattr(builtins, 'open', guarded_open)
        assert srs.detect_scan_result_kind(str(p)) == srs.SCAN_KIND_DATE
        assert stats['bytes_read'] <= 65536

    def test_detect_handles_format_beyond_head_and_corrupt_gracefully(
            self, tmp_path):
        # format 被手工放到 64KB 之后：探测可保守返回 None，不抛异常、不误判格式
        p = tmp_path / 'late_fmt.igtscan'
        p.write_text('{"pad": "' + ('x' * 70000) + '", "format": "'
                     + srs.DATE_SCAN_RESULT_FORMAT + '"}', encoding='utf-8')
        assert srs.detect_scan_result_kind(str(p)) is None
        bad = tmp_path / 'bad.igtscan'
        bad.write_bytes(b'\xff\xfe\x80 not json')
        assert srs.detect_scan_result_kind(str(bad)) is None


# ---------------------------------------------------------------------------
# R63-3：导入取消响应、进度与关窗提示
# ---------------------------------------------------------------------------

class TestR63ImportCancelAndClosePrompt:
    def test_import_does_not_listdir_record_dirs(
            self, tmp_path, monkeypatch):
        dirs = []
        items = []
        for i in range(5):
            d = tmp_path / f'dir_{i}'
            d.mkdir()
            (d / 'a.jpg').write_bytes(b'x')
            dirs.append(d)
            items.append({'path': str(d / 'a.jpg'), 'filename': 'a.jpg',
                          'original_date': None, 'new_date': None})
        out = tmp_path / 'many_dirs.igtscan'
        srs.export_date_scan_result(str(out), items, source_folder=str(tmp_path))

        tab = _make_date_tab(tmp_path)
        calls = {'n': 0}
        real_listdir = os.listdir

        def wrapped_listdir(path):
            # 只对记录所在目录计数（不拦截沙箱内部其它路径 listdir）
            if str(path) in {str(d) for d in dirs}:
                calls['n'] += 1
            return real_listdir(path)

        monkeypatch.setattr(dt.os, 'listdir', wrapped_listdir)
        tab._import_scan_result_thread(str(out), 'change_date', True, True)
        # 导入速度修复：不再对记录所在目录逐个 listdir（SMB 上会耗时数分钟），
        # 目录索引完全由记录文件名在内存构造，导入结果立即应用
        assert calls['n'] == 0
        assert len(tab.files_to_process) == 5

    def test_import_aborts_without_apply_when_closing_after_load(
            self, tmp_path, monkeypatch):
        items = []
        for i in range(5):
            items.append({'path': str(tmp_path / f'd{i}' / 'a.jpg'),
                          'filename': 'a.jpg',
                          'original_date': None, 'new_date': None})
        out = tmp_path / 'many_dirs.igtscan'
        srs.export_date_scan_result(str(out), items, source_folder=str(tmp_path))

        tab = _make_date_tab(tmp_path)
        real_load = dt.load_date_scan_result

        def load_then_close(path):
            res = real_load(path)
            tab.app._closing = True
            return res

        monkeypatch.setattr(dt, 'load_date_scan_result', load_then_close)
        tab._import_scan_result_thread(str(out), 'change_date', True, True)
        # 关窗后不应用导入结果、不刷新预览、不改写列表
        assert tab.files_to_process == []
        assert tab._preview_calls == []

    def test_update_import_progress_updates_progress_and_status(self, tmp_path):
        tab = _make_date_tab(tmp_path)
        tab._update_import_progress(3, 10)
        assert tab.progress_var.get() == pytest.approx(30.0)
        assert '3/10' in tab.status_var.get()

    def _make_closing_window(self, importing):
        mw = mw_mod.MainWindow.__new__(mw_mod.MainWindow)
        destroyed = []
        stop_ev = threading.Event()
        mw.root = SimpleNamespace(destroy=lambda: destroyed.append(True))
        mw._save_window_geometry = lambda: None
        mw.lock = threading.RLock()
        mw._closing = False
        mw.edit_windows = []
        mw.geo_tab = SimpleNamespace(
            _stop_event=threading.Event(), _geo_process_active=False)
        mw.date_tab = SimpleNamespace(
            _stop_event=stop_ev, _importing=importing,
            _processing=not importing, _scanning=importing)

        t = threading.Thread(target=stop_ev.wait, args=(2.0,), daemon=True)
        t.start()
        mw.background_threads = [t]
        return mw, destroyed, t

    def test_pure_import_close_uses_non_corruption_prompt(
            self, monkeypatch, _mock_msgbox):
        import utils.cleanup_utils as cu
        import utils.exif_utils as exu
        monkeypatch.setattr(cu, 'wait_pending_cleanup_tasks', lambda timeout=0: None)
        monkeypatch.setattr(exu, 'close_exiftool_pool', lambda: None)
        mw, destroyed, t = self._make_closing_window(importing=True)
        mw._on_window_close()
        t.join(timeout=2.0)
        assert _mock_msgbox['askyesno'], '应弹出确认框'
        prompt = _mock_msgbox['askyesno'][0][0][1]
        assert prompt == _(IMPORT_CLOSE_KEY)
        assert '数据损坏' not in prompt
        assert mw._closing is True and destroyed == [True]

    def test_processing_close_keeps_corruption_warning(
            self, monkeypatch, _mock_msgbox):
        import utils.cleanup_utils as cu
        import utils.exif_utils as exu
        monkeypatch.setattr(cu, 'wait_pending_cleanup_tasks', lambda timeout=0: None)
        monkeypatch.setattr(exu, 'close_exiftool_pool', lambda: None)
        mw, destroyed, t = self._make_closing_window(importing=False)
        mw._on_window_close()
        t.join(timeout=2.0)
        prompt = _mock_msgbox['askyesno'][0][0][1]
        assert prompt == _(CORRUPT_CLOSE_KEY)
        assert mw._closing is True and destroyed == [True]


# ---------------------------------------------------------------------------
# R63-4：filename 与 path basename 强一致
# ---------------------------------------------------------------------------

class TestR63FilenameConsistency:
    def test_date_loader_normalizes_mismatched_filename(self, tmp_path):
        p = tmp_path / 'mismatch.igtscan'
        p.write_text(json.dumps({
            'format': srs.DATE_SCAN_RESULT_FORMAT, 'version': 1,
            'files': [{'path': '/data/real_photo.jpg', 'filename': 'FAKE_name.jpg'}],
        }, ensure_ascii=False), encoding='utf-8')
        records, _ = srs.load_date_scan_result(str(p))
        assert records[0]['filename'] == 'real_photo.jpg'

    def test_geo_loader_normalizes_mismatched_filename(self, tmp_path):
        p = tmp_path / 'geo_mismatch.igtscan'
        p.write_text(json.dumps({
            'format': srs.SCAN_RESULT_FORMAT, 'version': 1,
            'files_with_location': [],
            'files_without_location': [{
                'path': '/data/real_geo.png', 'filename': 'other.jpg',
            }],
        }, ensure_ascii=False), encoding='utf-8')
        a_list, b_list, _, _ = srs.load_scan_result(str(p))
        assert b_list[0].filename == 'real_geo.png'

    def test_import_skip_with_date_uses_actual_basename(self, tmp_path):
        p = tmp_path / 'rename_skip.igtscan'
        real_path = str(tmp_path / '2023-05-06_07-08-09.jpg')
        p.write_text(json.dumps({
            'format': srs.DATE_SCAN_RESULT_FORMAT, 'version': 1,
            'files': [{'path': real_path, 'filename': 'no_date_here.jpg',
                       'original_date': '2023-05-06 07:08:09',
                       'new_date': '2023-05-06 07:08:09'}],
        }, ensure_ascii=False), encoding='utf-8')
        tab = _make_date_tab(tmp_path, mode='rename_file')
        tab._import_scan_result_thread(str(p), 'rename_file', True, True)
        assert len(tab.files_to_process) == 1
        assert tab.files_to_process[0]['status'] == FileStatus.SKIPPED


# ---------------------------------------------------------------------------
# 工程加固：原子导出、语言包换行、导出 initialdir
# ---------------------------------------------------------------------------

class TestR63ExportAndHygiene:
    def test_date_export_atomic_preserves_old_file_on_failure(
            self, tmp_path, monkeypatch):
        d = tmp_path / 'exp'
        d.mkdir()
        target = d / 'cache.igtscan'
        target.write_bytes(b'OLD_GOOD_JSON')

        def failing_dump(obj, fp, **kw):
            fp.write('{"partial": ')
            fp.flush()
            raise RuntimeError('simulated disk full')

        monkeypatch.setattr(srs.json, 'dump', failing_dump)
        with pytest.raises(RuntimeError):
            srs.export_date_scan_result(str(target), [
                {'path': '/a.jpg', 'filename': 'a.jpg'}])
        assert target.read_bytes() == b'OLD_GOOD_JSON'
        assert os.listdir(d) == ['cache.igtscan'], '失败后不得残留临时文件'

    def test_geo_export_atomic_preserves_old_file_on_failure(
            self, tmp_path, monkeypatch):
        d = tmp_path / 'exp_geo'
        d.mkdir()
        target = d / 'geo.igtscan'
        target.write_bytes(b'OLD_GEO_JSON')

        def failing_dump(obj, fp, **kw):
            fp.write('{"partial": ')
            fp.flush()
            raise RuntimeError('simulated write error')

        monkeypatch.setattr(srs.json, 'dump', failing_dump)
        with pytest.raises(RuntimeError):
            srs.export_scan_result(str(target), [], [], [])
        assert target.read_bytes() == b'OLD_GEO_JSON'
        assert os.listdir(d) == ['geo.igtscan']

    def test_locales_end_with_newline_and_613_consistent_keys(self):
        packs = []
        for lang in LANGS:
            raw = open(os.path.join(ROOT, 'locales', lang + '.json'), 'rb').read()
            assert raw.endswith(b'\n'), f'{lang}.json 末尾应保留换行符'
            packs.append(json.loads(raw.decode('utf-8')))
        assert all(packs) and all(set(p) == set(packs[0]) for p in packs)
        for p in packs:
            assert IMPORT_CLOSE_KEY in p and p[IMPORT_CLOSE_KEY].strip()
        for lang, p in zip(LANGS, packs):
            assert p[IMPORT_CLOSE_KEY].strip()

    def test_date_export_passes_initialdir_to_save_dialog(
            self, tmp_path, monkeypatch):
        import ui.native_dialog as nd
        tab = _make_date_tab(tmp_path)
        tab.files_to_process = [{'path': '/x/a.jpg', 'filename': 'a.jpg'}]
        tab._last_scan_folder = '/my/source/folder'
        seen = {}

        def fake_save(**kw):
            seen.update(kw)
            return ''  # 取消保存

        monkeypatch.setattr(nd, 'asksavefilename', fake_save)
        tab.export_results()
        assert seen.get('initialdir') == '/my/source/folder'
