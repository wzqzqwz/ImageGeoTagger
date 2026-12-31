"""GPX 文件解析和生成工具

提供 GPX（GPS Exchange Format）文件的完整处理功能：
  - 解析 GPX 文件提取轨迹点数据
  - 识别 GPX 元数据/扩展中声明的坐标系并转换为 WGS84
  - 从数据生成 GPX XML 结构
  - GPX 时间的解析和格式化
"""

import math
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from utils.coord_utils import to_wgs84
from utils.i18n import _
from utils.logging_utils import log_exc, log_info, log_warning
from utils.datetime_utils import parse_any_datetime

try:
    from defusedxml import ElementTree as SafeET
except ImportError:
    SafeET = None

# 轨迹点标签：这些元素的子树（可能海量）不整体扫描坐标系声明
_POINT_TAGS = frozenset(('trkpt', 'rtept', 'wpt'))

# 非标准坐标系声明字段名关键字（归一化后做包含匹配）
_COORD_KEY_HINTS = (
    'coordtype', 'coordinatetype', 'coordsys', 'coordsystem',
    'coordinatesystem', 'coord', 'coordinate', 'crs', 'srs',
    'datum', 'geosys', 'locationtype', '坐标系', '坐标类型', '坐标体系',
)

_COORD_SYSTEM_LABELS = {
    'wgs84': 'WGS84',
    'gcj02': 'GCJ-02',
    'bd09': 'BD-09',
}

# 最多检查的声明元素数，防止病态扩展块拖慢导入
_MAX_DECL_ELEMENTS = 20000


def _local_name(name):
    """去掉 XML 命名空间前缀，返回元素/属性本地名"""
    if not isinstance(name, str):
        return ''
    return name.rsplit('}', 1)[-1]


def _normalize_key(name):
    """字段名归一化：小写并去掉下划线/连字符/空白等分隔符"""
    return re.sub(r'[^0-9a-z\u4e00-\u9fff]', '', name.lower())


def _is_coord_key(name):
    """判断元素/属性名是否像坐标系声明字段（如 coord_type）"""
    norm = _normalize_key(_local_name(name))
    if not norm:
        return False
    return any(hint in norm for hint in _COORD_KEY_HINTS)


def _classify_coord_value(value):
    """把坐标系声明的取值识别为 wgs84 / gcj02 / bd09。

    无法识别、或同时包含多个坐标系标识（歧义）时返回 None。
    """
    if value is None:
        return None
    s = str(value).strip().lower()
    if not s or len(s) > 200:
        return None
    norm = re.sub(r'[\s_\-.:/\\()\[\]{}（）]+', '', s)
    # 百度墨卡托（BD09MC）单位为米，不是经纬度，不按 BD-09 处理
    if 'bd09mc' in norm or 'mercator' in norm or '墨卡托' in norm:
        return None
    systems = []
    if 'bd09' in norm or 'baidu' in norm or '百度' in norm:
        systems.append('bd09')
    if ('gcj' in norm or 'amap' in norm or 'gaode' in norm
            or '高德' in norm or '腾讯' in norm or 'tencent' in norm):
        systems.append('gcj02')
    if ('wgs' in norm or '4326' in norm or 'crs84' in norm
            or norm in ('gps', 'gps84') or '国家2000' in norm):
        systems.append('wgs84')
    if len(systems) == 1:
        return systems[0]
    return None


def _collect_elem_coord_hints(elem):
    """从单个元素（标签文本 / 属性 / key-value 形式）提取坐标系声明"""
    found = []
    tag = _local_name(elem.tag)
    if _is_coord_key(tag):
        texts = [elem.text]
        if len(elem):
            texts.extend(child.text for child in elem)
        for text in texts:
            system = _classify_coord_value(text)
            if system:
                found.append(system)
                break

    key_attr_values = []
    for raw_k, raw_v in elem.attrib.items():
        k = _local_name(raw_k)
        if _is_coord_key(k):
            system = _classify_coord_value(raw_v)
            if system:
                found.append(system)
        elif k.lower() in ('key', 'name'):
            key_attr_values.append(raw_v)

    # 兼容 <extensions><meta key="coord_type" value="gcj02"/></extensions>
    if key_attr_values and any(_is_coord_key(v) for v in key_attr_values):
        for cand in (elem.text, elem.attrib.get('value'),
                     elem.attrib.get('val')):
            system = _classify_coord_value(cand)
            if system:
                found.append(system)
                break
    return found


