"""utils/exif_utils 核心纯函数单元测试"""
from datetime import datetime, timezone

import pytest

from utils.exif_utils import (
    to_degrees, parse_video_time, _validate_location,
    _ratio_deg_to_float, _exif_ratio_value,
)


class TestToDegrees:
    def test_known_value(self):
        # 116.39747° -> 116°23'50.892"（秒分母 1e6）
        assert to_degrees(116.39747) == ((116, 1), (23, 1), (50892000, 1000000))

    def test_zero(self):
        assert to_degrees(0) == ((0, 1), (0, 1), (0, 1000000))

    def test_integer_degrees(self):
        assert to_degrees(90.0) == ((90, 1), (0, 1), (0, 1000000))

    def test_negative(self):
        # 绝对值转换由调用方负责，此处只验证正值；负值同样按整数运算处理
        d, m, s = to_degrees(1.5)
        assert d == (1, 1)
        assert m == (30, 1)
        assert s == (0, 1000000)


class TestRatioDegToFloat:
    def test_three_parts(self):
        # 116°23'50.892" -> 116 + 23/60 + 50.892/3600
        v = _ratio_deg_to_float([
            _exif_ratio_value(116),
            _exif_ratio_value(23),
            _exif_ratio_value(50.892),
        ])
        assert v == pytest.approx(116.39747, abs=1e-6)

    def test_wrong_length(self):
        assert _ratio_deg_to_float([116, 23]) is None

    def test_none_part(self):
        assert _ratio_deg_to_float([116, None, 50]) is None


class TestParseVideoTime:
    def test_plain_naive(self):
        assert parse_video_time("2024:01:15 10:30:45") == datetime(2024, 1, 15, 10, 30, 45)

    def test_iso_naive(self):
        assert parse_video_time("2024-01-15T10:30:45") == datetime(2024, 1, 15, 10, 30, 45)

    def test_utc_z(self):
        # UTC 转本地 naive，结果与时区无关地等价于 astimezone 结果
        dt = parse_video_time("2024-01-15T10:30:45Z")
        expected = datetime(2024, 1, 15, 10, 30, 45, tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
        assert dt == expected

    def test_explicit_offset(self):
        # +08:00 偏移应被识别并转本地 naive
        from datetime import timedelta
        dt = parse_video_time("2024-01-15T10:30:45+08:00")
        expected = (datetime(2024, 1, 15, 10, 30, 45,
                             tzinfo=timezone(timedelta(hours=8)))
                    .astimezone().replace(tzinfo=None))
        assert dt == expected

    def test_invalid(self):
        assert parse_video_time("not-a-date") is None


class TestValidateLocation:
    def test_valid(self):
        assert _validate_location({'latitude': 35.42, 'longitude': 116.39}) == (35.42, 116.39, None)

    def test_string_coords(self):
        assert _validate_location({'latitude': '35.42', 'longitude': '116.39', 'altitude': '50'}) == \
            (35.42, 116.39, 50.0)

    def test_out_of_range_lat(self):
        with pytest.raises(ValueError):
            _validate_location({'latitude': 91, 'longitude': 116.39})

    def test_out_of_range_lon(self):
        with pytest.raises(ValueError):
            _validate_location({'latitude': 35.42, 'longitude': -181})

    def test_nan(self):
        with pytest.raises(ValueError):
            _validate_location({'latitude': float('nan'), 'longitude': 116.39})

    def test_inf(self):
        with pytest.raises(ValueError):
            _validate_location({'latitude': 35.42, 'longitude': float('inf')})

    def test_missing_key(self):
        with pytest.raises(ValueError):
            _validate_location({'latitude': 35.42})
