"""第四十七轮：自研纯 Python 解码器（HDR / EXR / LJPEG / TIFF RAW）与播放链接入回归测试

覆盖：
  - Radiance HDR (.hdr) 解码：flat 扫描线、RLE 扫描线、无效文件报错
  - OpenEXR (.exr) 解码：NONE / RLE / ZIPS / ZIP 四种压缩结果一致、灰阶 Y 通道、无效文件报错
  - Lossless JPEG (SOF3) 解码：与自编最小 LJPEG 编码器往返一致（8/12 位）、基线 JPEG 报错
  - TIFF 容器 RAW：未压缩 CFA16（Black/WhiteLevel、DefaultCrop、Orientation）、
    Lossless JPEG CFA12、LinearRaw RGB Deflate、PackBits、Deflate+Predictor2
  - 播放链接入：HDR/EXR 自研优先；无内嵌预览的 DNG 在无外部工具时仍能真正解码；
    有预览时优先预览；macOS sips 优先于内置解码；ffmpeg 可选兜底；全部失败汇总一条 WARNING
"""

import io
import struct
import sys
import zlib
from types import SimpleNamespace

import pytest
from PIL import Image

import ui.slideshow as sw
from utils import image_decoders as idc


# ---------------------------------------------------------------------------
# 通用：合成样本构造辅助
# ---------------------------------------------------------------------------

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
# Radiance HDR
# ---------------------------------------------------------------------------

def _hdr_header(width, height):
    return (b'#?RADIANCE\nFORMAT=32-bit_rle_rgbe\n\n'
            + f'-Y {height} +X {width}\n'.encode('ascii'))


def _hdr_flat(width, height, pixels):
    return _hdr_header(width, height) + bytes(v for px in pixels for v in px)


def _hdr_rle(width, height, pixels):
    out = bytearray(_hdr_header(width, height))
    for y in range(height):
        out += bytes([2, 2, (width >> 8) & 0xff, width & 0xff])
        for c in range(4):
            out.append(width)  # 字面量段（width < 128）
            out += bytes(pixels[y * width + x][c] for x in range(width))
    return bytes(out)


def test_hdr_flat_scanline_decodes_to_rgb8():
    # 宽度 < 8 时 Radiance 文件只能用 flat 扫描线
    pixels = [
        (128, 128, 128, 129),  # r=1.0 → 255, g=255, b=255
        (0, 0, 0, 0),          # e=0 → 黑色
        (255, 0, 0, 128),      # f=2^-8 → r≈1.0 → 255, g=0, b=0
        (64, 128, 128, 129),   # r=0.5 → gamma 映射约 186
    ]
    data = _hdr_flat(4, 1, pixels)
    img = idc.decode_radiance_hdr(data)
    assert img.size == (4, 1)
    assert img.mode == 'RGB'
    raw = img.tobytes()
    got = [tuple(raw[i:i + 3]) for i in range(0, len(raw), 3)]
    assert got[0] == (255, 255, 255)
    assert got[1] == (0, 0, 0)
    assert got[2] == (255, 0, 0)
    assert got[3][0] == int(round(255.0 * (0.5 ** (1 / 2.2))))
    assert got[3][1] == 255 and got[3][2] == 255


def test_hdr_rle_scanline_decodes():
    width, height = 12, 3
    pixels = []
    for y in range(height):
        for x in range(width):
            pixels.append((64, 128, 192, 129) if (x + y) % 2 else (200, 100, 50, 130))
    img = idc.decode_radiance_hdr(_hdr_rle(width, height, pixels))
    assert img.size == (width, height)
    flat = idc.decode_radiance_hdr(_hdr_flat(width, height, pixels))
    assert img.tobytes() == flat.tobytes()


def test_hdr_rejects_non_hdr_data():
    with pytest.raises(ValueError):
        idc.decode_radiance_hdr(b'not an hdr file at all....')
    with pytest.raises(ValueError):
        idc.decode_radiance_hdr(b'#?RADIANCE\nFORMAT=32-bit_rle_xyze\n\n-Y 1 +X 1\n')


