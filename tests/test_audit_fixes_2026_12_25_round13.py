"""2026-12-25 第十三轮全面审核问题修复的回归测试（无需创建 Tk 窗口）

覆盖：
  P2-1  _extract_coords_from_url 解析高德 position=经度,纬度（经度在前）与
        腾讯 marker=coord:纬度,经度（含标题/地址中的小数与百分号编码中文）
  P3-1  URL 百分号转义 %XX 不再被单字母半球标识误判，带编码中文名称的坐标
        文本/链接可正常解析且不污染数值
  P3-2  _detect_coord_system 识别腾讯地图（apis.map.qq.com / map.qq.com）为 GCJ-02
  P4-1  GPS 读取路径统一校验有限性与范围（NaN/Inf/越界值不得进入扫描结果），
        无效候选继续尝试后续兜底组
  P4-2  扩展名白名单口径一致：RAW/EXIFREAD ⊆ IMAGE ⊆ ALL_MEDIA，
        新纳入扫描的 .3fr/.bay/.r3d/.jxl/.m4b/.m4r，移除无效 .rsd
"""

import os

import pytest


# ---------------------------------------------------------------------------
# P2-1：高德 position / 腾讯 marker 地图链接解析
# ---------------------------------------------------------------------------

class TestMapLinkParams:
    def test_amap_position_len_lat(self):
        from ui.dialogs import _parse_coordinates, _detect_coord_system
        # 经度 ≤ 90（新疆/西藏/境外）时也必须保持 position=经度,纬度 的交换
        url = 'https://uri.amap.com/marker?position=76.4,39.9&name=test&src=myapp'
        assert _parse_coordinates(url) == ('39.9', '76.4', None)
        assert _detect_coord_system(url) == 'gcj02'
        # 常规经度 > 90 的回归
        assert _parse_coordinates(
            'https://uri.amap.com/marker?position=116.39747,39.90872&name=test'
        ) == ('39.90872', '116.39747', None)

    def test_amap_own_template(self):
        import config
        from ui.dialogs import _parse_coordinates
        url = config.AMAP_URL.format(lon=76.4, lat=39.9, name='IMG_0001.JPG')
        assert _parse_coordinates(url) == ('39.9', '76.4', None)

    def test_amap_percent_encoded_name(self):
        from urllib.parse import quote
        from ui.dialogs import _parse_coordinates
        name = quote('酒店2.5公里')
        url = (f'https://uri.amap.com/marker?position=116.39747,39.90872'
               f'&name={name}&src=myapp')
        assert _parse_coordinates(url) == ('39.90872', '116.39747', None)

    def test_tencent_marker_coord_lat_lon(self):
        from ui.dialogs import _parse_coordinates
        url = ('https://apis.map.qq.com/uri/v1/marker?'
               'marker=coord:39.9,76.4;title:test;addr:test')
        assert _parse_coordinates(url) == ('39.9', '76.4', None)

    def test_tencent_marker_ignores_title_decimals_and_encoding(self):
        from urllib.parse import quote
        from ui.dialogs import _parse_coordinates
        title = quote('酒店2.5公里')
        url = (f'https://apis.map.qq.com/uri/v1/marker?'
               f'marker=coord:39.9,76.4;title:{title};addr:{title}')
        assert _parse_coordinates(url) == ('39.9', '76.4', None)

    def test_tencent_own_template(self):
        import config
        from ui.dialogs import _parse_coordinates
        url = config.TMAP_URL.format(lat=39.9, lon=76.4, name='酒店2.5')
        assert _parse_coordinates(url) == ('39.9', '76.4', None)

    def test_out_of_range_marker_is_rejected(self):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates(
            'https://apis.map.qq.com/uri/v1/marker?marker=coord:99,200;title:x'
        ) is None
        assert _parse_coordinates(
            'https://uri.amap.com/marker?position=200,99&name=x'
        ) is None


# ---------------------------------------------------------------------------
# P3-1：百分号转义 %XX 不应产生半球标识/数值污染
# ---------------------------------------------------------------------------

