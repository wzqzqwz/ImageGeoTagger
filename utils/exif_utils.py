"""EXIF/GPS 读写工具函数

提供了完整的 EXIF 元数据读写功能，支持：
  - 读取图像文件的 EXIF 日期和 GPS 信息（使用 exifread / Pillow）
  - 读取 QuickTime 视频文件的创建日期（通过二进制解析）
  - 写入 GPS 坐标到图像/RAW/视频/音频文件（piexif + ExifTool 双方案）
  - 写入/清除拍摄日期
  - ExifTool 自动检测和调用

技术说明：
  - 图像文件优先使用 piexif（纯 Python EXIF 库）写入
  - RAW/视频/音频文件必须依赖 ExifTool 外部工具
  - piexif 失败时自动回退到 ExifTool
"""

import os
import platform
import re
import struct
import shutil
import tempfile
import subprocess
import json
import traceback
from datetime import datetime, timedelta

import exifread
from PIL import Image
from PIL.ExifTags import GPSTAGS
import piexif
from utils.i18n import _
from utils.datetime_utils import is_valid_datetime, to_local_naive

from config import RAW_EXTENSIONS, VIDEO_EXTENSIONS, AUDIO_EXTENSIONS, PIE_SUPPORTED_EXTENSIONS
from utils.platform_utils import get_startupinfo, get_app_dir


# 这些图像格式 exifread 无法读取，需要用 ExifTool 读取 EXIF 日期/GPS
EXIFTOOL_IMAGE_EXTENSIONS = frozenset({'.webp', '.heic', '.heif'})

# ExifTool 不可写标签警告关键字（即使返回码为 0 也说明部分写入失败）
_EXIFTOOL_WRITE_ERROR_MARKERS = (
    "isn't writable",
    "doesn't exist",
    "not writable",
    "not defined",
)

_exiftool_cache = None


def _get_stat(file_path):
    s = os.stat(file_path)
    return s.st_atime, s.st_mtime


def _exiftool_env():
    """构造 ExifTool 子进程环境变量

    固定 LC_ALL/LANG 为 C，避免 Windows 下 Perl 因区域设置不匹配
    向 stderr 输出大量 locale 警告（既污染错误判断也增加输出开销）。
    """
    env = os.environ.copy()
    env['LC_ALL'] = 'C'
    env['LANG'] = 'C'
    return env


def _make_same_dir_temp(file_path, suffix):
    """在目标文件同目录创建临时文件，保证 os.replace 为原子同卷替换"""
    directory = os.path.dirname(os.path.abspath(file_path)) or '.'
    fd, temp_path = tempfile.mkstemp(prefix='.igeo_tmp_', suffix=suffix, dir=directory)
    os.close(fd)
    return temp_path


def _safe_replace(temp_path, file_path):
    """将临时文件原子替换到目标路径"""
    try:
        os.replace(temp_path, file_path)
    except OSError:
        shutil.move(temp_path, file_path)


def _parse_exif_datetime_tags(tags):
    """从 exifread 标签字典中按优先级解析拍摄日期"""
    if not tags:
        return None
    for tag in ['EXIF DateTimeOriginal', 'Image DateTime', 'EXIF DateTimeDigitized']:
        if tag in tags:
            dt_str = str(tags[tag])
            if dt_str.strip():
                for fmt in ['%Y:%m:%d %H:%M:%S', '%Y-%m-%d %H:%M:%S']:
                    try:
                        return datetime.strptime(dt_str, fmt)
                    except ValueError:
                        continue
    return None


def _extract_gps_from_tags(tags):
    """从 exifread 标签字典中解析 (纬度, 经度, 高度)"""
    lat = lon = alt = None
    if not tags:
        return lat, lon, alt
    if 'GPS GPSLatitude' in tags and 'GPS GPSLongitude' in tags:
        latv, lonv = tags['GPS GPSLatitude'].values, tags['GPS GPSLongitude'].values
        lat = float(latv[0]) + float(latv[1]) / 60 + float(latv[2]) / 3600
        lon = float(lonv[0]) + float(lonv[1]) / 60 + float(lonv[2]) / 3600
        if 'GPS GPSLatitudeRef' in tags and str(tags['GPS GPSLatitudeRef']).strip().upper().startswith('S'):
            lat = -lat
        if 'GPS GPSLongitudeRef' in tags and str(tags['GPS GPSLongitudeRef']).strip().upper().startswith('W'):
            lon = -lon

    if 'GPS GPSAltitude' in tags:
        try:
            vals = tags['GPS GPSAltitude'].values
            v = vals[0] if vals else None
            if v is not None:
                if hasattr(v, "num"):
                    den = float(getattr(v, 'den', 1))
                    alt = float(v.num) / den if den != 0 else float(v)
                else:
                    alt = float(v)
                if 'GPS GPSAltitudeRef' in tags:
                    refs = tags['GPS GPSAltitudeRef'].values
                    if refs and int(refs[0]) == 1:
                        alt = -alt
        except (AttributeError, IndexError, ValueError, TypeError):
            alt = None

    return lat, lon, alt


