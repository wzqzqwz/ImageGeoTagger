"""扫描结果导入/导出服务（地理位置处理页）

将「提取图像信息」阶段得到的结果（文件拍摄日期、GPS、分类与 GPX 轨迹点）
保存为扫描结果文件（扩展名 .igtscan，JSON 内容），之后可在同一页导入，
跳过对大量文件的重复扫描/元数据提取，尤其适用于网络盘或大批量文件场景。

格式（version 1）：
    {
      "format": "imagegeotagger-scan-result",
      "version": 1,
      "created_at": "2027-01-01T09:44:03",
      "source_folder": "/path/to/folder",
      "only_process_with_date": false,
      "files_with_location": [
        {"path": ..., "filename": ..., "datetime": ISO 或 null,
         "latitude": ..., "longitude": ..., "altitude": ..., "file_size": ...}
      ],
      "files_without_location": [...],
      "gps_track_data": [
        {"datetime": ISO 或 null, "latitude": ..., "longitude": ...,
         "altitude": ..., "source": "GPX", "source_file": ...}
      ]
    }
"""

import json
import math
import os
from datetime import datetime

from models.gps_data import GpsPoint
from models.media_file import MediaFileInfo
from services.media_scanner import _sort_key
from utils.datetime_utils import parse_any_datetime
from utils.i18n import _

SCAN_RESULT_FORMAT = 'imagegeotagger-scan-result'
SCAN_RESULT_VERSION = 1


class ScanResultError(ValueError):
    """扫描结果文件内容无效/损坏时抛出（面向用户的本地化原因）。"""

    def __init__(self, message):
        super().__init__(message)
        self.user_message = message


def _invalid_format_error():
    return ScanResultError(_("扫描结果文件格式无效或已损坏"))


def _get_val(item, key, default=None):
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def _get_point_val(point, key, default=None):
    if isinstance(point, dict):
        return point.get(key, default)
    # GpsPoint 的时间字段名是 timestamp（而非 datetime）
    if key == 'datetime' and not hasattr(point, 'datetime') and hasattr(point, 'timestamp'):
        return getattr(point, 'timestamp', default)
    return getattr(point, key, default)


def _iso_time(value):
    """datetime/字符串时间转 ISO 字符串；None 与 datetime.min 哨兵写为 null"""
    if value is None or value == datetime.min:
        return None
    iso = getattr(value, 'isoformat', None)
    if callable(iso):
        try:
            return iso()
        except Exception:
            return None
    return value if isinstance(value, str) else str(value)


def _finite_number(value):
    """仅保留有限数值；NaN/Inf/非数值转为 None，避免写入非法 JSON 数值"""
    if value is None or isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    if not math.isfinite(float(value)):
        return None
    return value


def _serialize_file(item):
    path = _get_val(item, 'path', '') or ''
    filename = _get_val(item, 'filename', '') or ''
    if not filename and path:
        filename = os.path.basename(path)
    return {
        'filename': filename,
        'path': path,
        'datetime': _iso_time(_get_val(item, 'dt')),
        'latitude': _finite_number(_get_val(item, 'latitude')),
        'longitude': _finite_number(_get_val(item, 'longitude')),
        'altitude': _finite_number(_get_val(item, 'altitude')),
        'file_size': _finite_number(_get_val(item, 'file_size')),
    }


def _serialize_point(point):
    return {
        'datetime': _iso_time(_get_point_val(point, 'datetime')),
        'latitude': _finite_number(_get_point_val(point, 'latitude')),
        'longitude': _finite_number(_get_point_val(point, 'longitude')),
        'altitude': _finite_number(_get_point_val(point, 'altitude')),
        'source': _get_point_val(point, 'source') or 'GPX',
        'source_file': _get_point_val(point, 'source_file'),
    }


def export_scan_result(filepath, a_list, b_list, gps_data,
                       source_folder=None, only_process_with_date=None):
    """把当前提取/处理结果写入扫描结果文件（JSON）。

    Args:
        filepath: 目标文件路径（建议扩展名 .igtscan）
        a_list: 有位置信息的 MediaFileInfo 列表
        b_list: 没有位置信息的 MediaFileInfo 列表
        gps_data: GpsPoint/轨迹点字典列表
        source_folder: 扫描来源文件夹（可选，仅作记录）
        only_process_with_date: 提取时「只处理有原始日期的文件」选项（可选）
    """
    data = {
        'format': SCAN_RESULT_FORMAT,
        'version': SCAN_RESULT_VERSION,
        'created_at': datetime.now().isoformat(timespec='seconds'),
        'source_folder': source_folder or '',
        'only_process_with_date': (
            bool(only_process_with_date)
            if only_process_with_date is not None else None),
        'files_with_location': [_serialize_file(i) for i in (a_list or [])],
        'files_without_location': [_serialize_file(i) for i in (b_list or [])],
        'gps_track_data': [_serialize_point(p) for p in (gps_data or [])],
    }
    with open(filepath, 'w', encoding='utf-8', newline='') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def _parse_optional_number(value, min_value=None, max_value=None):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _invalid_format_error()
    number = float(value)
    if not math.isfinite(number):
        raise _invalid_format_error()
    if min_value is not None and number < min_value:
        raise _invalid_format_error()
    if max_value is not None and number > max_value:
        raise _invalid_format_error()
    return number


