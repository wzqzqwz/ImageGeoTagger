"""媒体文件扫描器 - 扫描文件夹并提取元数据

负责递归扫描文件夹，查找媒体文件和 GPX 轨迹文件，
使用多线程并行提取文件的 EXIF/GPS 元数据，
并根据是否有 GPS 信息将文件分类到两个列表中。
"""

import os
import threading
from datetime import datetime
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

from config import (
    VIDEO_EXTENSIONS, AUDIO_EXTENSIONS, ALL_MEDIA_EXTENSIONS, RAW_EXTENSIONS,
    PIE_SUPPORTED_EXTENSIONS, EXIFTOOL_XMP_GPS_EXTENSIONS,
)
from utils.exif_utils import (
    extract_exif_metadata, extract_pil_gps, extract_video_gps_with_exiftool,
    extract_raw_gps_with_exiftool, extract_media_datetime_exiftool,
    extract_image_gps_with_exiftool, extract_audio_metadata_with_exiftool,
    jpeg_has_xmp,
)
from utils.gpx_utils import parse_gpx_file
from utils.media_utils import get_file_creation_datetime
from models.media_file import MediaFileInfo
from models.gps_data import GpsPoint
from utils.logging_utils import log_exc, log_warning
from utils.i18n import _


def _sort_key(x):
    """按拍摄时间排序的键：带时区的值统一转本地 naive 再比较

    归一化基准与 utils.datetime_utils.to_local_naive 一致；此处额外将
    无日期值/异常值兜底为 datetime.min，以满足排序键必须可比较的需求。
    """
    dt = x.dt if x.dt else datetime.min
    if dt.tzinfo is not None:
        try:
            dt = dt.astimezone().replace(tzinfo=None)
        except Exception:
            dt = datetime.min
    return dt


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
        only_process_with_date: 如果为 True，只处理有 EXIF 日期的文件
        log_callback: 日志回调函数(文件名)，每次处理一个文件时调用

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
    # onerror 只统计无法访问的目录（跳过继续遍历），最后汇总一条日志，
    # 避免每个无权限子目录都打一条日志刷屏；单个目录不可访问
    # 不应中断整个扫描导致文件/轨迹漏扫
    walk_errors = [0]

    def _on_walk_error(exc):
        walk_errors[0] += 1

    try:
        if not os.path.isdir(folder_path):
            return [], [], [], 0, 0
        for r, dirs, fs in os.walk(folder_path, onerror=_on_walk_error):
            # 跳过隐藏子目录（.Trashes/.Spotlight-V100/.fseventsd 等系统目录）：
            # 隐藏目录里的普通命名媒体文件（如已删除的 IMG_0001.jpg）不应
            # 被纳入扫描，否则后续处理会改写废纸篓/系统目录中的文件
            dirs[:] = [d for d in dirs if not d.startswith('.')]
            for f in fs:
                # 跳过隐藏文件：本程序的写前备份（.igt_bak_*）与临时副本
                # （.igt_tmp_*）保留媒体扩展名，不跳过会被当作新照片重复
                # 处理；macOS AppleDouble（._*）等系统隐藏文件同理
                if f.startswith('.'):
                    continue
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
        if walk_errors[0]:
            log_warning(
                _("扫描时无法访问 {0} 个目录，已跳过").format(walk_errors[0]))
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
    done = 0

    def _drain(pending):
        """处理一批已完成的 future，并清空 pending 以便继续分块提交"""
        nonlocal skipped_count, done, _last_log_pct
        for fut in as_completed(pending):
            pending.pop(fut, None)
            done += 1
            try:
                info = fut.result()
                # 如果设置了只处理有日期的文件，跳过无日期的。
                # 清空日期后的图像经 blank_exif_dates 写入 0001:01:01 哨兵，
                # 回读为 datetime.min（非 None）；与清空后的视频/音频（回读
                # None）保持一致，哨兵日期同样视为无有效日期跳过。
                if only_process_with_date and (
                        info.dt is None or info.dt == datetime.min):
                    skipped_count += 1
                # 根据是否有 GPS 信息分类
                elif info.latitude is not None and info.longitude is not None:
                    a_list.append(info)
                else:
                    b_list.append(info)
            except Exception:
                log_exc()
            # 无论正常处理、跳过还是提取异常，都要推进进度/日志回调：
            # 旧实现跳过/异常分支提前 continue，末尾连续跳过时进度条会停在
            # <100%（例如最后 9 个文件被跳过），日志也不刷新
            pct = int(done / total * 100)
            if progress_callback and (done % 10 == 0 or done == total):
                progress_callback(pct)
            if log_callback:
                with _log_lock:
                    if pct > _last_log_pct:
                        _last_log_pct = pct
                        log_callback(done, total)

    with ThreadPoolExecutor(max_workers=min(32, (os.cpu_count() or 4) * 2)) as pool:
        # 分块提交，避免超大目录一次性持有全部 Future 对象导致内存峰值
        # （与 date_tab._scan_thread 的分块策略一致）
        pending = {}
        for p in files:
            pending[pool.submit(_extract_file_info, p, only_process_with_date)] = p
            if len(pending) >= 500:
                _drain(pending)
        if pending:
            _drain(pending)

    # 按拍摄时间排序两个列表（带时区值统一转本地 naive 再比较，
    # 与 geo_processor 的匹配基准一致，避免 aware/naive 混比抛 TypeError）
    a_list.sort(key=_sort_key)
    b_list.sort(key=_sort_key)

    return a_list, b_list, gps_data, total, skipped_count


