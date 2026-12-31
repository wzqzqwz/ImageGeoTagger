"""Pillow 不支持格式的纯 Python 解码器（按顺序播放窗口兜底用）

不依赖 Pillow 之外的第三方库（仅用标准库 + Pillow 做最终图像容器/缩放），提供：

- ``decode_radiance_hdr(data)``：Radiance RGBE (.hdr) 解码 + 色调映射为 RGB8；
- ``decode_openexr(data)``：OpenEXR (.exr) 扫描线单部分解码，支持
  NONE / RLE / ZIPS / ZIP 压缩与 HALF / FLOAT / UINT 像素类型；
- ``decode_tiff_raw(data)``：TIFF 容器 RAW（DNG / 未压缩 NEF、ARW / CR2 等）解码，
  支持 CFA（Bayer 2x2 双线性去马赛克）/ LinearRaw、无压缩 / PackBits / Deflate /
  Lossless JPEG (SOF3) 压缩，读 BlackLevel / WhiteLevel、DefaultCrop 与 Orientation；
- ``decode_ljpeg(data)``：Lossless JPEG (SOF3) 单/多分量解码（供 TIFF RAW 使用）。

解码失败统一抛出异常，由调用方继续尝试其它解码引擎。
所有解码器均按 ``_MAX_DECODE_PIXELS`` 校验声明尺寸、按 ``_MAX_DECOMPRESSED_BYTES``
限制单块解压输出，并在分配整幅缓冲前校验偏移/数据完整性，不补零伪造像素。
"""

import array
import math
import struct
import sys
import zlib

from PIL import Image, ImageChops


# ---------------------------------------------------------------------------
# 解码资源上限（防止损坏/截断/构造文件按声明尺寸触发超大内存分配；
# Pillow 的 MAX_IMAGE_PIXELS 不作用于本模块的纯 Python 解码器）
# ---------------------------------------------------------------------------

# 单张图像最大像素数（width * height）：约 1 亿像素，覆盖主流中画幅 RAW
_MAX_DECODE_PIXELS = 100_000_000
# 单个压缩块解压后的字节上限（防止 Deflate/ZIP 解压炸弹）
_MAX_DECOMPRESSED_BYTES = 512 * 1024 * 1024


def _check_pixel_limit(width, height, what='图像', samples=1):
    """校验声明尺寸的样本数（width * height * samples）不超过统一预算。

    ``samples`` 为每像素样本数（如 TIFF LinearRaw 的 SamplesPerPixel=3），
    上限按样本数计（``_MAX_DECODE_PIXELS`` 即单幅最多 1 亿个 16 位样本，
    array('H') 约 200MB），超限抛出 ValueError。
    """
    if width <= 0 or height <= 0:
        raise ValueError(f'{what}尺寸非法')
    try:
        samples = max(1, int(samples))
    except (TypeError, ValueError):
        samples = 1
    total = width * height * samples
    if total > _MAX_DECODE_PIXELS:
        if samples > 1:
            raise ValueError(
                f'{what}尺寸过大（{width}x{height}x{samples} 样本，'
                f'上限 {_MAX_DECODE_PIXELS} 样本）')
        raise ValueError(
            f'{what}尺寸过大（{width}x{height} 像素，'
            f'上限 {_MAX_DECODE_PIXELS} 像素）')


# ---------------------------------------------------------------------------
# Radiance HDR (.hdr)
# ---------------------------------------------------------------------------

def _hdr_tonemap(r, g, b):
    """线性 HDR 值 → 8 位 sRGB（先 clamp 再 gamma 1/2.2 近似）。"""
    vals = []
    for c in (r, g, b):
        if c <= 0.0:
            vals.append(0)
            continue
        if c >= 1.0:
            vals.append(255)
            continue
        vals.append(int(round(255.0 * (c ** (1.0 / 2.2)))))
    return vals[0], vals[1], vals[2]


