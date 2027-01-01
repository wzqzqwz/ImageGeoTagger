# -*- coding: utf-8 -*-
"""第 67 轮跨平台专项确认与修复测试

覆盖跨平台专项审核确认的 XP-1 ~ XP-7：
- XP-1：Windows stay_open 池 -charset filename=utf8 在 -@ 之前、stdin 按 UTF-8 编码
        支持非 ACP 字符；stderr 按 UTF-8 解码；独立回退在 Windows 用 UTF-8 参数文件
        并前置 charset，临时文件用后清理；重试 charset 名必须是 ExifTool 认可值。
- XP-2：spec 的 app_dir 来自 PyInstaller 注入的 SPECPATH 而非 sys.argv[0]。
- XP-3：独立 ExifTool 子进程统一传 stdin=subprocess.DEVNULL（含 -ver 探测）。
- XP-4：_path_exists 缓存判重在区分大小写卷上与实时 os.path.exists 一致。
- XP-5：Windows 入口在创建 Tk 根窗口前启用 DPI 感知（多级回退且异常安全）。
- XP-6：SHFileOperationW 带 _FOF_NOERRORUI；Windows 拒绝 COM¹/LPT² 上标保留名。
- XP-7：README 明确 exiftool(-k).exe 重命名、.pkg 无数字签名说明与 sha256 校验提示。
"""

import collections
import ctypes
import ctypes.wintypes  # noqa: F401
import io
import os
import threading
import types

import pytest

import main as main_mod
import ui.date_tab as dt
import utils.exif_utils as eu
import utils.platform_utils as pu


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------------------
# 辅助替身
# ---------------------------------------------------------------------------
class _PipeOut:
    """模拟管道 stdout：按字节行或 EOF 返回"""

    def __init__(self, chunks):
        self._buf = collections.deque(chunks)

    def readline(self):
        return self._buf.popleft() if self._buf else b''


class _PipeIn:
    def __init__(self):
        self.written = b''

    def write(self, data):
        self.written += data
        return len(data)

    def flush(self):
        pass

    def close(self):
        pass


def _make_worker(proc, code_page=936):
    w = eu._StayOpenWorker.__new__(eu._StayOpenWorker)
    w.tool_path = 'exiftool.exe'
    w.code_page = code_page
    w.lock = threading.Lock()
    w.dead = False
    w._timeout_hit = False
    w._stderr_lines = collections.deque()
    w._stderr_lock = threading.Lock()
    w._stderr_trimmed = 0
    w.proc = proc
    return w