def _extract_file_info(file_path, only_process_with_date=False):
    """提取单个文件的元数据

    根据文件类型选择不同的提取策略：
      - 视频文件：使用 ExifTool 提取 GPS 和时间
      - 图像文件：先用 exifread 库，失败则用 Pillow 库
      - 如果都没有日期信息，回退到文件修改时间

    Args:
        file_path: 文件路径
        only_process_with_date: 是否只处理有日期的文件

    Returns:
        MediaFileInfo 对象
    """
    ext = os.path.splitext(file_path)[1].lower()
    info = MediaFileInfo(file_path)

    if ext not in ALL_MEDIA_EXTENSIONS:
        return info

    # 音频文件：始终用 ExifTool 一次读取容器日期与 XMP/QuickTime GPS，
    # 与视频/图像分支保持一致（音频 GPS 经 XMP 写入，容器日期在 QuickTime/
    # ID3/Vorbis；若跳过读取，编辑位置或写入日期后重扫会「丢失」元数据）。
    # 仅在未启用「只处理有原始日期的文件」且容器内无日期时回退文件系统时间。
    if ext in AUDIO_EXTENSIONS:
        lat, lon, alt, dt = extract_audio_metadata_with_exiftool(file_path)
        info.latitude = lat
        info.longitude = lon
        info.altitude = alt
        if dt:
            info.dt = dt
        elif not only_process_with_date:
            dt = get_file_creation_datetime(Path(file_path))
            if not dt:
                try:
                    dt = datetime.fromtimestamp(os.path.getmtime(file_path))
                except Exception:
                    dt = None
            info.dt = dt
        return info

    # 视频文件 - 使用 ExifTool 提取（音频没有标准 EXIF/PIL 可读，
    # 走图像路径会导致 exifread 与 PIL 对每个音频文件抛异常刷屏）
    if ext in VIDEO_EXTENSIONS:
        lat, lon, alt, dt = extract_video_gps_with_exiftool(file_path)
        info.latitude = lat
        info.longitude = lon
        info.altitude = alt
        if dt:
            info.dt = dt
        elif not only_process_with_date:
            # 仅当未启用"只处理有日期的文件"时才回退到文件系统创建时间，
            # 否则该选项对视频无效（创建时间几乎总是存在）。
            # 与音频/图像分支一致：平台不提供创建时间（Linux 无 st_birthtime）
            # 时再回退文件修改时间，避免同一批无容器日期的媒体行为不一致
            dt = get_file_creation_datetime(Path(file_path))
            if not dt:
                try:
                    dt = datetime.fromtimestamp(os.path.getmtime(file_path))
                except Exception:
                    dt = None
            info.dt = dt
        return info

    # 图像文件 - 一次解析 EXIF 同时提取日期与 GPS（避免对同一文件重复解析）
    dt, lat, lon, alt = extract_exif_metadata(file_path)
    info.dt = dt

    if lat is not None and lon is not None:
        info.latitude = lat
        info.longitude = lon
        info.altitude = alt
    else:
        lat, lon, alt = extract_pil_gps(file_path)
        info.latitude = lat
        info.longitude = lon
        info.altitude = alt

    # RAW 文件采用 XMP sidecar 写入策略时，GPS 存在 <file>.xmp 中，
    # exifread/PIL 读不到；此处用 ExifTool 补读 sidecar（sidecar 不存在
    # 时内部会短路，避免为无 GPS 的 RAW 启动 ExifTool 子进程）
    if info.latitude is None and info.longitude is None and ext in RAW_EXTENSIONS:
        lat, lon, alt = extract_raw_gps_with_exiftool(file_path)
        if lat is not None and lon is not None:
            info.latitude = lat
            info.longitude = lon
            info.altitude = alt

    # JPEG 仅在确实含有 XMP APP1 段且 EXIF/Pillow 未读到日期或 GPS 时才
    # 补读 ExifTool（仅含 XMP 元数据的 JPEG 也能被扫描识别）；普通无 XMP 的
    # JPEG 不产生额外 ExifTool 调用，保持快路径
    has_xmp = False
    if ext in PIE_SUPPORTED_EXTENSIONS and (
            info.dt is None
            or (info.latitude is None and info.longitude is None)):
        has_xmp = jpeg_has_xmp(file_path)

    # WebP/HEIC/GIF/BMP 以及 exifread 读不到日期的 RAW（CR3/RAF 等）：
    # 用 ExifTool 补读拍摄日期（与日期页/日期处理服务的判定保持一致），
    # 避免时间匹配把文件修改时间当成拍摄时间，或「只处理有日期」时被误跳过。
    if info.dt is None and (ext not in PIE_SUPPORTED_EXTENSIONS or has_xmp):
        et_dt = extract_media_datetime_exiftool(file_path)
        if et_dt is not None:
            info.dt = et_dt

    # GIF/BMP 等无标准 EXIF 容器的图像：写入的 GPS 落在 XMP 组，exifread 与
    # Pillow 都读不到；用 ExifTool 读取 EXIF:/XMP:/Composite: GPS 键回读，
    # 保证写入成功即可被重新扫描识别（否则位置信息重扫后消失）
    if (info.latitude is None and info.longitude is None
            and (ext in EXIFTOOL_XMP_GPS_EXTENSIONS or has_xmp)):
        et_lat, et_lon, et_alt = extract_image_gps_with_exiftool(file_path)
        if et_lat is not None and et_lon is not None:
            info.latitude = et_lat
            info.longitude = et_lon
            info.altitude = et_alt

    # 如果仍然没有日期信息，使用文件修改时间作为备选
    # 但仅在只处理有日期的模式关闭时使用
    if info.dt is None and not only_process_with_date:
        try:
            info.dt = datetime.fromtimestamp(os.path.getmtime(file_path))
        except Exception:
            info.dt = None

    return info



