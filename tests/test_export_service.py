"""services/export_service CSV 注入防护单元测试"""
from services.export_service import csv_safe


class TestCsvSafe:
    def test_equals_prefix(self):
        assert csv_safe("=cmd|' /C calc'!A0") == "'=cmd|' /C calc'!A0"

    def test_plus_prefix(self):
        assert csv_safe("+1+2") == "'+1+2"

    def test_minus_prefix(self):
        assert csv_safe("-1+2") == "'-1+2"

    def test_at_prefix(self):
        assert csv_safe("@SUM(A1)") == "'@SUM(A1)"

    def test_tab_prefix(self):
        assert csv_safe("\tfoo") == "'\tfoo"

    def test_cr_prefix(self):
        assert csv_safe("\rfoo") == "'\rfoo"

    def test_normal_untouched(self):
        assert csv_safe("IMG_0001.jpg") == "IMG_0001.jpg"

    def test_empty(self):
        assert csv_safe("") == ""

    def test_non_string(self):
        # 输入非字符串（如数字）应被转为字符串处理
        assert csv_safe(123) == "123"
        assert csv_safe(-5) == "'-5"
