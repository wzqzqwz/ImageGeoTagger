"""第七十五轮全面审核问题修复回归测试

覆盖审核报告_2027-01-02_第七十五轮.md 中确认的问题与低风险观察项：
- A75-1：ui/results_window.py 未使用导入导致业务模块 pyflakes 失败；
- A75-2：CI macOS 未构建内置 Perl 且上传门禁不校验内置 Perl / LSMinimumSystemVersion；
- A75-3：Linux open_file_with_system 使用 stderr=PIPE 等待孙进程关闭写端导致超时；
- A75-4：删除失败原因把 PermissionError / OSError 字符串包成普通 Exception 丢失
  errno/类型分类，非中文「（其余失败详见日志）」带前导空格，大批量失败未提前截断；
- A75-5：旧版无设置字段 .igtscan 全为 SKIPPED 时 infer_date_scan_options 推断不出
  rename_file，导入后全部变成 PARSE_FAILED；
- A75-6：_path_exists 对预填（含 provisional）目录缓存契约注释误导，需明确零 listdir
  与不消除 provisional 标记的契约；
- A75-7：README 日期页 .igtscan 描述与实现矛盾，版本号未随修复推进；
- O1：_StayOpenWorker._kill 在 Windows 调用 taskkill 未隐藏控制台窗口。
"""

import errno
import glob
import importlib.util
import json
import os
import plistlib
import re
import subprocess
import sys
import time
import zipfile

import pytest

import services.scan_result_service as srs
import ui.date_tab as dt_mod
import ui.dialogs as dialogs_mod
import utils.exif_utils as exif_utils
import utils.i18n as i18n
import utils.platform_utils as pu
from models.media_file import FileStatus

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_module(name, rel_path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel_path))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _load_round73_helpers():
    return _load_module(
        '_round73_test_helpers',
        'tests/test_audit_fixes_2027_01_02_round73.py')


def _make_fake_app_tree(app_dir, minos='11.0', marker=True, exec_name='ImageGeoTagger'):
    macos_dir = os.path.join(app_dir, 'Contents', 'MacOS')
    os.makedirs(macos_dir, exist_ok=True)
    with open(os.path.join(app_dir, 'Contents', 'Info.plist'), 'wb') as f:
        f.write(plistlib.dumps({
            'CFBundleExecutable': exec_name,
            'CFBundleShortVersionString': '3.1.70',
            'LSMinimumSystemVersion': minos,
        }))
    bin_data = b'MZ' + b'\x00' * 32
    if marker:
        bin_data += b'exiftool/perl/bin/perl' + b'\x00' * 16
    with open(os.path.join(macos_dir, exec_name), 'wb') as f:
        f.write(bin_data)


# ---------------------------------------------------------------------------
# A75-1：pyflakes 业务模块门禁
# ---------------------------------------------------------------------------

def test_business_modules_pyflakes_clean():
    patterns = [
        'main.py', '__main__.py', '__init__.py', 'config.py',
        'ui/*.py', 'utils/*.py', 'services/*.py', 'models/*.py',
    ]
    files = []
    for pat in patterns:
        files.extend(sorted(glob.glob(os.path.join(ROOT, pat))))
    files = sorted(set(files))
    assert files
    try:
        __import__('pyflakes')
    except ImportError:
        pytest.skip('pyflakes not installed')
    proc = subprocess.run(
        [sys.executable, '-m', 'pyflakes'] + files,
        cwd=ROOT, capture_output=True, text=True, timeout=60,
        stdin=subprocess.DEVNULL)
    assert proc.returncode == 0, f'pyflakes failed:\n{proc.stdout}\n{proc.stderr}'


# ---------------------------------------------------------------------------
# A75-3：Linux xdg-open stderr 重定向到临时普通文件，不等孙进程 EOF
# ---------------------------------------------------------------------------

