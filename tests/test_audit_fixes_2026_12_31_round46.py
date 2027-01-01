"""第四十六轮：按顺序播放扩展支持更多文件类型（RAW 内嵌预览 / HEIC sips / ImageMagick）回归测试

覆盖：
  - 扩展名集合：RAW/HEIC/AVIF/JXL/EXR/HDR 等进入多级解码，普通 JPEG 不进入
  - Pillow 解码失败后 RAW 走 ExifTool 内嵌预览（PreviewImage → JpgFromRaw 顺序）
  - ExifTool 不可用/无预览时继续尝试后续解码器
  - macOS 上 HEIC 优先 sips 转换（不先调用 ExifTool）
  - ImageMagick 兜底（magick / 非 Windows convert）
  - 全部失败抛出 Pillow 首个异常并记录一条汇总 WARNING
  - macOS 真机 sips 生成 HEIC 后 load_slideshow_image 成功解码（无 sips 自动跳过）
"""

import io
import os
import platform
import subprocess
import sys
from types import SimpleNamespace

import pytest
from PIL import Image

import ui.slideshow as sw


def _jpeg_bytes(size=(400, 200), color=(200, 50, 50)):
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, format='JPEG')
    return buf.getvalue()


def _png_bytes(size=(400, 200), color=(50, 200, 50)):
    buf = io.BytesIO()
    Image.new('RGB', size, color).save(buf, format='PNG')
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


# ---------------------------------------------------------------------------
# 扩展名配置
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('ext', ['.nef', '.cr2', '.cr3', '.arw', '.dng',
                                 '.raf', '.x3f', '.heic', '.heif', '.avif',
                                 '.jxl', '.exr', '.hdr', '.mrw'])
def test_extra_formats_enter_preview_chain(ext):
    assert ext in sw._RAW_PREVIEW_EXTENSIONS


def test_plain_formats_not_in_raw_preview_set():
    for ext in ('.jpg', '.jpeg', '.png', '.webp', '.bmp'):
        assert ext not in sw._RAW_PREVIEW_EXTENSIONS


def test_heic_like_extensions():
    assert {'.heic', '.heif', '.hif', '.avif'} == sw._HEIC_LIKE_EXTENSIONS


# ---------------------------------------------------------------------------
# ExifTool 内嵌预览
# ---------------------------------------------------------------------------

def test_raw_uses_exiftool_preview_after_pillow_fails(tmp_path, monkeypatch):
    f = tmp_path / 'photo.NEF'
    f.write_bytes(b'not a real raw file')
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(sw, 'get_exiftool_cached',
                        lambda: (True, '/fake/exiftool'))
    jpeg = _jpeg_bytes((400, 200))
    et_calls = []

    def fake_binary(tool, args, timeout=None):
        et_calls.append((tool, list(args)))
        return _ok(stdout=jpeg)

    monkeypatch.setattr(sw, 'run_exiftool_binary', fake_binary)

    img = sw.load_slideshow_image(str(f), 100, 100)
    assert img.size == (100, 50)
    assert img.mode == 'RGB'
    # 第四十八轮起会同时读取 PreviewImage 与 JpgFromRaw 并取尺寸较大者
    assert et_calls == [
        ('/fake/exiftool', ['-b', '-PreviewImage', str(f)]),
        ('/fake/exiftool', ['-b', '-JpgFromRaw', str(f)]),
    ]


def test_exiftool_preview_falls_back_to_jpgfromraw(tmp_path, monkeypatch):
    f = tmp_path / 'photo.ARW'
    f.write_bytes(b'junk')
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(sw, 'get_exiftool_cached',
                        lambda: (True, '/fake/exiftool'))
    jpeg = _jpeg_bytes((300, 300))

    et_calls = []

    def fake_binary(tool, args, timeout=None):
        et_calls.append(list(args))
        if '-PreviewImage' in args:
            return _ok(stdout=b'')
        if '-JpgFromRaw' in args:
            return _ok(stdout=jpeg)
        return _ok(stdout=b'')

    monkeypatch.setattr(sw, 'run_exiftool_binary', fake_binary)
    img = sw.load_slideshow_image(str(f), 100, 100)
    assert img.size == (100, 100)
    tags = [a for call in et_calls for a in call if a.startswith('-')]
    assert '-PreviewImage' in tags and '-JpgFromRaw' in tags
    assert tags.index('-PreviewImage') < tags.index('-JpgFromRaw')


def test_exiftool_unavailable_falls_back_to_other_decoders(tmp_path, monkeypatch):
    f = tmp_path / 'photo.NEF'
    f.write_bytes(b'junk')
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(sw, 'get_exiftool_cached', lambda: (False, None))
    monkeypatch.setattr(sw.shutil, 'which', lambda name: None)
    with pytest.raises(Image.UnidentifiedImageError):
        sw.load_slideshow_image(str(f), 100, 100)


def test_exiftool_preview_timeout_propagates_from_helper(tmp_path, monkeypatch):
    f = tmp_path / 'photo.NEF'
    f.write_bytes(b'junk')
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(sw, 'get_exiftool_cached',
                        lambda: (True, '/fake/exiftool'))
    monkeypatch.setattr(sw, 'run_exiftool_binary',
                        lambda *a, **k: (_ for _ in ()).throw(
                            subprocess.TimeoutExpired('exiftool', 20)))
    with pytest.raises(subprocess.TimeoutExpired):
        sw._decode_via_exiftool_preview(str(f), 100, 100)


# ---------------------------------------------------------------------------
# macOS sips
# ---------------------------------------------------------------------------

