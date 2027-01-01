"""第六十一轮全面审核确认问题修复回归测试（2027-01-01）

覆盖确认修复的条目：
- P1-1 ExifTool 常驻池 stderr 排空竞态（-echo4 stderr 结束标记精确同步）
- P2-1 日期页重命名自动编号后「新文件名」显示与实际落盘名一致
- P2-2 build_macos_pkg.sh 校验 Python 源码/locales 新鲜度
- P2-3 源码本地化 bundle 缓存随 Python 版本失效 + execve 透传解释器参数
- P3-1 扫描结果导入失败状态栏提示与元数据往返一致性
- P3-2 保存框 swizzle 范围收窄、防二次弹窗、回退默认文件名与 type_var 释放
- P3-4 日期页导出 CSV 的 status 列公式注入防护
- P3-5 Windows 回收站 CoInitialize(S_FALSE) 配对 CoUninitialize
- P3-6 __main__.py 仅在直接执行时调用 main()
"""

import ast
import collections
import csv
import os
import plistlib
import shutil
import subprocess
import sys
import threading
import time
import types
from datetime import datetime

import pytest

import utils.exif_utils as eu
import ui.native_dialog as nd
import ui.date_tab as dt_mod
import utils.recycle_bin as rb
from models.media_file import FileStatus, status_text


# ---------------------------------------------------------------------------
# P1-1：ExifTool 常驻池 stderr 排空竞态
# ---------------------------------------------------------------------------

class _SlowStderrFakeProc:
    """模拟真实 ExifTool：stdin 收到命令后，后台 Perl 先执行完，
    稍延迟（模拟管道/调度滞后 40ms，远超旧代码 5ms）才把 Warning 与 stderr
    标记依次写进 stderr 管道，stdout 很快返回 {ready}。"""

    def __init__(self, delay=0.04):
        self._stdin = self._In(self)
        self.stdin = self._stdin
        self._out_q = []
        self._out_cond = threading.Condition()
        self._err_q = []
        self._err_cond = threading.Condition()
        self.delay = delay
        self.closed = False
        self.written_text = ''

    class _In:
        def __init__(self, p):
            self.p = p

        def write(self, data):
            text = data.decode('utf-8')
            self.p.written_text += text
            lines = text.splitlines()
            marker = None
            if '-echo4' in lines:
                idx = lines.index('-echo4')
                if idx + 1 < len(lines):
                    marker = lines[idx + 1]
            delay = self.p.delay

            def produce():
                # stdout 很快给 {ready}，stderr 延迟到达（按行入队模拟 readline）
                with self.p._out_cond:
                    self.p._out_q.append(b'1\n')
                    self.p._out_q.append(b'{ready}\n')
                    self.p._out_cond.notify_all()
                if delay:
                    time.sleep(delay)
                with self.p._err_cond:
                    self.p._err_q.append(b'Warning: simulated late warning\n')
                    if marker is not None:
                        self.p._err_q.append((marker + '\n').encode('utf-8'))
                    self.p._err_cond.notify_all()

            threading.Thread(target=produce, daemon=True).start()
            return len(data)

        def flush(self):
            pass

        def close(self):
            self.p.closed = True

    class _Reader:
        def __init__(self, q, cond):
            self.q = q
            self.cond = cond
            self.closed = False

        def readline(self):
            with self.cond:
                deadline = time.monotonic() + 3.0
                while not self.q:
                    remain = deadline - time.monotonic()
                    if remain <= 0:
                        return b''
                    self.cond.wait(remain)
                return self.q.pop(0)

        def close(self):
            self.closed = True

    @property
    def stdout(self):
        return self._Reader(self._out_q, self._out_cond)

    @property
    def stderr(self):
        return self._Reader(self._err_q, self._err_cond)

    def kill(self):
        self.closed = True

    def wait(self, timeout=None):
        return 0

    def poll(self):
        return None


