"""第六十八轮全面审核确认问题的回归测试（R68-1～R68-7）

- R68-1：ExifTool 常驻池 -stay_open stdin 行经 FilterArgfileLine 过滤导致 `#`/
  前导空白/空参数被丢弃或改写（真实 ExifTool 验证 + 参数行兜底回退）
- R68-2：geo_tab.update_ui_state 在释放全局锁前 .config() 抛 TclError 导致锁永久卡死
- R68-3：.igtscan 原 source_folder 不存在时自动重定位路径 / 旧路径残留明确告警
- R68-4：Linux 回收站 gio/trash-put 使用绝对路径防止 '-' 开头相对名被当选项
- R68-5：幻灯片外部解码子进程统一 stdin=DEVNULL，sips/ImageMagick 路径规范化
- R68-6：源码包脚本收录 '发版报告_' 且原子替换后权限为 0644
- R68-7：编辑对话框/结果窗口拿锁后预检与去重段异常释放全局锁（含线程启动失败）
"""

import io
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import queue
import zipfile
import tarfile
import importlib.util
from types import SimpleNamespace
import tkinter as tk

import piexif
import pytest
from PIL import Image

import utils.exif_utils as eu
import utils.recycle_bin as rb
import ui.slideshow as sw
import ui.dialogs as dlg_mod
import ui.results_window as rw_mod
import ui.geo_tab as gt
import ui.date_tab as dt
from ui.main_window import MainWindow
from services import scan_result_service as srs
from models.media_file import FileStatus


def _jpeg_bytes(color=(20, 40, 60)):
    buf = io.BytesIO()
    Image.new('RGB', (16, 16), color).save(buf, format='JPEG')
    return buf.getvalue()


def _make_jpeg_with_desc(path, desc):
    Image.new('RGB', (16, 16), (20, 40, 60)).save(str(path), format='JPEG')
    exif = piexif.dump({'0th': {piexif.ImageIFD.ImageDescription: desc.encode('ascii')}})
    piexif.insert(exif, str(path))


def _read_desc(tool, abs_path):
    cp = eu._invoke_exiftool_independent(
        tool, ['-j', '-n', '-ImageDescription', abs_path], 30)
    arr = json.loads(cp.stdout)
    if not arr:
        return None
    for k, v in arr[0].items():
        if k.endswith(':ImageDescription') or k == 'ImageDescription':
            return v
    return None


# ---------------------------------------------------------------------------
# R68-1 ExifTool 常驻池特殊参数行防护
# ---------------------------------------------------------------------------