def test_heic_on_macos_uses_sips_before_exiftool(tmp_path, monkeypatch):
    f = tmp_path / 'iphone.HEIC'
    f.write_bytes(b'fake heic bytes')
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(sw, '_SIPS_BIN', sys.executable)  # 任意存在的文件充当 sips
    jpeg = _jpeg_bytes((640, 480))

    def handler(args, kw):
        if 'sips' in args[0] or args[0] == sys.executable:
            out = args[args.index('--out') + 1]
            with open(out, 'wb') as fh:
                fh.write(jpeg)
            return _ok()
        raise AssertionError('不应调用其它解码器: ' + repr(args))

    stub = _RunStub(handler)
    monkeypatch.setattr(sw.subprocess, 'run', stub)
    monkeypatch.setattr(sw, 'get_exiftool_cached',
                        lambda: (_ for _ in ()).throw(
                            AssertionError('HEIC 在 macOS 不应先调 ExifTool')))
    img = sw.load_slideshow_image(str(f), 160, 160)
    assert img.size == (160, 120)
    assert '-s' in stub.calls[0] and 'jpeg' in stub.calls[0]


def test_sips_failure_does_not_break_other_fallbacks(tmp_path, monkeypatch):
    f = tmp_path / 'photo.NEF'
    f.write_bytes(b'junk')
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(sw, '_SIPS_BIN', sys.executable)
    monkeypatch.setattr(sw, 'get_exiftool_cached', lambda: (False, None))
    jpeg = _jpeg_bytes((200, 100))

    def handler(args, kw):
        if args[0] == sys.executable:
            return _ok(stderr=b'sips failed', returncode=1)
        return _ok(stdout=jpeg)

    stub = _RunStub(handler)
    monkeypatch.setattr(sw.subprocess, 'run', stub)
    monkeypatch.setattr(sw.shutil, 'which',
                        lambda name: '/usr/bin/magick' if name == 'magick' else None)
    img = sw.load_slideshow_image(str(f), 100, 100)
    assert img.size == (100, 50)
    assert any('magick' in c[0] for c in stub.calls)


# ---------------------------------------------------------------------------
# ImageMagick 兜底
# ---------------------------------------------------------------------------

def test_imagemagick_fallback_decodes_stdout(tmp_path, monkeypatch):
    f = tmp_path / 'photo.EXR'
    f.write_bytes(b'junk')
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(sw, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
    monkeypatch.setattr(sw.shutil, 'which',
                        lambda name: '/usr/bin/magick' if name == 'magick' else None)
    jpeg = _jpeg_bytes((400, 200))

    def handler(args, kw):
        if args[0] == '/usr/bin/magick':
            return _ok(stdout=jpeg)
        return _ok(stdout=b'')

    stub = _RunStub(handler)
    monkeypatch.setattr(sw.subprocess, 'run', stub)
    img = sw.load_slideshow_image(str(f), 100, 100)
    assert img.size == (100, 50)
    magick_calls = [c for c in stub.calls if c[0] == '/usr/bin/magick']
    assert len(magick_calls) == 1
    assert magick_calls[0][-1] == 'jpg:-'
    assert any(a.startswith('100x100') for a in magick_calls[0])


def test_windows_does_not_use_convert_alias(tmp_path, monkeypatch):
    f = tmp_path / 'photo.heic'
    f.write_bytes(b'junk')
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Windows')
    monkeypatch.setattr(sw, 'get_exiftool_cached', lambda: (False, None))
    monkeypatch.setattr(sw.shutil, 'which',
                        lambda name: 'C:/convert.exe' if name == 'convert' else None)
    with pytest.raises(Image.UnidentifiedImageError):
        sw.load_slideshow_image(str(f), 100, 100)


# ---------------------------------------------------------------------------
# 全部失败
# ---------------------------------------------------------------------------

def test_all_decoders_fail_logs_single_summary_and_raises_pillow_error(
        tmp_path, monkeypatch):
    f = tmp_path / 'broken.heic'
    f.write_bytes(b'broken')
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(sw, 'get_exiftool_cached', lambda: (False, None))
    monkeypatch.setattr(sw.shutil, 'which', lambda name: None)
    warnings = []
    monkeypatch.setattr(sw, 'log_warning', lambda *a, **k: warnings.append(a))
    with pytest.raises(Image.UnidentifiedImageError):
        sw.load_slideshow_image(str(f), 100, 100)
    assert len(warnings) == 1
    msg = warnings[0][0]
    assert 'broken.heic' in msg
    assert 'exiftool-preview' in msg and 'imagemagick' in msg


# ---------------------------------------------------------------------------
# 真实 sips 集成（仅 macOS 且 sips 可用时运行）
# ---------------------------------------------------------------------------

def test_real_heic_decode_via_sips_on_macos(tmp_path):
    if platform.system() != 'Darwin' or not os.path.isfile('/usr/bin/sips'):
        pytest.skip('需要 macOS sips')
    png = tmp_path / 'src.png'
    Image.new('RGB', (640, 480), (10, 20, 30)).save(str(png))
    heic = tmp_path / 'src.heic'
    r = subprocess.run(['/usr/bin/sips', '-s', 'format', 'heic', str(png),
                        '--out', str(heic)],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       stdin=subprocess.DEVNULL)
    if r.returncode != 0 or not heic.exists():
        pytest.skip('当前系统不支持生成 HEIC 样本')
    # Pillow 无法直接解码 HEIC，确认走多级解码
    with pytest.raises(Exception):
        sw._decode_with_pillow(str(heic), 100, 100)
    img = sw.load_slideshow_image(str(heic), 320, 320)
    assert img.size == (320, 240)
    assert img.mode == 'RGB'
