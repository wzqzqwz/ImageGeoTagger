"""第四十九轮：RAW 播放只显示小图的根因修复——Pillow 把 NEF 当 TIFF 解出 IFD0 小缩略图

问题：Nikon NEF 等 TIFF 容器 RAW 会被 Pillow 当作普通 TIFF 打开，读到 IFD0 里的
160x120 RGB 缩略图并「解码成功」；原多级解码链在 Pillow 成功后立即返回，导致后续
sips / 内置解码 / ExifTool 全尺寸预览（JpgFromRaw）都没有机会执行，播放窗口里只显示
一张很小的缩略图。

修复：RAW 扩展名下，Pillow 解出的结果若明显小于显示区（未接近铺满显示区），不再
直接返回，而是作为兜底候选继续走完整解码链，取像素面积最大的结果；只有所有完整
解码都失败时才退回这张缩略图。非 RAW 格式保持原行为（Pillow 成功即返回）。

覆盖：
  - RAW 扩展名 + Pillow 解出小缩略图 → 继续走 ExifTool 取全尺寸 JpgFromRaw（充满窗口）
  - RAW 扩展名 + 所有其它解码器失败 → 回退 Pillow 缩略图（不抛异常）
  - macOS：Pillow 解出缩略图后继续走 sips 完整解码，且不先调 ExifTool
  - RAW 扩展名 + Pillow 结果已铺满显示区 → 直接返回，不再调用外部工具
  - 非 RAW 格式 Pillow 成功即返回（小图不放大、不调用其它解码器）
"""

import io
import sys
from types import SimpleNamespace

import pytest
from PIL import Image

import ui.slideshow as sw


def _jpeg_bytes(size=(1600, 1200), color=(200, 20, 20)):
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, format='JPEG')
    return buf.getvalue()


def _fake_nef_thumbnail(path, size=(160, 120), color=(0, 200, 0)):
    """写一个 Pillow 可当 TIFF 打开的假 NEF（IFD0 为小尺寸 RGB 缩略图）。"""
    Image.new('RGB', size, color).save(str(path), format='TIFF')
    return path


class _RunStub:
    def __init__(self, handler):
        self.calls = []
        self.handler = handler

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        return self.handler(args, kwargs)


def _ok(stdout=b'', stderr=b'', returncode=0):
    return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)


def test_raw_source_extensions_membership():
    for ext in ('.nef', '.dng', '.cr2', '.arw', '.rw2', '.orf', '.raf'):
        assert ext in sw._RAW_SOURCE_EXTENSIONS
    for ext in ('.jpg', '.png', '.tif', '.tiff', '.heic', '.exr'):
        assert ext not in sw._RAW_SOURCE_EXTENSIONS


def test_raw_pillow_thumbnail_ignored_when_exiftool_has_full_size(
        tmp_path, monkeypatch):
    f = _fake_nef_thumbnail(tmp_path / '2017-03-17_12-17-30_001.NEF')
    # 确认 Pillow 确实把它当 TIFF 解出了小缩略图
    with Image.open(str(f)) as im:
        assert im.format == 'TIFF' and im.size == (160, 120)

    monkeypatch.setattr(sw.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(sw, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
    monkeypatch.setattr(sw.shutil, 'which', lambda name: None)
    small = _jpeg_bytes((570, 375), (0, 200, 0))
    full = _jpeg_bytes((1600, 1200), (200, 20, 20))

    et_calls = []

    def fake_binary(tool, args, timeout=None):
        et_calls.append((tool, list(args)))
        tag = args[1].lstrip('-') if len(args) > 1 else ''
        return _ok(stdout={'PreviewImage': small, 'JpgFromRaw': full}.get(tag, b''))

    monkeypatch.setattr(sw, 'run_exiftool_binary', fake_binary)
    img = sw.load_slideshow_image(str(f), 800, 600)
    # 不能停在 Pillow 的 160x120 缩略图；应取全尺寸 JpgFromRaw 铺满显示区
    assert img.size == (800, 600)
    r, g, b = img.getpixel((400, 300))
    assert r > 150 and g < 80
    assert any(tool == '/fake/exiftool' for tool, _args in et_calls)


def test_raw_pillow_thumbnail_fallback_when_all_decoders_fail(
        tmp_path, monkeypatch):
    f = _fake_nef_thumbnail(tmp_path / 'photo.nef')
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(sw, 'get_exiftool_cached', lambda: (False, None))
    monkeypatch.setattr(sw.shutil, 'which', lambda name: None)
    img = sw.load_slideshow_image(str(f), 800, 600)
    # 回退 160x120 缩略图：小于显示区按实际尺寸显示（不放大）
    assert img.size == (160, 120)
    assert img.getpixel((10, 10))[1] > 150  # 绿色缩略图


def test_macos_raw_pillow_thumbnail_then_sips_full_size(tmp_path, monkeypatch):
    f = _fake_nef_thumbnail(tmp_path / 'photo.nef')
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(sw, '_SIPS_BIN', sys.executable)
    monkeypatch.setattr(sw, 'get_exiftool_cached',
                        lambda: (_ for _ in ()).throw(
                            AssertionError('sips 成功时不应再调 ExifTool')))
    full = _jpeg_bytes((1200, 800), (20, 20, 200))

    def handler(args, kw):
        assert args[0] == sys.executable, args
        out = args[args.index('--out') + 1]
        with open(out, 'wb') as fh:
            fh.write(full)
        return _ok()

    stub = _RunStub(handler)
    monkeypatch.setattr(sw.subprocess, 'run', stub)
    img = sw.load_slideshow_image(str(f), 800, 600)
    assert img.size == (800, 533)
    r, g, b = img.getpixel((400, 300))
    assert b > 150 and r < 80
    assert len(stub.calls) == 1 and stub.calls[0][0] == sys.executable


def test_raw_pillow_large_result_returns_without_extra_decoders(
        tmp_path, monkeypatch):
    f = _fake_nef_thumbnail(tmp_path / 'big.nef', size=(1600, 1200))
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(sw, '_SIPS_BIN', sys.executable)
    monkeypatch.setattr(sw, 'get_exiftool_cached',
                        lambda: (_ for _ in ()).throw(AssertionError('不应调 ExifTool')))
    monkeypatch.setattr(sw.subprocess, 'run',
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError('不应调外部程序')))
    img = sw.load_slideshow_image(str(f), 800, 600)
    assert img.size == (800, 600)


def test_non_raw_pillow_success_returns_immediately(tmp_path, monkeypatch):
    f = tmp_path / 'small.png'
    Image.new('RGB', (100, 100), (10, 20, 30)).save(str(f))
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(sw, 'get_exiftool_cached',
                        lambda: (_ for _ in ()).throw(AssertionError('不应调 ExifTool')))
    monkeypatch.setattr(sw.subprocess, 'run',
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError('不应调外部程序')))
    img = sw.load_slideshow_image(str(f), 800, 600)
    assert img.size == (100, 100)  # 100x100 小于显示区，按实际尺寸显示