def read_exif_datetime(file_path):
    """读取图像文件的 EXIF 拍摄日期

    按优先级尝试三种 EXIF 标签：
      - DateTimeOriginal（原始拍摄日期）
      - Image DateTime（图像修改日期）
      - DateTimeDigitized（数字化日期）

    Args:
        file_path: 文件路径

    Returns:
        datetime or None: 解析成功返回 datetime 对象，失败返回 None
    """
    try:
        with open(file_path, 'rb') as f:
            tags = exifread.process_file(f, details=False)
        dt = _parse_exif_datetime_tags(tags)
        if dt is not None:
            return dt
    except Exception:
        # exifread 对部分格式（如 WebP）会抛出非预期异常，交由后续回退处理
        pass

    # exifread 不支持的格式（WebP/HEIC/HEIF）回退到 ExifTool 读取
    ext = os.path.splitext(str(file_path))[1].lower()
    if ext in EXIFTOOL_IMAGE_EXTENSIONS:
        _, _, _, dt = extract_metadata_with_exiftool(file_path)
        if is_valid_datetime(dt):
            return dt
    return None


def read_image_metadata(file_path):
    """一次打开并解析 EXIF，同时读取拍摄日期与 GPS 信息

    扫描阶段原先分别调用 read_exif_datetime 与 extract_exif_gps，
    会对同一文件执行两次 exifread 解析；本函数合并为单次解析，
    在大量 RAW/JPEG 文件扫描时可显著减少 CPU 与 I/O 开销。

    Args:
        file_path: 文件路径

    Returns:
        tuple: (dt, lat, lon, alt)，缺失或解析失败对应项为 None
    """
    dt = lat = lon = alt = None
    tags = None
    try:
        with open(file_path, 'rb') as f:
            tags = exifread.process_file(f, details=False)
    except Exception:
        tags = None

    if tags:
        dt = _parse_exif_datetime_tags(tags)
        lat, lon, alt = _extract_gps_from_tags(tags)

    # exifread 不支持的格式（WebP/HEIC/HEIF）或字段缺失时回退到 ExifTool
    ext = os.path.splitext(str(file_path))[1].lower()
    if ext in EXIFTOOL_IMAGE_EXTENSIONS and (dt is None or lat is None or lon is None):
        elat, elon, ealt, edt = extract_metadata_with_exiftool(file_path)
        if dt is None and is_valid_datetime(edt):
            dt = edt
        if (lat is None or lon is None) and elat is not None and elon is not None:
            lat, lon, alt = elat, elon, ealt
    return dt, lat, lon, alt


def read_quicktime_datetime(file_path):
    """从 QuickTime 视频文件中读取创建日期

    通过解析 QuickTime 的二进制容器格式（atom 结构）来提取创建时间。
    QuickTime 时间基准是 1904-01-01（Mac 标准纪元）。
    使用增量读取方式避免将整个大视频文件加载到内存。

    Args:
        file_path: 视频文件路径

    Returns:
        datetime or None: 解析成功返回本地时间，失败返回 None
    """
    ATOM_HEADER_SIZE = 8
    try:
        with open(file_path, 'rb') as f:
            # 逐层查找 moov → mvhd，只读取 atom header 和必要的 payload
            def _find_moov(fh, file_size):
                pos = 0
                while pos + ATOM_HEADER_SIZE <= file_size:
                    fh.seek(pos)
                    header = fh.read(ATOM_HEADER_SIZE)
                    if len(header) < ATOM_HEADER_SIZE:
                        break
                    atom_size, atom_type = struct.unpack('>I4s', header)
                    if atom_size == 0:
                        break
                    if atom_type == b'moov':
                        return pos, atom_size
                    pos += atom_size
                return None, None

            f.seek(0, 2)
            file_size = f.tell()
            if file_size < ATOM_HEADER_SIZE:
                return None

            moov_pos, moov_size = _find_moov(f, file_size)
            if moov_pos is None or moov_size is None:
                return None

            # 在 moov atom 中查找 'mvhd'
            moov_end = min(moov_pos + moov_size, file_size)
            search_pos = moov_pos + ATOM_HEADER_SIZE
            while search_pos + ATOM_HEADER_SIZE <= moov_end:
                f.seek(search_pos)
                sub_header = f.read(ATOM_HEADER_SIZE)
                if len(sub_header) < ATOM_HEADER_SIZE:
                    break
                sub_size, sub_type = struct.unpack('>I4s', sub_header)
                if sub_size == 0:
                    break
                if sub_type == b'mvhd':
                    # mvhd: version(1)+flags(3)+creation_time(4/8)+modification_time(4/8)...
                    read_len = min(sub_size, ATOM_HEADER_SIZE + 28) if sub_size > 0 else ATOM_HEADER_SIZE + 28
                    f.seek(search_pos)
                    mvhd_data = f.read(read_len)
                    if len(mvhd_data) < ATOM_HEADER_SIZE + 8:
                        break
                    ver = mvhd_data[ATOM_HEADER_SIZE]
                    if ver == 0:
                        qt_time = struct.unpack('>I', mvhd_data[ATOM_HEADER_SIZE + 4:ATOM_HEADER_SIZE + 8])[0]
                    else:
                        if len(mvhd_data) < ATOM_HEADER_SIZE + 12:
                            break
                        qt_time = struct.unpack('>Q', mvhd_data[ATOM_HEADER_SIZE + 4:ATOM_HEADER_SIZE + 12])[0]
                    # 0 表示未设置时间，避免把 1904-01-01 当成有效日期
                    if qt_time <= 0:
                        return None
                    # ExifTool 写入/默认读取 QuickTime 时间时均按“本地字面时间”
                    # 处理（写入不转 UTC、默认读取不做时区换算），因此这里
                    # 直接把 mvhd 中的秒数按 1904 纪元展开为 naive 本地时间，
                    # 与 extract_metadata_with_exiftool 的默认输出保持一致。
                    return datetime(1904, 1, 1) + timedelta(seconds=qt_time)
                search_pos += sub_size
    except (OSError, ValueError, KeyError, struct.error, MemoryError, OverflowError):
        traceback.print_exc()
    return None