@pytest.mark.skipif(os.name == 'nt', reason='POSIX shell xdg-open 桩仅在非 Windows 宿主直接执行')
def test_linux_open_file_stderr_not_pipe_and_survives_background_grandchild(
        tmp_path, monkeypatch):
    monkeypatch.setattr(pu.platform, 'system', lambda: 'Linux')
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    script = bindir / 'xdg-open'
    # 孙进程 sleep 8 继承 stderr 写端；主 xdg-open 立即退出 0。
    # 若 stderr 是 PIPE，subprocess.run(timeout=5) 会等满 5 秒并抛 TimeoutExpired。
    script.write_text('#!/bin/sh\n(sleep 8) &\nexit 0\n', encoding='utf-8')
    script.chmod(0o755)
    monkeypatch.setenv('PATH', str(bindir) + os.pathsep + os.environ.get('PATH', ''))
    target = tmp_path / 'photo.jpg'
    target.write_bytes(b'x')

    t0 = time.monotonic()
    pu.open_file_with_system(str(target))
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0, f'open_file_with_system blocked on grandchild pipe: {elapsed:.2f}s'


def test_linux_open_file_stderr_unit_and_error_log(tmp_path, monkeypatch):
    monkeypatch.setattr(pu.platform, 'system', lambda: 'Linux')
    target = tmp_path / 'photo.jpg'
    target.write_bytes(b'x')
    captured = {}

    def fake_run(cmd, **kw):
        captured.update(kw)
        err = kw.get('stderr')
        if hasattr(err, 'write'):
            try:
                err.write(b'xdg-open custom failure\n')
            except TypeError:
                err.write('xdg-open custom failure\n')
        return subprocess.CompletedProcess(cmd, 3, stderr=None)

    monkeypatch.setattr(pu.subprocess, 'run', fake_run)
    logs = []
    monkeypatch.setattr(pu, 'log_warning', lambda m: logs.append(m))
    with pytest.raises(Exception) as ei:
        pu.open_file_with_system(str(target))
    assert captured.get('stderr') is not subprocess.PIPE
    assert not str(ei.value).endswith('打开文件超时')
    assert logs and 'xdg-open custom failure' in logs[0]


# ---------------------------------------------------------------------------
# A75-4 + O2：删除失败原因分类、非中文前导空格与提前截断
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('lang', ['zh', 'en', 'fr', 'ru', 'es', 'ar'])
def test_delete_failure_preserves_errno_and_exception_classification(lang):
    i18n.load_lang(lang)
    perm_err = PermissionError(errno.EACCES, 'Permission denied', '/secret/path/a.jpg')
    perm_str = f'[Errno {errno.EACCES}] Permission denied: /secret/path/a.jpg'
    space_str = f'[Errno {errno.ENOSPC}] No space left on device'
    enoent_str = f'[Errno {errno.ENOENT}] No such file or directory: /secret/path/b.jpg'
    failed = [
        ('/secret/path/a.jpg', perm_err),
        ('/secret/path/b.jpg', perm_str),
        ('/secret/path/c.jpg', space_str),
        ('/secret/path/d.jpg', enoent_str),
    ]
    lines = dialogs_mod.format_delete_failure_lines(failed, limit=10)
    expected_perm = _('zh', lang, '没有写入权限')
    expected_space = _('zh', lang, '磁盘空间不足')
    expected_missing_part = _('zh', lang, '文件已被移动或删除: ')
    assert expected_perm in lines[0] and expected_perm in lines[1]
    assert expected_space in lines[2]
    assert lines[3].startswith('d.jpg - ')
    assert expected_missing_part.strip() in lines[3] or _('zh', lang, '文件不存在') in lines[3]
    for line in lines:
        assert 'Errno' not in line and '/secret/path' not in line


def _(unused_first, lang, key):  # 简洁取指定语言译文辅助
    with open(os.path.join(ROOT, 'locales', f'{lang}.json'), encoding='utf-8') as f:
        data = json.load(f)
    return data.get(key, key)


@pytest.mark.parametrize('lang', ['en', 'fr', 'ru', 'es', 'ar'])
def test_delete_failure_overflow_line_has_no_leading_space_in_other_languages(lang):
    i18n.load_lang(lang)
    lines = dialogs_mod.format_delete_failure_lines(
        [(f'/x/f{i}.jpg', f'reason{i}') for i in range(10)])
    overflow = lines[-1]
    assert overflow == overflow.strip(), f'{lang} overflow line has whitespace: {overflow!r}'
    assert overflow != ''


