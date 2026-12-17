"""媒体文件工具函数

提供媒体文件相关的通用功能：
  - 判断文件是否为支持的媒体类型
  - 从文件名中解析日期时间
  - 获取文件的创建日期（跨平台）
  - 获取文件内嵌的拍摄日期（EXIF/QuickTime/其他元数据）
  - 获取文件的最佳可用日期时间（含文件系统时间回退）
"""

import platform
import re
import traceback
from datetime import datetime
from pathlib import Path

from config import (
    ALL_MEDIA_EXTENSIONS, DATETIME_PATTERNS, IMAGE_EXTENSIONS,
    RAW_EXTENSIONS, VIDEO_EXTENSIONS, AUDIO_EXTENSIONS,
)
from utils.datetime_utils import is_valid_datetime
from utils.exif_utils import (
    read_exif_datetime, read_quicktime_datetime,
    extract_metadata_with_exiftool,
)


def is_media_file(file_path):
    """检查文件是否为支持的媒体类型

    Args:
        file_path: 文件路径

    Returns:
        bool: 是否支持的媒体文件
    """
    return Path(file_path).suffix.lower() in ALL_MEDIA_EXTENSIONS


def parse_datetime_from_filename(filename):
    """从文件名中解析日期时间

    使用配置文件中定义的正则表达式模式（带字段顺序）进行匹配。
    支持多种常见命名格式，如 YYYY-MM-DD_HH-MM-SS、YYYYMMDD_HHMMSS、
    HH-MM-SS_YYYY-MM-DD 等。

    Args:
        filename: 文件名（带扩展名）

    Returns:
        datetime or None: 解析成功返回 datetime 对象，失败返回 None
    """
    if not filename:
        return None
    # 去掉文件扩展名，只解析文件名的 stem 部分
    name_without_ext = Path(filename).stem
    for entry in DATETIME_PATTERNS:
        if isinstance(entry, (tuple, list)):
            pattern, order = entry
        else:
            pattern = entry
            order = None
        match = re.search(pattern, name_without_ext)
        if not match:
            continue
        groups = match.groups()
        try:
            if order is None:
                if len(groups) == 6:
                    order = ('year', 'month', 'day', 'hour', 'minute', 'second')
                elif len(groups) == 3:
                    order = ('year', 'month', 'day')
                else:
                    continue
            if len(groups) != len(order):
                continue
            values = {field: int(val) for field, val in zip(order, groups)}
            return datetime(**values)
        except (ValueError, TypeError):
            continue  # 无效日期跳过当前模式
    return None


QUICKTIME_EXTENSIONS = frozenset({'.mov', '.mp4', '.m4v'})


def get_file_creation_datetime(file_path):
    """从操作系统元数据获取文件创建日期

    不同平台的文件创建时间获取方式不同：
      - macOS/BSD: st_birthtime（真正的创建时间）
      - Windows: st_ctime（文件创建时间）
      - Linux: 没有可移植的创建时间 API，返回 None

    Args:
        file_path: 文件路径（Path 对象）

    Returns:
        datetime or None
    """
    try:
        stat_result = Path(file_path).stat()
        if hasattr(stat_result, 'st_birthtime') and stat_result.st_birthtime is not None:
            return datetime.fromtimestamp(stat_result.st_birthtime)
        if platform.system() == 'Windows':
            return datetime.fromtimestamp(stat_result.st_ctime)
    except (OSError, AttributeError, ValueError, OverflowError):
        traceback.print_exc()
    return None


def get_embedded_media_datetime(file_path):
    """获取文件内嵌的拍摄日期（不包含文件系统时间回退）

    优先级：
      1. EXIF 拍摄日期（图像/RAW，WebP/HEIC 通过 ExifTool 读取）
      2. QuickTime 创建日期（MOV/MP4/M4V 二进制 mvhd）
      3. 其他内嵌元数据日期（视频/音频，通过 ExifTool 读取）

    Args:
        file_path: 文件路径

    Returns:
        datetime or None: 本地 naive 时间；文件不存在或无内嵌日期返回 None
    """
    file_path = Path(file_path)
    if not file_path.exists():
        return None
    ext = file_path.suffix.lower()

    if ext in IMAGE_EXTENSIONS or ext in RAW_EXTENSIONS:
        dt = read_exif_datetime(file_path)
        if is_valid_datetime(dt):
            return dt
        # 图像文件不继续调用 ExifTool（成本高），WebP/HEIC 已在 read_exif_datetime 内处理
        return None

    if ext in QUICKTIME_EXTENSIONS:
        dt = read_quicktime_datetime(file_path)
        if is_valid_datetime(dt):
            return dt

    if ext in VIDEO_EXTENSIONS or ext in AUDIO_EXTENSIONS or ext in QUICKTIME_EXTENSIONS:
        _, _, _, dt = extract_metadata_with_exiftool(file_path)
        if is_valid_datetime(dt):
            return dt
    return None


def get_existing_datetime(file_path):
    """获取文件的最佳可用日期时间（含文件系统时间回退）

    优先级（从高到低）：
      1. EXIF 拍摄日期（适用于图像文件）
      2. QuickTime 创建日期（适用于 MOV/MP4 视频）
      3. 其他内嵌元数据日期
      4. 文件系统创建时间
      5. 文件系统修改时间

    注意：如果业务上只关心“拍摄日期”，应使用 get_embedded_media_datetime，
    避免把文件创建/修改时间误当作拍摄时间。

    Args:
        file_path: 文件路径

    Returns:
        datetime or None
    """
    file_path = Path(file_path)
    if not file_path.exists():
        return None

    dt = get_embedded_media_datetime(file_path)
    if is_valid_datetime(dt):
        return dt

    # 文件系统创建时间
    dt = get_file_creation_datetime(file_path)
    if is_valid_datetime(dt):
        return dt

    # 文件系统修改时间
    try:
        return datetime.fromtimestamp(file_path.stat().st_mtime)
    except (OSError, ValueError, OverflowError):
        return None