# ---------------------------------------------------------------------------
# XP-1：Windows 池协议 UTF-8 与 CharsetFileName
# ---------------------------------------------------------------------------
class TestWindowsPoolFilenameCharset:
    def test_start_puts_charset_before_stay_open_on_windows(self, monkeypatch):
        captured = {}

        class _P:
            stdin = _PipeIn()
            stdout = _PipeOut([])
            stderr = io.BytesIO(b'')

        def fake_popen(cmd, **kwargs):
            captured['cmd'] = list(cmd)
            return _P()

        monkeypatch.setattr(os, 'name', 'nt')
        monkeypatch.setattr(eu.platform, 'system', lambda: 'Windows')
        monkeypatch.setattr(eu, 'get_startupinfo', lambda: None)
        monkeypatch.setattr(eu.subprocess, 'Popen', fake_popen)
        w = eu._StayOpenWorker.__new__(eu._StayOpenWorker)
        w.tool_path = r'C:\app\exiftool\exiftool.exe'
        w.code_page = 936
        w._stderr_lock = threading.RLock()
        w._stderr_cond = threading.Condition(w._stderr_lock)
        w._stderr_lines = collections.deque()
        w._start()
        cmd = captured['cmd']
        assert '-stay_open' in cmd and '-@' in cmd
        assert cmd[-4:] == ['-stay_open', 'True', '-@', '-']
        assert '-charset' in cmd
        i = cmd.index('-charset')
        assert cmd[i + 1].lower() == 'filename=utf8'
        assert i < cmd.index('-@'), '-charset filename=utf8 必须在 -@ 之前'

    def test_run_encodes_utf8_and_accepts_non_acp_names_on_cp936(self, monkeypatch):
        proc = types.SimpleNamespace(
            stdin=_PipeIn(),
            stdout=_PipeOut(['{"FileName": "ok"}\n'.encode('utf-8'), b'{ready}\n']),
            stderr=io.BytesIO(b''),
            poll=lambda: None,
            kill=lambda: None,
            wait=lambda timeout=None: 0,
        )
        w = _make_worker(proc, code_page=936)
        monkeypatch.setattr(os, 'name', 'nt')
        # 俄文名在 cp936 下不可编码：旧代码会抛 _PoolExecutionError 回退，
        # 修复后统一 UTF-8 stdin + charset=utf8 应直接走常驻池成功返回
        out, _err = w.run(['-j', r'D:\照片\楼.jpg', r'D:\Фото\русский.jpg'], timeout=5)
        assert 'ok' in out
        sent = proc.stdin.written.decode('utf-8')
        lines = sent.splitlines()
        assert lines[:-1] == ['-j', r'D:\照片\楼.jpg', r'D:\Фото\русский.jpg']

    def test_read_stderr_decodes_utf8_even_when_code_page_936(self, monkeypatch):
        raw_line = 'Warning: 无法打开 D:\\照片\\楼.jpg\r\n'.encode('utf-8')
        proc = types.SimpleNamespace(stderr=io.BytesIO(raw_line))
        w = _make_worker(proc, code_page=936)
        w._stderr_thread = None
        w._stderr_cond = None
        monkeypatch.setattr(os, 'name', 'nt')
        w._read_stderr(proc)
        texts = list(w._stderr_lines)
        assert texts and '楼.jpg' in texts[0]

    @pytest.mark.parametrize('func_kind', ['json', 'write', 'sidecar'])
    def test_independent_windows_uses_utf8_argfile_and_devnull(
            self, monkeypatch, tmp_path, func_kind):
        target = str(tmp_path / '楼.jpg')
        russian = str(tmp_path / 'Фото.jpg')
        open(target, 'wb').close()
        open(russian, 'wb').close()
        sidecar = str(tmp_path / '楼.NEF.xmp')
        sidecar_out_target = str(tmp_path / '楼.NEF')
        open(sidecar_out_target, 'wb').close()

        calls = []
        argfile_seen = []

        def fake_run(cmd, **kwargs):
            cmd = list(cmd)
            calls.append((cmd, dict(kwargs)))
            # 禁止在 Windows argfile 模式直接靠 argv 传非 ASCII 路径
            assert kwargs.get('stdin') == subprocess_devnull(), (
                '独立子进程必须设置 stdin=subprocess.DEVNULL')
            if '-@' in cmd:
                af = cmd[cmd.index('-@') + 1]
                with open(af, 'r', encoding='utf-8') as fh:
                    content = fh.read()
                argfile_seen.append((af, content))
                assert '-charset' in cmd and '-@' in cmd
                assert cmd.index('-charset') < cmd.index('-@')
                assert cmd[cmd.index('-charset') + 1].lower() == 'filename=utf8'
            if func_kind == 'json':
                return types.SimpleNamespace(
                    returncode=0, stdout='[{"SourceFile": "x"}]', stderr='')
            if func_kind == 'sidecar':
                with open(sidecar, 'w') as _fh:
                    _fh.write('xmp')
            return types.SimpleNamespace(returncode=0, stdout='1 files updated', stderr='')

        monkeypatch.setattr(os, 'name', 'nt')
        monkeypatch.setattr(eu.platform, 'system', lambda: 'Windows')
        monkeypatch.setattr(eu, 'get_startupinfo', lambda: None)
        monkeypatch.setattr(eu.subprocess, 'run', fake_run)
        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, 'exiftool.exe'))
        monkeypatch.setattr(eu, '_get_pool', lambda tool_path: None)

        if func_kind == 'json':
            res = eu._run_exiftool_json([target, russian], timeout=5)
            assert res == [{'SourceFile': 'x'}]
        elif func_kind == 'write':
            eu._execute_exiftool('exiftool.exe', ['-DateTimeOriginal=2024:01:02 03:04:05'], target)
            assert calls, '独立写入应调用子进程'
        else:
            eu._run_exiftool_sidecar(['-XMP:GPSLatitude=39.9'], sidecar_out_target, sidecar)
            assert calls

        assert calls and argfile_seen, f'{func_kind}: Windows 独立模式应使用 UTF-8 参数文件'
        # 所有临时参数文件在调用结束后必须已清理
        for af, content in argfile_seen:
            assert not os.path.exists(af), f'临时参数文件未清理: {af}'
            if func_kind == 'json':
                assert 'Фото.jpg' in content and '楼.jpg' in content

    def test_independent_non_windows_keeps_argv_and_uses_devnull(self, monkeypatch, tmp_path):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((list(cmd), dict(kwargs)))
            return types.SimpleNamespace(returncode=0, stdout='[{"FileName": "a.jpg"}]', stderr='')

        monkeypatch.setattr(os, 'name', 'posix')
        monkeypatch.setattr(eu.platform, 'system', lambda: 'Darwin')
        monkeypatch.setattr(eu.subprocess, 'run', fake_run)
        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/usr/local/bin/exiftool'))
        monkeypatch.setattr(eu, '_get_pool', lambda tool_path: None)
        p = os.path.join(str(tmp_path), '中文 a.jpg')
        open(p, 'wb').close()
        eu._run_exiftool_json([p], timeout=5)
        assert len(calls) == 1
        cmd, kwargs = calls[0]
        assert '-@' not in cmd, '非 Windows 保持原有 argv 直传'
        assert p in cmd
        assert kwargs.get('stdin') == subprocess_devnull()
        assert kwargs.get('encoding') == 'utf-8'

    def test_probe_ver_sets_devnull(self, monkeypatch):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(dict(kwargs))
            return types.SimpleNamespace(returncode=0, stdout='13.33', stderr='')

        monkeypatch.setattr(eu.subprocess, 'run', fake_run)
        eu._run_exiftool_probe(['exiftool', '-ver'], None)
        assert calls[0].get('stdin') == subprocess_devnull()

    @pytest.mark.parametrize('code_page,expected_not', [
        (936, 'GB2312'), (932, 'ShiftJIS'), (949, 'KSC'), (950, 'Big5')])
    def test_legacy_retry_charset_names_are_valid_for_exiftool(
            self, monkeypatch, code_page, expected_not):
        seen = []
        monkeypatch.setattr(eu, '_system_codepage', lambda: code_page)
        # stderr 触发老版 Error 分支；retry_command 返回无 Error 结果
        eu._validate_exiftool_result(
            '', 'Error: FileName encoding must be specified', False, '/tmp/a.jpg',
            'exiftool.exe', ['-j', '/tmp/a.jpg'],
            retry_command=lambda name: (seen.append(name) or ('', '')))
        assert seen, '老版 Error: FileName encoding 应触发重试'
        assert seen[0] != expected_not
        # ExifTool 实测认可的内置字符集名集合
        assert seen[0] in {
            'UTF8', 'Latin', 'Latin1', 'Latin2', 'Cyrillic', 'Greek',
            'Turkish', 'Hebrew', 'Arabic', 'Baltic', 'Vietnam', 'Thai'}