def to_degrees(value):
    """将十进制度数转换为 (度, 分, 秒) 格式（带进位处理）

    EXIF 标准使用度/分/秒的分数形式存储 GPS 坐标。
    例如：116.39747° 转换为 ((116,1), (23,1), (5099,100))

    Args:
        value: 十进制度数值

    Returns:
        tuple: ((度, 分母), (分, 分母), (秒, 分母))
    """
    d = int(value)
    rest = (value - d) * 60
    m = int(rest)
    s = round((rest - m) * 60 * 100)
    if s >= 6000:
        m += s // 6000
        s = s % 6000
    if m >= 60:
        d += m // 60
        m = m % 60
    return ((d, 1), (m, 1), (s, 100))


def parse_video_time(time_str):
    """解析视频/元数据时间字符串

    支持：
      - "YYYY:MM:DD HH:MM:SS" / "YYYY-MM-DD HH:MM:SS" 等无时区格式（按本地 naive 返回）
      - 带 Z 或显式时区偏移的 ISO 8601 字符串（转换到本地 naive）
      - 以 UTC 标记结尾的字符串

    Args:
        time_str: 时间字符串

    Returns:
        datetime or None: 本地 naive 时间，解析失败返回 None
    """
    if not isinstance(time_str, str):
        return None
    s = time_str.strip()
    if not s:
        return None
    try:
        # 统一日期部分的冒号为横线，便于 fromisoformat 解析
        norm = re.sub(r'^(\d{4}):(\d{2}):(\d{2})', r'\1-\2-\3', s)
        if 'UTC' in norm.upper():
            norm = re.sub(r'\s*UTC\s*$', '', norm, flags=re.IGNORECASE)
            norm = norm + '+00:00'
        if norm.endswith('Z') or norm.endswith('z'):
            norm = norm[:-1] + '+00:00'
        try:
            parsed = datetime.fromisoformat(norm)
            if parsed.tzinfo is not None:
                return to_local_naive(parsed)
            return parsed
        except ValueError:
            pass
        # 兼容 "2024/01/01 09:15:00" 等格式
        for fmt in (
            "%Y:%m:%d %H:%M:%S",
            "%Y-%m-%d %H:%M:%S",
            "%Y/%m/%d %H:%M:%S",
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%dT%H:%M:%S.%f",
            "%Y:%m:%d %H:%M:%S.%f",
        ):
            try:
                return datetime.strptime(s, fmt)
            except ValueError:
                continue
    except (OSError, ValueError, KeyError, struct.error, OverflowError):
        traceback.print_exc()
    return None


def get_exiftool_path():
    """查找 ExifTool 可执行文件的路径

    搜索顺序：
      1. 系统 PATH 环境变量
      2. 配置文件中定义的常见安装路径
      3. 应用程序目录

    Returns:
        str or None: ExifTool 的完整路径，未找到返回 None
    """
    system = platform.system()

    if system == "Windows":
        names = ['exiftool.exe', 'exiftool(-k).exe']
        sysdirs = os.environ.get('PATH', '').split(os.pathsep)
        from config import WINDOWS_EXIFTOOL_PATHS
        sysdirs += WINDOWS_EXIFTOOL_PATHS
    else:
        names = ['exiftool']
        sysdirs = os.environ.get('PATH', '').split(os.pathsep)
        from config import UNIX_EXIFTOOL_PATHS
        sysdirs += UNIX_EXIFTOOL_PATHS

    app_dir = get_app_dir()
    project_root = os.path.dirname(app_dir)
    bundled_dir = os.path.join(app_dir, 'exiftool')
    bundled_dir_root = os.path.join(project_root, 'exiftool')
    sysdirs = [bundled_dir, bundled_dir_root, app_dir, project_root] + sysdirs

    for path in sysdirs:
        for n in names:
            fp = os.path.join(path, n)
            if os.path.isfile(fp):
                if system == "Windows" or os.access(fp, os.X_OK):
                    return fp
    return None


def check_exiftool(force=False):
    """检查 ExifTool 是否可用（结果会缓存，避免每次启动子进程）

    Args:
        force: 为 True 时忽略缓存重新检测

    Returns:
        tuple: (是否可用, 工具路径或可执行文件名)
    """
    global _exiftool_cache
    if _exiftool_cache is not None and not force:
        return _exiftool_cache

    si = get_startupinfo()
    result = (False, None)
    exiftool_path = get_exiftool_path()
    if exiftool_path:
        try:
            r = subprocess.run([exiftool_path, '-ver'],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, timeout=5, startupinfo=si, errors='replace',
                               env=_exiftool_env())
            if r.returncode == 0:
                result = (True, exiftool_path)
        except Exception:
            traceback.print_exc()
    if not result[0]:
        try:
            r = subprocess.run(['exiftool', '-ver'],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, timeout=5, startupinfo=si, errors='replace',
                               env=_exiftool_env())
            if r.returncode == 0:
                result = (True, 'exiftool')
        except Exception:
            traceback.print_exc()
    _exiftool_cache = result
    return result