class TestR68ExifToolPoolPathSafety:
    def test_path_arg_normalizes_hash_space_tab_and_dash_only(self):
        for name in ('#tag.jpg', ' tag.jpg', '\tfoo.jpg', '-dash.jpg'):
            out = eu._exiftool_path_arg(name)
            assert os.path.isabs(out)
            assert not out.startswith(('-', '#')) and not out[0].isspace()
        for keep in ('plain.jpg', '楼.jpg', os.path.join(os.sep, 'tmp', '#x.jpg'), ''):
            assert eu._exiftool_path_arg(keep) == keep
        # 空串不得转成当前工作目录
        assert eu._exiftool_path_arg('') == ''

    def test_stayopen_worker_rejects_special_lines_and_stays_alive(self):
        w = eu._StayOpenWorker.__new__(eu._StayOpenWorker)
        w.lock = threading.Lock()
        w.dead = False
        w.proc = SimpleNamespace(poll=lambda: None)
        calls = []
        w._run_command = lambda args, enc, timeout: calls.append(list(args)) or ('ok', '')

        for bad in ('', '#foo.jpg', ' foo.jpg', '\tfoo.jpg'):
            with pytest.raises(eu._PoolExecutionError):
                w.run(['-j', bad], timeout=5)
        assert calls == []
        assert w.dead is False, '参数不适合按行传输不应把健康的常驻 worker 标死'

        out, err = w.run(['-j', 'normal.jpg'], timeout=5)
        assert (out, err) == ('ok', '') and calls == [['-j', 'normal.jpg']]

    def test_exiftool_pool_propagates_pool_execution_error_directly(self):
        w = eu._StayOpenWorker.__new__(eu._StayOpenWorker)
        w.lock = threading.Lock()
        w.dead = False
        pool = eu._ExifToolPool.__new__(eu._ExifToolPool)
        pool.size = 1
        pool.closed = False
        pool._sem = threading.BoundedSemaphore(1)
        pool._in_use_lock = threading.Lock()
        pool._in_use = 0
        pool._lock = threading.Lock()
        pool.workers = [w]
        pool._next = 0
        with pytest.raises(eu._PoolExecutionError):
            pool.run(['-ImageDescription', '#x'], timeout=5)
        assert pool._in_use == 0
        assert w.dead is False

    def test_run_exiftool_json_falls_back_when_pool_raises(self, monkeypatch):
        class _RejectPool:
            def run(self, args, timeout=60):
                raise eu._PoolExecutionError('参数不适合常驻进程按行传输')

        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_get_pool', lambda tool: _RejectPool())
        captured = []

        def _fake_ind(tool_path, args, timeout):
            captured.append(list(args))
            payload = [{'SourceFile': 'plain.jpg'}, {'SourceFile': 'plain2.jpg'}]
            return subprocess.CompletedProcess(
                args=args, returncode=0,
                stdout=json.dumps(payload).encode('utf-8'), stderr=b'')

        monkeypatch.setattr(eu, '_invoke_exiftool_independent', _fake_ind)
        res = eu._run_exiftool_json(['plain.jpg', 'plain2.jpg'])
        assert res is not None and len(res) == 2
        assert len(captured) == 1 and captured[0][-2:] == ['plain.jpg', 'plain2.jpg']

    def test_real_exiftool_pool_never_writes_wrong_file(self, monkeypatch, tmp_path):
        avail, tool = eu.get_exiftool_cached()
        if not avail:
            pytest.skip('ExifTool 不可用，跳过真实常驻池集成验证')

        normal_p = tmp_path / 'normal.jpg'
        space_p = tmp_path / ' normal.jpg'
        hash_p = tmp_path / '#tagged.jpg'
        plain_p = tmp_path / 'plain.jpg'
        _make_jpeg_with_desc(normal_p, 'VICTIM_NORMAL')
        _make_jpeg_with_desc(space_p, 'TARGET_SPACE')
        _make_jpeg_with_desc(hash_p, 'HASH_ORIG')
        _make_jpeg_with_desc(plain_p, 'PLAIN')

        monkeypatch.chdir(tmp_path)
        eu.close_exiftool_pool()
        try:
            # 1. 带前导空格的相对路径写入：必须写到 ' normal.jpg'，绝不改写 'normal.jpg'
            eu._run_exiftool(['-ImageDescription=SPACE_UPDATED'], ' normal.jpg')
            assert _read_desc(tool, str(space_p)) == 'SPACE_UPDATED'
            assert _read_desc(tool, str(normal_p)) == 'VICTIM_NORMAL'

            # 2. '#' 开头的相对路径写入：不能因被当注释丢弃而失败
            eu._run_exiftool(['-ImageDescription=HASH_UPDATED'], '#tagged.jpg')
            assert _read_desc(tool, str(hash_p)) == 'HASH_UPDATED'

            # 3. 多目标 JSON 读取：不能静默漏掉 '#' 开头目标
            res = eu._run_exiftool_json(['plain.jpg', '#tagged.jpg'])
            assert res is not None and len(res) == 2
            assert {os.path.basename(x.get('SourceFile', '')) for x in res} == {
                'plain.jpg', '#tagged.jpg'}

            # 4. 直接进入池的未规范化特殊行同样被拒绝回退（不触碰 stdin 过滤）
            pool = eu._get_pool(tool)
            if pool is not None:
                with pytest.raises(eu._PoolExecutionError):
                    pool.run(['-j', '-ImageDescription', ' normal.jpg'], timeout=20)
                with pytest.raises(eu._PoolExecutionError):
                    pool.run(['-j', '-ImageDescription', ''], timeout=20)
                # 拒绝特殊参数后常驻 worker 保持健康，普通命令仍可继续走池
                out, _ = pool.run(['-j', '-n', 'normal.jpg'], timeout=20)
                assert json.loads(out)[0].get('SourceFile')
        finally:
            eu.close_exiftool_pool()