def _parse_file_record(rec):
    if not isinstance(rec, dict):
        raise _invalid_format_error()
    path = rec.get('path')
    if not isinstance(path, str) or not path.strip():
        raise _invalid_format_error()
    filename = rec.get('filename')
    if not isinstance(filename, str) or not filename:
        filename = os.path.basename(path)
    raw_dt = rec.get('datetime')
    if raw_dt is None:
        dt = None
    else:
        dt = parse_any_datetime(raw_dt)
        if dt is None:
            raise _invalid_format_error()
    lat = _parse_optional_number(rec.get('latitude'), -90.0, 90.0)
    lon = _parse_optional_number(rec.get('longitude'), -180.0, 180.0)
    alt = _parse_optional_number(rec.get('altitude'))
    file_size = _parse_optional_number(rec.get('file_size'), 0)
    if file_size is not None:
        file_size = int(file_size)
    # file_size=None 时不能走 MediaFileInfo.__init__ 的默认 getsize 分支，
    # 否则导入万级网络盘文件时每个文件都会 stat 一次，失去导入加速的意义
    info = MediaFileInfo(
        path, filename=filename, datetime_val=dt,
        latitude=lat, longitude=lon, altitude=alt,
        file_size=0 if file_size is None else file_size)
    if file_size is None:
        info.file_size = None
    return info


def _parse_point_record(rec):
    if not isinstance(rec, dict):
        raise _invalid_format_error()
    lat = _parse_optional_number(rec.get('latitude'), -90.0, 90.0)
    lon = _parse_optional_number(rec.get('longitude'), -180.0, 180.0)
    if lat is None or lon is None:
        raise _invalid_format_error()
    raw_dt = rec.get('datetime')
    if raw_dt is None:
        dt = None
    else:
        dt = parse_any_datetime(raw_dt)
        if dt is None:
            raise _invalid_format_error()
    alt = _parse_optional_number(rec.get('altitude'))
    source = rec.get('source')
    if not isinstance(source, str) or not source:
        source = 'GPX'
    source_file = rec.get('source_file')
    if not isinstance(source_file, str):
        source_file = None
    try:
        return GpsPoint(
            datetime_val=dt, latitude=lat, longitude=lon,
            altitude=alt, source=source, source_file=source_file)
    except ValueError:
        raise _invalid_format_error()


def load_scan_result(filepath):
    """读取并校验扫描结果文件。

    Returns:
        tuple: (a_list, b_list, gps_data, meta)
            a_list/b_list: MediaFileInfo 列表（按实际是否有经纬度分类并排序）
            gps_data: GpsPoint 列表
            meta: {'source_folder', 'created_at', 'only_process_with_date'}

    Raises:
        FileNotFoundError / OSError: 文件不可读
        ScanResultError: 内容不是有效的扫描结果文件
    """
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise _invalid_format_error()

    if not isinstance(data, dict) or data.get('format') != SCAN_RESULT_FORMAT:
        raise _invalid_format_error()
    version = data.get('version')
    if isinstance(version, bool) or not isinstance(version, int):
        raise _invalid_format_error()
    if version != SCAN_RESULT_VERSION:
        raise ScanResultError(
            _("扫描结果文件版本不受支持: ") + str(version))

    a_list = []
    b_list = []
    gps_data = []
    for key in ('files_with_location', 'files_without_location'):
        items = data.get(key)
        if items is None:
            continue
        if not isinstance(items, list):
            raise _invalid_format_error()
        for rec in items:
            info = _parse_file_record(rec)
            # 以实际是否具备经纬度分类，与 scan_folder 的分类规则保持一致
            if info.latitude is not None and info.longitude is not None:
                a_list.append(info)
            else:
                b_list.append(info)

    points = data.get('gps_track_data')
    if points is not None:
        if not isinstance(points, list):
            raise _invalid_format_error()
        for rec in points:
            gps_data.append(_parse_point_record(rec))

    if not a_list and not b_list and not gps_data:
        raise ScanResultError(_("扫描结果文件中没有可导入的数据"))

    a_list.sort(key=_sort_key)
    b_list.sort(key=_sort_key)

    meta = {
        'source_folder': data.get('source_folder') if isinstance(
            data.get('source_folder'), str) else '',
        'created_at': data.get('created_at') if isinstance(
            data.get('created_at'), str) else '',
        'only_process_with_date': data.get('only_process_with_date')
        if isinstance(data.get('only_process_with_date'), bool) else None,
    }
    return a_list, b_list, gps_data, meta