def test_delete_failure_large_list_stops_formatting_early(monkeypatch):
    calls = []
    real = dialogs_mod.format_write_error

    def counting(err, path=None, *a, **k):
        calls.append(1)
        return real(err, path, *a, **k)

    monkeypatch.setattr(dialogs_mod, 'format_write_error', counting)
    failed = [(f'/x/f{i}.jpg', 'same reason') for i in range(5000)]
    lines = dialogs_mod.format_delete_failure_lines(failed)
    assert len(lines) == 2
    assert len(calls) <= 30, f'format_write_error called {len(calls)} times for 5000 items'

    calls.clear()
    distinct = [(f'/x/f{i}.jpg', f'自定义失败原因{i}') for i in range(5000)]
    lines = dialogs_mod.format_delete_failure_lines(distinct)
    assert len(lines) == 3
    assert lines[0].startswith('f0.jpg - ') and lines[1].startswith('f1.jpg - ')
    assert len(calls) <= 30


# ---------------------------------------------------------------------------
# A75-5：旧版全 SKIPPED .igtscan 推断 rename_file 并端到端导入保持 SKIPPED
# ---------------------------------------------------------------------------

def test_infer_legacy_all_skipped_without_exif_date_restores_rename_mode():
    records = [
        {'path': f'/p/IMG_{i}.jpg', 'filename': f'IMG_{i}.jpg',
         'original_date': None, 'new_date': None,
         'status': FileStatus.SKIPPED, 'file_size': 1}
        for i in range(3)
    ]
    info = srs.infer_date_scan_options(records)
    assert info['operation_mode'] == 'rename_file'


def test_infer_legacy_all_skipped_with_filename_date_sets_skip_option():
    records = [
        {'path': '/p/2024-01-01.jpg', 'filename': '2024-01-01.jpg',
         'original_date': '2023-05-06 10:00:00', 'new_date': '2024-01-01 00:00:00',
         'status': FileStatus.SKIPPED, 'file_size': 1},
    ]
    info = srs.infer_date_scan_options(records)
    assert info['operation_mode'] == 'rename_file'
    assert info['skip_files_with_date'] is True


def test_infer_skipped_ambiguous_or_manual_does_not_guess_rename():
    # 处理阶段保护备份产生的 SKIPPED（有 original_date、无 new_date）保守不误判
    ambiguous = [
        {'path': '/p/a.jpg', 'filename': 'a.jpg',
         'original_date': '2024-01-01 10:00:00', 'new_date': None,
         'status': FileStatus.SKIPPED},
    ]
    assert srs.infer_date_scan_options(ambiguous)['operation_mode'] is None
    # 手动编辑记录即使残留 SKIPPED 字符串也不参与推断
    manual = [
        dict(ambiguous[0], original_date=None, manual_edit_date=True),
    ]
    assert srs.infer_date_scan_options(manual)['operation_mode'] is None


def test_legacy_all_skipped_import_end_to_end_restores_mode_and_skipped_status(
        tmp_path, monkeypatch):
    helpers = _load_round73_helpers()
    rows = [
        {'path': str(tmp_path / f'IMG_{i:04d}.jpg'),
         'filename': f'IMG_{i:04d}.jpg',
         'original_date': None, 'new_date': None,
         'status': FileStatus.SKIPPED, 'file_size': 10}
        for i in range(3)
    ]
    out = tmp_path / 'legacy_skipped.igtscan'
    # 显式传 None 模拟旧版文件没有导出设置字段
    srs.export_date_scan_result(
        str(out), rows, source_folder=str(tmp_path),
        operation_mode=None, skip_files_with_date=None, skip_existing=None,
        rename_prefix=None, rename_suffix=None)

    queued = []
    tab = helpers._make_tab(
        tmp_path, mode='change_date', post_to_ui=lambda fn: queued.append(fn))
    tab._finish_scan_import_ui = lambda: None
    tab.app.release_processing = lambda: None
    monkeypatch.setattr(dt_mod.messagebox, 'showinfo', lambda *a, **k: None)
    monkeypatch.setattr(dt_mod.messagebox, 'showerror', lambda *a, **k: None)
    monkeypatch.setattr(dt_mod.messagebox, 'showwarning', lambda *a, **k: None)

    tab._import_scan_result_thread(str(out), 'change_date', True, True,
                                   infer_legacy=True)
    assert queued, f'import failed to queue apply callback: {tab.status_var.get()}'
    for fn in queued:
        fn()
    assert tab.operation_mode.get() == 'rename_file'
    assert len(tab.files_to_process) == 3
    assert all(fi['status'] == FileStatus.SKIPPED for fi in tab.files_to_process), [
        fi['status'] for fi in tab.files_to_process]