class TestStayOpenStderrSync:
    def test_delayed_stderr_warning_not_lost_and_marker_stripped(self):
        w = eu._StayOpenWorker.__new__(eu._StayOpenWorker)
        w.tool_path = 'exiftool'
        w.code_page = 65001
        w.lock = threading.Lock()
        w.dead = False
        w._timeout_hit = False
        w._stderr_lines = collections.deque()
        # 与真实 worker 一致：RLock + Condition，_run_command 才会启用 -echo4
        # 结束标记并基于 Condition 精确等待（2 秒兜底）；若缺 Condition 会退化到
        # 50ms 静默兜底窗口，与假进程 0.04s 延迟在较慢的 CI runner 上存在竞态。
        w._stderr_lock = threading.RLock()
        w._stderr_cond = threading.Condition(w._stderr_lock)
        w._stderr_trimmed = 0
        w._stderr_eof = False
        w._echo_seq = 0
        proc = _SlowStderrFakeProc(delay=0.04)
        w.proc = proc
        w._stderr_thread = threading.Thread(target=w._read_stderr, daemon=True)
        w._stderr_thread.start()
        try:
            out, err = w._run_command(['-ver'], 'utf-8', 5)
            assert '1\n' in out
            assert 'Warning: simulated late warning' in err
            # -echo4 标记行本身不得泄漏进业务 stderr（否则 strict=True 误判）
            assert 'igt_ready' not in err
            assert 'Warning' not in (err.split('\n')[1] if '\n' in err else '')
            # 再执行一次，确保上一条的标记/迟到输出不会污染下一条
            out2, err2 = w._run_command(['-ver'], 'utf-8', 5)
            assert err2.count('Warning') == 1
        finally:
            w.dead = True
            w._kill()

    def test_legacy_mock_without_stderr_thread_unchanged(self):
        w = eu._StayOpenWorker.__new__(eu._StayOpenWorker)
        w.tool_path = 'exiftool'
        w.code_page = 65001
        w.lock = threading.Lock()
        w.dead = False
        w._timeout_hit = False
        w._stderr_lines = collections.deque()
        w._stderr_lock = threading.Lock()
        w._stderr_trimmed = 0

        class _P:
            def __init__(self):
                self.stdin = types.SimpleNamespace(write=lambda b: None, flush=lambda: None, close=lambda: None)
                self._lines = [b'ok\n', b'{ready}\n']
                self.stdout = types.SimpleNamespace(readline=lambda: self._lines.pop(0) if self._lines else b'', close=lambda: None)
                self.stderr = types.SimpleNamespace(close=lambda: None)

            def kill(self):
                pass

            def wait(self, timeout=None):
                pass

        proc = _P()
        w.proc = proc
        out, err = w._run_command(['-ver'], 'utf-8', 5)
        assert out == 'ok\n' and err == ''


# ---------------------------------------------------------------------------
# P2-1：日期页重命名显示一致性
# ---------------------------------------------------------------------------

class TestRenameDisplayAfterProcess:
    def test_numbered_rename_display_matches_actual_filename(self, tmp_path):
        src = tmp_path / 'src.jpg'
        src.write_bytes(b'abc')
        (tmp_path / '2023-05-06_07-08-09.jpg').write_bytes(b'OTHER')
        tab = object.__new__(dt_mod.DateTab)
        tab._gen_new_name = lambda *a, **k: '2023-05-06_07-08-09.jpg'
        tab.rename_prefix = types.SimpleNamespace(get=lambda: '')
        tab.rename_suffix = types.SimpleNamespace(get=lambda: '')
        fi = {'path': str(src), 'filename': 'src.jpg', 'original_date': '2023-05-06 07:08:09'}
        res = tab._process_single_file_rename(fi, False, '', '')
        assert res['status'] == FileStatus.RENAMED
        assert res['filename'].endswith('_001.jpg')
        assert res['_new_filename_display'] == res['filename']

    def test_compute_new_filename_display_for_renamed_status(self, tmp_path):
        new_path = tmp_path / '2023-05-06_07-08-09_001.jpg'
        new_path.write_text('x')
        tab = object.__new__(dt_mod.DateTab)
        tab.rename_prefix = types.SimpleNamespace(get=lambda: '')
        tab.rename_suffix = types.SimpleNamespace(get=lambda: '')
        tab._name_exists_cache = None
        fi = {
            'path': str(new_path), 'filename': new_path.name,
            'original_date': '2023-05-06 07:08:09', 'status': FileStatus.RENAMED,
        }
        disp = dt_mod.DateTab._compute_new_filename_display(tab, fi)
        assert disp == new_path.name
        # 无编号的普通改名也不能显示「与原文件名相同」
        new_path2 = tmp_path / '2023-05-06_07-08-10.jpg'
        fi2 = {
            'path': str(new_path2), 'filename': new_path2.name,
            'original_date': '2023-05-06 07:08:10', 'status': FileStatus.RENAMED,
        }
        assert dt_mod.DateTab._compute_new_filename_display(tab, fi2) == new_path2.name


