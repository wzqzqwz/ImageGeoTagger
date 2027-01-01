"""第四十轮审核（跨平台运行兼容性）修复回归测试（2026-12-31）

覆盖：
- R40-1：程序数据目录可写判定改为真实写探针（Windows 上 os.access 不校验 ACL）
- R40-2：ExifTool stdout 固定按 UTF-8 解码（Windows 代码页乱码 / cp932 吞 JSON 转义）
- R40-3：tkinterdnd2 原生库加载失败（RuntimeError）回退普通 Tk
- R40-4：Linux 垃圾箱 gio 失败回退 trash-put
- R40-5：PyInstaller spec 仅 Darwin 声明 objc/Foundation/AppKit
- R40-6：大小写不敏感文件系统仅改大小写改名 / Windows 保留设备名与结尾空格点
- R40-7：备份台账读取持锁 / 压缩 os.replace 遇 PermissionError 重试
- R40-8：open / xdg-open 退出码检查
- R40-9：自定义消息框图标统一 ASCII（Windows 缺 U+2139 等字形）
"""

import collections
import json
import logging
import os
import re
import threading
import types

import pytest

import utils.app_paths as app_paths
import utils.platform_utils as pu_mod


# ---------------------------------------------------------------------------
# R40-1：程序数据目录真实写探针
# ---------------------------------------------------------------------------

class TestR40_1DataDirProbe:
    def test_dir_writable_true_for_writable_dir(self, tmp_path):
        assert app_paths._dir_writable(str(tmp_path)) is True

    def test_dir_writable_probe_does_not_create_target_dir(self, tmp_path):
        target = tmp_path / 'not_created_yet'
        assert app_paths._dir_writable(str(target)) is True
        assert not target.exists()
        assert list(tmp_path.iterdir()) == []  # 探针文件已清理

    def test_dir_writable_false_when_path_is_file(self, tmp_path):
        blocker = tmp_path / 'blocker'
        blocker.write_text('x', encoding='utf-8')
        assert app_paths._dir_writable(str(blocker)) is False

    def test_dir_writable_false_when_parent_missing(self, tmp_path):
        assert app_paths._dir_writable(
            str(tmp_path / 'no_such_parent' / 'data')) is False

    def test_dir_writable_false_when_probe_raises(self, tmp_path, monkeypatch):
        def deny(*a, **k):
            raise PermissionError('denied')

        monkeypatch.setattr(app_paths.tempfile, 'mkstemp', deny)
        assert app_paths._dir_writable(str(tmp_path)) is False

    def test_default_falls_back_when_os_access_lies(self, monkeypatch, tmp_path):
        """Windows 上 os.access 对目录恒 True：探针失败仍须回退 home"""
        monkeypatch.delenv('IMAGE_TAGGER_DATA_DIR', raising=False)
        prog = tmp_path / 'prog'
        prog.mkdir()
        monkeypatch.setattr(app_paths, 'program_dir', lambda: str(prog))
        monkeypatch.setattr(app_paths.os, 'access', lambda p, m: True)
        monkeypatch.setattr(app_paths, '_dir_writable', lambda d: False)
        expected = os.path.join(os.path.expanduser('~'), '.imagegeotagger')
        assert app_paths.app_data_dir() == expected


# ---------------------------------------------------------------------------
# R40-2：ExifTool stdout 固定 UTF-8 解码
# ---------------------------------------------------------------------------

class _ListStream:
    def __init__(self, lines=None):
        self._lines = list(lines or [])
        self.written = b''
        self.closed = False

    def write(self, data):
        self.written += data

    def flush(self):
        pass

    def readline(self):
        return self._lines.pop(0) if self._lines else b''

    def close(self):
        self.closed = True


class _ListProc:
    def __init__(self, stdout_lines):
        self.stdin = _ListStream()
        self.stdout = _ListStream(stdout_lines)
        self.stderr = _ListStream()

    def kill(self):
        pass

    def wait(self, timeout=None):
        pass

    def poll(self):
        return None


def _make_worker(eu, proc):
    w = eu._StayOpenWorker.__new__(eu._StayOpenWorker)
    w.tool_path = 'exiftool'
    w.code_page = 65001
    w.lock = threading.Lock()
    w.dead = False
    w._timeout_hit = False
    w._stderr_lines = collections.deque()
    w._stderr_lock = threading.Lock()
    w._stderr_trimmed = 0
    w.proc = proc
    return w