def _iter_decl_elements(root):
    """遍历可能声明坐标系的元素，跳过轨迹点子树（只查看首个点的扩展）"""
    stack = [root]
    point_ext_checked = False
    while stack:
        elem = stack.pop()
        tag = _local_name(elem.tag).lower()
        if tag in _POINT_TAGS:
            if not point_ext_checked:
                for child in reversed(list(elem)):
                    if _local_name(child.tag).lower() == 'extensions':
                        point_ext_checked = True
                        stack.append(child)
            continue
        yield elem
        stack.extend(reversed(list(elem)))


def _detect_gpx_coord_system(root):
    """识别 GPX 中声明的坐标系类型。

    读取非标准的 <metadata>/<extensions> 字段或属性（如 coord_type=gcj02）。
    GPX 标准本身只定义 WGS84，因此未声明时按 WGS84 处理。

    Returns:
        tuple[str, str]: (coord_system, state)
            coord_system: 'wgs84' / 'gcj02' / 'bd09'
            state: 'default'（未声明）/ 'declared'（单一明确声明）/
                   'conflict'（相互冲突，按 WGS84 处理，不做转换）
    """
    declared = set()
    try:
        for count, elem in enumerate(_iter_decl_elements(root)):
            if count >= _MAX_DECL_ELEMENTS:
                break
            declared.update(_collect_elem_coord_hints(elem))
    except Exception:
        log_exc()
        return 'wgs84', 'default'
    if not declared:
        return 'wgs84', 'default'
    if len(declared) > 1:
        return 'wgs84', 'conflict'
    return next(iter(declared)), 'declared'


def _reject_unsafe_xml(gpx_file_path):
    """流式扫描 XML 前导部分，检测 DTD/实体声明（防实体膨胀 DoS）。

    恶意 GPX 可通过内部实体展开（billion laughs）造成内存耗尽。
    DTD 声明只能出现在根元素之前的 prolog 中；与固定读取文件头部不同，
    这里按 XML 词法逐段扫描（跳过注释和处理指令），直到遇到根元素才停止，
    因此声明前即使有大量前导空白/注释也能被检测到。

    Returns:
        bool: True 表示检测到 DTD/实体声明或前导异常，应拒绝解析
    """
    # 单个注释/空白段超过该长度视为异常前导，保守拒绝
    MAX_SCAN = 4 * 1024 * 1024
    try:
        with open(gpx_file_path, 'rb') as f:
            buf = b''
            pos = 0
            while True:
                lt = buf.find(b'<', pos)
                if lt == -1:
                    # 当前位置之后没有 '<'：继续读取更多数据
                    if len(buf) - pos > MAX_SCAN:
                        return True
                    chunk = f.read(65536)
                    if not chunk:
                        # EOF，整个文件都是前导部分，未发现危险声明
                        return False
                    buf += chunk
                    continue
                if lt - pos > MAX_SCAN:
                    # 元素间超长空白/文本，异常
                    return True
                if buf.startswith(b'<!--', lt):
                    # 注释：内部内容不会展开，跳过
                    end = buf.find(b'-->', lt + 4)
                    if end == -1 or end - lt > MAX_SCAN:
                        if end != -1:
                            return True
                        # 未找到终止符：累计长度超限即拒绝（防内存无界增长）
                        if len(buf) - lt > MAX_SCAN:
                            return True
                        chunk = f.read(65536)
                        if not chunk:
                            return False
                        buf += chunk
                        continue
                    pos = end + 3
                    # 截断已消费的前导：buf 无界增长会使单段注释多时
                    # 出现 O(n²) 复制（实测 180MB 前导耗时 49s），
                    # 且内存随文件大小线性膨胀
                    if pos > 1024 * 1024:
                        buf = buf[pos:]
                        pos = 0
                    continue
                if buf.startswith(b'<?', lt):
                    # 处理指令（如 XML 声明）：跳过
                    end = buf.find(b'?>', lt + 2)
                    if end == -1:
                        if len(buf) - lt > MAX_SCAN:
                            return True
                        chunk = f.read(65536)
                        if not chunk:
                            return False
                        buf += chunk
                        continue
                    pos = end + 2
                    if pos > 1024 * 1024:
                        buf = buf[pos:]
                        pos = 0
                    continue
                if len(buf) - lt < 9:
                    # 声明/标签可能被截断在缓冲区边界，补齐后再判断
                    chunk = f.read(65536)
                    if not chunk:
                        return False
                    buf += chunk
                    continue
                low = buf[lt:lt + 9].lower()
                if low.startswith(b'<!doctype') or low.startswith(b'<!entity'):
                    return True
                # 根元素（或其它非 DTD 声明）出现，前导扫描结束
                return False
    except Exception:
        # 读取异常（权限/损坏等）时按"可疑"处理拒绝解析（fail-closed）：
        # ET.parse 也会失败，但返回 True 保证异常文件绝不进入解析路径
        return True
    return False


