"""第五十八轮审核修复回归测试（2027-01-01）

覆盖：
  - R58-1 解码器样本预算（TIFF spp 计入）与压缩格式分配前校验：
          Deflate TIFF / ZIPS EXR / HDR 畸形输入在分配整幅缓冲前拒绝，
          子进程峰值 RSS 保持基线；合法 EXR ZIP 与 TIFF LinearRaw 仍可解码
  - R58-2 内置 Perl 瞬时失败（超时）进入冷却而非永久禁用，冷却到期后
          check_exiftool / get_exiftool_cached 可恢复使用内置 Perl
  - R58-3 spec 最低系统动态决定（内置 Perl 11.0 / 否则 10.15 / 环境变量覆盖）；
          build_macos_pkg.sh 从 Info.plist 读最低系统、拒绝 exiftool 新于 .app；
          build_bundled_perl.sh 清理时恢复被中断的旧目录
  - R58-4 幻灯片解码总预算与看门狗阈值关系、阶段超时按剩余预算收缩、
          超时放弃的 token 记录并在迟到结果到达时清理
"""

import json
import os
import queue
import struct
import subprocess
import sys
import textwrap
import time
import types
import zlib

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    with open(os.path.join(ROOT, rel), encoding='utf-8') as f:
        return f.read()


# ---------------------------------------------------------------------------
# R58-1：解码器样本预算与压缩格式分配前校验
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


def _linearraw_tags(w, h, spp=3, bits=8, compression=1, extra=None):
    tags = {
        254: (4, [0]), 256: (4, [w]), 257: (4, [h]), 258: (3, [bits]),
        259: (3, [compression]), 262: (3, [34892]), 274: (3, [1]),
        277: (3, [spp]), 278: (4, [h]), 284: (3, [1]), 339: (3, [1]),
    }
    if extra:
        tags.update(extra)
    return tags