def subprocess_devnull():
    import subprocess
    return subprocess.DEVNULL


# ---------------------------------------------------------------------------
# XP-2：spec 使用 SPECPATH
# ---------------------------------------------------------------------------
class TestSpecUsesSpecpath:
    def test_spec_ignores_sys_argv0_and_uses_specpath(self, monkeypatch):
        spec_path = os.path.join(ROOT, 'ImageGeoTagger.spec')
        code = open(spec_path, 'rb').read()

        # 干净检出（CI 等未放置 exiftool/ 的环境）下 spec 会按设计中止构建；
        # 本用例只验证 SPECPATH 解析与 datas 组装，允许无 ExifTool 继续执行。
        monkeypatch.setenv('IGT_ALLOW_NO_EXIFTOOL', '1')

        captured = {}

        class _FakeAnalysis:
            def __init__(self, scripts, **kwargs):
                captured['scripts'] = list(scripts)
                captured['datas'] = list(kwargs.get('datas', []))
                self.scripts = scripts
                self.binaries = []
                self.datas = []
                self.pure = []

        class _DummyObj:
            def __init__(self, *a, **kw):
                pass

        ns = {
            'SPECPATH': ROOT,
            'Analysis': _FakeAnalysis,
            'EXE': _DummyObj,
            'PYZ': _DummyObj,
            'BUNDLE': _DummyObj,
            'TOC': _DummyObj,
        }
        monkeypatch.setattr(
            'sys.argv', ['/nonexistent/python/bin/pyinstaller', 'ImageGeoTagger.spec'])
        exec(compile(code, spec_path, 'exec'), ns)
        assert captured['scripts'][0] == os.path.join(ROOT, '__main__.py')
        dests = [d[1] for d in captured['datas'] if isinstance(d, (list, tuple))]
        assert 'locales' in dests and 'icons' in dests


