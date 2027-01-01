"""按顺序播放窗口

从右键菜单选中的文件开始，按列表顺序依次播放后续媒体文件：
  - 图像文件：多级解码后大图等比缩小到窗口内、小于窗口的文件按实际尺寸居中
    显示（只缩小不放大），到达设定间隔后自动切换到
    下一个文件；最后一个文件播完即停在最后一张（不循环）。正常显示过程中切换
    下一张时保留当前图像，待新图解码完成后直接刷新替换，不闪现「正在加载...」：
      1. Pillow 直接解码（JPEG/PNG/TIFF/BMP/GIF/WebP/TGA 等，自动按 EXIF 方向摆正）；
      2. 自研纯 Python 解码器（不依赖任何第三方程序）：Radiance HDR (.hdr)、
         OpenEXR (.exr，NONE/ZIPS/ZIP/RLE)、TIFF 容器 RAW（DNG/CR2/未压缩
         NEF、ARW 等，CFA Bayer 去马赛克 / LinearRaw，无压缩 / Lossless JPEG /
         Deflate / PackBits），没有内嵌预览图也能真正解码；
      3. macOS 系统 sips（HEIC/HEIF/AVIF/RAW 等，完整分辨率、速度快）；
      4. RAW/HEIC 等格式：提取内嵌 JPEG 预览图（ExifTool，随程序分发）；
      5. 可选 ImageMagick（magick/convert，若系统已安装）兜底；
      6. 可选 ffmpeg（若系统已安装）兜底；
  - 视频/音频等无法在程序内解码的文件：显示提示，1 秒后自动切到下一项
    （按回车可用系统默认程序打开当前文件）；
  - 键盘操作：←/→ 切换上/下一个，空格 暂停/继续（播完后再按从头重播），
    回车 用系统默认程序打开当前文件，+/- 增加/减少当前显示时间，Esc 退出。

图像解码放在后台线程执行，避免大图/RAW 文件阻塞主界面；
解码结果经队列回到主线程后再创建 PhotoImage（Tk 图像对象只能在主线程创建）。
每张图像真正显示完成后才开始计算显示时间，同时在后台预读取下一张要显示的
图像（单飞：同一时刻只运行一个后台解码任务；当前解码/预读取完成后再启动
下一项，快速切图时只保留最新待加载项），这样计时结束时下一张通常已解码好，
可以立即切换。超过 LOAD_TIMEOUT_MS 仍未返回则放弃该任务并按不可显示继续播放。
"""

import io
import os
import platform
import queue
import shutil
import subprocess
import tempfile
import threading
import time
import tkinter as tk
import weakref

from PIL import Image, ImageOps, ImageTk

from config import (
    AUDIO_EXTENSIONS, VIDEO_EXTENSIONS, RAW_EXTENSIONS,
    PIL_UNSUPPORTED_EXTENSIONS,
)
from ui import custom_msgbox as messagebox
from utils.exif_utils import (
    get_exiftool_cached, exiftool_command, _exiftool_path_arg,
)
from utils.i18n import _
from utils.image_decoders import (
    decode_openexr, decode_radiance_hdr, decode_tiff_raw,
)
from utils.logging_utils import log_exc, log_warning
from utils.platform_utils import get_startupinfo, open_file_with_system

# 每张图像的默认自动切换间隔（毫秒）
SLIDESHOW_INTERVAL_MS = 3000
# 已打开的播放窗口（弱引用）：语言切换时重译标题与快捷键提示
_OPEN_SLIDESHOW_WINDOWS = weakref.WeakSet()


def retranslate_open_slideshow_windows():
    """语言切换时重译所有已打开的按顺序播放窗口（已关闭窗口跳过）"""
    for win in list(_OPEN_SLIDESHOW_WINDOWS):
        try:
            win.retranslate()
        except Exception:
            log_exc()
# 按 + / - 键每次调整显示时间的步长（毫秒）与允许范围
SLIDESHOW_INTERVAL_STEP_MS = 500
SLIDESHOW_INTERVAL_MIN_MS = 500
SLIDESHOW_INTERVAL_MAX_MS = 60000
# 无法在程序内显示的文件（视频/音频/解码失败）快速跳过间隔（毫秒）
UNAVAILABLE_ADVANCE_MS = 1000
# 窗口拖动/缩放后的重新加载防抖间隔（毫秒）
_RESIZE_DEBOUNCE_MS = 250
# 主线程轮询后台解码结果的间隔（毫秒）
_POLL_MS = 60
# 单张图像后台解码的总时间预算（秒）：回退链各阶段（sips/ExifTool 预览/
# ImageMagick/ffmpeg）共享此截止时间，阶段内的子进程超时按剩余预算收缩，
# 避免总耗时无界叠加。预算略高于各阶段超时之和（30+2*20+30+30=130s）并
# 为内置解码/Pillow 留出余量。
DECODE_TOTAL_BUDGET_S = 150.0
# 单张图像后台解码的最长等待时间（毫秒）：必须大于 DECODE_TOTAL_BUDGET_S，
# 只在整条回退链超预算（如无超时参数的纯 Python/C 解码卡死）时兜底跳过，
# 避免慢但最终可由后续引擎成功显示的 RAW 被提前判为不可显示。
LOAD_TIMEOUT_MS = 180000
# 底部提示浮层自动隐藏延时（毫秒）：启动或鼠标移动/按键后短暂显示再隐藏
HINT_VISIBLE_MS = 3000