# ---------------------------------------------------------------------------
# P2-2：build_macos_pkg.sh 源码新鲜度校验
# ---------------------------------------------------------------------------

@pytest.mark.skipif(sys.platform != 'darwin', reason='仅 macOS 可运行 PlistBuddy/pkg 脚本')
class TestPkgScriptSourceFreshness:
    def _setup_fake_root(self, tmp_path):
        root = tmp_path / 'repo'
        (root / 'scripts').mkdir(parents=True)
        shutil.copy2(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                  'scripts', 'build_macos_pkg.sh'),
                     root / 'scripts' / 'build_macos_pkg.sh')
        (root / '__init__.py').write_text('__version__ = "9.9.9"\n', encoding='utf-8')
        app_bin_dir = root / 'dist' / 'ImageGeoTagger.app' / 'Contents' / 'MacOS'
        app_bin_dir.mkdir(parents=True)
        app_bin = app_bin_dir / 'ImageGeoTagger'
        app_bin.write_bytes(b'#!/bin/sh\n')
        os.chmod(app_bin, 0o755)
        with open(root / 'dist' / 'ImageGeoTagger.app' / 'Contents' / 'Info.plist', 'wb') as f:
            plistlib.dump({'CFBundleShortVersionString': '9.9.9',
                           'LSMinimumSystemVersion': '11.0'}, f)
        (root / 'ui').mkdir()
        (root / 'ui' / 'foo.py').write_text('x = 1\n')
        (root / 'locales').mkdir()
        (root / 'locales' / 'zh.json').write_text('{}')

        bindir = tmp_path / 'bin'
        bindir.mkdir()
        stubs = {
            'codesign': '#!/bin/sh\nexit 0\n',
            'lipo': '#!/bin/sh\necho arm64\n',
            'pkgbuild': '#!/bin/sh\nfor last; do :; done\nmkdir -p "$(dirname "$last")"\ntouch "$last"\nexit 0\n',
            'productbuild': '#!/bin/sh\nfor last; do :; done\nmkdir -p "$(dirname "$last")"\ntouch "$last"\nexit 0\n',
        }
        for name, body in stubs.items():
            p = bindir / name
            p.write_text(body)
            os.chmod(p, 0o755)
        env = os.environ.copy()
        env['PATH'] = str(bindir) + os.pathsep + env.get('PATH', '')
        return root, app_bin, env

    def test_stale_ui_source_is_rejected_and_existing_pkg_not_overwritten(self, tmp_path):
        root, app_bin, env = self._setup_fake_root(tmp_path)
        base = 1700000000
        for rel in ('__init__.py', 'locales/zh.json'):
            os.utime(root / rel, (base, base))
        os.utime(app_bin, (base, base))
        # 仅 ui/foo.py 比 .app 新（模拟改代码后未重打包）
        ui_py = root / 'ui' / 'foo.py'
        os.utime(ui_py, (base + 500, base + 500))
        pkg = root / 'dist' / 'ImageGeoTagger_v9.9.9_macOS.pkg'
        pkg.write_bytes(b'OLD_PKG_SENTINEL')

        r = subprocess.run(['bash', str(root / 'scripts' / 'build_macos_pkg.sh')],
                           capture_output=True, text=True, env=env,
                           stdin=subprocess.DEVNULL)
        assert r.returncode != 0
        assert ('源码' in (r.stdout + r.stderr)) or ('源文件' in (r.stdout + r.stderr))
        assert pkg.read_bytes() == b'OLD_PKG_SENTINEL'

    def test_fresh_sources_pass_and_build_pkg(self, tmp_path):
        root, app_bin, env = self._setup_fake_root(tmp_path)
        base = 1700000000
        # 源文件 mtime 必须早于 app_bin（夹具默认以当前真实时间创建文件）
        for rel in ('__init__.py', 'ui/foo.py', 'locales/zh.json'):
            os.utime(root / rel, (base, base))
        os.utime(app_bin, (base + 1000, base + 1000))
        r = subprocess.run(['bash', str(root / 'scripts' / 'build_macos_pkg.sh')],
                           capture_output=True, text=True, env=env,
                           stdin=subprocess.DEVNULL)
        assert r.returncode == 0, (r.stdout + r.stderr)
        pkg = root / 'dist' / 'ImageGeoTagger_v9.9.9_macOS.pkg'
        assert pkg.exists()


# ---------------------------------------------------------------------------
# P2-3：源码本地化 bundle 缓存失效与解释器参数透传
# ---------------------------------------------------------------------------

