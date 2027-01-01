"""第六十五轮审核确认问题回归测试（R65-1、R65-2 及附带微项）

覆盖：
- R65-1：传给 ExifTool 的以 ``-`` 开头的相对路径会被当作标签/选项：
  - ``_execute_exiftool``、``_run_exiftool_json``、``_run_exiftool_sidecar`` 的
    文件参数必须做安全消歧（归一化为不以 ``-`` 开头的绝对路径），普通路径保持不变，
    且不得在 stay_open 参数中使用裸 ``--``（实测会卡死超时）；
  - ``_validate_exiftool_result`` 必须把 ``Invalid TAG name``/``No file specified``
    stderr 与 stdout/stderr 中的 ``weren't updated due to errors`` 判为失败，
    不得把「未写入任何文件」误报为成功；
  - 幻灯片内嵌预览提取（``_decode_via_exiftool_preview``）同样对路径消歧；
  - 附真实 ExifTool stay_open 池端到端验证：相对 ``-`` 文件名写入必须真实落盘。
- R65-2：``geo_tab.start_scan_import`` 拿锁后的全部前置赋值必须在回滚 ``try`` 内，
  任何 UI 赋值异常都必须复位标志并释放全局互斥锁（即使复位 UI 自身也抛异常）。
- 附带微项：跨标签路由在目标启动异常或返回 False 导致未启动时，标签页选择应恢复回
  源标签页，避免出现「人已站在目标页却又弹『请在目标页导入』」的错位提示。
"""

import io
import json
import os
import threading
from types import SimpleNamespace

import pytest

import ui.date_tab as dt
import ui.geo_tab as gt
import ui.slideshow as sw
import utils.exif_utils as eu


class _Var:
    def __init__(self, v=''):
        self.v = v
        self.set_calls = []

    def get(self):
        return self.v

    def set(self, v):
        self.v = v
        self.set_calls.append(v)


class _FailingVar(_Var):
    def __init__(self, v='', label=''):
        super().__init__(v)
        self.label = label

    def set(self, v):
        raise RuntimeError(f'TclError on {self.label}')


class _Widget:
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
    """统一 mock 消息框，严禁真实模态框阻塞测试"""
    rec = {'info': [], 'warning': [], 'error': []}
    mb = SimpleNamespace(
        showinfo=lambda *a, **k: rec['info'].append((a, k)),
        showwarning=lambda *a, **k: rec['warning'].append((a, k)),
        showerror=lambda *a, **k: rec['error'].append((a, k)),
        askyesno=lambda *a, **k: False,
    )
    monkeypatch.setattr(dt, 'messagebox', mb)
    monkeypatch.setattr(gt, 'messagebox', mb)
    return rec


class _DummyThread:
    instances = []

    def __init__(self, target=None, args=(), daemon=None):
        self.target, self.args, self.daemon = target, args, daemon
        self.started = False
        _DummyThread.instances.append(self)

    def start(self):
        self.started = True

    def is_alive(self):
        return self.started


def _make_real_lock_app():
    """非重入 Lock 的真实互斥语义替身（与 MainWindow 一致）"""
    lock = threading.Lock()
    app = SimpleNamespace(
        lock=lock, is_processing=False, current_thread=None,
        _closing=False, a=[], b=[], gps_data=[],
    )

    def acquire():
        with lock:
            if app.is_processing:
                return False
            app.is_processing = True
            return True

    def release():
        with lock:
            app.is_processing = False

    app.acquire_processing = acquire
    app.release_processing = release
    app.register_thread = lambda t: None
    app.post_to_ui = lambda fn: fn()
    app.root = 'root'
    return app


def _make_geo_import_tab(app):
    g = gt.GeoTab.__new__(gt.GeoTab)
    g.app = app
    g.frame = 'geo-frame'
    g._geo_process_active = False
    g._importing = False
    g._exporting = False
    g._stop_event = threading.Event()
    g.extract_btn = _Widget()
    g.process_btn = _Widget()
    g._btn_show = _Widget()
    g._btn_export = _Widget()
    g._raw_write_combo = _Widget()
    g.geo_selected_directory = _Var('ORIG_GEO')
    g.status_var = _Var('')
    g.progress_var = _Var(0)
    g.result_text = _Widget()
    g.is_thread_running = lambda: False
    return g


# ---------------------------------------------------------------------------
# R65-1：ExifTool 文件参数消歧与输出校验纵深防御
# ---------------------------------------------------------------------------