# ---------------------------------------------------------------------------
# A75-6：provisional 目录索引在预览 _path_exists 下零 listdir 且不丢标记
# ---------------------------------------------------------------------------

def test_path_exists_provisional_cache_never_listdir_and_keeps_marker(tmp_path, monkeypatch):
    folder = str(tmp_path)
    os.makedirs(folder, exist_ok=True)
    existing_target = os.path.join(folder, '20240101_120000.jpg')
    with open(existing_target, 'wb') as f:
        f.write(b'on disk but not in snapshot')

    tab = dt_mod.DateTab.__new__(dt_mod.DateTab)
    tab._dir_entries_cache = {
        folder: ({'IMG_0001.jpg'}, {'img_0001.jpg'}),
    }
    tab._provisional_dir_entries = {folder}

    def forbidden_listdir(p):
        raise AssertionError(f'unexpected listdir on {p}')

    monkeypatch.setattr(dt_mod.os, 'listdir', forbidden_listdir)
    cache = tab._new_name_cache()
    # 磁盘上存在但未在快照索引中的文件：预览按内存快照判不存在（worker 实时防覆盖兜底）
    assert tab._path_exists(existing_target, cache) is False
    # 已登记名称可命中
    assert tab._path_exists(os.path.join(folder, 'IMG_0001.jpg'), cache) is True
    # provisional 标记绝不能因预览未真实 listdir 而清除（否则漏迁 .xmp）
    assert folder in tab._provisional_dir_entries

    doc = dt_mod.DateTab._path_exists.__doc__ or ''
    assert 'provisional' in doc or '预填' in doc


def test_path_exists_real_listdir_branch_clears_provisional(tmp_path):
    folder = str(tmp_path)
    real_file = os.path.join(folder, 'photo_001.jpg')
    with open(real_file, 'wb') as f:
        f.write(b'x')
    tab = dt_mod.DateTab.__new__(dt_mod.DateTab)
    tab._dir_entries_cache = {}
    tab._provisional_dir_entries = {folder}
    assert tab._path_exists(real_file, {}) is True
    assert folder not in tab._provisional_dir_entries
    assert folder in tab._dir_entries_cache


# ---------------------------------------------------------------------------
# A75-2：macOS CI 内置 Perl 构建、冒烟与上传门禁
# ---------------------------------------------------------------------------

def test_workflow_builds_bundled_perl_before_macos_package():
    with open(os.path.join(ROOT, '.github/workflows/build_packages.yml'),
              encoding='utf-8') as f:
        text = f.read()
    assert 'scripts/build_bundled_perl.sh' in text
    perl_idx = text.index('scripts/build_bundled_perl.sh')
    build_idx = text.index('python scripts/build_cross_platform.py --prepare-exiftool --no-src')
    assert perl_idx < build_idx
    # macOS job 超时需覆盖 Perl 源码编译耗时
    mac_section = text[text.index('build-macos:'):text.index('build-windows:')]
    m = re.search(r'timeout-minutes:\s*(\d+)', mac_section)
    assert m and int(m.group(1)) >= 45


def test_run_smoke_passes_require_bundled_perl_on_darwin(tmp_path, monkeypatch):
    mod = _load_module('bcp_smoke_test', 'scripts/build_cross_platform.py')
    seen = []
    monkeypatch.setattr(mod, 'host_platform', lambda: 'darwin')
    monkeypatch.setattr(
        mod.subprocess, 'run',
        lambda cmd, **kw: seen.append(cmd) or subprocess.CompletedProcess(cmd, 0))
    mod.run_smoke(str(tmp_path), '/tmp/dist/ImageGeoTagger.app/Contents/MacOS/ImageGeoTagger')
    assert seen and '--require-bundled-perl' in seen[0]