# ---------------------------------------------------------------------------
# OpenEXR（测试内实现独立的编码器交叉验证）
# ---------------------------------------------------------------------------

def _exr_cstr(s):
    return s.encode('ascii') + b'\0'


def _exr_attr(name, typ, payload):
    return _exr_cstr(name) + _exr_cstr(typ) + struct.pack('<i', len(payload)) + payload


def _exr_predict(data):
    """OpenEXR ZIP/RLE 预处理：先字节重排（偶数位放前半、奇数位放后半），再差分预测。"""
    n = len(data)
    half = (n + 1) // 2
    reordered = bytearray(n)
    reordered[:half] = data[0::2]
    reordered[half:] = data[1::2]
    out = bytearray(n)
    out[0] = reordered[0]
    for i in range(1, n):
        out[i] = (reordered[i] - reordered[i - 1] + 128) & 0xff
    return bytes(out)


def _exr_rle_encode(data):
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        j = i + 1
        while j < n and data[j] == data[i] and j - i < 127:
            j += 1
        if j - i >= 3:
            out.append(j - i - 1)
            out.append(data[i])
            i = j
            continue
        start = i
        while i < n and i - start < 127:
            if i + 2 < n and data[i] == data[i + 1] == data[i + 2]:
                break
            i += 1
        cnt = i - start
        out.append(256 - cnt)
        out += data[start:i]
    return bytes(out)


def _make_exr(width, height, compression=0, mode='RGB'):
    """生成单部分扫描线 EXR：HALF 像素，compression 0 NONE / 1 RLE / 2 ZIPS / 3 ZIP。"""
    channels = ['B', 'G', 'R'] if mode == 'RGB' else ['Y']
    chlist = b''
    for name in channels:
        chlist += _exr_cstr(name) + struct.pack('<iB3xii', 1, 0, 1, 1)
    chlist += b'\0'
    attrs = b''
    attrs += _exr_attr('channels', 'chlist', chlist)
    attrs += _exr_attr('compression', 'compression', bytes([compression]))
    attrs += _exr_attr('dataWindow', 'box2i', struct.pack('<iiii', 0, 0, width - 1, height - 1))
    attrs += _exr_attr('displayWindow', 'box2i', struct.pack('<iiii', 0, 0, width - 1, height - 1))
    attrs += _exr_attr('lineOrder', 'lineOrder', b'\0')
    attrs += _exr_attr('pixelAspectRatio', 'float', struct.pack('<f', 1.0))
    attrs += _exr_attr('screenWindowCenter', 'v2f', struct.pack('<ff', 0.0, 0.0))
    attrs += _exr_attr('screenWindowWidth', 'float', struct.pack('<f', 1.0))
    header = struct.pack('<II', 0x01312f76, 2) + attrs + b'\0'

    lines_per_chunk = 16 if compression == 3 else 1
    chunks = []
    for y0 in range(0, height, lines_per_chunk):
        rows = min(lines_per_chunk, height - y0)
        raw = bytearray()
        for line in range(rows):
            y = y0 + line
            for name in channels:
                if mode == 'RGB':
                    if name == 'R':
                        vals = [(x / max(width - 1, 1)) for x in range(width)]
                    elif name == 'G':
                        vals = [(y / max(height - 1, 1)) for _ in range(width)]
                    else:
                        vals = [0.5 for _ in range(width)]
                else:
                    vals = [0.5 for _ in range(width)]
                for v in vals:
                    raw += struct.pack('<e', v)
        raw = bytes(raw)
        if compression == 0:
            payload = raw
        else:
            pre = _exr_predict(raw)
            if compression == 1:
                payload = _exr_rle_encode(pre)
            else:
                payload = zlib.compress(pre)
        chunks.append((y0, payload))

    table_size = len(chunks) * 8
    offset = len(header) + table_size
    offsets = []
    blobs = []
    for y0, payload in chunks:
        offsets.append(offset)
        blob = struct.pack('<ii', y0, len(payload)) + payload
        blobs.append(blob)
        offset += len(blob)
    table = struct.pack('<%dQ' % len(offsets), *offsets)
    return header + table + b''.join(blobs)


