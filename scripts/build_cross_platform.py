#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨平台一键打包脚本（macOS / Windows / Linux 通用）

在**目标操作系统本机**直接运行（PyInstaller 不支持跨平台交叉编译）：

    python scripts/build_cross_platform.py                  # 打当前平台安装包 + 源码包（本地原生构建）
    python scripts/build_cross_platform.py --all            # 一次出 macOS+Windows+Linux（CI 三平台并行构建并下载到 dist/）
    python scripts/build_cross_platform.py --all --upload   # 全平台构建下载核验后，5 个安装包推送到 v<版本> Release
    python scripts/build_cross_platform.py --run-tests      # 本地模式：先跑 pytest 再打包
    python scripts/build_cross_platform.py --upload         # 本地模式：打完并冒烟后上传到 GitHub Release（含源码包）

--all 说明：PyInstaller 不支持交叉编译，--all 通过 `gh` 触发 .github/workflows/build_packages.yml
在 macOS / Windows / Linux 原生 runner 上并行执行本脚本，全部冒烟通过后下载回本地并逐个校验文件
魔数/压缩包 CRC/条目结构，生成 *_all_platforms_SHA256SUMS.txt。可用 --ref 指定远端分支（默认 master，
须包含三平台工作流；旧 tag v3.1.68 不含 macOS job 会被预检明确拒绝）；--prefer-local 可在本机额外
原生构建当前平台并覆盖对应本地包（如 macOS 想要内置 Perl 5.44 的官方包）；--all --upload 只上传
5 个安装包、不动 Release 上的源码包附件。

当前平台产物（与官方 GitHub Release 完全一致的结构）：
- macOS  : dist/ImageGeoTagger_v<版本>_macOS.pkg  + _macOS.zip
           （ad-hoc 深度签名 + 隔离冒烟 + build_macos_pkg.sh 门禁 + ditto zip）
- Windows: dist/ImageGeoTagger_v<版本>_win64.zip
           （含 ImageGeoTagger.exe + README.md；内置 exiftool.exe 而非 exiftool(-k).exe）
- Linux  : dist/ImageGeoTagger_v<版本>_linux-x86_64.tar.gz + _linux-x86_64.deb
           （便携包顶层 ImageGeoTagger/；.deb 装到 /opt/imagegeotagger/ 并带菜单图标与命令软链）

默认行为要点：
- 默认使用全新的临时 ``PYINSTALLER_CONFIG_DIR`` 并清理本地 ``build/ImageGeoTagger``
  （不使用 ``--clean``，避免 PyInstaller 去清理 ~/Library 全局缓存时触发权限/安全拦截）；
- 默认在打包后运行 ``scripts/smoke_packaged_app.py``（12s 存活 + 内置 ExifTool -ver 自检）；
  Linux 无 DISPLAY 且存在 ``xvfb-run`` 时自动在 xvfb 下冒烟；
- ``--prepare-exiftool``：当项目根目录 ``exiftool/`` 不完整时自动从系统 ExifTool 准备：
  Windows 走 Chocolatey（自动安装需加 ``--install-deps``），macOS/Linux 取系统 ``exiftool``
  与 Perl ``Image::ExifTool`` 模块目录复制进 ``exiftool/lib/``；
- ``--upload`` 使用 ``gh release upload v<版本> --clobber`` 只覆盖本次生成的同名附件，
  不会触碰其它平台的附件；调用前会清除代理环境变量避免 GitHub 请求被本地代理拦截。
