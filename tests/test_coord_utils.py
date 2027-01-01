"""坐标系转换与地图链接构造的单元测试"""
import urllib.parse

import pytest

from utils.coord_utils import (
    out_of_china, wgs84_to_gcj02, wgs84_to_bd09,
    gcj02_to_wgs84, bd09_to_wgs84, to_wgs84,
)

# 福建漳州南靖田螺坑土楼群（照片 EXIF 中的 WGS84 坐标）
SAMPLE_WGS = (24.58749199, 117.0555191)
SAMPLE_GCJ = (24.58478607318226, 117.06048162606146)
SAMPLE_BD = (24.59043206426429, 117.06704136207792)


class TestOutOfChina:
    def test_mainland_in_scope(self):
        assert out_of_china(39.9042, 116.4074) is False
        assert out_of_china(*SAMPLE_WGS) is False

    def test_overseas_out_of_scope(self):
        assert out_of_china(35.6762, 139.6503) is True   # 东京
        assert out_of_china(48.8566, 2.3522) is True     # 巴黎
        assert out_of_china(40.7128, -74.0060) is True   # 纽约

    def test_hk_macao_taiwan_out_of_scope(self):
        assert out_of_china(22.3193, 114.1694) is True   # 中国香港
        assert out_of_china(22.1987, 113.5439) is True   # 中国澳门
        assert out_of_china(25.0330, 121.5654) is True   # 中国台湾


class TestConversions:
    def test_wgs84_to_gcj02_known_point(self):
        lat, lon = wgs84_to_gcj02(*SAMPLE_WGS)
        assert lat == pytest.approx(SAMPLE_GCJ[0], abs=1e-7)
        assert lon == pytest.approx(SAMPLE_GCJ[1], abs=1e-7)

    def test_wgs84_to_bd09_known_point(self):
        lat, lon = wgs84_to_bd09(*SAMPLE_WGS)
        assert lat == pytest.approx(SAMPLE_BD[0], abs=1e-7)
        assert lon == pytest.approx(SAMPLE_BD[1], abs=1e-7)

    def test_shift_is_reasonable(self):
        # 中国大陆范围内偏移量应为数百米量级（约 0.001~0.01 度）
        lat, lon = wgs84_to_gcj02(39.9042, 116.4074)
        assert 0.001 < abs(lat - 39.9042) < 0.01
        assert 0.001 < abs(lon - 116.4074) < 0.01

    def test_overseas_unchanged(self):
        assert wgs84_to_gcj02(48.8566, 2.3522) == (48.8566, 2.3522)
        assert wgs84_to_bd09(48.8566, 2.3522) == (48.8566, 2.3522)

    def test_hk_macao_taiwan_unchanged(self):
        assert wgs84_to_gcj02(22.3193, 114.1694) == (22.3193, 114.1694)
        assert wgs84_to_bd09(22.3193, 114.1694) == (22.3193, 114.1694)
        assert wgs84_to_gcj02(25.0330, 121.5654) == (25.0330, 121.5654)

    def test_gcj02_to_wgs84_roundtrip(self):
        gcj = wgs84_to_gcj02(*SAMPLE_WGS)
        lat, lon = gcj02_to_wgs84(*gcj)
        assert lat == pytest.approx(SAMPLE_WGS[0], abs=1e-7)
        assert lon == pytest.approx(SAMPLE_WGS[1], abs=1e-7)

    def test_bd09_to_wgs84_roundtrip(self):
        bd = wgs84_to_bd09(*SAMPLE_WGS)
        lat, lon = bd09_to_wgs84(*bd)
        assert lat == pytest.approx(SAMPLE_WGS[0], abs=1e-6)
        assert lon == pytest.approx(SAMPLE_WGS[1], abs=1e-6)

    def test_to_wgs84_systems(self):
        # 已按 GCJ-02 保存的坐标（如旧版地图选择写入的坐标）应能还原
        lat, lon = to_wgs84(35.587792, 116.961707, 'gcj02')
        assert lat == pytest.approx(35.58804957, abs=1e-6)
        assert lon == pytest.approx(116.95615640, abs=1e-6)
        # 原样返回 WGS84 / 未知类型
        assert to_wgs84(35.587792, 116.961707, 'wgs84') == (35.587792, 116.961707)
        assert to_wgs84(35.587792, 116.961707, 'unknown') == (35.587792, 116.961707)
        # 海外坐标即使指定 gcj02/bd09 也不偏移
        assert to_wgs84(48.8566, 2.3522, 'gcj02') == (48.8566, 2.3522)
        assert to_wgs84(48.8566, 2.3522, 'bd09') == (48.8566, 2.3522)