def _build_gps_exiftool_args(location_info):
    args = [
        f'-GPSLatitude={location_info["latitude"]}',
        f'-GPSLongitude={location_info["longitude"]}',
        f'-GPSLatitudeRef={"N" if location_info["latitude"] >= 0 else "S"}',
        f'-GPSLongitudeRef={"E" if location_info["longitude"] >= 0 else "W"}',
    ]
    if location_info.get('altitude') is not None:
        args += [
            f'-GPSAltitude={abs(location_info["altitude"])}',
            f'-GPSAltitudeRef={"0" if location_info["altitude"] >= 0 else "1"}'
        ]
    else:
        # 显式清除旧高度，避免残留
        args += ['-GPSAltitude=', '-GPSAltitudeRef=']
    return args

def _try_write_with_methods(file_path, methods):
    for method in methods:
        try:
            _run_exiftool(method, file_path)
            return True
        except Exception:
            traceback.print_exc()
            continue
    return False


def update_image_gps(file_path, location_info):
    """将 GPS 信息写入图像文件

    对于 piexif 支持的格式（JPEG/WebP）优先使用 piexif 库（纯 Python，速度快），
    其他格式（PNG/TIFF 等）以及 piexif 失败时回退到 ExifTool。
    处理过程中在同目录使用临时文件并原子替换，确保数据安全。

    Args:
        file_path: 图像文件路径
        location_info: 包含 latitude, longitude, altitude 的字典
    """
    orig_atime, orig_mtime = _get_stat(file_path)
    ext = os.path.splitext(file_path)[1].lower()

    if ext not in PIE_SUPPORTED_EXTENSIONS:
        _write_gps_with_exiftool(file_path, location_info, orig_atime, orig_mtime)
        return

    temp_path = None
    try:
        temp_path = _make_same_dir_temp(file_path, ext)
        shutil.copy2(file_path, temp_path)
        exif_dict = piexif.load(temp_path)

        gps_ifd = {
            piexif.GPSIFD.GPSVersionID: (2, 2, 0, 0),
            piexif.GPSIFD.GPSLatitudeRef: b'N' if location_info['latitude'] >= 0 else b'S',
            piexif.GPSIFD.GPSLatitude: to_degrees(abs(location_info['latitude'])),
            piexif.GPSIFD.GPSLongitudeRef: b'E' if location_info['longitude'] >= 0 else b'W',
            piexif.GPSIFD.GPSLongitude: to_degrees(abs(location_info['longitude']))
        }

        if location_info.get('altitude') is not None:
            gps_ifd[piexif.GPSIFD.GPSAltitudeRef] = 0 if location_info['altitude'] >= 0 else 1
            abs_alt = abs(location_info['altitude'])
            if abs(abs_alt - round(abs_alt)) < 1e-9:
                gps_ifd[piexif.GPSIFD.GPSAltitude] = (round(abs_alt), 1)
            else:
                numerator = round(abs_alt * 100)
                gps_ifd[piexif.GPSIFD.GPSAltitude] = (numerator, 100)

        exif_dict["GPS"] = gps_ifd
        piexif.insert(piexif.dump(exif_dict), temp_path)
        if os.path.getsize(temp_path) == 0:
            raise Exception(_("写入结果为空文件"))
        try:
            piexif.load(temp_path)
        except Exception:
            raise Exception(_("写入结果EXIF结构无效"))
        _safe_replace(temp_path, file_path)
        temp_path = None
        os.utime(file_path, (orig_atime, orig_mtime))
    except Exception:
        traceback.print_exc()
        _write_gps_with_exiftool(file_path, location_info, orig_atime, orig_mtime)
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


def _has_exiftool_write_error(stderr):
    """检查 ExifTool 输出中是否包含不可写/标签不存在的警告"""
    if not stderr:
        return False
    low = stderr.lower()
    return any(marker in low for marker in _EXIFTOOL_WRITE_ERROR_MARKERS)