# 可尝试「提取内嵌预览图」的扩展名（Pillow 无法直接解码的 RAW/新格式）
_RAW_PREVIEW_EXTENSIONS = set(RAW_EXTENSIONS) | set(PIL_UNSUPPORTED_EXTENSIONS) | {
    '.heic', '.heif', '.hif', '.avif', '.jxl', '.dng', '.cr3', '.crw',
    '.rwl', '.jxr', '.wdp', '.bpg', '.exr', '.hdr',
}
# RAW 源文件扩展名：TIFF 容器 RAW 会被 Pillow 当 TIFF 打开并解出 IFD0 小缩略图，
# 这些扩展名下 Pillow 的小图不能直接当作最终结果
_RAW_SOURCE_EXTENSIONS = set(RAW_EXTENSIONS)
# 优先尝试系统 sips 的 HEIC/AVIF 类格式（内嵌预览多为小缩略图，系统解码更完整）
_HEIC_LIKE_EXTENSIONS = {'.heic', '.heif', '.hif', '.avif'}
# 由自研纯 Python 解码器直接处理的高动态范围新格式
_HDR_EXR_EXTENSIONS = {'.hdr', '.exr'}
# 内置解码器处理的 TIFF 容器魔数（经典 TIFF / CR2 均以 TIFF 头开始）
_TIFF_MAGICS = (b'II*\x00', b'MM\x00*')
# 内置纯 Python 解码的单文件大小上限（字节，防止误读超大文件占满内存）
_MAX_BUILTIN_FILE_BYTES = 512 * 1024 * 1024
# ExifTool 内嵌预览标签，按固定顺序查询；最终取像素面积最大的一个
# （RAW 的 PreviewImage 往往是 160x120 小缩略图，JpgFromRaw 才是全尺寸原图）
_PREVIEW_TAG_ORDER = ('PreviewImage', 'JpgFromRaw')
# 外部转换子进程超时（秒）
_EXTERNAL_DECODE_TIMEOUT = 30
_EXIFTOOL_PREVIEW_TIMEOUT = 20
# macOS 系统图像转换工具
_SIPS_BIN = '/usr/bin/sips'


# 当前线程的解码截止时间（monotonic 秒）：由 load_slideshow_image(budget_s=...)
# 设置，回退链各阶段据此收缩子进程超时；None 表示不限时（保持旧行为）
_DECODE_DEADLINE = threading.local()


def _set_decode_budget(budget_s):
    """设置当前线程的解码预算并返回旧值（供 finally 恢复）。"""
    old = getattr(_DECODE_DEADLINE, 'at', None)
    if budget_s is None:
        _DECODE_DEADLINE.at = None
    else:
        _DECODE_DEADLINE.at = time.monotonic() + float(budget_s)
    return old


def _restore_decode_budget(old):
    _DECODE_DEADLINE.at = old


def _stage_timeout(default_s):
    """返回阶段子进程超时：有总预算时取 min(默认超时, 剩余预算)。

    预算已耗尽时抛出 TimeoutError，由回退链按该引擎失败继续/结束。
    """
    deadline = getattr(_DECODE_DEADLINE, 'at', None)
    if deadline is None:
        return default_s
    remaining = deadline - time.monotonic()
    if remaining <= 0.05:
        raise TimeoutError('按顺序播放解码总预算已用完')
    return min(default_s, remaining)


def _ensure_time_budget():
    """无子进程超时的解码阶段（Pillow/内置解码）进入前检查剩余总预算。"""
    deadline = getattr(_DECODE_DEADLINE, 'at', None)
    if deadline is not None and deadline - time.monotonic() <= 0.05:
        raise TimeoutError('按顺序播放解码总预算已用完')


def _resampling_lanczos():
    """Pillow 10+ 的 LANCZOS 常量路径（兼容旧版本 Image.LANCZOS）。"""
    resampling = getattr(Image, 'Resampling', None)
    if resampling is not None:
        return resampling.LANCZOS
    return Image.LANCZOS


def _resize_to_fit(img, max_width, max_height):
    """EXIF 方向摆正 → 转 RGB → 只缩小不放大（小图保持实际尺寸）→ 载入像素。

    宽和高均不超过显示区时保持原始像素尺寸，由显示控件居中显示；
    宽或高超出显示区时等比缩小到显示区内。
    """
    img = ImageOps.exif_transpose(img)
    if img.mode != 'RGB':
        img = img.convert('RGB')
    max_width = max(int(max_width), 1)
    max_height = max(int(max_height), 1)
    w, h = img.size
    if w > max_width or h > max_height:
        ratio = min(max_width / float(w), max_height / float(h))
        new_w = min(max_width, max(1, int(round(w * ratio))))
        new_h = min(max_height, max(1, int(round(h * ratio))))
        if (new_w, new_h) != (w, h):
            img = img.resize((new_w, new_h), _resampling_lanczos())
    img.load()
    return img


def _decode_with_pillow(path, max_width, max_height):
    with Image.open(path) as img:
        return _resize_to_fit(img, max_width, max_height)


def _open_image_bytes(data, max_width, max_height):
    """把编码后的图像字节（JPEG/PNG 等）解码并缩放到显示区。"""
    if not data or len(data) < 16:
        raise ValueError('图像数据为空')
    with Image.open(io.BytesIO(data)) as img:
        return _resize_to_fit(img, max_width, max_height)


def _decode_via_exiftool_preview(path, max_width, max_height):
    """提取 RAW/HEIC 等文件内嵌的 JPEG 预览图（ExifTool 随程序分发，跨平台）。

    依次读取各内嵌预览标签，按图像头尺寸挑选像素面积最大的一张（例如 Nikon NEF
    的 PreviewImage 只是 160x120 小缩略图，而 JpgFromRaw 是全尺寸原图），
    避免在播放窗口里只显示出很小的缩略图。
    """
    try:
        available, tool = get_exiftool_cached()
    except Exception:
        log_exc()
        available, tool = False, None
    if not available or not tool:
        raise RuntimeError('ExifTool 不可用')
    last_err = None
    si = get_startupinfo()
    candidates = []  # (像素面积, 标签名, 图像字节)
    preview_path_arg = _exiftool_path_arg(path)
    for tag in _PREVIEW_TAG_ORDER:
        try:
            r = subprocess.run(
                exiftool_command(tool, ['-b', f'-{tag}', preview_path_arg]),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                timeout=_stage_timeout(_EXIFTOOL_PREVIEW_TIMEOUT), startupinfo=si)
        except subprocess.TimeoutExpired:
            raise
        except Exception as exc:
            last_err = exc
            continue
        data = getattr(r, 'stdout', b'') or b''
        if len(data) < 16:
            continue
        try:
            with Image.open(io.BytesIO(data)) as im:
                w, h = im.size
        except Exception as exc:
            last_err = exc
            continue
        candidates.append((int(w) * int(h), tag, data))
    if not candidates:
        raise last_err or RuntimeError('未找到内嵌预览图')
    candidates.sort(key=lambda item: item[0], reverse=True)
    for _area, _tag, data in candidates:
        try:
            return _open_image_bytes(data, max_width, max_height)
        except Exception as exc:
            last_err = exc
    raise last_err or RuntimeError('内嵌预览图解码失败')


