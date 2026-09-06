"""services/geo_processor 时间匹配算法单元测试"""
from datetime import datetime

from models.gps_data import GpsPoint
from services.geo_processor import _find_closest_by_time


def _refs(*timestamps):
    """构造按时间排序的参考点列表（每个点 1 分钟间隔）"""
    pts = [GpsPoint(ts, 35.0, 116.0) for ts in timestamps]
    pts.sort(key=lambda x: x.timestamp)
    return pts


class TestFindClosestByTime:
    def test_exact_match(self):
        refs = _refs(
            datetime(2024, 1, 1, 10, 0, 0),
            datetime(2024, 1, 1, 11, 0, 0),
            datetime(2024, 1, 1, 12, 0, 0),
        )
        closest = _find_closest_by_time(datetime(2024, 1, 1, 11, 0, 0), refs, 30)
        assert closest.timestamp == datetime(2024, 1, 1, 11, 0, 0)

    def test_nearest_in_threshold(self):
        refs = _refs(
            datetime(2024, 1, 1, 10, 0, 0),
            datetime(2024, 1, 1, 11, 0, 0),
        )
        # 10:50 距 11:00（10 分钟）比距 10:00（50 分钟）更近
        closest = _find_closest_by_time(datetime(2024, 1, 1, 10, 50, 0), refs, 30)
        assert closest.timestamp == datetime(2024, 1, 1, 11, 0, 0)

    def test_outside_threshold_returns_none(self):
        refs = _refs(datetime(2024, 1, 1, 10, 0, 0))
        # 9:00 距 10:00 有 60 分钟，超过 30 分钟阈值
        assert _find_closest_by_time(datetime(2024, 1, 1, 9, 0, 0), refs, 30) is None

    def test_boundary_equals_threshold(self):
        refs = _refs(datetime(2024, 1, 1, 10, 0, 0))
        # 恰好 30 分钟差（阈值边界）应视为匹配
        closest = _find_closest_by_time(datetime(2024, 1, 1, 10, 30, 0), refs, 30)
        assert closest is not None

    def test_empty_refs(self):
        assert _find_closest_by_time(datetime(2024, 1, 1, 10, 0, 0), [], 30) is None

    def test_left_side_nearest(self):
        # 目标在第一个点左侧，但仍在阈值内
        refs = _refs(
            datetime(2024, 1, 1, 10, 0, 0),
            datetime(2024, 1, 1, 12, 0, 0),
        )
        closest = _find_closest_by_time(datetime(2024, 1, 1, 10, 5, 0), refs, 30)
        assert closest.timestamp == datetime(2024, 1, 1, 10, 0, 0)
