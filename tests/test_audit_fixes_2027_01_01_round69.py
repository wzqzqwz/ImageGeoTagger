"""第六十九轮全面审核（跨平台专项）确认问题的回归测试（R69-1～R69-6）

- R69-1：Windows 上 relocate_scan_result_paths 对跨挂载点记录（不同盘符 /
  盘符与 UNC 互跨 / 相对 source_folder）的 os.path.relpath 抛 ValueError，
  导致 .igtscan 导入整体失败；修复后安全跳过该类记录。
- R69-2：Windows 无可执行位语义（os.access(X_OK) 恒 True），内置 Perl 测试
  改为显式模拟 POSIX 语义；Windows 平台直接跳过内置 Perl。
- R69-3：round58 内存探针脚本在 Windows 无 resource 模块，改用 psapi。
- R69-4：.gitattributes 强制 *.sh 以 LF 检出；bash 语法检查按 LF 规范化。
- R69-5：平台相关 subprocess.run 统一 stdin=subprocess.DEVNULL。
- R69-6：CI 矩阵补充 ubuntu-latest 与 Linux ExifTool 安装。
"""

import ntpath
import os
import subprocess
import types

import pytest


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read_repo(rel):
    with open(os.path.join(ROOT, rel), encoding='utf-8') as fh:
        return fh.read()


def _fake_win_os():
    """模拟 Windows 路径语义的 os 替身：os.path=ntpath，listdir 抛 OSError。

    本机为 POSIX，posixpath.relpath 不做挂载点检查，必须换 ntpath 才能复现
    Windows 的 ValueError。"""
    def _listdir(_d):
        raise OSError('not a directory in simulation')

    return types.SimpleNamespace(path=ntpath, listdir=_listdir, sep='\\')


# ---------------------------------------------------------------------------
# R69-1：relocate_scan_result_paths 跨挂载点 ValueError 防护
# ---------------------------------------------------------------------------

def test_r69_1_relocate_skips_cross_drive_record_on_windows(monkeypatch, tmp_path):
    from services import scan_result_service as srs
    monkeypatch.setattr(srs, 'os', _fake_win_os())
    scan = str(tmp_path / 'moved.igtscan')
    paths = ['C:\\Photos\\a.jpg', 'D:\\Archive\\b.jpg']
    out, info = srs.relocate_scan_result_paths(paths, 'C:\\Photos', scan)
    assert out == paths
    assert info['rebased_count'] == 0
    # 同盘符记录进入 rel_map（计入 stale）；跨盘符记录被安全跳过、不抛 ValueError
    assert info['stale_count'] == 1


def test_r69_1_relocate_skips_unc_and_relative_source_on_windows(
        monkeypatch, tmp_path):
    from services import scan_result_service as srs
    monkeypatch.setattr(srs, 'os', _fake_win_os())
    scan = str(tmp_path / 'moved.igtscan')
    paths = ['C:\\Photos\\a.jpg']
    # 盘符记录 vs UNC source_folder：ntpath.relpath 抛 ValueError
    out, info = srs.relocate_scan_result_paths(paths, '\\\\nas\\share\\Photos', scan)
    assert out == paths
    assert info['rebased_count'] == 0 and info['stale_count'] == 0
    # 绝对记录 vs 相对 source_folder：挂载点 '' 与 'C:' 不同同样抛 ValueError
    out2, info2 = srs.relocate_scan_result_paths(paths, 'Photos', scan)
    assert out2 == paths
    assert info2['rebased_count'] == 0 and info2['stale_count'] == 0


def test_r69_1_ntpath_relpath_really_raises_for_cross_mount():
    """确认前置条件：ntpath.relpath 跨挂载点抛 ValueError（POSIX 不抛）"""
    with pytest.raises(ValueError):
        ntpath.relpath('D:\\Archive\\b.jpg', 'C:\\Photos')
    with pytest.raises(ValueError):
        ntpath.relpath('C:\\Photos\\a.jpg', 'Photos')
    # 同盘符（含大小写差异）正常返回相对路径
    assert ntpath.relpath('C:\\Photos\\a.jpg', 'c:\\photos') == 'a.jpg'


# ---------------------------------------------------------------------------
# R69-2：Windows 无可执行位语义下的内置 Perl 判定
# ---------------------------------------------------------------------------

def test_r69_2_windows_skips_bundled_perl_even_when_access_true(
        tmp_path, monkeypatch):
    from utils import exif_utils as eu
    base = tmp_path / 'exiftool'
    (base / 'perl' / 'bin').mkdir(parents=True)
    tool = base / 'exiftool'
    tool.write_text('#!/usr/bin/env perl\n', encoding='utf-8')
    perl = base / 'perl' / 'bin' / 'perl'
    perl.write_text('#!/bin/sh\n', encoding='utf-8')
    # 模拟 Windows：os.access(X_OK) 对存在的文件恒为 True
    monkeypatch.setattr(eu.platform, 'system', lambda: 'Windows')
    monkeypatch.setattr(eu.os, 'access', lambda p, m, *a, **k: True)
    assert eu.get_bundled_perl(str(tool)) is None


# ---------------------------------------------------------------------------
# R69-3：round58 探针脚本不再顶层 import resource
# ---------------------------------------------------------------------------

def test_r69_3_probe_script_has_no_unconditional_resource_import():
    text = _read_repo('tests/test_audit_fixes_2027_01_01_round58.py')
    assert 'import resource, struct' not in text
    # resource 仅在非 Windows 分支内导入；Windows 走 psapi 分支
    assert "if sys.platform == 'win32':" in text
    assert 'GetProcessMemoryInfo' in text
    assert text.count('import resource') == 1


# ---------------------------------------------------------------------------
# R69-4：.gitattributes 与 bash 语法检查的换行规范化
# ---------------------------------------------------------------------------

