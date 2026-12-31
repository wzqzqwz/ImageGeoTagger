"""日期时间归一化工具

提供 datetime 时区归一化与字符串时间解析的公共函数，供各模块统一使用，
避免多处各自实现相同的 aware→本地 naive 转换导致语义漂移。
"""

from datetime import datetime

# 字符串时间兜底格式（fromisoformat 无法解析时依次尝试）
_STRING_DATETIME_FORMATS = (
    '%Y-%m-%d %H:%M:%S',
    '%Y/%m/%d %H:%M:%S',
    '%Y:%m:%d %H:%M:%S',
    '%Y-%m-%d %H:%M:%S.%f',
    '%Y/%m/%d',
    '%Y-%m-%d',
)


def to_local_naive(dt):
    """将任意 datetime 转为本地无时区（naive）datetime

    带时区（aware）的值先转为本地时间再剥离 tzinfo；naive 值原样返回；
    None 返回 None。用于统一 aware/naive 的比较基准（如 min/max、排序、
    时间差计算），避免混合时区值相互比较时抛出 TypeError。

    语义说明：此处"本地"指本机时区（astimezone() 使用本机时区），
    在"数据时间基准 == 本机时区"的假设下自洽；跨时区场景需在数据
    引入侧先行修正时区。

    Args:
        dt: datetime 对象或 None

    Returns:
        datetime 或 None：本地无时区 datetime
    """
    if dt is not None and dt.tzinfo is not None:
        try:
            return dt.astimezone().replace(tzinfo=None)
        except Exception:
            # tzinfo 损坏等极端情况：退回原值，避免因归一化本身抛错
            return dt
    return dt


def parse_any_datetime(value):
    """把 datetime 或常见时间字符串归一为本地无时区 datetime

    用于导出/统计/GPX 等可能收到 dict 数据（字符串时间）的链路：
      - datetime（含 aware）：经 to_local_naive 转本地 naive 后返回
      - 字符串：支持 ISO 8601（含 Z / ±HH:MM / 小数秒）与常见日期时间格式，
        解析成功再转本地 naive
      - None / 空串 / 无法解析：返回 None

    Args:
        value: datetime、字符串或 None

    Returns:
        datetime 或 None：本地无时区 datetime
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return to_local_naive(value)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    iso_text = text
    if iso_text.endswith(('Z', 'z')):
        iso_text = iso_text[:-1] + '+00:00'
    parsed = None
    try:
        parsed = datetime.fromisoformat(iso_text)
    except ValueError:
        for fmt in _STRING_DATETIME_FORMATS:
            try:
                parsed = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    return to_local_naive(parsed)