_PROBE_SCRIPT = textwrap.dedent("""
    import struct, sys, zlib
    sys.path.insert(0, __ROOT__)
    from utils import image_decoders as idc

    def rss_mb():
        # Windows 无 resource 模块：用 psapi.GetProcessMemoryInfo 取峰值工作集
        # （字节）。POSIX 继续用 ru_maxrss（Darwin 字节 / 其余平台 KB）。
        if sys.platform == 'win32':
            import ctypes
            from ctypes import wintypes

            class _PMC(ctypes.Structure):
                _fields_ = [
                    ('cb', wintypes.DWORD),
                    ('PageFaultCount', wintypes.DWORD),
                    ('PeakWorkingSetSize', ctypes.c_size_t),
                    ('WorkingSetSize', ctypes.c_size_t),
                    ('QuotaPeakPagedPoolUsage', ctypes.c_size_t),
                    ('QuotaPagedPoolUsage', ctypes.c_size_t),
                    ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t),
                    ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
                    ('PagefileUsage', ctypes.c_size_t),
                    ('PeakPagefileUsage', ctypes.c_size_t),
                ]

            k32 = ctypes.windll.kernel32
            psapi = ctypes.windll.psapi
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            psapi.GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE, ctypes.POINTER(_PMC), wintypes.DWORD]
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            pmc = _PMC()
            pmc.cb = ctypes.sizeof(_PMC)
            if psapi.GetProcessMemoryInfo(
                    k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
                return pmc.PeakWorkingSetSize / (1024.0 * 1024.0)
            return -1.0
        import resource
        v = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return v / (1024 * 1024) if sys.platform == 'darwin' else v / 1024.0

    def build_tiff(tags):
        items = sorted(tags.items())
        n = len(items)
        base = 8 + 2 + n * 12 + 4
        data = bytearray()
        ent = []
        for tag, (typ, vals) in items:
            if typ in (1, 7):
                raw = bytes(vals)
            elif typ == 3:
                raw = struct.pack('<' + 'H' * len(vals), *vals)
            elif typ == 4:
                raw = struct.pack('<' + 'I' * len(vals), *vals)
            else:
                raise ValueError(typ)
            if len(raw) <= 4:
                ent.append((tag, typ, len(vals), raw.ljust(4, b'\\0')))
            else:
                off = base + len(data)
                data += raw
                ent.append((tag, typ, len(vals), struct.pack('<I', off)))
        out = bytearray(b'II*\\0' + struct.pack('<I', 8) + struct.pack('<H', n))
        for tag, typ, cnt, val in ent:
            out += struct.pack('<HHI', tag, typ, cnt) + val
        return bytes(out + struct.pack('<I', 0) + data)

    def build_tiff_with_strips(tags, strips):
        tags = dict(tags)
        blob = b''
        for _ in range(6):
            head = build_tiff(tags)
            offsets, counts = [], []
            blob = bytearray(head)
            for s in strips:
                offsets.append(len(blob))
                counts.append(len(s))
                blob += s
            nt = dict(tags)
            nt[273] = (4, offsets)
            nt[279] = (4, counts)
            if nt == tags:
                break
            tags = nt
        return bytes(blob)

    case = sys.argv[1]
    try:
        if case == 'tiff_spp1_deflate':
            tags = {254: (4, [0]), 256: (4, [10000]), 257: (4, [10000]),
                    258: (3, [16]), 259: (3, [8]), 262: (3, [34892]),
                    274: (3, [1]), 277: (3, [1]), 278: (4, [10000]),
                    284: (3, [1]), 339: (3, [1])}
            data = build_tiff_with_strips(tags, [b'\\x78\\x9c\\xff\\xff\\xff\\xff'])
            idc.decode_tiff_raw(data)
        elif case == 'exr_zips_invalid':
            def cstr(x):
                return x.encode() + b'\\0'
            def attr(n, t, p):
                return cstr(n) + cstr(t) + struct.pack('<i', len(p)) + p
            w = h = 10000
            chlist = b''.join(cstr(n) + struct.pack('<iB3xii', 1, 0, 1, 1)
                              for n in ('B', 'G', 'R')) + b'\\0'
            header = (struct.pack('<II', 0x01312f76, 2)
                      + attr('channels', 'chlist', chlist)
                      + attr('compression', 'compression', bytes([2]))
                      + attr('dataWindow', 'box2i',
                             struct.pack('<iiii', 0, 0, w - 1, h - 1))
                      + b'\\0')
            off0 = len(header) + h * 8
            table = b''.join(struct.pack('<Q', off0 + i * 9) for i in range(h))
            chunks = b''.join(struct.pack('<ii', i, 1) + b'\\0' for i in range(h))
            idc.decode_openexr(header + table + chunks)
        elif case == 'hdr_sparse':
            w = h = 10000
            header = (b'#?RADIANCE\\nFORMAT=32-bit_rle_rgbe\\n\\n'
                      + ('-Y %d +X %d\\n' % (h, w)).encode())
            minrow = 4 + 8 * ((w + 127) // 128)
            idc.decode_radiance_hdr(header + b'\\0' * (h * minrow))
        elif case == 'baseline':
            # 只导入被测模块、不做任何解码：用于取当前平台/依赖版本的 RSS 基线
            pass
        print('RESULT decoded')
    except Exception as e:
        msg = str(e)[:80].encode('ascii', 'backslashreplace').decode('ascii')
        print('RESULT', type(e).__name__, msg)
    print('RSS', round(rss_mb(), 1))
""")