def decode_radiance_hdr(data):
    """解码 Radiance RGBE (.hdr) 为 RGB 模式的 PIL.Image。"""
    if not data or not data.startswith(b'#?'):
        raise ValueError('不是 Radiance HDR 文件')
    if len(data) < 16:
        raise ValueError('HDR 数据不完整')
    pos = 0
    found_format = False
    while True:
        end = data.find(b'\n', pos)
        if end < 0:
            raise ValueError('HDR 头不完整')
        line = data[pos:end].strip(b'\r')
        pos = end + 1
        if line == b'':
            break
        upper = line.upper()
        if upper.startswith(b'FORMAT=') and b'32-BIT_RLE_RGBE' in upper:
            found_format = True
    if not found_format:
        raise ValueError('不支持的 HDR 格式（需 32-bit_rle_rgbe）')

    end = data.find(b'\n', pos)
    if end < 0:
        end = len(data)
    res_line = data[pos:end].strip(b'\r')
    pos = end + 1 if end < len(data) else end
    parts = res_line.split()
    if len(parts) != 4 or parts[0] not in (b'-Y', b'+Y') or parts[2] not in (b'+X', b'-X'):
        raise ValueError('无法识别的 HDR 分辨率行')
    try:
        height = int(parts[1])
        width = int(parts[3])
    except ValueError:
        raise ValueError('HDR 分辨率非法')
    if width > 65535 or height > 65535:
        raise ValueError('HDR 尺寸非法')
    _check_pixel_limit(width, height, 'HDR ')

    # 分配整幅输出缓冲前，先按每行最小可能字节数校验剩余数据量，
    # 避免极小/截断文件按声明尺寸一次性分配数百 MB 内存
    if 8 <= width <= 0x7fff:
        # RLE 扫描线理论最小：4 字节行头 + 每通道每 128 像素 2 字节
        rle_min_row = 4 + 8 * ((width + 127) // 128)
        min_row = min(width * 4, rle_min_row)
    else:
        min_row = width * 4
    if len(data) - pos < height * min_row:
        raise ValueError('HDR 像素数据不完整')

    # 按行解码并逐步 extend：只有已成功解析的扫描线才进入输出缓冲，
    # 畸形/截断文件在首行失败时不会按声明尺寸预分配整幅内存
    out = bytearray()
    row_out = bytearray(width * 3)
    for _row in range(height):
        if pos + 4 > len(data):
            raise ValueError('HDR 像素数据不完整')
        if (width < 8 or width > 0x7fff or data[pos] != 2 or data[pos + 1] != 2
                or (data[pos + 2] & 0x80)):
            # 未压缩（flat）扫描线：直接读取 width * 4 字节
            need = width * 4
            if pos + need > len(data):
                raise ValueError('HDR 像素数据不完整')
            raw = data[pos:pos + need]
            pos += need
            for i in range(0, need, 4):
                _emit_rgbe(raw, i, row_out, i // 4 * 3)
            out.extend(row_out)
            continue
        scan_width = (data[pos + 2] << 8) | data[pos + 3]
        if scan_width != width:
            raise ValueError('HDR 扫描线宽度不一致')
        pos += 4
        channels = []
        for c in range(4):
            buf = bytearray()
            while len(buf) < width:
                if pos >= len(data):
                    raise ValueError('HDR RLE 数据不完整')
                cnt = data[pos]
                pos += 1
                if cnt > 128:
                    run = cnt - 128
                    if pos >= len(data):
                        raise ValueError('HDR RLE 数据不完整')
                    buf.extend(bytes([data[pos]]) * run)
                    pos += 1
                else:
                    if pos + cnt > len(data):
                        raise ValueError('HDR RLE 数据不完整')
                    buf.extend(data[pos:pos + cnt])
                    pos += cnt
            channels.append(buf)
        for x in range(width):
            _emit_rgbe4(channels[0][x], channels[1][x], channels[2][x],
                        channels[3][x], row_out, x * 3)
        out.extend(row_out)
    return Image.frombytes('RGB', (width, height), bytes(out))


def _emit_rgbe(raw, off, out, out_off):
    _emit_rgbe4(raw[off], raw[off + 1], raw[off + 2], raw[off + 3],
                out, out_off)


def _emit_rgbe4(r, g, b, e, out, out_off):
    if e == 0:
        out[out_off] = 0
        out[out_off + 1] = 0
        out[out_off + 2] = 0
        return
    f = math.ldexp(1.0, e - 136)
    rr, gg, bb = _hdr_tonemap(r * f, g * f, b * f)
    out[out_off] = rr
    out[out_off + 1] = gg
    out[out_off + 2] = bb


# ---------------------------------------------------------------------------
# OpenEXR (.exr)
# ---------------------------------------------------------------------------

_EXR_PIXEL_TYPES = {
    0: ('I', 4),   # UINT
    1: ('e', 2),   # HALF
    2: ('f', 4),   # FLOAT
}


def _exr_srgb_byte(c):
    if c <= 0.0:
        return 0
    if c >= 1.0:
        return 255
    # 线性 → sRGB 近似 gamma
    return int(round(255.0 * (c ** (1.0 / 2.2))))


def _exr_unpredict(buf):
    """OpenEXR ZIP 压缩：先逆 predictor（累加）再逆字节重排（两步都在原地）。"""
    out = bytearray(buf)
    n = len(out)
    if n == 0:
        return out
    # 逆 predictor：首字节不变，b[i] = b[i] + b[i-1] - 128（b[i-1] 为已还原值）
    prev = out[0]
    for i in range(1, n):
        v = (out[i] + prev - 128) & 0xff
        out[i] = v
        prev = v
    # 逆重排：压缩时偶数位字节放前半、奇数位字节放后半
    half = (n + 1) // 2
    res = bytearray(n)
    res[0::2] = out[:half]
    res[1::2] = out[half:]
    return res


def _exr_rle_decompress(raw, expected_len):
    """OpenEXR RLE 解压：负计数=字面量段，非负计数=重复段（计数 +1 个字节）。"""
    out = bytearray()
    i = 0
    n = len(raw)
    while i < n and len(out) < expected_len:
        c = raw[i]
        i += 1
        if c & 0x80:
            count = 256 - c  # 负计数的绝对值：字面量个数
            out.extend(raw[i:i + count])
            i += count
        else:
            count = c + 1
            if i >= n:
                raise ValueError('EXR RLE 数据不完整')
            out.extend(bytes([raw[i]]) * count)
            i += 1
    if len(out) < expected_len:
        raise ValueError('EXR RLE 解压长度不足')
    return bytes(out[:expected_len])


def _exr_chunk_data(raw, compression, expected_len):
    if compression == 0:      # NONE
        return raw
    if len(raw) == expected_len:
        # OpenEXR 在压缩后体积未减小时直接存原始数据
        return raw
    if compression == 1:      # RLE
        return _exr_unpredict(_exr_rle_decompress(raw, expected_len))
    if compression == 2 or compression == 3:  # ZIPS / ZIP
        if expected_len > _MAX_DECOMPRESSED_BYTES:
            raise ValueError('EXR ZIP 解压数据过大')
        try:
            # 限制解压输出长度，避免小体积压缩流解压出数百 MB 数据
            dobj = zlib.decompressobj()
            decompressed = dobj.decompress(raw, expected_len + 1)
        except zlib.error as exc:
            raise ValueError(f'EXR ZIP 解压失败: {exc}')
        if len(decompressed) > expected_len or dobj.unconsumed_tail:
            raise ValueError('EXR ZIP 解压数据超出预期长度')
        if len(decompressed) < expected_len:
            raise ValueError('EXR ZIP 解压数据长度不足')
        return _exr_unpredict(decompressed)
    raise ValueError(f'不支持的 EXR 压缩方式: {compression}')


def decode_openexr(data):
    """解码 OpenEXR（单部分扫描线）为 RGB PIL.Image。

    支持 compression = NONE(0) / RLE(1) / ZIPS(2) / ZIP(3)；像素类型 HALF / FLOAT / UINT。
    PIZ / PXR24 / B44 / DWAA / DWAB、分块与多部分 EXR 不做支持（由其它引擎兜底）。
    """
    if len(data) < 16 or data[:4] != b'\x76\x2f\x31\x01':
        raise ValueError('不是 OpenEXR 文件')
    version = struct.unpack_from('<I', data, 4)[0]
    if version & 0x200:
        raise ValueError('不支持分块 EXR')
    if version & 0x1000 or version & 0x800:
        raise ValueError('不支持深度/多部分 EXR')
    pos = 8
    attrs = {}

    def read_cstr(p):
        end = data.find(b'\0', p)
        if end < 0:
            raise ValueError('EXR 头部不完整')
        return data[p:end], end + 1

    while True:
        if pos >= len(data):
            raise ValueError('EXR 头部不完整')
        if data[pos] == 0:
            pos += 1
            break
        name, pos = read_cstr(pos)
        typ, pos = read_cstr(pos)
        if pos + 4 > len(data):
            raise ValueError('EXR 头部不完整')
        size = struct.unpack_from('<i', data, pos)[0]
        pos += 4
        if size < 0 or pos + size > len(data):
            raise ValueError('EXR 属性长度非法')
        attrs[name.decode('ascii', 'replace')] = (typ, data[pos:pos + size])
        pos += size

    if 'channels' not in attrs or 'dataWindow' not in attrs:
        raise ValueError('EXR 缺少必要属性')
    channels = []
    ch_raw = attrs['channels'][1]
    p = 0
    while p < len(ch_raw) and ch_raw[p] != 0:
        end = ch_raw.find(b'\0', p)
        if end < 0:
            raise ValueError('EXR 通道列表损坏')
        cname = ch_raw[p:end].decode('ascii', 'replace')
        p = end + 1
        if p + 16 > len(ch_raw):
            raise ValueError('EXR 通道信息损坏')
        pixel_type, _plinear, _x_samp, _y_samp = struct.unpack_from('<iB3xii', ch_raw, p)
        p += 16
        if pixel_type not in _EXR_PIXEL_TYPES:
            raise ValueError(f'EXR 通道像素类型非法: {pixel_type}')
        channels.append((cname, pixel_type))
    if not channels:
        raise ValueError('EXR 无通道')

    xmin, ymin, xmax, ymax = struct.unpack_from('<iiii', attrs['dataWindow'][1], 0)
    width = xmax - xmin + 1
    height = ymax - ymin + 1
    if width > 65535 or height > 65535:
        raise ValueError('EXR 尺寸非法')
    _check_pixel_limit(width, height, 'EXR ')
    compression = attrs.get('compression', ('', b'\x00'))[1][0] if attrs.get('compression') else 0
    if compression == 0 or compression == 1:
        lines_per_chunk = 1
    elif compression == 2:
        lines_per_chunk = 1
    elif compression == 3:
        lines_per_chunk = 16
    else:
        raise ValueError(f'不支持的 EXR 压缩方式: {compression}')

    # 通道到 R/G/B 的映射（无 RGB 时用 Y 通道）
    name_to_idx = {cname: i for i, (cname, _t) in enumerate(channels)}
    r_idx = name_to_idx.get('R')
    g_idx = name_to_idx.get('G')
    b_idx = name_to_idx.get('B')
    if r_idx is None or g_idx is None or b_idx is None:
        y_idx = name_to_idx.get('Y')
        if y_idx is not None:
            r_idx = g_idx = b_idx = y_idx
        else:
            # 单通道其它名称 → 灰度
            if len(channels) == 1:
                r_idx = g_idx = b_idx = 0
            else:
                raise ValueError('EXR 缺少 RGB/Y 通道')
    comp_sizes = [_EXR_PIXEL_TYPES[t][1] for _n, t in channels]
    comp_formats = [_EXR_PIXEL_TYPES[t][0] for _n, t in channels]
    row_bytes = sum(width * comp_sizes[i] for i in range(len(channels)))

    n_chunks = (height + lines_per_chunk - 1) // lines_per_chunk
    table_end = pos + n_chunks * 8
    if table_end > len(data):
        raise ValueError('EXR 扫描线偏移表不完整')
    offsets = struct.unpack_from('<%dQ' % n_chunks, data, pos)

    # 先校验全部扫描线块头（偏移、长度、y 坐标、未压缩块尺寸），
    # 再分配整幅输出缓冲，避免极小/畸形文件按声明尺寸分配巨量内存
    for off in offsets:
        if off + 8 > len(data):
            raise ValueError('EXR 块偏移非法')
        y_coord, packed_size = struct.unpack_from('<ii', data, off)
        if packed_size < 0 or off + 8 + packed_size > len(data):
            raise ValueError('EXR 块长度非法')
        y_start = y_coord - ymin
        if y_start < 0 or y_start >= height:
            raise ValueError('EXR 扫描线坐标越界')
        lines_here = min(lines_per_chunk, height - y_start)
        expected = lines_here * row_bytes
        if compression == 0 and packed_size != expected:
            raise ValueError('EXR 未压缩块长度非法')
        if compression != 0 and packed_size == 0:
            raise ValueError('EXR 压缩块为空')

    # 分配整幅输出缓冲前先实际解压首个扫描线块并校验其解压长度，
    # 避免压缩流无效/长度不足的畸形文件仍触发 width*height*3 的大块分配
    if offsets and compression != 0:
        off0 = offsets[0]
        y0, size0 = struct.unpack_from('<ii', data, off0)
        y_start0 = y0 - ymin
        lines0 = min(lines_per_chunk, height - y_start0)
        exp0 = lines0 * row_bytes
        buf0 = _exr_chunk_data(data[off0 + 8:off0 + 8 + size0], compression, exp0)
        if len(buf0) < exp0:
            raise ValueError('EXR 解压数据长度不足')

    out = bytearray(width * height * 3)
    for off in offsets:
        if off + 8 > len(data):
            raise ValueError('EXR 块偏移非法')
        y_coord, packed_size = struct.unpack_from('<ii', data, off)
        if packed_size < 0 or off + 8 + packed_size > len(data):
            raise ValueError('EXR 块长度非法')
        raw = data[off + 8:off + 8 + packed_size]
        y_start = y_coord - ymin
        if y_start < 0 or y_start >= height:
            raise ValueError('EXR 扫描线坐标越界')
        lines_here = min(lines_per_chunk, height - y_start)
        expected = lines_here * row_bytes
        buf = _exr_chunk_data(raw, compression, expected)
        if len(buf) < expected:
            raise ValueError('EXR 解压数据长度不足')
        bp = 0
        for line in range(lines_here):
            row = y_start + line
            vals = []
            for ci in range(len(channels)):
                count = width
                fmt = '<%d%s' % (count, comp_formats[ci])
                size = count * comp_sizes[ci]
                vals.append(struct.unpack_from(fmt, buf, bp))
                bp += size
            rv = vals[r_idx]
            gv = vals[g_idx]
            bv = vals[b_idx]
            base = row * width * 3
            for x in range(width):
                out[base + x * 3] = _exr_srgb_byte(rv[x])
                out[base + x * 3 + 1] = _exr_srgb_byte(gv[x])
                out[base + x * 3 + 2] = _exr_srgb_byte(bv[x])
    return Image.frombytes('RGB', (width, height), bytes(out))


# ---------------------------------------------------------------------------
# Lossless JPEG (SOF3) —— DNG / CR2 等 RAW 的常见压缩
# ---------------------------------------------------------------------------

class _LjpegBitReader:
    """Lossless JPEG 熵编码比特流读取（处理 0xFF00 字节填充）。"""

    def __init__(self, data, pos):
        self.data = data
        self.pos = pos
        self.buf = 0
        self.nbits = 0

    def _byte(self):
        d = self.data
        p = self.pos
        if p >= len(d):
            return 0
        b = d[p]
        p += 1
        if b == 0xff:
            if p >= len(d):
                self.pos = p
                return 0
            nb = d[p]
            if nb == 0x00:
                p += 1
            elif 0xd0 <= nb <= 0xd7:
                # 重启标记：清空缓冲并由上层按间隔重置预测器（此处简化：跳过标记）
                p += 1
                self.buf = 0
                self.nbits = 0
                self.pos = p
                b = self._byte()
                return b
            elif nb == 0xd9:
                self.pos = p + 1
                return 0
            else:
                p += 1
        self.pos = p
        return b

    def fill(self, n):
        while self.nbits < n:
            self.buf = (self.buf << 8) | self._byte()
            self.nbits += 8

    def peek(self, n):
        if n <= 0:
            return 0
        self.fill(n)
        return (self.buf >> (self.nbits - n)) & ((1 << n) - 1)

    def skip(self, n):
        if n <= 0:
            return
        if n > self.nbits:
            self.fill(n)
        self.nbits -= n
        if self.nbits:
            self.buf &= (1 << self.nbits) - 1
        else:
            self.buf = 0


def _ljpeg_build_lut(counts, symbols):
    lut_sym = [0] * 65536
    lut_len = [0] * 65536
    code = 0
    k = 0
    for length in range(1, 17):
        for _ in range(counts[length - 1]):
            if k >= len(symbols):
                raise ValueError('DHT 符号数不足')
            sym = symbols[k]
            k += 1
            start = code << (16 - length)
            end = (code + 1) << (16 - length)
            lut_sym[start:end] = [sym] * (end - start)
            lut_len[start:end] = [length] * (end - start)
            code += 1
        code <<= 1
    return lut_sym, lut_len


def _ljpeg_parse_dht(seg, tables):
    p = 0
    while p < len(seg):
        tc_th = seg[p]
        p += 1
        tc = tc_th >> 4
        th = tc_th & 0x0f
        counts = list(seg[p:p + 16])
        p += 16
        total = sum(counts)
        symbols = list(seg[p:p + total])
        p += total
        if p > len(seg):
            raise ValueError('DHT 段损坏')
        if tc == 0:
            tables[th] = _ljpeg_build_lut(counts, symbols)
        # AC 表在无损 JPEG 中不使用，忽略


def _ljpeg_decode(data):
    """解码 Lossless JPEG (SOF3) 数据流。

    返回 dict:
      {'width', 'height', 'precision', 'planes': [array('H'), ...]}
    planes 按 SOF 分量顺序（每个分量 width*height 个样本）。
    """
    if len(data) < 4 or data[:2] != b'\xff\xd8':
        raise ValueError('不是 JPEG 流（缺少 SOI）')
    pos = 2
    huff = {}
    frame = None
    scan = None
    entropy_start = None
    while pos + 1 < len(data):
        if data[pos] != 0xff:
            pos += 1
            continue
        while pos < len(data) and data[pos] == 0xff:
            pos += 1
        if pos >= len(data):
            break
        marker = data[pos]
        pos += 1
        if marker == 0xd9:
            break
        if marker == 0xd8 or marker == 0x01 or 0xd0 <= marker <= 0xd7:
            continue
        if pos + 2 > len(data):
            break
        seglen = struct.unpack_from('>H', data, pos)[0]
        if seglen < 2 or pos + seglen > len(data):
            raise ValueError('JPEG 段长度非法')
        seg = data[pos + 2:pos + seglen]
        pos += seglen
        if marker == 0xc4:
            _ljpeg_parse_dht(seg, huff)
        elif marker == 0xc3:
            if len(seg) < 6:
                raise ValueError('SOF3 段损坏')
            precision = seg[0]
            height = struct.unpack_from('>H', seg, 1)[0]
            width = struct.unpack_from('>H', seg, 3)[0]
            ncomp = seg[5]
            if len(seg) < 6 + 3 * ncomp:
                raise ValueError('SOF3 分量表损坏')
            comps = []
            for k in range(ncomp):
                cid = seg[6 + 3 * k]
                hv = seg[7 + 3 * k]
                tq = seg[8 + 3 * k]
                comps.append((cid, hv, tq))
            frame = (precision, height, width, comps)
        elif marker in (0xc0, 0xc1, 0xc2, 0xc5, 0xc6, 0xc7, 0xc9, 0xca, 0xcb):
            raise ValueError(f'非无损 JPEG (SOF{marker - 0xc0})，无法按 SOF3 解码')
        elif marker == 0xda:
            if frame is None:
                raise ValueError('SOS 出现在 SOF 之前')
            if len(seg) < 1:
                raise ValueError('SOS 段损坏')
            ns = seg[0]
            if len(seg) < 1 + 2 * ns + 3:
                raise ValueError('SOS 分量表损坏')
            scan_comps = []
            for k in range(ns):
                cs = seg[1 + 2 * k]
                td = seg[2 + 2 * k] >> 4
                scan_comps.append((cs, td))
            ss = seg[1 + 2 * ns]
            se = seg[2 + 2 * ns]
            ahal = seg[3 + 2 * ns]
            if ahal >> 4 != 0:
                raise ValueError('不支持逐次逼近无损 JPEG')
            scan = (scan_comps, ss, se, ahal & 0x0f)
            entropy_start = pos
            break
    if frame is None or scan is None or entropy_start is None:
        raise ValueError('JPEG 缺少 SOF3/SOS')
    precision, height, width, comps = frame
    scan_comps, predictor, se, pt = scan
    if precision < 2 or precision > 16:
        raise ValueError(f'不支持的 JPEG 精度: {precision}')
    if width > 65535 or height > 65535:
        raise ValueError('JPEG 尺寸非法')
    _check_pixel_limit(width, height, 'JPEG ')
    if len(comps) == 0:
        raise ValueError('JPEG 无分量')
    if len(comps) > 4:
        raise ValueError(f'不支持的 JPEG 分量数: {len(comps)}')
    if predictor < 1 or predictor > 7:
        raise ValueError(f'不支持的预测器: {predictor}')
    # 无损 JPEG 不支持分量采样，要求全部为 1x1
    for _cid, hv, _tq in comps:
        if hv != 0x11:
            raise ValueError('不支持非 1x1 采样的无损 JPEG')
    cid_to_idx = {cid: i for i, (cid, _hv, _tq) in enumerate(comps)}
    scan_idx = []
    for cs, td in scan_comps:
        if cs not in cid_to_idx:
            raise ValueError('SOS 引用了不存在的分量')
        if td not in huff:
            raise ValueError('SOS 引用了不存在的 Huffman 表')
        scan_idx.append((cid_to_idx[cs], huff[td]))
    if len(scan_idx) != len(comps):
        raise ValueError('暂不支持非交错/多扫描无损 JPEG')

    npix = width * height
    # 每个像素每个分量至少消耗 1 bit 霍夫曼码：熵编码数据明显不足时直接拒绝，
    # 避免按声明尺寸分配 planes 后再解码
    if (len(data) - entropy_start) * 8 < npix * len(scan_idx):
        raise ValueError('JPEG 熵编码数据不完整')
    planes = [array.array('H', [0]) * npix for _ in comps]
    first_pred = 1 << (precision - pt - 1)
    reader = _LjpegBitReader(data, entropy_start)

    def decode_diff(lut_sym, lut_len):
        code = reader.peek(16)
        l = lut_len[code]
        if l == 0:
            raise ValueError('JPEG Huffman 解码失败')
        sym = lut_sym[code]
        reader.skip(l)
        if sym == 0:
            return 0
        if sym == 16:
            # 16 类：差值为 32768（规范特例）
            return 32768
        if sym > 16:
            raise ValueError(f'JPEG Huffman 符号非法: {sym}')
        v = reader.peek(sym)
        reader.skip(sym)
        if v < (1 << (sym - 1)):
            return v - ((1 << sym) - 1)
        return v

    for y in range(height):
        row_base = y * width
        prev_base = row_base - width
        for x in range(width):
            for comp_idx, table in scan_idx:
                diff = decode_diff(table[0], table[1])
                plane = planes[comp_idx]
                if x == 0 and y == 0:
                    pred = first_pred
                else:
                    ra = plane[row_base + x - 1] if x > 0 else (
                        plane[prev_base] if y > 0 else 0)
                    rb = plane[prev_base + x] if y > 0 else 0
                    rc = plane[prev_base + x - 1] if (x > 0 and y > 0) else 0
                    if predictor == 1:
                        pred = ra
                    elif predictor == 2:
                        pred = rb
                    elif predictor == 3:
                        pred = rc
                    elif predictor == 4:
                        pred = ra + rb - rc
                    elif predictor == 5:
                        pred = ra + ((rb - rc) >> 1)
                    elif predictor == 6:
                        pred = rb + ((ra - rc) >> 1)
                    else:
                        pred = (ra + rb) >> 1
                val = (pred + diff) & 0xffff
                if val >= (1 << precision):
                    val &= (1 << precision) - 1
                plane[row_base + x] = val
    # 多分量交错时按 scanIdx 解交错写入；上述循环已按平面写回（planes 顺序即 SOF 顺序，
    # 由于要求 len(scan_idx)==len(comps) 且交错，每个 MCU 依次写各分量已正确）。
    return {
        'width': width,
        'height': height,
        'precision': precision,
        'planes': planes,
    }


def decode_ljpeg(data):
    return _ljpeg_decode(data)


# ---------------------------------------------------------------------------
# TIFF 容器 RAW（DNG / 未压缩 NEF、ARW 等）
# ---------------------------------------------------------------------------

_TIFF_TYPE_SIZES = {
    1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8,
    13: 4,
}


def _tiff_tag_raw(data, endian, tags, tag):
    if tag not in tags:
        return None
    typ, count, pointer = tags[tag]
    size = _TIFF_TYPE_SIZES.get(typ, 1) * count
    if size <= 4:
        return data[pointer:pointer + size]
    off = struct.unpack_from(endian + 'I', data, pointer)[0]
    if off + size > len(data):
        raise ValueError('TIFF 标签值越界')
    return data[off:off + size]


def _tiff_values(data, endian, tags, tag, default=None):
    if tag not in tags:
        return default
    typ, count, pointer = tags[tag]
    raw = _tiff_tag_raw(data, endian, tags, tag)
    if raw is None:
        return default
    if typ in (1, 6, 7):
        return list(raw)
    if typ == 2:
        return raw.rstrip(b'\0').decode('latin-1')
    fmt = {3: 'H', 4: 'I', 8: 'h', 9: 'i', 11: 'f', 12: 'd', 13: 'I'}.get(typ)
    if fmt is None:
        if typ == 5:
            vals = struct.unpack_from(endian + 'II' * count, raw)
            return [vals[2 * i] / vals[2 * i + 1] if vals[2 * i + 1] else 0.0
                    for i in range(count)]
        if typ == 10:
            vals = struct.unpack_from(endian + 'ii' * count, raw)
            return [vals[2 * i] / vals[2 * i + 1] if vals[2 * i + 1] else 0.0
                    for i in range(count)]
        return list(raw)
    need = count * struct.calcsize(fmt)
    return list(struct.unpack_from(endian + fmt * count, raw[:need]))


def _tiff_parse_ifd(data, endian, offset):
    if offset <= 0 or offset + 2 > len(data):
        raise ValueError('TIFF IFD 偏移非法')
    n = struct.unpack_from(endian + 'H', data, offset)[0]
    p = offset + 2
    if p + n * 12 + 4 > len(data):
        raise ValueError('TIFF IFD 越界')
    tags = {}
    for _ in range(n):
        tag, typ, count = struct.unpack_from(endian + 'HHI', data, p)
        tags[tag] = (typ, count, p + 8)
        p += 12
    next_off = struct.unpack_from(endian + 'I', data, p)[0]
    return tags, next_off


def _collect_tiff_ifds(data, endian, offset, out, seen, depth=0):
    while offset and offset not in seen and depth < 8 and len(out) < 64:
        seen.add(offset)
        try:
            tags, next_off = _tiff_parse_ifd(data, endian, offset)
        except ValueError:
            break
        out.append(tags)
        # 子 IFD（SubIFD tag 330）
        if 330 in tags:
            try:
                sub = _tiff_values(data, endian, tags, 330)
            except ValueError:
                sub = None
            for off in sub or []:
                if off:
                    _collect_tiff_ifds(data, endian, off, out, seen, depth + 1)
        offset = next_off


def _packbits_decode(data, max_len=None):
    """PackBits 解压；``max_len`` 给定时输出超过该长度立即报错。"""
    out = bytearray()
    i = 0
    n = len(data)
    while i < n:
        c = data[i]
        i += 1
        if c < 128:
            run = c + 1
            if i + run > n:
                raise ValueError('TIFF PackBits 数据不完整')
            if max_len is not None and len(out) + run > max_len:
                raise ValueError('TIFF PackBits 解压数据过大')
            out.extend(data[i:i + run])
            i += run
        elif c > 128:
            if i >= n:
                raise ValueError('TIFF PackBits 数据不完整')
            run = 257 - c
            if max_len is not None and len(out) + run > max_len:
                raise ValueError('TIFF PackBits 解压数据过大')
            out.extend(bytes([data[i]]) * run)
            i += 1
    return bytes(out)



def _u16_samples(buf, bits, endian):
    """原始样本字节 → array('H')（主机字节序；8/16 位为原值，32 位取高 16 位）。"""
    if bits <= 8:
        out = bytearray(len(buf) * 2)
        if sys.byteorder == 'little':
            out[0::2] = buf
        else:
            out[1::2] = buf
        arr = array.array('H')
        arr.frombytes(bytes(out))
        return arr
    if bits <= 16:
        arr = array.array('H')
        arr.frombytes(bytes(buf[:len(buf) & ~1]))
        if (endian == '<') != (sys.byteorder == 'little'):
            arr.byteswap()
        return arr
    if bits <= 32:
        out = bytearray((len(buf) // 4) * 2)
        if endian == '<':
            out[0::2] = buf[2::4]
            out[1::2] = buf[3::4]
        else:
            out[0::2] = buf[1::4]
            out[1::2] = buf[0::4]
        arr = array.array('H')
        arr.frombytes(bytes(out))
        if sys.byteorder != 'little':
            arr.byteswap()
        return arr
    raise ValueError(f'不支持的 BitsPerSample: {bits}')


def _undo_horizontal_predictor(arr, spp, bits):
    """TIFF Predictor=2：按通道累加还原水平差分。"""
    mask = (1 << min(bits, 16)) - 1
    n = len(arr)
    for i in range(spp, n):
        arr[i] = (arr[i] + arr[i - spp]) & mask


def _apply_raw_lut(arr, black, white, precision):
    """uint16 样本 → 8 位 bytes（黑白电平拉伸 + gamma 1/2.2，低字节线性插值保精度）。"""
    if white is None or white <= black:
        white = float((1 << precision) - 1)
    span = float(white) - float(black)
    if span <= 0:
        span = 1.0

    def mapv(v):
        t = (v - black) / span
        if t <= 0.0:
            return 0
        if t >= 1.0:
            return 255
        return int(round(255.0 * (t ** (1.0 / 2.2))))

    raw = arr.tobytes()
    if sys.byteorder != 'little':
        tmp = array.array('H', arr)
        tmp.byteswap()
        raw = tmp.tobytes()
    n = len(arr)
    if precision <= 8:
        # 8 位样本：值域 0..255，直接查 256 项 LUT
        lut = [mapv(v) for v in range(256)]
        return Image.frombytes('L', (n, 1), raw[0::2]).point(lut).tobytes()
    base = [mapv(hi << 8) for hi in range(256)]
    slope = [max(0, min(255, mapv((hi << 8) + 255) - base[hi]))
             for hi in range(256)]
    hi = Image.frombytes('L', (n, 1), raw[1::2])
    lo = Image.frombytes('L', (n, 1), raw[0::2])
    out = ImageChops.add(hi.point(base), ImageChops.multiply(hi.point(slope), lo))
    return out.tobytes()


def _orientation_image(img, orientation):
    if orientation == 2:
        return img.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    if orientation == 3:
        return img.transpose(Image.Transpose.ROTATE_180)
    if orientation == 4:
        return img.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    if orientation == 5:
        return img.transpose(Image.Transpose.TRANSPOSE)
    if orientation == 6:
        return img.transpose(Image.Transpose.ROTATE_270)
    if orientation == 7:
        return img.transpose(Image.Transpose.TRANSVERSE)
    if orientation == 8:
        return img.transpose(Image.Transpose.ROTATE_90)
    return img


def _demosaic_bayer(raw, width, height, pattern):
    """2x2 Bayer CFA → RGB：各子格双线性放大到全尺寸后合并。"""
    residues = {}
    for ry in (0, 1):
        for rx in (0, 1):
            c = pattern[ry][rx]
            if c is None or c not in (0, 1, 2):
                continue
            h2 = (height - ry + 1) // 2
            w2 = (width - rx + 1) // 2
            if h2 <= 0 or w2 <= 0:
                continue
            out = bytearray()
            for y in range(ry, height, 2):
                row = raw[y * width:(y + 1) * width]
                out += row[rx::2]
            if len(out) != w2 * h2:
                out = out[:w2 * h2]
                if len(out) < w2 * h2:
                    out.extend(bytes(w2 * h2 - len(out)))
            sub = Image.frombytes('L', (w2, h2), bytes(out))
            residues.setdefault(c, []).append(
                sub.resize((width, height), Image.Resampling.BILINEAR))
    if 0 not in residues or 1 not in residues or 2 not in residues:
        raise ValueError('CFA 图案缺少 R/G/B 通道')

    def merge(ch):
        imgs = residues[ch]
        if not imgs:
            return Image.new('L', (width, height), 0)
        res = imgs[0]
        for more in imgs[1:]:
            res = Image.blend(res, more, 0.5)
        return res

    return Image.merge('RGB', (merge(0), merge(1), merge(2)))


def decode_tiff_raw(data):
    """解码 TIFF 容器 RAW（CFA / LinearRaw）为 RGB PIL.Image。

    覆盖 DNG、未压缩 NEF / ARW、CR2（TIFF 容器 + Lossless JPEG）等：
    - PhotometricInterpretation：CFA(32803) / LinearRaw(34892)；
    - 压缩：无压缩(1) / 旧式 JPEG(6) / Lossless JPEG(7) / Deflate(8, 32946) / PackBits(32773)；
    - 8/16/32 位样本，条带或分块，2x2 Bayer 去马赛克或三通道 LinearRaw；
    - 读取 BlackLevel(50714) / WhiteLevel(50717) / Orientation(274) /
      DefaultCropOrigin(50719) / DefaultCropSize(50720) / CFAPattern(33421,33422)。
    不支持的变体（LZW、Nikon/Sony 私有压缩、X-Trans 等）抛出异常由其它引擎兜底。
    """
    if len(data) < 8 or data[:2] not in (b'II', b'MM'):
        raise ValueError('不是 TIFF 文件')
    endian = '<' if data[:2] == b'II' else '>'
    if struct.unpack_from(endian + 'H', data, 2)[0] != 42:
        raise ValueError('仅支持经典 TIFF（不支持 BigTIFF/CR3 等）')
    first = struct.unpack_from(endian + 'I', data, 4)[0]
    ifds = []
    seen = set()
    _collect_tiff_ifds(data, endian, first, ifds, seen)
    # Canon CR2：RAW IFD 偏移另存于 CR2 头（偏移 12）
    if endian == '<' and len(data) >= 16 and data[8:10] == b'CR':
        raw_ifd = struct.unpack_from('<I', data, 12)[0]
        if raw_ifd:
            _collect_tiff_ifds(data, endian, raw_ifd, ifds, seen)
    if not ifds:
        raise ValueError('TIFF 无 IFD')

    best = None
    best_key = None
    for tags in ifds:
        try:
            width = _tiff_values(data, endian, tags, 256, [0])[0]
            height = _tiff_values(data, endian, tags, 257, [0])[0]
            photo = _tiff_values(data, endian, tags, 262, [0])[0]
        except Exception:
            continue
        if width <= 0 or height <= 0:
            continue
        if photo not in (32803, 34892):  # CFA / LinearRaw
            continue
        newsub = 0
        try:
            nsv = _tiff_values(data, endian, tags, 254, [0])
            newsub = nsv[0] if nsv else 0
        except Exception:
            pass
        # 优先非缩略图（NewSubfileType bit0 为 0）且面积更大
        key = (0 if (newsub & 1) else 1, width * height)
        if best_key is None or key > best_key:
            best_key = key
            best = tags
    if best is None:
        raise ValueError('未找到 CFA/LinearRaw 图像 IFD')

    tags = best
    width = int(_tiff_values(data, endian, tags, 256)[0])
    height = int(_tiff_values(data, endian, tags, 257)[0])
    if width <= 0 or height <= 0:
        raise ValueError('TIFF 尺寸非法')
    bps_list = _tiff_values(data, endian, tags, 258, [8]) or [8]
    bits = int(bps_list[0])
    if bits <= 0 or bits > 32:
        raise ValueError(f'不支持的 TIFF 位深: {bits}')
    spp = int(_tiff_values(data, endian, tags, 277, [1])[0])
    photo = int(_tiff_values(data, endian, tags, 262, [0])[0])
    compression = int(_tiff_values(data, endian, tags, 259, [1])[0])
    predictor = int(_tiff_values(data, endian, tags, 317, [1])[0] or 1)
    orientation = int(_tiff_values(data, endian, tags, 274, [1])[0] or 1)
    # RAW IFD 未写 Orientation 时沿用 IFD0 的
    if 274 not in tags and ifds:
        try:
            o0 = _tiff_values(data, endian, ifds[0], 274)
            if o0 and o0[0]:
                orientation = int(o0[0])
        except Exception:
            pass
    black = 0.0
    white = None
    try:
        bl = _tiff_values(data, endian, tags, 50714)
        if bl:
            bl_vals = [float(v) for v in (list(bl) if isinstance(bl, (list, tuple)) else [bl])[:4]]
            black = sum(bl_vals) / len(bl_vals)
    except Exception:
        black = 0.0
    try:
        wl = _tiff_values(data, endian, tags, 50717)
        if wl:
            white = float(wl[0])
    except Exception:
        white = None

    if compression not in (1, 6, 7, 8, 32946, 32773):
        raise ValueError(f'不支持的 TIFF RAW 压缩方式: {compression}')
    if spp not in (1, 3):
        raise ValueError(f'不支持的 SamplesPerPixel: {spp}')
    # 像素预算计入 SamplesPerPixel：整幅 samples 缓冲为 width*height*spp 个
    # 16 位样本（spp=3 时是像素数的 3 倍），必须在分配前按样本数校上限
    _check_pixel_limit(width, height, 'TIFF ', samples=spp)

    strips_off = _tiff_values(data, endian, tags, 273)
    strips_cnt = _tiff_values(data, endian, tags, 279)
    tiles_off = _tiff_values(data, endian, tags, 324)
    tiles_cnt = _tiff_values(data, endian, tags, 325)
    rows_per_strip = int(_tiff_values(data, endian, tags, 278, [height])[0] or height)
    if rows_per_strip <= 0:
        rows_per_strip = height
    tile_w = _tiff_values(data, endian, tags, 322, [0])[0]
    tile_h = _tiff_values(data, endian, tags, 323, [0])[0]
    is_tiled = bool(tiles_off and tiles_cnt)
    tw_eff = int(tile_w or width) or width
    th_eff = int(tile_h or height) or height
    if tw_eff <= 0:
        tw_eff = width
    if th_eff <= 0:
        th_eff = height
    if is_tiled and tw_eff * th_eff > _MAX_DECODE_PIXELS:
        raise ValueError(f'TIFF 分块尺寸过大（{tw_eff}x{th_eff}）')
    bytes_per_sample = max(1, (bits + 7) // 8)

    def decode_chunk(raw_bytes, expected_samples):
        """返回 (array('H') 样本, 样本精度)。

        数据不足或解压/输出超出预期时直接抛错，不再补零凑出整幅图像。
        """
        if compression in (6, 7):  # Lossless JPEG（CR2 用 6，DNG 用 7）
            info = _ljpeg_decode(raw_bytes)
            planes = info['planes']
            prec = int(info['precision'])
            if len(planes) == 1:
                arr = planes[0]
            else:
                cnt = min(len(p) for p in planes)
                arr = array.array('H', [0]) * (cnt * len(planes))
                for ci, p in enumerate(planes):
                    arr[ci::len(planes)] = p[:cnt]
            if len(arr) < expected_samples:
                raise ValueError('TIFF Lossless JPEG 像素数据不足')
            return arr[:expected_samples], prec
        need = expected_samples * bytes_per_sample
        if compression == 1:
            buf = bytes(raw_bytes)
            if len(buf) < need:
                raise ValueError('TIFF 未压缩像素数据不足')
        elif compression in (8, 32946):
            if need > _MAX_DECOMPRESSED_BYTES:
                raise ValueError('TIFF Deflate 解压数据过大')
            try:
                dobj = zlib.decompressobj()
                buf = dobj.decompress(raw_bytes, need + 1)
            except zlib.error as exc:
                raise ValueError(f'TIFF Deflate 解压失败: {exc}')
            if len(buf) > need or dobj.unconsumed_tail:
                raise ValueError('TIFF Deflate 解压数据过大')
            if len(buf) < need:
                raise ValueError('TIFF Deflate 像素数据不足')
        elif compression == 32773:
            buf = _packbits_decode(raw_bytes, max_len=need)
            if len(buf) < need:
                raise ValueError('TIFF PackBits 像素数据不足')
        else:
            raise ValueError(f'不支持的 TIFF RAW 压缩方式: {compression}')
        arr = _u16_samples(buf, bits, endian)
        if predictor == 2:
            _undo_horizontal_predictor(arr, spp, bits)
        if len(arr) < expected_samples:
            raise ValueError('TIFF 像素数据不足')
        return arr[:expected_samples], bits

    # 分配整幅样本缓冲前先校验全部条带/分块的偏移与长度（所有压缩方式），
    # 未压缩格式另校验数据量足够；畸形/越界文件在分配前即拒绝
    if is_tiled:
        for ti, off in enumerate(tiles_off):
            if ti >= len(tiles_cnt):
                break
            cnt = int(tiles_cnt[ti])
            if off < 0 or cnt < 0 or off + cnt > len(data):
                raise ValueError('TIFF 分块数据越界')
            if compression == 1:
                need_tile = tw_eff * th_eff * spp * bytes_per_sample
                if cnt < need_tile:
                    raise ValueError('TIFF 未压缩像素数据不足')
    elif strips_off:
        for si, off in enumerate(strips_off):
            if si >= len(strips_cnt):
                break
            y0 = si * rows_per_strip
            if y0 >= height:
                break
            rows_here = min(rows_per_strip, height - y0)
            cnt = int(strips_cnt[si])
            if off < 0 or cnt < 0 or off + cnt > len(data):
                raise ValueError('TIFF 条带数据越界')
            if compression == 1:
                need_strip = rows_here * width * spp * bytes_per_sample
                if cnt < need_strip:
                    raise ValueError('TIFF 未压缩像素数据不足')

    # 整幅样本缓冲延迟到首个条带/分块成功解码后才分配：
    # Deflate/PackBits/Lossless JPEG 等压缩数据无效时不会先分配数百 MB
    samples = None
    precision_used = bits
    if is_tiled:
        tw = tw_eff
        th = th_eff
        across = (width + tw - 1) // tw
        for ti, off in enumerate(tiles_off):
            if ti >= len(tiles_cnt):
                break
            top, prec = decode_chunk(data[off:off + tiles_cnt[ti]], tw * th * spp)
            if samples is None:
                samples = array.array('H', [0]) * (width * height * spp)
            precision_used = prec
            tx = (ti % across) * tw
            ty = (ti // across) * th
            for r in range(th):
                y = ty + r
                if y >= height:
                    break
                cw = min(tw, width - tx)
                if cw <= 0:
                    continue
                src = r * tw * spp
                dst = (y * width + tx) * spp
                samples[dst:dst + cw * spp] = top[src:src + cw * spp]
    elif strips_off:
        for si, off in enumerate(strips_off):
            if si >= len(strips_cnt):
                break
            y0 = si * rows_per_strip
            if y0 >= height:
                break
            rows_here = min(rows_per_strip, height - y0)
            count = rows_here * width * spp
            top, prec = decode_chunk(data[off:off + strips_cnt[si]], count)
            if samples is None:
                samples = array.array('H', [0]) * (width * height * spp)
            precision_used = prec
            dst = y0 * width * spp
            samples[dst:dst + count] = top[:count]
    else:
        raise ValueError('TIFF RAW 缺少像素数据（无条带/分块）')
    if samples is None:
        raise ValueError('TIFF RAW 缺少像素数据（无条带/分块）')

    if spp == 1:
        gray = _apply_raw_lut(samples, black, white, precision_used)
        pattern = [[0, 1], [1, 2]]
        pattern_ok = False
        if photo == 32803:
            pat_dims = None
            pat_vals = None
            try:
                pat_dims = _tiff_values(data, endian, tags, 33421)
            except Exception:
                pat_dims = None
            try:
                pat_vals = _tiff_values(data, endian, tags, 33422)
            except Exception:
                pat_vals = None
            if pat_dims and len(pat_dims) >= 2 and pat_vals:
                pr, pc = int(pat_dims[0]), int(pat_dims[1])
                if pr == 2 and pc == 2 and len(pat_vals) >= 4:
                    pat = []
                    for r in range(2):
                        row = []
                        for c in range(2):
                            v = int(pat_vals[r * 2 + c])
                            row.append(v if v in (0, 1, 2) else None)
                        pat.append(row)
                    if all(v is not None for row in pat for v in row):
                        pattern = pat
                        pattern_ok = True
        if pattern_ok:
            img = _demosaic_bayer(gray, width, height, pattern)
        else:
            img = Image.frombytes('L', (width, height), gray)
            img = Image.merge('RGB', (img, img, img))
    else:
        rgb = _apply_raw_lut(samples, black, white, precision_used)
        img = Image.frombytes('RGB', (width, height), rgb)

    # DefaultCropOrigin(50719) / DefaultCropSize(50720)（DNG）
    try:
        corigin = _tiff_values(data, endian, tags, 50719)
        csize = _tiff_values(data, endian, tags, 50720)
        if csize and len(csize) >= 2 and csize[0] and csize[1]:
            cw = int(round(float(csize[0])))
            ch = int(round(float(csize[1])))
            cx = int(round(float(corigin[0]))) if corigin and len(corigin) >= 2 else 0
            cy = int(round(float(corigin[1]))) if corigin and len(corigin) >= 2 else 0
            if cw > 0 and ch > 0 and cx >= 0 and cy >= 0 \
                    and cx + cw <= width and cy + ch <= height \
                    and (cw != width or ch != height):
                img = img.crop((cx, cy, cx + cw, cy + ch))
    except Exception:
        pass

    return _orientation_image(img, orientation)
