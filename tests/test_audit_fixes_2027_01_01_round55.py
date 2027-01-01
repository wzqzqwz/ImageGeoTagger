"""第五十五轮：内置 Perl 运行时回归测试（2027-01-01）

覆盖：
  - get_bundled_perl：识别 exiftool/perl/bin/perl（可执行位/缺失/Windows 跳过）
  - exiftool_command：有内置 Perl 时前缀 [perl, exiftool]，否则 [exiftool]
  - check_exiftool / 常驻进程池 _StayOpenWorker / _execute_exiftool /
    幻灯片内嵌预览读取 均经 exiftool_command 启动
  - 真实内置 Perl 运行时在空环境（env={}）下可独立加载核心模块并运行 ExifTool
"""

import collections
import io
import os
import stat
import subprocess
import sys
import types

import pytest


def _make_layout(tmp_path, perl_exec=True):
    """构造 exiftool/ + exiftool/perl/bin/perl 目录布局"""
    base = tmp_path / 'exiftool'
    (base / 'perl' / 'bin').mkdir(parents=True)
    tool = base / 'exiftool'
    tool.write_text('#!/usr/bin/env perl\n', encoding='utf-8')
    tool.chmod(0o755)
    perl = base / 'perl' / 'bin' / 'perl'
    perl.write_text('#!/bin/sh\n', encoding='utf-8')
    perl.chmod(0o755 if perl_exec else 0o644)
    return str(tool), str(perl)


def test_get_bundled_perl_detects_executable_sibling(tmp_path, monkeypatch):
    from utils import exif_utils as eu
    monkeypatch.setattr(eu.platform, 'system', lambda: 'Darwin')
    tool, perl = _make_layout(tmp_path, perl_exec=True)
    assert eu.get_bundled_perl(tool) == perl


def test_get_bundled_perl_ignores_non_executable_and_missing(
        tmp_path, monkeypatch):
    from utils import exif_utils as eu
    monkeypatch.setattr(eu.platform, 'system', lambda: 'Darwin')
    tool, perl = _make_layout(tmp_path, perl_exec=False)
    # Windows 没有 POSIX 可执行位语义：os.chmod(0o644) 不改变任何东西，
    # os.access(path, os.X_OK) 对存在的文件恒为 True。这里显式模拟 POSIX
    # 语义（仅该 perl 不可执行），使用例在 Windows CI 上同样有效。
    real_access = os.access
    perl_key = os.path.normcase(os.path.abspath(perl))

    def fake_access(path, mode, *args, **kwargs):
        if mode == os.X_OK and \
                os.path.normcase(os.path.abspath(os.fspath(path))) == perl_key:
            return False
        return real_access(path, mode, *args, **kwargs)

    monkeypatch.setattr(eu.os, 'access', fake_access)
    assert eu.get_bundled_perl(tool) is None
    os.remove(perl)
    assert eu.get_bundled_perl(tool) is None
    # exiftool_path=None 时自动调用 get_exiftool_path()；未找到 exiftool 则返回 None
    monkeypatch.setattr(eu, 'get_exiftool_path', lambda: None)
    assert eu.get_bundled_perl(None) is None


def test_get_bundled_perl_skips_windows(tmp_path, monkeypatch):
    from utils import exif_utils as eu
    tool, perl = _make_layout(tmp_path, perl_exec=True)
    monkeypatch.setattr(eu.platform, 'system', lambda: 'Windows')
    assert eu.get_bundled_perl(tool) is None


def test_exiftool_command_prefix_and_plain(tmp_path, monkeypatch):
    from utils import exif_utils as eu
    monkeypatch.setattr(eu.platform, 'system', lambda: 'Darwin')
    tool, perl = _make_layout(tmp_path, perl_exec=True)
    assert eu.exiftool_command(tool, ['-ver']) == [perl, tool, '-ver']
    assert eu.exiftool_command(tool) == [perl, tool]
    # 无内置 perl：退回直接执行 exiftool 脚本（依赖系统 perl / shebang）
    os.remove(perl)
    assert eu.exiftool_command(tool, ['-ver']) == [tool, '-ver']
    assert eu.exiftool_command(tool) == [tool]


def _capture_run(monkeypatch, eu):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((list(cmd), kwargs))
        return types.SimpleNamespace(returncode=0, stdout='', stderr='')

    monkeypatch.setattr(eu.subprocess, 'run', fake_run)
    return calls


def test_check_exiftool_uses_bundled_perl(tmp_path, monkeypatch):
    from utils import exif_utils as eu
    monkeypatch.setattr(eu.platform, 'system', lambda: 'Darwin')
    tool, perl = _make_layout(tmp_path, perl_exec=True)
    monkeypatch.setattr(eu, 'get_exiftool_path', lambda: tool)
    calls = _capture_run(monkeypatch, eu)
    ok, path = eu.check_exiftool()
    assert ok is True and path == tool
    assert calls and calls[0][0] == [perl, tool, '-ver']


