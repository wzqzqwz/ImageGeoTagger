"""第五十七轮审核修复回归测试（2027-01-01）

覆盖：
  - R57-1 自研解码器（HDR / EXR / LJPEG / TIFF RAW）像素上限、解压输出上限、
          分配前校验、TIFF 不足数据不再补零（畸形/极端尺寸快速拒绝）
  - R57-2 内置 Perl 运行失败时 check_exiftool 回退直接运行 exiftool 脚本，
          三级探测顺序（内置 perl → 直跑脚本 → PATH）与失败状态缓存；
          PATH 中无 exiftool 时不再记录 ERROR 堆栈
  - R57-3 幻灯片解码看门狗超时跳过、快速切图单飞合并（不堆积解码线程）
  - R57-4 打包脚本校验 Info.plist 版本/签名、按 lipo 推导架构、动态读取
          内置 ExifTool/Perl 版本；Perl 构建脚本校验和/原子替换/自检
  - R57-5 spec LSMinimumSystemVersion=11.0 与 README 平台声明区分源码/发布产物
  - R57-6 decode_openexr docstring 与 README 项目结构/打包章节更新
"""

import os
import queue
import struct
import subprocess
import time
import types
import zlib

import pytest
from PIL import Image

from utils import image_decoders as idc

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------------------
# R57-1：解码器资源上限与畸形文件拒绝
# ---------------------------------------------------------------------------

def _hdr_header(width, height):
    return (b'#?RADIANCE\nFORMAT=32-bit_rle_rgbe\n\n'
            + f'-Y {height} +X {width}\n'.encode('ascii'))


def test_hdr_tiny_file_with_huge_declared_size_rejected_before_alloc():
    data = _hdr_header(8000, 8000) + bytes(16)
    assert len(data) < 128
    with pytest.raises(ValueError) as ei:
        idc.decode_radiance_hdr(data)
    assert '不完整' in str(ei.value) or '尺寸过大' in str(ei.value)


def test_hdr_over_pixel_limit_rejected():
    data = _hdr_header(20000, 20000) + bytes(16)
    with pytest.raises(ValueError) as ei:
        idc.decode_radiance_hdr(data)
    assert '尺寸过大' in str(ei.value)


def test_hdr_small_valid_file_still_decodes():
    pixels = [(128, 128, 128, 129), (0, 0, 0, 0), (255, 0, 0, 128), (64, 128, 128, 129)]
    data = _hdr_header(4, 1) + bytes(v for px in pixels for v in px)
    img = idc.decode_radiance_hdr(data)
    assert img.size == (4, 1)


def _exr_cstr(s):
    return s.encode('ascii') + b'\0'


def _exr_attr(name, typ, payload):
    return _exr_cstr(name) + _exr_cstr(typ) + struct.pack('<i', len(payload)) + payload


def _exr_header(width, height, compression):
    chlist = b''.join(
        _exr_cstr(name) + struct.pack('<iB3xii', 1, 0, 1, 1)
        for name in ('B', 'G', 'R')) + b'\0'
    attrs = (
        _exr_attr('channels', 'chlist', chlist)
        + _exr_attr('compression', 'compression', bytes([compression]))
        + _exr_attr('dataWindow', 'box2i',
                    struct.pack('<iiii', 0, 0, width - 1, height - 1))
    )
    return struct.pack('<II', 0x01312f76, 2) + attrs + b'\0'


def test_exr_zero_offset_table_rejected_before_alloc():
    header = _exr_header(8000, 8000, 0)
    data = header + b'\0' * (8000 * 8)  # 每行一个扫描线块，偏移表全 0
    with pytest.raises(ValueError) as ei:
        idc.decode_openexr(data)
    assert 'EXR' in str(ei.value)


def test_exr_over_pixel_limit_rejected():
    data = _exr_header(20000, 6000, 0) + b'\0' * (6000 * 8)
    with pytest.raises(ValueError) as ei:
        idc.decode_openexr(data)
    assert '尺寸过大' in str(ei.value)