def _run_exiftool(args, file_path):
    """运行 ExifTool 命令行工具

    使用固定的参数组合：
      -overwrite_original: 直接覆盖原文件（不创建备份）
      -P: 保留原始文件时间戳

    即使返回码为 0，只要出现“标签不可写/不存在”等警告也视为失败，
    避免部分写入被误判为成功。

    Args:
        args: ExifTool 参数列表
        file_path: 要处理的文件路径

    Returns:
        subprocess.CompletedProcess

    Raises:
        Exception: ExifTool 不可用或运行失败
    """
    available, tool_path = check_exiftool()
    if not available:
        raise Exception(_("ExifTool 不可用，无法处理此文件"))

    cmd = [tool_path, '-overwrite_original', '-P', *args, file_path]
    env = _exiftool_env()
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, timeout=60, startupinfo=get_startupinfo(),
                            errors='replace', env=env)
    msg = result.stderr or result.stdout or ""
    if "FileName encoding must be specified" in msg:
        # 重试时加上 UTF-8 文件名编码参数
        retry_cmd = [tool_path, '-overwrite_original', '-P',
                     '-charset', 'Filename=UTF8', *args, file_path]
        result = subprocess.run(retry_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, timeout=60, startupinfo=get_startupinfo(),
                                errors='replace', env=env)
        msg = result.stderr or result.stdout or ""

    if result.returncode != 0:
        ext = os.path.splitext(file_path)[1].lower()
        if "not yet supported" in msg:
            raise Exception(_("暂不支持写入") + f" {ext.upper()} " + _("文件格式"))
        if "FileName encoding must be specified" in msg:
            raise Exception(_("文件名包含非ASCII字符，处理失败"))
        raise Exception(msg.strip() or _("操作失败"))

    if _has_exiftool_write_error(result.stderr):
        raise Exception(result.stderr.strip())
    return result


def _write_gps_with_exiftool(file_path, location_info, orig_atime, orig_mtime):
    """使用 ExifTool 写入 GPS 坐标的内部函数（piexif 失败时的后备方案）"""
    gpscmd = _build_gps_exiftool_args(location_info)
    _run_exiftool(gpscmd, file_path)
    os.utime(file_path, (orig_atime, orig_mtime))


def update_raw_gps(file_path, location_info):
    orig_atime, orig_mtime = _get_stat(file_path)
    gpscmd = _build_gps_exiftool_args(location_info)
    _run_exiftool(gpscmd, file_path)
    os.utime(file_path, (orig_atime, orig_mtime))


def _xmp_altitude_args(location_info):
    """XMP 高度写入参数（altitude 为 None 时显式清除旧值）"""
    alt = location_info.get('altitude')
    if alt is None:
        return ['-XMP:GPSAltitude=', '-XMP:GPSAltitudeRef=']
    return [
        f'-XMP:GPSAltitude={abs(alt)}',
        f'-XMP:GPSAltitudeRef={"0" if alt >= 0 else "1"}',
    ]


def update_video_gps(file_path, location_info):
    """使用 ExifTool 将 GPS 信息写入视频文件

    尝试多种写入方法（QuickTime、Keys、XMP、UserData），
    因为不同视频格式支持的元数据容器不同。

    Args:
        file_path: 视频文件路径
        location_info: 包含 latitude, longitude, altitude 的字典
    """
    orig_atime, orig_mtime = _get_stat(file_path)
    lat = location_info["latitude"]
    lon = location_info["longitude"]
    alt_args = _xmp_altitude_args(location_info)

    methods = [
        [f'-QuickTime:GPSCoordinates={lat},{lon}', *alt_args],
        [f'-Keys:GPSCoordinates={lat},{lon}', *alt_args],
        [f'-XMP:GPSLatitude={lat}', f'-XMP:GPSLongitude={lon}', *alt_args],
        [f'-UserData:GPSCoordinates={lat},{lon}'],
        _build_gps_exiftool_args(location_info),
    ]

    success = False
    last_error = None
    for method in methods:
        try:
            _run_exiftool(method, file_path)
            success = True
            break
        except Exception as e:
            last_error = e
            traceback.print_exc()
            continue

    if success:
        os.utime(file_path, (orig_atime, orig_mtime))
    else:
        detail = str(last_error) if last_error else ""
        raise Exception(_("所有GPS写入方法均失败，不支持的视频文件格式") + (f": {detail}" if detail else ""))


def update_audio_gps(file_path, location_info):
    """使用 ExifTool 将 GPS 信息写入音频文件

    优先通过 XMP 标签写入，其次尝试 QuickTime（M4A）和标准 GPS 标签。

    Args:
        file_path: 音频文件路径
        location_info: 包含 latitude, longitude, altitude 的字典
    """
    orig_atime, orig_mtime = _get_stat(file_path)
    lat = location_info["latitude"]
    lon = location_info["longitude"]
    alt_args = _xmp_altitude_args(location_info)
    methods = [
        [f'-XMP:GPSLatitude={lat}', f'-XMP:GPSLongitude={lon}', *alt_args],
        [f'-QuickTime:GPSCoordinates={lat},{lon}', *alt_args],
        _build_gps_exiftool_args(location_info),
    ]

    success = False
    last_error = None
    for method in methods:
        try:
            _run_exiftool(method, file_path)
            success = True
            break
        except Exception as e:
            last_error = e
            traceback.print_exc()
            continue

    if success:
        os.utime(file_path, (orig_atime, orig_mtime))
    else:
        detail = str(last_error) if last_error else ""
        raise Exception(_("所有GPS写入方法均失败，不支持的音频文件格式") + (f": {detail}" if detail else ""))


def update_file_gps(file_path, location_info):
    """按文件扩展名分派 GPS 写入方法（RAW 优先于图像）"""
    ext = os.path.splitext(file_path)[1].lower()
    if ext in RAW_EXTENSIONS:
        update_raw_gps(file_path, location_info)
    elif ext in VIDEO_EXTENSIONS:
        update_video_gps(file_path, location_info)
    elif ext in AUDIO_EXTENSIONS:
        update_audio_gps(file_path, location_info)
    else:
        update_image_gps(file_path, location_info)