# ---------------------------------------------------------------------------
# R68-2 geo_tab.update_ui_state 释放锁与控件解耦
# ---------------------------------------------------------------------------

class _Widget:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []

    def config(self, **kw):
        self.calls.append(kw)
        if self.fail:
            raise tk.TclError('invalid command name ".!widget"')


def _real_lock_app():
    mw = MainWindow.__new__(MainWindow)
    mw.lock = threading.RLock()
    mw.is_processing = False
    mw.current_thread = None
    mw._ui_queue = queue.Queue()
    mw.root = SimpleNamespace(after=lambda *a, **k: None)
    return mw


class TestR68GeoUpdateUiState:
    def test_tclerror_in_first_widget_still_releases_lock_and_updates_rest(self):
        app = _real_lock_app()
        assert MainWindow.acquire_processing(app) is True
        done_t = threading.Thread(target=lambda: None)
        done_t.start()
        done_t.join()
        app.current_thread = done_t

        rest = _Widget()
        geo = SimpleNamespace(
            app=app, _geo_process_active=True, _importing=True,
            extract_btn=_Widget(fail=True), process_btn=_Widget(),
            _btn_show=_Widget(), _btn_export=rest, _raw_write_combo=_Widget(),
            stop_processing=lambda: None, start_process_thread=lambda: None)
        app._ui_queue.put(
            lambda: gt.GeoTab.update_ui_state(geo, False, done_t))
        MainWindow._drain_ui_queue(app)

        assert app.is_processing is False
        assert app.current_thread is None
        assert geo._geo_process_active is False and geo._importing is False
        assert rest.calls and rest.calls[-1].get('state') == 'normal'
        assert MainWindow.acquire_processing(app) is True
        MainWindow.release_processing(app)

    def test_late_callback_for_old_thread_does_not_steal_current_lock(self):
        app = _real_lock_app()
        app.is_processing = True
        other_t = threading.Thread(target=lambda: None)
        other_t.start()
        app.current_thread = other_t
        geo = SimpleNamespace(
            app=app, _geo_process_active=True, _importing=True,
            extract_btn=_Widget(), process_btn=_Widget(),
            _btn_show=_Widget(), _btn_export=_Widget(), _raw_write_combo=_Widget(),
            stop_processing=lambda: None, start_process_thread=lambda: None)
        try:
            gt.GeoTab.update_ui_state(geo, False, threading.Thread())
            assert app.is_processing is True and app.current_thread is other_t
            assert geo.extract_btn.calls[-1].get('state') == 'disabled'
            assert geo.process_btn.calls[-1].get('state') == 'disabled'
        finally:
            other_t.join()


# ---------------------------------------------------------------------------
# R68-3 .igtscan 原目录不存在时的路径重定位与旧路径提示
# ---------------------------------------------------------------------------