def _capture_run(monkeypatch, eu, results):
    calls = []
    pending = list(results)

    def fake_run(cmd, **kwargs):
        calls.append((list(cmd), kwargs))
        if pending:
            return pending.pop(0)
        return types.SimpleNamespace(returncode=0, stdout='', stderr='')

    monkeypatch.setattr(eu.subprocess, 'run', fake_run)
    return calls


class TestR40_2ExiftoolUtf8:
    def test_pool_stdout_decoded_as_utf8_on_cp932_console(self):
        import utils.exif_utils as eu
        payload = json.dumps(
            [{'SourceFile': 'x.jpg', 'Description': '中文测试：日本語'}],
            ensure_ascii=False).encode('utf-8')
        proc = _ListProc([payload + b'\n', b'{ready}\n'])
        w = _make_worker(eu, proc)
        out, _err = w._run_command(['-j', 'x.jpg'], 'cp932', 5)
        parsed = json.loads(out)
        assert parsed[0]['Description'] == '中文测试：日本語'

    def test_pool_cp932_trail_byte_does_not_swallow_json_escape(self):
        """UTF-8 末字节 0x87 与 JSON 转义 0x5C 会被 cp932 当作双字节字符吞掉"""
        import utils.exif_utils as eu
        payload = json.dumps(
            [{'SourceFile': 'x.jpg', 'Description': '文"x'}],
            ensure_ascii=False).encode('utf-8')
        proc = _ListProc([payload + b'\n', b'{ready}\n'])
        w = _make_worker(eu, proc)
        out, _err = w._run_command(['-j', 'x.jpg'], 'cp932', 5)
        parsed = json.loads(out)
        assert parsed[0]['Description'] == '文"x'

    def test_pool_stdin_still_uses_console_codepage(self):
        import utils.exif_utils as eu
        proc = _ListProc([b'{ready}\n'])
        w = _make_worker(eu, proc)
        w._run_command(['中文.jpg'], 'cp932', 5)
        assert proc.stdin.written == '中文.jpg\n-execute\n'.encode('cp932')

    def test_check_exiftool_uses_utf8_encoding(self, monkeypatch):
        import utils.exif_utils as eu
        monkeypatch.setattr(eu, 'get_exiftool_path', lambda: '/opt/exiftool')
        calls = _capture_run(monkeypatch, eu, [
            types.SimpleNamespace(returncode=0, stdout='12.76', stderr='')])
        ok, path = eu.check_exiftool()
        assert ok is True and path == '/opt/exiftool'
        assert calls[0][1]['encoding'] == 'utf-8'

    def test_run_exiftool_json_independent_uses_utf8(self, monkeypatch):
        import utils.exif_utils as eu
        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/x/exiftool'))
        monkeypatch.setattr(eu, '_get_pool', lambda tool_path: None)
        stdout = json.dumps(
            [{'SourceFile': 'a.jpg', 'Title': '中文标题'}], ensure_ascii=False)
        calls = _capture_run(monkeypatch, eu, [
            types.SimpleNamespace(returncode=0, stdout=stdout, stderr='')])
        parsed = eu._run_exiftool_json(['a.jpg'], timeout=5)
        assert parsed and parsed[0]['Title'] == '中文标题'
        assert calls[0][1]['encoding'] == 'utf-8'

    def test_execute_exiftool_independent_uses_utf8(self, monkeypatch, tmp_path):
        import utils.exif_utils as eu
        monkeypatch.setattr(eu, '_get_pool', lambda tool_path: None)
        calls = _capture_run(monkeypatch, eu, [
            types.SimpleNamespace(returncode=0, stdout='', stderr='')])
        eu._execute_exiftool('/x/exiftool', ['-XMP:Title=中文'],
                             str(tmp_path / 'a.jpg'))
        assert calls[0][1]['encoding'] == 'utf-8'

    def test_sidecar_independent_and_charset_retry_use_utf8(
            self, monkeypatch, tmp_path):
        import utils.exif_utils as eu
        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/x/exiftool'))
        monkeypatch.setattr(eu, '_get_pool', lambda tool_path: None)
        sidecar = tmp_path / 'a.NEF.xmp'
        calls = []
        full_args = []

        def fake_run(cmd, **kwargs):
            calls.append((list(cmd), kwargs))
            # Windows 独立进程把参数写入临时 UTF-8 -@ 参数文件（调用结束即删），
            # 这里在调用当下解析出完整参数列表，保证断言与平台无关。
            argv = list(cmd)
            args = argv
            if '-@' in argv:
                with open(argv[argv.index('-@') + 1], encoding='utf-8') as fh:
                    args = argv + fh.read().splitlines()
            full_args.append(args)
            out_idx = args.index('-o') + 1
            with open(args[out_idx], 'wb') as fh:
                fh.write(b'<x:xmpmeta/>')
            if len(calls) == 1:
                return types.SimpleNamespace(
                    returncode=0, stdout='',
                    stderr='Error: FileName encoding must be specified')
            return types.SimpleNamespace(returncode=0, stdout='', stderr='')

        monkeypatch.setattr(eu.subprocess, 'run', fake_run)
        eu._run_exiftool_sidecar(
            ['-XMP:GPSLatitude=31.2'], str(tmp_path / 'a.NEF'), str(sidecar))
        assert len(calls) == 2
        assert calls[0][1]['encoding'] == 'utf-8'
        assert calls[1][1]['encoding'] == 'utf-8'
        assert '-charset' in full_args[1]