def _fake_darwin_sys(argv, orig_argv=None):
    ns = types.SimpleNamespace(
        platform='darwin', modules={}, executable='/usr/bin/python3', argv=argv)
    if orig_argv is not None:
        ns.orig_argv = orig_argv
    return ns


class TestSourceBundleCacheAndFlags:
    def _setup(self, monkeypatch, tmp_path, fake_sys):
        import main
        from utils import app_paths
        src_app = tmp_path / 'src' / 'Python.app'
        macos = src_app / 'Contents' / 'MacOS'
        macos.mkdir(parents=True)
        pybin = macos / 'Python'
        pybin.write_text('#!/bin/sh\nv1\n')
        plist = src_app / 'Contents' / 'Info.plist'
        with open(plist, 'wb') as f:
            plistlib.dump({'CFBundleExecutable': 'Python',
                           'CFBundleIdentifier': 'org.python',
                           'CFBundleShortVersionString': '3.13.5'}, f)

        fake_sys.executable = str(pybin)
        monkeypatch.setattr(main, 'sys', fake_sys)
        monkeypatch.setattr(main, '_macos_source_app_bundle', lambda: str(src_app))
        monkeypatch.setattr(app_paths, 'app_data_dir', lambda: str(tmp_path / 'data'))
        monkeypatch.delenv(main._MACOS_SOURCE_BUNDLE_ENV, raising=False)
        sign_calls = []
        exec_calls = []

        def fake_run(cmd, **kw):
            sign_calls.append(list(cmd))
            return subprocess.CompletedProcess(cmd, 0, '', '')

        monkeypatch.setattr(subprocess, 'run', fake_run)
        monkeypatch.setattr(main.os, 'execve',
                            lambda path, argv, env: exec_calls.append((path, argv, env)))
        return main, src_app, sign_calls, exec_calls

    def test_execve_forwards_interpreter_flags(self, monkeypatch, tmp_path):
        fake_sys = _fake_darwin_sys(
            ['main.py', '--flag'],
            orig_argv=['/usr/bin/python3', '-u', '-W', 'ignore', 'main.py', '--flag'])
        main, src_app, sign_calls, exec_calls = self._setup(monkeypatch, tmp_path, fake_sys)
        main._ensure_macos_localized_source_bundle()
        assert len(exec_calls) == 1
        argv = exec_calls[0][1]
        assert '-u' in argv and '-W' in argv and 'ignore' in argv
        script_pos = [i for i, a in enumerate(argv) if a.endswith('main.py')][0]
        assert argv.index('-u') < script_pos
        assert argv[-1] == '--flag'

    def test_cache_rebuilt_when_source_python_version_changes(self, monkeypatch, tmp_path):
        fake_sys = _fake_darwin_sys(['main.py'], orig_argv=['python3', 'main.py'])
        main, src_app, sign_calls, exec_calls = self._setup(monkeypatch, tmp_path, fake_sys)
        main._ensure_macos_localized_source_bundle()
        assert len(sign_calls) == 1 and len(exec_calls) == 1

        # 模拟 Python 升级：源 Info.plist 版本与可执行文件改变（env guard 用 monkeypatch 清掉）
        plist = src_app / 'Contents' / 'Info.plist'
        with open(plist, 'rb') as f:
            info = plistlib.load(f)
        info['CFBundleShortVersionString'] = '3.14.0'
        with open(plist, 'wb') as f:
            plistlib.dump(info, f)
        (src_app / 'Contents' / 'MacOS' / 'Python').write_text('#!/bin/sh\nv2-upgraded\n')

        monkeypatch.delenv(main._MACOS_SOURCE_BUNDLE_ENV, raising=False)
        # 第二次调用（模拟新进程）：应重建副本而不是复用旧缓存
        main._ensure_macos_localized_source_bundle()
        assert len(sign_calls) == 2


# ---------------------------------------------------------------------------
# P3-1：扫描结果导入状态与元数据往返
# ---------------------------------------------------------------------------

class _Var:
    def __init__(self, v=None):
        self.v = v

    def get(self):
        return self.v

    def set(self, v):
        self.v = v


class _FakeText:
    def __init__(self):
        self.text = ''

    def config(self, **kw):
        pass

    def delete(self, *a):
        pass

    def insert(self, index, s):
        self.text += s

    def see(self, index):
        pass

    def get(self):
        return self.text