def remove_gps_info(file_path):
    """从文件中移除所有 GPS 信息

    根据文件类型选择移除方法：
      - RAW/视频/音频：使用 ExifTool 清除所有 GPS 相关标签
      - 图像（piexif 支持格式）：使用 piexif 清空 GPS IFD 数据
      - 其他图像：使用 ExifTool 清除

    Args:
        file_path: 文件路径
    """
    orig_atime, orig_mtime = _get_stat(file_path)
    ext = os.path.splitext(file_path)[1].lower()

    if ext in RAW_EXTENSIONS or ext in VIDEO_EXTENSIONS or ext in AUDIO_EXTENSIONS \
            or ext not in PIE_SUPPORTED_EXTENSIONS:
        _run_exiftool(['-GPS*=', '-XMP:GPS*=', '-QuickTime:GPS*=', '-Keys:GPS*=', '-UserData:GPS*='], file_path)
    else:
        temp_path = None
        try:
            temp_path = _make_same_dir_temp(file_path, ext)
            shutil.copy2(file_path, temp_path)
            exif_dict = piexif.load(temp_path)
            exif_dict["GPS"] = {}
            piexif.insert(piexif.dump(exif_dict), temp_path)
            _safe_replace(temp_path, file_path)
            temp_path = None
        except Exception:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
                temp_path = None
            _run_exiftool(['-GPS*=', '-XMP:GPS*=', '-QuickTime:GPS*=', '-Keys:GPS*=', '-UserData:GPS*='], file_path)
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass

    os.utime(file_path, (orig_atime, orig_mtime))


def update_image_date(file_path, new_datetime):
    """将日期信息写入图像文件

    对于 piexif 支持的格式（JPEG/WebP）优先写入三个日期标签
    （DateTimeOriginal、DateTime、DateTimeDigitized），
    其他格式以及 piexif 失败时回退到 ExifTool。

    Args:
        file_path: 图像文件路径
        new_datetime: 新的日期时间值
    """
    orig_atime, orig_mtime = _get_stat(file_path)
    ext = os.path.splitext(file_path)[1].lower()

    if ext not in PIE_SUPPORTED_EXTENSIONS:
        _write_date_with_exiftool(file_path, new_datetime, orig_atime, orig_mtime)
        return

    temp_path = None
    try:
        temp_path = _make_same_dir_temp(file_path, ext)
        shutil.copy2(file_path, temp_path)
        exif_dict = piexif.load(temp_path)

        if 'Exif' not in exif_dict:
            exif_dict['Exif'] = {}
        date_str = new_datetime.strftime('%Y:%m:%d %H:%M:%S').encode('utf-8')
        exif_dict['Exif'][piexif.ExifIFD.DateTimeOriginal] = date_str
        exif_dict['Exif'][piexif.ExifIFD.DateTimeDigitized] = date_str
        exif_dict['0th'][piexif.ImageIFD.DateTime] = date_str

        piexif.insert(piexif.dump(exif_dict), temp_path)
        if os.path.getsize(temp_path) == 0:
            raise Exception(_("写入结果为空文件"))
        try:
            piexif.load(temp_path)
        except Exception:
            raise Exception(_("写入结果EXIF结构无效"))
        _safe_replace(temp_path, file_path)
        temp_path = None
        os.utime(file_path, (orig_atime, orig_mtime))
    except Exception:
        traceback.print_exc()
        _write_date_with_exiftool(file_path, new_datetime, orig_atime, orig_mtime)
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


def _write_date_with_exiftool(file_path, new_datetime, orig_atime, orig_mtime):
    """使用 ExifTool 写入日期的内部函数（piexif 失败时的后备方案）"""
    date_str = new_datetime.strftime('%Y:%m:%d %H:%M:%S')
    args = [f'-DateTimeOriginal={date_str}',
            f'-DateTime={date_str}',
            f'-DateTimeDigitized={date_str}']
    _run_exiftool(args, file_path)
    os.utime(file_path, (orig_atime, orig_mtime))


def update_raw_date(file_path, new_datetime):
    """使用 ExifTool 将日期写入 RAW 文件"""
    orig_atime, orig_mtime = _get_stat(file_path)
    d = new_datetime.strftime("%Y:%m:%d %H:%M:%S")
    args = [f'-DateTimeOriginal={d}', f'-DateTime={d}', f'-CreateDate={d}']
    _run_exiftool(args, file_path)
    os.utime(file_path, (orig_atime, orig_mtime))


def update_video_date(file_path, new_datetime):
    """使用 ExifTool 将日期写入视频文件（尝试多种标签路径）

    注意：传入的 new_datetime 为本地 naive 时间；ExifTool 默认会将
    QuickTime 时间在本地时间与 UTC 之间自动转换，因此读写往返后
    仍得到相同的本地时间。
    """
    orig_atime, orig_mtime = _get_stat(file_path)
    d = new_datetime.strftime("%Y:%m:%d %H:%M:%S")

    methods = [
        [f'-QuickTime:CreateDate={d}', f'-QuickTime:MediaCreateDate={d}'],
        [f'-XMP:CreateDate={d}', f'-XMP:ModifyDate={d}'],
        [f'-CreateDate={d}', f'-MediaCreateDate={d}'],
        [f'-UserData:CreateDate={d}', f'-UserData:ModifyDate={d}'],
    ]

    success = False
    last_error = None
    for method in methods:
        try:
            _run_exiftool(method, file_path)
            success = True
            break
        except Exception as e:
            last_error = e
            traceback.print_exc()
            continue

    if success:
        os.utime(file_path, (orig_atime, orig_mtime))
    else:
        detail = str(last_error) if last_error else ""
        raise Exception(_("所有日期写入方法均失败，不支持的视频文件格式") + (f": {detail}" if detail else ""))