# ---------------------------------------------------------------------------
# R40-3：tkinterdnd2 原生库加载失败回退普通 Tk
# ---------------------------------------------------------------------------

class _FakeRoot:
    def __init__(self, name):
        self.name = name
        self.withdrawn = False
        self.mainloop_called = False

    def withdraw(self):
        self.withdrawn = True

    def mainloop(self):
        self.mainloop_called = True

    def iconbitmap(self, *a, **k):
        pass

    def iconphoto(self, *a, **k):
        pass


def _patch_main_startup(monkeypatch, main_mod, tmp_path, root_factory,
                        logs, shown):
    monkeypatch.setattr(main_mod, 'hide_console_window', lambda: None)
    monkeypatch.setattr(main_mod, 'setup_logging', lambda: None)
    monkeypatch.setattr(main_mod, 'purge_backup_cache_async', lambda: None)
    monkeypatch.setattr(main_mod, '_apply_macos_system_dialog_language',
                        lambda: None)
    monkeypatch.setattr(main_mod, 'get_app_dir', lambda: str(tmp_path))
    monkeypatch.setattr(main_mod, 'log_exc', lambda *a, **k: logs.append(a))
    monkeypatch.setattr(main_mod, 'MainWindow',
                        lambda root: shown.append(root))
    monkeypatch.setattr(main_mod.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(main_mod.tk, 'Tk', root_factory)


class TestR40_3DndFallback:
    def test_runtime_error_falls_back_to_plain_tk(self, monkeypatch, tmp_path):
        import main as main_mod
        plain = _FakeRoot('plain')
        dnd_calls = []
        logs, shown = [], []

        class _BadDnd:
            @staticmethod
            def Tk():
                dnd_calls.append(1)
                raise RuntimeError('Unable to load tkdnd library.')

        monkeypatch.setattr(main_mod, '_HAS_DND', True)
        monkeypatch.setattr(main_mod, 'TkinterDnD', _BadDnd)
        _patch_main_startup(monkeypatch, main_mod, tmp_path,
                            lambda: plain, logs, shown)
        main_mod.main()
        assert dnd_calls == [1]
        assert shown == [plain]
        assert plain.withdrawn and plain.mainloop_called
        assert logs and '回退普通 Tk' in logs[0][0]

    def test_dnd_root_used_when_load_succeeds(self, monkeypatch, tmp_path):
        import main as main_mod
        dnd_root = _FakeRoot('dnd')
        plain_calls = []
        logs, shown = [], []

        class _GoodDnd:
            @staticmethod
            def Tk():
                return dnd_root

        monkeypatch.setattr(main_mod, '_HAS_DND', True)
        monkeypatch.setattr(main_mod, 'TkinterDnD', _GoodDnd)
        _patch_main_startup(monkeypatch, main_mod, tmp_path,
                            lambda: plain_calls.append(1), logs, shown)
        main_mod.main()
        assert shown == [dnd_root]
        assert plain_calls == []
        assert logs == []


# ---------------------------------------------------------------------------
# R40-4：Linux 垃圾箱 gio 失败回退 trash-put
# ---------------------------------------------------------------------------

def _linux_env(monkeypatch, rb, which_names):
    monkeypatch.setattr(
        rb.shutil, 'which',
        lambda name: ('/usr/bin/' + name) if name in which_names else None)


def _run_result(rc, stderr=''):
    return types.SimpleNamespace(returncode=rc, stdout='', stderr=stderr)


class TestR40_4LinuxTrashFallback:
    def test_gio_failure_falls_back_to_trash_put(self, tmp_path, monkeypatch):
        import utils.recycle_bin as rb
        f = tmp_path / 'a.jpg'
        f.write_text('x', encoding='utf-8')
        _linux_env(monkeypatch, rb, ('gio', 'trash-put'))
        cmds = []

        def fake_run(cmd, **kwargs):
            cmds.append(list(cmd))
            if cmd[0] == 'gio':
                return _run_result(1, 'Unable to trash file')
            return _run_result(0)

        monkeypatch.setattr(rb.subprocess, 'run', fake_run)
        success, failed = rb._linux_trash([str(f)])
        assert success == 1 and failed == []
        assert cmds == [['gio', 'trash', str(f)], ['trash-put', str(f)]]

    def test_gio_exception_falls_back_to_trash_put(self, tmp_path, monkeypatch):
        import utils.recycle_bin as rb
        f = tmp_path / 'b.jpg'
        f.write_text('x', encoding='utf-8')
        _linux_env(monkeypatch, rb, ('gio', 'trash-put'))
        cmds = []

        def fake_run(cmd, **kwargs):
            cmds.append(list(cmd))
            if cmd[0] == 'gio':
                raise FileNotFoundError('gio')
            return _run_result(0)

        monkeypatch.setattr(rb.subprocess, 'run', fake_run)
        success, failed = rb._linux_trash([str(f)])
        assert success == 1 and failed == []
        assert [c[0] for c in cmds] == ['gio', 'trash-put']

    def test_both_fail_reports_last_reason(self, tmp_path, monkeypatch):
        import utils.recycle_bin as rb
        f = tmp_path / 'c.jpg'
        f.write_text('x', encoding='utf-8')
        _linux_env(monkeypatch, rb, ('gio', 'trash-put'))

        def fake_run(cmd, **kwargs):
            if cmd[0] == 'gio':
                return _run_result(1, 'gio failed')
            return _run_result(1, 'trash-put failed')

        monkeypatch.setattr(rb.subprocess, 'run', fake_run)
        success, failed = rb._linux_trash([str(f)])
        assert success == 0
        assert len(failed) == 1 and failed[0][1] == 'trash-put failed'

    def test_only_gio_available_failure_reason(self, tmp_path, monkeypatch):
        import utils.recycle_bin as rb
        f = tmp_path / 'd.jpg'
        f.write_text('x', encoding='utf-8')
        _linux_env(monkeypatch, rb, ('gio',))
        cmds = []

        def fake_run(cmd, **kwargs):
            cmds.append(list(cmd))
            return _run_result(1, 'no gvfs')

        monkeypatch.setattr(rb.subprocess, 'run', fake_run)
        success, failed = rb._linux_trash([str(f)])
        assert success == 0 and failed[0][1] == 'no gvfs'
        assert cmds == [['gio', 'trash', str(f)]]

    def test_no_tools_reports_install_hint(self, tmp_path, monkeypatch):
        import utils.recycle_bin as rb
        f = tmp_path / 'e.jpg'
        f.write_text('x', encoding='utf-8')
        _linux_env(monkeypatch, rb, ())
        success, failed = rb._linux_trash([str(f)])
        assert success == 0
        assert len(failed) == 1 and 'gio' in failed[0][1] and 'trash-put' in failed[0][1]


# ---------------------------------------------------------------------------
# R40-5：spec 仅 Darwin 声明 PyObjC hidden imports
# ---------------------------------------------------------------------------

class TestR40_5SpecHiddenImports:
    def test_objc_hiddenimports_only_for_darwin(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, 'ImageGeoTagger.spec'), encoding='utf-8') as f:
            text = f.read()
        assert "if _system == 'Darwin':" in text
        assert "['objc', 'Foundation', 'AppKit']" in text
        assert 'hiddenimports=_hiddenimports' in text
        # 原硬编码列表里不再直接出现 objc
        assert re.search(r'hiddenimports=\[[^\]]*objc', text) is None
        for name in ('tkinterdnd2', 'exifread', 'piexif', 'PIL'):
            assert "'" + name + "'" in text