def _make_import_tab(tmp_path):
    from ui import geo_tab as gt_mod
    tab = gt_mod.GeoTab.__new__(gt_mod.GeoTab)
    app = types.SimpleNamespace(a=[], b=[], gps_data=[], lock=threading.RLock())
    tab.app = app
    tab.root_after = lambda fn: fn()
    tab.status_var = _Var(gt_mod._('正在导入扫描结果...'))
    tab.progress_var = _Var(0)
    tab.result_text = _FakeText()
    tab.update_ui_state = lambda *a, **k: None
    tab._scan_source_folder = '/stale_old_folder'
    tab.only_process_with_date = _Var(True)
    tab._only_wpd_cache = True
    return tab, gt_mod


class TestScanImportStateAndMeta:
    def test_failed_import_updates_status_var(self, tmp_path, monkeypatch):
        tab, gt_mod = _make_import_tab(tmp_path)
        bad = tmp_path / 'bad.igtscan'
        bad.write_text('not json')
        monkeypatch.setattr(gt_mod.messagebox, 'showerror', lambda *a, **k: None)
        tab._import_wrapper(str(bad))
        assert tab.status_var.get() != gt_mod._('正在导入扫描结果...')
        assert (gt_mod._('失败') in tab.status_var.get()
                or gt_mod._('错误') in tab.status_var.get())

    def test_import_restores_meta_source_and_only_wpd(self, tmp_path):
        from services import scan_result_service as srs
        tab, gt_mod = _make_import_tab(tmp_path)
        tab._scan_source_folder = None
        out = tmp_path / 'scan.igtscan'
        info = types.SimpleNamespace(path='/tmp/p.jpg', filename='p.jpg',
                                     dt=datetime(2024, 1, 2, 3, 4, 5),
                                     latitude=30.0, longitude=120.0,
                                     altitude=None, file_size=100)
        srs.export_scan_result(str(out), [info], [], [], source_folder='',
                               only_process_with_date=False)
        # 导入前伪造旧值，确认会被正确重置/同步
        tab._scan_source_folder = '/old'
        tab._import_wrapper(str(out))
        assert tab._scan_source_folder == ''
        assert tab._only_wpd_cache is False
        assert tab.only_process_with_date.get() is False


# ---------------------------------------------------------------------------
# P3-2：原生保存框 swizzle 范围、防二次弹窗与回退细节
# ---------------------------------------------------------------------------

class TestNativeSaveDialogPolish:
    @pytest.mark.skipif(sys.platform != 'darwin', reason='仅 macOS')
    def test_swizzle_does_not_override_explicit_value_fallback(self):
        from AppKit import NSBundle
        b = NSBundle.mainBundle()
        with nd._localized_format_label('格式:'):
            assert str(b.localizedStringForKey_value_table_('Format:', None, None)) == '格式:'
            assert str(b.localizedStringForKey_value_table_('Format:', 'FB:', None)) == 'FB:'

    def test_post_dialog_error_does_not_open_second_dialog(self, monkeypatch):
        import tkinter as tk

        class _FakeVar:
            _name = 'PY_VAR_TEST_NODUP'
            def get(self):
                return 'GPX文件'
            def set(self, v):
                pass

        monkeypatch.setattr(tk, 'StringVar', lambda master=None: _FakeVar())
        monkeypatch.setattr(nd.sys, 'platform', 'darwin')
        calls = []
        monkeypatch.setattr('tkinter.filedialog.asksaveasfilename',
                            lambda **kw: calls.append(kw) or '/tmp/out.gpx')
        monkeypatch.setattr(nd, '_resolve_save_extension',
                            lambda *a, **k: (_ for _ in ()).throw(RuntimeError('post fail')))
        res = nd.asksavefilename(title='导出结果', defaultextension='.gpx',
                                 filetypes=[('GPX文件', '*.gpx')], parent=None)
        # 只允许弹一次框；后缀计算异常不得导致二次弹窗
        assert len(calls) == 1
        assert res == '/tmp/out.gpx'

    def test_darwin_fallback_supplies_default_initialfile(self, monkeypatch):
        import tkinter.filedialog as fd
        monkeypatch.setattr(nd.sys, 'platform', 'darwin')
        monkeypatch.setattr(nd, '_ask_save_native',
                           lambda *a, **k: (_ for _ in ()).throw(RuntimeError('early fail')))
        seen = []
        monkeypatch.setattr(fd, 'asksaveasfilename',
                            lambda **kw: seen.append(kw) or '/tmp/a.gpx')
        nd.asksavefilename(title='导出结果', defaultextension='.gpx',
                           filetypes=[('GPX文件', '*.gpx')])
        assert len(seen) == 1
        assert seen[0].get('initialfile')


