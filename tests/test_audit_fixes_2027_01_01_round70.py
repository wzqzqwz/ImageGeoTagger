"""第七十轮全面审核（跨平台专项）确认问题修复回归测试（R70-1～R70-5）

- R70-1：`MainWindow.__init__` 调用 `load_lang()` 会把进程级全局 i18n 状态切到
  系统语言；在英文 runner（GitHub Actions windows-latest / macos-latest）上，
  字母序位于 `test_audit_fixes_2027_01_01_round54.py` 之后的用例会拿到英文文案，
  导致断言中文 UI 文案的 10 个用例失败。修复：
  1) `tests/conftest.py` 增加自动夹具 `_isolate_i18n`，每个用例结束后恢复语言状态；
  2) 相关断言改为与实现同源的 `_()` / `status_text()` 表达式，不再依赖环境语言。
- R70-2：`tests/test_audit_fixes_2026_12_24_round5.py` 的 `_fd_count()` 依赖
  `/proc/self/fd` 或 `/dev/fd`，Windows 上抛 `FileNotFoundError`；修复为无可用
  目录时返回 None 并跳过 fd 差值断言（atexit 断言仍执行）。
- R70-3：`.github/workflows/tests.yml` 在 Linux 上补齐 `python3-tk` 并冒烟
  `import tkinter`，避免工具链缺 tkinter 时大量测试在收集阶段 ImportError。
- R70-4：`main.py` 的 `codesign` 调用补 `errors='replace'`。
- R70-5：测试侧真实子进程调用统一 `stdin=subprocess.DEVNULL`。
"""

import ast
import glob
import importlib.util
import os
import subprocess
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding='utf-8') as fh:
        return fh.read()


def _load_module(rel, name):
    path = os.path.join(ROOT, rel)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# R70-1：i18n 全局状态隔离与语言无关断言
# ---------------------------------------------------------------------------

class TestR70I18nIsolation:
    # 注意：本类两个用例按定义顺序执行，验证自动夹具在用例间恢复语言状态。
    def test_a_language_switch_is_visible_inside_same_test(self):
        from utils import i18n
        i18n.load_lang('en')
        assert i18n.get_language() == 'en'
        assert i18n._('图像拍摄位置') == 'Image Location'
        assert i18n._('图像拍摄位置') != '图像拍摄位置'

    def test_b_language_state_restored_after_previous_test(self):
        """上一个用例切到英文后，自动夹具应已把语言状态恢复为中文。"""
        from utils import i18n
        assert i18n.get_language() == 'zh'
        assert i18n._('图像拍摄位置') == '图像拍摄位置'

    def test_conftest_declares_i18n_isolation_fixture(self):
        src = _read('tests/conftest.py')
        assert 'def _isolate_i18n' in src
        assert 'i18n._CURRENT_LANG' in src and 'i18n._TRANSLATIONS' in src
        assert 'autouse=True' in src

    def test_localized_assertions_hold_under_english(self):
        """强制英文语言包，确认 10 处断言改用同源表达式后在英文下同样成立。"""
        from utils import i18n
        from utils import exif_utils as eu
        from models.media_file import FileStatus, status_text
        from ui.geo_tab import _location_map_label
        from services import scan_result_service as srs

        i18n.load_lang('en')
        try:
            # test_ui_fixes.py:54/93
            assert eu.format_write_error(PermissionError()) == i18n._('没有写入权限')
            assert (i18n._('重命名失败: ') + i18n._('没有写入权限')
                    == 'Rename failed: no write permission')
            # test_coord_utils.py:268
            assert _location_map_label({}) == i18n._('图像拍摄位置')
            # test_date_scan_result_import_export.py:297 / round61.py:443
            status = i18n._('失败: ') + 'reason'
            assert i18n._('失败: ') in status
            assert (i18n._('失败') in status) or (i18n._('错误') in status)
            # round61.py:552
            assert (status_text(FileStatus.FAILED, '=1+1 危险公式')
                    == i18n._('失败: ') + '=1+1 危险公式')
            # test_scan_result_cross_tab_routing.py:138/147/248
            usage = '此文件是「{0}」的扫描结果，请在「{0}」标签页导入'
            msg = str(srs._wrong_tab_scan_result_error(i18n._('日期处理')))
            assert msg == i18n._(usage).format(i18n._('日期处理'))
            # test_cleanup_utils.py:322
            assert i18n._('无法创建写入前备份：') == 'Unable to create a pre-write backup: '
        finally:
            i18n.load_lang('zh')

    def test_hardcoded_chinese_assertions_removed(self):
        """确认 10 处断言不再硬编码中文文案（避免再次依赖环境语言）。"""
        assert "== '重命名失败: 没有写入权限'" not in _read('tests/test_ui_fixes.py')
        assert "== '图像拍摄位置'" not in _read('tests/test_coord_utils.py')
        assert "'失败' in tab.status_var.get()" not in _read(
            'tests/test_date_scan_result_import_export.py')
        routing = _read('tests/test_scan_result_cross_tab_routing.py')
        assert "'导入' in msg" not in routing
        assert "'导入' in text" not in routing
        r61 = _read('tests/test_audit_fixes_2027_01_01_round61.py')
        assert "'失败' in tab.status_var.get() or '错误'" not in r61
        assert "== '失败: =1+1 危险公式'" not in r61
        assert "match='无法创建写入前备份'" not in _read('tests/test_cleanup_utils.py')