def update_audio_date(file_path, new_datetime):
    """使用 ExifTool 将日期写入音频文件（优先 XMP 标签）"""
    orig_atime, orig_mtime = _get_stat(file_path)
    d = new_datetime.strftime("%Y:%m:%d %H:%M:%S")

    methods = [
        [f'-XMP:DateCreated={d}', f'-XMP:ModifyDate={d}'],
        [f'-QuickTime:CreateDate={d}', f'-QuickTime:MediaCreateDate={d}'],
        [f'-CreateDate={d}', f'-ModifyDate={d}'],
    ]

    success = False
    last_error = None
    for method in methods:
        try:
            _run_exiftool(method, file_path)
            success = True
            break
        except Exception as e:
            last_error = e
            traceback.print_exc()
            continue

    if success:
        os.utime(file_path, (orig_atime, orig_mtime))
    else:
        detail = str(last_error) if last_error else ""
        raise Exception(_("所有日期写入方法均失败，不支持的音频文件格式") + (f": {detail}" if detail else ""))


def clear_audio_date(file_path):
    """清除音频文件中的所有日期标签"""
    orig_atime, orig_mtime = _get_stat(file_path)
    _run_exiftool(['-time:all='], file_path)
    os.utime(file_path, (orig_atime, orig_mtime))


def blank_exif_dates(file_path):
    """使用 ExifTool 清空 EXIF 日期标签

    将 ALLDates 设置为 0001:01:01 00:00:00，
    而非删除标签，以保持 EXIF 结构完整。
    """
    orig_atime, orig_mtime = _get_stat(file_path)

    _run_exiftool(['-AllDates=0001:01:01 00:00:00'], file_path)

    os.utime(file_path, (orig_atime, orig_mtime))


def clear_video_date(file_path):
    """清除视频文件中的所有日期标签"""
    orig_atime, orig_mtime = _get_stat(file_path)
    _run_exiftool(['-time:all='], file_path)
    os.utime(file_path, (orig_atime, orig_mtime))


def extract_exif_gps(file_path):
    """使用 exifread 库从图像文件中提取 GPS 数据

    exifread 库可以处理更广泛的 EXIF 格式。
    坐标从度/分/秒格式转换为十进制度数。

    Args:
        file_path: 文件路径

    Returns:
        tuple: (纬度, 经度, 高度)，失败返回 (None, None, None)
    """
    try:
        with open(file_path, 'rb') as f:
            tags = exifread.process_file(f, details=False)
        return _extract_gps_from_tags(tags)
    except Exception:
        traceback.print_exc()
        return None, None, None


def _rational_to_float(value):
    """将 EXIF 有理数（IFDRational / (num, den) / 数值）转为 float"""
    if value is None:
        return None
    if isinstance(value, (tuple, list)) and len(value) >= 2:
        try:
            num, den = float(value[0]), float(value[1])
            return num / den if den != 0 else None
        except (TypeError, ValueError, ZeroDivisionError):
            return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _dms_to_degrees(value):
    """将 EXIF GPS 的 (度, 分, 秒) 序列转换为十进制度数"""
    try:
        parts = list(value)
        if len(parts) < 3:
            return None
        d = _rational_to_float(parts[0])
        m = _rational_to_float(parts[1])
        s = _rational_to_float(parts[2])
        if d is None or m is None or s is None:
            return None
        return d + m / 60.0 + s / 3600.0
    except (TypeError, ValueError):
        return None


def _ref_to_str(value):
    if isinstance(value, bytes):
        return value.decode('ascii', errors='ignore')
    return str(value)