def _exr_expected_rgb(width, height):
    def s(c):
        if c <= 0.0:
            return 0
        if c >= 1.0:
            return 255
        return int(round(255.0 * (c ** (1.0 / 2.2))))

    out = bytearray()
    for y in range(height):
        for x in range(width):
            out += bytes([s(x / max(width - 1, 1)),
                          s(y / max(height - 1, 1)),
                          s(0.5)])
    return bytes(out)


@pytest.mark.parametrize('compression', [0, 1, 2, 3])
def test_exr_all_compressions_decode_identically(compression):
    w, h = 12, 20  # 高度跨两个 ZIP 16 行块
    data = _make_exr(w, h, compression=compression)
    img = idc.decode_openexr(data)
    assert img.size == (w, h)
    assert img.mode == 'RGB'
    assert img.tobytes() == _exr_expected_rgb(w, h)


def test_exr_single_y_channel_becomes_gray_rgb():
    data = _make_exr(8, 4, compression=2, mode='Y')
    img = idc.decode_openexr(data)
    assert img.size == (8, 4)
    r, g, b = img.getpixel((3, 2))
    assert r == g == b == int(round(255.0 * (0.5 ** (1 / 2.2))))


def test_exr_rejects_invalid_and_unsupported():
    with pytest.raises(ValueError):
        idc.decode_openexr(b'not an exr file')
    # 把 compression 改成 99（PIZ 等不支持）应报 ValueError
    data = bytearray(_make_exr(4, 2, compression=0))
    idx = data.index(b'compression\0compression\0')
    size = struct.unpack_from('<i', data, idx + 24)[0]
    data[idx + 28 + size] = 99
    with pytest.raises(ValueError):
        idc.decode_openexr(bytes(data))


# ---------------------------------------------------------------------------
# Lossless JPEG (SOF3)
# ---------------------------------------------------------------------------

def _ljpeg_encode(plane, width, height, precision=12, predictor=1):
    """最小 Lossless JPEG 编码器（单分量，固定长度 Huffman 表：16 个 4-bit 码）。"""
    out = bytearray()
    acc = 0
    nb = 0

    def put(val, n):
        nonlocal acc, nb
        acc = (acc << n) | (val & ((1 << n) - 1))
        nb += n
        while nb >= 8:
            nb -= 8
            b = (acc >> nb) & 0xff
            out.append(b)
            if b == 0xff:
                out.append(0)

    first_pred = 1 << (precision - 1)
    for y in range(height):
        for x in range(width):
            i = y * width + x
            if x == 0 and y == 0:
                pred = first_pred
            else:
                ra = plane[i - 1] if x > 0 else plane[i - width]
                rb = plane[i - width] if y > 0 else 0
                rc = plane[i - width - 1] if (x > 0 and y > 0) else 0
                if predictor == 1:
                    pred = ra
                elif predictor == 2:
                    pred = rb
                elif predictor == 4:
                    pred = ra + rb - rc
                else:
                    pred = ra
            d = plane[i] - pred
            s = 0 if d == 0 else abs(d).bit_length()
            v = 0 if d == 0 else (d if d > 0 else d + (1 << s) - 1)
            assert s <= 15
            put(s, 4)
            if s:
                put(v, s)
    if nb:
        put((1 << (8 - nb)) - 1, 8 - nb)
    seg = bytearray(b'\xff\xd8')
    counts = bytes([0, 0, 0, 16] + [0] * 12)
    seg += b'\xff\xc4' + struct.pack('>H', 2 + 1 + 16 + 16) + b'\x00' + counts + bytes(range(16))
    sof = bytes([precision]) + struct.pack('>HH', height, width) + bytes([1, 1, 0x11, 0])
    seg += b'\xff\xc3' + struct.pack('>H', 2 + len(sof)) + sof
    sos = bytes([1, 1, 0x00, predictor, 0, 0])
    seg += b'\xff\xda' + struct.pack('>H', 2 + len(sos)) + sos
    return bytes(seg + out + b'\xff\xd9')