# ---------------------------------------------------------------------------
# P3-4：日期页 CSV 导出 status 列 csv_safe
# ---------------------------------------------------------------------------

class TestDateExportCsvFormulaGuard:
    def test_status_detail_starting_with_formula_char_is_escaped(self, tmp_path, monkeypatch):
        target = tmp_path / 'out.csv'
        monkeypatch.setattr(nd, 'asksavefilename', lambda **kw: str(target))
        monkeypatch.setattr(dt_mod, 'messagebox',
                            types.SimpleNamespace(showinfo=lambda *a, **k: None,
                                                  showwarning=lambda *a, **k: None,
                                                  showerror=lambda *a, **k: None))

        class _SyncThread:
            def __init__(self, target=None, **kw):
                self._t = target
            def start(self):
                self._t()

        monkeypatch.setattr(dt_mod, 'threading',
                            types.SimpleNamespace(Thread=_SyncThread,
                                                  Event=threading.Event))
        fi = {'filename': 'a.jpg', 'path': '/p/a.jpg', 'original_date': '2024-01-01',
              'new_date': '', 'status': FileStatus.FAILED,
              'status_detail': '=1+1 危险公式'}
        tab = dt_mod.DateTab.__new__(dt_mod.DateTab)
        tab.files_to_process = [fi]
        tab.app = types.SimpleNamespace(
            root=None, lock=threading.Lock(),
            acquire_processing=lambda: True, release_processing=lambda: None,
            register_thread=lambda t: None, post_to_ui=lambda fn: fn())
        tab.operation_mode = _Var('change_date')
        tab._btn_export = types.SimpleNamespace(config=lambda **kw: None)
        tab.export_results()
        with open(target, newline='', encoding='utf-8-sig') as f:
            rows = list(csv.reader(f))
        # status_text 自带本地化「失败: 」前缀时单元格不以公式字符开头；
        # 同时验证导出代码对 status 列也显式套用了 csv_safe 防御包装
        assert rows[1][4] == status_text(FileStatus.FAILED, '=1+1 危险公式')
        src = open(os.path.join(os.path.dirname(dt_mod.__file__), 'date_tab.py'),
                   encoding='utf-8').read()
        exp_src = src[src.index('    def export_results'):]
        assert 'csv_safe(status_text(' in exp_src


# ---------------------------------------------------------------------------
# P3-5：Windows CoInitialize(S_FALSE) 配对 CoUninitialize
# ---------------------------------------------------------------------------

class TestWindowsComPairing:
    def test_s_false_still_uninitializes_com(self, monkeypatch):
        import ctypes as real_ct
        calls = {'uninit': 0}

        class _Ole:
            def CoInitialize(self, _):
                return 1  # S_FALSE：COM 已在当前线程初始化，仍需配对 CoUninitialize
            def CoUninitialize(self):
                calls['uninit'] += 1

        class _Shell:
            def SHFileOperationW(self, _):
                return 1  # 模拟删除返回非 0，避免复杂结构行为

        fake_windll = types.SimpleNamespace(ole32=_Ole(), shell32=_Shell())
        monkeypatch.setattr(real_ct, 'windll', fake_windll, raising=False)
        monkeypatch.setattr(rb, 'ctypes', real_ct, raising=False)

        class _FakeStruct:
            def __init__(self):
                self.fAnyOperationsAborted = False

        monkeypatch.setattr(rb, '_SHFILEOPSTRUCTW', _FakeStruct, raising=False)
        tmp_f = os.path.join(os.getcwd(), 'pytest.ini')
        rb._windows_recycle([tmp_f])
        assert calls['uninit'] == 1


# ---------------------------------------------------------------------------
# P3-6：__main__.py 入口守卫
# ---------------------------------------------------------------------------

class TestMainGuard:
    def test_main_py_call_guarded_by_name_check(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        tree = ast.parse(open(os.path.join(root, '__main__.py'), encoding='utf-8').read())
        top_main_calls = [
            n for n in tree.body
            if isinstance(n, ast.Expr) and isinstance(n.value, ast.Call)
            and getattr(n.value.func, 'id', '') == 'main'
        ]
        assert not top_main_calls, '__main__.py 不应在模块顶层无条件调用 main()'
