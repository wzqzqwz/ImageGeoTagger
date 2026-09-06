"""utils/media_utils 核心纯函数单元测试"""
from datetime import datetime

from utils.media_utils import parse_datetime_from_filename, format_gps_coord


class TestParseDatetimeFromFilename:
    def test_compact_underscore(self):
        assert parse_datetime_from_filename("IMG_20240115_103045.jpg") == \
            datetime(2024, 1, 15, 10, 30, 45)

    def test_dashed_full(self):
        assert parse_datetime_from_filename("2024-01-15_10-30-45.jpg") == \
            datetime(2024, 1, 15, 10, 30, 45)

    def test_screenshot_naming(self):
        assert parse_datetime_from_filename("Screenshot_20240115-103000.png") == \
            datetime(2024, 1, 15, 10, 30, 0)

    def test_compact_no_separator(self):
        assert parse_datetime_from_filename("20240115103045.jpg") == \
            datetime(2024, 1, 15, 10, 30, 45)

    def test_time_first_underscore(self):
        # HHMMSS_YYYYMMDD（时间在前）
        assert parse_datetime_from_filename("103045_20240115.jpg") == \
            datetime(2024, 1, 15, 10, 30, 45)

    def test_date_only_dashed(self):
        assert parse_datetime_from_filename("2024-01-15.jpg") == datetime(2024, 1, 15)

    def test_date_only_compact(self):
        assert parse_datetime_from_filename("photo_20240115.jpg") == datetime(2024, 1, 15)

    def test_no_date(self):
        assert parse_datetime_from_filename("no_date_here.jpg") is None

    def test_empty_filename(self):
        assert parse_datetime_from_filename("") is None

    def test_invalid_date_not_matched(self):
        # 2024-13-40 是非法日期，应跳过该模式后返回 None（无其它可解析日期）
        assert parse_datetime_from_filename("2024-13-40.jpg") is None


class TestFormatGpsCoord:
    def test_normal(self):
        assert format_gps_coord(35.42029) == "35.42029"

    def test_removes_trailing_zeros(self):
        assert format_gps_coord(35.0) == "35"

    def test_none(self):
        assert format_gps_coord(None) == ""

    def test_long_tail(self):
        # 浮点长尾应被固定 8 位小数并去除尾零还原
        assert format_gps_coord(35.420289999999994) == "35.42029"