def test_ljpeg_roundtrip_predictor1_and_4():
    w, h = 16, 12
    for precision in (8, 12):
        plane = [((x * 37 + y * 53 + (x * y) % 17) % (1 << precision))
                 for y in range(h) for x in range(w)]
        for predictor in (1, 4):
            info = idc.decode_ljpeg(_ljpeg_encode(plane, w, h, precision, predictor))
            assert info['width'] == w and info['height'] == h
            assert info['precision'] == precision
            assert list(info['planes'][0]) == plane


def test_ljpeg_rejects_baseline_jpeg():
    buf = io.BytesIO()
    Image.new('RGB', (8, 8), (10, 20, 30)).save(buf, format='JPEG')
    with pytest.raises(ValueError):
        idc.decode_ljpeg(buf.getvalue())


# ---------------------------------------------------------------------------
# TIFF 容器 RAW（合成 DNG）
# ---------------------------------------------------------------------------

def _build_tiff(tags):
    entries = sorted(tags.items())
    n = len(entries)
    base = 8 + 2 + n * 12 + 4
    data = bytearray()
    ent = []
    for tag, (typ, vals) in entries:
        if typ in (1, 7):
            raw = bytes(vals)
        elif typ == 2:
            raw = vals.encode() + b'\0'
        elif typ == 3:
            raw = struct.pack('<' + 'H' * len(vals), *vals)
        elif typ == 4:
            raw = struct.pack('<' + 'I' * len(vals), *vals)
        else:
            raise ValueError(typ)
        count = len(raw) if typ == 2 else len(vals)
        if len(raw) <= 4:
            ent.append((tag, typ, count, raw.ljust(4, b'\0')))
        else:
            off = base + len(data)
            data += raw
            ent.append((tag, typ, count, struct.pack('<I', off)))
    out = bytearray(b'II*\0' + struct.pack('<I', 8))
    out += struct.pack('<H', n)
    for tag, typ, count, val in ent:
        out += struct.pack('<HHI', tag, typ, count) + val
    out += struct.pack('<I', 0)
    return bytes(out + data)


def _build_tiff_with_strips(tags, strips):
    tags = dict(tags)
    blob = b''
    for _ in range(6):
        head = _build_tiff(tags)
        offsets, counts = [], []
        blob = bytearray(head)
        for s in strips:
            offsets.append(len(blob))
            counts.append(len(s))
            blob += s
        new_tags = dict(tags)
        new_tags[273] = (4, offsets)
        new_tags[279] = (4, counts)
        if new_tags == tags:
            return bytes(blob)
        tags = new_tags
    return bytes(blob)


def _raw_test_scene(w=16, h=12):
    """构造 12-bit 线性场景与对应 RGGB CFA 序列（G1/G2 位置按 RGGB）。"""
    rgb = [((x * 15) % 256, (y * 20) % 256, ((x + y) * 12) % 256)
           for y in range(h) for x in range(w)]
    raw12 = []
    for y in range(h):
        for x in range(w):
            r, g, b = rgb[y * w + x]
            lin = [int(((c / 255.0) ** 2.2) * 3200 + 64) for c in (r, g, b)]
            pos = (y % 2, x % 2)
            raw12.append({(0, 0): lin[0], (0, 1): lin[1],
                          (1, 0): lin[1], (1, 1): lin[2]}[pos] & 0xfff)
    return rgb, raw12


def _cfa_tags(w, h, extra=None):
    tags = {
        254: (4, [0]), 256: (4, [w]), 257: (4, [h]), 258: (3, [16]),
        259: (3, [1]), 262: (3, [32803]), 274: (3, [1]), 277: (3, [1]),
        278: (4, [h]), 33421: (3, [2, 2]), 33422: (1, [0, 1, 1, 2]),
        50714: (3, [64]), 50717: (4, [3800]),
        50719: (4, [0, 0]), 50720: (4, [w, h]),
    }
    if extra:
        tags.update(extra)
    return tags