def _decode_via_sips(path, max_width, max_height):
    """macOS 系统 sips 转换（HEIC/HEIF/AVIF/部分 RAW 等，由系统图像解码器处理）。"""
    if platform.system() != 'Darwin':
        raise RuntimeError('sips 仅 macOS 可用')
    sips = _SIPS_BIN
    if not os.path.isfile(sips):
        raise RuntimeError('未找到 sips')
    with tempfile.TemporaryDirectory(prefix='igt-slideshow-') as tmpdir:
        out = os.path.join(tmpdir, 'preview.jpg')
        r = subprocess.run(
            [sips, '-s', 'format', 'jpeg', os.path.abspath(path), '--out', out],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            timeout=_stage_timeout(_EXTERNAL_DECODE_TIMEOUT),
            startupinfo=get_startupinfo())
        if not os.path.isfile(out):
            err = getattr(r, 'stderr', b'') or b''
            if isinstance(err, bytes):
                err = err.decode('utf-8', 'replace')
            raise RuntimeError('sips 转换失败: ' + str(err).strip()[:200])
        with Image.open(out) as img:
            return _resize_to_fit(img, max_width, max_height)


def _decode_builtin_image(path):
    """自研纯 Python 解码（不依赖 Pillow 或任何外部程序），返回 PIL.Image。

    按文件头魔数分发：OpenEXR / Radiance HDR / TIFF 容器 RAW（DNG、CR2、
    未压缩 NEF/ARW 等）。不支持的格式抛出异常，由上层继续尝试其它引擎。
    """
    _ensure_time_budget()
    ext = os.path.splitext(str(path or ''))[1].lower()
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        raise RuntimeError(f'无法读取文件: {exc}')
    if size <= 0:
        raise ValueError('文件为空')
    if size > _MAX_BUILTIN_FILE_BYTES:
        raise ValueError(f'文件过大（{size} 字节），跳过内置解码')
    with open(path, 'rb') as fh:
        data = fh.read()
    if not data:
        raise ValueError('文件为空')
    if data.startswith(b'\x76\x2f\x31\x01'):
        return decode_openexr(data)
    if data.startswith(b'#?'):
        return decode_radiance_hdr(data)
    if data[:4] in _TIFF_MAGICS:
        return decode_tiff_raw(data)
    if ext == '.exr':
        return decode_openexr(data)
    if ext == '.hdr':
        return decode_radiance_hdr(data)
    raise ValueError('不是内置解码器支持的文件格式')


def _decode_via_builtin(path, max_width, max_height):
    """自研纯 Python 解码并缩放到显示区。"""
    img = _decode_builtin_image(path)
    return _resize_to_fit(img, max_width, max_height)


def _decode_via_imagemagick(path, max_width, max_height):
    """ImageMagick 兜底（若系统已安装 magick / convert）。"""
    tool = shutil.which('magick')
    if not tool and platform.system() != 'Windows':
        tool = shutil.which('convert')
    if not tool:
        raise RuntimeError('未找到 ImageMagick')
    r = subprocess.run(
        [tool, f'{os.path.abspath(path)}[0]', '-auto-orient', '-resize',
         f'{max(int(max_width), 1)}x{max(int(max_height), 1)}>',
         '-quality', '92', 'jpg:-'],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        timeout=_stage_timeout(_EXTERNAL_DECODE_TIMEOUT),
        startupinfo=get_startupinfo())
    data = getattr(r, 'stdout', b'') or b''
    if len(data) < 16:
        raise RuntimeError('ImageMagick 转换失败')
    return _open_image_bytes(data, max_width, max_height)


def _decode_via_ffmpeg(path, max_width, max_height):
    """ffmpeg 可选兜底（若系统已安装 ffmpeg，可解码部分 RAW/其它图像格式）。"""
    tool = shutil.which('ffmpeg')
    if not tool:
        raise RuntimeError('未找到 ffmpeg')
    w = max(int(max_width), 1)
    h = max(int(max_height), 1)
    r = subprocess.run(
        [tool, '-nostdin', '-v', 'error', '-i', path, '-frames:v', '1',
         # 目标宽高取 min(原尺寸, 显示区尺寸)，避免 ffmpeg 预先把小图放大
         '-vf', f"scale='min(iw,{w})':'min(ih,{h})':force_original_aspect_ratio=decrease",
         '-f', 'image2pipe', '-vcodec', 'png', '-'],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        timeout=_stage_timeout(_EXTERNAL_DECODE_TIMEOUT),
        startupinfo=get_startupinfo())
    data = getattr(r, 'stdout', b'') or b''
    if len(data) < 16:
        raise RuntimeError('ffmpeg 转换失败')
    return _open_image_bytes(data, max_width, max_height)


