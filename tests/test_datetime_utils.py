"""utils/datetime_utils 时区归一化单元测试"""
from datetime import datetime, timezone, timedelta

from utils.datetime_utils import to_local_naive


class TestToLocalNaive:
    def test_none(self):
        assert to_local_naive(None) is None

    def test_naive_passthrough(self):
        dt = datetime(2024, 1, 15, 10, 30, 45)
        assert to_local_naive(dt) is dt  # 原样返回同一对象

    def test_aware_to_local(self):
        aware = datetime(2024, 1, 15, 10, 30, 45, tzinfo=timezone.utc)
        result = to_local_naive(aware)
        assert result.tzinfo is None
        assert result == aware.astimezone().replace(tzinfo=None)

    def test_aware_offset(self):
        aware = datetime(2024, 1, 15, 10, 30, 45, tzinfo=timezone(timedelta(hours=8)))
        result = to_local_naive(aware)
        assert result.tzinfo is None
        assert result == aware.astimezone().replace(tzinfo=None)