def test_execute_exiftool_independent_uses_bundled_perl(tmp_path, monkeypatch):
    from utils import exif_utils as eu
    monkeypatch.setattr(eu.platform, 'system', lambda: 'Darwin')
    tool, perl = _make_layout(tmp_path, perl_exec=True)
    monkeypatch.setattr(eu, '_get_pool', lambda tool_path: None)
    calls = []

    def fake_run(cmd, **kwargs):
        # Windows 下参数经 UTF-8 临时 -@ 参数文件传递（在 finally 中删除），
        # 因此在调用当下把参数文件内容读出，与 argv 合并后再断言。
        argv = list(cmd)
        argfile = []
        if '-@' in argv:
            with open(argv[argv.index('-@') + 1], encoding='utf-8') as fh:
                argfile = fh.read().splitlines()
        calls.append((argv, argfile, kwargs))
        return types.SimpleNamespace(returncode=0, stdout='', stderr='')

    monkeypatch.setattr(eu.subprocess, 'run', fake_run)
    target = tmp_path / 'a.jpg'
    target.write_bytes(b'x')
    eu._execute_exiftool(tool, ['-XMP:Title=x'], str(target))
    assert calls
    argv, argfile, _kwargs = calls[0]
    assert argv[0] == perl
    assert argv[1] == tool
    all_args = argv + argfile
    assert '-overwrite_original' in all_args


def test_stay_open_worker_uses_bundled_perl(tmp_path, monkeypatch):
    from utils import exif_utils as eu
    monkeypatch.setattr(eu.platform, 'system', lambda: 'Darwin')
    tool, perl = _make_layout(tmp_path, perl_exec=True)
    captured = []

    class _FakeProc:
        def __init__(self):
            self.stdin = io.BytesIO()
            self.stdout = io.BytesIO()
            self.stderr = io.BytesIO(b'')

        def kill(self):
            pass

        def wait(self, timeout=None):
            return 0

    def fake_popen(cmd, **kwargs):
        captured.append(list(cmd))
        return _FakeProc()

    monkeypatch.setattr(eu.subprocess, 'Popen', fake_popen)
    w = eu._StayOpenWorker.__new__(eu._StayOpenWorker)
    w.tool_path = tool
    w.code_page = 65001
    w.lock = __import__('threading').Lock()
    w.dead = False
    w._timeout_hit = False
    w._stderr_lines = collections.deque()
    w._stderr_lock = __import__('threading').Lock()
    w._stderr_trimmed = 0
    w._start()
    expected = [perl, tool]
    if os.name == 'nt':
        # Windows 常驻池在 -@ 之前追加文件名编码声明（见 round67 覆盖）
        expected += ['-charset', 'filename=utf8']
    expected += ['-stay_open', 'True', '-@', '-']
    assert captured and captured[0] == expected
    w._stderr_thread.join(timeout=2)


def test_slideshow_preview_uses_bundled_perl(tmp_path, monkeypatch):
    from ui import slideshow as sw
    monkeypatch.setattr(sw, 'get_bundled_perl', None, raising=False)
    import utils.exif_utils as eu
    monkeypatch.setattr(eu.platform, 'system', lambda: 'Darwin')
    tool, perl = _make_layout(tmp_path, perl_exec=True)
    monkeypatch.setattr(sw, 'get_exiftool_cached', lambda: (True, tool))
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return types.SimpleNamespace(returncode=0, stdout=b'', stderr=b'')

    monkeypatch.setattr(sw.subprocess, 'run', fake_run)
    with pytest.raises(RuntimeError):
        sw._decode_via_exiftool_preview(str(tmp_path / 'a.nef'), 100, 100)
    assert calls and all(c[0] == perl and c[1] == tool for c in calls)


def test_bundled_perl_runtime_works_with_clean_env():
    """真实内置 Perl（若已按 README 放置）在空环境下可独立运行并驱动 ExifTool"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    perl = os.path.join(root, 'exiftool', 'perl', 'bin', 'perl')
    tool = os.path.join(root, 'exiftool', 'exiftool')
    if not (os.path.isfile(perl) and os.path.isfile(tool)):
        pytest.skip('未放置内置 Perl 运行时（exiftool/perl/bin/perl）')
    r = subprocess.run(
        [perl, '-e',
         'use strict; use warnings; use Encode; use Fcntl; use POSIX; '
         'use Time::Local; print "core-ok"'],
        capture_output=True, text=True, timeout=30, env={},
        stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stderr
    assert r.stdout == 'core-ok'
    r2 = subprocess.run(
        [perl, tool, '-ver'],
        capture_output=True, text=True, timeout=60, env={},
        stdin=subprocess.DEVNULL)
    assert r2.returncode == 0, r2.stderr
    assert r2.stdout.strip().startswith('13.')