def test_tiff_raw_uncompressed_cfa16_with_levels_and_crop():
    w, h = 16, 12
    _rgb, raw12 = _raw_test_scene(w, h)
    data = _build_tiff_with_strips(
        _cfa_tags(w, h), [struct.pack('<' + 'H' * len(raw12), *raw12)])
    img = idc.decode_tiff_raw(data)
    assert img.size == (w, h) and img.mode == 'RGB'
    raw = img.tobytes()
    px = [tuple(raw[i:i + 3]) for i in range(0, len(raw), 3)]
    assert len(set(px)) > 20  # 确实生成了彩色图像而非单色
    # 通道均值应接近源场景（R 偏暗、G 中等、B 均匀）
    mean = [sum(p[i] for p in px) / len(px) for i in range(3)]
    assert mean[0] > 20 and mean[1] > 20 and mean[2] > 20

    # DefaultCrop + Orientation=6（顺时针 90°）→ 尺寸变为 (h_crop, w_crop)
    tags = _cfa_tags(w, h, {274: (3, [6]), 50719: (4, [2, 1]), 50720: (4, [8, 6])})
    img2 = idc.decode_tiff_raw(_build_tiff_with_strips(
        tags, [struct.pack('<' + 'H' * len(raw12), *raw12)]))
    assert img2.size == (6, 8)


def test_tiff_raw_ljpeg_cfa12_matches_uncompressed_output():
    w, h = 16, 12
    _rgb, raw12 = _raw_test_scene(w, h)
    plain = idc.decode_tiff_raw(_build_tiff_with_strips(
        _cfa_tags(w, h), [struct.pack('<' + 'H' * len(raw12), *raw12)]))
    lj = _ljpeg_encode(raw12, w, h, precision=12)
    tags = _cfa_tags(w, h, {259: (3, [7])})
    img = idc.decode_tiff_raw(_build_tiff_with_strips(tags, [lj]))
    assert img.size == (w, h)
    assert img.tobytes() == plain.tobytes()


def test_tiff_raw_linearraw_rgb_deflate():
    w, h = 16, 12
    rgb = [((x * 15) % 256, (y * 20) % 256, ((x + y) * 12) % 256)
           for y in range(h) for x in range(w)]
    interleaved = bytes(v for p in rgb for v in p)
    strip = zlib.compress(interleaved)
    tags = {
        254: (4, [0]), 256: (4, [w]), 257: (4, [h]), 258: (3, [8] * 3),
        259: (3, [8]), 262: (3, [34892]), 274: (3, [1]), 277: (3, [3]),
        278: (4, [h]),
    }
    img = idc.decode_tiff_raw(_build_tiff_with_strips(tags, [strip]))
    assert img.size == (w, h)
    expected = bytes(int(round(255.0 * ((v / 255.0) ** (1 / 2.2))))
                     for v in interleaved)
    assert img.tobytes() == expected


def test_tiff_raw_packbits_cfa8_and_deflate_predictor2():
    w, h = 16, 12
    _rgb, raw12 = _raw_test_scene(w, h)
    plain16 = _build_tiff_with_strips(
        _cfa_tags(w, h), [struct.pack('<' + 'H' * len(raw12), *raw12)])
    ref = idc.decode_tiff_raw(plain16)

    # PackBits（8 位，白电平 4095 与 12 位数据对齐后比较亮暗趋势）
    raw8 = bytes((v >> 4) & 0xff for v in raw12)
    pb = bytearray()
    for i in range(0, len(raw8), 64):
        chunk = raw8[i:i + 64]
        pb.append(len(chunk) - 1)
        pb += chunk
    tags_pb = _cfa_tags(w, h, {258: (3, [8]), 259: (3, [32773]),
                                 50717: (4, [4095]), 50714: (3, [0])})
    img_pb = idc.decode_tiff_raw(_build_tiff_with_strips(tags_pb, [bytes(pb)]))
    assert img_pb.size == (w, h)

    # Deflate + Predictor=2（水平差分）
    n = len(raw12)
    pred = list(raw12)
    for i in range(n - 1, 0, -1):
        pred[i] = (raw12[i] - raw12[i - 1]) & 0xffff
    tags_dp = _cfa_tags(w, h, {259: (3, [8]), 317: (3, [2])})
    img_dp = idc.decode_tiff_raw(_build_tiff_with_strips(
        tags_dp, [zlib.compress(struct.pack('<' + 'H' * n, *pred))]))
    assert img_dp.tobytes() == ref.tobytes()