"""
from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import importlib.util
import plistlib
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_DESKTOP_TEXT = (
    '[Desktop Entry]\n'
    'Type=Application\n'
    'Name=ImageGeoTagger\n'
    'Comment=Image GPS and shooting date batch processor\n'
    'Exec=/opt/imagegeotagger/ImageGeoTagger\n'
    'Icon=imagegeotagger\n'
    'Terminal=false\n'
    'Categories=Graphics;Photography;\n'
)

_CONTROL_TEMPLATE = (
    'Package: imagegeotagger\n'
    'Version: {version}\n'
    'Section: graphics\n'
    'Priority: optional\n'
    'Architecture: {arch}\n'
    'Depends: perl-base\n'
    'Maintainer: wzqzqwz\n'
    'Description: Image GPS and shooting date batch processor (ImageGeoTagger)\n'
    ' Batch edit EXIF dates and GPS coordinates with bundled ExifTool support.\n'
)

_PROXY_KEYS = ('HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'http_proxy', 'https_proxy', 'all_proxy')


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def host_platform():
    if sys.platform == 'darwin':
        return 'darwin'
    if sys.platform == 'win32':
        return 'win32'
    if sys.platform.startswith('linux'):
        return 'linux'
    return sys.platform


def read_version(root):
    with open(os.path.join(root, '__init__.py'), 'r', encoding='utf-8-sig') as f:
        m = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', f.read())
    if not m:
        raise RuntimeError('无法从 __init__.py 读取 __version__')
    return m.group(1)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def _ensure_utf8_console():
    """Windows CI runner 管道重定向时 stdout 默认 cp1252，打印中文会抛 UnicodeEncodeError。"""
    for name in ('stdout', 'stderr'):
        stream = getattr(sys, name, None)
        if stream is not None and hasattr(stream, 'reconfigure'):
            try:
                stream.reconfigure(encoding='utf-8', errors='replace')
            except Exception:
                pass


def clean_env(strip_proxy=False, extra=None):
    env = dict(os.environ)
    if strip_proxy:
        for k in _PROXY_KEYS:
            env.pop(k, None)
    # 子进程（PyInstaller / 冒烟脚本）同样使用 UTF-8 stdout/stderr，避免 Windows cp1252 崩溃
    env.setdefault('PYTHONIOENCODING', 'utf-8')
    if extra:
        env.update(extra)
    return env


def _atomic_temp(dist_dir, suffix):
    os.makedirs(dist_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dist_dir, prefix='.pkg-build-', suffix=suffix)
    os.close(fd)
    return tmp


def _replace_tmp(tmp, target, mode=0o644):
    os.chmod(tmp, mode)
    os.replace(tmp, target)
    return target


def _write_text(path, text):
    with open(path, 'w', encoding='utf-8', newline='\n') as f:
        f.write(text)


# ---------------------------------------------------------------------------
# ExifTool 内置准备
# ---------------------------------------------------------------------------

def _check_exe_ver(cmd, label):
    res = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, timeout=30, stdin=subprocess.DEVNULL)
    out = (res.stdout or '').strip()
    if res.returncode != 0 or not out[:1].isdigit():
        raise RuntimeError(
            '{} -ver 校验失败 rc={}: stdout={!r} stderr={!r}'.format(
                label, res.returncode, out, (res.stderr or '')[-500:]))
    print('{} -ver: {}'.format(label, out), flush=True)
    return out


def prepare_exiftool_windows(root, install_deps=False, run=None):
    run = run or subprocess.run
    dst = os.path.join(root, 'exiftool')
    exe = os.path.join(dst, 'exiftool.exe')
    kexe = os.path.join(dst, 'exiftool(-k).exe')
    if not os.path.isfile(exe) and os.path.isfile(kexe):
        # (-k) 等价于 -pause，直接另存为 exiftool.exe 避免双击 pause
        shutil.copy2(kexe, exe)
    if not os.path.isfile(exe):
        choco = shutil.which('choco')
        choco_root = os.environ.get('ChocolateyInstall', r'C:\ProgramData\chocolatey')
        lib_root = os.path.join(choco_root, 'lib', 'exiftool')
        found_src_dir = None
        if os.path.isdir(lib_root):
            for cur, _dirs, files in os.walk(lib_root):
                if 'exiftool.exe' in files or 'exiftool(-k).exe' in files:
                    found_src_dir = cur
                    break
        if found_src_dir is None and install_deps and choco:
            print('通过 choco 安装 ExifTool...', flush=True)
            run([choco, 'install', 'exiftool', '-y', '--no-progress'],
                check=True, stdin=subprocess.DEVNULL)
            for cur, _dirs, files in os.walk(lib_root):
                if 'exiftool.exe' in files or 'exiftool(-k).exe' in files:
                    found_src_dir = cur
                    break
        if found_src_dir is None:
            raise RuntimeError(
                '未找到 Windows ExifTool：请将 exiftool.exe 与 exiftool_files/ 放入 '
                'exiftool/，或加 --prepare-exiftool --install-deps 由脚本自动安装。')
        os.makedirs(dst, exist_ok=True)
        for name in os.listdir(found_src_dir):
            src = os.path.join(found_src_dir, name)
            tgt = os.path.join(dst, name)
            if os.path.isdir(src):
                shutil.copytree(src, tgt, dirs_exist_ok=True)
            elif os.path.isfile(src):
                shutil.copy2(src, tgt)
        k_in_dst = os.path.join(dst, 'exiftool(-k).exe')
        if not os.path.isfile(exe) and os.path.isfile(k_in_dst):
            shutil.copy2(k_in_dst, exe)
    if not os.path.isfile(exe):
        raise RuntimeError('exiftool/exiftool.exe 准备失败')
    _check_exe_ver([exe, '-ver'], 'bundled exiftool.exe')


def _is_perl_exiftool_script(path):
    """确认是 exiftool Perl 脚本本身，而非 Homebrew write_env_script 生成的 shell wrapper。"""
    try:
        if not path or not os.path.isfile(path):
            return False
        with open(path, 'rb') as f:
            head = f.read(2048)
        first = head.split(b'\n', 1)[0].lower()
        return b'perl' in first and (b'$version =' in head or b'Image::ExifTool' in head)
    except OSError:
        return False


def _find_perl_image_dir(exiftool_src=None):
    """查找 Image::ExifTool.pm 所在目录（兼容 /usr/share/perl5 与 Homebrew libexec/lib/perl5）。"""
    import glob
    bases = []
    if exiftool_src:
        real_bin = os.path.realpath(exiftool_src)
        cur = os.path.dirname(real_bin)
        for _ in range(4):
            bases.append(cur)
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
    for b in bases:
        for rel in ('lib/perl5/Image', 'libexec/lib/perl5/Image', 'lib/Image', 'perl5/Image'):
            cand = os.path.join(b, *rel.split('/'))
            if os.path.isfile(os.path.join(cand, 'ExifTool.pm')):
                return cand

    pats = []
    for b in bases:
        pats.append(os.path.join(b, 'libexec', 'lib', 'perl5', '*', 'Image'))
        pats.append(os.path.join(b, 'lib', 'perl5', '*', 'Image'))
    pats += ['/usr/share/perl5*/Image', '/usr/lib/*/perl5*/Image',
             '/usr/local/lib/*/perl5*/Image',
             '/opt/homebrew/Cellar/exiftool/*/libexec/lib/perl5/Image',
             '/usr/local/Cellar/exiftool/*/libexec/lib/perl5/Image',
             '/opt/homebrew/Cellar/exiftool/*/lib/perl5/*/Image',
             '/usr/local/Cellar/exiftool/*/lib/perl5/*/Image']
    for pat in pats:
        hits = sorted(glob.glob(pat))
        if hits and os.path.isfile(os.path.join(hits[0], 'ExifTool.pm')):
            return hits[0]

    # 回退用 perl -M 查询 @INC（仅在 perl 自身能加载模块时有效）
    perl = shutil.which('perl') or '/usr/bin/perl'
    if os.path.isfile(perl) or shutil.which(perl):
        try:
            res = subprocess.run(
                [perl, '-MImage::ExifTool', '-e', 'print $INC{"Image/ExifTool.pm"}'],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, timeout=20, stdin=subprocess.DEVNULL)
            mod_file = (res.stdout or '').strip()
            if res.returncode == 0 and mod_file.endswith('.pm'):
                img_dir = os.path.dirname(mod_file)
                if os.path.isfile(os.path.join(img_dir, 'ExifTool.pm')):
                    return img_dir
        except Exception:
            pass
    return None


def _resolve_real_exiftool_script(exiftool_src, img_dir):
    """按 Image 库目录反推同安装前缀的真实 Perl 脚本路径，避免拷贝 Homebrew shell wrapper。"""
    cands = []
    if img_dir:
        # 常规布局 <prefix>/lib/perl5/Image 或 <prefix>/lib/Image；Homebrew <prefix>/libexec/lib/perl5/Image
        cur = os.path.dirname(img_dir)  # perl5 或 lib 目录
        cands.append(os.path.join(os.path.dirname(cur), 'bin', 'exiftool'))  # 上一级前缀/bin/exiftool
        if os.path.basename(cur) == 'perl5':
            cands.append(os.path.join(os.path.dirname(os.path.dirname(cur)), 'bin', 'exiftool'))
            # 兼容 lib/perl5/site_perl/Image 多一层的情况
            up2 = os.path.dirname(os.path.dirname(os.path.dirname(cur)))
            cands.append(os.path.join(up2, 'bin', 'exiftool'))
    cands.append(exiftool_src)
    if exiftool_src:
        real_src = os.path.realpath(exiftool_src)
        cands.append(real_src)
        d = os.path.dirname(os.path.dirname(real_src))
        cands.append(os.path.join(d, 'libexec', 'bin', 'exiftool'))
    for c in cands:
        if _is_perl_exiftool_script(c):
            return c
    return None


def prepare_exiftool_posix(root, run=None):
    """在 macOS / Linux 上把系统 exiftool 真实 Perl 脚本 + ExifTool 库（Image/ 与 File/）放进 exiftool/"""
    dst = os.path.join(root, 'exiftool')
    script = os.path.join(dst, 'exiftool')
    lib_dst = os.path.join(dst, 'lib')
    img_dst = os.path.join(lib_dst, 'Image')
    file_dst = os.path.join(lib_dst, 'File')
    src = shutil.which('exiftool') or '/usr/bin/exiftool'

    # Image/ExifTool.pm 内部 use File::RandomAccess，必须与 Image 同源的 lib 根一起复制 File/，
    # 不能依赖宿主系统 @INC 里恰好有 File/RandomAccess.pm；缺任一组件时幂等同步以自愈旧的不完整复制。
    need_sync = (not os.path.isfile(script) or not os.path.isdir(img_dst)
                 or not os.path.isfile(os.path.join(file_dst, 'RandomAccess.pm')))
    if need_sync:
        if not os.path.isfile(src):
            raise RuntimeError(
                '未找到系统 exiftool：请先安装 ExifTool（如 Ubuntu: '
                'sudo apt install libimage-exiftool-perl；macOS: brew install exiftool）')
        img_src = _find_perl_image_dir(src)
        if not img_src or not os.path.isdir(img_src):
            raise RuntimeError('未找到 Perl 模块目录 Image::ExifTool（请确认已安装 ExifTool）')
        real_script = _resolve_real_exiftool_script(src, img_src)
        if not real_script:
            raise RuntimeError('未能定位到真实的 exiftool Perl 脚本（找到的可能只是 shell 包装器）')
        lib_src = os.path.dirname(img_src)
        os.makedirs(lib_dst, exist_ok=True)
        if not os.path.isfile(script):
            shutil.copy2(real_script, script)
        shutil.copytree(img_src, img_dst, dirs_exist_ok=True)
        file_src = os.path.join(lib_src, 'File')
        if os.path.isdir(file_src):
            shutil.copytree(file_src, file_dst, dirs_exist_ok=True)
    os.chmod(script, 0o755)
    _check_exe_ver([script, '-ver'], 'bundled exiftool')


def ensure_exiftool(root, target, prepare=False, install_deps=False):
    ex_dir = os.path.join(root, 'exiftool')
    if target == 'win32':
        has_bin = os.path.isfile(os.path.join(ex_dir, 'exiftool.exe')) or os.path.isfile(
            os.path.join(ex_dir, 'exiftool(-k).exe'))
        if prepare or not has_bin:
            prepare_exiftool_windows(root, install_deps=install_deps)
        if not os.path.isfile(os.path.join(ex_dir, 'exiftool.exe')):
            raise RuntimeError('exiftool/exiftool.exe 不存在')
    else:
        # macOS 官方包契约要求内置可重定位 Perl（脱离宿主 /usr/bin/perl 与 shebang）
        if (target == 'darwin' and prepare
                and not os.path.isfile(os.path.join(ex_dir, 'perl', 'bin', 'perl'))):
            perl_env = dict(os.environ)
            perl_env.setdefault(
                'PERL_SHA256',
                '3b855066b92491cb40e86affb1ca57d1a388aa43e51b91c7806a32c2f65f96c3')
            subprocess.run(
                ['bash', os.path.join(root, 'scripts', 'build_bundled_perl.sh')],
                cwd=root, env=perl_env, check=True, stdin=subprocess.DEVNULL)
        if prepare or not os.path.isfile(os.path.join(ex_dir, 'exiftool')):
            prepare_exiftool_posix(root)
    if not os.path.isdir(ex_dir) or not os.listdir(ex_dir):
        raise RuntimeError('exiftool/ 为空；打包将缺少内置 ExifTool，已中止。')


# ---------------------------------------------------------------------------
# PyInstaller 与冒烟
# ---------------------------------------------------------------------------

def run_pyinstaller(root, fresh_cache=True, clean_build=True):
    build_dir = os.path.join(root, 'build', 'ImageGeoTagger')
    if clean_build and os.path.isdir(build_dir):
        print('清理旧构建目录:', build_dir, flush=True)
        shutil.rmtree(build_dir)

    cache_dir = None
    extra_env = {}
    if fresh_cache:
        cache_dir = tempfile.mkdtemp(prefix='igt-pyi-cache-')
        extra_env['PYINSTALLER_CONFIG_DIR'] = cache_dir
        print('使用全新 PyInstaller 缓存目录:', cache_dir, flush=True)
    try:
        env = clean_env(extra=extra_env)
        # 不传 --clean：避免 PyInstaller 删除 ~/Library 全局缓存被安全策略拦截
        cmd = [sys.executable, '-m', 'PyInstaller', 'ImageGeoTagger.spec', '--noconfirm']
        print('执行:', ' '.join(cmd), flush=True)
        subprocess.run(cmd, cwd=root, env=env, check=True, stdin=subprocess.DEVNULL)
    finally:
        if cache_dir:
            shutil.rmtree(cache_dir, ignore_errors=True)


def run_smoke(root, exe_path):
    smoke = os.path.join(root, 'scripts', 'smoke_packaged_app.py')
    cmd = [sys.executable, smoke, exe_path]
    if host_platform() == 'darwin':
        cmd.append('--require-bundled-perl')
    if host_platform() == 'linux' and not os.environ.get('DISPLAY'):
        xvfb = shutil.which('xvfb-run')
        if xvfb:
            cmd = [xvfb, '-a', '-s', '-screen 0 1280x800x24'] + cmd
            print('未检测到 DISPLAY，使用 xvfb-run 运行冒烟测试', flush=True)
        else:
            raise RuntimeError('Linux 无 DISPLAY 且未安装 xvfb-run，无法做 GUI 冒烟测试（可用 --skip-smoke 跳过）')
    subprocess.run(cmd, cwd=root, check=True)


# ---------------------------------------------------------------------------
# 各平台安装包组装（结构固定，可独立单元测试）
# ---------------------------------------------------------------------------

def build_windows_zip(root, dist_dir, version):
    exe_path = os.path.join(dist_dir, 'ImageGeoTagger.exe')
    if not os.path.isfile(exe_path):
        raise RuntimeError('未找到 PyInstaller 产物: ' + exe_path)
    out = os.path.join(dist_dir, f'ImageGeoTagger_v{version}_win64.zip')
    tmp = _atomic_temp(dist_dir, '.zip.tmp')
    try:
        with zipfile.ZipFile(tmp, 'w', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            zf.write(exe_path, arcname='ImageGeoTagger.exe')
            zf.write(os.path.join(root, 'README.md'), arcname='README.md')
        with zipfile.ZipFile(tmp) as zf:
            if zf.testzip() is not None:
                raise RuntimeError('win64.zip CRC 校验失败')
        _replace_tmp(tmp, out)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return out


def _deb_arch(machine=None):
    m = (machine or platform.machine()).lower()
    if m in ('x86_64', 'amd64'):
        return 'amd64'
    if m in ('aarch64', 'arm64'):
        return 'arm64'
    return 'amd64'


def stage_linux_layout(stage_root, root, binary_path, version, machine=None):
    """生成便携目录与 .deb 目录树（不含 dpkg-deb 调用，便于跨平台测试与审计）"""
    portable_parent = os.path.join(stage_root, 'portable')
    portable_app = os.path.join(portable_parent, 'ImageGeoTagger')
    os.makedirs(portable_app, exist_ok=True)
    p_bin = os.path.join(portable_app, 'ImageGeoTagger')
    shutil.copy2(binary_path, p_bin)
    os.chmod(p_bin, 0o755)
    p_readme = os.path.join(portable_app, 'README.md')
    shutil.copy2(os.path.join(root, 'README.md'), p_readme)
    os.chmod(p_readme, 0o644)

    deb = os.path.join(stage_root, 'deb')
    for rel in ('DEBIAN', 'opt/imagegeotagger', 'usr/bin',
                'usr/share/applications', 'usr/share/icons/hicolor/256x256/apps'):
        os.makedirs(os.path.join(deb, rel), exist_ok=True)
    d_bin = os.path.join(deb, 'opt/imagegeotagger/ImageGeoTagger')
    shutil.copy2(binary_path, d_bin)
    os.chmod(d_bin, 0o755)
    link_path = os.path.join(deb, 'usr/bin/imagegeotagger')
    if os.path.lexists(link_path):
        os.unlink(link_path)
    os.symlink('../opt/imagegeotagger/ImageGeoTagger', link_path)
    icon_src = os.path.join(root, 'icons', 'icon_256x256.png')
    icon_dst = os.path.join(deb, 'usr/share/icons/hicolor/256x256/apps/imagegeotagger.png')
    shutil.copy2(icon_src, icon_dst)
    _write_text(os.path.join(deb, 'usr/share/applications/imagegeotagger.desktop'), _DESKTOP_TEXT)
    _write_text(os.path.join(deb, 'DEBIAN', 'control'),
                _CONTROL_TEMPLATE.format(version=version, arch=_deb_arch(machine)))
    return portable_parent, deb


def _build_repro_tar_gz(tar_path, portable_parent):
    """写 tar.gz：顶层 ImageGeoTagger/，统一 uid/gid=0、固定 mtime、权限显式固定"""
    def _info(name, mode, type_=tarfile.REGTYPE, size=0):
        ti = tarfile.TarInfo(name)
        ti.mode = mode
        ti.type = type_
        ti.size = size
        ti.uid = 0
        ti.gid = 0
        ti.uname = ''
        ti.gname = ''
        ti.mtime = 0
        return ti

    with open(tar_path, 'wb') as raw_f:
        with gzip.GzipFile(filename='', mode='wb', fileobj=raw_f, mtime=0) as gz:
            with tarfile.open(mode='w', fileobj=gz) as tf:
                tf.addfile(_info('ImageGeoTagger', 0o755, tarfile.DIRTYPE))
                app_dir = os.path.join(portable_parent, 'ImageGeoTagger')
                for name, mode in (('ImageGeoTagger', 0o755), ('README.md', 0o644)):
                    p = os.path.join(app_dir, name)
                    with open(p, 'rb') as bf:
                        tf.addfile(_info('ImageGeoTagger/' + name, mode, size=os.path.getsize(p)), bf)


def _find_dpkg_deb():
    tool = shutil.which('dpkg-deb')
    if tool:
        return tool
    for cand in ('/usr/bin/dpkg-deb', '/usr/local/bin/dpkg-deb'):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    raise RuntimeError('未找到 dpkg-deb，无法生成 .deb（Debian/Ubuntu 请安装 dpkg 包）')


def build_linux_packages(root, dist_dir, version, machine=None):
    binary_path = os.path.join(dist_dir, 'ImageGeoTagger')
    if not os.path.isfile(binary_path):
        raise RuntimeError('未找到 PyInstaller 产物: ' + binary_path)
    dpkg = _find_dpkg_deb()
    stage = tempfile.mkdtemp(prefix='igt-deb-stage-')
    try:
        portable_parent, deb_stage = stage_linux_layout(
            stage, root, binary_path, version, machine=machine)
        tar_out = os.path.join(dist_dir, f'ImageGeoTagger_v{version}_linux-x86_64.tar.gz')
        tmp_tar = _atomic_temp(dist_dir, '.tar.gz.tmp')
        try:
            _build_repro_tar_gz(tmp_tar, portable_parent)
            _replace_tmp(tmp_tar, tar_out)
        finally:
            if os.path.exists(tmp_tar):
                os.unlink(tmp_tar)

        deb_out = os.path.join(dist_dir, f'ImageGeoTagger_v{version}_linux-x86_64.deb')
        tmp_deb = _atomic_temp(dist_dir, '.tmp')
        real_tmp = tmp_deb + '.deb'  # dpkg-deb 输出名须以 .deb 结尾
        try:
            subprocess.run(
                [dpkg, '--root-owner-group', '--build', deb_stage, real_tmp],
                check=True, stdin=subprocess.DEVNULL)
            subprocess.run([dpkg, '-I', real_tmp], check=True, stdin=subprocess.DEVNULL)
            subprocess.run([dpkg, '-c', real_tmp], check=True, stdin=subprocess.DEVNULL)
            os.replace(real_tmp, deb_out)
            os.chmod(deb_out, 0o644)
        finally:
            for p in (tmp_deb, real_tmp):
                if os.path.exists(p):
                    os.unlink(p)
        return [tar_out, deb_out]
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def build_macos_packages(root, dist_dir, version, smoke=True):
    app_path = os.path.join(dist_dir, 'ImageGeoTagger.app')
    app_exe = os.path.join(app_path, 'Contents', 'MacOS', 'ImageGeoTagger')
    if not os.path.isdir(app_path) or not os.path.isfile(app_exe):
        raise RuntimeError('未找到 macOS 应用包: ' + app_path)
    # build_macos_pkg.sh 固定读取 <root>/dist/ImageGeoTagger.app
    if os.path.abspath(dist_dir) != os.path.abspath(os.path.join(root, 'dist')):
        raise RuntimeError('macOS 打包要求产物位于项目根目录的 dist/ 下（build_macos_pkg.sh 固定路径）')

    subprocess.run(['codesign', '--force', '--deep', '--sign', '-', app_path],
                   check=True, stdin=subprocess.DEVNULL)
    subprocess.run(['codesign', '--verify', '--deep', '--strict', '--verbose=2', app_path],
                   check=True, stdin=subprocess.DEVNULL)
    print('codesign 深度签名与严格校验通过', flush=True)
    if smoke:
        run_smoke(root, app_exe)
    subprocess.run(['bash', os.path.join(root, 'scripts', 'build_macos_pkg.sh')],
                   cwd=root, check=True, stdin=subprocess.DEVNULL)
    pkg_out = os.path.join(dist_dir, f'ImageGeoTagger_v{version}_macOS.pkg')
    if not os.path.isfile(pkg_out):
        raise RuntimeError('build_macos_pkg.sh 未生成预期的 pkg: ' + pkg_out)

    zip_out = os.path.join(dist_dir, f'ImageGeoTagger_v{version}_macOS.zip')
    tmp_zip = _atomic_temp(dist_dir, '.zip.tmp')
    os.unlink(tmp_zip)
    try:
        subprocess.run(['ditto', '-c', '-k', '--keepParent', app_path, tmp_zip],
                       check=True, stdin=subprocess.DEVNULL)
        with zipfile.ZipFile(tmp_zip) as zf:
            if zf.testzip() is not None:
                raise RuntimeError('macOS.zip CRC 校验失败')
        _replace_tmp(tmp_zip, zip_out)
    finally:
        if os.path.exists(tmp_zip):
            os.unlink(tmp_zip)
    return [pkg_out, zip_out]


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def build_source_archives(root):
    spec = importlib.util.spec_from_file_location(
        'build_src_archive_for_cross', os.path.join(root, 'scripts', 'build_src_archive.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return list(mod.build_src_archives(root, out_dir=os.path.join(root, 'dist')))


def print_artifacts(paths):
    print('\n===== 打包产物清单 =====', flush=True)
    for p in paths:
        if os.path.isfile(p):
            print(f'{os.path.basename(p)}  {os.path.getsize(p)} bytes  sha256={sha256_file(p)}')
    print('========================\n', flush=True)


_MACOS_PERL_BUNDLE_MARKER = b'exiftool/perl/bin/perl'


def _check_macos_bundle_payload(plist_bytes, bin_bytes, label):
    """校验单个 .app 的 Info.plist 最低系统 >=11 且二进制含内置 Perl 标记。"""
    try:
        info = plistlib.loads(plist_bytes)
    except Exception as exc:
        raise RuntimeError(f'macOS 发布门禁：{label} 的 Info.plist 无法解析: {exc}') from exc
    minos = str(info.get('LSMinimumSystemVersion') or '').strip()
    m = re.match(r'(\d+)', minos)
    if not m or int(m.group(1)) < 11:
        raise RuntimeError(
            f'macOS 发布门禁：{label} LSMinimumSystemVersion={minos!r}（要求 >= 11.0，'
            '内置 Perl 包标记；未内置 Perl 的 CI 旧包为 10.15）')
    if _MACOS_PERL_BUNDLE_MARKER not in bin_bytes:
        raise RuntimeError(
            f'macOS 发布门禁：{label} 二进制不含内置 Perl 运行时（缺 '
            f'{_MACOS_PERL_BUNDLE_MARKER.decode()}），拒绝把依赖系统 Perl 的包覆盖到官方 Release')


def _verify_macos_zip_bundled_perl(zip_path):
    label = os.path.basename(zip_path)
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = set(zf.namelist())
            candidates = sorted(n for n in names if n.endswith('.app/Contents/Info.plist'))
            last_err = None
            for plist_rel in candidates:
                prefix = plist_rel[:-len('Info.plist')]
                try:
                    plist_bytes = zf.read(plist_rel)
                    info = plistlib.loads(plist_bytes)
                    exec_name = info.get('CFBundleExecutable') or 'ImageGeoTagger'
                    bin_rel = prefix + 'MacOS/' + exec_name
                    if bin_rel not in names:
                        last_err = RuntimeError(f'缺少可执行文件条目 {bin_rel}')
                        continue
                    bin_bytes = zf.read(bin_rel)
                    _check_macos_bundle_payload(plist_bytes, bin_bytes, label)
                    return
                except RuntimeError as exc:
                    last_err = exc
            raise last_err or RuntimeError(f'{label} 中未找到 ImageGeoTagger.app/Contents/Info.plist')
    except zipfile.BadZipFile as exc:
        raise RuntimeError(f'macOS 发布门禁：{label} 不是有效 zip: {exc}') from exc


def _expand_macos_pkg(pkg_path, dest):
    """pkgutil --expand-full 展开安装包到尚不存在的 dest 目录。"""
    subprocess.run(['pkgutil', '--expand-full', pkg_path, dest],
                   check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                   timeout=120)


def _verify_macos_pkg_bundled_perl(pkg_path):
    label = os.path.basename(pkg_path)
    if not shutil.which('pkgutil'):
        raise RuntimeError(f'macOS 发布门禁：当前环境无 pkgutil，无法直接校验 {label}')
    with tempfile.TemporaryDirectory(prefix='igt-pkg-gate-') as td:
        dest = os.path.join(td, 'expanded')
        try:
            _expand_macos_pkg(pkg_path, dest)
        except Exception as exc:
            raise RuntimeError(f'macOS 发布门禁：展开 {label} 失败: {exc}') from exc
        for root, dirs, _files in os.walk(dest):
            for d in list(dirs):
                if d == 'ImageGeoTagger.app':
                    app_dir = os.path.join(root, d)
                    try:
                        with open(os.path.join(app_dir, 'Contents', 'Info.plist'), 'rb') as f:
                            plist_bytes = f.read()
                        info = plistlib.loads(plist_bytes)
                        exec_name = info.get('CFBundleExecutable') or 'ImageGeoTagger'
                        with open(os.path.join(app_dir, 'Contents', 'MacOS', exec_name), 'rb') as f:
                            bin_bytes = f.read()
                    except OSError as exc:
                        raise RuntimeError(f'macOS 发布门禁：读取 {label} 内 App 文件失败: {exc}') from exc
                    _check_macos_bundle_payload(plist_bytes, bin_bytes, label)
                    return
        raise RuntimeError(f'macOS 发布门禁：{label} Payload 中未找到 ImageGeoTagger.app')


def _macos_artifact_version(path):
    m = re.search(r'_v([^_]+)_macOS\.(?:zip|pkg)$', os.path.basename(path))
    return m.group(1) if m else None


def _verify_macos_release_packages(files, allow_system_perl_macos=False):
    """上传前门禁：确保将上传的 macOS zip/pkg 均内置 Perl 且最低系统 >=11。

    本机（macOS 有 pkgutil）直接展开校验 .pkg；Linux/Windows CI 无 pkgutil 时，
    允许凭同批已通过校验的同版本 _macOS.zip 配对证明，单独上传 .pkg 则拒绝。
    """
    if allow_system_perl_macos:
        print('警告：--allow-system-perl-macos 已启用，跳过 macOS 内置 Perl 上传门禁', flush=True)
        return
    zips = [p for p in files if os.path.basename(p).endswith('_macOS.zip')]
    pkgs = [p for p in files if os.path.basename(p).endswith('_macOS.pkg')]
    if not zips and not pkgs:
        return
    verified_zip_versions = set()
    for z in zips:
        _verify_macos_zip_bundled_perl(z)
        v = _macos_artifact_version(z)
        if v:
            verified_zip_versions.add(v)

    for p in pkgs:
        if sys.platform == 'darwin' and shutil.which('pkgutil'):
            _verify_macos_pkg_bundled_perl(p)
            continue
        v = _macos_artifact_version(p)
        if v and v in verified_zip_versions:
            print(f'无 pkgutil：.pkg 凭同批已验证的同版本 _macOS.zip（v{v}）配对通过门禁: '
                  f'{os.path.basename(p)}', flush=True)
            continue
        # 尝试同目录同版本 zip 兜底核验
        sibling_zip = os.path.join(
            os.path.dirname(p), f'ImageGeoTagger_v{v}_macOS.zip') if v else ''
        if sibling_zip and os.path.isfile(sibling_zip):
            _verify_macos_zip_bundled_perl(sibling_zip)
            continue
        raise RuntimeError(
            f'macOS 发布门禁：无法在无 pkgutil 环境下核验 {os.path.basename(p)}，'
            '且缺少同批已通过内置 Perl 校验的同版本 _macOS.zip，已拒绝上传')


def upload_to_release(paths, tag, root, gh=None, allow_system_perl_macos=False):
    gh_bin = gh or _gh_bin()
    files = [p for p in paths if os.path.isfile(p)]
    # 门禁必须在任何 gh release upload 调用之前完成，失败时不产生部分覆盖
    _verify_macos_release_packages(files, allow_system_perl_macos=allow_system_perl_macos)
    print('上传附件到 Release（--clobber 仅覆盖同名附件）:', tag, flush=True)
    _gh(gh_bin, ['release', 'upload', tag, '--repo', 'wzqzqwz/ImageGeoTagger',
                 '--clobber'] + files, timeout=1800)


def build_native(root, target, skip_build=False, fresh_cache=True, smoke=True,
                 prepare=False, install_deps=False, run_tests=False):
    """执行当前平台原生构建与打包，返回产物路径列表。供 CLI 与测试调用。"""
    if target != host_platform():
        raise RuntimeError(
            f'PyInstaller 不支持交叉编译：当前宿主为 {host_platform()}，不能构建 {target} 包。'
            '请在目标系统本机运行（或使用 build_packages.yml GitHub Actions 工作流）。')
    version = read_version(root)
    dist_dir = os.path.join(root, 'dist')

    if run_tests:
        subprocess.run([sys.executable, '-m', 'pytest'], cwd=root, check=True)

    ensure_exiftool(root, target, prepare=prepare, install_deps=install_deps)

    if target == 'win32':
        if not skip_build:
            run_pyinstaller(root, fresh_cache=fresh_cache)
        if smoke:
            run_smoke(root, os.path.join(dist_dir, 'ImageGeoTagger.exe'))
        return [build_windows_zip(root, dist_dir, version)]

    if target == 'linux':
        if not skip_build:
            run_pyinstaller(root, fresh_cache=fresh_cache)
        if smoke:
            run_smoke(root, os.path.join(dist_dir, 'ImageGeoTagger'))
        return build_linux_packages(root, dist_dir, version)

    if target == 'darwin':
        if not skip_build:
            run_pyinstaller(root, fresh_cache=fresh_cache)
        # build_macos_packages 内部已包含 codesign 与冒烟（按 smoke 参数开关）
        return build_macos_packages(root, dist_dir, version, smoke=smoke)

    raise RuntimeError('不支持的平台: ' + target)


# ---------------------------------------------------------------------------
# 一键全平台打包（GitHub Actions 原生并行构建 + 本地下载核验）
# ---------------------------------------------------------------------------

DEFAULT_GH_REPO = 'wzqzqwz/ImageGeoTagger'
PACKAGES_WORKFLOW = 'build_packages.yml'
PACKAGES_WORKFLOW_PATH = '.github/workflows/build_packages.yml'


def expected_native_artifacts(version):
    """官方一次全平台交付的 5 个预编译安装包文件名（固定顺序）"""
    return [
        f'ImageGeoTagger_v{version}_macOS.pkg',
        f'ImageGeoTagger_v{version}_macOS.zip',
        f'ImageGeoTagger_v{version}_win64.zip',
        f'ImageGeoTagger_v{version}_linux-x86_64.deb',
        f'ImageGeoTagger_v{version}_linux-x86_64.tar.gz',
    ]


def _gh_bin():
    gh = os.environ.get('GH_BIN') or shutil.which('gh')
    if not gh and os.path.isfile('/opt/homebrew/bin/gh'):
        gh = '/opt/homebrew/bin/gh'
    if not gh:
        raise RuntimeError('未找到 GitHub CLI (gh)；全平台远程构建需安装 gh 并执行 gh auth login')
    return gh


def _gh(gh, args, timeout=120):
    """调用 gh（清代理、UTF-8 解码），失败时抛带 stderr 摘要的 RuntimeError。"""
    res = subprocess.run(
        [gh] + list(args), env=clean_env(strip_proxy=True),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding='utf-8', errors='replace',
        timeout=timeout, stdin=subprocess.DEVNULL)
    if res.returncode != 0:
        raise RuntimeError('gh 命令失败 ({}): gh {} | {}'.format(
            res.returncode, ' '.join(str(a) for a in args[:6]),
            ((res.stderr or '') + (res.stdout or '')).strip()[-800:]))
    return (res.stdout or '').strip()


def _gh_json(gh, args, timeout=120):
    import json
    out = _gh(gh, args, timeout=timeout)
    return json.loads(out) if out else None


def preflight_remote_ref(gh, ref, repo=DEFAULT_GH_REPO):
    """确认目标 ref 的打包工作流含三平台 job 与跨平台脚本，返回 (remote_sha, version)。"""
    sha = _gh(gh, ['api', f'repos/{repo}/commits/{ref}', '--jq', '.sha']).strip()
    if not sha:
        raise RuntimeError(f'无法解析远端 ref: {ref}')
    wf_info = _gh_json(gh, ['api', f'repos/{repo}/contents/{PACKAGES_WORKFLOW_PATH}?ref={ref}'])
    wf_text = base64.b64decode(wf_info.get('content', '')).decode('utf-8')
    if 'build-macos:' not in wf_text or 'build_cross_platform.py' not in wf_text:
        raise RuntimeError(
            f'分支/tag {ref} 的 {PACKAGES_WORKFLOW} 尚不支持三平台一键构建'
            '（缺少 build-macos job 或跨平台脚本调用）；请改用 master 或包含该改动的更新提交/tag。')
    init_info = _gh_json(gh, ['api', f'repos/{repo}/contents/__init__.py?ref={sha}'])
    init_text = base64.b64decode(init_info.get('content', '')).decode('utf-8')
    m = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', init_text)
    if not m:
        raise RuntimeError(f'远端 {ref} 的 __init__.py 无法读取版本号')
    return sha, m.group(1)


def _list_workflow_runs(gh, repo=DEFAULT_GH_REPO):
    data = _gh_json(gh, [
        'run', 'list', '--repo', repo, '--workflow', PACKAGES_WORKFLOW,
        '--event', 'workflow_dispatch', '--limit', '30',
        '--json', 'databaseId,createdAt,status,conclusion,headSha'])
    return data or []


def _find_new_run_id(runs, before_ids, remote_sha):
    for r in runs:
        if r.get('databaseId') not in before_ids and r.get('headSha') == remote_sha:
            return r['databaseId']
    return None


def _verify_native_file(path, name):
    if not os.path.isfile(path) or os.path.getsize(path) < 64:
        raise RuntimeError('下载的附件缺失或体积异常过小: ' + name)
    with open(path, 'rb') as f:
        head = f.read(16)
    if name.endswith('.pkg'):
        if not head.startswith(b'xar!'):
            raise RuntimeError(f'{name} 不是有效的 xar/pkg 文件头')
    elif name.endswith('.deb'):
        if not head.startswith(b'!<arch>\n'):
            raise RuntimeError(f'{name} 不是有效的 Debian ar 包文件头')
    elif name.endswith('.zip'):
        with zipfile.ZipFile(path) as zf:
            if zf.testzip() is not None:
                raise RuntimeError(f'{name} CRC 校验失败')
            names = zf.namelist()
        if name.endswith('_win64.zip') and 'ImageGeoTagger.exe' not in names:
            raise RuntimeError(f'{name} 内缺少 ImageGeoTagger.exe')
        if name.endswith('_macOS.zip') and not any(n.startswith('ImageGeoTagger.app/') for n in names):
            raise RuntimeError(f'{name} 内缺少 ImageGeoTagger.app')
    elif name.endswith('.tar.gz'):
        with tarfile.open(path, 'r:gz') as tf:
            names = tf.getnames()
        if 'ImageGeoTagger/ImageGeoTagger' not in names:
            raise RuntimeError(f'{name} 内缺少 ImageGeoTagger/ImageGeoTagger')


def collect_and_verify_artifacts(download_root, version, out_dir, overrides=None):
    """从 gh run download 目录收集 5 个安装包，先全部验证再原子写入 out_dir，返回路径列表。"""
    overrides = overrides or {}
    expected = expected_native_artifacts(version)
    found = {}
    for name in expected:
        src = overrides.get(name)
        if src is None:
            matches = []
            for cur, _dirs, files in os.walk(download_root):
                if name in files:
                    matches.append(os.path.join(cur, name))
            if len(matches) != 1:
                raise RuntimeError(f'在 CI 下载结果中查找 {name} 失败（匹配到 {len(matches)} 个）')
            src = matches[0]
        _verify_native_file(src, name)
        found[name] = src

    os.makedirs(out_dir, exist_ok=True)
    outputs = []
    for name in expected:
        target = os.path.join(out_dir, name)
        tmp = _atomic_temp(out_dir, '.copy.tmp')
        try:
            shutil.copyfile(found[name], tmp)
            _replace_tmp(tmp, target)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        outputs.append(target)
    return outputs


def run_all_platforms(root, out_dir=None, ref='master', timeout_minutes=45,
                      prefer_local=False, upload=False, release_tag=None,
                      poll_interval=10, sleep_fn=None, gh=None,
                      allow_system_perl_macos=False):
    """触发 GitHub Actions 在 macOS/Windows/Linux 原生并行构建，下载 5 个安装包到 out_dir 并核验。

    prefer_local=True 时，额外在本机原生构建当前平台并覆盖对应的 2/1/2 个本地安装包
    （例如 macOS 本机构建可保留官方内置 Perl 5.44.0 包，其余平台仍用 CI 产物）。
    upload=True 时把收集好的 5 个安装包上传到 v<版本> Release（--clobber 仅覆盖同名附件）。
    """
    import time
    gh = gh or _gh_bin()
    repo = DEFAULT_GH_REPO
    out_dir = out_dir or os.path.join(root, 'dist')
    sleep = sleep_fn or time.sleep
    _ensure_utf8_console()

    local_version = read_version(root)
    remote_sha, build_version = preflight_remote_ref(gh, ref, repo)
    print(f'全平台远程构建 ref={ref} sha={remote_sha[:12]} version={build_version}', flush=True)
    if upload and build_version != local_version:
        raise RuntimeError(
            f'远端 {ref} 版本 {build_version} 与本地版本 {local_version} 不一致，'
            '为避免把错版本包传进 Release，已在上传前中止（可去掉 --upload 仅下载到本地）。')

    # 认证预检：未登录直接给出明确提示，不空等轮询
    _gh(gh, ['auth', 'status'], timeout=30)

    before_ids = {r['databaseId'] for r in _list_workflow_runs(gh, repo)}
    out_text = _gh(gh, ['workflow', 'run', PACKAGES_WORKFLOW, '--repo', repo,
                        '--ref', ref, '-f', f'ref={ref}'])
    run_id = None
    m = re.search(r'/actions/runs/(\d+)', out_text or '')
    if m:
        run_id = int(m.group(1))

    deadline_find = time.monotonic() + 120
    while run_id is None and time.monotonic() < deadline_find:
        sleep(5)
        run_id = _find_new_run_id(_list_workflow_runs(gh, repo), before_ids, remote_sha)
    if run_id is None:
        raise RuntimeError(f'触发 {PACKAGES_WORKFLOW} 后 120s 内未找到新 run（远端 sha {remote_sha[:12]}）')

    run_url = f'https://github.com/{repo}/actions/runs/{run_id}'
    print(f'已触发 GitHub Actions 运行: {run_url}', flush=True)

    start_ts = time.monotonic()
    last_seen = {}
    while True:
        info = _gh_json(gh, ['run', 'view', str(run_id), '--repo', repo,
                             '--json', 'status,conclusion,url,jobs'])
        for j in info.get('jobs', []):
            key = j.get('databaseId') or j.get('name')
            state = (j.get('status'), j.get('conclusion'))
            if last_seen.get(key) != state:
                last_seen[key] = state
                print(f'  [{j.get("name")}] {state[0]} {state[1] or ""}'.rstrip(), flush=True)
        if info.get('status') == 'completed':
            break
        if time.monotonic() - start_ts > timeout_minutes * 60:
            raise RuntimeError(f'等待 CI 超时（>{timeout_minutes} 分钟），远端运行仍在继续: {run_url}')
        sleep(poll_interval)

    if info.get('conclusion') != 'success':
        failed = [j.get('name') for j in info.get('jobs', []) if j.get('conclusion') != 'success']
        raise RuntimeError(f'全平台 CI 构建失败（{info.get("conclusion")}），未下载也未上传: {run_url}\n'
                           f'未成功 job: {failed}；排查命令: gh run view {run_id} --repo {repo} --log-failed')

    dl_dir = tempfile.mkdtemp(prefix='igt-all-download-')
    try:
        print('三平台 CI 全部通过，正在下载构建产物...', flush=True)
        _gh(gh, ['run', 'download', str(run_id), '--repo', repo, '--dir', dl_dir], timeout=1800)
        overrides = {}
        if prefer_local:
            print(f'--prefer-local：在 {host_platform()} 本机额外构建原生包并覆盖对应产物...', flush=True)
            local_paths = build_native(root, host_platform())
            for p in local_paths:
                overrides[os.path.basename(p)] = p
        outputs = collect_and_verify_artifacts(dl_dir, build_version, out_dir, overrides=overrides)
    finally:
        shutil.rmtree(dl_dir, ignore_errors=True)

    sums_path = os.path.join(out_dir, f'ImageGeoTagger_v{build_version}_all_platforms_SHA256SUMS.txt')
    lines = []
    print('\n===== 全平台安装包清单 =====', flush=True)
    for p in outputs:
        s = sha256_file(p)
        size = os.path.getsize(p)
        print(f'{os.path.basename(p)}  {size} bytes  sha256={s}', flush=True)
        lines.append(f'{s}  {os.path.basename(p)}\n')
    print('============================\n', flush=True)
    _write_text(sums_path, ''.join(lines))
    print('已写入校验清单:', sums_path, flush=True)

    if upload:
        tag = release_tag or f'v{build_version}'
        upload_to_release(outputs, tag, root, gh=gh,
                          allow_system_perl_macos=allow_system_perl_macos)
    return outputs


def main(argv=None):
    parser = argparse.ArgumentParser(description='ImageGeoTagger 跨平台一键打包脚本')
    parser.add_argument('--all', action='store_true',
                        help='一键全平台打包：通过 GitHub Actions 并行构建 macOS/Windows/Linux 三平台原生包并下载到本地')
    parser.add_argument('--platform', default='auto',
                        choices=['auto', 'all', 'darwin', 'win32', 'linux'],
                        help='目标平台（默认 auto 本机平台原生构建；all 等价于 --all 走 CI 三平台并行构建）')
    parser.add_argument('--ref', default='master',
                        help='--all 模式使用的远端分支或 tag（须含三平台打包工作流，默认 master）')
    parser.add_argument('--out-dir', default=None,
                        help='--all 模式收集安装包的输出目录（默认 <项目根>/dist）')
    parser.add_argument('--prefer-local', action='store_true',
                        help='配合 --all：额外在本机原生构建当前平台并覆盖对应本地安装包（如 macOS 本机保留内置 Perl 包）')
    parser.add_argument('--timeout-minutes', type=float, default=45,
                        help='--all 模式等待 GitHub Actions 的最长分钟数（默认 45，含 Perl 源码编译）')
    parser.add_argument('--allow-system-perl-macos', action='store_true',
                        help='显式允许上传未内置 Perl 的 macOS 包（不推荐，默认严格拦截以保护官方内置 Perl 承诺）')
    parser.add_argument('--prepare-exiftool', action='store_true',
                        help='exiftool/ 缺失或不完整时自动从 Chocolatey / 系统 ExifTool 准备')
    parser.add_argument('--install-deps', action='store_true',
                        help='允许通过 choco 自动安装系统 ExifTool（Windows）')
    parser.add_argument('--run-tests', action='store_true', help='本地模式打包前先运行全量 pytest')
    parser.add_argument('--skip-build', action='store_true', help='跳过 PyInstaller，复用 dist/ 中已有二进制')
    parser.add_argument('--skip-smoke', action='store_true', help='跳过打包后的运行时冒烟测试（不推荐）')
    parser.add_argument('--no-fresh-cache', action='store_true', help='复用默认 PyInstaller 缓存而非临时新缓存')
    parser.add_argument('--no-src', action='store_true', help='本地模式不同时生成 src.tar.gz / src.zip')
    parser.add_argument('--upload', action='store_true',
                        help='打包后调用 gh 上传到 Release（--clobber 仅覆盖同名附件；--all 模式只传 5 个安装包不动源码包）')
    parser.add_argument('--release-tag', default=None, help='Release tag 名（默认 v<版本号>）')
    args = parser.parse_args(argv)
    _ensure_utf8_console()

    root = ROOT
    if args.all or args.platform == 'all':
        try:
            run_all_platforms(
                root, out_dir=args.out_dir, ref=args.ref,
                timeout_minutes=args.timeout_minutes,
                prefer_local=args.prefer_local, upload=args.upload,
                release_tag=args.release_tag,
                allow_system_perl_macos=args.allow_system_perl_macos)
        except subprocess.CalledProcessError as exc:
            raise SystemExit(f'命令执行失败（退出码 {exc.returncode}）: {exc.cmd}') from exc
        except Exception as exc:
            raise SystemExit(f'全平台打包失败: {exc}') from exc
        return []

    target = host_platform() if args.platform == 'auto' else args.platform
    if target != host_platform():
        raise SystemExit(
            f'PyInstaller 不支持交叉编译：当前系统为 {host_platform()}，无法构建 {target}。'
            '如需一次得到三平台安装包，请使用 --all（走 GitHub Actions 原生并行构建）。')

    try:
        artifacts = build_native(
            root, target, skip_build=args.skip_build,
            fresh_cache=not args.no_fresh_cache, smoke=not args.skip_smoke,
            prepare=args.prepare_exiftool, install_deps=args.install_deps,
            run_tests=args.run_tests)
        if not args.no_src:
            artifacts += build_source_archives(root)
        print_artifacts(artifacts)
        if args.upload:
            tag = args.release_tag or f"v{read_version(root)}"
            upload_to_release(artifacts, tag, root,
                              allow_system_perl_macos=args.allow_system_perl_macos)
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f'命令执行失败（退出码 {exc.returncode}）: {exc.cmd}') from exc
    except Exception as exc:
        raise SystemExit(f'打包失败: {exc}') from exc
    return artifacts


if __name__ == '__main__':
    main()