def load_slideshow_image(path, max_width, max_height, budget_s=None):
    """解码图像并适应显示区（大图等比缩小、小图按实际尺寸），返回 RGB 模式的 PIL.Image。

    多级解码：Pillow 直接解码失败后，依次尝试：
    - Radiance HDR / OpenEXR：自研纯 Python 解码（快，无需外部程序）；
    - macOS：系统 sips（HEIC/RAW 等）；
    - 自研纯 Python 解码 TIFF 容器 RAW（没有内嵌预览也能真正解码）；
    - ExifTool 内嵌 JPEG 预览图（取尺寸最大的内嵌图）；
    - 可选 ImageMagick、ffmpeg 兜底；
    全部失败时抛出首个（Pillow）异常，由调用方显示占位提示。

    注意：RAW 文件是 TIFF 容器，Pillow 会把它当 TIFF 打开并解出 IFD0 里的小
    缩略图（如 Nikon NEF 的 160x120 RGB 缩略图）。因此 RAW 扩展名下 Pillow
    的结果若明显小于显示区，只作为兜底候选，继续走完整解码链并取最大结果。
    """
    max_width = max(int(max_width), 1)
    max_height = max(int(max_height), 1)
    ext = os.path.splitext(str(path or ''))[1].lower()
    is_raw = ext in _RAW_SOURCE_EXTENSIONS
    old_budget = _set_decode_budget(budget_s)
    try:
        return _load_slideshow_image_inner(
            path, max_width, max_height, ext, is_raw)
    finally:
        _restore_decode_budget(old_budget)


def _load_slideshow_image_inner(path, max_width, max_height, ext, is_raw):
    """load_slideshow_image 的实现体（调用方已设置线程解码预算）。"""
    first_error = None
    pillow_img = None
    pillow_is_full = True
    try:
        _ensure_time_budget()
        pillow_img = _decode_with_pillow(path, max_width, max_height)
        if is_raw and pillow_img is not None:
            # 看原始尺寸（缩放前）：原图本身不小于显示区才算真正的大图
            try:
                with Image.open(path) as probe:
                    nw, nh = probe.size
                pillow_is_full = (nw >= max_width or nh >= max_height)
            except Exception:
                pillow_is_full = True
    except Exception as first_err:
        first_error = first_err
    if pillow_img is not None:
        if not is_raw or pillow_is_full:
            return pillow_img

    fallback_img = pillow_img  # RAW 的 Pillow 缩略图：仅当所有完整解码失败时兜底
    best_img = None
    best_area = -1

    is_mac = platform.system() == 'Darwin'
    is_hdr_exr = ext in _HDR_EXR_EXTENSIONS
    failures = []

    def _try(name, fn, *args):
        try:
            return fn(*args)
        except Exception as exc:
            failures.append(
                f'{name}: {type(exc).__name__}: '
                + str(exc).replace('\n', ' ').strip()[:160])
            return None

    def _accept(img):
        """解码器成功返回：在完整解码结果中取像素面积最大的一张。"""
        nonlocal best_img, best_area
        if img is None:
            return False
        area = img.width * img.height
        if best_img is None or area > best_area:
            best_img, best_area = img, area
        return True

    # 1) HDR/EXR：自研解码器直接完整解码
    if is_hdr_exr:
        img = _try('builtin', _decode_via_builtin, path, max_width, max_height)
        if _accept(img):
            return best_img
    # 2) macOS 系统解码（HEIC/HEIF/AVIF 与 RAW，完整分辨率、速度快）
    if is_mac:
        img = _try('sips', _decode_via_sips, path, max_width, max_height)
        if _accept(img):
            return best_img
        # 系统解码失败：自研纯 Python 解码 TIFF 容器 RAW（有无内嵌预览均可）
        if not is_hdr_exr:
            img = _try('builtin', _decode_via_builtin,
                       path, max_width, max_height)
            if _accept(img):
                return best_img
    # 3) ExifTool 内嵌 JPEG 预览图（RAW/HEIC 等，跨平台、速度快）
    if ext in _RAW_PREVIEW_EXTENSIONS:
        img = _try('exiftool-preview', _decode_via_exiftool_preview,
                   path, max_width, max_height)
        if _accept(img):
            return best_img
    # 4) 非 macOS：自研纯 Python 解码（TIFF 容器 RAW 等）
    if not is_mac and not is_hdr_exr:
        img = _try('builtin', _decode_via_builtin, path, max_width, max_height)
        if _accept(img):
            return best_img
    # 5) 可选外部工具兜底
    img = _try('imagemagick', _decode_via_imagemagick,
               path, max_width, max_height)
    if _accept(img):
        return best_img
    img = _try('ffmpeg', _decode_via_ffmpeg, path, max_width, max_height)
    if _accept(img):
        return best_img
    if fallback_img is not None:
        # 完整解码全部失败，退回 Pillow 解出的 RAW 内嵌缩略图（聊胜于无）
        return fallback_img
    if failures:
        log_warning(
            f"按顺序播放多级解码失败（{os.path.basename(str(path))}）: "
            + ' | '.join(failures))
    raise first_error


def is_external_media(path):
    """视频/音频文件无法在程序内显示，需交由系统默认程序播放。"""
    ext = os.path.splitext(str(path or ''))[1].lower()
    return ext in VIDEO_EXTENSIONS or ext in AUDIO_EXTENSIONS