# ---------------------------------------------------------------------------
# R40-6：仅改大小写改名 / Windows 保留设备名
# ---------------------------------------------------------------------------

def _fs_case_insensitive(directory):
    probe = directory / 'CaseProbe.tmp'
    probe.write_text('x', encoding='utf-8')
    try:
        return os.path.exists(str(directory / 'caseprobe.tmp'))
    finally:
        os.remove(str(probe))


def _base_date_tab():
    import ui.date_tab as dt
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.app = types.SimpleNamespace(root=None)
    tab._append_log = lambda *a, **k: None
    tab._update_preview = lambda *a, **k: None
    tab._update_dir_index_after_rename = lambda *a, **k: None
    return tab


class TestR40_6Rename:
    def test_is_case_only_rename_cases(self):
        import ui.date_tab as dt
        assert dt._is_case_only_rename('/a/Photo.JPG', '/a/photo.jpg') is True
        assert dt._is_case_only_rename('/a/photo.jpg', '/a/Photo.JPG') is True
        # 同名（不是改名）
        assert dt._is_case_only_rename('/a/photo.jpg', '/a/photo.jpg') is False
        # 不同目录
        assert dt._is_case_only_rename('/a/photo.jpg', '/b/photo.jpg') is False
        # 非仅大小写不同
        assert dt._is_case_only_rename('/a/photo.jpg', '/a/other.jpg') is False

    def test_no_clobber_rename_case_only_succeeds(self, tmp_path):
        import ui.date_tab as dt
        src = tmp_path / 'Photo.JPG'
        src.write_text('x', encoding='utf-8')
        dst = tmp_path / 'photo.jpg'
        dt._no_clobber_rename(str(src), str(dst))
        assert os.listdir(str(tmp_path)) == ['photo.jpg']
        assert (tmp_path / 'photo.jpg').read_text(encoding='utf-8') == 'x'

    def test_case_only_rename_does_not_call_exists(self, tmp_path, monkeypatch):
        """大小写改名分支不得调用 os.path.exists（批量重命名路径的约束）"""
        import ui.date_tab as dt
        src = tmp_path / 'Photo.JPG'
        src.write_text('x', encoding='utf-8')
        dst = tmp_path / 'photo.jpg'
        with monkeypatch.context() as m:
            def forbidden(*a, **k):
                raise AssertionError('不应调用 os.path.exists')

            m.setattr(dt.os.path, 'exists', forbidden)
            dt._no_clobber_rename(str(src), str(dst))
        assert os.listdir(str(tmp_path)) == ['photo.jpg']

    @pytest.mark.skipif(os.name == 'nt', reason='Windows 走 os.rename 分支')
    def test_no_clobber_rename_existing_target_still_raises(self, tmp_path):
        import ui.date_tab as dt
        src = tmp_path / 'a.jpg'
        dst = tmp_path / 'b.jpg'
        src.write_text('a', encoding='utf-8')
        dst.write_text('b', encoding='utf-8')
        with pytest.raises(FileExistsError):
            dt._no_clobber_rename(str(src), str(dst))
        assert src.exists() and dst.read_text(encoding='utf-8') == 'b'

    def test_no_clobber_rename_case_distinct_files_not_overwritten(
            self, tmp_path):
        """区分大小写文件系统上大小写不同是两个文件：不得覆盖"""
        if os.name == 'nt' or _fs_case_insensitive(tmp_path):
            pytest.skip('仅区分大小写文件系统可构造两个仅大小写不同的文件')
        import ui.date_tab as dt
        upper = tmp_path / 'Photo.JPG'
        lower = tmp_path / 'photo.jpg'
        upper.write_text('UPPER', encoding='utf-8')
        lower.write_text('lower', encoding='utf-8')
        with pytest.raises(FileExistsError):
            dt._no_clobber_rename(str(upper), str(lower))
        assert upper.read_text(encoding='utf-8') == 'UPPER'
        assert lower.read_text(encoding='utf-8') == 'lower'

    @pytest.mark.parametrize('bad_name', [
        'CON.jpg', 'nul.txt', 'COM1', 'LPT9.x', 'AUX', 'PRN.raw',
        'name.', 'name ',
    ])
    def test_windows_reserved_names_rejected(self, tmp_path, monkeypatch,
                                             bad_name):
        import ui.date_tab as dt
        monkeypatch.setattr(dt.platform, 'system', lambda: 'Windows')
        monkeypatch.setattr(dt, 'is_protected_backup_path', lambda p: False)
        monkeypatch.setattr(dt, 'has_pending_restore', lambda p: False)
        src = tmp_path / 'IMG_0001.jpg'
        src.write_text('x', encoding='utf-8')
        errors = []
        monkeypatch.setattr(dt.messagebox, 'askstring',
                            lambda *a, **k: bad_name)
        monkeypatch.setattr(dt.messagebox, 'showerror',
                            lambda title, msg, **k: errors.append(msg))
        renamed = []
        monkeypatch.setattr(dt, '_no_clobber_rename',
                            lambda a, b: renamed.append((a, b)))
        tab = _base_date_tab()
        fi = {'path': str(src), 'filename': src.name}
        tab._rename_single_locked(fi, 'iid')
        assert errors and '非法字符' in errors[0]
        assert renamed == []
        assert fi['path'] == str(src)

    @pytest.mark.parametrize('good_name', ['console.jpg', 'COM0.jpg', 'LPT10.x'])
    def test_windows_similar_but_valid_names_allowed(self, tmp_path,
                                                     monkeypatch, good_name):
        import ui.date_tab as dt
        monkeypatch.setattr(dt.platform, 'system', lambda: 'Windows')
        monkeypatch.setattr(dt, 'is_protected_backup_path', lambda p: False)
        monkeypatch.setattr(dt, 'has_pending_restore', lambda p: False)
        monkeypatch.setattr(dt, '_move_raw_sidecar_after_rename',
                            lambda a, b: None)
        src = tmp_path / 'IMG_0001.jpg'
        src.write_text('x', encoding='utf-8')
        errors = []
        monkeypatch.setattr(dt.messagebox, 'askstring',
                            lambda *a, **k: good_name)
        monkeypatch.setattr(dt.messagebox, 'showerror',
                            lambda title, msg, **k: errors.append(msg))
        renamed = []
        monkeypatch.setattr(dt, '_no_clobber_rename',
                            lambda a, b: renamed.append((a, b)))
        tab = _base_date_tab()
        fi = {'path': str(src), 'filename': src.name}
        tab._rename_single_locked(fi, 'iid')
        assert errors == []
        assert len(renamed) == 1
        assert os.path.basename(renamed[0][1]) == good_name

    def test_case_only_rename_not_blocked_by_exists_check(
            self, tmp_path, monkeypatch):
        import ui.date_tab as dt
        monkeypatch.setattr(dt.platform, 'system', lambda: 'Linux')
        monkeypatch.setattr(dt, 'is_protected_backup_path', lambda p: False)
        monkeypatch.setattr(dt, 'has_pending_restore', lambda p: False)
        monkeypatch.setattr(dt, '_move_raw_sidecar_after_rename',
                            lambda a, b: None)
        src = tmp_path / 'Photo.JPG'
        src.write_text('x', encoding='utf-8')
        errors = []
        monkeypatch.setattr(dt.messagebox, 'askstring',
                            lambda *a, **k: 'photo.jpg')
        monkeypatch.setattr(dt.messagebox, 'showerror',
                            lambda title, msg, **k: errors.append(msg))
        renamed = []
        monkeypatch.setattr(dt, '_no_clobber_rename',
                            lambda a, b: renamed.append((a, b)))
        tab = _base_date_tab()
        fi = {'path': str(src), 'filename': src.name}
        tab._rename_single_locked(fi, 'iid')
        assert errors == []
        assert len(renamed) == 1
        assert renamed[0][1] == str(tmp_path / 'photo.jpg')

    def test_existing_other_target_still_rejected(self, tmp_path, monkeypatch):
        import ui.date_tab as dt
        monkeypatch.setattr(dt.platform, 'system', lambda: 'Linux')
        monkeypatch.setattr(dt, 'is_protected_backup_path', lambda p: False)
        monkeypatch.setattr(dt, 'has_pending_restore', lambda p: False)
        src = tmp_path / 'a.jpg'
        dst = tmp_path / 'b.jpg'
        src.write_text('a', encoding='utf-8')
        dst.write_text('b', encoding='utf-8')
        errors = []
        monkeypatch.setattr(dt.messagebox, 'askstring',
                            lambda *a, **k: 'b.jpg')
        monkeypatch.setattr(dt.messagebox, 'showerror',
                            lambda title, msg, **k: errors.append(msg))
        renamed = []
        monkeypatch.setattr(dt, '_no_clobber_rename',
                            lambda a, b: renamed.append((a, b)))
        tab = _base_date_tab()
        fi = {'path': str(src), 'filename': src.name}
        tab._rename_single_locked(fi, 'iid')
        assert errors and '已存在' in errors[0]
        assert renamed == []


