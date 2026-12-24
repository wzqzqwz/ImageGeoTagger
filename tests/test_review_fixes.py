"""本轮全量审核修复的回归测试

覆盖：
- Tk 拖放数据解析（file:// URI、花括号/引号包裹、字面 % 保留）
- 更改拍摄日期模式 skip_existing 分类一致性
- GPX 导出再导入不重复计数（trkpt 与 wpt 双份输出）
- _local_to_utc_str 对 aware 日期的年份范围保护
- 统计报告排除 datetime.min 哨兵日期
- 媒体扫描器在末尾连续跳过时仍推进进度/日志到 100%
- 试运行（dry run）遵循 skip_existing 选项
"""
import os
from datetime import datetime, timezone


class TestParseDroppedPaths:
    def test_braced_path_with_space(self):
        from utils.platform_utils import parse_dropped_paths
        assert parse_dropped_paths('{/Users/a b/My Photos}') == ['/Users/a b/My Photos']

    def test_file_uri_percent_decoded(self):
        from utils.platform_utils import parse_dropped_paths
        assert parse_dropped_paths('file:///Users/x/My%20Photos') == ['/Users/x/My Photos']

    def test_localhost_file_uri(self):
        from utils.platform_utils import parse_dropped_paths
        assert parse_dropped_paths('{file://localhost/Users/x/a%20b}') == ['/Users/x/a b']

    def test_unc_file_uri(self):
        from utils.platform_utils import parse_dropped_paths
        assert parse_dropped_paths(
            'file://server/share/My%20File.jpg') == ['//server/share/My File.jpg']

    def test_windows_drive_uri(self):
        from utils.platform_utils import parse_dropped_paths
        expected = ['C:/Users/a'] if os.name == 'nt' else ['/C:/Users/a']
        assert parse_dropped_paths('file:///C:/Users/a') == expected

    def test_plain_path_keeps_literal_percent(self):
        from utils.platform_utils import parse_dropped_paths
        assert parse_dropped_paths('/Users/x/100%20done') == ['/Users/x/100%20done']

    def test_quoted_path(self):
        from utils.platform_utils import parse_dropped_paths
        assert parse_dropped_paths('"/Users/x/a b"') == ['/Users/x/a b']

    def test_empty(self):
        from utils.platform_utils import parse_dropped_paths
        assert parse_dropped_paths('') == []
        assert parse_dropped_paths(None) == []


class TestClassifyChangeDate:
    def test_no_existing_with_parsed(self):
        from ui.date_tab import _classify_change_date
        from models.media_file import FileStatus
        for skip in (True, False):
            assert _classify_change_date(None, True, skip) == FileStatus.PENDING_DATE_CHANGE

    def test_no_existing_without_parsed(self):
        from ui.date_tab import _classify_change_date
        from models.media_file import FileStatus
        assert _classify_change_date(None, False, True) == FileStatus.PARSE_FAILED

    def test_existing_respects_skip_option(self):
        from ui.date_tab import _classify_change_date
        from models.media_file import FileStatus
        existing = datetime(2024, 1, 15, 10, 30, 45)
        # 勾选跳过：已有日期无需处理（即使文件名可解析）
        assert _classify_change_date(existing, True, True) == FileStatus.NO_DATE_NEEDED
        # 取消勾选：有文件名日期则待修改，否则无法完成更改
        assert _classify_change_date(existing, True, False) == FileStatus.PENDING_DATE_CHANGE
        assert _classify_change_date(existing, False, False) == FileStatus.PARSE_FAILED

    def test_sentinel_datetime_min_treated_as_missing(self):
        from ui.date_tab import _classify_change_date
        from models.media_file import FileStatus
        assert _classify_change_date(datetime.min, True, True) == FileStatus.PENDING_DATE_CHANGE


