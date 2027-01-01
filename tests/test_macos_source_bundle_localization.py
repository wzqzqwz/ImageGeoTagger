"""源码运行 macOS 本地化主 bundle 相关的单元测试

覆盖 main._find_macos_app_bundle / _macos_source_app_bundle /
_ensure_macos_localized_source_bundle 的路径查找、跳过条件、首次构建与
execve 重执行参数、签名失败清理等分支。
"""

import os
import plistlib
import subprocess
import types

import main
from utils import app_paths


def _make_app(root, name='Python.app', executable='Python', plist_extra=None):
    app = os.path.join(root, name)
    contents = os.path.join(app, 'Contents')
    macos = os.path.join(contents, 'MacOS')
    os.makedirs(macos, exist_ok=True)
    exe = os.path.join(macos, executable)
    with open(exe, 'w', encoding='utf-8') as f:
        f.write('#!/bin/sh\n')
    info = {
        'CFBundleExecutable': executable,
        'CFBundleIdentifier': 'org.python.python',
    }
    if plist_extra:
        info.update(plist_extra)
    with open(os.path.join(contents, 'Info.plist'), 'wb') as f:
        plistlib.dump(info, f)
    return app


class TestFindMacosAppBundle:
    def test_finds_ancestor_app(self, tmp_path):
        app = _make_app(str(tmp_path))
        exe = os.path.join(app, 'Contents', 'MacOS', 'Python')
        assert main._find_macos_app_bundle(exe) == app

    def test_returns_none_outside_app(self, tmp_path):
        f = tmp_path / 'plain' / 'tool'
        f.parent.mkdir()
        f.write_text('x')
        assert main._find_macos_app_bundle(str(f)) is None

    def test_app_without_contents_is_ignored(self, tmp_path):
        app = tmp_path / 'Broken.app'
        app.mkdir()
        exe = app / 'bin'
        exe.write_text('x')
        assert main._find_macos_app_bundle(str(exe)) is None


class TestMacosSourceAppBundle:
    def test_prefers_bundle_of_executable(self, tmp_path, monkeypatch):
        app = _make_app(str(tmp_path))
        exe = os.path.join(app, 'Contents', 'MacOS', 'Python')
        monkeypatch.setattr(main.sys, 'executable', exe)
        monkeypatch.setattr(main.sys, 'prefix', str(tmp_path / 'prefix'))
        assert main._macos_source_app_bundle() == app

    def test_falls_back_to_framework_python_app(self, tmp_path, monkeypatch):
        prefix = tmp_path / 'fw'
        app = _make_app(str(prefix / 'Resources'), name='Python.app')
        monkeypatch.setattr(main.sys, 'executable', str(tmp_path / 'bin' / 'python3'))
        monkeypatch.setattr(main.sys, 'prefix', str(prefix))
        assert main._macos_source_app_bundle() == app
        assert app == os.path.join(str(prefix), 'Resources', 'Python.app')

    def test_returns_none_when_no_bundle(self, tmp_path, monkeypatch):
        monkeypatch.setattr(main.sys, 'executable', str(tmp_path / 'py'))
        monkeypatch.setattr(main.sys, 'prefix', str(tmp_path / 'prefix'))
        assert main._macos_source_app_bundle() is None


def _fake_sys_darwin(argv=None):
    return types.SimpleNamespace(
        platform='darwin', modules={}, executable='/usr/bin/python3',
        argv=argv or ['main.py', '--flag'],
    )