def _truncate_fractional_seconds(s):
    """把小数秒截断到 6 位（微秒）：>6 位（纳秒精度）使 strptime 的 %f 解析失败"""
    if '.' in s:
        s = re.sub(r'\.(\d{6})\d+', r'.\1', s)
    return s


def parse_gpx_time(time_str):
    """解析 GPX 时间字符串（将 UTC 转换为本地时间）

    GPX 时间通常采用 ISO 8601 格式并以 Z 结尾（UTC 时间），
    此函数会将其自动转换为本地时区。小数秒超过 6 位（纳秒时间戳）时
    截断到微秒，与 datetime 微秒精度对齐。

    Args:
        time_str: GPX 时间字符串（如 "2024-01-15T10:30:00Z"）

    Returns:
        datetime: 本地时间，解析失败返回 None
    """
    if not time_str:
        return None
    # XML 中 <time> 文本可能带首尾空白/换行（如元素内容换行书写），
    # 统一 strip 后再解析；非字符串/None 直接返回 None 避免无谓异常日志
    s = str(time_str).strip()
    if not s:
        return None
    s = _truncate_fractional_seconds(s)
    # 兼容小写 z 后缀：GPX 1.1 规定用大写 Z，但部分生成器输出小写 z
    if s[-1] in ('Z', 'z'):
        base_str = s[:-1]
        try:
            if '.' in base_str:
                utc_time = datetime.strptime(base_str, "%Y-%m-%dT%H:%M:%S.%f")
            else:
                utc_time = datetime.strptime(base_str, "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            return None
        utc_time = utc_time.replace(tzinfo=timezone.utc)
        return utc_time.astimezone().replace(tzinfo=None)
    if '+' in s or s.count('-') > 2:
        try:
            dt = datetime.fromisoformat(s)
            return dt.astimezone().replace(tzinfo=None)
        except Exception:
            # 不是合法带偏移时间，继续按普通格式尝试（不把用户数据问题
            # 打成完整 traceback，避免畸形 GPX 批量扫描时刷屏）
            pass
    try:
        if '.' in s:
            return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%f")
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S",
                "%Y-%m-%d %H:%M:%S.%f", "%Y/%m/%d %H:%M:%S.%f"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    log_warning(_("无法解析 GPX 时间: {0}").format(s[:64]))
    return None


def parse_gpx_file(gpx_file_path):
    """解析 GPX 文件，提取所有轨迹点

    解析 GPX 1.1 格式的文件，提取每个轨迹点的经纬度、时间和高度。
    自动处理命名空间（兼容不同 GPX 生成器）。
    若 <metadata>/<extensions> 中声明了非 WGS84 坐标系（如 coord_type=gcj02），
    会自动转换为 WGS84 后再返回；声明冲突时按 WGS84 原样处理并记录警告。

    Args:
        gpx_file_path: GPX 文件路径

    Returns:
        list[dict]: 轨迹点字典列表，每个字典包含：
            datetime, latitude, longitude, altitude, source, source_file
    """
    points = []
    try:
        # 拒绝含 DTD/实体声明的 GPX，防止实体膨胀 DoS
        if _reject_unsafe_xml(gpx_file_path):
            return points

        if SafeET is not None:
            tree = SafeET.parse(gpx_file_path)
        else:
            tree = ET.parse(gpx_file_path)
        root = tree.getroot()

        coord_system, coord_state = _detect_gpx_coord_system(root)
        if coord_state == 'conflict':
            log_warning(_("GPX 文件 {0} 坐标系声明冲突，已按 WGS84 处理").format(
                os.path.basename(gpx_file_path)))
        elif coord_system != 'wgs84':
            log_info(_("GPX 文件 {0} 声明坐标系为 {1}，已转换为 WGS84").format(
                os.path.basename(gpx_file_path),
                _COORD_SYSTEM_LABELS.get(coord_system, coord_system)))

        # 自动检测并处理 XML 命名空间
        has_ns = '}' in root.tag
        if has_ns:
            ns_uri = root.tag.split('}')[0][1:]
            ns = {'gpx': ns_uri}
            point_paths = ['.//gpx:trkpt', './/gpx:rtept', './/gpx:wpt']
            ele_path = 'gpx:ele'
            time_path = 'gpx:time'
        else:
            ns = {}
            point_paths = ['.//trkpt', './/rtept', './/wpt']
            ele_path = 'ele'
            time_path = 'time'

        # 轨迹点 <trkpt> / 路线点 <rtept> / 航点 <wpt> 都解析：
        # 部分 GPX 生成器只输出 wpt/rtept（无 trkseg），只认 trkpt 会
        # 误报"轨迹点 0 个，无法匹配"
        # 同一位置/时间可能同时以 trkpt 和 wpt 出现（包括本程序导出的
        # GPX：为兼容地图软件同时输出 trkpt 与带文件名的 wpt），按
        # (纬度, 经度, 时间) 去重，避免重新导入时点数翻倍。
        seen = set()
        for path in point_paths:
            for pt in root.findall(path, ns):
                lat = pt.get('lat')
                lon = pt.get('lon')
                if lat is None or lon is None:
                    continue

                # 海拔（可选）
                ele_elem = pt.find(ele_path, ns)
                ele = ele_elem.text if ele_elem is not None else None

                # 时间（必需：无时间的轨迹点无法用于匹配）
                # strip：部分生成器输出的时间带首尾空白/换行，不剥掉会
                # 使 parse_gpx_time 全部格式尝试失败、轨迹点被静默跳过
                time_elem = pt.find(time_path, ns)
                time_str = time_elem.text.strip() if (
                    time_elem is not None and time_elem.text) else None
                if time_str is None:
                    continue

                dt = parse_gpx_time(time_str)
                if dt is None:
                    continue

                # 单个坏点（非法/越界坐标）只跳过该点，不影响同文件其它有效点
                try:
                    lat_v = float(lat)
                    lon_v = float(lon)
                    ele_v = float(ele) if ele is not None else None
                except (ValueError, TypeError):
                    continue
                if not -90 <= lat_v <= 90 or not -180 <= lon_v <= 180:
                    continue
                if coord_system != 'wgs84':
                    lat_v, lon_v = to_wgs84(lat_v, lon_v, coord_system)
                if ele_v is not None and not math.isfinite(ele_v):
                    # NaN / ±Inf 高度视为无高度
                    ele_v = None

                key = (round(lat_v, 8), round(lon_v, 8), dt)
                if key in seen:
                    continue
                seen.add(key)

                points.append({
                    'datetime': dt,
                    'latitude': lat_v,
                    'longitude': lon_v,
                    'altitude': ele_v,
                    'source': 'GPX',
                    'source_file': os.path.basename(gpx_file_path),
                })
    except Exception:
        log_exc()

    return points


def prettify_xml(elem, level=0):
    """为 XML 元素树添加合适的缩进并返回格式化后的 XML 字符串

    递归处理 XML 元素，添加换行和缩进使其可读。

    Args:
        elem: XML 元素
        level: 当前缩进级别

    Returns:
        str: 格式化后的 XML 字符串
    """
    indent = "\n" + "  " * level
    if len(elem):
        if not elem.text or not elem.text.strip():
            elem.text = indent + "  "
        if not elem.tail or not elem.tail.strip():
            elem.tail = indent
        for child in elem:
            prettify_xml(child, level + 1)
        if not elem.tail or not elem.tail.strip():
            elem.tail = indent
    else:
        if level and (not elem.tail or not elem.tail.strip()):
            elem.tail = indent
    return ET.tostring(elem, encoding='unicode')


def _local_to_utc_str(dt):
    """将本地 naive datetime 转为 UTC ISO 字符串（带 Z 后缀）

    使用 time.mktime 将本地时间转换为 UTC 时间戳，
    自动处理 DST（夏令时）转换。

    注意：time.mktime 在 32 位时间戳环境中只能处理约 1970-2038 年的日期。
    超出范围的日期（如清空日期后写入的 0001-01-01）会导致 OverflowError，
    这里捕获异常返回 None，由调用方跳过该时间标签。
    """
    if dt is None:
        return None
    # 日期范围保护同时对 naive 与 aware 生效：
    # - naive 分支受 mktime 的 32 位时间戳范围限制；
    # - aware 分支虽不受 mktime 限制，但若不拦截会把 0001-01-01 之类
    #   的哨兵日期序列化成明显错误的 <time> 标签，行为与 naive 分支不一致。
    # 注意 UTC+x 时区下本地 1970 年初可能对应负时间戳，故下界取 1971。
    if dt.year < 1971 or dt.year > 2037:
        return None
    try:
        if dt.tzinfo is not None:
            utc_dt = dt.astimezone(timezone.utc)
        else:
            import time as _time
            timestamp = (_time.mktime(dt.timetuple())
                         + dt.microsecond / 1_000_000)
            utc_dt = datetime.fromtimestamp(timestamp, tz=timezone.utc)
        return utc_dt.strftime('%Y-%m-%dT%H:%M:%S.%f')[:-3] + 'Z'
    except (OverflowError, ValueError, OSError):
        # mktime 范围限制或系统时区问题，返回 None 由调用方处理
        return None


def create_gpx_element(points, name="Image Geo Data"):
    """从数据点列表创建 GPX XML 元素树

    生成符合 GPX 1.1 规范的元素树，包含：
      - metadata（元数据：名称、时间）
      - trk/trkseg/trkpt（轨迹段和轨迹点）
      - wpt（航点，包含文件名信息）

    Args:
        points: 数据点字典列表（含 datetime, latitude, longitude, altitude, filename）
        name: GPX 轨道名称

    Returns:
        xml.etree.ElementTree.Element: GPX 根元素
    """
    root = ET.Element("gpx")
    root.set("version", "1.1")
    root.set("creator", "Image Geo Tagger")
    root.set("xmlns", "http://www.topografix.com/GPX/1/1")

    # 元数据
    metadata = ET.SubElement(root, "metadata")
    name_elem = ET.SubElement(metadata, "name")
    name_elem.text = name
    time_elem = ET.SubElement(metadata, "time")
    time_elem.text = _local_to_utc_str(datetime.now())

    # 只过滤无坐标的点。时间超出 mktime 支持范围（如被"清除拍摄日期"
    # 置为 0001-01-01）时仍导出坐标、仅省略 <time> 标签
    # （_local_to_utc_str 对超范围日期返回 None），避免整点静默丢失
    def _clean_altitude(value):
        try:
            alt = float(value) if value is not None else None
        except (ValueError, TypeError):
            return None
        return alt if (alt is not None and math.isfinite(alt)) else None

    sorted_items = sorted(
        [dict(p, datetime=parse_any_datetime(p.get('datetime')),
              altitude=_clean_altitude(p.get('altitude'))) for p in points
         if p.get('latitude') is not None
         and p.get('longitude') is not None],
        key=lambda x: x['datetime'] or datetime.min
    )

    # 生成轨迹段（trkseg）
    if sorted_items:
        trk = ET.SubElement(root, "trk")
        trk_name = ET.SubElement(trk, "name")
        trk_name.text = name
        trkseg = ET.SubElement(trk, "trkseg")

        for item in sorted_items:
            trkpt = ET.SubElement(trkseg, "trkpt")
            # 8 位小数（1e-8 度 ≈ 1 毫米），与 format_gps_coord 的显示精度一致
            trkpt.set("lat", f"{item['latitude']:.8f}")
            trkpt.set("lon", f"{item['longitude']:.8f}")
            if item.get('altitude') is not None:
                ele = ET.SubElement(trkpt, "ele")
                ele.text = f"{item['altitude']:.2f}"
            time_str = _local_to_utc_str(item['datetime'])
            if time_str is not None:
                t = ET.SubElement(trkpt, "time")
                t.text = time_str

    # 生成航点（wpt），包含文件名
    for item in sorted_items:
        wpt = ET.SubElement(root, "wpt")
        wpt.set("lat", f"{item['latitude']:.8f}")
        wpt.set("lon", f"{item['longitude']:.8f}")
        if item.get('altitude') is not None:
            ele = ET.SubElement(wpt, "ele")
            ele.text = f"{item['altitude']:.2f}"
        n = ET.SubElement(wpt, "name")
        n.text = item.get('filename') or "Point"
        time_str = _local_to_utc_str(item.get('datetime'))
        if time_str is not None:
            t = ET.SubElement(wpt, "time")
            t.text = time_str

    return root
