"""utils/gpx_utils 核心函数单元测试"""
from datetime import datetime, timezone

from utils.gpx_utils import parse_gpx_time, _reject_unsafe_xml


class TestParseGpxTime:
    def test_utc_z(self):
        dt = parse_gpx_time("2024-01-15T10:30:45Z")
        expected = datetime(2024, 1, 15, 10, 30, 45, tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
        assert dt == expected

    def test_lowercase_z(self):
        # 兼容非标准的小写 z 后缀
        dt = parse_gpx_time("2024-01-15T10:30:45z")
        expected = datetime(2024, 1, 15, 10, 30, 45, tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
        assert dt == expected

    def test_fractional_seconds(self):
        dt = parse_gpx_time("2024-01-15T10:30:45.500Z")
        expected = datetime(2024, 1, 15, 10, 30, 45, 500000, tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
        assert dt == expected

    def test_naive_no_tz(self):
        assert parse_gpx_time("2024-01-15T10:30:45") == datetime(2024, 1, 15, 10, 30, 45)

    def test_invalid(self):
        assert parse_gpx_time("garbage") is None


class TestRejectUnsafeXml:
    def test_safe(self, tmp_path):
        p = tmp_path / "safe.gpx"
        p.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<gpx version="1.1"><trk><trkseg>'
            '<trkpt lat="1.0" lon="2.0"><time>2024-01-01T00:00:00Z</time></trkpt>'
            '</trkseg></trk></gpx>',
            encoding='utf-8')
        assert _reject_unsafe_xml(str(p)) is False

    def test_rejects_doctype(self, tmp_path):
        p = tmp_path / "evil.gpx"
        p.write_text(
            '<?xml version="1.0"?>\n'
            '<!DOCTYPE gpx [<!ENTITY a "b">]>\n'
            '<gpx></gpx>',
            encoding='utf-8')
        assert _reject_unsafe_xml(str(p)) is True

    def test_rejects_entity(self, tmp_path):
        p = tmp_path / "evil2.gpx"
        p.write_text('<?xml version="1.0"?><!ENTITY x "y"><gpx/>', encoding='utf-8')
        assert _reject_unsafe_xml(str(p)) is True


class TestLocalToUtcStr:
    def test_naive_keeps_microseconds(self):
        # P3-9: naive 分支曾丢微秒，与 aware 分支精度不一致
        from utils.gpx_utils import _local_to_utc_str
        dt = datetime(2024, 1, 15, 10, 30, 45, 123456)
        s = _local_to_utc_str(dt)
        assert s is not None and s.endswith('.123Z')
        # 与 aware 分支（同一本地时刻）结果一致
        assert s == _local_to_utc_str(dt.astimezone())

    def test_out_of_range_returns_none(self):
        from utils.gpx_utils import _local_to_utc_str
        assert _local_to_utc_str(datetime(1, 1, 1, 0, 0, 0)) is None
        assert _local_to_utc_str(None) is None


class TestGpxCoordSystemDetection:
    """GPX <metadata>/<extensions> 非标准坐标系声明识别与自动转换"""

    @staticmethod
    def _write(tmp_path, body, name='coords.gpx'):
        p = tmp_path / name
        p.write_text(body, encoding='utf-8')
        return str(p)

    @staticmethod
    def _point(lat, lon, extra=''):
        return (
            '<trkpt lat="%s" lon="%s"><ele>12.5</ele>'
            '<time>2024-01-15T10:30:45Z</time>%s</trkpt>' % (lat, lon, extra)
        )

    def test_metadata_extension_gcj02_converted(self, tmp_path):
        from utils.coord_utils import gcj02_to_wgs84
        from utils.gpx_utils import parse_gpx_file
        lat, lon = 31.230416, 121.473701
        path = self._write(tmp_path, (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1"'
            ' xmlns:app="http://example.com/app">'
            '<metadata><extensions>'
            '<app:coord_type>gcj02</app:coord_type>'
            '</extensions></metadata>'
            '<trk><trkseg>' + self._point(lat, lon) + '</trkseg></trk></gpx>'))
        pts = parse_gpx_file(path)
        assert len(pts) == 1
        exp_lat, exp_lon = gcj02_to_wgs84(lat, lon)
        assert abs(pts[0]['latitude'] - exp_lat) < 1e-9
        assert abs(pts[0]['longitude'] - exp_lon) < 1e-9
        assert abs(pts[0]['altitude'] - 12.5) < 1e-9
        # 确实发生了偏移，不是原样返回
        assert abs(pts[0]['latitude'] - lat) > 1e-4

    def test_metadata_direct_child_bd09_converted(self, tmp_path):
        from utils.coord_utils import bd09_to_wgs84
        from utils.gpx_utils import parse_gpx_file
        lat, lon = 39.915, 116.404
        path = self._write(tmp_path, (
            '<gpx version="1.1"><metadata><coord_type>BD-09</coord_type>'
            '</metadata><trk><trkseg>' + self._point(lat, lon) +
            '</trkseg></trk></gpx>'))
        pts = parse_gpx_file(path)
        assert len(pts) == 1
        exp_lat, exp_lon = bd09_to_wgs84(lat, lon)
        assert abs(pts[0]['latitude'] - exp_lat) < 1e-9
        assert abs(pts[0]['longitude'] - exp_lon) < 1e-9
        assert abs(pts[0]['latitude'] - lat) > 1e-4

    def test_root_extension_camel_case_gcj02_converted(self, tmp_path):
        from utils.coord_utils import gcj02_to_wgs84
        from utils.gpx_utils import parse_gpx_file
        lat, lon = 30.6586, 104.0648
        path = self._write(tmp_path, (
            '<gpx version="1.1" xmlns:app="http://example.com/app">'
            '<extensions><app:coordSystem>GCJ-02</app:coordSystem></extensions>'
            '<trk><trkseg>' + self._point(lat, lon) + '</trkseg></trk></gpx>'))
        pts = parse_gpx_file(path)
        exp_lat, exp_lon = gcj02_to_wgs84(lat, lon)
        assert abs(pts[0]['latitude'] - exp_lat) < 1e-9
        assert abs(pts[0]['longitude'] - exp_lon) < 1e-9

    def test_root_attribute_declaration_converted(self, tmp_path):
        from utils.coord_utils import gcj02_to_wgs84
        from utils.gpx_utils import parse_gpx_file
        lat, lon = 23.1291, 113.2644
        path = self._write(tmp_path, (
            '<gpx version="1.1" coord_type="gcj02"><trk><trkseg>' +
            self._point(lat, lon) + '</trkseg></trk></gpx>'))
        pts = parse_gpx_file(path)
        exp_lat, exp_lon = gcj02_to_wgs84(lat, lon)
        assert abs(pts[0]['latitude'] - exp_lat) < 1e-9
        assert abs(pts[0]['longitude'] - exp_lon) < 1e-9

    def test_key_value_extension_converted(self, tmp_path):
        from utils.coord_utils import gcj02_to_wgs84
        from utils.gpx_utils import parse_gpx_file
        lat, lon = 31.230416, 121.473701
        path = self._write(tmp_path, (
            '<gpx version="1.1" xmlns:app="http://example.com/app">'
            '<extensions><app:meta key="coord_type" value="gcj02"/></extensions>'
            '<trk><trkseg>' + self._point(lat, lon) + '</trkseg></trk></gpx>'))
        pts = parse_gpx_file(path)
        exp_lat, exp_lon = gcj02_to_wgs84(lat, lon)
        assert abs(pts[0]['latitude'] - exp_lat) < 1e-9
        assert abs(pts[0]['longitude'] - exp_lon) < 1e-9

    def test_point_extension_declaration_converted(self, tmp_path):
        from utils.coord_utils import gcj02_to_wgs84
        from utils.gpx_utils import parse_gpx_file
        lat, lon = 31.230416, 121.473701
        extra = '<extensions><coord_type>gcj02</coord_type></extensions>'
        path = self._write(tmp_path, (
            '<gpx version="1.1"><trk><trkseg>' +
            self._point(lat, lon, extra) +
            self._point(lat + 0.001, lon + 0.001, extra) +
            '</trkseg></trk></gpx>'))
        pts = parse_gpx_file(path)
        assert len(pts) == 2
        exp_lat, exp_lon = gcj02_to_wgs84(lat, lon)
        assert abs(pts[0]['latitude'] - exp_lat) < 1e-9
        assert abs(pts[0]['longitude'] - exp_lon) < 1e-9

    def test_no_declaration_or_explicit_wgs84_keeps_raw(self, tmp_path):
        from utils.gpx_utils import parse_gpx_file
        lat, lon = 31.230416, 121.473701
        plain = self._write(tmp_path, (
            '<gpx version="1.1"><trk><trkseg>' +
            self._point(lat, lon) + '</trkseg></trk></gpx>'), 'plain.gpx')
        wgs = self._write(tmp_path, (
            '<gpx version="1.1"><metadata><extensions>'
            '<coord_type>wgs84</coord_type></extensions></metadata>'
            '<trk><trkseg>' + self._point(lat, lon) +
            '</trkseg></trk></gpx>'), 'wgs.gpx')
        for path in (plain, wgs):
            pts = parse_gpx_file(path)
            assert pts[0]['latitude'] == lat
            assert pts[0]['longitude'] == lon

    def test_conflicting_declarations_fall_back_to_wgs84(self, tmp_path):
        from utils.gpx_utils import parse_gpx_file
        lat, lon = 31.230416, 121.473701
        path = self._write(tmp_path, (
            '<gpx version="1.1" xmlns:app="http://example.com/app">'
            '<metadata><extensions><coord_type>gcj02</coord_type></extensions>'
            '</metadata>'
            '<extensions><app:coord_type>bd09</app:coord_type></extensions>'
            '<trk><trkseg>' + self._point(lat, lon) + '</trkseg></trk></gpx>'))
        pts = parse_gpx_file(path)
        assert len(pts) == 1
        assert pts[0]['latitude'] == lat
        assert pts[0]['longitude'] == lon

    def test_detect_helper_states(self):
        from xml.etree import ElementTree as ET
        from utils.gpx_utils import _detect_gpx_coord_system
        assert _detect_gpx_coord_system(ET.fromstring('<gpx/>')) == (
            'wgs84', 'default')
        assert _detect_gpx_coord_system(ET.fromstring(
            '<gpx><metadata><extensions><coord_type>gcj02</coord_type>'
            '</extensions></metadata></gpx>')) == ('gcj02', 'declared')
        assert _detect_gpx_coord_system(ET.fromstring(
            '<gpx><metadata><coord_type>gcj02</coord_type></metadata>'
            '<extensions><coord_type>bd09</coord_type></extensions></gpx>')) == (
            'wgs84', 'conflict')

    def test_classify_coord_value(self):
        from utils.gpx_utils import _classify_coord_value
        assert _classify_coord_value('gcj02') == 'gcj02'
        assert _classify_coord_value('GCJ-02') == 'gcj02'
        assert _classify_coord_value('高德坐标') == 'gcj02'
        assert _classify_coord_value('bd09') == 'bd09'
        assert _classify_coord_value('Baidu') == 'bd09'
        assert _classify_coord_value('WGS 84') == 'wgs84'
        assert _classify_coord_value('EPSG:4326') == 'wgs84'
        # BD09MC 单位为米，不能按 BD-09 经纬度处理
        assert _classify_coord_value('BD09MC') is None
        # 同时含多个坐标系标识（歧义）不转换
        assert _classify_coord_value('WGS84/GCJ02') is None
        assert _classify_coord_value('unknown') is None
        assert _classify_coord_value(None) is None
