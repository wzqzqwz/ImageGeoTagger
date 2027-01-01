"""扫描结果导入/导出服务（地理位置处理页与日期处理页）

地理位置页：将「提取图像信息」阶段得到的结果（文件拍摄日期、GPS、分类与
GPX 轨迹点）保存为扫描结果文件（扩展名 .igtscan，JSON 内容），之后可在
同一页导入，跳过对大量文件的重复扫描/元数据提取，尤其适用于网络盘或大批量
文件场景。

日期页：使用独立的 ``imagegeotagger-date-scan-result`` 格式标识保存逐文件的
``original_date``（EXIF/元数据拍摄日期）、``new_date``（文件名解析日期）、
文件大小、读取失败占位标记以及 ``manual_edit_date``/``manual_rename``/``status``；
同时保存导出时的操作模式/跳过选项/重命名前后缀（``operation_mode``、
``skip_files_with_date``、``skip_existing``、``rename_prefix``、``rename_suffix``，
旧文件可缺省为 null），导入时据此恢复扫描时的界面设置并按该设置重算状态，
避免用当前默认模式重算导致状态列/新文件名与导出结果不一致。导入时不逐文件
stat/读 EXIF，也不枚举原扫描目录列目录，而是在内存按记录文件名构造 provisional
临时预览索引（完整 sidecar/快照外冲突由 worker 实时检查与防覆盖兜底），手动编辑/
重命名记录保留手动标记与状态以免被自动覆盖。两类 .igtscan 通过 format 字段严格区分，
互不混用，避免把仅含日期语义的文件误当 GPS 扫描结果导入。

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
import ntpath
import os
import posixpath
import re
import unicodedata
import tempfile
from datetime import datetime

from models.gps_data import GpsPoint
from models.media_file import FileStatus, MediaFileInfo
from services.media_scanner import _sort_key
from utils.datetime_utils import parse_any_datetime
from utils.i18n import _
from utils.logging_utils import log_warning

SCAN_RESULT_FORMAT = 'imagegeotagger-scan-result'
DATE_SCAN_RESULT_FORMAT = 'imagegeotagger-date-scan-result'
SCAN_RESULT_VERSION = 1

SCAN_KIND_GEO = 'geo'
SCAN_KIND_DATE = 'date'
# 两个导出器都把 format 作为 JSON 第一个字段写出，主线程只需读头部少量字符
_FORMAT_HEAD_CHARS = 8192
_FORMAT_HEAD_RE = re.compile(
    r'"format"\s*:\s*"(' + re.escape(SCAN_RESULT_FORMAT) + '|'
    + re.escape(DATE_SCAN_RESULT_FORMAT) + r')"')


class ScanResultError(ValueError):
    """扫描结果文件内容无效/损坏时抛出（面向用户的本地化原因）。"""

    def __init__(self, message):
        super().__init__(message)
        self.user_message = message


def detect_scan_result_kind(filepath):
    """探测 .igtscan 文件属于哪个标签页（'geo' / 'date' / None）。

    只读文件头部少量文本并按精确格式字面量匹配（两个导出器均把 format 放在
    首字段），避免在 UI 主线程对网络盘大文件全量 json.load 并与后台 loader
    重复解析。若 format 不在头部、文件不可读或非本程序已知格式，返回 None
    （交由后台正式 load_* 报告具体错误或给出跨标签适用说明），绝不抛异常。
    """
    if not filepath:
        return None
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            head = f.read(_FORMAT_HEAD_CHARS)
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    m = _FORMAT_HEAD_RE.search(head)
    if not m:
        return None
    fmt = m.group(1)
    if fmt == SCAN_RESULT_FORMAT:
        return SCAN_KIND_GEO
    if fmt == DATE_SCAN_RESULT_FORMAT:
        return SCAN_KIND_DATE
    return None


def _basename_of(path):
    """取文件路径的 basename（忽略外部文件可能不一致的 filename 字段）

    同时兼容 '/' 与 '\\' 分隔符：Windows 导出的 .igtscan（反斜杠路径）在
    macOS/Linux 导入时，posixpath.basename 不会把 '\\' 当路径分隔符，会把整条
    路径误当文件名；反之 Windows 的 ntpath 已兼容正斜杠。统一按两种分隔符切分，
    保证跨机器/跨系统导入与导出时文件名一致。
    """
    s = str(path).strip().rstrip('/\\')
    parts = re.split(r'[/\\]', s) if s else []
    base = parts[-1] if parts and parts[-1] else ''
    return base or str(path)


def _atomic_dump_json(filepath, data):
    """原子写入 JSON：先写同目录临时文件再 os.replace，失败保留原目标文件"""
    target = os.fspath(filepath)
    target_dir = os.path.dirname(os.path.abspath(target)) or '.'
    fd, tmp_path = tempfile.mkstemp(
        dir=target_dir, prefix='.igtscan-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        try:
            mode = (os.stat(target).st_mode & 0o777
                    if os.path.exists(target) else 0o644)
            os.chmod(tmp_path, mode)
        except OSError:
            pass
        os.replace(tmp_path, target)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _wrong_tab_scan_result_error(target_tab_label):
    """跨标签误导入 .igtscan 时的可读提示：说明适用标签页与用法而非误报损坏"""
    return ScanResultError(
        _("此文件是「{0}」的扫描结果，请在「{0}」标签页导入").format(
            target_tab_label))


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
        filename = _basename_of(path)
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
    _atomic_dump_json(filepath, data)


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
    # 以 path 的实际 basename 为准，避免外部 JSON 的 filename 与真实路径不一致
    filename = _basename_of(path)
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

    if not isinstance(data, dict):
        raise _invalid_format_error()
    if data.get('format') == DATE_SCAN_RESULT_FORMAT:
        raise _wrong_tab_scan_result_error(_("日期处理"))
    if data.get('format') != SCAN_RESULT_FORMAT:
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


# ---------------------------------------------------------------------------
# 日期处理页扫描结果（独立的 format 标识，与 GPS 扫描结果互不混用）
# ---------------------------------------------------------------------------

_VALID_STATUS_VALUES = {s.value for s in FileStatus}


def _norm_export_date_str(value):
    """导出时把 datetime / 日期字符串统一整理为 '%Y-%m-%d %H:%M:%S' 或 None"""
    if value is None or value == datetime.min:
        return None
    if isinstance(value, datetime):
        return value.strftime('%Y-%m-%d %H:%M:%S')
    dt = parse_any_datetime(str(value)) if value else None
    if dt is None or dt == datetime.min:
        return None
    return dt.strftime('%Y-%m-%d %H:%M:%S')


def _parse_load_date_str(value):
    """导入校验日期字段：None 保持 None；非法非空字符串判为格式损坏"""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise _invalid_format_error()
    dt = parse_any_datetime(value.strip())
    if dt is None or dt == datetime.min:
        raise _invalid_format_error()
    return dt.strftime('%Y-%m-%d %H:%M:%S')


def _serialize_date_row(row):
    path = _get_val(row, 'path', '') or ''
    filename = _get_val(row, 'filename', '') or ''
    if not filename and path:
        filename = _basename_of(path)
    scan_error = bool(_get_val(row, 'scan_error', False))
    detail = _get_val(row, 'status_detail', '') or ''
    size = _finite_number(_get_val(row, 'file_size'))
    st = _get_val(row, 'status')
    st_val = st.value if isinstance(st, FileStatus) else (
        st if isinstance(st, str) and st in _VALID_STATUS_VALUES else None)
    return {
        'filename': str(filename),
        'path': str(path),
        'original_date': _norm_export_date_str(_get_val(row, 'original_date')),
        'new_date': _norm_export_date_str(_get_val(row, 'new_date')),
        'file_size': int(size) if size is not None and size >= 0 else None,
        'scan_error': scan_error,
        'status_detail': str(detail) if scan_error else '',
        'manual_edit_date': bool(_get_val(row, 'manual_edit_date', False)),
        'manual_rename': bool(_get_val(row, 'manual_rename', False)),
        'status': st_val,
    }


VALID_DATE_SCAN_MODES = ('change_date', 'rename_file')


def export_date_scan_result(filepath, rows, source_folder=None,
                            operation_mode=None, skip_files_with_date=None,
                            skip_existing=None, rename_prefix=None,
                            rename_suffix=None):
    """把日期页当前列表（含 original_date/new_date 缓存）写入 .igtscan 文件。

    只序列化字典快照中的标量字段，不访问磁盘或重新读取 EXIF。可选的
    ``operation_mode``/``skip_files_with_date``/``skip_existing``/
    ``rename_prefix``/``rename_suffix`` 记录导出时的界面设置，导入时用于
    恢复扫描时的模式与选项（未传入或类型不符时写为 null）。
    """
    data = {
        'format': DATE_SCAN_RESULT_FORMAT,
        'version': SCAN_RESULT_VERSION,
        'created_at': datetime.now().isoformat(timespec='seconds'),
        'source_folder': source_folder or '',
        'operation_mode': (operation_mode
                           if operation_mode in VALID_DATE_SCAN_MODES else None),
        'skip_files_with_date': (skip_files_with_date
                                 if isinstance(skip_files_with_date, bool) else None),
        'skip_existing': (skip_existing
                          if isinstance(skip_existing, bool) else None),
        'rename_prefix': (rename_prefix
                          if isinstance(rename_prefix, str) else None),
        'rename_suffix': (rename_suffix
                          if isinstance(rename_suffix, str) else None),
        'files': [_serialize_date_row(r) for r in (rows or [])],
    }
    _atomic_dump_json(filepath, data)


def load_date_scan_result(filepath):
    """读取并校验日期页扫描结果文件（不对媒体文件执行 stat / 读 EXIF）。

    Returns:
        tuple: (records, meta)
            records: list[dict]，含 path/filename/original_date/new_date/
                file_size/scan_error/status_detail/manual_edit_date/
                manual_rename/status（status 为 FileStatus 枚举或 None）
            meta: {'source_folder', 'created_at', 'operation_mode',
                'skip_files_with_date', 'skip_existing', 'rename_prefix',
                'rename_suffix'}（旧文件缺省的导出设置字段为 None）

    Raises:
        FileNotFoundError / OSError: 文件不可读
        ScanResultError: 不是日期页扫描结果或内容损坏
    """
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise _invalid_format_error()

    if not isinstance(data, dict):
        raise _invalid_format_error()
    if data.get('format') == SCAN_RESULT_FORMAT:
        raise _wrong_tab_scan_result_error(_("地理位置处理"))
    if data.get('format') != DATE_SCAN_RESULT_FORMAT:
        raise _invalid_format_error()
    version = data.get('version')
    if isinstance(version, bool) or not isinstance(version, int):
        raise _invalid_format_error()
    if version != SCAN_RESULT_VERSION:
        raise ScanResultError(
            _("扫描结果文件版本不受支持: ") + str(version))

    op_mode = data.get('operation_mode')
    if op_mode is not None and op_mode not in VALID_DATE_SCAN_MODES:
        raise _invalid_format_error()
    skip_swd = data.get('skip_files_with_date')
    if skip_swd is not None and not isinstance(skip_swd, bool):
        raise _invalid_format_error()
    skip_ex = data.get('skip_existing')
    if skip_ex is not None and not isinstance(skip_ex, bool):
        raise _invalid_format_error()
    rename_prefix = data.get('rename_prefix')
    if rename_prefix is not None and not isinstance(rename_prefix, str):
        raise _invalid_format_error()
    rename_suffix = data.get('rename_suffix')
    if rename_suffix is not None and not isinstance(rename_suffix, str):
        raise _invalid_format_error()

    raw_items = data.get('files')
    if not isinstance(raw_items, list):
        raise _invalid_format_error()

    records = []
    for rec in raw_items:
        if not isinstance(rec, dict):
            raise _invalid_format_error()
        path = rec.get('path')
        if not isinstance(path, str) or not path.strip():
            raise _invalid_format_error()
        filename = _basename_of(path)
        size = _parse_optional_number(rec.get('file_size'), 0)
        scan_error = rec.get('scan_error', False)
        if not isinstance(scan_error, bool):
            raise _invalid_format_error()
        detail = rec.get('status_detail', '')
        if not isinstance(detail, str):
            detail = ''
        manual_edit = rec.get('manual_edit_date', False)
        manual_ren = rec.get('manual_rename', False)
        if not isinstance(manual_edit, bool) or not isinstance(manual_ren, bool):
            raise _invalid_format_error()
        raw_status = rec.get('status')
        saved_status = None
        if raw_status is not None:
            if not isinstance(raw_status, str) or raw_status not in _VALID_STATUS_VALUES:
                raise _invalid_format_error()
            saved_status = FileStatus(raw_status)
        records.append({
            'path': path,
            'filename': filename,
            'original_date': _parse_load_date_str(rec.get('original_date')),
            'new_date': _parse_load_date_str(rec.get('new_date')),
            'file_size': int(size) if size is not None else None,
            'scan_error': scan_error,
            'status_detail': detail if scan_error else '',
            'manual_edit_date': manual_edit,
            'manual_rename': manual_ren,
            'status': saved_status,
        })

    if not records:
        raise ScanResultError(_("扫描结果文件中没有可导入的数据"))

    meta = {
        'source_folder': data.get('source_folder') if isinstance(
            data.get('source_folder'), str) else '',
        'created_at': data.get('created_at') if isinstance(
            data.get('created_at'), str) else '',
        'operation_mode': op_mode,
        'skip_files_with_date': skip_swd,
        'skip_existing': skip_ex,
        'rename_prefix': rename_prefix,
        'rename_suffix': rename_suffix,
    }
    return records, meta


# 仅由「更改拍摄日期」模式/「重命名文件」模式产生的状态：用于旧版 .igtscan
# （未保存导出设置字段）还原扫描时的模式与跳过选项。
_CHANGE_DATE_ONLY_STATUSES = frozenset({
    FileStatus.PENDING_DATE_CHANGE.value,
    FileStatus.NO_DATE_NEEDED.value,
    FileStatus.PARSE_FAILED.value,
    FileStatus.DATE_CHANGED.value,
    FileStatus.DRY_RUN_DATE_CHANGED.value,
})
_RENAME_ONLY_STATUSES = frozenset({
    FileStatus.PENDING_RENAME.value,
    FileStatus.RENAMED.value,
    FileStatus.DRY_RUN.value,
    FileStatus.NO_RENAME_NEEDED.value,
    FileStatus.HAS_DATE_IN_FILENAME.value,
    FileStatus.SAME_AS_ORIGINAL.value,
    FileStatus.NO_DATE_TAKEN.value,
})


def _status_value(status):
    if isinstance(status, FileStatus):
        return status.value
    return status if isinstance(status, str) else None


_MANUAL_STATUS_VALUES = frozenset({
    FileStatus.MANUALLY_RENAMED.value,
    FileStatus.MANUALLY_EDITED.value,
})


def _infer_rows(records):
    for rec in records or []:
        if not isinstance(rec, dict):
            continue
        if rec.get('manual_edit_date') or rec.get('manual_rename'):
            continue
        if _status_value(rec.get('status')) in _MANUAL_STATUS_VALUES:
            continue
        if rec.get('scan_error'):
            continue
        yield rec


def _has_valid_original_date(rec):
    val = rec.get('original_date')
    if not isinstance(val, str) or not val.strip():
        return False
    try:
        dt = parse_any_datetime(val.strip())
    except Exception:
        return False
    return dt is not None and dt != datetime.min


def infer_date_scan_options(records):
    """从旧版日期 .igtscan 的逐文件 status 推断导出时的模式与跳过选项。

    旧格式未保存 ``operation_mode`` 等字段，但每条记录的 status 由导出时的
    模式与选项产生：
    - 只出现「更改拍摄日期」专属状态 → operation_mode='change_date'；
    - 只出现「重命名」专属状态 → operation_mode='rename_file'；
    - 两类混杂或都未出现 → 无法判定（None，由调用方沿用当前界面设置）。
    纯 SKIPPED（无专属状态）特判：重命名扫描下「无 EXIF 日期」或「文件名有日期
    且勾选跳过」会整批 SKIPPED，而更改日期扫描（_classify_change_date）不产生
    SKIPPED。因此所有非手动、非读取失败的 SKIPPED 记录均无有效 original_date
    或带 new_date 时判定为 rename_file；若全部 SKIPPED 都有 original_date 且
    无 new_date（如处理阶段保护备份跳过），保守返回 None 不猜测模式。
    重命名模式下，同时有拍摄日期与文件名日期的记录若全为 SKIPPED 说明当时
    勾选了「文件名有日期跳过」(True)，否则为 False；更改日期模式下，有拍摄
    日期的记录若全为 NO_DATE_NEEDED 说明当时勾选了「跳过已有拍摄日期的文件」
    (True)，否则为 False。样本不足时对应字段为 None。
    """
    info = {
        'operation_mode': None,
        'skip_files_with_date': None,
        'skip_existing': None,
    }
    change_hits = 0
    rename_hits = 0
    skipped_recs = []
    for rec in _infer_rows(records):
        st = _status_value(rec.get('status'))
        if st in _CHANGE_DATE_ONLY_STATUSES:
            change_hits += 1
        elif st in _RENAME_ONLY_STATUSES:
            rename_hits += 1
        elif st == FileStatus.SKIPPED.value:
            skipped_recs.append(rec)
    if change_hits and not rename_hits:
        mode = 'change_date'
    elif rename_hits and not change_hits:
        mode = 'rename_file'
    elif not change_hits and not rename_hits and skipped_recs:
        rename_like = any(
            (not _has_valid_original_date(r)) or bool(r.get('new_date'))
            for r in skipped_recs)
        if not rename_like:
            return info
        mode = 'rename_file'
    else:
        return info
    info['operation_mode'] = mode

    if mode == 'rename_file':
        statuses = []
        for rec in _infer_rows(records):
            if not rec.get('original_date') or not rec.get('new_date'):
                continue
            st = _status_value(rec.get('status'))
            if st is not None:
                statuses.append(st)
        if statuses:
            if all(st == FileStatus.SKIPPED.value for st in statuses):
                info['skip_files_with_date'] = True
            elif any(st in _RENAME_ONLY_STATUSES for st in statuses):
                info['skip_files_with_date'] = False
    else:
        statuses = []
        for rec in _infer_rows(records):
            if not rec.get('original_date'):
                continue
            st = _status_value(rec.get('status'))
            if st is not None:
                statuses.append(st)
        if statuses:
            if all(st == FileStatus.NO_DATE_NEEDED.value for st in statuses):
                info['skip_existing'] = True
            elif any(st in _CHANGE_DATE_ONLY_STATUSES
                     and st != FileStatus.NO_DATE_NEEDED.value
                     for st in statuses):
                info['skip_existing'] = False
    return info


def _listing_has(listing_cache, directory, filename):
    """按目录级 listdir 缓存判断文件名是否存在（不逐文件 stat）。

    返回 (exists, actual_name)：命中时给出目录中的实际大小写文件名，
    避免大小写不敏感文件系统上大小写略有差异时误判为文件不存在。
    """
    if directory not in listing_cache:
        try:
            names = os.listdir(directory)
        except OSError:
            listing_cache[directory] = None
        else:
            exact = {n: n for n in names}
            lower = {}
            nfc_lower = {}
            for n in names:
                lower.setdefault(n.lower(), n)
                # Unicode NFC 归一化 + 小写键：跨来源（Windows/JSON 的 NFC 名
                # 对 macOS APFS listdir 的 NFD 分解名）仍能匹配并回填真实名称
                nfc_lower.setdefault(unicodedata.normalize('NFC', n).lower(), n)
            listing_cache[directory] = (exact, lower, nfc_lower)
    entry = listing_cache.get(directory)
    if entry is None:
        return False, None
    if len(entry) == 3:
        exact, lower, nfc_lower = entry
    else:
        # 兼容外部预填的二元组缓存
        exact, lower = entry
        nfc_lower = None
    if filename in exact:
        return True, exact[filename]
    hit = lower.get(filename.lower())
    if hit is not None:
        return True, hit
    if nfc_lower is None:
        nfc_lower = {}
        for _n in exact.values():
            nfc_lower.setdefault(unicodedata.normalize('NFC', _n).lower(), _n)
    hit = nfc_lower.get(unicodedata.normalize('NFC', filename).lower())
    if hit is not None:
        return True, hit
    return False, None


_WIN_STYLE_PATH_RE = re.compile(r'^(?:[A-Za-z]:[\\/]|\\\\)')


def _is_windows_style_path(path):
    """判断路径字符串是否为 Windows 风格（盘符绝对路径或 UNC 共享路径）。

    Windows 导出的 .igtscan 记录形如 ``D:\\Photos\\a.jpg`` 或
    ``\\\\nas\\share\\Photos\\a.jpg``（也兼容正斜杠写法 ``D:/Photos/a.jpg``）。
    """
    return isinstance(path, str) and bool(_WIN_STYLE_PATH_RE.match(path))


def _windows_rel_parts(path, src):
    """把 Windows 风格记录相对 Windows 风格 source_folder 求相对路径段。

    供 POSIX 宿主导入 Windows 导出的 .igtscan 使用：宿主 os.path 既不能把
    ``D:\\...`` 判为绝对路径，``relpath`` 语义也不同，这里统一用 ntpath 计算。
    记录不在 source_folder 下（跨盘符/盘符与 UNC 互跨）时返回 None。
    """
    try:
        rel = ntpath.relpath(ntpath.normpath(path), ntpath.normpath(src))
    except ValueError:
        # 跨挂载点（不同盘符、盘符与 UNC 互跨等）：不属于该来源目录，安全跳过
        return None
    if not rel or rel == '.' or ntpath.isabs(rel):
        return None
    if rel == '..' or rel.startswith('..\\'):
        return None
    parts = [seg for seg in re.split(r'[\\/]+', rel) if seg and seg != '.']
    if not parts or any(seg == '..' for seg in parts):
        return None
    return parts


def _is_posix_style_path(path):
    """是否为 POSIX 风格绝对路径（以单个 '/' 开头，排除 '//' 开头 UNC）"""
    return isinstance(path, str) and path.startswith('/') and not path.startswith('//')


def _posix_rel_parts(path, src):
    """把 POSIX 风格记录相对 POSIX 风格 source_folder 求相对路径段。

    供 Windows 宿主导入 macOS/Linux 导出的 .igtscan 使用：Windows Py3.13 的
    ``ntpath.isabs('/Users/...')`` 为 False、``ntpath`` 分隔符与 POSIX 不同，
    统一用 posixpath 求相对段，返回 None 表示不在 source_folder 下。
    """
    try:
        rel = posixpath.relpath(posixpath.normpath(path), posixpath.normpath(src))
    except ValueError:
        return None
    if not rel or rel == '.' or posixpath.isabs(rel):
        return None
    if rel == '..' or rel.startswith('../'):
        return None
    parts = [seg for seg in rel.split('/') if seg and seg != '.']
    if not parts or any(seg == '..' for seg in parts):
        return None
    return parts


def _resolve_foreign_path(root, parts, listing_cache):
    """把 Windows 风格相对路径段逐段在宿主候选目录中匹配（忽略大小写）。

    每一级目录与最终文件名都通过目录级 ``os.listdir`` 缓存查找，返回各段
    均取自目录列举真实名称的宿主路径（Linux 区分大小写文件系统也能正确
    命中 Windows 导出记录）；任一段不存在返回 None。
    """
    if not parts:
        return None
    current = root
    for seg in parts[:-1]:
        ok, actual = _listing_has(listing_cache, current, seg)
        if not ok:
            return None
        current = os.path.join(current, actual)
    ok, actual = _listing_has(listing_cache, current, parts[-1])
    if not ok:
        return None
    return os.path.join(current, actual)


def relocate_scan_result_paths(paths, source_folder, filepath):
    """当 ``source_folder`` 原目录已不存在时，尝试把记录路径重定位到 ``.igtscan`` 旁的新目录。

    只处理 ``source_folder`` 非空且当前已不存在（被移动/重命名/卸载卷）的场景；
    原目录仍存在时不做任何改动（避免用户只是复制了照片目录时误切目标）。
    重定位只做目录级 ``os.listdir``（按目录缓存），不做逐文件 ``stat``，保持
    大规模目录快速导入。仅当记录原路径位于 ``source_folder`` 下、且候选新目录中
    确实存在同名文件条目时才改写该条路径，绝不拼出指向不存在文件的臆测路径。

    跨系统导入（如 POSIX 宿主导入 Windows 导出的 .igtscan）：Windows 风格
    记录与 source_folder 按 ntpath 求相对段，再按宿主路径逐段拼到候选目录，
    目录匹配/大小写回填逻辑与同系统一致。

    Returns:
        (new_paths, info)：``new_paths`` 与输入 ``paths`` 等长同序；
        ``info`` 含 ``rebased_count``、``stale_count``、``new_root``、``source_folder``。
    """
    src = source_folder or ''
    paths = list(paths or [])
    info = {
        'rebased_count': 0, 'stale_count': 0, 'new_root': '',
        'source_folder': src,
    }
    if not src or not paths or os.path.isdir(src):
        return paths, info

    # 宿主为 Windows 时 os.sep 为反斜杠（测试替身同样以 sep='\\' 模拟 Windows）
    win_host = (os.sep == '\\')
    # POSIX 宿主导入 Windows 导出结果：记录与 source 均为 Windows 风格路径
    foreign_mode = (not win_host) and _is_windows_style_path(src)
    # Windows 宿主导入 macOS/Linux 导出结果：source 为 POSIX 绝对路径
    posix_cross_mode = win_host and _is_posix_style_path(src)

    # 找出位于原扫描文件夹下且为绝对路径的记录索引与相对路径
    rel_map = {}
    foreign_rel_map = {}
    for i, p in enumerate(paths):
        if not isinstance(p, str) or not p:
            continue
        if foreign_mode:
            if not _is_windows_style_path(p):
                continue
            parts = _windows_rel_parts(p, src)
            if parts:
                foreign_rel_map[i] = parts
            continue
        if posix_cross_mode:
            # 不依赖 Windows ntpath.isabs（Python 3.13 下对 '/...' 返回 False），
            # 纯 posixpath 求相对段；不在 src 下的记录（跨来源/其它根）不计 stale
            if not _is_posix_style_path(p):
                continue
            parts = _posix_rel_parts(p, src)
            if parts:
                foreign_rel_map[i] = parts
            continue
        if not os.path.isabs(p):
            continue
        try:
            rel = os.path.relpath(p, src)
        except ValueError:
            # Windows：记录路径与 source_folder 位于不同挂载点（不同盘符、
            # 盘符与 UNC 共享互跨、或 source_folder 为相对路径）时
            # ntpath.relpath 抛 ValueError；此类记录本就不在原扫描文件夹下，
            # 安全跳过（不重定位、不计入 stale_count），避免整份导入失败。
            continue
        if rel != '..' and not rel.startswith('..' + os.sep) and not os.path.isabs(rel):
            rel_map[i] = rel

    if foreign_mode:
        # Windows 导出包的 source_folder 末级目录名（如 D:\Photos → Photos）
        # 是候选新目录名，须用 ntpath 解析（宿主 posixpath 不识别反斜杠）
        src_base = ntpath.basename(ntpath.normpath(src))
    elif posix_cross_mode:
        src_base = posixpath.basename(posixpath.normpath(src))
    else:
        src_base = os.path.basename(os.path.normpath(src))

    scan_dir = os.path.dirname(os.path.abspath(filepath))
    candidates = []
    for root in (scan_dir,
                 os.path.join(scan_dir, src_base)):
        if root and root not in candidates:
            candidates.append(root)

    listing_cache = {}
    best_hits = 0
    best_root = ''
    best_map = {}
    for root in candidates:
        if not os.path.isdir(root):
            continue
        cur_map = {}
        for i, rel in rel_map.items():
            np = os.path.normpath(os.path.join(root, rel))
            nd, nb = os.path.dirname(np), os.path.basename(np)
            ok, actual = _listing_has(listing_cache, nd, nb)
            if ok:
                # 采用目录 listdir 返回的真实文件名，保持大小写精确
                cur_map[i] = os.path.join(nd, actual)
        for i, parts in foreign_rel_map.items():
            np = _resolve_foreign_path(root, parts, listing_cache)
            if np:
                cur_map[i] = np
        if len(cur_map) > best_hits:
            best_hits = len(cur_map)
            best_root = root
            best_map = cur_map

    if best_hits > 0:
        out = list(paths)
        for i, np in best_map.items():
            out[i] = np
        info['rebased_count'] = best_hits
        info['new_root'] = best_root
        paths = out

    # 仍未重定位、仍指向已不存在的 source_folder 下的记录数
    tracked = set(rel_map) | set(foreign_rel_map)
    info['stale_count'] = sum(1 for i in tracked if i not in best_map)
    if info['rebased_count'] or info['stale_count']:
        try:
            log_warning(
                f"扫描结果导入路径检查: source_folder={src} 不存在, "
                f"重定位 {info['rebased_count']} 条到 {info['new_root'] or '(无)'}, "
                f"仍沿用旧路径 {info['stale_count']} 条 (文件: {filepath})")
        except Exception:
            pass
    return paths, info


def format_relocation_notice(loc_info):
    """把 ``relocate_scan_result_paths`` 的结果格式化为导入摘要附加说明文本"""
    if not loc_info:
        return ''
    lines = []
    if loc_info.get('rebased_count'):
        lines.append(
            _('导入时已按新目录重定位 {0} 条文件路径，目标目录: ').format(
                loc_info['rebased_count'])
            + str(loc_info.get('new_root') or ''))
    if loc_info.get('stale_count'):
        lines.append(
            _('注意：原扫描文件夹不存在，仍有 {0} 条记录沿用原路径，写入前请确认目录是否正确').format(
                loc_info['stale_count']))
    return ('\n'.join(lines) + '\n') if lines else ''