class SlideshowWindow:
    """按顺序播放窗口（非模态）。"""

    def __init__(self, parent, paths, start_index=0, title=None, app=None,
                 on_change=None):
        paths = [str(p) for p in (paths or []) if p]
        if not paths:
            raise ValueError('SlideshowWindow requires at least one path')
        self.parent = parent
        self.paths = paths
        self.total = len(paths)
        try:
            start_index = int(start_index)
        except (TypeError, ValueError):
            start_index = 0
        self.index = max(0, min(start_index, self.total - 1))
        self.app = app
        # 切换文件时的外部通知回调 on_change(index, path)：
        # 供「处理结果详情」/「日期处理」预览列表同步选中当前播放项
        self._on_change = on_change
        self.playing = True
        self._closed = False
        self._job = None
        self._resize_job = None
        self._hint_job = None
        self._load_token = 0
        self._loaded_size = None
        self._photo = None
        self._load_queue = queue.Queue()
        # 单飞解码状态：同一时刻只运行一个后台解码线程
        self._active_token = None
        self._active_started = None
        self._pending_index = None
        # 已超时放弃、但线程可能仍在运行（无法强制终止）的 token 集合，
        # 迟到结果到达时据此静默丢弃并移出集合
        self._abandoned_tokens = set()
        # 当前每张图像的显示时间（毫秒），可用键盘 + / - 调整
        self._interval_ms = SLIDESHOW_INTERVAL_MS
        # 当前切换定时器类型：'interval'（正常显示计时）或
        # 'unavailable'（无法显示时的快速跳过计时），None 表示无计时
        self._timer_kind = None
        # 下一项预读取状态：
        #   _prefetch_inflight = (token, index, path, w, h) 正在后台解码
        #   _prefetch_cache = (index, path, w, h, img, err) 已解码完成待用
        self._prefetch_inflight = None
        self._prefetch_cache = None

        self.window = tk.Toplevel(parent)
        self._custom_title = title
        self._base_title = title or _("按顺序播放")
        self.window.title(self._base_title)
        self.window.configure(bg='black')
        self.window.geometry(self._initial_geometry())
        self.window.minsize(480, 320)
        self.window.protocol("WM_DELETE_WINDOW", self.close)

        self._header_var = tk.StringVar(master=self.window, value='')
        self._hint_var = tk.StringVar(master=self.window, value='')

        # 文件计数与文件名显示在窗口标题栏；图像显示区占满整个窗口内容区，
        # 图像在显示区内水平垂直居中显示。
        self.header = tk.Label(
            self.window, textvariable=self._header_var, bg='black', fg='white',
            anchor='w', padx=10, pady=4)

        self.display = tk.Label(
            self.window, bg='black', fg='white', justify=tk.CENTER,
            anchor='center')
        self.display.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        # 底部提示以浮层形式叠加显示（place 在图像之上，不占用布局空间；
        # 由 _show_hint 控制短暂显示后自动隐藏，鼠标移动/按键时再次显示）
        self.hint = tk.Label(
            self.window, textvariable=self._hint_var, bg='black', fg='#bbbbbb',
            anchor='center', padx=8, pady=2)

        self.window.bind('<Escape>', lambda e: self.close())
        self.window.bind('<Left>', lambda e: self._activity_then(lambda: self.step(-1)))
        self.window.bind('<Right>', lambda e: self._activity_then(lambda: self.step(1)))
        self.window.bind('<space>', lambda e: self._activity_then(self.toggle_play))
        self.window.bind(
            '<Return>', lambda e: self._activity_then(self.open_current_externally))
        # + / - 调整每张图像的显示时间（同时绑定主键盘与数字小键盘按键）
        for seq in ('<plus>', '<equal>', '<KP_Add>'):
            self.window.bind(
                seq, lambda e: self._activity_then(lambda: self.adjust_interval(1)))
        for seq in ('<minus>', '<KP_Subtract>'):
            self.window.bind(
                seq, lambda e: self._activity_then(lambda: self.adjust_interval(-1)))
        self.window.bind('<Motion>', self._on_activity)
        self.window.bind('<Button-1>', self._on_activity)
        self.window.bind('<Configure>', self._on_configure)

        # 启动时保持初始窗口大小（不自动全屏/最大化占满屏幕），只做布局映射，
        # 使首次加载即可按实际显示区尺寸解码
        try:
            self.window.update_idletasks()
        except Exception:
            pass

        self._update_hint()
        self._show_hint()
        self._show_index(self.index)
        self._poll_loaded()
        _OPEN_SLIDESHOW_WINDOWS.add(self)
        try:
            self.window.focus_set()
        except Exception:
            pass

    def retranslate(self):
        """语言切换后重译标题栏与快捷键提示（不打断播放/不重新解码）"""
        if getattr(self, '_closed', False):
            return
        try:
            if not getattr(self, '_custom_title', None):
                self._base_title = _("按顺序播放")
            path = ''
            if 0 <= self.index < self.total:
                path = self.paths[self.index]
            info = ('{} / {}  {}'.format(self.index + 1, self.total,
                                         os.path.basename(path))
                    if path else '')
            base = getattr(self, '_base_title', '')
            self.window.title(
                f'{base} - {info}' if base and info else (base or info))
            self._update_hint()
        except Exception:
            log_exc()

    # ---------- 窗口几何 ----------

    def _initial_geometry(self):
        w, h = 1000, 720
        try:
            sw = self.parent.winfo_screenwidth()
            sh = self.parent.winfo_screenheight()
        except Exception:
            sw, sh = 0, 0
        if sw > 0 and sh > 0:
            w = min(w, max(sw - 80, 480))
            h = min(h, max(sh - 120, 320))
            x = max((sw - w) // 2, 0)
            y = max((sh - h) // 2, 0)
            return f'{w}x{h}+{x}+{y}'
        return f'{w}x{h}'

    def _maximize_window(self):
        """可选：将播放窗口最大化（启动时默认不调用，避免一打开就全屏占满）。"""
        try:
            # macOS Tk 8.6 在窗口尚未映射时直接 state('zoomed') 会静默不生效，
            # 先 update_idletasks 让窗口完成布局映射后再最大化
            self.window.update_idletasks()
        except Exception:
            pass
        try:
            self.window.state('zoomed')
            try:
                self.window.update_idletasks()
            except Exception:
                pass
            return
        except Exception:
            pass
        try:
            sw = self.parent.winfo_screenwidth()
            sh = self.parent.winfo_screenheight()
            if sw > 0 and sh > 0:
                self.window.geometry(f'{sw}x{sh}+0+0')
        except Exception:
            pass

    def _display_size(self):
        """显示区（整个窗口内容区，提示文字为浮层不占空间）的像素尺寸。"""
        try:
            w = self.display.winfo_width()
            h = self.display.winfo_height()
        except Exception:
            w, h = 1, 1
        if w <= 1 or h <= 1:
            return 960, 620
        return int(w), int(h)

    # ---------- 播放控制 ----------

    def _show_index(self, idx):
        if self._closed or not (0 <= idx < self.total):
            return
        self.index = idx
        self._load_token += 1
        token = self._load_token
        # 切换文件时取消上一张的计时：下一轮计时改为在图片真正显示完成后
        # 再启动（见 _show_image），避免慢解码时定时器先触发把图片跳过
        self._cancel_timer()
        path = self.paths[idx]
        self._header_var.set(
            '{} / {}  {}'.format(idx + 1, self.total, os.path.basename(path)))
        try:
            base = getattr(self, '_base_title', '')
            info = '{} / {}  {}'.format(
                idx + 1, self.total, os.path.basename(path))
            self.window.title(f'{base} - {info}' if base else info)
        except Exception:
            pass
        self._notify_index_change(idx, path)
        w, h = self._display_size()
        self._loaded_size = (w, h)
        # 预读取结果/在途任务只对当前要显示的项有意义：索引、路径或显示区
        # 尺寸不匹配的旧缓存直接丢弃
        cache = getattr(self, '_prefetch_cache', None)
        if cache is not None and not (
                cache[0] == idx and cache[1] == path
                and (cache[2], cache[3]) == (w, h)):
            self._prefetch_cache = None
            cache = None
        inflight = getattr(self, '_prefetch_inflight', None)
        if inflight is not None and not (
                inflight[1] == idx and inflight[2] == path
                and (inflight[3], inflight[4]) == (w, h)):
            inflight = None
        if is_external_media(path):
            # 无法在程序内显示：短暂提示后快速切到下一项；
            # 尚未开始的待加载项一并取消
            self._pending_index = None
            self._set_display_text(
                _("无法在程序内显示该文件，请按回车使用系统默认程序打开"))
            self._schedule_next(UNAVAILABLE_ADVANCE_MS)
            return
        # 正常显示过程中切换下一张时保留当前图像，等新图解码完成后直接刷新；
        # 仅当前没有正在显示的图像（首次加载/上一项为提示文字）时才显示加载提示
        if getattr(self, '_photo', None) is None:
            self._set_display_text(_("正在加载..."))
        if cache is not None:
            # 命中预读取结果：清除缓存并作为当前项结果交给主线程轮询显示，
            # 不重新启动解码线程
            self._prefetch_cache = None
            self._pending_index = None
            try:
                self._load_queue.put((token, path, cache[4], cache[5]))
            except Exception:
                log_exc()
            return
        if inflight is not None:
            # 下一项正是当前项且仍在预读取：等待该任务完成即可，
            # 其 token 虽不是当前 _load_token，但轮询会按索引/路径/尺寸匹配显示
            self._pending_index = None
            return
        # 单飞：已有解码在后台运行时只记录最新待加载索引，等旧任务结束
        # （或看门狗超时放弃）后再启动最新一项，避免连续切图堆积线程/子进程
        if getattr(self, '_active_token', None) is not None:
            self._pending_index = idx
            return
        self._pending_index = None
        self._start_load(token, path, w, h)

    def _notify_index_change(self, idx, path):
        """通知外部当前播放项变化；回调异常只记日志，不影响播放。

        同一项重复显示（如窗口缩放触发的重新加载）不重复通知，
        避免把结果列表/预览中用户手动选中的其它项拉回当前播放项。
        """
        key = (idx, path)
        if getattr(self, '_notified_change', None) == key:
            return
        self._notified_change = key
        cb = getattr(self, '_on_change', None)
        if cb is None:
            return
        try:
            cb(idx, path)
        except Exception:
            log_exc()

    def _start_load(self, token, path, w, h):
        """启动一个后台解码线程（单飞）；记录开始时间供看门狗判断超时。"""
        self._active_token = token
        self._active_started = time.monotonic()
        thread = threading.Thread(
            target=self._load_worker, args=(token, path, w, h), daemon=True)
        reg = getattr(self.app, 'register_thread', None)
        if callable(reg):
            try:
                reg(thread)
            except Exception:
                log_exc()
        thread.start()

    def _start_pending_if_idle(self):
        """当前没有解码线程运行时，启动最新待加载索引对应的解码任务。"""
        if self._closed:
            return
        if getattr(self, '_active_token', None) is not None:
            return
        idx = getattr(self, '_pending_index', None)
        if idx is None:
            return
        self._pending_index = None
        if not (0 <= idx < self.total):
            return
        path = self.paths[idx]
        if is_external_media(path):
            return
        w, h = self._loaded_size or self._display_size()
        self._start_load(self._load_token, path, w, h)

    def _start_prefetch(self):
        """当前图像显示并开始计时后，在后台预读取下一项要显示的内容。"""
        if self._closed or not self.playing:
            return
        if getattr(self, '_active_token', None) is not None:
            return
        if getattr(self, '_pending_index', None) is not None:
            return
        nxt = self.index + 1
        if not (0 <= nxt < self.total):
            return
        w, h = self._loaded_size or self._display_size()
        path = self.paths[nxt]
        cache = getattr(self, '_prefetch_cache', None)
        if cache is not None:
            if (cache[0] == nxt and cache[1] == path
                    and (cache[2], cache[3]) == (w, h)):
                return
            self._prefetch_cache = None
        if is_external_media(path):
            return
        token = ('prefetch', nxt, path, w, h, self._load_token)
        self._prefetch_inflight = (token, nxt, path, w, h)
        self._start_load(token, path, w, h)

    def _load_worker(self, token, path, w, h):
        try:
            img = load_slideshow_image(
                path, w, h, budget_s=DECODE_TOTAL_BUDGET_S)
            err = None
        except Exception as exc:
            img = None
            err = exc
        try:
            self._load_queue.put((token, path, img, err))
        except Exception:
            log_exc()

    def _get_abandoned_tokens(self):
        abandoned = getattr(self, '_abandoned_tokens', None)
        if abandoned is None:
            abandoned = set()
            self._abandoned_tokens = abandoned
        return abandoned

    def _mark_token_abandoned(self, token):
        """记录被超时放弃的 token（迟到结果将被丢弃），线程结束后自然收敛。"""
        abandoned = self._get_abandoned_tokens()
        if token is not None:
            abandoned.add(token)

    def _check_load_timeout(self):
        """解码看门狗：超过 LOAD_TIMEOUT_MS 仍未返回则放弃该任务并继续播放。"""
        active = getattr(self, '_active_token', None)
        started = getattr(self, '_active_started', None)
        if active is None or started is None:
            return
        if time.monotonic() - started <= LOAD_TIMEOUT_MS / 1000.0:
            return
        self._active_token = None
        self._active_started = None
        inflight = getattr(self, '_prefetch_inflight', None)
        waiting_for_prefetch = False
        if inflight is not None and inflight[0] == active:
            # 超时的是预读取任务：先结束该任务并丢弃迟到结果。若当前显示的
            # 正是这个预读取项（用户已切到下一项并在等它解码显示），后续按
            # 当前文件解码超时处理，不能只放弃任务让播放永久停滞在旧图
            self._prefetch_inflight = None
            try:
                cur_w, cur_h = self._loaded_size or self._display_size()
                waiting_for_prefetch = (
                    self.index == inflight[1]
                    and 0 <= self.index < self.total
                    and self.paths[self.index] == inflight[2]
                    and (inflight[3], inflight[4]) == (cur_w, cur_h))
            except Exception:
                waiting_for_prefetch = False
        self._mark_token_abandoned(active)
        if getattr(self, '_pending_index', None) is not None:
            # 旧任务卡住但用户已切到新文件：放弃旧任务，立即启动最新一项
            log_warning(
                f"按顺序播放解码超时（超过 {LOAD_TIMEOUT_MS // 1000} 秒），"
                f"放弃已过期的解码任务")
            self._start_pending_if_idle()
            return
        is_current_load = (
            not isinstance(active, tuple) and active == self._load_token)
        if not is_current_load and not waiting_for_prefetch:
            # 当前显示的已不是该任务对应的文件（例如外部媒体/预读取的是下一项）：
            # 仅放弃旧任务，当前图像继续正常显示
            return
        # 当前文件（或当前正在等待的预读取项）解码卡死：让 token 失效
        # （迟到结果被丢弃），按不可显示继续播放
        self._load_token += 1
        log_warning(
            f"按顺序播放解码超时（超过 {LOAD_TIMEOUT_MS // 1000} 秒），"
            f"跳过当前文件")
        self._set_display_text(
            _("无法在程序内显示该文件，请按回车使用系统默认程序打开"))
        self._schedule_next(UNAVAILABLE_ADVANCE_MS)

    def _poll_loaded(self):
        if self._closed:
            return
        try:
            abandoned = self._get_abandoned_tokens()
            while True:
                token, path, img, err = self._load_queue.get_nowait()
                if token in abandoned:
                    # 已超时放弃的任务迟到返回：静默丢弃并移出集合
                    abandoned.discard(token)
                    continue
                inflight = getattr(self, '_prefetch_inflight', None)
                if inflight is not None and token == inflight[0]:
                    # 预读取结果：先结束该单飞任务
                    self._prefetch_inflight = None
                    if getattr(self, '_active_token', None) == token:
                        self._active_token = None
                        self._active_started = None
                    if self._closed:
                        continue
                    _token, pidx, ppath, pw, ph = inflight
                    cur_w, cur_h = self._loaded_size or self._display_size()
                    is_current = (
                        self.index == pidx and 0 <= self.index < self.total
                        and self.paths[self.index] == ppath
                        and (pw, ph) == (cur_w, cur_h))
                    if is_current:
                        # 已切换到预读取的下一项：结果直接作为当前项显示
                        if img is None:
                            self._show_unavailable(path, err)
                        else:
                            self._show_image(img)
                        continue
                    if (pidx == self.index + 1 and 0 <= pidx < self.total
                            and self.paths[pidx] == ppath
                            and (pw, ph) == (cur_w, cur_h)):
                        # 当前项仍在显示：缓存结果供切到下一项时立即使用
                        self._prefetch_cache = (
                            pidx, ppath, pw, ph, img, err)
                    continue
                if getattr(self, '_active_token', None) == token:
                    self._active_token = None
                    self._active_started = None
                if self._closed or token != self._load_token:
                    continue
                if img is None:
                    self._show_unavailable(path, err)
                else:
                    self._show_image(img)
        except queue.Empty:
            pass
        except Exception:
            log_exc()
        self._start_pending_if_idle()
        self._check_load_timeout()
        try:
            self.window.after(_POLL_MS, self._poll_loaded)
        except Exception:
            pass

    def _show_image(self, pil_img):
        try:
            photo = ImageTk.PhotoImage(pil_img, master=self.window)
        except Exception:
            log_exc()
            self._set_display_text(
                _("无法在程序内显示该文件，请按回车使用系统默认程序打开"))
            self._schedule_next(UNAVAILABLE_ADVANCE_MS)
            return
        self._photo = photo
        try:
            # 图像在显示区内水平、垂直居中显示
            self.display.configure(image=photo, text='', anchor='center')
        except Exception:
            log_exc()
        # 图片真正显示后再开始计时：慢解码不会让定时器提前切走图片，
        # 也保证每张图片的展示时长都是完整的切换间隔；计时同时预读取下一项
        self._schedule_next()
        self._start_prefetch()

    def _show_unavailable(self, path, err):
        if err is not None:
            log_warning(
                f"按顺序播放无法显示该图像: {os.path.basename(str(path))} - "
                f"{type(err).__name__}: {err}")
        self._set_display_text(
            _("无法在程序内显示该文件，请按回车使用系统默认程序打开"))
        self._schedule_next(UNAVAILABLE_ADVANCE_MS)

    def _set_display_text(self, text):
        self._photo = None
        try:
            self.display.configure(image='', text=text, anchor='center')
        except Exception:
            log_exc()

    def _update_hint(self):
        text = _("←/→ 切换  空格 暂停/继续  回车 用系统程序打开  Esc 退出")
        text = text + '\n' + _("+/- 调整显示时间: ") + self._interval_display_text()
        if not self.playing:
            text = _("已暂停") + '  |  ' + text
        try:
            self._hint_var.set(text)
        except Exception:
            log_exc()
            try:
                self.hint.configure(text=text)
            except Exception:
                log_exc()

    def _cancel_hint_timer(self):
        job = getattr(self, '_hint_job', None)
        if job is not None:
            try:
                self.window.after_cancel(job)
            except Exception:
                pass
            self._hint_job = None

    def _show_hint(self):
        """显示底部提示浮层，并在 HINT_VISIBLE_MS 后自动隐藏。"""
        try:
            self.hint.place(relx=0.5, rely=1.0, anchor='s')
        except Exception:
            pass
        self._cancel_hint_timer()
        if self._closed:
            return
        try:
            self._hint_job = self.window.after(HINT_VISIBLE_MS, self._hide_hint)
        except Exception:
            self._hint_job = None

    def _hide_hint(self):
        self._hint_job = None
        try:
            self.hint.place_forget()
        except Exception:
            pass

    def _on_activity(self, event=None):
        """鼠标移动/点击时重新显示提示浮层（随后再次自动隐藏）。"""
        if self._closed:
            return
        self._show_hint()

    def _activity_then(self, fn):
        self._on_activity()
        fn()

    def _cancel_timer(self):
        if self._job is not None:
            try:
                self.window.after_cancel(self._job)
            except Exception:
                pass
            self._job = None
        self._timer_kind = None

    def _current_interval_ms(self):
        try:
            ms = int(getattr(self, '_interval_ms', SLIDESHOW_INTERVAL_MS))
        except (TypeError, ValueError):
            ms = SLIDESHOW_INTERVAL_MS
        return max(SLIDESHOW_INTERVAL_MIN_MS,
                   min(SLIDESHOW_INTERVAL_MAX_MS, ms))

    def _interval_display_text(self):
        ms = self._current_interval_ms()
        if ms % 1000 == 0:
            num = str(ms // 1000)
        else:
            num = ('{:.1f}'.format(ms / 1000.0)).rstrip('0').rstrip('.')
        return f'{num} {_("秒")}'

    def adjust_interval(self, delta_steps):
        """按步长增加（正数）或减少（负数）每张图像的显示时间。"""
        if self._closed:
            return
        try:
            steps = int(delta_steps)
        except (TypeError, ValueError):
            return
        if steps == 0:
            return
        cur = self._current_interval_ms()
        new = cur + steps * SLIDESHOW_INTERVAL_STEP_MS
        new = max(SLIDESHOW_INTERVAL_MIN_MS,
                  min(SLIDESHOW_INTERVAL_MAX_MS, new))
        changed = new != cur
        self._interval_ms = new
        self._update_hint()
        self._show_hint()
        if (changed and self.playing and self._job is not None
                and getattr(self, '_timer_kind', None) == 'interval'):
            # 当前图像正在按正常显示时间计时：按新时长重新计时
            self._schedule_next()

    def _schedule_next(self, delay_ms=None):
        kind = 'interval' if delay_ms is None else 'unavailable'
        self._cancel_timer()
        if self._closed or not self.playing:
            return
        if delay_ms is None:
            delay_ms = self._current_interval_ms()
        try:
            self._job = self.window.after(delay_ms, self._advance)
            self._timer_kind = kind
        except Exception:
            self._job = None
            self._timer_kind = None

    def _advance(self):
        self._job = None
        self._timer_kind = None
        if self._closed or not self.playing:
            return
        nxt = self.index + 1
        if nxt >= self.total:
            # 播放到最后一个文件后停止（不循环），再按空格从头重播
            self.playing = False
            self._update_hint()
            return
        self._show_index(nxt)

    def step(self, delta):
        """手动切换到上一个/下一个文件（越界忽略）。"""
        if self._closed:
            return
        try:
            nxt = self.index + int(delta)
        except (TypeError, ValueError):
            return
        if not (0 <= nxt < self.total):
            return
        self._show_index(nxt)

    def toggle_play(self):
        """暂停/继续；暂停在最后一个文件时按继续会从头重播。"""
        if self._closed:
            return
        if self.playing:
            self.playing = False
            self._cancel_timer()
        else:
            self.playing = True
            if self.total > 1 and self.index >= self.total - 1:
                # 重播前先更新提示文案，去掉「已暂停」前缀
                self._update_hint()
                self._show_index(0)
                return
            self._schedule_next()
            # 暂停期间切换/显示的当前图像此前未预读取下一项，恢复播放时补启动
            if getattr(self, '_photo', None) is not None:
                self._start_prefetch()
        self._update_hint()

    def open_current_externally(self):
        """用系统默认程序打开当前文件（视频/音频/无法解码的图像）。"""
        if self._closed or not (0 <= self.index < self.total):
            return
        path = self.paths[self.index]
        try:
            open_file_with_system(path)
        except Exception as e:
            log_exc()
            messagebox.showerror(_("错误"), str(e), parent=self.window)

    # ---------- 窗口事件 ----------

    def _on_configure(self, event=None):
        if self._closed:
            return
        if event is not None and getattr(event, 'widget', None) is not self.window:
            return
        if self._resize_job is not None:
            try:
                self.window.after_cancel(self._resize_job)
            except Exception:
                pass
        try:
            self._resize_job = self.window.after(
                _RESIZE_DEBOUNCE_MS, self._reload_for_resize)
        except Exception:
            self._resize_job = None

    def _reload_for_resize(self):
        self._resize_job = None
        if self._closed:
            return
        if self._loaded_size == self._display_size():
            return
        self._show_index(self.index)

    def close(self):
        if self._closed:
            return
        self._closed = True
        _OPEN_SLIDESHOW_WINDOWS.discard(self)
        self._active_token = None
        self._active_started = None
        self._pending_index = None
        self._abandoned_tokens = set()
        self._prefetch_inflight = None
        self._prefetch_cache = None
        self._cancel_timer()
        self._cancel_hint_timer()
        if self._resize_job is not None:
            try:
                self.window.after_cancel(self._resize_job)
            except Exception:
                pass
            self._resize_job = None
        try:
            self.window.destroy()
        except Exception:
            pass
