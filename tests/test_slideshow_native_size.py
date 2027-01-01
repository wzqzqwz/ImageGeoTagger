"""按顺序播放：文件尺寸小于显示区时按实际尺寸显示（只缩小、不放大）。

覆盖：
- `_resize_to_fit`：宽或高小于显示区时不放大；某一边超出显示区时才等比缩小
- `load_slideshow_image`：Pillow 直解的小图保持原始像素尺寸，大图仍缩小适应窗口
- ExifTool 内嵌预览：预览小于显示区时保持预览原尺寸
- ImageMagick / ffmpeg 外部兜底：不把小图预放大到显示区尺寸
"""

import io
import subprocess

from PIL import Image

from ui import slideshow as sw


def _make_png(path, size, color=(120, 160, 200)):
    Image.new('RGB', size, color).save(str(path))
    return str(path)


def test_resize_to_fit_keeps_small_image_native_size():
    out = sw._resize_to_fit(Image.new('RGB', (80, 40)), 400, 400)
    assert out.size == (80, 40)
    assert out.mode == 'RGB'


def test_resize_to_fit_keeps_partially_smaller_image_native_size():
    # 宽小高大 → 高度超出，需等比缩小到显示高度内
    out = sw._resize_to_fit(Image.new('RGB', (100, 1200)), 800, 600)
    assert out.size == (50, 600)
    # 宽大高小 → 宽度超出，需等比缩小到显示宽度内
    out = sw._resize_to_fit(Image.new('RGB', (1600, 50)), 800, 600)
    assert out.size == (800, 25)


def test_load_slideshow_image_small_png_shows_at_native_size(tmp_path):
    path = _make_png(tmp_path / 'small.png', (320, 200))
    img = sw.load_slideshow_image(path, 1280, 960)
    assert img.size == (320, 200)


def test_load_slideshow_image_large_png_still_scales_down(tmp_path):
    path = _make_png(tmp_path / 'large.png', (2560, 1440))
    img = sw.load_slideshow_image(path, 1280, 960)
    assert img.size == (1280, 720)


def test_exiftool_preview_smaller_than_window_keeps_native_size(
        tmp_path, monkeypatch):
    data = io.BytesIO()
    Image.new('RGB', (200, 150), (10, 20, 30)).save(data, format='JPEG')
    raw = data.getvalue()
    monkeypatch.setattr(sw, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))

    def fake_run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 0, stdout=raw, stderr=b'')

    monkeypatch.setattr(sw.subprocess, 'run', fake_run)
    img = sw._decode_via_exiftool_preview(str(tmp_path / 'a.dng'), 1280, 960)
    assert img.size == (200, 150)


def test_imagemagick_small_output_not_upscaled(tmp_path, monkeypatch):
    buf = io.BytesIO()
    Image.new('RGB', (120, 90)).save(buf, format='JPEG')
    raw = buf.getvalue()
    monkeypatch.setattr(sw.shutil, 'which',
                        lambda name: '/usr/bin/magick' if name == 'magick' else None)

    def fake_run(cmd, **kw):
        # ImageMagick 带 '>' 参数不会放大原图，输出仍是 120x90
        assert any(str(a).endswith('>') for a in cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=raw, stderr=b'')

    monkeypatch.setattr(sw.subprocess, 'run', fake_run)
    img = sw._decode_via_imagemagick(str(tmp_path / 'a.jxl'), 1280, 960)
    assert img.size == (120, 90)


def test_ffmpeg_command_uses_no_upscale_filter(tmp_path, monkeypatch):
    buf = io.BytesIO()
    Image.new('RGB', (80, 40)).save(buf, format='PNG')
    raw = buf.getvalue()
    monkeypatch.setattr(sw.shutil, 'which',
                        lambda name: '/fake/ffmpeg' if name == 'ffmpeg' else None)
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=raw, stderr=b'')

    monkeypatch.setattr(sw.subprocess, 'run', fake_run)
    img = sw._decode_via_ffmpeg(str(tmp_path / 'a.jxl'), 800, 600)
    assert img.size == (80, 40)
    vf = calls[0][calls[0].index('-vf') + 1]
    assert 'min(iw,800)' in vf and 'min(ih,600)' in vf


def test_ffmpeg_filter_real_binary_preserves_small_size(tmp_path):
    ffmpeg = '/opt/homebrew/bin/ffmpeg'
    import os
    import shutil
    real = ffmpeg if os.path.isfile(ffmpeg) else shutil.which('ffmpeg')
    if not real:
        import pytest
        pytest.skip('ffmpeg not installed')
    src = tmp_path / 'tiny.png'
    Image.new('RGB', (64, 48), (200, 10, 10)).save(str(src))
    # 直接构造 ffmpeg 缩放命令（绕过 load 链，验证 filter 参数本身不放大）
    r = subprocess.run(
        [real, '-nostdin', '-v', 'error', '-i', str(src), '-frames:v', '1',
         '-vf', f"scale='min(iw,{1280})':'min(ih,{960})':force_original_aspect_ratio=decrease",
         '-f', 'image2pipe', '-vcodec', 'png', '-'],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20,
        stdin=subprocess.DEVNULL)
    assert r.returncode == 0
    with Image.open(io.BytesIO(r.stdout)) as im:
        assert im.size == (64, 48)
