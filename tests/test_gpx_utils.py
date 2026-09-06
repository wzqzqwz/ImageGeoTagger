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