def _run_probe(case):
    script = _PROBE_SCRIPT.replace('__ROOT__', repr(ROOT))
    r = subprocess.run([sys.executable, '-c', script, case],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       text=True, timeout=60, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stderr
    lines = dict(line.split(' ', 1) for line in r.stdout.strip().splitlines())
    return lines


@pytest.mark.parametrize('case,expect_kw', [
    ('tiff_spp1_deflate', 'Deflate'),
    ('exr_zips_invalid', 'EXR'),
    ('hdr_sparse', 'ValueError'),
])
def test_malformed_compressed_inputs_rejected_before_large_allocation(
        case, expect_kw):
    out = _run_probe(case)
    assert out['RESULT'].startswith('ValueError'), out
    assert expect_kw in out['RESULT'], out
    rss = float(out['RSS'])
    baseline = float(_run_probe('baseline')['RSS'])
    # 修复前：TIFF 221~603MB、EXR 317MB、HDR 329MB（相对基线增长数百 MB）；
    # 修复后不再分配整块像素缓冲，仅剩 Python 与依赖导入基线。不同平台/依赖版本
    # 的绝对基线差异较大（Linux glibc + Pillow 可达 180MB+），故断言相对基线的增量。
    assert rss - baseline < 100.0, (case, rss, baseline)


def test_tiff_pixel_budget_counts_samples_per_pixel():
    from utils import image_decoders as idc
    # 36M 像素 × spp=3 = 108M 样本 > 1e8 上限：必须按样本数拒绝
    tags = _linearraw_tags(6000, 6000, spp=3, bits=16, compression=1)
    data = _build_tiff_with_strips(tags, [bytes(64)])
    with pytest.raises(ValueError) as ei:
        idc.decode_tiff_raw(data)
    assert '尺寸过大' in str(ei.value) and '样本' in str(ei.value)
    # 同像素数 spp=1 不受限（未超上限时走后续数据不足校验）
    tags1 = _linearraw_tags(6000, 6000, spp=1, bits=16, compression=1)
    data1 = _build_tiff_with_strips(tags1, [bytes(64)])
    with pytest.raises(ValueError) as ei1:
        idc.decode_tiff_raw(data1)
    assert '未压缩像素数据不足' in str(ei1.value) or '越界' in str(ei1.value)


def test_tiff_valid_linearraw_spp3_still_decodes():
    from utils import image_decoders as idc
    w, h = 4, 2
    pixels = bytes([10, 20, 30, 40, 50, 60, 70, 80,
                    90, 100, 110, 120, 130, 140, 150, 160,
                    170, 180, 190, 200, 210, 220, 230, 240])
    tags = _linearraw_tags(w, h, spp=3, bits=8, compression=1)
    img = idc.decode_tiff_raw(_build_tiff_with_strips(tags, [pixels]))
    assert img.size == (w, h) and img.mode == 'RGB'


def test_exr_valid_zips_still_decodes():
    from utils import image_decoders as idc

    def cstr(s):
        return s.encode('ascii') + b'\0'

    def attr(n, t, p):
        return cstr(n) + cstr(t) + struct.pack('<i', len(p)) + p

    chlist = b''.join(cstr(n) + struct.pack('<iB3xii', 1, 0, 1, 1)
                      for n in ('B', 'G', 'R')) + b'\0'
    header = (struct.pack('<II', 0x01312f76, 2)
              + attr('channels', 'chlist', chlist)
              + attr('compression', 'compression', bytes([2]))
              + attr('dataWindow', 'box2i', struct.pack('<iiii', 0, 0, 0, 0))
              + b'\0')
    expected = 1 * (1 * 2 * 3)  # 1 行 3 通道 HALF
    payload = zlib.compress(bytes(expected))
    off = len(header) + 8
    data = (header + struct.pack('<Q', off)
            + struct.pack('<ii', 0, len(payload)) + payload)
    img = idc.decode_openexr(data)
    assert img.size == (1, 1)


# ---------------------------------------------------------------------------
# R58-2：内置 Perl 瞬时失败冷却与恢复
# ---------------------------------------------------------------------------

def _setup_perl_env(tmp_path, monkeypatch):
    import utils.exif_utils as eu
    monkeypatch.setattr(eu.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(eu, '_bundled_perl_state', {})
    monkeypatch.setattr(eu, '_bundled_perl_retry_at', {})
    tool = tmp_path / 'exiftool'
    tool.write_text('#!/nonexistent/perl\n', encoding='utf-8')
    tool.chmod(0o755)
    perl = tmp_path / 'perl' / 'bin' / 'perl'
    perl.parent.mkdir(parents=True)
    perl.write_text('#!/bin/sh\nexit 0\n', encoding='utf-8')
    perl.chmod(0o755)
    monkeypatch.setattr(eu, 'get_exiftool_path', lambda: str(tool))
    return eu, tool, perl


def test_bundled_perl_transient_timeout_recovers_after_cooldown(
        tmp_path, monkeypatch):
    eu, tool, perl = _setup_perl_env(tmp_path, monkeypatch)
    warnings = []
    monkeypatch.setattr(eu, 'log_warning',
                        lambda *a, **k: warnings.append(a[0] if a else ''))
    state = {'perl_ok': False}
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd and cmd[0] == str(perl):
            if not state['perl_ok']:
                raise subprocess.TimeoutExpired(cmd, 5)
            return types.SimpleNamespace(returncode=0, stdout='13.33', stderr='')
        raise FileNotFoundError(2, 'No such file', cmd[0])

    monkeypatch.setattr(eu.subprocess, 'run', fake_run)
    clock = {'t': 1000.0}
    monkeypatch.setattr(eu.time, 'monotonic', lambda: clock['t'])

    # 第一次：perl 超时 → 瞬时失败进入冷却，回退直跑/PATH 均失败
    assert eu.check_exiftool() == (False, None)
    assert eu._bundled_perl_state.get(str(perl)) is not False
    assert str(perl) in eu._bundled_perl_retry_at
    assert any('暂时无法运行' in str(w) for w in warnings)
    # 冷却期内 exiftool_command 回退为直接运行 exiftool
    assert eu.exiftool_command(str(tool), ['-ver']) == [str(tool), '-ver']
    # 冷却期内不重试第一级
    n_calls = len(calls)
    assert eu.check_exiftool() == (False, None)
    assert calls[n_calls:].count([str(perl), str(tool), '-ver']) == 0

    # 冷却到期且 perl 恢复：重新探测第一级成功并恢复内置 perl 前缀
    state['perl_ok'] = True
    clock['t'] += eu._BUNDLED_PERL_RETRY_SECONDS + 1
    assert eu.check_exiftool() == (True, str(tool))
    assert eu._bundled_perl_state.get(str(perl)) is True
    assert str(perl) not in eu._bundled_perl_retry_at
    assert eu.exiftool_command(str(tool), ['-ver']) == [
        str(perl), str(tool), '-ver']


def test_get_exiftool_cached_retries_after_transient_cooldown(
        tmp_path, monkeypatch):
    eu, tool, perl = _setup_perl_env(tmp_path, monkeypatch)
    monkeypatch.setattr(eu, 'log_warning', lambda *a, **k: None)
    monkeypatch.setattr(eu, '_exiftool_cache',
                        {'available': None, 'path': None})
    state = {'perl_ok': False}

    def fake_run(cmd, **kwargs):
        if cmd and cmd[0] == str(perl):
            if not state['perl_ok']:
                raise subprocess.TimeoutExpired(cmd, 5)
            return types.SimpleNamespace(returncode=0, stdout='13.33', stderr='')
        raise FileNotFoundError(2, 'No such file', cmd[0])

    monkeypatch.setattr(eu.subprocess, 'run', fake_run)
    clock = {'t': 2000.0}
    monkeypatch.setattr(eu.time, 'monotonic', lambda: clock['t'])

    assert eu.get_exiftool_cached() == (False, None)
    # 冷却期内保持缓存不再反复探测
    assert eu.get_exiftool_cached() == (False, None)
    # 冷却到期后 get_exiftool_cached 允许重试，perl 恢复即可用
    state['perl_ok'] = True
    clock['t'] += eu._BUNDLED_PERL_RETRY_SECONDS + 1
    assert eu.get_exiftool_cached() == (True, str(tool))


def test_bundled_perl_deterministic_failure_stays_disabled(
        tmp_path, monkeypatch):
    eu, tool, perl = _setup_perl_env(tmp_path, monkeypatch)
    monkeypatch.setattr(eu, 'log_warning', lambda *a, **k: None)
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd and cmd[0] == str(perl):
            return types.SimpleNamespace(returncode=1, stdout='', stderr='boom')
        return types.SimpleNamespace(returncode=0, stdout='13.33', stderr='')

    monkeypatch.setattr(eu.subprocess, 'run', fake_run)
    assert eu.check_exiftool() == (True, str(tool))
    assert eu._bundled_perl_state.get(str(perl)) is False
    assert str(perl) not in eu._bundled_perl_retry_at
    # 确定性失败不再重试第一级
    n_calls = len(calls)
    eu.check_exiftool()
    assert calls[n_calls:].count([str(perl), str(tool), '-ver']) == 0


# ---------------------------------------------------------------------------
# R58-3：最低系统动态决定与打包脚本校验
# ---------------------------------------------------------------------------

def test_spec_ls_minimum_system_version_dynamic():
    spec = _read('ImageGeoTagger.spec')
    assert 'IGT_LS_MINIMUM_SYSTEM_VERSION' in spec
    assert "_has_bundled_perl = os.path.isfile(" in spec
    assert "'11.0' if _has_bundled_perl else '10.15'" in spec
    assert "'LSMinimumSystemVersion': _ls_min_system" in spec


def test_build_macos_pkg_reads_min_os_and_rejects_stale_exiftool():
    text = _read('scripts/build_macos_pkg.sh')
    assert 'Print :LSMinimumSystemVersion' in text
    assert 'MIN_OS' in text
    assert 'macOS ${MIN_OS} 及以上' in text
    assert 'macOS 11 及以上' not in text
    assert '-nt "$APP_BIN"' in text and 'APP_BIN' in text
    assert 'exiftool/exiftool' in text and 'exiftool/perl/bin/perl' in text


def test_build_bundled_perl_cleanup_restores_interrupted_swap():
    text = _read('scripts/build_bundled_perl.sh')
    assert 'if [ ! -d "$DEST" ] && [ -d "$DEST_OLD" ]' in text
    assert 'mv "$DEST_OLD" "$DEST"' in text


def test_readme_documents_min_system_override_and_pkg_checks():
    readme = _read('README.md')
    assert 'IGT_LS_MINIMUM_SYSTEM_VERSION' in readme
    assert 'LSMinimumSystemVersion' in readme
    assert 'exiftool/' in readme and '之后又被更新' in readme


# ---------------------------------------------------------------------------
# R58-4：幻灯片解码总预算、阶段超时收缩与超时 token 清理
# ---------------------------------------------------------------------------

def test_decode_budget_covers_fallback_stage_timeouts():
    import ui.slideshow as sw
    stage_sum = (sw._EXTERNAL_DECODE_TIMEOUT * 3
                 + sw._EXIFTOOL_PREVIEW_TIMEOUT * 2)
    assert sw.DECODE_TOTAL_BUDGET_S >= stage_sum
    assert sw.LOAD_TIMEOUT_MS / 1000.0 > sw.DECODE_TOTAL_BUDGET_S


def test_stage_timeout_shrinks_to_remaining_budget():
    import ui.slideshow as sw
    old = sw._set_decode_budget(5.0)
    try:
        assert 0 < sw._stage_timeout(30.0) <= 5.0
        sw._DECODE_DEADLINE.at = time.monotonic() - 1.0
        with pytest.raises(TimeoutError):
            sw._stage_timeout(30.0)
        with pytest.raises(TimeoutError):
            sw._ensure_time_budget()
    finally:
        sw._restore_decode_budget(old)
    assert sw._stage_timeout(30.0) == 30.0


def test_load_slideshow_image_restores_budget_on_exhausted_deadline(tmp_path):
    import ui.slideshow as sw
    bad = tmp_path / 'broken.png'
    bad.write_bytes(b'not an image' * 4)
    prev = getattr(sw._DECODE_DEADLINE, 'at', None)
    with pytest.raises(Exception):
        sw.load_slideshow_image(str(bad), 64, 64, budget_s=0.0001)
    # 调用结束后线程预算恢复原值（不泄漏到后续调用）
    assert getattr(sw._DECODE_DEADLINE, 'at', None) == prev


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

    def after(self, ms, fn=None):
        self.next_id += 1
        self.jobs[self.next_id] = (ms, fn)
        return self.next_id

    def after_cancel(self, job):
        self.jobs.pop(job, None)

    def title(self, *a):
        pass


def test_timeout_marks_token_abandoned_and_late_result_clears_it(
        tmp_path, monkeypatch):
    import ui.slideshow as sw
    from PIL import Image
    p0 = str(tmp_path / 'a.png')
    p1 = str(tmp_path / 'b.png')
    Image.new('RGB', (8, 8), (1, 2, 3)).save(p0)
    Image.new('RGB', (8, 8), (4, 5, 6)).save(p1)
    sl = sw.SlideshowWindow.__new__(sw.SlideshowWindow)
    sl.paths = [p0, p1]
    sl.total = 2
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
    sl._abandoned_tokens = set()
    sl.window = _FakeWindow()
    sl.display = _FakeLabel()
    sl._header_var = _Var()
    sl._hint_var = _Var()
    sl._update_hint = lambda: None
    sl._display_size = lambda: (800, 600)
    started = []

    class _DeferredThread:
        def __init__(self, target=None, args=(), kwargs=None, daemon=None):
            self.target, self.args = target, args

        def start(self):
            started.append(self.args)

    monkeypatch.setattr(sw.threading, 'Thread', _DeferredThread)
    monkeypatch.setattr(sw, 'log_warning', lambda *a, **k: None)
    monkeypatch.setattr(sw, 'load_slideshow_image',
                        lambda path, w, h, budget_s=None: Image.new('RGB', (8, 8)))
    sl._show_index(0)
    old_token = sl._load_token
    assert len(started) == 1
    # 模拟解码超过看门狗时限
    sl._active_started = time.monotonic() - sw.LOAD_TIMEOUT_MS / 1000.0 - 1
    sl._poll_loaded()
    assert old_token in sl._abandoned_tokens
    msg = sw._("无法在程序内显示该文件，请按回车使用系统默认程序打开")
    assert sl.display.configures[-1].get('text') == msg
    # 迟到结果被静默丢弃并移出 abandoned，不得覆盖超时提示
    sl._load_queue.put((old_token, p0, Image.new('RGB', (8, 8)), None))
    sl._poll_loaded()
    assert sl._photo is None
    assert old_token not in sl._abandoned_tokens
    assert sl.display.configures[-1].get('text') == msg