def test_tiff_raw_rejects_plain_rgb_tiff_and_unknown_compression():
    w, h = 4, 3
    plain = Image.new('RGB', (w, h), (10, 20, 30))
    buf = io.BytesIO()
    plain.save(buf, format='TIFF')
    with pytest.raises(ValueError):
        idc.decode_tiff_raw(buf.getvalue())
    _rgb, raw12 = _raw_test_scene(4, 4)
    bad = _build_tiff_with_strips(
        _cfa_tags(4, 4, {259: (3, [5])}),
        [struct.pack('<' + 'H' * len(raw12), *raw12)])
    with pytest.raises(ValueError):
        idc.decode_tiff_raw(bad)


# ---------------------------------------------------------------------------
# 播放链接入（ui/slideshow.py）
# ---------------------------------------------------------------------------

def test_slideshow_exr_uses_builtin_decoder_first(tmp_path, monkeypatch):
    f = tmp_path / 'scene.exr'
    f.write_bytes(_make_exr(24, 16, compression=2))
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(sw, 'get_exiftool_cached',
                        lambda: (_ for _ in ()).throw(
                            AssertionError('EXR 不应先调 ExifTool')))
    monkeypatch.setattr(sw.shutil, 'which', lambda name: None)
    img = sw.load_slideshow_image(str(f), 12, 12)
    assert img.mode == 'RGB'
    assert img.size[0] <= 12 and img.size[1] <= 12


def test_slideshow_hdr_loads_via_builtin(tmp_path, monkeypatch):
    f = tmp_path / 'dream.hdr'
    pixels = [(128, 128, 128, 129)] * (4 * 2)
    f.write_bytes(_hdr_flat(4, 2, pixels))
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(sw, 'get_exiftool_cached', lambda: (False, None))
    monkeypatch.setattr(sw.shutil, 'which', lambda name: None)
    img = sw.load_slideshow_image(str(f), 100, 100)
    assert img.size == (4, 2)  # 小图保持实际尺寸不放大
    assert img.getpixel((0, 0)) == (255, 255, 255)


