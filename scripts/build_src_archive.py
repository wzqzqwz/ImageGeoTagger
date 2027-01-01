#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""可重现的源码包构建脚本（生成 dist/ImageGeoTagger_v<版本>_src.zip / .tar.gz）

用途：替代手工挑选文件的临时打包命令，保证：
1. 文件成员固定由规则产生（业务代码、tests、locales、icons、scripts、spec、
   依赖与 pytest 配置、README/LICENSE，以及按项目惯例随源码包归档的根目录
   审核/修复/发布说明 Markdown 报告），不因未跟踪新测试文件而漏打；
2. 明确排除 exiftool/（平台二进制，源码仓库不跟踪）、build/、dist/、backups/、
   隐藏目录/文件（.git/.imagegeotagger/.workbuddy*/.DS_Store）与 __pycache__/*.pyc；
   例外：白名单显式列出的 `.gitattributes` 与 `.github/`（CI 工作流）随源码包归档，
   因为仓库内测试会读取这两个文件（换行规则与三平台 CI 矩阵断言）；
3. 压缩包内统一以 POSIX 分隔符并带 ``ImageGeoTagger/`` 顶层前缀，先写同目录临时
   文件再 ``os.replace`` 原子替换，不残留半截归档。

用法：
    python scripts/build_src_archive.py
    python scripts/build_src_archive.py --out-dir /tmp/src-dist
"""
import argparse
import os
import re
import tarfile
import tempfile
import zipfile

ARC_ROOT = 'ImageGeoTagger'

_ROOT_FILES = {
    '.gitattributes',
    '.gitignore',
    'ImageGeoTagger.spec',
    'LICENSE',
    'README.md',
    '__init__.py',
    '__main__.py',
    'config.py',
    'icon.icns',
    'icon.ico',
    'icon.png',
    'main.py',
    'pytest.ini',
    'requirements-build.txt',
    'requirements-lock.txt',
    'requirements.txt',
}

_INCLUDE_DIRS = ('icons', 'locales', 'models', 'scripts', 'services', 'tests', 'ui', 'utils')
# 隐藏目录中显式随源码包归档的目录（CI 工作流；仓库测试会读取其中的文件）
_INCLUDE_HIDDEN_DIRS = ('.github',)
# 隐藏的根目录文件白名单（换行规则；同上）
_HIDDEN_ROOT_FILES = {'.gitattributes'}
_REPORT_PREFIXES = ('审核报告_', '修复报告_', '发布说明_', '发版报告_', '发版摘要_')
_SKIP_DIR_NAMES = {'__pycache__', 'backups', 'build', 'dist', 'exiftool'}
_SKIP_FILE_SUFFIXES = {'.pyc', '.pyo'}


def read_version(root):
    init_path = os.path.join(root, '__init__.py')
    with open(init_path, 'r', encoding='utf-8-sig') as f:
        text = f.read()
    m = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', text)
    if not m:
        raise RuntimeError('无法从 __init__.py 读取 __version__')
    return m.group(1)


def _is_hidden_or_excluded(rel_posix, allow_hidden_prefix=False):
    """判断相对路径是否应排除。

    allow_hidden_prefix=True 时允许路径第一段为隐藏名（用于白名单显式列出的
    `.gitattributes` 与 `.github/` 目录），其余层级仍按隐藏/排除规则过滤。
    """
    parts = rel_posix.split('/')
    for idx, part in enumerate(parts[:-1]):
        if part in _SKIP_DIR_NAMES:
            return True
        if part.startswith('.') and not (allow_hidden_prefix and idx == 0):
            return True
    name = parts[-1]
    if (name.startswith('.') or name == '.DS_Store') and not (
            allow_hidden_prefix and len(parts) == 1):
        return True
    if os.path.splitext(name)[1].lower() in _SKIP_FILE_SUFFIXES:
        return True
    return False


def collect_source_files(root):
    """按固定规则收集源码包相对 POSIX 路径列表（升序、跨平台一致）"""
    root = os.path.abspath(root)
    rels = []

    for name in sorted(_ROOT_FILES):
        full = os.path.join(root, name)
        allow_hidden = name in _HIDDEN_ROOT_FILES
        if (os.path.isfile(full)
                and not _is_hidden_or_excluded(name, allow_hidden_prefix=allow_hidden)):
            rels.append(name)
    for name in sorted(os.listdir(root)):
        full = os.path.join(root, name)
        if (name.endswith('.md') and name.startswith(_REPORT_PREFIXES)
                and os.path.isfile(full) and not _is_hidden_or_excluded(name)):
            rels.append(name)

    for d in _INCLUDE_DIRS + _INCLUDE_HIDDEN_DIRS:
        base = os.path.join(root, d)
        if not os.path.isdir(base):
            continue
        allow_hidden = d in _INCLUDE_HIDDEN_DIRS
        for cur, dirs, files in os.walk(base):
            # 原地过滤目录名，确保不进入 __pycache__ 或隐藏/排除目录
            dirs[:] = sorted(
                x for x in dirs if not x.startswith('.') and x not in _SKIP_DIR_NAMES)
            rel_dir = os.path.relpath(cur, root).replace(os.sep, '/')
            for fn in sorted(files):
                rel = f'{rel_dir}/{fn}'
                if not _is_hidden_or_excluded(rel, allow_hidden_prefix=allow_hidden):
                    if os.path.isfile(os.path.join(cur, fn)):
                        rels.append(rel)

    return sorted(set(rels))


def build_src_archives(root=None, out_dir=None):
    """构建 src.zip 与 src.tar.gz，返回 (zip_path, tar_path) 绝对路径元组"""
    root = os.path.abspath(root or os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    version = read_version(root)
    out_dir = os.path.abspath(out_dir or os.path.join(root, 'dist'))
    os.makedirs(out_dir, exist_ok=True)

    rels = collect_source_files(root)
    base_name = f'{ARC_ROOT}_v{version}_src'

    def _atomic_write(target_path, writer):
        fd, tmp_path = tempfile.mkstemp(
            dir=out_dir, prefix='.src-build-', suffix='.tmp')
        os.close(fd)
        try:
            writer(tmp_path)
            # mkstemp 固定创建 0600 临时文件，直接 replace 会让源码包权限退化为
            # 0600（仅属主可读）；统一补齐为常规可读权限 0644
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, target_path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        return target_path

    zip_path = os.path.join(out_dir, base_name + '.zip')
    tar_path = os.path.join(out_dir, base_name + '.tar.gz')

    def _write_zip(tmp_path):
        with zipfile.ZipFile(tmp_path, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
            for rel in rels:
                zf.write(os.path.join(root, rel), arcname=f'{ARC_ROOT}/{rel}')

    def _write_tar(tmp_path):
        with tarfile.open(tmp_path, 'w:gz') as tf:
            for rel in rels:
                tf.add(os.path.join(root, rel), arcname=f'{ARC_ROOT}/{rel}', recursive=False)

    _atomic_write(zip_path, _write_zip)
    _atomic_write(tar_path, _write_tar)
    return zip_path, tar_path


def main():
    parser = argparse.ArgumentParser(description='构建可重现的 ImageGeoTagger 源码包')
    parser.add_argument('--root', default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        help='项目根目录（默认取脚本所在目录的上一级）')
    parser.add_argument('--out-dir', default=None, help='输出目录（默认 <root>/dist）')
    args = parser.parse_args()
    zpath, tpath = build_src_archives(args.root, args.out_dir)
    print('已生成源码包:')
    print('  ', zpath)
    print('  ', tpath)
    print('  文件数:', len(collect_source_files(args.root)))


if __name__ == '__main__':
    main()