class TestPercentEscapeSanitizing:
    def test_strip_percent_escapes_preserves_length(self):
        from ui.dialogs import _strip_percent_escapes
        s = 'a%E9%85%92b'
        out = _strip_percent_escapes(s)
        assert len(out) == len(s)
        assert out == 'a' + ' ' * 9 + 'b'
        assert _strip_percent_escapes('39.9, 116.4') == '39.9, 116.4'

    def test_encoded_name_does_not_break_plain_url_coordinates(self):
        from ui.dialogs import _parse_coordinates
        # 非白名单参数 URL：坐标在路径中，名称百分号编码（%E9 等不得触发半球分支）
        url = 'https://example.com/39.9,116.4?name=%E9%85%92%E5%BA%97'
        assert _parse_coordinates(url) == ('39.9', '116.4', None)

    def test_encoded_bytes_in_text_are_ignored(self):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates('39.9, 116.4 （%E9%85%92）') == (
            '39.9', '116.4', None)
        assert _parse_coordinates('39.9%2C116.4') == ('39.9', '116.4', None)

    def test_has_coord_labels_not_triggered_by_percent_escape(self):
        from ui.dialogs import _has_coord_labels
        assert _has_coord_labels(
            'https://example.com/39.9,116.4?name=%E9%85%92') is False

    def test_normal_hemisphere_forms_unchanged(self):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates('39.9° N, 116.4° E') == (
            '39.9', '116.4', None)
        assert _parse_coordinates('S33.8688, E151.2093') == (
            '-33.8688', '151.2093', None)
        assert _parse_coordinates('南纬33.8688 东经151.2093') == (
            '-33.8688', '151.2093', None)
        assert _parse_coordinates('39°54′15″N, 116°23′29″E') == (
            '39.90416667', '116.39138889', None)


# ---------------------------------------------------------------------------
# P3-2：腾讯地图链接坐标系识别
# ---------------------------------------------------------------------------

class TestTencentCoordSystem:
    def test_tencent_hosts_are_gcj02(self):
        from ui.dialogs import _detect_coord_system
        assert _detect_coord_system(
            'https://apis.map.qq.com/uri/v1/marker?marker=coord:39.9,116.4'
        ) == 'gcj02'
        assert _detect_coord_system(
            'https://map.qq.com/?type=marker&what=addMarker'
        ) == 'gcj02'
        assert _detect_coord_system(
            'https://uri.map.qq.com/place?coord=39.9,116.4'
        ) == 'gcj02'

    def test_other_systems_and_non_map_qq_unchanged(self):
        from ui.dialogs import _detect_coord_system
        assert _detect_coord_system(
            'https://api.map.baidu.com/marker?location=39.9,116.4') == 'bd09'
        assert _detect_coord_system(
            'https://www.google.com/maps/@39.9,116.4,15z') == 'wgs84'
        assert _detect_coord_system('https://im.qq.com/news') is None
        assert _detect_coord_system('39.9, 116.4') is None


# ---------------------------------------------------------------------------
# P4-1：GPS 有限性/范围统一校验
# ---------------------------------------------------------------------------

