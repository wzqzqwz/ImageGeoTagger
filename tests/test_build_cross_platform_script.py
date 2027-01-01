"""跨平台一键打包脚本 scripts/build_cross_platform.py 回归测试

不依赖跨平台二进制编译：通过临时目录替身二进制、伪 dpkg-deb、伪 choco 目录
与记录型 subprocess.run 验证各平台产物结构、权限、命令顺序与交叉编译保护。
"""

import ast
import hashlib
import importlib.util
import os
import stat
import subprocess
import tarfile
import zipfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, 'scripts', 'build_cross_platform.py')


@pytest.fixture(scope='module')
def mod():
    spec = importlib.util.spec_from_file_location('build_cross_platform', SCRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _write(path, content='#!/bin/sh\nexit 0\n', mode=0o755):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(content)
    os.chmod(path, mode)
    return path


def _make_root(tmp_path, ver='9.8.7'):
    root = tmp_path / 'repo'
    root.mkdir(exist_ok=True)
    (root / '__init__.py').write_text(f'__version__ = "{ver}"\n', encoding='utf-8')
    (root / 'README.md').write_bytes(b'# demo readme\n')
    _write(str(root / 'icons' / 'icon_256x256.png'), 'fake-png-bytes', mode=0o644)
    return str(root)


def test_script_compiles_and_py39_ast_compatible():
    text = open(SCRIPT, encoding='utf-8').read()
    compile(text, SCRIPT, 'exec')
    ast.parse(text, feature_version=(3, 9))
    assert 'smoke_packaged_app.py' in text


def test_cross_compile_rejected_before_running_pyinstaller(mod, tmp_path, monkeypatch):
    root = _make_root(tmp_path)
    calls = []
    monkeypatch.setattr(mod.subprocess, 'run', lambda *a, **kw: calls.append(a) or None)
    other = 'win32' if mod.host_platform() != 'win32' else 'linux'
    with pytest.raises(RuntimeError, match='交叉编译'):
        mod.build_native(root, other)
    assert calls == []

    monkeypatch.setattr(mod, 'ROOT', root)
    with pytest.raises(SystemExit, match='交叉编译'):
        mod.main(['--platform', other, '--no-src'])
    assert calls == []


def test_windows_zip_layout_and_atomic_overwrite(mod, tmp_path):
    root = _make_root(tmp_path, '1.2.3')
    dist = os.path.join(root, 'dist')
    os.makedirs(dist)
    exe = os.path.join(dist, 'ImageGeoTagger.exe')
    with open(exe, 'wb') as f:
        f.write(b'MZ-fake-binary')

    out = mod.build_windows_zip(root, dist, '1.2.3')
    assert os.path.basename(out) == 'ImageGeoTagger_v1.2.3_win64.zip'
    with zipfile.ZipFile(out) as zf:
        assert sorted(zf.namelist()) == ['ImageGeoTagger.exe', 'README.md']
        assert zf.read('ImageGeoTagger.exe') == b'MZ-fake-binary'
        assert zf.read('README.md') == b'# demo readme\n'

    with open(exe, 'wb') as f:
        f.write(b'MZ-updated')
    mod.build_windows_zip(root, dist, '1.2.3')
    with zipfile.ZipFile(out) as zf:
        assert zf.read('ImageGeoTagger.exe') == b'MZ-updated'
    assert not [n for n in os.listdir(dist) if n.startswith('.pkg-build-')]

    os.remove(exe)
    with pytest.raises(RuntimeError, match='ImageGeoTagger.exe'):
        mod.build_windows_zip(root, dist, '1.2.3')


def test_linux_stage_layout_and_reproducible_tar(mod, tmp_path):
    root = _make_root(tmp_path, '3.1.68')
    binary = os.path.join(root, 'dist', 'ImageGeoTagger')
    _write(binary, 'ELF-binary', mode=0o755)
    stage = tmp_path / 'stage'

    portable_parent, deb = mod.stage_linux_layout(
        str(stage), root, binary, '3.1.68', machine='x86_64')
    control = open(os.path.join(deb, 'DEBIAN', 'control'), encoding='utf-8').read()
    assert 'Package: imagegeotagger\n' in control
    assert 'Version: 3.1.68\n' in control
    assert 'Architecture: amd64\n' in control
    assert 'Depends: perl-base\n' in control

    desktop = open(os.path.join(deb, 'usr/share/applications/imagegeotagger.desktop'), encoding='utf-8').read()
    assert 'Exec=/opt/imagegeotagger/ImageGeoTagger' in desktop
    assert os.path.islink(os.path.join(deb, 'usr/bin/imagegeotagger'))
    assert os.readlink(os.path.join(deb, 'usr/bin/imagegeotagger')) == '../opt/imagegeotagger/ImageGeoTagger'
    if os.name != 'nt':
        bin_mode = stat.S_IMODE(os.stat(os.path.join(deb, 'opt/imagegeotagger/ImageGeoTagger')).st_mode)
        assert bin_mode == 0o755

    tar1 = tmp_path / 'a.tar.gz'
    tar2 = tmp_path / 'b.tar.gz'
    mod._build_repro_tar_gz(str(tar1), portable_parent)
    mod._build_repro_tar_gz(str(tar2), portable_parent)
    sha = lambda p: hashlib.sha256(open(p, 'rb').read()).hexdigest()
    assert sha(tar1) == sha(tar2), 'tar.gz 应可重现（同输入同哈希）'
    with tarfile.open(tar1, 'r:gz') as tf:
        members = tf.getmembers()
        assert [m.name for m in members] == [
            'ImageGeoTagger', 'ImageGeoTagger/ImageGeoTagger', 'ImageGeoTagger/README.md']
        assert members[0].isdir() and members[0].mode == 0o755
        assert members[1].mode == 0o755 and members[2].mode == 0o644
        assert all(m.uid == 0 and m.gid == 0 for m in members)
        assert tf.extractfile('ImageGeoTagger/ImageGeoTagger').read() == b'ELF-binary'


@pytest.mark.skipif(os.name == 'nt', reason='Linux dpkg-deb 命令查找（PATHEXT）专属测试；.deb 实机由 Linux CI 构建覆盖')
def test_build_linux_packages_with_fake_dpkg(mod, tmp_path, monkeypatch):
    root = _make_root(tmp_path, '3.1.68')
    _write(os.path.join(root, 'dist', 'ImageGeoTagger'), 'ELF-binary', mode=0o755)
    bindir = tmp_path / 'bin'
    fake_dpkg = bindir / 'dpkg-deb'
    # 伪 dpkg-deb：--build 时生成末尾实参文件，-I/-c 直接成功
    _write(str(fake_dpkg), (
        '#!/usr/bin/env python3\nimport os, sys\n'
        'args = sys.argv[1:]\n'
        'if "--build" in args:\n'
        '    out = args[-1]\n'
        '    open(out, "wb").write(b"!<arch>\\n fake deb")\n'
        'sys.exit(0)\n'))
    monkeypatch.setenv('PATH', str(bindir) + os.pathsep + os.environ.get('PATH', ''))
    # _atomic_temp 先创建了空临时文件，fake dpkg 写入覆盖正常

    outs = mod.build_linux_packages(root, os.path.join(root, 'dist'), '3.1.68', machine='x86_64')
    assert sorted(os.path.basename(p) for p in outs) == [
        'ImageGeoTagger_v3.1.68_linux-x86_64.deb',
        'ImageGeoTagger_v3.1.68_linux-x86_64.tar.gz',
    ]
    for p in outs:
        assert os.path.isfile(p) and os.path.getsize(p) > 0
    assert open(outs[1], 'rb').read().startswith(b'!<arch>\n')


@pytest.mark.skipif(os.name == 'nt', reason='POSIX Perl 脚本与 shebang 直接执行测试；Windows ExifTool 准备由 Windows 用例覆盖')
def test_prepare_exiftool_posix_from_fake_system(mod, tmp_path, monkeypatch):
    import shutil as _shutil
    perl_bin = _shutil.which('perl') or '/usr/bin/perl'
    if not os.path.isfile(perl_bin):
        pytest.skip('测试机无 perl 解释器')
    root = _make_root(tmp_path)
    prefix = tmp_path / 'sys'
    ex_src = _write(str(prefix / 'bin' / 'exiftool'),
                    f'#!{perl_bin}\nmy $version = "13.45";\nprint "$version\\n";\nexit 0;\n')
    img_dir = prefix / 'lib' / 'perl5' / 'Image'
    _write(str(img_dir / 'ExifTool.pm'), 'package Image::ExifTool;\n1;\n', mode=0o644)
    _write(str(prefix / 'lib' / 'perl5' / 'File' / 'RandomAccess.pm'), 'package File::RandomAccess;\n1;\n', mode=0o644)
    monkeypatch.setattr(mod.shutil, 'which',
                        lambda name: ex_src if name == 'exiftool' else (perl_bin if name == 'perl' else None))

    # 不 mock subprocess.run：真正通过 shebang 调用 perl 解释器执行内置脚本 -ver
    mod.prepare_exiftool_posix(root)
    dst_ex = os.path.join(root, 'exiftool', 'exiftool')
    assert os.path.isfile(dst_ex)
    assert os.path.isfile(os.path.join(root, 'exiftool', 'lib', 'Image', 'ExifTool.pm'))
    # File/RandomAccess.pm 必须同源复制，不能依赖宿主系统 @INC
    assert os.path.isfile(os.path.join(root, 'exiftool', 'lib', 'File', 'RandomAccess.pm'))
    assert stat.S_IMODE(os.stat(dst_ex).st_mode) == 0o755


def test_prepare_exiftool_windows_copies_k_version_to_exe(mod, tmp_path, monkeypatch):
    root = _make_root(tmp_path)
    choco_home = tmp_path / 'choco'
    tool_dir = choco_home / 'lib' / 'exiftool' / 'tools'
    _write(str(tool_dir / 'exiftool(-k).exe'), 'fake-exe', mode=0o755)
    _write(str(tool_dir / 'exiftool_files' / 'lib' / 'a.pm'), 'pm', mode=0o644)
    monkeypatch.setenv('ChocolateyInstall', str(choco_home))
    monkeypatch.setattr(mod, '_check_exe_ver', lambda cmd, label: '13.59')

    mod.prepare_exiftool_windows(root)
    dst = os.path.join(root, 'exiftool')
    assert os.path.isfile(os.path.join(dst, 'exiftool.exe'))
    assert os.path.isfile(os.path.join(dst, 'exiftool_files', 'lib', 'a.pm'))


def test_macos_packages_command_sequence(mod, tmp_path, monkeypatch):
    root = _make_root(tmp_path, '5.0.0')
    dist = os.path.join(root, 'dist')
    app = os.path.join(dist, 'ImageGeoTagger.app')
    _write(os.path.join(app, 'Contents', 'MacOS', 'ImageGeoTagger'), 'mac-bin', mode=0o755)
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if cmd[0] == 'bash':
            with open(os.path.join(dist, 'ImageGeoTagger_v5.0.0_macOS.pkg'), 'wb') as f:
                f.write(b'pkg-payload')
        elif cmd[0] == 'ditto':
            with zipfile.ZipFile(cmd[-1], 'w') as zf:
                zf.writestr('ImageGeoTagger.app/Contents/MacOS/ImageGeoTagger', 'mac-bin')
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(mod.subprocess, 'run', fake_run)
    outs = mod.build_macos_packages(root, dist, '5.0.0', smoke=False)
    assert [os.path.basename(p) for p in outs] == [
        'ImageGeoTagger_v5.0.0_macOS.pkg', 'ImageGeoTagger_v5.0.0_macOS.zip']
    assert calls[0][:2] == ['codesign', '--force']
    assert calls[1][:2] == ['codesign', '--verify']
    assert calls[2][0] == 'bash' and calls[2][1].endswith('build_macos_pkg.sh')
    assert calls[3][0] == 'ditto'
    with zipfile.ZipFile(outs[1]) as zf:
        assert zf.testzip() is None


def test_run_smoke_wraps_xvfb_on_headless_linux(mod, tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(mod, 'host_platform', lambda: 'linux')
    monkeypatch.delenv('DISPLAY', raising=False)
    monkeypatch.setattr(mod.shutil, 'which', lambda name: '/usr/bin/xvfb-run' if name == 'xvfb-run' else None)
    monkeypatch.setattr(mod.subprocess, 'run', lambda cmd, **kw: seen.append(cmd) or subprocess.CompletedProcess(cmd, 0))
    mod.run_smoke(str(tmp_path), '/tmp/dist/ImageGeoTagger')
    assert seen[0][:4] == ['/usr/bin/xvfb-run', '-a', '-s', '-screen 0 1280x800x24']
    assert seen[0][5].endswith('smoke_packaged_app.py')


def test_src_archive_includes_new_script_and_summary_prefix(mod, tmp_path):
    root = _make_root(tmp_path)
    os.makedirs(os.path.join(root, 'scripts'), exist_ok=True)
    for rel in ('scripts/build_cross_platform.py', 'scripts/build_src_archive.py'):
        _write(os.path.join(root, rel), 'x = 1\n')
    os.makedirs(os.path.join(root, '.github', 'workflows'), exist_ok=True)
    _write(os.path.join(root, '.github', 'workflows', 'build_packages.yml'), 'name: build\n')
    _write(os.path.join(root, '发版摘要_2027-01-01_test.md'), '# summary\n', mode=0o644)
    for d in ('ui', 'services', 'utils', 'models', 'locales'):
        os.makedirs(os.path.join(root, d), exist_ok=True)

    spec = importlib.util.spec_from_file_location(
        'bsa', os.path.join(ROOT, 'scripts', 'build_src_archive.py'))
    bsa = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bsa)
    names = bsa.collect_source_files(root)
    assert 'scripts/build_cross_platform.py' in names
    assert '.github/workflows/build_packages.yml' in names
    assert '发版摘要_2027-01-01_test.md' in names


def test_utf8_console_survives_cp1252_pipe(mod, monkeypatch):
    import io
    raw_out = io.BytesIO()
    fake_stdout = io.TextIOWrapper(raw_out, encoding='cp1252')
    monkeypatch.setattr(mod.sys, 'stdout', fake_stdout)
    mod._ensure_utf8_console()
    print('通过 choco 安装 ExifTool')  # 修复前在 cp1252 下抛 UnicodeEncodeError
    fake_stdout.flush()
    assert '通过 choco'.encode('utf-8') in raw_out.getvalue()
    assert mod.clean_env()['PYTHONIOENCODING'] == 'utf-8'


def test_clean_env_strips_proxy_and_readme_documents_script(mod, monkeypatch):
    for k in mod._PROXY_KEYS:
        monkeypatch.setenv(k, 'http://127.0.0.1:7890')
    cleaned = mod.clean_env(strip_proxy=True)
    assert not any(k in cleaned for k in mod._PROXY_KEYS)
    assert all(k in os.environ for k in mod._PROXY_KEYS)  # 原环境不被原地破坏

    text = open(os.path.join(ROOT, 'README.md'), encoding='utf-8-sig').read()
    assert 'python scripts/build_cross_platform.py' in text