# ---------------------------------------------------------------------------
# XP-4：Linux / 区分大小写卷判重一致性
# ---------------------------------------------------------------------------
class TestPathExistsCaseSensitivity:
    def test_case_sensitive_volume_matches_real_exists(self, monkeypatch):
        names = ['IMG_1.JPG', 'IMG_2.jpg']
        # 磁盘上仅精确名存在（大小写敏感卷语义）
        monkeypatch.setattr(dt.platform, 'system', lambda: 'Linux')
        # _dir_entries_case_insensitive 在 Windows 宿主上由 os.name == 'nt'
        # 直接判为大小写不敏感，模拟 Linux 需同时把宿主 os.name 置为 posix
        monkeypatch.setattr(dt.os, 'name', 'posix')
        monkeypatch.setattr(dt.os, 'listdir', lambda d: list(names))
        monkeypatch.setattr(dt.os.path, 'exists', lambda p: os.path.basename(p) in names)

        tab = dt.DateTab.__new__(dt.DateTab)
        tab._dir_entries_cache = {}
        cache = {}
        for candidate in ['img_1.jpg', 'IMG_1.JPG', 'IMG_3.JPG']:
            full = os.path.join('/virtual/dir', candidate)
            assert tab._path_exists(full, cache) == tab._path_exists(full, None), candidate
        assert tab._path_exists('/virtual/dir/img_1.jpg', cache) is False

    def test_case_insensitive_volume_matches_real_exists(self, monkeypatch):
        names = ['IMG_1.JPG']
        # 大小写不敏感卷：只要小写名命中则 exists 为 True
        monkeypatch.setattr(dt.platform, 'system', lambda: 'Darwin')
        monkeypatch.setattr(dt.os, 'listdir', lambda d: list(names))
        monkeypatch.setattr(
            dt.os.path, 'exists',
            lambda p: os.path.basename(p).lower() in {n.lower() for n in names})

        tab = dt.DateTab.__new__(dt.DateTab)
        tab._dir_entries_cache = {}
        cache = {}
        for candidate in ['img_1.jpg', 'IMG_1.JPG', 'img_2.jpg']:
            full = os.path.join('/virtual/dir', candidate)
            assert tab._path_exists(full, cache) == tab._path_exists(full, None), candidate
        assert tab._path_exists('/virtual/dir/img_1.jpg', cache) is True

    def test_make_dir_entries_still_two_tuple_for_reserve(self, tmp_path, monkeypatch):
        monkeypatch.setattr(dt.platform, 'system', lambda: 'Linux')
        entry = dt._make_dir_entries(['a.jpg'])
        assert len(entry) == 2
        tab = dt.DateTab.__new__(dt.DateTab)
        cache = {dt._dir_entries_key(str(tmp_path)): (set(entry[0]), set(entry[1]))}
        tab._reserve_target_name(str(tmp_path / 'b.jpg'), cache)
        assert 'b.jpg' in cache[dt._dir_entries_key(str(tmp_path))][0]