class TestEnsureLocalizedSourceBundle:
    def _patch_env(self, monkeypatch, tmp_path, src_app):
        fake_sys = _fake_sys_darwin()
        monkeypatch.setattr(main, 'sys', fake_sys)
        monkeypatch.setattr(main, '_macos_source_app_bundle', lambda: src_app)
        monkeypatch.setattr(app_paths, 'app_data_dir', lambda: str(tmp_path / 'data'))
        monkeypatch.delenv(main._MACOS_SOURCE_BUNDLE_ENV, raising=False)
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, '', '')

        monkeypatch.setattr(subprocess, 'run', fake_run)
        return fake_sys, calls

    def test_skip_non_darwin(self, monkeypatch):
        fake = types.SimpleNamespace(
            platform='win32', modules={}, executable='x', argv=['main.py'])
        monkeypatch.setattr(main, 'sys', fake)
        called = []
        monkeypatch.setattr(main, '_macos_source_app_bundle',
                            lambda: called.append(1))
        main._ensure_macos_localized_source_bundle()
        assert called == []

    def test_skip_frozen(self, monkeypatch):
        fake = types.SimpleNamespace(
            platform='darwin', modules={}, executable='x', argv=['main.py'],
            frozen=True)
        monkeypatch.setattr(main, 'sys', fake)
        called = []
        monkeypatch.setattr(main, '_macos_source_app_bundle',
                            lambda: called.append(1))
        main._ensure_macos_localized_source_bundle()
        assert called == []

    def test_skip_when_env_guard_set(self, monkeypatch, tmp_path):
        _fake_sys_darwin_ = _fake_sys_darwin()
        monkeypatch.setattr(main, 'sys', _fake_sys_darwin_)
        monkeypatch.setenv(main._MACOS_SOURCE_BUNDLE_ENV, '1')
        called = []
        monkeypatch.setattr(main, '_macos_source_app_bundle',
                            lambda: called.append(1))
        main._ensure_macos_localized_source_bundle()
        assert called == []

    def test_skip_when_real_pytest_module_present(self, monkeypatch):
        # 真实 sys.modules 里有 pytest，直接调用应立即返回
        called = []
        monkeypatch.setattr(main, '_macos_source_app_bundle',
                            lambda: called.append(1))
        monkeypatch.delenv(main._MACOS_SOURCE_BUNDLE_ENV, raising=False)
        main._ensure_macos_localized_source_bundle()
        assert called == []

    def test_skip_when_source_plist_already_localized(self, monkeypatch, tmp_path):
        app = _make_app(
            str(tmp_path / 'src'), name='Python.app',
            plist_extra={'CFBundleLocalizations': ['zh_CN', 'en']})
        _fake, calls = self._patch_env(monkeypatch, tmp_path, app)
        exe_calls = []
        monkeypatch.setattr(main.os, 'execve',
                            lambda *a: exe_calls.append(a))
        main._ensure_macos_localized_source_bundle()
        assert calls == []
        assert exe_calls == []

    def test_builds_bundle_and_reexecs(self, monkeypatch, tmp_path):
        app = _make_app(str(tmp_path / 'src'), name='Python.app')
        fake_sys, calls = self._patch_env(monkeypatch, tmp_path, app)
        exe_calls = []
        monkeypatch.setattr(main.os, 'execve',
                            lambda path, argv, env: exe_calls.append((path, argv, env)))
        main._ensure_macos_localized_source_bundle()

        dst_app = os.path.join(str(tmp_path / 'data'), 'macos_source_bundle',
                               'ImageGeoTaggerSource.app')
        assert os.path.isdir(dst_app)
        with open(os.path.join(dst_app, 'Contents', 'Info.plist'), 'rb') as f:
            info = plistlib.load(f)
        assert info['CFBundleIdentifier'] == main._MACOS_BUNDLE_ID
        assert info['CFBundleLocalizations'] == ['zh_CN', 'en', 'fr', 'ru', 'es', 'ar']
        assert info['CFBundleDevelopmentRegion'] == 'zh_CN'
        assert info['CFBundleName'] == 'ImageGeoTagger'
        # 已调用 codesign
        assert any(c[:3] == ['codesign', '--force', '--deep'] for c in calls)
        # execve 使用副本包内解释器、带防循环环境变量、保留脚本与参数
        assert len(exe_calls) == 1
        exe_path, argv, env = exe_calls[0]
        assert exe_path == os.path.join(dst_app, 'Contents', 'MacOS', 'Python')
        assert argv == [exe_path, os.path.abspath(main.__file__), '--flag']
        assert env[main._MACOS_SOURCE_BUNDLE_ENV] == '1'
        # 无残留临时目录
        leftovers = [n for n in os.listdir(os.path.dirname(dst_app)) if '.tmp' in n]
        assert leftovers == []

    def test_codesign_failure_cleans_up_and_continues(self, monkeypatch, tmp_path):
        app = _make_app(str(tmp_path / 'src'), name='Python.app')
        fake_sys, _calls = self._patch_env(monkeypatch, tmp_path, app)
        monkeypatch.setattr(
            subprocess, 'run',
            lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, '', 'boom'))
        exe_calls = []
        monkeypatch.setattr(main.os, 'execve',
                            lambda *a: exe_calls.append(a))
        main._ensure_macos_localized_source_bundle()
        assert exe_calls == []
        cache_root = os.path.join(str(tmp_path / 'data'), 'macos_source_bundle')
        # 失败时不应留下目标或临时副本
        if os.path.isdir(cache_root):
            assert os.listdir(cache_root) == []

    def test_exception_is_swallowed(self, monkeypatch, tmp_path):
        # 任何内部异常都不能阻断启动
        monkeypatch.setattr(main, 'sys', _fake_sys_darwin())
        monkeypatch.setattr(main, '_macos_source_app_bundle',
                            lambda: (_ for _ in ()).throw(RuntimeError('x')))
        monkeypatch.delenv(main._MACOS_SOURCE_BUNDLE_ENV, raising=False)
        logged = []
        monkeypatch.setattr(main, 'log_exc', lambda *a, **k: logged.append(a))
        main._ensure_macos_localized_source_bundle()
        assert logged