# ---------------------------------------------------------------------------
# R70-2：_fd_count 在无 /proc/self/fd 与 /dev/fd 的平台返回 None
# ---------------------------------------------------------------------------

class TestR70FdCountPortable:
    def test_fd_count_returns_none_when_no_fd_dir(self, monkeypatch):
        m = _load_module('tests/test_audit_fixes_2026_12_24_round5.py',
                         'round5_fd_probe')
        monkeypatch.setattr(m.os.path, 'isdir', lambda p: False)

        def boom(p):
            raise FileNotFoundError(3, 'The system cannot find the path specified', p)

        monkeypatch.setattr(m.os, 'listdir', boom)
        assert m._fd_count() is None

    def test_fd_count_returns_int_on_posix_like(self, monkeypatch):
        m = _load_module('tests/test_audit_fixes_2026_12_24_round5.py',
                         'round5_fd_probe2')
        monkeypatch.setattr(m.os.path, 'isdir', lambda p: p == '/dev/fd')
        monkeypatch.setattr(m.os, 'listdir', lambda p: [0, 1, 2])
        assert m._fd_count() == 3

    def test_pool_leak_test_guards_fd_assertion(self):
        src = _read('tests/test_audit_fixes_2026_12_24_round5.py')
        assert 'if base_fd is not None and after_fd is not None:' in src


# ---------------------------------------------------------------------------
# R70-3 / R70-4 / R70-5：CI 配置、codesign 解码与测试子进程 stdin
# ---------------------------------------------------------------------------

class TestR70CiAndHygiene:
    def test_workflow_installs_tk_on_linux_and_smokes(self):
        wf = _read('.github/workflows/tests.yml')
        assert 'python3-tk' in wf
        assert 'libtcl8.6' in wf and 'libtk8.6' in wf
        assert 'import tkinter' in wf
        assert "runner.os == 'Linux'" in wf

    def test_main_codesign_uses_errors_replace(self):
        src = _read('main.py')
        start = src.index("['codesign', '--force'")
        seg = src[start:start + 400]
        call_text = seg[:seg.index(')\n')]
        assert "errors='replace'" in call_text
        assert 'stdin=subprocess.DEVNULL' in call_text

    def test_all_test_subprocess_calls_close_stdin(self):
        """源码级兜底：tests/ 下所有 subprocess.run/Popen 均显式传 stdin。"""
        bad = []
        for path in sorted(glob.glob(os.path.join(ROOT, 'tests', '*.py'))):
            tree = ast.parse(_read(os.path.relpath(path, ROOT)), path)
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr in ('run', 'Popen')
                        and isinstance(node.func.value, ast.Name)
                        and node.func.value.id == 'subprocess'):
                    kws = {k.arg for k in node.keywords}
                    if 'stdin' not in kws and None not in kws:
                        bad.append(f'{os.path.relpath(path, ROOT)}:{node.lineno}')
        assert bad == [], f'缺少 stdin=subprocess.DEVNULL 的测试子进程调用: {bad}'


# ---------------------------------------------------------------------------
# 打包补丁：源码包必须收录 .gitattributes 与 .github/workflows/tests.yml
# ---------------------------------------------------------------------------