class TestCoordSystemDetection:
    """粘贴地图链接时自动识别坐标系，避免二次转换导致偏移"""

    def test_apple_and_amap_are_gcj02(self):
        from ui.dialogs import _detect_coord_system
        assert _detect_coord_system(
            'https://maps.apple.com.cn/place?coordinate=35.587792%2C116.961707') == 'gcj02'
        assert _detect_coord_system(
            'https://uri.amap.com/marker?position=116.961707,35.587792') == 'gcj02'
        assert _detect_coord_system(
            'https://guihuayun.com/maps/getxy.php?xy=116.397470%2C39.908820'
        ) == 'gcj02'

    def test_baidu_is_bd09(self):
        from ui.dialogs import _detect_coord_system
        assert _detect_coord_system(
            'https://map.baidu.com/@116.96,35.58,17z') == 'bd09'

    def test_osm_is_wgs84(self):
        from ui.dialogs import _detect_coord_system
        assert _detect_coord_system(
            'https://www.openstreetmap.org/?mlat=35.587792&mlon=116.961707') == 'wgs84'

    def test_plain_coordinates_undetermined(self):
        from ui.dialogs import _detect_coord_system
        assert _detect_coord_system('35.587792, 116.961707') is None
        assert _detect_coord_system('') is None

    def test_convert_to_wgs84(self):
        from ui.dialogs import _convert_to_wgs84
        lat, lon = _convert_to_wgs84(35.587792, 116.961707, 'gcj02')
        assert lat == pytest.approx(35.58804957, abs=1e-6)
        assert lon == pytest.approx(116.95615640, abs=1e-6)
        assert _convert_to_wgs84(None, None, 'gcj02') == (None, None)


class TestShowLocationInMap:
    """show_location_in_map 必须按地图分别使用 GCJ-02 / BD-09 / WGS84"""

    def _run(self, monkeypatch, system, lat, lon, match=None, **extra):
        import webbrowser
        import ui.geo_tab as geo_tab

        opened = []

        def fake_open(url):
            opened.append(url)
            # 未指定 match 时首个链接即成功（与真实 webbrowser.open 成功即返回一致）
            return (match in url) if match else True

        monkeypatch.setattr(webbrowser, 'open', fake_open)

        class FakeApp:
            root = None

        class FakeSelf:
            app = FakeApp()

        attrs = {'latitude': lat, 'longitude': lon}
        attrs.update(extra)
        obj = type('obj', (object,), attrs)
        geo_tab.GeoTab.show_location_in_map(FakeSelf(), obj)
        return opened

    def test_first_url_is_apple_with_converted_coords(self, monkeypatch):
        # 以原程序 Windows 顺序为准：首条为 Apple 地图（GCJ-02），
        # 统一 Maps URL 的 /place?coordinate=&name= 让地点卡显示文件名
        lat, lon = SAMPLE_WGS
        opened = self._run(monkeypatch, 'Darwin', lat, lon,
                           filename='IMG_0001.JPG')
        assert len(opened) == 1
        apple = urllib.parse.unquote(opened[0])
        assert 'maps.apple.com/place' in apple
        assert f'coordinate={SAMPLE_GCJ[0]},{SAMPLE_GCJ[1]}' in apple
        assert 'name=IMG_0001.JPG' in apple
        assert 'll=' not in apple and 'q=' not in apple

    def test_all_urls_coordinate_systems(self, monkeypatch):
        # 让前 4 个失败以收集全部 5 个 URL；Windows 与 macOS 必须完全一致，
        # 顺序沿用原程序 Windows 下的 网站：Apple → 高德 → 百度 → 腾讯 → OSM
        import webbrowser
        import ui.geo_tab as geo_tab
        lat, lon = SAMPLE_WGS
        for system in ('Windows', 'Darwin'):
            opened = []

            def fake_open(url):
                opened.append(url)
                return len(opened) >= 5

            monkeypatch.setattr(webbrowser, 'open', fake_open)

            class FakeSelf:
                class app:
                    root = None

            obj = type('obj', (object,), {
                'latitude': lat, 'longitude': lon,
                'filename': 'IMG_0001.JPG'})
            geo_tab.GeoTab.show_location_in_map(FakeSelf(), obj)

            assert len(opened) == 5, system
            apple, amap, bmap, tmap, osm = [urllib.parse.unquote(u) for u in opened]
            # Apple / 高德 / 腾讯：GCJ-02
            assert 'maps.apple.com/place' in apple
            assert f'coordinate={SAMPLE_GCJ[0]},{SAMPLE_GCJ[1]}' in apple
            assert 'name=IMG_0001.JPG' in apple
            assert 'uri.amap.com/marker' in amap
            assert f'position={SAMPLE_GCJ[1]},{SAMPLE_GCJ[0]}' in amap
            assert 'coordinate=gaode' in amap
            assert 'name=IMG_0001.JPG' in amap
            assert 'apis.map.qq.com/uri/v1/marker' in tmap
            assert f'coord:{SAMPLE_GCJ[0]},{SAMPLE_GCJ[1]}' in tmap
            assert 'title:IMG_0001.JPG' in tmap
            # 百度：BD-09
            assert 'api.map.baidu.com/marker' in bmap
            assert f'location={SAMPLE_BD[0]},{SAMPLE_BD[1]}' in bmap
            assert 'title=IMG_0001.JPG' in bmap
            assert 'content=IMG_0001.JPG' in bmap
            # OSM：原始 WGS84
            assert f'mlat={lat}&mlon={lon}' in osm

    def test_overseas_keeps_wgs84(self, monkeypatch):
        lat, lon = 48.8566, 2.3522
        opened = self._run(monkeypatch, 'Darwin', lat, lon)
        assert len(opened) == 1
        apple = urllib.parse.unquote(opened[0])
        assert 'maps.apple.com/place' in apple
        assert f'coordinate={lat},{lon}' in apple
        # 备选高德同样保留原始 WGS84（海外不转换）
        opened = self._run(monkeypatch, 'Darwin', lat, lon,
                           match='uri.amap.com')
        amap = urllib.parse.unquote(opened[-1])
        assert f'position={lon},{lat}' in amap

    def test_missing_coords_noop(self, monkeypatch):
        import webbrowser
        import ui.geo_tab as geo_tab
        opened = []
        monkeypatch.setattr(webbrowser, 'open', lambda url: opened.append(url) or True)
        obj = type('obj', (object,), {'latitude': None, 'longitude': 117.0})

        class FakeSelf:
            class app:
                root = None

        geo_tab.GeoTab.show_location_in_map(FakeSelf(), obj)
        assert opened == []