class TestR68ScanResultRelocation:
    def _export_pair(self, folder, scan_path):
        p1 = folder / 'IMG_1.jpg'
        p2 = folder / 'IMG_2.jpg'
        _make_jpeg_with_desc(p1, 'ONE')
        _make_jpeg_with_desc(p2, 'TWO')
        from models.media_file import MediaFileInfo
        infos = [MediaFileInfo(str(p1), file_size=100), MediaFileInfo(str(p2), file_size=100)]
        srs.export_scan_result(str(scan_path), infos, [], [], source_folder=str(folder))
        return str(p1), str(p2)

    def test_relocate_after_folder_move(self, tmp_path):
        old_dir = tmp_path / '旅行原目录'
        old_dir.mkdir()
        scan_path = old_dir / 'scan.igtscan'
        self._export_pair(old_dir, scan_path)
        new_dir = tmp_path / '新位置' / '旅行新名'
        new_dir.parent.mkdir()
        shutil.move(str(old_dir), str(new_dir))
        assert not old_dir.exists()

        moved_scan = str(new_dir / 'scan.igtscan')
        old1 = str(old_dir / 'IMG_1.jpg')
        old2 = str(old_dir / 'IMG_2.jpg')
        new_paths, info = srs.relocate_scan_result_paths(
            [old1, old2], str(old_dir), moved_scan)
        assert info['rebased_count'] == 2 and info['stale_count'] == 0
        assert info['new_root'] == str(new_dir)
        assert new_paths == [str(new_dir / 'IMG_1.jpg'), str(new_dir / 'IMG_2.jpg')]
        assert all(os.path.isfile(p) for p in new_paths)
        assert srs.format_relocation_notice(info) != ''

    def test_relocate_when_scan_file_sits_next_to_moved_folder(self, tmp_path):
        old_dir = tmp_path / 'Album'
        old_dir.mkdir()
        scan_path = tmp_path / 'scan.igtscan'
        self._export_pair(old_dir, scan_path)
        new_parent = tmp_path / 'new_parent'
        new_parent.mkdir()
        new_dir = new_parent / 'Album'
        shutil.move(str(old_dir), str(new_dir))
        # .igtscan 与移动后的同名文件夹同级（如放在新父目录里）
        shutil.copy2(str(scan_path), str(new_parent / 'scan.igtscan'))

        old1 = str(old_dir / 'IMG_1.jpg')
        new_paths, info = srs.relocate_scan_result_paths(
            [old1], str(old_dir), str(new_parent / 'scan.igtscan'))
        assert info['rebased_count'] == 1
        assert new_paths == [str(new_dir / 'IMG_1.jpg')]

    def test_no_rebase_when_source_folder_still_exists(self, tmp_path):
        src_dir = tmp_path / 'src'
        src_dir.mkdir()
        scan_path = tmp_path / 'out' / 'scan.igtscan'
        scan_path.parent.mkdir()
        p1, p2 = self._export_pair(src_dir, scan_path)
        new_paths, info = srs.relocate_scan_result_paths(
            [p1, p2], str(src_dir), str(scan_path))
        assert new_paths == [p1, p2]
        assert info['rebased_count'] == 0 and info['stale_count'] == 0
        assert srs.format_relocation_notice(info) == ''

    def test_stale_warning_when_no_candidate_found(self, tmp_path):
        src_dir = tmp_path / 'missing_src'
        scan_dir = tmp_path / 'empty_dir'
        scan_dir.mkdir()
        scan_file = scan_dir / 'scan.igtscan'
        scan_file.write_text('{}', encoding='utf-8')
        old1 = str(src_dir / 'only_old.jpg')
        new_paths, info = srs.relocate_scan_result_paths(
            [old1], str(src_dir), str(scan_file))
        assert new_paths == [old1]
        assert info['rebased_count'] == 0 and info['stale_count'] == 1
        notice = srs.format_relocation_notice(info)
        assert notice.strip() == srs._(
            '注意：原扫描文件夹不存在，仍有 {0} 条记录沿用原路径，写入前请确认目录是否正确').format(1)

    def test_geo_import_wrapper_rebases_records(self, tmp_path):
        old_dir = tmp_path / 'geo_src'
        old_dir.mkdir()
        self._export_pair(old_dir, old_dir / 'g.igtscan')
        new_dir = tmp_path / 'geo_dst'
        shutil.move(str(old_dir), str(new_dir))
        moved_scan = str(new_dir / 'g.igtscan')

        # 构造轻量 GeoTab 走真实 _import_wrapper
        app = SimpleNamespace(
            lock=threading.RLock(), a=[], b=[], gps_data=[],
            initial_a_count=0, initial_b_count=0, processed_count=0,
            post_to_ui=lambda fn: fn())
        tab = gt.GeoTab.__new__(gt.GeoTab)
        tab.app = app
        tab.root_after = lambda fn: fn()
        tab.progress_var = SimpleNamespace(set=lambda v: None)
        tab.status_var = SimpleNamespace(set=lambda v: None)
        tab.result_text = SimpleNamespace(config=lambda **k: None, insert=lambda *a: None, see=lambda *a: None)
        tab.update_ui_state = lambda *a, **k: None
        tab._scan_source_folder = None
        tab.only_process_with_date = None
        tab._import_wrapper(moved_scan)

        paths = sorted(x.path for x in (app.a + app.b))
        assert paths == sorted([str(new_dir / 'IMG_1.jpg'), str(new_dir / 'IMG_2.jpg')])
        assert all(os.path.isfile(p) for p in paths)
        assert tab._scan_source_folder == str(new_dir)

    def test_date_import_thread_rebases_rows_and_dir_entries(self, tmp_path):
        old_dir = tmp_path / 'date_src'
        old_dir.mkdir()
        _make_jpeg_with_desc(old_dir / '20240101_120000.jpg', 'DATE_A')
        row_stub = [{
            'path': str(old_dir / '20240101_120000.jpg'),
            'filename': '20240101_120000.jpg',
            'original_date': '2024-01-01 12:00:00',
            'new_date': '2024-01-01 12:00:00',
            'file_size': 10, 'status': FileStatus.PENDING_RENAME,
        }]
        # 用日期页导出接口写真实日期 .igtscan 文件
        date_scan_path = old_dir / 'd.igtscan'
        srs.export_date_scan_result(str(date_scan_path), row_stub, source_folder=str(old_dir))
        new_dir = tmp_path / 'date_dst'
        shutil.move(str(old_dir), str(new_dir))
        moved_scan = str(new_dir / 'd.igtscan')

        captured = {}
        app = SimpleNamespace(
            _closing=False,
            post_to_ui=lambda fn: fn(),
            release_processing=lambda: None)
        tab = dt.DateTab.__new__(dt.DateTab)
        tab.app = app
        tab._finish_scan_import_ui = lambda: None
        tab._update_import_progress = lambda *a: None
        tab._apply_import_results = (
            lambda r, de, sf, sm, s: captured.update(
                rows=r, de=de, sf=sf, sm=sm, s=s))

        tab._import_scan_result_thread(
            moved_scan, 'rename_file', False, False)

        assert captured['rows'][0]['path'] == str(new_dir / '20240101_120000.jpg')
        assert str(new_dir) in captured['de']
        assert str(old_dir) not in captured['de']
        assert captured['sf'] == str(new_dir)
        assert isinstance(captured['s'], str)