class TestR65ExifToolPathSafety:
    def test_execute_exiftool_normalizes_dash_relative_path(self, monkeypatch):
        captured = []

        class FakePool:
            def run(self, args, timeout=60):
                captured.append(list(args))
                return ('    1 image files updated\n', '')

        monkeypatch.setattr(eu, '_get_pool', lambda p: FakePool())
        monkeypatch.setattr(eu, '_arm_pool_idle_close', lambda: None)

        rel = '-photos/sub/IMG_01.png'
        eu._execute_exiftool('/fake/exiftool', ['-Make=X'], rel)
        cmd = captured[0]
        assert '--' not in cmd, 'stay_open 参数中不得添加裸 --（会导致超时杀进程）'
        assert cmd[-1] == os.path.abspath(rel)
        assert not cmd[-1].startswith('-')

    def test_execute_exiftool_keeps_non_dash_paths_unchanged(self, monkeypatch):
        captured = []

        class FakePool:
            def run(self, args, timeout=60):
                captured.append(list(args))
                return ('    1 image files updated\n', '')

        monkeypatch.setattr(eu, '_get_pool', lambda p: FakePool())
        monkeypatch.setattr(eu, '_arm_pool_idle_close', lambda: None)

        eu._execute_exiftool('/fake/exiftool', ['-Make=X'], 'normal.png')
        eu._execute_exiftool('/fake/exiftool', ['-Make=X'], '/abs/normal.png')
        assert captured[0][-1] == 'normal.png'
        assert captured[1][-1] == '/abs/normal.png'
        assert all('--' not in c for c in captured)

    @pytest.mark.parametrize('stderr', [
        'Invalid TAG name: "dashphoto.jpg"\nNo file specified',
        'No file specified',
        '  Invalid TAG name: "foo"  \n',
    ])
    @pytest.mark.parametrize('strict', [True, False])
    def test_validate_rejects_option_confusion_stderr(self, stderr, strict):
        with pytest.raises(Exception):
            eu._validate_exiftool_result('', stderr, strict, '-dashphoto.jpg',
                                         '/fake/exiftool', ['-Make=X'])

    def test_validate_rejects_errors_summary_even_without_stderr(self):
        out = "    0 image files updated\n    1 files weren't updated due to errors\n"
        with pytest.raises(Exception):
            eu._validate_exiftool_result(out, '', True, '/tmp/a.png',
                                         '/fake/exiftool', ['-Make=X'])

    def test_validate_still_accepts_legitimate_success_outputs(self):
        # 普通写入更新 1 个文件
        eu._validate_exiftool_result('    1 image files updated\n', '', True,
                                     '/tmp/a.png', '/fake/exiftool', ['-Make=X'])
        # sidecar -o 新建输出为 created 而非 updated，同样不得误伤
        eu._validate_exiftool_result('    1 image files created\n', '', True,
                                     '/tmp/a.xmp', '/fake/exiftool', [])

    def test_pool_write_with_option_error_is_not_false_success(self):
        """模拟真实池收到 Invalid TAG name/No file specified：校验必须抛错"""
        class FakePool:
            def run(self, args, timeout=60):
                return ('', 'Invalid TAG name: "dashphoto.jpg"\nNo file specified')

        # 直接走 _validate_exiftool_result 模拟 _execute_exiftool 的池校验阶段
        pool = FakePool()
        out, err = pool.run(['-overwrite_original', '-P', '-Make=X', '-dashphoto.jpg'])
        with pytest.raises(Exception):
            eu._validate_exiftool_result(out, err, True, '-dashphoto.jpg',
                                         '/fake/exiftool', ['-Make=X'])

    def test_run_exiftool_json_does_not_drop_dash_target(self, monkeypatch, tmp_path):
        captured = []

        class FakePool:
            def run(self, args, timeout=30):
                captured.append(list(args))
                # 模拟 ExifTool 行为：不以 - 开头的参数才作为文件被读取
                files = [t for t in args[3:] if not t.startswith('-')]
                return (json.dumps([{'SourceFile': t} for t in files]), '')

        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_get_pool', lambda p: FakePool())
        monkeypatch.setattr(eu, '_arm_pool_idle_close', lambda: None)

        dash_rel = '-dashphoto.png'
        res = eu._run_exiftool_json([dash_rel, 'normal.png'])
        assert captured, '应优先走常驻池路径'
        cmd = captured[0]
        assert '--' not in cmd
        assert all(not t.startswith('-') for t in cmd[3:])
        assert res is not None and len(res) == 2, \
            '以 - 开头的相对文件不得在批量 JSON 读取中被静默丢弃'

    def test_sidecar_new_file_dash_output_path_normalized(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        captured = []

        class FakePool:
            def run(self, args, timeout=60):
                captured.append(list(args))
                return ('    1 image files created\n', '')

        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_get_pool', lambda p: FakePool())
        monkeypatch.setattr(eu, '_arm_pool_idle_close', lambda: None)
        monkeypatch.setattr(eu, '_sidecar_exists_nonempty', lambda p: True)

        eu._run_exiftool_sidecar(['-XMP:GPSLatitude=1'], 'src.dng', '-dash.nef.xmp')
        cmd = captured[0]
        assert '--' not in cmd
        o_idx = cmd.index('-o')
        assert cmd[o_idx + 1] == os.path.abspath('-dash.nef.xmp')
        assert not cmd[o_idx + 1].startswith('-')

    def test_slideshow_preview_normalizes_dash_path(self, monkeypatch):
        buf = io.BytesIO()
        # 生成最小合法 JPEG 字节供 Image.open 读取尺寸
        from PIL import Image
        Image.new('RGB', (8, 8)).save(buf, format='JPEG')
        jpeg_bytes = buf.getvalue()
        cmds = []

        def fake_run(cmd, **kw):
            cmds.append(list(cmd))
            return SimpleNamespace(returncode=0, stdout=jpeg_bytes, stderr=b'')

        monkeypatch.setattr(sw, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(sw, 'exiftool_command', lambda tool, a: [tool] + list(a))
        monkeypatch.setattr(sw.subprocess, 'run', fake_run)
        monkeypatch.setattr(sw, '_open_image_bytes', lambda data, w, h: 'IMG')

        ret = sw._decode_via_exiftool_preview('-dash.nef', 100, 100)
        assert ret == 'IMG'
        assert cmds and all('--' not in c for c in cmds)
        for c in cmds:
            path_arg = c[c.index('-b') + 2]
            assert path_arg == os.path.abspath('-dash.nef')
            assert not path_arg.startswith('-')

    def test_real_exiftool_stay_open_writes_dash_relative_file(self, tmp_path, monkeypatch):
        """真实 ExifTool 常驻池端到端：相对 '-name' 路径写入必须真实落盘"""
        from PIL import Image
        avail, tool = eu.get_exiftool_cached()
        if not avail:
            pytest.skip('当前环境 ExifTool 不可用')

        monkeypatch.chdir(tmp_path)
        dash_name = '-r65_real_photo.jpg'
        Image.new('RGB', (16, 16), (120, 50, 20)).save(dash_name, 'JPEG')
        eu.close_exiftool_pool()
        try:
            # 先写入基准 Make
            out1, err1 = eu._execute_exiftool(tool, ['-Make=R65_BASE'], dash_name)
            eu._validate_exiftool_result(out1, err1, True, dash_name, tool, ['-Make=R65_BASE'])
            # 再以同样的相对 '-' 路径写入新值（修复前这里假成功，Make 停在 R65_BASE）
            out2, err2 = eu._execute_exiftool(
                tool, ['-Make=R65_CONFIRMED'], dash_name)
            eu._validate_exiftool_result(out2, err2, True, dash_name, tool,
                                         ['-Make=R65_CONFIRMED'])

            # 独立读取确认磁盘真实值
            r = __import__('subprocess').run(
                eu.exiftool_command(tool, ['-s3', '-Make', os.path.abspath(dash_name)]),
                capture_output=True, text=True, timeout=20)
            assert r.stdout.strip() == 'R65_CONFIRMED'
        finally:
            eu.close_exiftool_pool()


# ---------------------------------------------------------------------------
# R65-2：地理页导入启动异常全局锁回滚完整覆盖
# ---------------------------------------------------------------------------

class TestR65GeoImportLockRollback:
    @pytest.mark.parametrize('field', ['progress_var', 'status_var', 'geo_selected_directory'])
    def test_pre_try_ui_set_exception_releases_global_lock(
            self, field, tmp_path, monkeypatch):
        fp = tmp_path / 'geo.igtscan'
        fp.write_text('{}', encoding='utf-8')
        app = _make_real_lock_app()
        g = _make_geo_import_tab(app)
        setattr(g, field, _FailingVar('x', label=field))
        monkeypatch.setattr(gt.threading, 'Thread', _DummyThread)

        with pytest.raises(RuntimeError):
            gt.GeoTab.start_scan_import(g, str(fp))

        assert app.is_processing is False, f'{field}.set 异常后全局锁必须已释放'
        assert g._importing is False
        assert g._geo_process_active is False
        # 验证锁确实可再次获取（非重入 Lock 未卡死）：紧接第二次导入能成功启动
        setattr(g, field, _Var('ok'))
        _DummyThread.instances = []
        ret2 = gt.GeoTab.start_scan_import(g, str(fp))
        assert ret2 is True and _DummyThread.instances[0].started is True

    def test_rollback_still_releases_lock_if_ui_reset_raises(self, tmp_path):
        fp = tmp_path / 'geo.igtscan'
        fp.write_text('{}', encoding='utf-8')
        app = _make_real_lock_app()
        g = _make_geo_import_tab(app)
        g.progress_var = _FailingVar('0', label='progress_var')

        def broken_update_ui_state(*a, **k):
            raise RuntimeError('button widget already destroyed')

        g.update_ui_state = broken_update_ui_state

        with pytest.raises(RuntimeError):
            gt.GeoTab.start_scan_import(g, str(fp))

        assert app.is_processing is False, \
            '即使回滚时复位按钮也失败，release_processing 仍必须执行'
        assert g._importing is False


# ---------------------------------------------------------------------------
# 附带微项：跨页路由启动失败/异常时不留在目标标签页却报「请在目标页导入」
# ---------------------------------------------------------------------------

@pytest.fixture
def route_files(tmp_path):
    geo_p = tmp_path / 'geo_r65.igtscan'
    date_p = tmp_path / 'date_r65.igtscan'
    date_p.write_text(json.dumps({
        'format': 'imagegeotagger-date-scan-result', 'version': 1, 'files': [],
    }), encoding='utf-8')
    # 用 detect_scan_result_kind 能识别的头部 format 直接构造最小合法文件
    geo_p.write_text(json.dumps({
        'format': 'imagegeotagger-scan-result', 'version': 1,
        'files_with_location': [],
        'files_without_location': [{'path': str(tmp_path / 'x.jpg')}],
    }), encoding='utf-8')
    # date_p 的 files 不能为空才不会被 loader 拒绝（本组测试 mock 目标 start_scan_import，
    # 仅要求头部 format 可被探测即可）
    return str(geo_p), str(date_p)


class TestR65RouteNoConfusingFallbackAfterSwitch:
    def test_date_to_geo_target_start_raises_returns_to_source_tab(
            self, route_files, _mock_msgbox):
        geo_file, _ = route_files
        sels = []
        nb = SimpleNamespace(select=lambda f: sels.append(f))

        def failing_start(fp):
            raise RuntimeError('target widget destroyed during setup')

        gtab = SimpleNamespace(
            frame='geo-frame', geo_selected_directory=_Var('G'),
            start_scan_import=failing_start)
        app = _make_real_lock_app()
        app.notebook = nb
        app.geo_tab = gtab
        app.date_tab = None

        dtab = dt.DateTab.__new__(dt.DateTab)
        dtab.app = app
        dtab.frame = 'date-frame'
        dtab._scanning = False
        dtab._processing = False
        dtab._importing = False
        dtab.selected_directory = _Var('D')
        dtab.status_var = _Var('')

        ret = dt.DateTab.start_scan_import(dtab, geo_file)

        assert ret is False
        assert sels, '路由应尝试过切换标签页'
        assert sels[-1] == 'date-frame', \
            f'目标未成功启动时应恢复源标签页选择，实际 select 序列: {sels}'
        assert dtab.selected_directory.get() == 'D'
        assert gtab.geo_selected_directory.get() == 'G'
        assert len(_mock_msgbox['info']) == 1

    def test_geo_to_date_target_start_returns_false_restores_source_tab(
            self, route_files, _mock_msgbox):
        _, date_file = route_files
        sels = []
        nb = SimpleNamespace(select=lambda f: sels.append(f))

        dtab = SimpleNamespace(
            frame='date-frame', selected_directory=_Var('D_OLD'),
            start_scan_import=lambda fp: False)
        app = _make_real_lock_app()
        app.notebook = nb
        app.date_tab = dtab
        app.geo_tab = None

        gtab = _make_geo_import_tab(app)
        gtab.geo_selected_directory = _Var('G_OLD')

        ret = gt.GeoTab.start_scan_import(gtab, date_file)

        assert ret is False
        assert sels and sels[-1] == 'geo-frame', \
            f'目标返回 False 未启动时不应停留在目标页，实际 select 序列: {sels}'
        assert dtab.selected_directory.get() == 'D_OLD'
        assert gtab.geo_selected_directory.get() == 'G_OLD'