class TestGpsValidation:
    @pytest.mark.parametrize('md', [
        {'Composite:GPSLatitude': 'nan', 'Composite:GPSLongitude': 'nan'},
        {'Composite:GPSLatitude': 'inf', 'Composite:GPSLongitude': '116.4'},
        {'Composite:GPSLatitude': '999.0', 'Composite:GPSLongitude': '999.0'},
        {'XMP:GPSLatitude': '95', 'XMP:GPSLongitude': '200'},
        {'QuickTime:GPSCoordinates': '999 999 0'},
        {'Keys:GPSCoordinates': 'nan nan'},
        {'UserData:GPSCoordinates': '95 200'},
        {'EXIF:GPSLatitude': '95', 'EXIF:GPSLongitude': '116.4'},
    ])
    def test_invalid_coords_rejected(self, md):
        import utils.exif_utils as eu
        assert eu._parse_gps_from_md(md) == (None, None, None)

    def test_invalid_candidate_falls_back_to_next_group(self):
        import utils.exif_utils as eu
        md = {
            'Composite:GPSLatitude': '999.0',
            'Composite:GPSLongitude': '999.0',
            'XMP:GPSLatitude': '39.9',
            'XMP:GPSLongitude': '116.4',
        }
        assert eu._parse_gps_from_md(md) == (39.9, 116.4, None)

    def test_valid_values_and_ref_sign_preserved(self):
        import utils.exif_utils as eu
        assert eu._parse_gps_from_md({
            'Composite:GPSLatitude': '39.9', 'Composite:GPSLongitude': '116.4',
            'Composite:GPSAltitude': '50.5'}) == (39.9, 116.4, 50.5)
        assert eu._parse_gps_from_md({
            'QuickTime:GPSCoordinates': '39.9 116.4',
            'QuickTime:GPSAltitude': '12.5'}) == (39.9, 116.4, 12.5)
        assert eu._parse_gps_from_md({
            'EXIF:GPSLatitude': '39.9', 'EXIF:GPSLongitude': '116.4',
            'EXIF:GPSLatitudeRef': 'S', 'EXIF:GPSLongitudeRef': 'W'
        }) == (-39.9, -116.4, None)

    def test_non_finite_altitude_ignored(self):
        import utils.exif_utils as eu
        assert eu._parse_gps_from_md({
            'Composite:GPSLatitude': '39.9', 'Composite:GPSLongitude': '116.4',
            'Composite:GPSAltitude': 'nan'}) == (39.9, 116.4, None)
        assert eu._parse_gps_from_md({
            'Composite:GPSLatitude': '39.9', 'Composite:GPSLongitude': '116.4',
            'Composite:GPSAltitude': 'inf'}) == (39.9, 116.4, None)

    def test_altitude_only_without_coords_returns_empty(self):
        import utils.exif_utils as eu
        assert eu._parse_gps_from_md({
            'QuickTime:GPSAltitude': '50'}) == (None, None, None)

    def test_parse_gps_coordinates_range_checked(self):
        import utils.exif_utils as eu
        assert eu._parse_gps_coordinates('999 999') == (None, None)
        assert eu._parse_gps_coordinates('nan nan') == (None, None)
        assert eu._parse_gps_coordinates('39.9 116.4') == (39.9, 116.4)

    def test_raw_gps_rejects_invalid_and_tries_next_object(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        cr3 = tmp_path / 'x.cr3'
        cr3.write_bytes(b'\x00\x00\x00\x18ftypcr3')
        monkeypatch.setattr(eu, '_run_exiftool_json', lambda targets: [
            {'Composite:GPSLatitude': '999', 'Composite:GPSLongitude': '999'},
            {'Composite:GPSLatitude': '39.9', 'Composite:GPSLongitude': '116.4',
             'Composite:GPSAltitude': '50.5'},
        ])
        assert eu.extract_raw_gps_with_exiftool(str(cr3)) == (39.9, 116.4, 50.5)

        monkeypatch.setattr(eu, '_run_exiftool_json', lambda targets: [
            {'Composite:GPSLatitude': 'nan', 'Composite:GPSLongitude': 'nan'},
        ])
        assert eu.extract_raw_gps_with_exiftool(str(cr3)) == (None, None, None)

    def test_video_audio_parse_invalid_gps_as_none(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        import services.media_scanner as ms
        mp4 = tmp_path / 'bad.mp4'
        mp4.write_bytes(b'\x00' * 16)
        monkeypatch.setattr(eu, '_run_exiftool_json', lambda targets: [{
            'QuickTime:GPSCoordinates': 'nan nan',
            'QuickTime:CreateDate': '2024:01:02 03:04:05',
            'XMP:GPSLatitude': '999',
            'XMP:GPSLongitude': '999',
        }])
        lat, lon, alt, dt = eu.extract_video_gps_with_exiftool(str(mp4))
        assert (lat, lon, alt) == (None, None, None)

        info = ms._extract_file_info(str(mp4), only_process_with_date=True)
        assert info.latitude is None and info.longitude is None
        assert info.dt is None  # 地理位置处理页只处理图像，视频不再提取日期

        lat, lon, alt, dt2 = eu.extract_audio_metadata_with_exiftool(str(mp4))
        assert (lat, lon, alt) == (None, None, None)

    def test_exifread_and_pil_gps_invalid_rejected(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu

        class _Tag:
            def __init__(self, values):
                self.values = values

        bad_tags = {
            'GPS GPSLatitude': _Tag([999, 0, 0]),
            'GPS GPSLongitude': _Tag([116, 0, 0]),
            'GPS GPSLatitudeRef': 'N',
            'GPS GPSLongitudeRef': 'E',
        }
        assert eu._gps_from_tags(bad_tags) == (None, None, None)

        good_tags = {
            'GPS GPSLatitude': _Tag([39, 54, 0]),
            'GPS GPSLongitude': _Tag([116, 24, 0]),
            'GPS GPSLatitudeRef': 'N',
            'GPS GPSLongitudeRef': 'E',
        }
        lat, lon, _alt = eu._gps_from_tags(good_tags)
        assert lat == pytest.approx(39.9) and lon == pytest.approx(116.4)

        class _FakeExif(dict):
            def get_ifd(self, tag):
                return {
                    1: 'N', 2: (999, 1, 0, 1, 0, 1),
                    3: 'E', 4: (116, 1, 0, 1, 0, 1),
                }

        class _FakeImg:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def getexif(self):
                return _FakeExif({34853: 1})

        monkeypatch.setattr(eu.Image, 'open', lambda path: _FakeImg())
        assert eu.extract_pil_gps(str(tmp_path / 'x.jpg')) == (None, None, None)


# ---------------------------------------------------------------------------
# P4-2：扩展名白名单口径一致
# ---------------------------------------------------------------------------

class TestExtensionWhitelistConsistency:
    def test_sets_are_consistent(self):
        import config
        # 所有声明支持的 RAW / EXIFREAD 图像都必须能被扫描到
        assert config.RAW_EXTENSIONS <= config.IMAGE_EXTENSIONS
        assert config.EXIFREAD_EXTENSIONS <= config.IMAGE_EXTENSIONS
        for s in (config.IMAGE_EXTENSIONS, config.RAW_EXTENSIONS,
                  config.VIDEO_EXTENSIONS, config.AUDIO_EXTENSIONS):
            assert s <= config.ALL_MEDIA_EXTENSIONS
        assert config.ALL_MEDIA_EXTENSIONS == (
            config.IMAGE_EXTENSIONS | config.VIDEO_EXTENSIONS
            | config.AUDIO_EXTENSIONS)

        # 新增到扫描白名单的格式
        for ext in ('.3fr', '.bay', '.r3d', '.jxl'):
            assert ext in config.IMAGE_EXTENSIONS
            assert ext in config.ALL_MEDIA_EXTENSIONS
        for ext in ('.m4b', '.m4r'):
            assert ext in config.AUDIO_EXTENSIONS
            assert ext in config.ALL_MEDIA_EXTENSIONS

        # 无任何依赖支持的 .rsd 不应残留；exifread 不支持的非 TIFF 容器
        # （MRW/R3D）不在 EXIFREAD 白名单（由 ExifTool 兜底）
        assert '.rsd' not in config.EXIFREAD_EXTENSIONS
        assert '.mrw' not in config.EXIFREAD_EXTENSIONS
        assert '.r3d' not in config.EXIFREAD_EXTENSIONS
        assert '.mrw' in config.PIL_UNSUPPORTED_EXTENSIONS
        assert not (config.PIL_UNSUPPORTED_EXTENSIONS & config.EXIFREAD_EXTENSIONS)

    def test_media_utils_accepts_new_extensions(self):
        from utils.media_utils import is_media_file
        for name in ('a.3fr', 'b.bay', 'c.r3d', 'd.jxl', 'e.m4b', 'f.m4r'):
            assert is_media_file(name), name
        assert not is_media_file('a.rsd')

    def test_quicktime_extensions_subset_of_audio_video(self):
        import config
        from utils.media_utils import QUICKTIME_EXTENSIONS
        assert QUICKTIME_EXTENSIONS <= (
            config.AUDIO_EXTENSIONS | config.VIDEO_EXTENSIONS)

    def test_scan_folder_includes_image_extensions_and_ignores_audio(self,
            tmp_path, monkeypatch):
        import services.media_scanner as ms
        from models.media_file import MediaFileInfo
        names = ['a.3fr', 'b.jxl']
        ignored = ['c.m4b', 'd.m4r', 'e.mp4']
        for name in names + ignored:
            (tmp_path / name).write_bytes(b'x')
        seen = []

        def fake_extract(path, only_process_with_date=False):
            seen.append(os.path.basename(path))
            return MediaFileInfo(path)

        monkeypatch.setattr(ms, '_extract_file_info', fake_extract)
        a_list, b_list, gps_data, total, skipped = ms.scan_folder(str(tmp_path))
        # 地理位置处理页仅扫描图像（.3fr/.jxl 等），音频/视频不纳入扫描
        assert total == 2
        assert sorted(seen) == sorted(names)
        assert sorted(x.filename for x in (a_list + b_list)) == sorted(names)
        assert gps_data == [] and skipped == 0