# ---------------------------------------------------------------------------
# XP-5：Windows DPI 感知
# ---------------------------------------------------------------------------
class TestWindowsDpiAwareness:
    def test_non_windows_does_not_touch_windll(self, monkeypatch):
        monkeypatch.setattr(pu.platform, 'system', lambda: 'Linux')
        assert pu.enable_dpi_awareness() is False

    def test_windows_per_monitor_v2_first(self, monkeypatch):
        calls = []

        def _pmv2(v):
            calls.append(('pmv2', getattr(v, 'value', v)))
            return 1

        fake_windll = types.SimpleNamespace(
            user32=types.SimpleNamespace(SetProcessDpiAwarenessContext=_pmv2))
        monkeypatch.setattr(pu.platform, 'system', lambda: 'Windows')
        monkeypatch.setattr(ctypes, 'windll', fake_windll, raising=False)
        assert pu.enable_dpi_awareness() is True
        assert calls and calls[0][1] == ctypes.c_void_p(-4).value

    def test_windows_fallback_shcore_then_setprocessdpiaware(self, monkeypatch):
        order = []

        class _U32:
            def SetProcessDpiAwarenessContext(self, v):
                raise OSError('not supported')

            def SetProcessDPIAware(self):
                order.append('legacy')
                return 1

        class _Shcore:
            def SetProcessDpiAwareness(self, v):
                order.append('shcore')
                return 0  # S_OK

        monkeypatch.setattr(pu.platform, 'system', lambda: 'Windows')
        monkeypatch.setattr(ctypes, 'windll', types.SimpleNamespace(
            user32=_U32(), shcore=_Shcore()), raising=False)
        assert pu.enable_dpi_awareness() is True
        assert order[0] == 'shcore'

        # 当 shcore 也不可用时回退到 Vista 兼容的 SetProcessDPIAware
        order.clear()
        monkeypatch.setattr(ctypes, 'windll', types.SimpleNamespace(user32=_U32()), raising=False)
        assert pu.enable_dpi_awareness() is True
        assert 'legacy' in order

    def test_windows_dpi_exceptions_never_raise(self, monkeypatch):
        def _boom(*a, **k):
            raise RuntimeError('api denied')

        fake_ct = types.SimpleNamespace(
            user32=types.SimpleNamespace(
                SetProcessDpiAwarenessContext=_boom, SetProcessDPIAware=_boom),
            shcore=types.SimpleNamespace(SetProcessDpiAwareness=_boom))
        monkeypatch.setattr(pu.platform, 'system', lambda: 'Windows')
        monkeypatch.setattr(ctypes, 'windll', fake_ct, raising=False)
        assert pu.enable_dpi_awareness() is False

    def test_main_calls_dpi_awareness_before_tk_root(self, monkeypatch):
        order = []

        class _FakeRoot:
            def withdraw(self):
                pass

            def mainloop(self):
                pass

        monkeypatch.setattr(main_mod, 'hide_console_window', lambda: None)
        monkeypatch.setattr(main_mod, '_ensure_macos_localized_source_bundle', lambda: None)
        monkeypatch.setattr(main_mod, 'setup_logging', lambda: None)
        monkeypatch.setattr(main_mod, 'purge_backup_cache_async', lambda: None)
        monkeypatch.setattr(main_mod, '_apply_macos_system_dialog_language', lambda: None)
        monkeypatch.setattr(main_mod, 'MainWindow', lambda root: None)
        monkeypatch.setattr(main_mod, '_HAS_DND', False, raising=False)
        monkeypatch.setattr(main_mod.tk, 'Tk', lambda: (order.append('tk'), _FakeRoot())[1])
        monkeypatch.setattr(main_mod, 'enable_dpi_awareness',
                            lambda: (order.append('dpi'), True)[1], raising=False)
        monkeypatch.setattr(pu, 'enable_dpi_awareness',
                            lambda: (order.append('dpi'), True)[1], raising=False)
        monkeypatch.setattr(main_mod, 'load_lang', lambda: None)
        monkeypatch.setattr(main_mod, 'log_exc', lambda *a, **k: None)
        monkeypatch.setattr(main_mod.messagebox, 'showerror', lambda *a, **k: None)
        main_mod.main()
        assert 'dpi' in order and 'tk' in order
        assert order.index('dpi') < order.index('tk'), 'DPI 感知必须在创建 Tk 根窗口前启用'