# ---------------------------------------------------------------------------
# R40-7：备份台账读锁 / 压缩重试
# ---------------------------------------------------------------------------

class _TrackingLock:
    def __init__(self):
        self.entered = 0
        self.exited = 0

    def __enter__(self):
        self.entered += 1
        return self

    def __exit__(self, *a):
        self.exited += 1
        return False


class TestR40_7Ledger:
    def test_lookup_backup_source_holds_ledger_lock(self, tmp_path, monkeypatch):
        import utils.cleanup_utils as cu
        ledger = tmp_path / 'ledger.jsonl'
        bak = tmp_path / '.igt_bak_a.NEF'
        src = tmp_path / 'a.NEF'
        ledger.write_text(json.dumps({
            'backup': str(bak), 'source': str(src)}) + '\n', encoding='utf-8')
        monkeypatch.setattr(cu, 'ledger_path', lambda: str(ledger))
        lock = _TrackingLock()
        monkeypatch.setattr(cu, '_ledger_lock', lock)
        assert cu.lookup_backup_source(str(bak)) == str(src)
        assert lock.entered == 1 and lock.exited == 1

    def test_compact_retries_replace_on_permission_error(
            self, tmp_path, monkeypatch):
        import utils.cleanup_utils as cu
        ledger = tmp_path / 'ledger.jsonl'
        bak = tmp_path / '.igt_bak_keep.NEF'
        src = tmp_path / 'keep.NEF'
        bak.write_bytes(b'x')
        monkeypatch.setattr(cu, 'ledger_path', lambda: str(ledger))
        cu.record_backup(str(bak), str(src))
        real_replace = os.replace
        attempts = []

        def flaky_replace(a, b):
            attempts.append(1)
            if len(attempts) < 3:
                raise PermissionError('file in use')
            real_replace(a, b)

        logs = []
        monkeypatch.setattr(cu.os, 'replace', flaky_replace)
        monkeypatch.setattr(cu.time, 'sleep', lambda s: None)
        monkeypatch.setattr(cu, 'log_exc', lambda *a, **k: logs.append(a))
        cu.compact_backup_ledger(min_bytes=0)
        assert len(attempts) == 3
        assert logs == []
        assert cu.lookup_backup_source(str(bak)) == os.path.abspath(str(src))

    def test_compact_gives_up_after_three_permission_errors(
            self, tmp_path, monkeypatch):
        import utils.cleanup_utils as cu
        ledger = tmp_path / 'ledger.jsonl'
        bak = tmp_path / '.igt_bak_keep2.NEF'
        src = tmp_path / 'keep2.NEF'
        bak.write_bytes(b'x')
        monkeypatch.setattr(cu, 'ledger_path', lambda: str(ledger))
        cu.record_backup(str(bak), str(src))
        original = ledger.read_text(encoding='utf-8')
        attempts = []

        def always_deny(a, b):
            attempts.append(1)
            raise PermissionError('file in use')

        logs = []
        monkeypatch.setattr(cu.os, 'replace', always_deny)
        monkeypatch.setattr(cu.time, 'sleep', lambda s: None)
        monkeypatch.setattr(cu, 'log_exc', lambda *a, **k: logs.append(a))
        cu.compact_backup_ledger(min_bytes=0)
        assert len(attempts) == 3
        assert logs  # 最终失败记日志而不抛出
        assert ledger.read_text(encoding='utf-8') == original
        assert not [n for n in os.listdir(str(tmp_path)) if n.endswith('.tmp')]


