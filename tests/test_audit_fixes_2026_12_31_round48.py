"""第四十八轮：RAW 内嵌预览优先取最大尺寸（避免只显示小缩略图）回归测试

问题：Nikon NEF 等 RAW 的 PreviewImage 只是 160x120 小缩略图，JpgFromRaw 才是
全尺寸原图；原实现取到第一个非空预览就返回，导致按顺序播放窗口里只显示很小的
缩略图。现改为同时读取各内嵌预览标签、按图像头尺寸选像素面积最大的一张。

覆盖：
  - PreviewImage 很小、JpgFromRaw 为全尺寸时，显示 JpgFromRaw（充满窗口显示区）
  - JpgFromRaw 为空时回退 PreviewImage
  - PreviewImage 反而更大时选 PreviewImage
  - 最大的一张损坏无法解码时，回退到次大的可解码预览
  - 全部标签为空或损坏时抛错，由上层继续尝试其它引擎
  - 查询顺序保持 PreviewImage → JpgFromRaw（兼容既有行为约定）
"""

import io
import sys
from types import SimpleNamespace

import pytest
from PIL import Image

import ui.slideshow as sw


def _jpeg_bytes(size=(400, 200), color=(200, 50, 50)):
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, format='JPEG')
    return buf.getvalue()


class _RunStub:
    def __init__(self, handler):
        self.calls = []
        self.handler = handler

    def __call__(self, args, **kwargs):
        self.calls.append(list(args))
        return self.handler(args, kwargs)


def _ok(stdout=b'', stderr=b'', returncode=0):
    return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)


def _exiftool_stub(monkeypatch, tag_payloads):
    monkeypatch.setattr(sw, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(sw.shutil, 'which', lambda name: None)
    calls = []

    def fake_binary(tool, args, timeout=None):
        call_args = list(args)
        calls.append(call_args)
        tag = call_args[1].lstrip('-') if len(call_args) > 1 else ''
        return _ok(stdout=tag_payloads.get(tag, b''))

    monkeypatch.setattr(sw, 'run_exiftool_binary', fake_binary)
    return SimpleNamespace(calls=calls)


def test_small_previewimage_large_jpgfromraw_picks_full_size(tmp_path, monkeypatch):
    f = tmp_path / '2018-04-28_11-12-27.NEF'
    f.write_bytes(b'fake-nef')
    small = _jpeg_bytes((160, 120), (10, 200, 10))
    full = _jpeg_bytes((1600, 1200), (200, 10, 10))
    stub = _exiftool_stub(monkeypatch, {'PreviewImage': small, 'JpgFromRaw': full})

    img = sw.load_slideshow_image(str(f), 800, 600)
    # 选中 1600x1200 的 JpgFromRaw → 等比缩放到显示区 800x600（充满窗口）
    assert img.size == (800, 600)
    # 颜色来自全尺寸 JpgFromRaw（红色），而不是小缩略图（绿色）
    r, g, b = img.getpixel((img.width // 2, img.height // 2))
    assert r > 150 and g < 80
    # 查询顺序：先 PreviewImage 再 JpgFromRaw
    tags = [c[1] for c in stub.calls]
    assert tags == ['-PreviewImage', '-JpgFromRaw']


def test_small_preview_alone_is_upscaled_to_fill_display(tmp_path, monkeypatch):
    f = tmp_path / 'old.nef'
    f.write_bytes(b'fake-nef')
    small = _jpeg_bytes((160, 120))
    _exiftool_stub(monkeypatch, {'PreviewImage': small, 'JpgFromRaw': b''})
    img = sw.load_slideshow_image(str(f), 800, 600)
    # JpgFromRaw 缺失时回退 PreviewImage，小于显示区按实际尺寸显示
    assert img.size == (160, 120)


def test_previewimage_larger_than_jpgfromraw_is_chosen(tmp_path, monkeypatch):
    f = tmp_path / 'photo.arw'
    f.write_bytes(b'fake-arw')
    big = _jpeg_bytes((1200, 800), (10, 10, 200))
    small = _jpeg_bytes((320, 240), (200, 200, 10))
    _exiftool_stub(monkeypatch, {'PreviewImage': big, 'JpgFromRaw': small})
    img = sw.load_slideshow_image(str(f), 600, 600)
    assert img.size == (600, 400)
    r, g, b = img.getpixel((100, 100))
    assert b > 150 and r < 80


def test_corrupt_large_preview_falls_back_to_decodable_preview(
        tmp_path, monkeypatch):
    f = tmp_path / 'photo.nef'
    f.write_bytes(b'fake-nef')
    corrupt = b'\xff\xd8\xff\xe0' + b'garbage' * 20
    good = _jpeg_bytes((320, 240))
    _exiftool_stub(monkeypatch, {'PreviewImage': good, 'JpgFromRaw': corrupt})
    img = sw.load_slideshow_image(str(f), 600, 600)
    assert img.size == (320, 240)  # 320x240 小于显示区，按实际尺寸显示


def test_all_previews_unusable_raises_from_helper(tmp_path, monkeypatch):
    f = tmp_path / 'photo.nef'
    f.write_bytes(b'fake-nef')
    _exiftool_stub(monkeypatch, {'PreviewImage': b'', 'JpgFromRaw': b''})
    with pytest.raises(RuntimeError):
        sw._decode_via_exiftool_preview(str(f), 100, 100)


def test_all_previews_corrupt_raises_from_helper(tmp_path, monkeypatch):
    f = tmp_path / 'photo.nef'
    f.write_bytes(b'fake-nef')
    bad = b'\xff\xd8\xff\xe0' + b'garbage' * 20
    _exiftool_stub(monkeypatch, {'PreviewImage': bad, 'JpgFromRaw': bad})
    with pytest.raises(Exception):
        sw._decode_via_exiftool_preview(str(f), 100, 100)


def test_macos_sips_failure_then_exiftool_picks_full_size(tmp_path, monkeypatch):
    """模拟截图场景：macOS 上 sips 解不了该 NEF、内置解码器不支持，最终 ExifTool 取全尺寸原图。"""
    f = tmp_path / '2018-04-28_11-12-27.NEF'
    f.write_bytes(b'fake-nef-not-tiff')
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(sw, '_SIPS_BIN', sys.executable)
    monkeypatch.setattr(sw, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
    monkeypatch.setattr(sw.shutil, 'which', lambda name: None)
    small = _jpeg_bytes((160, 120))
    full = _jpeg_bytes((1600, 1200))
    ran = []

    def handler(args, kw):
        ran.append(list(args))
        if args and args[0] == sys.executable:
            return _ok(stderr=b'cannot decode', returncode=1)
        return _ok()

    et_calls = []

    def fake_binary(tool, args, timeout=None):
        call_args = list(args)
        et_calls.append((tool, call_args))
        tag = call_args[1].lstrip('-')
        return _ok(stdout={'PreviewImage': small, 'JpgFromRaw': full}.get(tag, b''))

    monkeypatch.setattr(sw.subprocess, 'run', _RunStub(handler))
    monkeypatch.setattr(sw, 'run_exiftool_binary', fake_binary)
    img = sw.load_slideshow_image(str(f), 800, 600)
    assert img.size == (800, 600)
    assert any(c[0] == sys.executable for c in ran)
    tags = [args[1] for tool, args in et_calls if tool == '/fake/exiftool']
    assert tags == ['-PreviewImage', '-JpgFromRaw']