# ---------------------------------------------------------------------------
# R68-4 Linux 回收站路径规范化
# ---------------------------------------------------------------------------

def test_r68_4_linux_trash_converts_dash_relative_to_abspath(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    fname = '-dash_file.jpg'
    with open(fname, 'wb') as f:
        f.write(b'x')
    seen_cmds = []

    def fake_run(cmd, **kw):
        seen_cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stderr='', stdout='')

    monkeypatch.setattr(rb.shutil, 'which',
                        lambda name: '/usr/bin/gio' if name == 'gio' else None)
    monkeypatch.setattr(rb.subprocess, 'run', fake_run)
    ok, failed = rb._linux_trash([fname])
    assert ok == 1 and failed == []
    assert seen_cmds[0] == ['gio', 'trash', os.path.join(str(tmp_path), fname)]
    assert not seen_cmds[0][-1].startswith('-')


# ---------------------------------------------------------------------------
# R68-5 幻灯片外部子进程 stdin 隔离与路径规范化
# ---------------------------------------------------------------------------

class TestR68SlideshowSubprocessSafety:
    def test_sips_uses_devnull_and_abspath(self, monkeypatch, tmp_path):
        out_jpg = _jpeg_bytes()

        def fake_run(cmd, **kw):
            assert kw.get('stdin') == subprocess.DEVNULL
            out_idx = cmd.index('--out') + 1
            with open(cmd[out_idx], 'wb') as fh:
                fh.write(out_jpg)
            return SimpleNamespace(returncode=0, stdout=b'', stderr=b'')

        monkeypatch.setattr(sw.platform, 'system', lambda: 'Darwin')
        monkeypatch.setattr(sw, '_SIPS_BIN', sys.executable)
        monkeypatch.setattr(sw.subprocess, 'run', fake_run)
        monkeypatch.chdir(tmp_path)
        dash_file = tmp_path / '-sample.heic'
        dash_file.write_bytes(b'not-real-but-stubbed')
        img = sw._decode_via_sips('-sample.heic', 100, 100)
        assert img is not None

    def test_imagemagick_ffmpeg_and_exiftool_preview_use_devnull(
            self, monkeypatch, tmp_path):
        jpg = _jpeg_bytes()
        calls = []

        def fake_run(cmd, **kw):
            calls.append((cmd, kw))
            assert kw.get('stdin') == subprocess.DEVNULL
            return SimpleNamespace(returncode=0, stdout=jpg, stderr=b'')

        monkeypatch.setattr(sw.shutil, 'which',
                            lambda name: '/usr/bin/' + name if name in ('magick', 'ffmpeg') else None)
        monkeypatch.setattr(sw.subprocess, 'run', fake_run)
        monkeypatch.chdir(tmp_path)

        im = sw._decode_via_imagemagick('-raw.nef', 100, 100)
        assert im is not None
        im2 = sw._decode_via_ffmpeg('-clip.mov', 100, 100)
        assert im2 is not None

        magick_cmd = calls[0][0]
        assert not magick_cmd[1].startswith('-'), 'ImageMagick 首参不得为未消歧的 - 开头路径'
        ffmpeg_cmd = calls[1][0]
        assert '-nostdin' in ffmpeg_cmd

        monkeypatch.setattr(sw, 'get_exiftool_cached', lambda: (True, '/usr/bin/exiftool'))
        im3 = sw._decode_via_exiftool_preview('raw_or_dash.nef', 100, 100)
        assert im3 is not None and len(calls) >= 3