@pytest.mark.skipif(os.name == 'nt', reason='POSIX shell perl/exiftool 桩仅在非 Windows 宿主直接执行')
def test_smoke_check_bundled_exiftool_requires_bundled_perl(tmp_path):
    smoke = _load_module('smoke_mod_test', 'scripts/smoke_packaged_app.py')
    mei = tmp_path / '_MEI12345'
    ex_dir = mei / 'exiftool'
    ex_dir.mkdir(parents=True)
    ex = ex_dir / 'exiftool'
    ex.write_text('#!/bin/sh\necho 13.68\n', encoding='utf-8')
    ex.chmod(0o755)

    # 无内置 Perl 时 require_bundled_perl=True 必须失败
    with pytest.raises(SystemExit):
        smoke._check_bundled_exiftool([str(mei)], require_bundled_perl=True)

    # 放入模拟内置 perl（校验 PATH 已被清空且由 perl 执行脚本）后通过
    perl_bin = ex_dir / 'perl' / 'bin'
    perl_bin.mkdir(parents=True)
    perl = perl_bin / 'perl'
    perl.write_text(
        '#!/bin/sh\n'
        'case "$PATH" in */usr/bin*) exit 9 ;; esac\n'
        'if [ -n "${PERL5LIB:-}" ] || [ -n "${PERL5OPT:-}" ]; then exit 8; fi\n'
        'for last; do :; done\n'
        'if [ "$last" = "-ver" ]; then echo 13.68; exit 0; fi\n'
        'exit 7\n',
        encoding='utf-8')
    perl.chmod(0o755)
    ver = smoke._check_bundled_exiftool([str(mei)], require_bundled_perl=True)
    assert ver.startswith('13.68')


def test_upload_to_release_blocks_macos_zip_without_bundled_perl(tmp_path, monkeypatch):
    mod = _load_module('bcp_upload_test', 'scripts/build_cross_platform.py')
    zip_path = tmp_path / 'ImageGeoTagger_v9.9.9_macOS.zip'
    bad_app = tmp_path / 'badapp' / 'ImageGeoTagger.app'
    _make_fake_app_tree(str(bad_app), minos='10.15', marker=False)
    with zipfile.ZipFile(zip_path, 'w') as zf:
        base = str(bad_app.parent) + os.sep
        for root, _dirs, files in os.walk(bad_app):
            for fn in files:
                full = os.path.join(root, fn)
                zf.write(full, full[len(base):].replace(os.sep, '/'))

    gh_calls = []

    def fake_gh(gh_bin, args, **kw):
        gh_calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout='', stderr='')

    monkeypatch.setattr(mod, '_gh', fake_gh)
    with pytest.raises(Exception) as ei:
        mod.upload_to_release([str(zip_path)], 'v9.9.9', ROOT, gh='/fake/gh')
    assert not any(c[:2] == ['release', 'upload'] for c in gh_calls)
    assert 'Perl' in str(ei.value) or 'perl' in str(ei.value)

    # 显式绕过开关允许上传（不弹窗、纯参数）
    mod.upload_to_release(
        [str(zip_path)], 'v9.9.9', ROOT, gh='/fake/gh',
        allow_system_perl_macos=True)
    assert any(c[:2] == ['release', 'upload'] for c in gh_calls)


def test_upload_to_release_accepts_valid_zip_and_pairs_pkg(
        tmp_path, monkeypatch):
    mod = _load_module('bcp_upload_ok_test', 'scripts/build_cross_platform.py')
    good_app = tmp_path / 'goodapp' / 'ImageGeoTagger.app'
    _make_fake_app_tree(str(good_app), minos='11.0', marker=True)
    zip_path = tmp_path / 'ImageGeoTagger_v9.9.9_macOS.zip'
    pkg_path = tmp_path / 'ImageGeoTagger_v9.9.9_macOS.pkg'
    with zipfile.ZipFile(zip_path, 'w') as zf:
        base = str(good_app.parent) + os.sep
        for root, _dirs, files in os.walk(good_app):
            for fn in files:
                full = os.path.join(root, fn)
                zf.write(full, full[len(base):].replace(os.sep, '/'))
    pkg_path.write_bytes(b'xar!fake-package-bytes')
    # 在无 pkgutil 的环境也要求可凭同批已验证 zip 配对（或校验 pkg）
    monkeypatch.setattr(mod.shutil, 'which', lambda name: None)

    gh_calls = []
    monkeypatch.setattr(
        mod, '_gh',
        lambda gh_bin, args, **kw: gh_calls.append(args) or subprocess.CompletedProcess(args, 0))

    # 只有 .pkg 且所在目录无同版本 .zip、无 pkgutil 时拒绝上传
    lonely_dir = tmp_path / 'lonely'
    lonely_dir.mkdir()
    lonely_pkg = lonely_dir / 'ImageGeoTagger_v9.9.9_macOS.pkg'
    lonely_pkg.write_bytes(b'xar!fake-package-bytes')
    with pytest.raises(Exception):
        mod.upload_to_release([str(lonely_pkg)], 'v9.9.9', ROOT, gh='/fake/gh')

    gh_calls.clear()
    mod.upload_to_release([str(pkg_path), str(zip_path)], 'v9.9.9', ROOT, gh='/fake/gh')
    assert any(c[:2] == ['release', 'upload'] for c in gh_calls)