# ---------------------------------------------------------------------------
# R40-8：open / xdg-open 退出码检查
# ---------------------------------------------------------------------------

class TestR40_8OpenReturncode:
    def test_open_file_linux_nonzero_raises(self, monkeypatch, tmp_path):
        monkeypatch.setattr(pu_mod.platform, 'system', lambda: 'Linux')
        monkeypatch.setattr(pu_mod.subprocess, 'run',
                            lambda cmd, **k: types.SimpleNamespace(returncode=3))
        target = str(tmp_path / 'a.jpg')
        (tmp_path / 'a.jpg').write_bytes(b'x')
        with pytest.raises(Exception) as ei:
            pu_mod.open_file_with_system(target)
        assert '无法打开文件' in str(ei.value)
        assert 'xdg-open (' not in str(ei.value) and '(3)' not in str(ei.value)

    def test_open_file_darwin_nonzero_raises(self, monkeypatch, tmp_path):
        monkeypatch.setattr(pu_mod.platform, 'system', lambda: 'Darwin')
        monkeypatch.setattr(pu_mod.subprocess, 'run',
                            lambda cmd, **k: types.SimpleNamespace(returncode=1))
        target = str(tmp_path / 'a.jpg')
        (tmp_path / 'a.jpg').write_bytes(b'x')
        with pytest.raises(Exception) as ei:
            pu_mod.open_file_with_system(target)
        assert '无法打开文件' in str(ei.value)
        assert 'open (1)' not in str(ei.value) and '(1)' not in str(ei.value)

    def test_open_file_returncode_none_treated_as_success(self, monkeypatch,
                                                         tmp_path):
        monkeypatch.setattr(pu_mod.platform, 'system', lambda: 'Linux')
        monkeypatch.setattr(pu_mod.subprocess, 'run',
                            lambda cmd, **k: types.SimpleNamespace(returncode=None))
        (tmp_path / 'a.jpg').write_bytes(b'x')
        pu_mod.open_file_with_system(str(tmp_path / 'a.jpg'))  # 不抛

    def test_open_file_missing_xdg_open_keeps_message(self, monkeypatch, tmp_path):
        monkeypatch.setattr(pu_mod.platform, 'system', lambda: 'Linux')
        (tmp_path / 'a.jpg').write_bytes(b'x')

        def missing(cmd, **k):
            raise FileNotFoundError('xdg-open')

        monkeypatch.setattr(pu_mod.subprocess, 'run', missing)
        with pytest.raises(Exception) as ei:
            pu_mod.open_file_with_system(str(tmp_path / 'a.jpg'))
        assert 'xdg-open' in str(ei.value)

    def test_show_in_explorer_linux_nonzero_returns_error(self, tmp_path,
                                                          monkeypatch, caplog):
        target = tmp_path / 'secret_dir' / 'photo.jpg'
        monkeypatch.setattr(pu_mod.platform, 'system', lambda: 'Linux')
        monkeypatch.setattr(pu_mod.subprocess, 'run',
                            lambda cmd, **k: types.SimpleNamespace(returncode=3))
        with caplog.at_level(logging.WARNING, logger='igt'):
            status = pu_mod.show_file_in_explorer(str(target))
        assert status == 'error'
        warns = [r.getMessage() for r in caplog.records
                 if r.levelno == logging.WARNING]
        assert warns and 'photo.jpg' in warns[0]
        assert 'secret_dir' not in warns[0]

    def test_show_in_explorer_darwin_nonzero_returns_error(self, tmp_path,
                                                           monkeypatch, caplog):
        target = tmp_path / 'secret_dir' / 'photo.jpg'
        monkeypatch.setattr(pu_mod.platform, 'system', lambda: 'Darwin')
        monkeypatch.setattr(pu_mod.subprocess, 'run',
                            lambda cmd, **k: types.SimpleNamespace(returncode=1))
        with caplog.at_level(logging.WARNING, logger='igt'):
            status = pu_mod.show_file_in_explorer(str(target))
        assert status == 'error'
        assert any('open 退出码 1' in r.getMessage() for r in caplog.records)

    def test_show_in_explorer_windows_explorer_rc1_ignored(self, tmp_path,
                                                           monkeypatch):
        target = tmp_path / 'photo.jpg'
        monkeypatch.setattr(pu_mod.platform, 'system', lambda: 'Windows')
        monkeypatch.setattr(pu_mod.subprocess, 'run',
                            lambda cmd, **k: types.SimpleNamespace(returncode=1))
        assert pu_mod.show_file_in_explorer(str(target)) == 'ok'

    def test_show_in_explorer_rc_none_treated_as_success(self, tmp_path,
                                                         monkeypatch):
        target = tmp_path / 'photo.jpg'
        monkeypatch.setattr(pu_mod.platform, 'system', lambda: 'Linux')
        monkeypatch.setattr(pu_mod.subprocess, 'run',
                            lambda cmd, **k: types.SimpleNamespace(returncode=None))
        assert pu_mod.show_file_in_explorer(str(target)) == 'ok'


# ---------------------------------------------------------------------------
# R40-9：自定义消息框图标统一 ASCII
# ---------------------------------------------------------------------------

class TestR40_9DialogIcons:
    @pytest.mark.parametrize('dialog_type,char', [
        ('info', 'i'), ('warning', '!'), ('error', 'X'), ('question', '?'),
    ])
    def test_dialog_icon_ascii_chars(self, dialog_type, char):
        from ui import custom_msgbox as mb
        got_char, _color = mb._dialog_icon(dialog_type)
        assert got_char == char

    def test_unknown_type_returns_default(self):
        from ui import custom_msgbox as mb
        assert mb._dialog_icon('weird') == ('', '#333')

    def test_all_icon_chars_are_ascii(self):
        from ui import custom_msgbox as mb
        for char, _color in mb._DIALOG_ICONS.values():
            assert char and all(ord(c) < 128 for c in char)

    def test_icon_choice_independent_of_platform(self):
        from ui import custom_msgbox as mb
        assert not hasattr(mb, 'platform')
