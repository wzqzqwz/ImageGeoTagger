# -*- mode: python ; coding: utf-8 -*-

import os
import sys
import platform as _platform
import shutil

block_cipher = None

# 必须用 PyInstaller 注入的 SPECPATH（spec 所在目录的绝对路径）作为项目根：
# PyInstaller 执行 spec 时不修改 sys.argv[0]，直接 pyinstaller ImageGeoTagger.spec
# 或 python -m PyInstaller 运行时 sys.argv[0] 指向 pyinstaller 脚本 / __main__.py，
# 按 sys.argv[0] 推导会把 app_dir 错算到 Python bin / site-packages 目录导致中止构建。
app_dir = SPECPATH
entry_point = os.path.join(app_dir, '__main__.py')
locale_dir = os.path.join(app_dir, 'locales')
icon_dir = os.path.join(app_dir, 'icons')
exiftool_dir = os.path.join(app_dir, 'exiftool')

# 从 __init__.py 动态读取版本号，避免发版时遗漏同步 spec 里的版本号
_app_version = '3.1.70'
try:
    _init_path = os.path.join(app_dir, '__init__.py')
    with open(_init_path, 'r', encoding='utf-8') as _f:
        import re
        _m = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', _f.read())
        if _m:
            _app_version = _m.group(1)
except Exception:
    pass

_system = _platform.system()
_icon_path = None
if _system == 'Windows':
    for cand in [os.path.join(app_dir, 'icon.ico'), os.path.join(icon_dir, 'icon.ico')]:
        if os.path.isfile(cand):
            _icon_path = cand
            break
elif _system == 'Darwin':
    for cand in [os.path.join(app_dir, 'icon.icns'), os.path.join(icon_dir, 'icon.icns')]:
        if os.path.isfile(cand):
            _icon_path = cand
            break
else:
    for cand in [os.path.join(icon_dir, 'icon.png'), os.path.join(app_dir, 'icon.png')]:
        if os.path.isfile(cand):
            _icon_path = cand
            break
# 默认禁用 UPX：避免随构建机是否安装 UPX 产生不可复现产物，以及压缩内置
# Perl/Mach-O 破坏签名或启动的风险；确需压缩时显式设 IGT_UPX=1 开启
_upx = os.environ.get('IGT_UPX', '0').strip().lower() in ('1', 'true', 'yes')

# macOS 最低系统版本：官方发布产物为 arm64 且内置 Perl（minos 11.0），默认 11.0；
# 自行在旧系统/Intel Mac 上打包且未放入内置 Perl 时默认 10.15（PyInstaller 6 下限），
# 也可用环境变量 IGT_LS_MINIMUM_SYSTEM_VERSION 显式覆盖（如 10.15 / 11.0）
_ls_min_system = os.environ.get('IGT_LS_MINIMUM_SYSTEM_VERSION', '').strip()
if not _ls_min_system:
    _has_bundled_perl = os.path.isfile(
        os.path.join(exiftool_dir, 'perl', 'bin', 'perl'))
    _ls_min_system = '11.0' if _has_bundled_perl else '10.15'

# exiftool 数据（脚本 + perl 库）
exiftool_datas = []
if os.path.isdir(exiftool_dir):
    for root, dirs, files in os.walk(exiftool_dir):
        # 跳过隐藏目录/隐藏文件（如 ExifTool 自解压残留 .new.XXXXXX）：
        # 它们不属于运行时依赖，不应被打进应用包
        dirs[:] = [d for d in dirs if not d.startswith('.')]
        rel_root = os.path.relpath(root, app_dir)
        for f in files:
            if f.startswith('.'):
                continue
            src = os.path.join(root, f)
            exiftool_datas.append((src, rel_root))

# 源码仓库不含 exiftool/（.gitignore 排除）：缺失时若静默继续，会产出不含
# ExifTool 的可执行文件，非 JPEG 图像（PNG/TIFF/WebP/HEIC/GIF）、RAW、视频、
# 音频的写入与非 JPEG 日期补读将全部失败。除非显式设置 IGT_ALLOW_NO_EXIFTOOL=1，
# 否则直接中止构建并提示放置位置。
if not exiftool_datas and os.environ.get('IGT_ALLOW_NO_EXIFTOOL') != '1':
    raise SystemExit(
        '构建中止：未找到 exiftool/ 目录（应包含当前平台的 exiftool 脚本/'
        '可执行文件与 perl 库）。请先按 README「打包为独立可执行文件」说明'
        '放入 ExifTool；如确需构建不含 ExifTool 的版本，请设置环境变量 '
        'IGT_ALLOW_NO_EXIFTOOL=1。')

# macOS 专属的 PyObjC 模块只在 macOS 构建时声明为 hidden imports：
# 其它平台找不到这些模块会在构建日志里产生 ERROR（PyInstaller 不中止构建，
# 但容易被误判为构建失败）
_hiddenimports = [
    'tkinterdnd2',
    'exifread',
    'piexif',
    'PIL',
    'PIL._tkinter_finder',
]
if _system == 'Darwin':
    _hiddenimports += ['objc', 'Foundation', 'AppKit']

a = Analysis(
    [entry_point],
    pathex=[app_dir],
    binaries=[],
    datas=[
        (locale_dir, 'locales'),
        (icon_dir, 'icons'),
        (os.path.join(app_dir, 'icon.ico'), '.'),
        (os.path.join(app_dir, 'icons', 'icon.png'), '.'),
    ] + exiftool_datas,
    hiddenimports=_hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

# 单文件模式：所有内容（含 ExifTool 的 19MB perl 库）被打进 PKG 存档并 zlib 压缩
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='ImageGeoTagger',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=_upx,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=_icon_path,
    bundle_identifier='com.imagegeotagger.app',
)

# macOS：把单文件可执行打包成标准 .app 应用包（含 Info.plist + 图标 + 签名），
# 双击即可运行，无需手动组装 Contents 结构。
if _system == 'Darwin':
    app = BUNDLE(
        exe,
        name='ImageGeoTagger.app',
        icon=_icon_path,
        bundle_identifier='com.imagegeotagger.app',
        info_plist={
            'CFBundleDisplayName': 'ImageGeoTagger',
            'CFBundleName': 'ImageGeoTagger',
            'CFBundleShortVersionString': _app_version,
            'CFBundleVersion': _app_version,
            'CFBundleLocalizations': ['zh_CN', 'en', 'fr', 'ru', 'es', 'ar'],
            'CFBundleDevelopmentRegion': 'zh_CN',
            'LSApplicationCategoryType': 'public.app-category.photography',
            'LSMinimumSystemVersion': _ls_min_system,
            'NSHighResolutionCapable': True,
        },
    )