def test_exr_zip_bomb_output_bounded():
    # 1x1 图像期望解压 6 字节；压缩流实际解压 4MB 全零数据
    header = _exr_header(1, 1, 2)
    payload = zlib.compress(b'\0' * (4 * 1024 * 1024))
    offset = len(header) + 8
    table = struct.pack('<Q', offset)
    chunk = struct.pack('<ii', 0, len(payload)) + payload
    data = header + table + chunk
    with pytest.raises(ValueError) as ei:
        idc.decode_openexr(data)
    assert '超出预期长度' in str(ei.value) or '长度' in str(ei.value)


def test_ljpeg_tiny_entropy_data_rejected_before_planes_alloc():
    def malformed(width, height):
        seg = bytearray(b'\xff\xd8')
        dht = b'\x00' + bytes(16)  # 空 Huffman 表
        seg += b'\xff\xc4' + struct.pack('>H', 2 + len(dht)) + dht
        sof = bytes([12]) + struct.pack('>HH', height, width) + bytes([1, 1, 0x11, 0])
        seg += b'\xff\xc3' + struct.pack('>H', 2 + len(sof)) + sof
        sos = bytes([1, 1, 0x00, 1, 0, 0])
        seg += b'\xff\xda' + struct.pack('>H', 2 + len(sos)) + sos
        return bytes(seg + b'\xff\xd9')

    data = malformed(8000, 8000)
    assert len(data) < 100
    with pytest.raises(ValueError) as ei:
        idc.decode_ljpeg(data)
    assert '熵编码数据不完整' in str(ei.value)

    with pytest.raises(ValueError) as ei2:
        idc.decode_ljpeg(malformed(20000, 20000))
    assert '尺寸过大' in str(ei2.value)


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


def test_tiff_tiny_uncompressed_strip_no_longer_zero_fills_whole_image():
    data = _build_tiff_with_strips(_cfa_tags(6000, 6000), [bytes(64)])
    assert len(data) < 1024
    with pytest.raises(ValueError) as ei:
        idc.decode_tiff_raw(data)
    assert '未压缩像素数据不足' in str(ei.value)


def test_tiff_extreme_dimensions_rejected_before_alloc():
    data = _build_tiff_with_strips(_cfa_tags(200000, 200000), [bytes(64)])
    with pytest.raises(ValueError) as ei:
        idc.decode_tiff_raw(data)
    assert '尺寸过大' in str(ei.value)


def test_tiff_deflate_bomb_output_bounded():
    bomb = zlib.compress(b'\0' * (4 * 1024 * 1024))
    data = _build_tiff_with_strips(
        _cfa_tags(8, 8, {259: (3, [8])}), [bomb])
    with pytest.raises(ValueError) as ei:
        idc.decode_tiff_raw(data)
    assert 'Deflate' in str(ei.value) and ('过大' in str(ei.value)
                                          or '不足' in str(ei.value))


def test_packbits_output_limit_and_truncation():
    # 0x81 = 重复 128 字节；max_len=10 时应立即拒绝
    with pytest.raises(ValueError) as ei:
        idc._packbits_decode(b'\x81\x00', max_len=10)
    assert '过大' in str(ei.value)
    # 声明 5 字节字面量但数据被截断
    with pytest.raises(ValueError) as ei2:
        idc._packbits_decode(b'\x05ab')
    assert '不完整' in str(ei2.value)
    # 正常数据仍可解压
    assert idc._packbits_decode(b'\x03abcd', max_len=4) == b'abcd'


# ---------------------------------------------------------------------------
# R57-2：内置 Perl 失败回退与三级探测
# ---------------------------------------------------------------------------

