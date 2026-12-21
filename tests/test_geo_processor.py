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


class TestFindFilesWithSameLocation:
    """P3-8: 高度容差按米计且可配置，不再与经纬度共用 1e-6"""

    def _make_app(self, files):
        import threading
        class App:
            pass
        app = App()
        app.lock = threading.Lock()
        app.a = files
        app.b = []
        return app

    def _f(self, lat, lon, alt):
        class F:
            pass
        f = F()
        f.latitude, f.longitude, f.altitude = lat, lon, alt
        return f

    def test_alt_tolerance_in_meters(self):
        from services.geo_processor import find_files_with_same_location
        app = self._make_app([
            self._f(35.0, 116.0, 50.0),
            self._f(35.0, 116.0, 50.5),
            self._f(35.0, 116.0, None),
            self._f(35.0, 116.0, 55.0),
        ])
        # 默认 1.0 米：50.0 与 50.5 匹配，无高度与 55.0 不匹配
        assert len(find_files_with_same_location(app, 35.0, 116.0, 50.0)) == 2
        # 收紧到 0.1 米：仅 50.0 匹配
        assert len(find_files_with_same_location(
            app, 35.0, 116.0, 50.0, alt_tolerance=0.1)) == 1
        # 目标无高度时忽略高度
        assert len(find_files_with_same_location(app, 35.0, 116.0, None)) == 4
