"""日期时间通用工具

本项目的约定：
  - 业务层使用的 naive datetime 一律表示**本地时间**（与 EXIF 拍摄时间、
    GPX 转换后的时间保持一致）。
  - 需要跨来源比较/排序时，统一先转换为 UTC naive，避免 aware/naive 混用
    以及夏令时导致的比较错误。
  - datetime.min 在项目中用作“无日期”的哨兵值，不应参与匹配与输出。
"""

from datetime import datetime, timezone


def is_valid_datetime(dt):
    """判断是否为有效的业务日期时间（排除 None 与 datetime.min 哨兵）"""
    return isinstance(dt, datetime) and dt != datetime.min


def to_utc_naive(dt):
    """将任意 datetime 统一转换为 UTC 无时区 datetime

    - aware datetime：先转换到 UTC 再剥离 tzinfo。
    - naive datetime：按本地时间解释，转换到 UTC 后剥离 tzinfo。
    - 转换溢出（如 datetime.min）时退化为去掉 tzinfo 的原值，保证不抛异常。
    """
    if not isinstance(dt, datetime):
        return None
    try:
        if dt.tzinfo is not None:
            return dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    except (OverflowError, OSError, ValueError):
        return dt.replace(tzinfo=None)


def to_local_naive(dt):
    """将任意 datetime 转换为本地无时区 datetime（用于显示与比较）"""
    if not isinstance(dt, datetime):
        return None
    try:
        if dt.tzinfo is not None:
            return dt.astimezone().replace(tzinfo=None)
        return dt
    except (OverflowError, OSError, ValueError):
        return dt.replace(tzinfo=None)


def datetime_sort_key(dt):
    """排序键：无效日期排在最前，其余按 UTC naive 时间排序"""
    if not is_valid_datetime(dt):
        return datetime.min
    return to_utc_naive(dt) or datetime.min


def parse_datetime_str(value):
    """解析 'YYYY-MM-DD HH:MM:SS' 字符串，失败返回 None"""
    if not value:
        return None
    if isinstance(value, datetime):
        return value if is_valid_datetime(value) else None
    try:
        return datetime.strptime(str(value), '%Y-%m-%d %H:%M:%S')
    except (ValueError, TypeError):
        return None
