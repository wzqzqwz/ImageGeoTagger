"""坐标系转换工具（WGS84 / GCJ-02 / BD-09）

照片 EXIF GPS 坐标为 WGS84（国际标准，OSM 等直接使用）。
中国大陆的在线地图使用加密坐标系：
  - GCJ-02（国测局坐标）：高德地图、腾讯地图、Apple 地图（中国大陆）
  - BD-09：百度地图（在 GCJ-02 基础上再做一次偏移）
中国香港、中国澳门、中国台湾及海外地区直接使用 WGS84，不做偏移。
"""

import math

# GCJ-02 偏移算法使用的椭球参数（克拉索夫斯基椭球）
_A = 6378245.0
_EE = 0.00669342162296594323
_X_PI = math.pi * 3000.0 / 180.0

# 中国大陆粗略范围（经度 72.004~137.8347，纬度 0.8293~55.8271）
_CN_LAT_MIN, _CN_LAT_MAX = 0.8293, 55.8271
_CN_LON_MIN, _CN_LON_MAX = 72.004, 137.8347

# 香港、澳门、台湾使用 WGS84，需从偏移范围内排除
# 每个元素为 (lat_min, lat_max, lon_min, lon_max)
_WGS84_REGIONS = (
    (22.13, 22.58, 113.80, 114.50),  # 中国香港
    (22.05, 22.25, 113.50, 113.65),  # 中国澳门
    (21.80, 25.40, 119.20, 122.10),  # 中国台湾
)


def _in_bbox(lat, lon, lat_min, lat_max, lon_min, lon_max):
    return lat_min <= lat <= lat_max and lon_min <= lon <= lon_max


def out_of_china(lat, lon):
    """判断坐标是否在中国大陆加密坐标系适用范围之外。

    返回 True 表示无需做 GCJ-02/BD-09 偏移（海外及港澳台）。
    """
    if not _in_bbox(lat, lon, _CN_LAT_MIN, _CN_LAT_MAX, _CN_LON_MIN, _CN_LON_MAX):
        return True
    for box in _WGS84_REGIONS:
        if _in_bbox(lat, lon, *box):
            return True
    return False


def _transform_lat(x, y):
    ret = (-100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y
           + 0.2 * math.sqrt(abs(x)))
    ret += (20.0 * math.sin(6.0 * x * math.pi)
            + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * math.pi)
            + 40.0 * math.sin(y / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * math.pi)
            + 320.0 * math.sin(y * math.pi / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lon(x, y):
    ret = (300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y
           + 0.1 * math.sqrt(abs(x)))
    ret += (20.0 * math.sin(6.0 * x * math.pi)
            + 20.0 * math.sin(2.0 * x * math.pi)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * math.pi)
            + 40.0 * math.sin(x / 3.0 * math.pi)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * math.pi)
            + 300.0 * math.sin(x / 30.0 * math.pi)) * 2.0 / 3.0
    return ret


def wgs84_to_gcj02(lat, lon):
    """WGS84 → GCJ-02（高德/腾讯/Apple 地图中国大陆）。

    海外及港澳台坐标原样返回。
    """
    if out_of_china(lat, lon):
        return lat, lon
    dlat = _transform_lat(lon - 105.0, lat - 35.0)
    dlon = _transform_lon(lon - 105.0, lat - 35.0)
    radlat = lat / 180.0 * math.pi
    magic = math.sin(radlat)
    magic = 1 - _EE * magic * magic
    sqrtmagic = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_A * (1 - _EE)) / (magic * sqrtmagic) * math.pi)
    dlon = (dlon * 180.0) / (_A / sqrtmagic * math.cos(radlat) * math.pi)
    return lat + dlat, lon + dlon


def gcj02_to_bd09(lat, lon):
    """GCJ-02 → BD-09（百度地图）。纯数学换算，不做区域判断。"""
    z = math.sqrt(lon * lon + lat * lat) + 0.00002 * math.sin(lat * _X_PI)
    theta = math.atan2(lat, lon) + 0.000003 * math.cos(lon * _X_PI)
    return z * math.sin(theta) + 0.006, z * math.cos(theta) + 0.0065


def wgs84_to_bd09(lat, lon):
    """WGS84 → BD-09（百度地图）。海外及港澳台坐标原样返回。"""
    if out_of_china(lat, lon):
        return lat, lon
    gcj_lat, gcj_lon = wgs84_to_gcj02(lat, lon)
    return gcj02_to_bd09(gcj_lat, gcj_lon)


def gcj02_to_wgs84(lat, lon):
    """GCJ-02 → WGS84（高德/腾讯/Apple 地图中国大陆 → 照片 EXIF 标准）。

    使用迭代逼近求逆，精度优于 1e-9 度（约 0.1 毫米）。
    海外及港澳台坐标原样返回。
    """
    if out_of_china(lat, lon):
        return lat, lon
    wgs_lat, wgs_lon = lat, lon
    for _ in range(10):
        gcj_lat, gcj_lon = wgs84_to_gcj02(wgs_lat, wgs_lon)
        dlat = gcj_lat - lat
        dlon = gcj_lon - lon
        wgs_lat -= dlat
        wgs_lon -= dlon
        if abs(dlat) < 1e-10 and abs(dlon) < 1e-10:
            break
    return wgs_lat, wgs_lon


def bd09_to_gcj02(lat, lon):
    """BD-09 → GCJ-02（百度地图 → 高德/腾讯/Apple）。纯数学换算，不做区域判断。"""
    x = lon - 0.0065
    y = lat - 0.006
    z = math.sqrt(x * x + y * y) - 0.00002 * math.sin(y * _X_PI)
    theta = math.atan2(y, x) - 0.000003 * math.cos(x * _X_PI)
    return z * math.sin(theta), z * math.cos(theta)


def bd09_to_wgs84(lat, lon):
    """BD-09 → WGS84（百度地图 → 照片 EXIF 标准）。海外及港澳台坐标原样返回。"""
    if out_of_china(lat, lon):
        return lat, lon
    gcj_lat, gcj_lon = bd09_to_gcj02(lat, lon)
    return gcj02_to_wgs84(gcj_lat, gcj_lon)


def to_wgs84(lat, lon, coord_system='wgs84'):
    """把指定坐标系的坐标转换为 WGS84。

    coord_system 取值：'wgs84' / 'gcj02' / 'bd09'，未知值按 WGS84 处理。
    """
    if coord_system == 'gcj02':
        return gcj02_to_wgs84(lat, lon)
    if coord_system == 'bd09':
        return bd09_to_wgs84(lat, lon)
    return lat, lon