def extract_pil_gps(file_path):
    """使用 Pillow (PIL) 库从图像文件中提取 GPS 数据

    作为 exifread 的备选方案。兼容 Pillow 较新版本中
    getexif() 返回 (tag, offset) 且 GPSInfo 为 IFD 偏移量的行为。

    Args:
        file_path: 文件路径

    Returns:
        tuple: (纬度, 经度, 高度)，失败返回 (None, None, None)
    """
    try:
        with Image.open(file_path) as img:
            exif_data = img.getexif()
            if not exif_data:
                return None, None, None
            gps_ifd = None
            try:
                gps_ifd = exif_data.get_ifd(0x8825)
            except Exception:
                gps_ifd = None
            if not gps_ifd:
                raw_val = exif_data.get(0x8825)
                if isinstance(raw_val, dict):
                    gps_ifd = raw_val
            if not gps_ifd:
                return None, None, None
            gps_data = {}
            for gt, gv in gps_ifd.items():
                gps_data[GPSTAGS.get(gt, gt)] = gv

            lat = lon = alt = None
            if 'GPSLatitude' in gps_data and 'GPSLongitude' in gps_data:
                lat = _dms_to_degrees(gps_data['GPSLatitude'])
                lon = _dms_to_degrees(gps_data['GPSLongitude'])
                if lat is None or lon is None:
                    return None, None, None
                if _ref_to_str(gps_data.get('GPSLatitudeRef', 'N')).strip().upper().startswith('S'):
                    lat = -lat
                if _ref_to_str(gps_data.get('GPSLongitudeRef', 'E')).strip().upper().startswith('W'):
                    lon = -lon
            if 'GPSAltitude' in gps_data:
                alt = _rational_to_float(gps_data['GPSAltitude'])
                if alt is not None:
                    ref = gps_data.get('GPSAltitudeRef', 0)
                    try:
                        if isinstance(ref, bytes):
                            ref = ref[0] if ref else 0
                        if int(ref) == 1:
                            alt = -alt
                    except (TypeError, ValueError, IndexError):
                        pass
            return lat, lon, alt
    except Exception:
        traceback.print_exc()
    return None, None, None


def extract_metadata_with_exiftool(file_path):
    """使用 ExifTool 从任意媒体文件中提取 GPS 与内嵌日期

    统一处理：
      - GPS：Composite / XMP / QuickTime / Keys / UserData
      - 日期：EXIF / XMP / QuickTime 等内嵌元数据（不包含文件系统时间）

    Args:
        file_path: 文件路径

    Returns:
        tuple: (纬度, 经度, 高度, 本地 naive datetime 或 None)
    """
    available, tool_path = check_exiftool()
    if not available:
        return None, None, None, None

    cmd = [tool_path, '-j', '-G', '-n', file_path]
    try:
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           text=True, timeout=30, startupinfo=get_startupinfo(),
                           errors='replace', env=_exiftool_env())
        if r.returncode != 0 or not r.stdout.strip():
            return None, None, None, None

        data = json.loads(r.stdout)
        if not data:
            return None, None, None, None
        md = data[0]

        lat = lon = alt = None
        if 'Composite:GPSLatitude' in md and 'Composite:GPSLongitude' in md:
            try:
                lat = float(md['Composite:GPSLatitude'])
                lon = float(md['Composite:GPSLongitude'])
            except (TypeError, ValueError):
                lat = lon = None
        if lat is None or lon is None:
            for coord_key in ('QuickTime:GPSCoordinates', 'Keys:GPSCoordinates',
                              'UserData:GPSCoordinates'):
                if coord_key in md:
                    try:
                        parts = re.split(r'[,\s]+', str(md[coord_key]).strip())
                        if len(parts) >= 2:
                            lat, lon = float(parts[0]), float(parts[1])
                            if len(parts) >= 3 and alt is None:
                                try:
                                    alt = float(parts[2])
                                except (TypeError, ValueError):
                                    alt = None
                            break
                    except (TypeError, ValueError):
                        lat = lon = None
        if lat is None or lon is None:
            if 'XMP:GPSLatitude' in md and 'XMP:GPSLongitude' in md:
                try:
                    lat = float(md['XMP:GPSLatitude'])
                    lon = float(md['XMP:GPSLongitude'])
                except (TypeError, ValueError):
                    lat = lon = None
            elif 'EXIF:GPSLatitude' in md and 'EXIF:GPSLongitude' in md:
                try:
                    lat = float(md['EXIF:GPSLatitude'])
                    lon = float(md['EXIF:GPSLongitude'])
                except (TypeError, ValueError):
                    lat = lon = None

        if alt is None:
            for alt_key in ('Composite:GPSAltitude', 'XMP:GPSAltitude',
                            'QuickTime:GPSAltitude', 'EXIF:GPSAltitude'):
                if alt_key in md:
                    try:
                        alt = float(md[alt_key])
                        break
                    except (TypeError, ValueError):
                        continue

        dt = None
        date_keys = (
            'EXIF:DateTimeOriginal', 'XMP:DateTimeOriginal',
            'EXIF:CreateDate', 'EXIF:DateTimeDigitized', 'XMP:CreateDate',
            'XMP:DateCreated', 'QuickTime:CreateDate', 'QuickTime:MediaCreateDate',
            'QuickTime:CreationDate', 'Keys:CreationDate', 'UserData:CreateDate',
        )
        for dtkey in date_keys:
            if dtkey in md and md[dtkey]:
                parsed = parse_video_time(str(md[dtkey]))
                if is_valid_datetime(parsed):
                    dt = parsed
                    break

        return lat, lon, alt, dt
    except Exception:
        traceback.print_exc()
        return None, None, None, None


def extract_gps_with_exiftool(file_path):
    """使用 ExifTool 仅提取 GPS 坐标（返回 纬度, 经度, 高度）"""
    lat, lon, alt, _ = extract_metadata_with_exiftool(file_path)
    return lat, lon, alt


def extract_video_gps_with_exiftool(file_path):
    """使用 ExifTool 从视频文件中提取 GPS 和内嵌时间数据

    Args:
        file_path: 视频文件路径

    Returns:
        tuple: (纬度, 经度, 高度, 本地 naive 时间)，失败返回 (None, None, None, None)
    """
    return extract_metadata_with_exiftool(file_path)