def test_slideshow_dng_without_embedded_preview_decodes_via_builtin(
        tmp_path, monkeypatch):
    w, h = 16, 12
    _rgb, raw12 = _raw_test_scene(w, h)
    dng = _build_tiff_with_strips(
        _cfa_tags(w, h, {259: (3, [7])}),
        [_ljpeg_encode(raw12, w, h, precision=12)])
    f = tmp_path / 'frame.dng'
    f.write_bytes(dng)
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(sw, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
    # 没有任何内嵌预览，且系统无 ImageMagick / ffmpeg
    et_calls = []

    def fake_binary(tool, args, timeout=None):
        et_calls.append(list(args))
        return _ok(stdout=b'')

    monkeypatch.setattr(sw, 'run_exiftool_binary', fake_binary)
    monkeypatch.setattr(sw.shutil, 'which', lambda name: None)
    img = sw.load_slideshow_image(str(f), 14, 14)
    assert img.mode == 'RGB'
    assert img.size[0] == 14 and img.size[1] in (10, 11)
    # 预览尝试应先发生，再由内置解码器成功返回
    assert et_calls and et_calls[0][1] == '-PreviewImage'


def test_slideshow_raw_prefers_embedded_preview_before_builtin(
        tmp_path, monkeypatch):
    w, h = 16, 12
    _rgb, raw12 = _raw_test_scene(w, h)
    dng = _build_tiff_with_strips(
        _cfa_tags(w, h), [struct.pack('<' + 'H' * len(raw12), *raw12)])
    f = tmp_path / 'photo.dng'
    f.write_bytes(dng)
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(sw, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
    jpeg = _jpeg_bytes((400, 200))
    et_calls = []

    def fake_binary(tool, args, timeout=None):
        et_calls.append(list(args))
        return _ok(stdout=jpeg)

    monkeypatch.setattr(sw, 'run_exiftool_binary', fake_binary)
    monkeypatch.setattr(sw.shutil, 'which', lambda name: None)
    img = sw.load_slideshow_image(str(f), 100, 100)
    # 有预览时走 ExifTool 预览（400x200 → 100x50），而不是内置完整解码
    assert img.size == (100, 50)
    preview_tags = [c[1] for c in et_calls]
    assert preview_tags == ['-PreviewImage', '-JpgFromRaw']


def test_slideshow_macos_sips_fails_then_builtin_before_exiftool(
        tmp_path, monkeypatch):
    w, h = 16, 12
    _rgb, raw12 = _raw_test_scene(w, h)
    dng = _build_tiff_with_strips(
        _cfa_tags(w, h), [struct.pack('<' + 'H' * len(raw12), *raw12)])
    f = tmp_path / 'photo.dng'
    f.write_bytes(dng)
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(sw, '_SIPS_BIN', sys.executable)
    monkeypatch.setattr(sw, 'get_exiftool_cached',
                        lambda: (_ for _ in ()).throw(
                            AssertionError('sips 失败后应由内置解码器接手')))
    stub = _RunStub(lambda args, kw: _ok(stderr=b'sips failed', returncode=1))
    monkeypatch.setattr(sw.subprocess, 'run', stub)
    monkeypatch.setattr(sw.shutil, 'which', lambda name: None)
    img = sw.load_slideshow_image(str(f), 100, 100)
    assert img.size == (16, 12)  # 16x12 小于显示区，保持实际尺寸
    assert len(stub.calls) == 1 and stub.calls[0][0] == sys.executable


def test_slideshow_ffmpeg_fallback_decodes_stdout(tmp_path, monkeypatch):
    f = tmp_path / 'photo.jxl'
    f.write_bytes(b'junk-not-decodable-by-pillow')
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(sw, 'get_exiftool_cached', lambda: (False, None))
    monkeypatch.setattr(sw.shutil, 'which',
                        lambda name: '/fake/ffmpeg' if name == 'ffmpeg' else None)
    png = _png_bytes((300, 150))

    def handler(args, kw):
        if args[0] == '/fake/ffmpeg':
            return _ok(stdout=png)
        raise AssertionError('不应调用其它外部程序: ' + repr(args))

    stub = _RunStub(handler)
    monkeypatch.setattr(sw.subprocess, 'run', stub)
    img = sw.load_slideshow_image(str(f), 100, 100)
    assert img.size == (100, 50)
    ffmpeg_calls = [c for c in stub.calls if c[0] == '/fake/ffmpeg']
    assert len(ffmpeg_calls) == 1
    assert "scale='min(iw,100)':'min(ih,100)':force_original_aspect_ratio=decrease" in ffmpeg_calls[0]


def test_slideshow_builtin_rejects_oversized_file(tmp_path, monkeypatch):
    f = tmp_path / 'huge.hdr'
    f.write_bytes(_hdr_flat(2, 2, [(128, 128, 128, 129)] * 4))
    monkeypatch.setattr(sw, '_MAX_BUILTIN_FILE_BYTES', 8)
    with pytest.raises(ValueError):
        sw._decode_builtin_image(str(f))


def test_slideshow_all_decoders_fail_mentions_builtin_and_ffmpeg(
        tmp_path, monkeypatch):
    f = tmp_path / 'broken.dng'
    f.write_bytes(b'broken-not-tiff')
    monkeypatch.setattr(sw.platform, 'system', lambda: 'Linux')
    monkeypatch.setattr(sw, 'get_exiftool_cached', lambda: (False, None))
    monkeypatch.setattr(sw.shutil, 'which', lambda name: None)
    warnings = []
    monkeypatch.setattr(sw, 'log_warning', lambda *a, **k: warnings.append(a))
    with pytest.raises(Image.UnidentifiedImageError):
        sw.load_slideshow_image(str(f), 100, 100)
    assert len(warnings) == 1
    msg = warnings[0][0]
    assert 'builtin' in msg and 'exiftool-preview' in msg
    assert 'imagemagick' in msg and 'ffmpeg' in msg