class TestSrcArchiveIncludesRepoConfig:
    """round57/69/70 的测试会读取 .gitattributes 与 .github/workflows/tests.yml；
    源码包若漏收这两个文件，从源码包内运行测试会失败。"""

    def test_src_archive_includes_gitattributes_and_ci_workflow(self, tmp_path):
        root = tmp_path / 'src_root'
        (root / '.github' / 'workflows').mkdir(parents=True)
        (root / 'ui').mkdir()
        (root / '__init__.py').write_text('__version__ = "9.9.9"\n', encoding='utf-8')
        (root / '.gitattributes').write_text('* text=auto eol=lf\n', encoding='utf-8')
        (root / '.github' / 'workflows' / 'tests.yml').write_text(
            'name: tests\n', encoding='utf-8')
        (root / '.github' / '.DS_Store').write_bytes(b'\x00')
        (root / 'ui' / 'sample.py').write_text('x = 1\n', encoding='utf-8')

        script = os.path.join(ROOT, 'scripts', 'build_src_archive.py')
        spec = importlib.util.spec_from_file_location('build_src_archive_r70', script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        names = set(mod.collect_source_files(str(root)))
        assert '.gitattributes' in names
        assert '.github/workflows/tests.yml' in names
        assert not any(n.endswith('.DS_Store') for n in names)
        assert 'ui/sample.py' in names

    def test_real_repo_archive_collects_repo_config(self):
        script = os.path.join(ROOT, 'scripts', 'build_src_archive.py')
        spec = importlib.util.spec_from_file_location('build_src_archive_r70_real', script)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        names = set(mod.collect_source_files(ROOT))
        assert '.gitattributes' in names
        assert '.github/workflows/tests.yml' in names
        assert not any('/.git/' in n for n in names)


# ---------------------------------------------------------------------------
# 打包后补丁：Windows 常驻池终止需连子进程树（shim 场景）+ 关流防死锁
# ---------------------------------------------------------------------------

class TestWindowsKillTreeAndCloseGuard:
    @staticmethod
    def _make_worker(eu, proc):
        w = eu._StayOpenWorker.__new__(eu._StayOpenWorker)
        w.proc = proc
        return w

    def test_kill_on_windows_taskkills_tree_before_killing_wrapper(self, monkeypatch):
        import utils.exif_utils as eu
        events = []

        def fake_run(cmd, **kw):
            events.append(('taskkill', list(cmd), kw))

        monkeypatch.setattr(eu.os, 'name', 'nt')
        monkeypatch.setattr(eu.subprocess, 'run', fake_run)
        closed = []
        proc = types.SimpleNamespace(
            pid=4242,
            poll=lambda: None,
            kill=lambda: events.append(('kill',)),
            wait=lambda timeout=None: events.append(('wait', timeout)) or 0,
            stdin=types.SimpleNamespace(close=lambda: closed.append('stdin')),
            stdout=types.SimpleNamespace(close=lambda: closed.append('stdout')),
            stderr=types.SimpleNamespace(close=lambda: closed.append('stderr')),
        )
        w = self._make_worker(eu, proc)
        w._kill(proc)
        assert [e[0] for e in events[:3]] == ['taskkill', 'kill', 'wait'], events
        cmd, kw = events[0][1], events[0][2]
        assert cmd[:4] == ['taskkill', '/F', '/T', '/PID']
        assert cmd[4] == '4242'
        assert kw.get('stdin') is subprocess.DEVNULL
        assert sorted(closed) == ['stderr', 'stdin', 'stdout']
        assert w.proc is None

    def test_kill_skips_stream_close_when_process_still_alive(self, monkeypatch):
        import utils.exif_utils as eu
        monkeypatch.setattr(eu.os, 'name', 'nt')
        monkeypatch.setattr(eu.subprocess, 'run', lambda *a, **kw: None)
        closed = []

        def boom():
            closed.append('closed')
            raise AssertionError('进程未退出时不得关闭管道（Windows 会与阻塞读互锁）')

        def wait(timeout=None):
            raise subprocess.TimeoutExpired('exiftool', timeout)

        proc = types.SimpleNamespace(
            pid=99,
            poll=lambda: None,
            kill=lambda: None,
            wait=wait,
            stdin=types.SimpleNamespace(close=boom),
            stdout=types.SimpleNamespace(close=boom),
            stderr=types.SimpleNamespace(close=boom),
        )
        w = self._make_worker(eu, proc)
        w._kill(proc)
        assert closed == []
        assert w.proc is None

    def test_kill_does_not_block_when_stream_close_hangs(self, monkeypatch):
        import threading as _threading
        import time as _time
        import utils.exif_utils as eu
        monkeypatch.setattr(eu.os, 'name', 'nt')
        monkeypatch.setattr(eu.subprocess, 'run', lambda *a, **kw: None)
        release = _threading.Event()
        closed = []

        def blocking_close():
            closed.append('close')
            release.wait(5)

        proc = types.SimpleNamespace(
            pid=7,
            poll=lambda: None,
            kill=lambda: None,
            wait=lambda timeout=None: 0,
            stdin=types.SimpleNamespace(close=blocking_close),
            stdout=types.SimpleNamespace(close=blocking_close),
            stderr=types.SimpleNamespace(close=blocking_close),
        )
        w = self._make_worker(eu, proc)
        t0 = _time.monotonic()
        try:
            w._kill(proc)
            elapsed = _time.monotonic() - t0
        finally:
            release.set()
        assert elapsed < 4.0, f'关闭管道阻塞超过 4 秒（elapsed={elapsed:.1f}s）'
        assert w.proc is None


def test_workflow_guards_against_hanging_jobs():
    """CI 必须防止阻塞型用例让 job 无限挂起（Windows 管道死锁曾导致 15+ 分钟挂起）。"""
    wf = _read('.github/workflows/tests.yml')
    assert 'timeout-minutes: 30' in wf
    assert 'pytest-timeout' in wf
    assert '--timeout-method=thread' in wf