@pytest.mark.skipif(os.name == 'nt', reason='依赖 POSIX shebang 脚本')
def test_check_exiftool_falls_back_to_direct_script_when_bundled_perl_fails(
        tmp_path, monkeypatch):
    import utils.exif_utils as eu
    monkeypatch.setattr(eu.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(eu, '_bundled_perl_state', {})
    tool = tmp_path / 'exiftool'
    tool.write_text('#!/bin/sh\necho 13.33\n', encoding='utf-8')
    tool.chmod(0o755)
    perl = tmp_path / 'perl' / 'bin' / 'perl'
    perl.parent.mkdir(parents=True)
    perl.write_text('#!/bin/sh\nexit 1\n', encoding='utf-8')
    perl.chmod(0o755)
    monkeypatch.setattr(eu, 'get_exiftool_path', lambda: str(tool))
    warnings = []
    monkeypatch.setattr(eu, 'log_warning', lambda *a, **k: warnings.append(a))

    ok, path = eu.check_exiftool()
    assert ok is True and path == str(tool)
    assert warnings and '内置 Perl' in str(warnings[0][0])
    # 失败状态已缓存：后续 exiftool_command 不再带内置 perl 前缀
    assert eu.get_bundled_perl(str(tool)) is None
    assert eu.exiftool_command(str(tool), ['-ver']) == [str(tool), '-ver']


def test_check_exiftool_tries_three_levels_in_order(tmp_path, monkeypatch):
    import utils.exif_utils as eu
    monkeypatch.setattr(eu.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(eu, '_bundled_perl_state', {})
    tool = tmp_path / 'exiftool'
    tool.write_text('#!/usr/bin/env perl\n', encoding='utf-8')
    tool.chmod(0o755)
    perl = tmp_path / 'perl' / 'bin' / 'perl'
    perl.parent.mkdir(parents=True)
    perl.write_text('#!/bin/sh\n', encoding='utf-8')
    perl.chmod(0o755)
    monkeypatch.setattr(eu, 'get_exiftool_path', lambda: str(tool))
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd == ['exiftool', '-ver']:
            return types.SimpleNamespace(returncode=0, stdout='13.33', stderr='')
        return types.SimpleNamespace(returncode=1, stdout='', stderr='boom')

    monkeypatch.setattr(eu.subprocess, 'run', fake_run)
    monkeypatch.setattr(eu, 'log_warning', lambda *a, **k: None)
    assert eu.check_exiftool() == (True, 'exiftool')
    assert calls == [
        [str(perl), str(tool), '-ver'],
        [str(tool), '-ver'],
        ['exiftool', '-ver'],
    ]
    assert eu.exiftool_command(str(tool), ['-ver']) == [str(tool), '-ver']


def test_check_exiftool_missing_path_tool_does_not_log_exception(monkeypatch):
    import utils.exif_utils as eu
    monkeypatch.setattr(eu, 'get_exiftool_path', lambda: None)
    exc_calls = []
    monkeypatch.setattr(eu, 'log_exc', lambda *a, **k: exc_calls.append(a))

    def fail(cmd, **kwargs):
        raise FileNotFoundError(2, 'No such file', cmd[0])

    monkeypatch.setattr(eu.subprocess, 'run', fail)
    assert eu.check_exiftool() == (False, None)
    assert exc_calls == []


# ---------------------------------------------------------------------------
# R57-3：幻灯片解码看门狗与单飞合并
# ---------------------------------------------------------------------------

class _Var:
    def __init__(self, value=''):
        self.value = value

    def set(self, v):
        self.value = v

    def get(self):
        return self.value


class _FakeLabel:
    def __init__(self):
        self.configures = []

    def configure(self, **kw):
        self.configures.append(kw)


class _FakeWindow:
    def __init__(self):
        self.jobs = {}
        self.next_id = 0
        self.cancelled = []

    def after(self, ms, fn=None):
        self.next_id += 1
        self.jobs[self.next_id] = (ms, fn)
        return self.next_id

    def after_cancel(self, job):
        self.cancelled.append(job)
        self.jobs.pop(job, None)

    def title(self, *a):
        pass


def _make_slideshow(paths):
    import ui.slideshow as sw
    sl = sw.SlideshowWindow.__new__(sw.SlideshowWindow)
    sl.paths = list(paths)
    sl.total = len(paths)
    sl.index = 0
    sl.parent = None
    sl.app = None
    sl.playing = True
    sl._closed = False
    sl._job = None
    sl._resize_job = None
    sl._load_token = 0
    sl._loaded_size = None
    sl._photo = None
    sl._base_title = ''
    sl._load_queue = queue.Queue()
    sl._active_token = None
    sl._active_started = None
    sl._pending_index = None
    sl.window = _FakeWindow()
    sl.display = _FakeLabel()
    sl._header_var = _Var()
    sl._hint_var = _Var()
    sl._update_hint = lambda: None
    sl._display_size = lambda: (800, 600)
    return sl


def test_load_watchdog_skips_stuck_decode_and_ignores_late_result(
        tmp_path, monkeypatch):
    import ui.slideshow as sw
    p0 = str(tmp_path / 'a.png')
    Image.new('RGB', (8, 8), (1, 2, 3)).save(p0)
    sl = _make_slideshow([p0, str(tmp_path / 'b.png')])
    started = []

    class _DeferredThread:
        def __init__(self, target=None, args=(), kwargs=None, daemon=None):
            self.target, self.args = target, args

        def start(self):
            started.append(self.args)

    monkeypatch.setattr(sw.threading, 'Thread', _DeferredThread)
    monkeypatch.setattr(sw, 'log_warning', lambda *a, **k: None)
    sl._show_index(0)
    token = sl._load_token
    assert len(started) == 1 and started[0][0] == token
    # 模拟解码已超过看门狗时限
    sl._active_started = time.monotonic() - sw.LOAD_TIMEOUT_MS / 1000.0 - 1
    sl._poll_loaded()
    msg = sw._("无法在程序内显示该文件，请按回车使用系统默认程序打开")
    assert sl.display.configures[-1].get('text') == msg
    assert sl._job in sl.window.jobs
    ms, fn = sl.window.jobs[sl._job]
    assert ms == sw.UNAVAILABLE_ADVANCE_MS and fn == sl._advance
    # 迟到结果 token 已失效，不得覆盖超时提示
    sl._load_queue.put((token, p0, Image.new('RGB', (8, 8)), None))
    sl._poll_loaded()
    assert sl._photo is None
    assert sl.display.configures[-1].get('text') == msg


def test_rapid_step_coalesces_to_single_inflight_decode(tmp_path, monkeypatch):
    import ui.slideshow as sw
    paths = []
    for name in ('a.png', 'b.png', 'c.png'):
        p = str(tmp_path / name)
        Image.new('RGB', (8, 8), (1, 2, 3)).save(p)
        paths.append(p)
    sl = _make_slideshow(paths)
    started = []

    class _DeferredThread:
        def __init__(self, target=None, args=(), kwargs=None, daemon=None):
            self.target, self.args = target, args

        def start(self):
            started.append(self.args)

    monkeypatch.setattr(sw.threading, 'Thread', _DeferredThread)
    sl._show_index(0)
    assert len(started) == 1
    first_token = started[0][0]
    sl.step(1)
    sl.step(1)
    # 连续切图不新起线程，只记录最新待加载索引
    assert len(started) == 1
    assert sl.index == 2
    assert sl._header_var.value == '3 / 3  c.png'
    # 旧任务结果到达（token 已过期）→ 丢弃并启动最新待加载项
    sl._load_queue.put((first_token, paths[0], Image.new('RGB', (8, 8)), None))
    sl._poll_loaded()
    assert sl._photo is None
    assert len(started) == 2
    assert started[1][0] == sl._load_token
    assert started[1][1] == paths[2]
    assert sl._pending_index is None


# ---------------------------------------------------------------------------
# R57-4 / R57-5 / R57-6：打包脚本、平台声明与文档一致性
# ---------------------------------------------------------------------------

def _read(rel):
    with open(os.path.join(ROOT, rel), encoding='utf-8') as f:
        return f.read()


def test_build_macos_pkg_validates_version_signature_and_arch():
    text = _read('scripts/build_macos_pkg.sh')
    assert 'PlistBuddy' in text and 'CFBundleShortVersionString' in text
    assert 'PLIST_VERSION' in text and 'VERSION' in text
    assert 'codesign --verify --deep --strict' in text
    assert 'lipo -archs' in text
    assert 'hostArchitectures="${HOST_ARCHS}"' in text
    assert 'hostArchitectures="arm64"' not in text
    # 欢迎页不再写死内置组件版本
    assert 'ExifTool 13.33' not in text
    assert '内置 Perl 5.44.0' not in text
    assert 'EXIFTOOL_VER' in text and 'PERL_VER' in text


def test_build_bundled_perl_checksum_and_atomic_replace():
    text = _read('scripts/build_bundled_perl.sh')
    assert '仅支持 macOS' in text
    assert 'PERL_SHA256' in text and 'shasum -a 256' in text
    assert 'DEST_NEW' in text and 'DEST_OLD' in text
    assert 'mv "$DEST_NEW" "$DEST"' in text
    assert 'use Encode' in text
    # 旧实现：先 rm -rf 旧目录再逐项 cp（中断会留下不完整目录）
    assert 'rm -rf "$DEST"\n' not in text


@pytest.mark.skipif(os.name == 'nt',
                    reason='Windows 上 PATH 中的 bash 常为 WSL 存根，无法用于 bash -n 校验')
def test_shell_scripts_pass_bash_syntax_check(tmp_path):
    # 先按 LF 规范化再校验：Windows 检出若把 .sh 转成 CRLF（autocrlf），
    # bash -n 会因行尾 \r 误报语法错误，与脚本本身无关（仓库另配
    # .gitattributes 保证 *.sh 始终以 LF 检出）。
    for rel in ('scripts/build_macos_pkg.sh', 'scripts/build_bundled_perl.sh'):
        text = _read(rel).replace('\r\n', '\n')
        probe = tmp_path / os.path.basename(rel)
        with open(probe, 'w', encoding='utf-8', newline='\n') as fh:
            fh.write(text)
        r = subprocess.run(
            ['bash', '-n', str(probe)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            stdin=subprocess.DEVNULL)
        assert r.returncode == 0, f'{rel}: {r.stderr}'


def test_shell_scripts_brace_vars_before_non_ascii():
    """macOS bash 3.2 会把紧邻变量的非 ASCII 字节并入变量名，必须写 ${VAR}"""
    import re
    pat = re.compile(r'\$[A-Za-z_][A-Za-z0-9_]*[^\x00-\x7f]')
    for rel in ('scripts/build_macos_pkg.sh', 'scripts/build_bundled_perl.sh'):
        bad = pat.findall(_read(rel))
        assert bad == [], (rel, bad)


def test_spec_min_system_version_and_readme_platform_split():
    spec = _read('ImageGeoTagger.spec')
    # R58-3 起动态决定：有内置 Perl 默认 11.0、否则 10.15，可用环境变量覆盖
    assert "'LSMinimumSystemVersion': _ls_min_system" in spec
    assert "'11.0' if _has_bundled_perl else '10.15'" in spec
    assert 'IGT_LS_MINIMUM_SYSTEM_VERSION' in spec
    readme = _read('README.md')
    assert '源码运行' in readme and 'macOS 10.15+' in readme
    assert '官方发布产物' in readme and 'macOS 11' in readme
    assert 'macOS 11 及以上' in readme


def test_decode_openexr_docstring_matches_rle_support():
    doc = idc.decode_openexr.__doc__ or ''
    assert 'RLE(1)' in doc
    assert 'RLE / PIZ' not in doc and '不做支持' in doc
    assert 'PIZ' in doc


def test_readme_project_structure_and_packaging_docs_updated():
    readme = _read('README.md')
    for name in ('scripts/', 'build_macos_pkg.sh', 'build_bundled_perl.sh',
                 'image_decoders.py', 'tk_safe.py', 'native_dialog.py',
                 'cleanup_utils.py', 'app_paths.py', 'coord_utils.py',
                 'datetime_utils.py', 'io_pool.py', 'logging_utils.py'):
        assert name in readme, name
    # 「打包为独立可执行文件」章节提及 .pkg 构建脚本与 arm64/macOS 11 说明
    pack = readme.split('## 打包为独立可执行文件', 1)[1]
    pack = pack.split('## 多语言支持', 1)[0]
    assert 'scripts/build_macos_pkg.sh' in pack
    assert 'macOS 11' in pack or '11.0' in pack
    assert '仅支持 macOS' in pack