# ---------------------------------------------------------------------------
# XP-6：回收站标志位与 Windows 保留设备名
# ---------------------------------------------------------------------------
class TestRecycleAndReservedNames:
    def test_windows_shfileoperation_includes_noerrorui_and_com_pairing(self):
        import types as _t
        # 在独立命名空间按 Windows 分支执行模块代码，避免污染 sys.modules
        calls = []

        def _co_init(arg):
            return 1  # S_FALSE：仍需配对 CoUninitialize

        def _co_uninit():
            calls.append('uninit')

        def _shfileop(p):
            op = ctypes.cast(p, ctypes.POINTER(ns['_SHFILEOPSTRUCTW'])).contents
            calls.append(('flags', op.fFlags))
            return 0

        class _ModTypes(_t.SimpleNamespace):
            pass

        fake_windll = types.SimpleNamespace(
            ole32=types.SimpleNamespace(CoInitialize=_co_init, CoUninitialize=_co_uninit),
            shell32=types.SimpleNamespace(SHFileOperationW=_shfileop))
        import builtins
        real_import = builtins.__import__
        ct_proxy = types.SimpleNamespace(
            **{k: getattr(ctypes, k) for k in dir(ctypes) if not k.startswith('__')})
        ct_proxy.windll = fake_windll

        plat_proxy = types.SimpleNamespace(system=lambda: 'Windows')

        def _fake_import(name, *a, **kw):
            if name == 'ctypes':
                return ct_proxy
            if name == 'platform':
                return plat_proxy
            return real_import(name, *a, **kw)
        ns = {'__name__': 'recycle_win_test', 'platform': plat_proxy}
        code = open(os.path.join(ROOT, 'utils', 'recycle_bin.py'), 'rb').read()
        builtins.__import__ = _fake_import
        try:
            exec(compile(code, 'recycle_bin.py', 'exec'), ns)
            ok, failed = ns['_windows_recycle'](
                [os.path.join(ROOT, 'README.md')])
        finally:
            builtins.__import__ = real_import
        assert ok == 1 and failed == [], failed
        flags = next(v for k, v in calls if k == 'flags')
        assert flags & 0x0400, 'SHFileOperationW fFlags 必须包含 _FOF_NOERRORUI(0x0400)'
        assert flags & 0x0040, '仍需保留 _FOF_ALLOWUNDO'
        assert calls.count('uninit') == 1, 'CoInitialize 成功(S_FALSE)必须配对 CoUninitialize'

    @pytest.mark.parametrize('bad', [
        'COM¹.jpg', 'COM².txt', 'COM³', 'LPT¹.log', 'LPT²', 'lpt³.txt'])
    def test_windows_superscript_device_names_rejected(self, bad):
        assert dt._validate_new_filename(bad, system='Windows') != ''

    @pytest.mark.parametrize('good', [
        'COM0.jpg', 'LPT10.x', 'COM⁴.jpg', 'console.log', 'com.txt'])
    def test_windows_non_reserved_similar_names_still_allowed(self, good):
        assert dt._validate_new_filename(good, system='Windows') == ''


# ---------------------------------------------------------------------------
# XP-7：README 文案精确性
# ---------------------------------------------------------------------------
class TestReadmeCrossPlatformDocs:
    def test_readme_bom_and_windows_exiftool_rename_and_pkg_unsigned(self):
        raw = open(os.path.join(ROOT, 'README.md'), 'rb').read()
        assert raw.startswith(b'\xef\xbb\xbf'), 'README.md 必须保留 UTF-8 BOM'
        text = raw.decode('utf-8-sig')
        assert 'exiftool(-k).exe' in text and '重命名' in text
        assert 'shasum -a 256' in text
        assert '安装包本身无数字签名' in text or '安装包未使用开发者证书签名' in text