# ---------------------------------------------------------------------------
# R68-6 源码包脚本前缀与权限
# ---------------------------------------------------------------------------

def test_r68_6_src_archive_includes_release_report_and_sets_0644(tmp_path):
    root = tmp_path / 'src_root'
    root.mkdir()
    (root / '__init__.py').write_text('__version__ = "9.9.9"\n', encoding='utf-8')
    (root / 'README.md').write_text('readme\n', encoding='utf-8')
    for d in ('ui', 'tests'):
        (root / d).mkdir()
        (root / d / 'sample.py').write_text('x = 1\n', encoding='utf-8')
    (root / '发版报告_test_v9.9.9.md').write_text('release report\n', encoding='utf-8')
    (root / '审核报告_test.md').write_text('audit\n', encoding='utf-8')

    script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          'scripts', 'build_src_archive.py')
    spec = importlib.util.spec_from_file_location('build_src_archive_r68', script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    out_dir = tmp_path / 'out'
    zpath, tpath = mod.build_src_archives(str(root), out_dir=str(out_dir))
    # 再次覆盖已存在的 0600 产物，验证权限被恢复为 0644
    os.chmod(zpath, 0o600)
    os.chmod(tpath, 0o600)
    zpath, tpath = mod.build_src_archives(str(root), out_dir=str(out_dir))

    with zipfile.ZipFile(zpath) as zf:
        assert 'ImageGeoTagger/发版报告_test_v9.9.9.md' in zf.namelist()
    with tarfile.open(tpath, 'r:gz') as tf:
        assert 'ImageGeoTagger/发版报告_test_v9.9.9.md' in tf.getnames()
    if os.name != 'nt':
        assert stat.S_IMODE(os.stat(zpath).st_mode) == 0o644
        assert stat.S_IMODE(os.stat(tpath).st_mode) == 0o644


# ---------------------------------------------------------------------------
# R68-7 编辑对话框与结果窗口拿锁后残余窗口保护
# ---------------------------------------------------------------------------

class _FakeLockApp:
    def __init__(self):
        self.lock = threading.RLock()
        self.is_processing = False

    def acquire_processing(self):
        with self.lock:
            if self.is_processing:
                return False
            self.is_processing = True
            return True

    def release_processing(self):
        with self.lock:
            self.is_processing = False


class TestR68LockReleaseGaps:
    def test_gps_save_warning_tclerror_releases_lock(self, monkeypatch):
        obj = dlg_mod.EditCoordinatesDialog.__new__(dlg_mod.EditCoordinatesDialog)
        obj.app = _FakeLockApp()
        obj._processing_acquired = False
        obj.window = SimpleNamespace()
        obj.file_info = SimpleNamespace(path='/tmp/fake_r68.jpg')
        monkeypatch.setattr(dlg_mod, 'has_pending_restore', lambda p: True)
        def _boom(*a, **k):
            raise tk.TclError('window destroyed')
        monkeypatch.setattr(dlg_mod.messagebox, 'showwarning', _boom)

        obj._save()
        assert obj.app.is_processing is False and obj._processing_acquired is False

    def test_date_save_warning_tclerror_releases_lock(self, monkeypatch):
        obj = dlg_mod.EditShootingDateDialog.__new__(dlg_mod.EditShootingDateDialog)
        obj.app = _FakeLockApp()
        obj._processing_acquired = False
        obj.window = SimpleNamespace()
        obj.file_path = '/tmp/fake_r68_date.jpg'
        monkeypatch.setattr(dlg_mod, 'has_pending_restore', lambda p: True)
        def _boom(*a, **k):
            raise tk.TclError('window destroyed')
        monkeypatch.setattr(dlg_mod.messagebox, 'showwarning', _boom)

        obj._save()
        assert obj.app.is_processing is False and obj._processing_acquired is False

    def test_clear_gps_second_check_exception_releases_lock(self, monkeypatch):
        obj = dlg_mod.EditCoordinatesDialog.__new__(dlg_mod.EditCoordinatesDialog)
        obj.app = _FakeLockApp()
        obj._processing_acquired = False
        obj.window = SimpleNamespace()
        obj.file_info = SimpleNamespace(path='/tmp/fake_r68_clear.jpg', filename='fake_r68_clear.jpg')
        calls = {'n': 0}

        def _pending(p):
            calls['n'] += 1
            if calls['n'] == 1:
                return False
            raise RuntimeError('ledger read error')

        monkeypatch.setattr(dlg_mod, 'has_pending_restore', _pending)
        monkeypatch.setattr(dlg_mod.messagebox, 'askyesno', lambda *a, **k: True)
        obj._clear_gps()
        assert obj.app.is_processing is False and obj._processing_acquired is False

    def test_async_apply_thread_start_failure_releases_lock(self, monkeypatch):
        obj = dlg_mod.EditCoordinatesDialog.__new__(dlg_mod.EditCoordinatesDialog)
        obj.app = _FakeLockApp()
        obj._processing_acquired = True
        obj.app.is_processing = True

        class _BadThread:
            def __init__(self, *a, **k):
                pass

            def start(self):
                raise RuntimeError("can't start new thread")

        monkeypatch.setattr(dlg_mod.threading, 'Thread', _BadThread)
        obj.app.register_thread = lambda t: None
        with pytest.raises(RuntimeError):
            obj._async_apply_to_file(lambda: None, lambda: None)
        assert obj.app.is_processing is False and obj._processing_acquired is False

    def test_results_window_dedup_error_releases_lock(self, monkeypatch):
        obj = rw_mod.ResultsWindow.__new__(rw_mod.ResultsWindow)
        obj.app = _FakeLockApp()
        obj.window = SimpleNamespace()

        class _FlakyItem:
            # _delete_items 先用 list(selected_items) 物化，再于前两次循环中
            # getattr(path) 各访问一次；第三次（去重循环内）访问触发异常
            def __init__(self):
                self.n = 0

            @property
            def path(self):
                self.n += 1
                if self.n >= 3:
                    raise RuntimeError('path descriptor error')
                return '/tmp/rw_a.jpg'

        item = _FlakyItem()
        monkeypatch.setattr(rw_mod, 'is_protected_backup_path', lambda p: False)
        monkeypatch.setattr(rw_mod, 'has_pending_restore', lambda p: False)
        monkeypatch.setattr(rw_mod.messagebox, 'askyesno', lambda *a, **k: True)
        with pytest.raises(RuntimeError):
            obj._delete_items(None, [item], None)
        assert obj.app.is_processing is False