class TestMapLabel:
    """地图标注文字使用具体文件名"""

    def test_uses_filename(self, monkeypatch):
        t = TestShowLocationInMap()
        opened = t._run(monkeypatch, 'Darwin', *SAMPLE_WGS,
                        match='uri.amap.com',
                        filename='IMG_20251208_132355.dng',
                        path='/Volumes/Untitled/IMG_20251208_132355.dng')
        apple = urllib.parse.unquote(opened[0])
        assert 'maps.apple.com/place' in apple
        assert 'name=IMG_20251208_132355.dng' in apple
        amap = urllib.parse.unquote(opened[-1])
        assert 'name=IMG_20251208_132355.dng' in amap
        assert '图像拍摄位置' not in apple and '图像拍摄位置' not in amap

    def test_apple_uses_chinese_filename(self, monkeypatch):
        t = TestShowLocationInMap()
        opened = t._run(monkeypatch, 'Darwin', *SAMPLE_WGS,
                        filename='测试 照片.jpg')
        apple = urllib.parse.unquote(opened[0])
        assert 'maps.apple.com/place' in apple
        assert 'name=测试 照片.jpg' in apple

    def test_falls_back_to_basename_of_path(self, monkeypatch):
        t = TestShowLocationInMap()
        opened = t._run(monkeypatch, 'Darwin', *SAMPLE_WGS,
                        match='uri.amap.com',
                        path='/Volumes/Untitled/照片/测试 照片.jpg')
        amap = urllib.parse.unquote(opened[-1])
        assert 'name=测试 照片.jpg' in amap

    def test_falls_back_to_generic_label(self):
        from ui.geo_tab import _location_map_label
        from utils.i18n import _
        assert _location_map_label({}) == _('图像拍摄位置')
        assert _location_map_label({'source_file': 'track.gpx'}) == 'track.gpx'
        assert _location_map_label({'filename': 'a.jpg', 'path': '/x/b.jpg'}) == 'a.jpg'