def test_r69_4_gitattributes_forces_lf_for_shell_scripts():
    ga = _read_repo('.gitattributes')
    assert '*.sh text eol=lf' in ga
    assert '*.py text eol=lf' in ga
    assert '*.png binary' in ga


@pytest.mark.skipif(os.name == 'nt',
                    reason='Windows 上 PATH 中的 bash 常为 WSL 存根，无法用于 bash -n 校验')
def test_r69_4_crlf_script_fails_but_normalized_passes(tmp_path):
    text = _read_repo('scripts/build_macos_pkg.sh').replace('\r\n', '\n')
    crlf = text.replace('\n', '\r\n')
    bad = tmp_path / 'crlf.sh'
    with open(bad, 'w', encoding='utf-8', newline='') as fh:
        fh.write(crlf)
    r_bad = subprocess.run(
        ['bash', '-n', str(bad)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        stdin=subprocess.DEVNULL)
    if os.name != 'nt':
        # 复现 R69-4 前提：CRLF 脚本在 bash -n 下语法报错
        assert r_bad.returncode != 0
    good = tmp_path / 'lf.sh'
    with open(good, 'w', encoding='utf-8', newline='\n') as fh:
        fh.write(crlf.replace('\r\n', '\n'))
    r_good = subprocess.run(
        ['bash', '-n', str(good)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        stdin=subprocess.DEVNULL)
    assert r_good.returncode == 0, r_good.stderr


# ---------------------------------------------------------------------------
# R69-5：平台相关 subprocess.run 统一关闭 stdin
# ---------------------------------------------------------------------------

def test_r69_5_platform_utils_subprocesses_close_stdin(monkeypatch, tmp_path):
    import utils.platform_utils as pu
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((list(cmd), kwargs))
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(pu.subprocess, 'run', fake_run)
    target = tmp_path / 'a.jpg'
    target.write_bytes(b'x')
    for system in ('Darwin', 'Linux'):
        monkeypatch.setattr(pu.platform, 'system', lambda s=system: s)
        pu.open_file_with_system(str(target))
    for system in ('Darwin', 'Linux', 'Windows'):
        monkeypatch.setattr(pu.platform, 'system', lambda s=system: s)
        pu.show_file_in_explorer(str(target))
    assert len(calls) == 5
    assert all(kw.get('stdin') is subprocess.DEVNULL for _cmd, kw in calls)


def test_r69_5_recycle_bin_subprocesses_close_stdin(monkeypatch, tmp_path):
    import utils.recycle_bin as rb
    f = tmp_path / 'a.jpg'
    f.write_text('x', encoding='utf-8')
    monkeypatch.setattr(
        rb.shutil, 'which',
        lambda n: '/usr/bin/' + n if n in ('gio', 'trash-put') else None)
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((list(cmd), kwargs))
        return types.SimpleNamespace(returncode=1, stdout='', stderr='err')

    monkeypatch.setattr(rb.subprocess, 'run', fake_run)
    rb._linux_trash([str(f)])
    assert len(calls) == 2
    assert all(kw.get('stdin') is subprocess.DEVNULL for _cmd, kw in calls)


def test_r69_5_i18n_defaults_read_closes_stdin(monkeypatch):
    import utils.i18n as i18n
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((list(cmd), kwargs))
        return types.SimpleNamespace(returncode=1, stdout='', stderr='')

    monkeypatch.setattr(i18n.sys, 'platform', 'darwin')
    monkeypatch.setattr(i18n.locale, 'getlocale', lambda *a, **k: (None, None))
    monkeypatch.setattr(subprocess, 'run', fake_run)
    for var in ('LC_ALL', 'LC_MESSAGES', 'LANG', 'LANGUAGE'):
        monkeypatch.delenv(var, raising=False)
    assert i18n._detect_system_lang() == 'en'
    assert calls and calls[0][0][0] == 'defaults'
    assert calls[0][1].get('stdin') is subprocess.DEVNULL


def test_r69_5_main_macos_language_defaults_write_closes_stdin(monkeypatch):
    import main as main_mod
    import utils.i18n as i18n_mod
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((list(cmd), kwargs))
        return types.SimpleNamespace(returncode=0, stderr='')

    monkeypatch.setattr(main_mod.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(main_mod, 'load_lang', lambda: None)
    monkeypatch.setattr(i18n_mod, 'get_language', lambda: 'zh')
    monkeypatch.setattr(subprocess, 'run', fake_run)
    main_mod._apply_macos_system_dialog_language()
    assert calls and calls[0][0][:2] == ['defaults', 'write']
    assert calls[0][1].get('stdin') is subprocess.DEVNULL


def test_r69_5_source_has_no_platform_subprocess_without_devnull():
    """源码级兜底：四个平台子进程调用点均显式 stdin=subprocess.DEVNULL"""
    assert _read_repo('main.py').count('stdin=subprocess.DEVNULL') >= 2
    assert _read_repo('utils/i18n.py').count('stdin=subprocess.DEVNULL') >= 1
    assert _read_repo('utils/platform_utils.py').count(
        'stdin=subprocess.DEVNULL') >= 5
    assert _read_repo('utils/recycle_bin.py').count(
        'stdin=subprocess.DEVNULL') >= 2


# ---------------------------------------------------------------------------
# R69-6：CI 矩阵覆盖 Linux 并安装 ExifTool
# ---------------------------------------------------------------------------

def test_r69_6_ci_matrix_covers_linux_and_installs_exiftool():
    wf = _read_repo('.github/workflows/tests.yml')
    assert 'windows-latest' in wf and 'macos-latest' in wf
    assert 'ubuntu-22.04' in wf
    assert 'libimage-exiftool-perl' in wf
    assert "runner.os == 'Linux'" in wf