class TestGpxRoundTrip:
    def _write(self, tmp_path, root, name='out.gpx'):
        from xml.etree import ElementTree as ET
        path = tmp_path / name
        path.write_text(ET.tostring(root, encoding='unicode'), encoding='utf-8')
        return str(path)

    def test_export_then_import_does_not_duplicate_points(self, tmp_path):
        from utils.gpx_utils import create_gpx_element, parse_gpx_file
        pts = [
            {'datetime': datetime(2024, 1, 15, 10, 30, 45),
             'latitude': 35.12345678, 'longitude': 116.12345678,
             'altitude': 50.0, 'filename': 'a.jpg'},
            {'datetime': datetime(2024, 1, 15, 10, 32, 0),
             'latitude': 35.2, 'longitude': 116.2,
             'altitude': 55.5, 'filename': 'b.jpg'},
        ]
        root = create_gpx_element(pts)
        gpx_path = self._write(tmp_path, root)
        with open(gpx_path, encoding='utf-8') as f:
            text = f.read()
        # 导出仍保留 trkpt + wpt 双份输出（兼容只显示航点的地图软件）
        assert text.count('<trkpt ') == 2
        assert text.count('<wpt ') == 2
        # 重新导入应去重为 2 个点，而不是 4 个
        parsed = parse_gpx_file(gpx_path)
        assert len(parsed) == 2
        assert abs(parsed[0]['latitude'] - 35.12345678) < 1e-7
        assert abs(parsed[1]['longitude'] - 116.2) < 1e-7

    def test_wpt_only_file_still_parses(self, tmp_path):
        from utils.gpx_utils import parse_gpx_file
        p = tmp_path / 'wpt_only.gpx'
        p.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
            '<wpt lat="35.0" lon="116.0"><time>2024-01-15T10:30:45Z</time></wpt>'
            '<wpt lat="35.1" lon="116.1"><time>2024-01-15T10:31:00Z</time></wpt>'
            '</gpx>', encoding='utf-8')
        assert len(parse_gpx_file(str(p))) == 2

    def test_rtept_only_file_still_parses(self, tmp_path):
        from utils.gpx_utils import parse_gpx_file
        p = tmp_path / 'rte.gpx'
        p.write_text(
            '<gpx version="1.1"><rte>'
            '<rtept lat="35.0" lon="116.0"><time>2024-01-15T10:30:45Z</time></rtept>'
            '</rte></gpx>', encoding='utf-8')
        assert len(parse_gpx_file(str(p))) == 1


class TestLocalToUtcStrAwareRange:
    def test_aware_out_of_range_returns_none(self):
        from utils.gpx_utils import _local_to_utc_str
        assert _local_to_utc_str(datetime(1, 1, 1, 0, 0, 0, tzinfo=timezone.utc)) is None
        assert _local_to_utc_str(datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone.utc)) is None

    def test_aware_valid(self):
        from utils.gpx_utils import _local_to_utc_str
        dt = datetime(2024, 1, 15, 10, 30, 45, 123000, tzinfo=timezone.utc)
        assert _local_to_utc_str(dt) == '2024-01-15T10:30:45.123Z'


class TestStatisticsSentinel:
    def test_generate_statistics_excludes_datetime_min(self):
        from models.gps_data import GpsPoint
        from services.export_service import generate_statistics
        a = [{'filename': 'cleared.jpg', 'dt': datetime.min, 'file_size': 10}]
        b = [{'filename': 'ok.jpg', 'dt': datetime(2024, 5, 1, 12, 0, 0),
              'file_size': 20}]
        gps = [GpsPoint(datetime.min, 35.0, 116.0),
               GpsPoint(datetime(2024, 5, 1, 12, 0, 0), 35.1, 116.1)]
        stats = generate_statistics(a, b, gps)
        assert '0001' not in stats
        assert '2024-05-01 12:00:00' in stats


class TestScannerProgressOnSkippedTail:
    def test_progress_reaches_100_when_all_skipped(self, tmp_path, monkeypatch):
        """末尾文件全部被 only_process_with_date 跳过时，进度/日志也要到 100%"""
        from types import SimpleNamespace
        import services.media_scanner as ms
        for i in range(3):
            (tmp_path / f'img{i}.jpg').write_bytes(b'x')

        monkeypatch.setattr(
            ms, '_extract_file_info',
            lambda path, only_process_with_date=False: SimpleNamespace(
                dt=None, latitude=None, longitude=None))

        progress = []
        logs = []
        a, b, gps, total, skipped = ms.scan_folder(
            str(tmp_path),
            progress_callback=progress.append,
            only_process_with_date=True,
            log_callback=lambda d, t: logs.append((d, t)))
        assert total == 3
        assert skipped == 3
        assert a == [] and b == []
        assert progress and progress[-1] == 100
        assert logs and logs[-1] == (3, 3)