def test_pkg_verifier_expands_and_checks_payload(monkeypatch, tmp_path):
    mod = _load_module('bcp_pkg_verify_test', 'scripts/build_cross_platform.py')
    # 跨平台守卫：Windows/Ubuntu runner 无 pkgutil，本用例仅验证展开后的载荷检查
    real_which = mod.shutil.which
    monkeypatch.setattr(
        mod.shutil, 'which',
        lambda name: '/usr/sbin/pkgutil' if name == 'pkgutil' else real_which(name))
    src_app = tmp_path / 'src_app' / 'ImageGeoTagger.app'
    _make_fake_app_tree(str(src_app), minos='11.0', marker=True)

    def fake_expand(pkg_path, dest):
        target = os.path.join(
            dest, 'ImageGeoTagger_component.pkg', 'Payload',
            'ImageGeoTagger.app')
        import shutil
        shutil.copytree(src_app, target)

    monkeypatch.setattr(mod, '_expand_macos_pkg', fake_expand)
    pkg_path = tmp_path / 'sample.pkg'
    pkg_path.write_bytes(b'xar!')
    # 应当正常返回不抛异常
    mod._verify_macos_pkg_bundled_perl(str(pkg_path))

    # 破坏内置标记后必须抛错
    _make_fake_app_tree(str(src_app), minos='11.0', marker=False)
    with pytest.raises(Exception):
        mod._verify_macos_pkg_bundled_perl(str(pkg_path))


# ---------------------------------------------------------------------------
# O1：Windows taskkill 隐藏控制台窗口
# ---------------------------------------------------------------------------

def test_stay_open_worker_kill_passes_startupinfo_to_taskkill(monkeypatch):
    worker = exif_utils._StayOpenWorker.__new__(exif_utils._StayOpenWorker)
    sentinel_si = object()

    class _FakeProc:
        pid = 4242
        stdin = None
        stdout = None
        stderr = None

        def poll(self):
            return None

        def kill(self):
            pass

        def wait(self, timeout=None):
            raise RuntimeError('skip thread-based stream close in unit test')

    fake_proc = _FakeProc()
    worker.proc = fake_proc
    run_calls = []
    monkeypatch.setattr(exif_utils.os, 'name', 'nt')
    monkeypatch.setattr(exif_utils, 'get_startupinfo', lambda: sentinel_si)
    monkeypatch.setattr(
        exif_utils.subprocess, 'run',
        lambda cmd, **kw: run_calls.append((cmd, kw)))

    worker._kill(fake_proc)
    assert run_calls and run_calls[0][0][0] == 'taskkill'
    assert run_calls[0][1].get('startupinfo') is sentinel_si


# ---------------------------------------------------------------------------
# A75-7：README 与版本号同步
# ---------------------------------------------------------------------------

def test_version_bumped_and_readme_igtscan_description_consistent():
    with open(os.path.join(ROOT, '__init__.py'), encoding='utf-8') as f:
        init_text = f.read()
    m = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', init_text)
    assert m and m.group(1) == '3.1.71'

    with open(os.path.join(ROOT, 'ImageGeoTagger.spec'), encoding='utf-8') as f:
        spec_text = f.read()
    m_spec = re.search(r"^_app_version\s*=\s*['\"]([^'\"]+)['\"]", spec_text, re.M)
    assert m_spec and m_spec.group(1) == '3.1.71'

    with open(os.path.join(ROOT, 'README.md'), encoding='utf-8-sig') as f:
        readme = f.read()
    line14 = [ln for ln in readme.splitlines()
              if ln.startswith('  - **日期处理页**')][0]
    assert '仅在后台按目录做一次完整列目录' not in line14
    assert 'provisional' in line14 or '临时预览索引' in line14
    assert '重命名前后缀' in line14
