"""媒体文件扫描器 - 扫描文件夹并提取元数据

负责递归扫描文件夹，查找媒体文件和 GPX 轨迹文件，
使用多线程并行提取文件的 EXIF/GPS 元数据，
并根据是否有 GPS 信息将文件分类到两个列表中。
"""

import os
import threading
import traceback
from datetime import datetime
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

from config import (
    VIDEO_EXTENSIONS, AUDIO_EXTENSIONS, ALL_MEDIA_EXTENSIONS,
)
from utils.exif_utils import (
    extract_pil_gps, extract_video_gps_with_exiftool,
    extract_metadata_with_exiftool, read_image_metadata,
)
from utils.datetime_utils import is_valid_datetime, datetime_sort_key
from utils.gpx_utils import parse_gpx_file
from utils.media_utils import get_file_creation_datetime
from models.media_file import MediaFileInfo
from models.gps_data import GpsPoint


def _fallback_file_datetime(file_path):
    """文件系统时间回退：优先创建时间，其次修改时间"""
    dt = get_file_creation_datetime(Path(file_path))
    if is_valid_datetime(dt):
        return dt
    try:
        return datetime.fromtimestamp(os.path.getmtime(file_path))
    except (OSError, ValueError, OverflowError):
        return None


def scan_folder(folder_path, progress_callback=None, only_process_with_date=False,
                log_callback=None):
    """扫描文件夹中的媒体文件和 GPX 文件

    执行三个步骤：
      1. 查找并解析所有 .gpx 轨迹文件
      2. 查找所有支持的媒体文件
      3. 多线程提取每个文件的元数据并分类

    Args:
        folder_path: 要扫描的文件夹路径
        progress_callback: 进度回调函数(百分比)
        only_process_with_date: 如果为 True，只处理有内嵌日期的文件
        log_callback: 日志回调函数(已处理数, 总数)，每处理一部分文件时调用

    Returns:
        tuple: (a_list, b_list, gps_data, total, skipped_count)
            a_list: 有 GPS 信息的文件列表
            b_list: 没有 GPS 信息的文件列表
            gps_data: GPX 轨迹点列表
            total: 扫描的文件总数
            skipped_count: 跳过的文件数（仅 only_process_with_date 时有效）
    """
    gps_data = []
    files = []

    # 合并遍历：一次 os.walk 同时收集 GPX 和媒体文件
    try:
        for r, _, fs in os.walk(folder_path):
            for f in fs:
                ext = os.path.splitext(f)[1].lower()
                if ext == '.gpx':
                    gpx_path = os.path.join(r, f)
                    points = parse_gpx_file(gpx_path)
                    for p in points:
                        gps_data.append(GpsPoint(
                            datetime_val=p['datetime'],
                            latitude=p['latitude'],
                            longitude=p['longitude'],
                            altitude=p['altitude'],
                            source=p.get('source', 'GPX'),
                            source_file=p.get('source_file'),
                        ))
                elif ext in ALL_MEDIA_EXTENSIONS:
                    files.append(os.path.join(r, f))
    except PermissionError:
        pass

    if not files:
        return [], [], gps_data, 0, 0

    # 第三步：使用多线程并行提取文件元数据
    a_list = []
    b_list = []
    total = len(files)
    skipped_count = 0

    # 线程数设为 CPU 核心数的 2 倍，最大 32
    _last_log_pct = -1
    _log_lock = threading.Lock()
    with ThreadPoolExecutor(max_workers=min(32, (os.cpu_count() or 4) * 2)) as pool:
        futs = {pool.submit(_extract_file_info, p, only_process_with_date): p for p in files}
        done = 0
        for fut in as_completed(futs):
            file_path = futs[fut]
            try:
                info = fut.result()
            except Exception:
                traceback.print_exc()
                # 单个文件解析异常不应导致文件被静默丢弃
                info = MediaFileInfo(file_path)
            # 如果设置了只处理有日期的文件，跳过无日期的
            if only_process_with_date and not is_valid_datetime(info.dt):
                skipped_count += 1
                done += 1
                pct = int(done / total * 100)
                if progress_callback and (done % 10 == 0 or done == total):
                    progress_callback(pct)
                if log_callback:
                    with _log_lock:
                        if pct > _last_log_pct:
                            _last_log_pct = pct
                            log_callback(done, total)
                continue
            # 根据是否有 GPS 信息分类
            if info.latitude is not None and info.longitude is not None:
                a_list.append(info)
            else:
                b_list.append(info)
            done += 1
            pct = int(done / total * 100)
            if progress_callback and (done % 10 == 0 or done == total):
                progress_callback(pct)
            if log_callback:
                with _log_lock:
                    if pct > _last_log_pct:
                        _last_log_pct = pct
                        log_callback(done, total)

    # 按拍摄时间排序两个列表（统一时区，无日期排在最前）
    a_list.sort(key=lambda x: datetime_sort_key(x.dt))
    b_list.sort(key=lambda x: datetime_sort_key(x.dt))

    return a_list, b_list, gps_data, total, skipped_count


def _extract_file_info(file_path, only_process_with_date=False):
    """提取单个文件的元数据

    根据文件类型选择不同的提取策略：
      - 视频文件：使用 ExifTool 提取 GPS 和内嵌时间
      - 音频文件：使用 ExifTool 提取 GPS 和内嵌时间
      - 图像文件：先用 exifread 库，失败则用 Pillow 库，
        WebP/HEIC/HEIF 再回退到 ExifTool
      - 如果都没有日期信息且未开启 only_process_with_date，回退到文件系统时间

    任何异常都会被捕获，保证始终返回 MediaFileInfo 对象。

    Args:
        file_path: 文件路径
        only_process_with_date: 是否只处理有内嵌日期的文件

    Returns:
        MediaFileInfo 对象
    """
    ext = os.path.splitext(file_path)[1].lower()
    info = MediaFileInfo(file_path)

    if ext not in ALL_MEDIA_EXTENSIONS:
        return info

    try:
        if ext in VIDEO_EXTENSIONS:
            lat, lon, alt, dt = extract_video_gps_with_exiftool(file_path)
            info.latitude, info.longitude, info.altitude = lat, lon, alt
            if is_valid_datetime(dt):
                info.dt = dt
            elif not only_process_with_date:
                info.dt = _fallback_file_datetime(file_path)
            return info

        if ext in AUDIO_EXTENSIONS:
            lat, lon, alt, dt = extract_metadata_with_exiftool(file_path)
            info.latitude, info.longitude, info.altitude = lat, lon, alt
            if is_valid_datetime(dt):
                info.dt = dt
            elif not only_process_with_date:
                info.dt = _fallback_file_datetime(file_path)
            return info

        # 图像/RAW 文件 - 单次 exifread 解析同时读取日期与 GPS（WebP/HEIC 内部回退 ExifTool）
        dt, lat, lon, alt = read_image_metadata(file_path)
        info.dt = dt if is_valid_datetime(dt) else None

        if lat is None or lon is None:
            lat, lon, alt = extract_pil_gps(file_path)
        if lat is not None and lon is not None:
            info.latitude = lat
            info.longitude = lon
            info.altitude = alt

        # 如果仍然没有日期信息，使用文件系统时间作为备选（仅非“只处理有日期”模式）
        if not is_valid_datetime(info.dt) and not only_process_with_date:
            info.dt = _fallback_file_datetime(file_path)
    except Exception:
        traceback.print_exc()

    return info