class TestParseAppleMapsCoordinates:
    """苹果地图（含 maps.apple.com.cn/place）链接中的坐标解析"""

    def test_apple_cn_place_coordinate_with_address_noise(self):
        from ui.dialogs import _parse_coordinates
        url = ('https://maps.apple.com.cn/place?place-id=I5A1B2C&auid=123456'
               '&address=100.5%20Example%20Road'
               '&coordinate=24.587492%2C117.055519&name=test&lsp=9902')
        assert _parse_coordinates(url) == ('24.587492', '117.055519', None)

    def test_apple_place_coordinate_plain_comma(self):
        from ui.dialogs import _parse_coordinates
        url = 'https://maps.apple.com/place?coordinate=39.9042,116.4074&name=test'
        assert _parse_coordinates(url) == ('39.9042', '116.4074', None)

    def test_apple_search_center(self):
        from ui.dialogs import _parse_coordinates
        url = 'https://maps.apple.com/search?query=coffee&center=51.507984,-0.128015'
        assert _parse_coordinates(url) == ('51.507984', '-0.128015', None)

    def test_apple_legacy_ll_and_q(self):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates(
            'https://maps.apple.com/?ll=48.8584%2C2.2945&z=16') == (
            '48.8584', '2.2945', None)
        assert _parse_coordinates(
            'https://maps.apple.com/?q=39.9042,116.4074') == (
            '39.9042', '116.4074', None)

    def test_plus_signs_and_reversed_order(self):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates(
            'https://maps.apple.com.cn/place?coordinate=%2B24.587492%2C%2B117.055519'
        ) == ('24.587492', '117.055519', None)
        # 经度在前时自动交换
        assert _parse_coordinates(
            'https://maps.apple.com.cn/place?coordinate=117.055519,24.587492'
        ) == ('24.587492', '117.055519', None)

    def test_osm_mlat_mlon(self):
        from ui.dialogs import _parse_coordinates
        url = 'https://www.openstreetmap.org/?mlat=35.5&mlon=116.5#map=15/35.5/116.5'
        assert _parse_coordinates(url) == ('35.5', '116.5', None)

    def test_plain_text_coordinates_still_work(self):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates('39.90882, 116.39747') == (
            '39.90882', '116.39747', None)

    def test_guihuayun_url_xy_lon_lat(self):
        from ui.dialogs import _parse_coordinates, _detect_coord_system
        # 规划云地址栏格式：?xy=经度,纬度（经度在前，GCJ-02）
        url = 'https://guihuayun.com/maps/getxy.php?xy=116.397470%2C39.908820'
        assert _parse_coordinates(url) == ('39.908820', '116.397470', None)
        assert _detect_coord_system(url) == 'gcj02'
        # 未编码逗号与新疆等经度 < 90 地区仍按「经度,纬度」强制顺序
        url2 = 'https://guihuayun.com/maps/getxy.php?xy=75.989100,39.467700'
        assert _parse_coordinates(url2) == ('39.467700', '75.989100', None)
        assert _detect_coord_system(url2) == 'gcj02'


class TestDryRunSkipExisting:
    def test_dry_run_marks_existing_as_skipped(self):
        from ui.date_tab import DateTab
        from models.media_file import FileStatus
        self_obj = DateTab.__new__(DateTab)
        fi = {'original_date': '2024-01-15 10:30:45', 'new_date': '2024-02-01 08:00:00'}
        # 返回待回填字典（worker 不直接改写 fi），回填后状态与旧版一致
        updates = DateTab._process_single_file_change_date(
            self_obj, fi, dry_run=True, skip_existing=True)
        assert updates['status'] == FileStatus.NO_DATE_NEEDED

    def test_dry_run_without_existing_or_without_skip(self):
        from ui.date_tab import DateTab
        from models.media_file import FileStatus
        self_obj = DateTab.__new__(DateTab)
        fi = {'original_date': None}
        updates = DateTab._process_single_file_change_date(
            self_obj, fi, dry_run=True, skip_existing=True)
        assert updates['status'] == FileStatus.DRY_RUN_DATE_CHANGED

        fi2 = {'original_date': '2024-01-15 10:30:45',
               'new_date': '2024-02-01 08:00:00'}
        updates2 = DateTab._process_single_file_change_date(
            self_obj, fi2, dry_run=True, skip_existing=False)
        assert updates2['status'] == FileStatus.DRY_RUN_DATE_CHANGED
