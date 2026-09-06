# -*- mode: python ; coding: utf-8 -*-

import os
import sys
import platform as _platform
import shutil

block_cipher = None

app_dir = os.path.dirname(os.path.abspath(sys.argv[0]))
entry_point = os.path.join(app_dir, '__main__.py')
locale_dir = os.path.join(app_dir, 'locales')
icon_dir = os.path.join(app_dir, 'icons')
exiftool_dir = os.path.join(app_dir, 'exiftool')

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
_upx = shutil.which('upx') is not None

# exiftool 数据（脚本 + perl 库）
exiftool_datas = []
if os.path.isdir(exiftool_dir):
    for root, dirs, files in os.walk(exiftool_dir):
        rel_root = os.path.relpath(root, app_dir)
        for f in files:
            src = os.path.join(root, f)
            exiftool_datas.append((src, rel_root))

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
    hiddenimports=[
        'tkinterdnd2',
        'exifread',
        'piexif',
        'PIL',
        'PIL._tkinter_finder',
        'objc',
        'Foundation',
        'AppKit',
    ],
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
