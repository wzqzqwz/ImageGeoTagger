"""2026-12-25 第十轮全面审核问题修复的回归测试（无需创建 Tk 窗口）

覆盖：
  P1-1  视频/音频 GPS 写入只使用可写 GPSCoordinates，覆盖旧 QuickTime 坐标
        并同步 XMP（已有旧 QuickTime GPS 时更新不再被遮蔽）
  P2-1  坐标解析支持 Unicode/全角负号、半球标识（N/S/E/W、北纬/南纬/东经/西经）
        与度分秒 DMS；无法可靠解析时不静默丢失符号/误当坐标
  P3-1  JPEG 经 piexif 更新 GPS/日期后同步既有 XMP GPS/日期（普通 JPEG 零额外调用）
  P3-2  视频日期写入同步 QuickTime:CreationDate（Keys CreationDate）；
        音频 QuickTime 同步同法补 CreationDate
  P3-3  GPX 页右键删除按捕获的 GpsPoint 引用定位，不受 refresh 重建树行影响；
        双击竞态 TclError 安全返回
  P3-4  日期页扫描无法访问目录不再静默吞掉：日志 warning + 界面日志提示
  P4-1  日期页右键菜单命令基于创建时路径/对象快照，不按已失效旧 iid 读取树行
  P4-2  仅含 XMP 日期/GPS 的 JPEG 通过 XMP APP1 标记检测补读 ExifTool
  P4-3  _VIDEO_DATE_TAG_KEYS / 日期解析包含 Keys:CreationDate 并按其 UTC 语义转换
"""

import math
import shutil
import struct
import subprocess
import threading
import wave
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest


# ---------------------------------------------------------------------------
# P1-1：音视频 GPS 写入（只写可写标签 + 同步 XMP）
# ---------------------------------------------------------------------------

class TestVideoAudioGpsWriteArgs:
    @staticmethod
    def _setup(tmp_path, monkeypatch, name):
        import utils.exif_utils as eu
        f = tmp_path / name
        f.write_bytes(b'x')
        monkeypatch.setattr(eu, '_make_backup', lambda p: None)
        monkeypatch.setattr(eu, '_restore_times', lambda *a, **k: None)
        calls = []

        def fake_run(args, file_path, **kw):
            calls.append(list(args))

        monkeypatch.setattr(eu, '_run_exiftool', fake_run)
        return eu, str(f), calls

    def test_video_gps_writes_only_writable_gpscoordinates(self, tmp_path, monkeypatch):
        eu, path, calls = self._setup(tmp_path, monkeypatch, 'v.mov')
        eu.update_video_gps(path, {'latitude': 39.9042, 'longitude': 116.4074,
                                   'altitude': 12.5})
        assert calls, '应至少调用一次 ExifTool'
        assert calls[0] == ['-QuickTime:GPSCoordinates=39.9042,116.4074']
        flat = [a for call in calls for a in call]
        # Keys/QuickTime/UserData 组不可写经纬度子标签，不得出现在参数中
        for bad in ('-Keys:GPSLatitude', '-Keys:GPSLongitude',
                    '-QuickTime:GPSLatitude', '-QuickTime:GPSLongitude',
                    '-UserData:GPSLatitude', '-UserData:GPSLongitude'):
            assert not any(a.startswith(bad) for a in flat)
        # 容器坐标成功后同步 XMP 坐标与高度
        assert any(a == '-XMP:GPSLatitude=39.9042' for a in flat)
        assert any(a == '-XMP:GPSLongitude=116.4074' for a in flat)
        assert any(a == '-XMP:GPSAltitude=12.5' for a in flat)
        assert any(a == '-XMP:GPSAltitudeRef#=0' for a in flat)

    def test_video_gps_negative_coords_and_clear_altitude(self, tmp_path, monkeypatch):
        eu, path, calls = self._setup(tmp_path, monkeypatch, 'v.mov')
        eu.update_video_gps(path, {'latitude': -33.86882, 'longitude': -151.20929,
                                   'altitude': None})
        assert calls[0] == ['-QuickTime:GPSCoordinates=-33.86882,-151.20929']
        flat = [a for call in calls for a in call]
        assert any(a == '-XMP:GPSLatitude=-33.86882' for a in flat)
        assert any(a == '-XMP:GPSLongitude=-151.20929' for a in flat)
        assert '-XMP:GPSAltitude=' in flat
        assert '-XMP:GPSAltitudeRef=' in flat

    def test_video_gps_sync_failure_keeps_container_write(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        f = tmp_path / 'v.mov'
        f.write_bytes(b'x')
        monkeypatch.setattr(eu, '_make_backup', lambda p: None)
        monkeypatch.setattr(eu, '_restore_times', lambda *a, **k: None)
        calls = []

        def fake_run(args, file_path, **kw):
            calls.append(list(args))
            if len(calls) == 2:
                raise Exception('sync failed')

        monkeypatch.setattr(eu, '_run_exiftool', fake_run)
        # 同步失败不得抛出/回滚首个容器方法
        eu.update_video_gps(str(f), {'latitude': 39.9, 'longitude': 116.4,
                                     'altitude': 5.0})
        assert len(calls) == 2
        assert calls[0] == ['-QuickTime:GPSCoordinates=39.9,116.4']

    def test_audio_gps_quicktime_container_first_and_xmp_sync(self, tmp_path, monkeypatch):
        eu, path, calls = self._setup(tmp_path, monkeypatch, 'a.m4a')
        eu.update_audio_gps(path, {'latitude': -33.86882, 'longitude': -151.20929,
                                   'altitude': -12.34})
        assert calls[0] == ['-QuickTime:GPSCoordinates=-33.86882,-151.20929']
        flat = [a for call in calls for a in call]
        for bad in ('-Keys:GPSLatitude', '-QuickTime:GPSLatitude',
                    '-UserData:GPSLatitude', '-XMP:GPSLatitudeRef',
                    '-XMP:GPSLongitudeRef'):
            assert not any(a.startswith(bad) for a in flat)
        assert any(a == '-XMP:GPSLatitude=-33.86882' for a in flat)
        assert any(a == '-XMP:GPSLongitude=-151.20929' for a in flat)
        assert any(a == '-XMP:GPSAltitude=12.34' for a in flat)
        assert any(a == '-XMP:GPSAltitudeRef#=1' for a in flat)

    def test_audio_gps_falls_back_to_xmp_when_no_quicktime(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        f = tmp_path / 'a.mp3'
        f.write_bytes(b'x')
        monkeypatch.setattr(eu, '_make_backup', lambda p: None)
        monkeypatch.setattr(eu, '_restore_times', lambda *a, **k: None)
        calls = []

        def fake_run(args, file_path, **kw):
            calls.append(list(args))
            if '-XMP:GPSLatitude=1.0' in args:
                return
            raise Exception('not supported')

        monkeypatch.setattr(eu, '_run_exiftool', fake_run)
        eu.update_audio_gps(str(f), {'latitude': 1.0, 'longitude': 2.0})
        flat = [a for call in calls for a in call]
        assert any(a == '-XMP:GPSLatitude=1.0' for a in flat)
        assert not any('GPSLatitudeRef' in a or 'GPSLongitudeRef' in a
                       for a in flat if a.startswith('-XMP:'))


# ---------------------------------------------------------------------------
# P2-1：坐标解析（半球 / Unicode 负号 / 度分秒）
# ---------------------------------------------------------------------------

class TestCoordinatesHemisphereAndDms:
    @staticmethod
    def _approx(text, lat, lon, alt=None):
        from ui.dialogs import _parse_coordinates
        parsed = _parse_coordinates(text)
        assert parsed is not None, text
        assert float(parsed[0]) == pytest.approx(lat, abs=1e-6), text
        assert float(parsed[1]) == pytest.approx(lon, abs=1e-6), text
        if alt is None:
            assert parsed[2] is None, text
        else:
            assert float(parsed[2]) == pytest.approx(float(alt), abs=1e-6), text

    @pytest.mark.parametrize('text, lat, lon', [
        ('−33.8688, −151.2093', -33.8688, -151.2093),
        ('－33.8688，－151.2093', -33.8688, -151.2093),
        ('−33.8688, 151.2093', -33.8688, 151.2093),
        ('33.8688 S, 151.2093 W', -33.8688, -151.2093),
        ('S33.8688 W151.2093', -33.8688, -151.2093),
        ('S 33.8688 W 151.2093', -33.8688, -151.2093),
        ('33.8688南纬 151.2093西经', -33.8688, -151.2093),
        ('南纬33.8688 东经151.2093', -33.8688, 151.2093),
        ('北纬33.8688 西经151.2093', 33.8688, -151.2093),
        ('N 39.90882, E 116.39747', 39.90882, 116.39747),
        ('纬度: 33.8688 S, 经度: 151.2093 W', -33.8688, -151.2093),
    ])
    def test_hemisphere_and_unicode_minus(self, text, lat, lon):
        from ui.dialogs import _parse_coordinates
        parsed = _parse_coordinates(text)
        assert parsed is not None
        assert float(parsed[0]) == pytest.approx(lat, abs=1e-6)
        assert float(parsed[1]) == pytest.approx(lon, abs=1e-6)

    def test_fullwidth_digits_normalized(self):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates('３９．９，１１６．４') == (
            '39.9', '116.4', None)

    def test_masculine_ordinal_degree_sign_dms(self):
        # NFKC 会把 º 变成字母 o：必须先映射为 °，否则 DMS 被破坏
        from ui.dialogs import _parse_coordinates
        p = _parse_coordinates('39º54′15″N 116º23′30″E')
        assert p is not None
        assert float(p[0]) == pytest.approx(39 + 54 / 60 + 15 / 3600, abs=1e-6)
        assert float(p[1]) == pytest.approx(116 + 23 / 60 + 30 / 3600, abs=1e-6)
        p2 = _parse_coordinates('39.9042ºN 116.4074ºE')
        assert p2 is not None and p2[:2] == ('39.9042', '116.4074')

    @staticmethod
    def _parse(text):
        from ui.dialogs import _parse_coordinates
        return _parse_coordinates(text)

    def test_hemisphere_with_labeled_altitude(self):
        # 北纬为正、南纬为负；西经为负
        self._approx('北纬 33.8688, 西经 151.2093, 高度: 50',
                     33.8688, -151.2093, '50')
        self._approx('南纬 33.8688, 西经 151.2093, 高度: 50',
                     -33.8688, -151.2093, '50')

    @pytest.mark.parametrize('text, lat, lon, alt', [
        ('39°54′15″N 116°23′30″E',
         39 + 54 / 60 + 15 / 3600, 116 + 23 / 60 + 30 / 3600, None),
        ('39°54′15″ N, 116°23′30″ E',
         39 + 54 / 60 + 15 / 3600, 116 + 23 / 60 + 30 / 3600, None),
        ('N39°54′15″ E116°23′30″',
         39 + 54 / 60 + 15 / 3600, 116 + 23 / 60 + 30 / 3600, None),
        ('39度54分15秒N 116度23分30秒E',
         39 + 54 / 60 + 15 / 3600, 116 + 23 / 60 + 30 / 3600, None),
        ('北纬39°54′15″ 东经116°23′30″',
         39 + 54 / 60 + 15 / 3600, 116 + 23 / 60 + 30 / 3600, None),
        ('33°52′7.8″S 151°12′33.5″W',
         -(33 + 52 / 60 + 7.8 / 3600), -(151 + 12 / 60 + 33.5 / 3600), None),
        ('39°54.5′N 116°23.5′E',
         39 + 54.5 / 60, 116 + 23.5 / 60, None),
    ])
    def test_dms_parsing(self, text, lat, lon, alt):
        self._approx(text, lat, lon, alt)

    @pytest.mark.parametrize('text', [
        '39°75′N 116°23′E',       # 分钟 >= 60 非法
        '39°54′62″N 116°23′30″E',  # 秒 >= 60 非法
        '39°54′15″N',              # 只有一个坐标
        '39°54′15″',               # 无半球且只有一个坐标
        '西经151°12′',             # 仅一个经度
    ])
    def test_invalid_or_incomplete_dms_not_garbled(self, text):
        assert self._parse(text) is None

    def test_has_coord_labels_recognizes_hemisphere(self):
        from ui.dialogs import _has_coord_labels
        assert _has_coord_labels('33.8688 S, 151.2093 W') is True
        assert _has_coord_labels('南纬33.8688 东经151.2093') is True
        assert _has_coord_labels('纬度: 30.5 经度: 116.4') is True
        assert _has_coord_labels('−33.8688, −151.2093') is False


# ---------------------------------------------------------------------------
# P3-1 / P4-2：JPEG XMP 检测、同步与 XMP-only 读取
# ---------------------------------------------------------------------------

def _make_jpeg(path):
    from PIL import Image
    Image.new('RGB', (16, 16), (10, 20, 30)).save(path, 'JPEG')
    return path


def _make_jpeg_with_xmp(path, payload=b'<x:xmpmeta xmlns:x="adobe:ns:meta/"/>'):
    body = b'http://ns.adobe.com/xap/1.0/\x00' + payload
    seg = b'\xff\xe1' + (len(body) + 2).to_bytes(2, 'big') + body
    path.write_bytes(b'\xff\xd8' + seg + b'\xff\xd9')
    return path


class TestJpegXmpHelpers:
    def test_jpeg_has_xmp_detects_marker_only(self, tmp_path):
        import utils.exif_utils as eu
        plain = _make_jpeg(tmp_path / 'plain.jpg')
        assert eu.jpeg_has_xmp(str(plain)) is False
        with_xmp = _make_jpeg_with_xmp(tmp_path / 'xmp.jpg')
        assert eu.jpeg_has_xmp(str(with_xmp)) is True
        bad = tmp_path / 'bad.jpg'
        bad.write_bytes(b'not a jpeg')
        assert eu.jpeg_has_xmp(str(bad)) is False

    def test_plain_jpeg_update_no_exiftool_probe(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        p = _make_jpeg(tmp_path / 'plain.jpg')
        monkeypatch.setattr(
            eu, '_run_exiftool_json',
            lambda *a, **k: (_ for _ in ()).throw(
                AssertionError('普通 JPEG 不应探测 XMP')))
        eu.update_image_gps(str(p), {'latitude': 35.42, 'longitude': 116.39,
                                     'altitude': 10.0})
        eu.update_image_date(str(p), datetime(2024, 1, 15, 10, 30, 45))
        lat, lon, _ = eu.extract_exif_gps(str(p))
        assert lat == pytest.approx(35.42, abs=1e-5)
        assert eu.read_exif_datetime(str(p)) == datetime(2024, 1, 15, 10, 30, 45)

    def test_real_jpeg_gps_xmp_sync(self, tmp_path):
        import utils.exif_utils as eu
        if not eu.check_exiftool()[0]:
            pytest.skip('需要 ExifTool')
        p = _make_jpeg(tmp_path / 'xmpgps.jpg')
        eu._run_exiftool(['-XMP:GPSLatitude=10', '-XMP:GPSLongitude=20'],
                         str(p), strict=True)
        assert eu.jpeg_has_xmp(str(p))
        eu.update_image_gps(str(p), {'latitude': -33.86882,
                                     'longitude': -151.20929,
                                     'altitude': -12.34})
        md = eu._run_exiftool_json([str(p)])[0]
        assert md['XMP:GPSLatitude'] == pytest.approx(-33.86882, abs=1e-4)
        assert md['XMP:GPSLongitude'] == pytest.approx(-151.20929, abs=1e-4)
        assert md['XMP:GPSAltitude'] == pytest.approx(12.34, abs=1e-2)
        assert md['XMP:GPSAltitudeRef'] == 1
        lat, lon, alt = eu.extract_exif_gps(str(p))
        assert lat == pytest.approx(-33.86882, abs=1e-4)
        assert lon == pytest.approx(-151.20929, abs=1e-4)
        assert alt == pytest.approx(-12.34, abs=1e-2)

    def test_real_jpeg_date_xmp_sync(self, tmp_path):
        import utils.exif_utils as eu
        if not eu.check_exiftool()[0]:
            pytest.skip('需要 ExifTool')
        p = _make_jpeg(tmp_path / 'xmpdate.jpg')
        eu._run_exiftool(['-XMP:CreateDate=2010:01:02 03:04:05',
                          '-XMP:DateCreated=2010:01:02 03:04:05'],
                         str(p), strict=True)
        target = datetime(2026, 3, 4, 5, 6, 7)
        eu.update_image_date(str(p), target)
        md = eu._run_exiftool_json([str(p)])[0]
        assert str(md['XMP:CreateDate']).startswith('2026:03:04 05:06:07')
        assert str(md['XMP:DateCreated']).startswith('2026:03:04 05:06:07')
        assert eu.read_exif_datetime(str(p)) == target


class TestJpegXmpOnlyRead:
    def test_scanner_reads_xmp_only_jpeg_when_xmp_present(self, tmp_path, monkeypatch):
        import services.media_scanner as ms
        p = tmp_path / 'xmp.jpg'
        p.write_bytes(b'x')
        monkeypatch.setattr(ms, 'extract_exif_metadata',
                            lambda fp: (None, None, None, None))
        monkeypatch.setattr(ms, 'extract_pil_gps',
                            lambda fp: (None, None, None))
        monkeypatch.setattr(ms, 'jpeg_has_xmp', lambda fp: True)
        calls = []
        monkeypatch.setattr(
            ms, 'extract_media_datetime_exiftool',
            lambda fp: calls.append(('dt', fp)) or datetime(2020, 1, 2, 3, 4, 5))
        monkeypatch.setattr(
            ms, 'extract_image_gps_with_exiftool',
            lambda fp: calls.append(('gps', fp)) or (35.5, 116.5, None))
        info = ms._extract_file_info(str(p), only_process_with_date=True)
        assert info.dt == datetime(2020, 1, 2, 3, 4, 5)
        assert (info.latitude, info.longitude) == (35.5, 116.5)
        assert calls == [('dt', str(p)), ('gps', str(p))]

    def test_scanner_skips_exiftool_for_plain_jpeg(self, tmp_path, monkeypatch):
        import services.media_scanner as ms
        p = tmp_path / 'plain.jpg'
        p.write_bytes(b'x')
        monkeypatch.setattr(ms, 'extract_exif_metadata',
                            lambda fp: (None, None, None, None))
        monkeypatch.setattr(ms, 'extract_pil_gps',
                            lambda fp: (None, None, None))
        monkeypatch.setattr(ms, 'jpeg_has_xmp', lambda fp: False)
        calls = []
        monkeypatch.setattr(
            ms, 'extract_media_datetime_exiftool',
            lambda fp: calls.append(('dt', fp)) or None)
        monkeypatch.setattr(
            ms, 'extract_image_gps_with_exiftool',
            lambda fp: calls.append(('gps', fp)) or (None, None, None))
        info = ms._extract_file_info(str(p), only_process_with_date=True)
        assert info.dt is None
        assert calls == []

    def test_date_processor_skip_existing_reads_xmp_only_jpeg(self, tmp_path, monkeypatch):
        import services.date_processor as dp
        p = tmp_path / '2024-01-02_03-04-05.jpg'
        p.write_bytes(b'x')
        monkeypatch.setattr(dp, 'get_existing_datetime', lambda *a, **k: None)
        monkeypatch.setattr(dp, 'jpeg_has_xmp', lambda fp: True)
        calls = []
        monkeypatch.setattr(
            dp, 'extract_media_datetime_exiftool',
            lambda fp: calls.append(fp) or datetime(2020, 1, 2, 3, 4, 5))
        ok, msg, skipped = dp.MediaDateRenamer(dry_run=True).process_file(
            str(p), skip_existing=True)
        assert ok and skipped
        assert calls == [str(p)]

    def test_real_xmp_only_jpeg_scanner_roundtrip(self, tmp_path):
        import utils.exif_utils as eu
        import services.media_scanner as ms
        if not eu.check_exiftool()[0]:
            pytest.skip('需要 ExifTool')
        p = _make_jpeg(tmp_path / 'xmp_only.jpg')
        eu._run_exiftool([
            '-XMP:CreateDate=2020:01:02 03:04:05',
            '-XMP:DateTimeOriginal=2020:01:02 03:04:05',
            '-XMP:GPSLatitude=35.5', '-XMP:GPSLongitude=116.5',
        ], str(p), strict=True)
        info = ms._extract_file_info(str(p), only_process_with_date=True)
        assert info.dt == datetime(2020, 1, 2, 3, 4, 5)
        assert info.latitude == pytest.approx(35.5, abs=1e-4)
        assert info.longitude == pytest.approx(116.5, abs=1e-4)


# ---------------------------------------------------------------------------
# P3-2 / P4-3：视频/音频 CreationDate 同步与 Keys 日期 UTC 转换
# ---------------------------------------------------------------------------

class TestDateCreationSync:
    @staticmethod
    def _setup(tmp_path, monkeypatch, name):
        import utils.exif_utils as eu
        f = tmp_path / name
        f.write_bytes(b'x')
        monkeypatch.setattr(eu, '_make_backup', lambda p: None)
        monkeypatch.setattr(eu, '_restore_times', lambda *a, **k: None)
        calls = []

        def fake_run(args, file_path, **kw):
            calls.append(list(args))

        monkeypatch.setattr(eu, '_run_exiftool', fake_run)
        return eu, str(f), calls

    def test_video_date_writes_quicktime_creation_date(self, tmp_path, monkeypatch):
        eu, path, calls = self._setup(tmp_path, monkeypatch, 'v.mov')
        eu.update_video_date(path, datetime(2024, 6, 15, 14, 30, 0))
        assert len(calls) == 1
        assert calls[0][:2] == ['-api', 'QuickTimeUTC=1']
        assert '-QuickTime:CreationDate=2024:06:15 14:30:00' in calls[0]

    def test_audio_date_quicktime_sync_creation_date(self, tmp_path, monkeypatch):
        eu, path, calls = self._setup(tmp_path, monkeypatch, 'a.m4a')
        eu.update_audio_date(path, datetime(2024, 6, 15, 14, 30, 0))
        assert len(calls) == 2
        assert '-QuickTime:CreationDate=2024:06:15 14:30:00' in calls[1]

    def test_video_date_keys_include_keys_creation_date(self):
        import utils.exif_utils as eu
        assert 'Keys:CreationDate' in eu._VIDEO_DATE_TAG_KEYS

    def test_keys_creation_date_converted_as_utc(self):
        import utils.exif_utils as eu
        expected = datetime(2024, 6, 15, 6, 30, tzinfo=timezone.utc) \
            .astimezone().replace(tzinfo=None)
        parsed = eu._parse_datetime_from_md(
            {'Keys:CreationDate': '2024:06:15 06:30:00'},
            ('Keys:CreationDate',))
        assert parsed == expected

    def test_keys_creation_date_with_offset_not_double_converted(self):
        import utils.exif_utils as eu
        expected = datetime.fromisoformat(
            '2024-06-15T14:30:00+08:00').astimezone().replace(tzinfo=None)
        parsed = eu._parse_datetime_from_md(
            {'Keys:CreationDate': '2024:06:15 14:30:00+08:00'},
            ('Keys:CreationDate',))
        assert parsed == expected


# ---------------------------------------------------------------------------
# P3-3：GPX 页删除按对象引用定位
# ---------------------------------------------------------------------------

class TestGpxRemoveStableTargets:
    def _window(self):
        from ui.results_window import ResultsWindow
        obj = ResultsWindow.__new__(ResultsWindow)
        p1, p2, p3 = (SimpleNamespace(name=n) for n in ('p1', 'p2', 'p3'))
        obj.app = SimpleNamespace(lock=threading.Lock(), gps_data=[p1, p2, p3])
        obj.window = None
        refreshed = []
        obj.refresh = lambda: refreshed.append(True)
        return obj, (p1, p2, p3), refreshed

    def test_delete_uses_captured_object_not_stale_tree_row(self, monkeypatch):
        from ui import results_window as rw
        monkeypatch.setattr(rw.messagebox, 'askyesno', lambda *a, **k: True)
        obj, (p1, p2, p3), refreshed = self._window()
        # 模拟 refresh 后树行/状态已变，旧 iid 无意义；目标按对象身份删除 p2
        obj._remove_gpx_points(None, ['stale-iid'],
                               {'data': [{'latitude': 1}], 'indices': [0]},
                               target_live=[p2])
        assert obj.app.gps_data == [p1, p3]
        assert refreshed == [True]

    def test_missing_target_does_not_delete_other_points(self, monkeypatch):
        from ui import results_window as rw
        monkeypatch.setattr(rw.messagebox, 'askyesno', lambda *a, **k: True)
        obj, (p1, p2, p3), refreshed = self._window()
        gone = SimpleNamespace(name='gone')
        obj._remove_gpx_points(None, ['x'], {'data': [], 'indices': []},
                               target_live=[gone])
        assert obj.app.gps_data == [p1, p2, p3]
        assert refreshed == [True]

    def test_cancel_keeps_points(self, monkeypatch):
        from ui import results_window as rw
        monkeypatch.setattr(rw.messagebox, 'askyesno', lambda *a, **k: False)
        obj, (p1, p2, p3), refreshed = self._window()
        obj._remove_gpx_points(None, ['x'], {'data': [], 'indices': []},
                               target_live=[p2])
        assert obj.app.gps_data == [p1, p2, p3]
        assert refreshed == []


# ---------------------------------------------------------------------------
# P3-4：日期页扫描无法访问目录告警
# ---------------------------------------------------------------------------

class TestDateTabWalkErrorWarning:
    class _Var:
        def __init__(self):
            self.val = None

        def set(self, v):
            self.val = v

    class _App:
        def __init__(self):
            self.released = 0

        def post_to_ui(self, cb):
            cb()

        def register_thread(self, t):
            pass

        def release_processing(self):
            self.released += 1

    def _run(self, tmp_path, monkeypatch, with_error):
        from ui import date_tab as dt
        obj = dt.DateTab.__new__(dt.DateTab)
        obj._scanning = True
        obj.status_var = self._Var()
        obj.progress_var = self._Var()
        obj.files_to_process = []
        logs = []
        obj._append_log = logs.append
        obj._update_preview = lambda: None
        obj._set_ui_processing_state = lambda flag: None
        obj.app = self._App()
        warnings = []
        monkeypatch.setattr(dt, 'log_warning', warnings.append)
        monkeypatch.setattr(dt, 'schedule_folder_cleanup', lambda *a, **k: None)

        def fake_walk(folder, onerror=None):
            if with_error and onerror:
                onerror(PermissionError('denied'))
                onerror(PermissionError('denied2'))
            return iter(())

        monkeypatch.setattr(dt.os, 'walk', fake_walk)
        obj._scan_thread(str(tmp_path), 'rename_file', False, False)
        return logs, warnings

    def test_walk_errors_reported_in_file_and_ui_log(self, tmp_path, monkeypatch):
        logs, warnings = self._run(tmp_path, monkeypatch, True)
        assert warnings
        assert '2' in warnings[0] and '无法访问' in warnings[0]
        assert any('无法访问' in s and '2' in s for s in logs)

    def test_no_walk_errors_no_warning(self, tmp_path, monkeypatch):
        logs, warnings = self._run(tmp_path, monkeypatch, False)
        assert warnings == []
        assert not any('无法访问' in s for s in logs)


# ---------------------------------------------------------------------------
# P4-1：日期页右键菜单使用创建时快照，不按失效旧 iid 操作
# ---------------------------------------------------------------------------

class TestDateTabContextMenuSnapshot:
    class _Var:
        def __init__(self):
            self.val = None

        def set(self, v):
            self.val = v

    class _Tree:
        def __init__(self, rows, selected):
            self.rows = dict(rows)
            self.selected = list(selected)
            self.dead = False

        def identify_row(self, y):
            return self.selected[0]

        def selection(self):
            return tuple(self.selected)

        def selection_set(self, iid):
            self.selected = [iid]

        def item(self, iid, option=None):
            if self.dead or iid not in self.rows:
                raise AssertionError('使用了已失效的树行 id: ' + str(iid))
            return self.rows[iid]

    def _make_obj(self, tmp_path, rows, selected, files):
        from ui import date_tab as dt
        obj = dt.DateTab.__new__(dt.DateTab)
        obj.files_to_process = list(files)
        obj.date_tree = self._Tree(rows, selected)
        obj._processing = False
        obj._scanning = False
        obj.app = SimpleNamespace(root=None)
        obj.status_var = self._Var()
        obj.progress_var = self._Var()
        obj.logs = []
        obj._append_log = obj.logs.append
        obj.previews = []
        obj._update_preview = lambda: obj.previews.append(True)
        obj._pulse_progress = lambda: None
        return obj

    def test_remove_command_uses_captured_path_after_refresh(self, tmp_path, monkeypatch):
        from ui import date_tab as dt
        from models.media_file import FileStatus
        fi1 = {'path': str(tmp_path / 'one.jpg'), 'filename': 'one.jpg',
               'status': FileStatus.PENDING_RENAME}
        fi2 = {'path': str(tmp_path / 'two.jpg'), 'filename': 'two.jpg',
               'status': FileStatus.PENDING_RENAME}
        rows = {
            'I001': ('1', 'one.jpg', '2024-01-01 00:00:00', '', '', '', fi1['path']),
            'I002': ('2', 'two.jpg', '2024-01-01 00:00:00', '', '', '', fi2['path']),
        }
        obj = self._make_obj(tmp_path, rows, ['I001', 'I002'], [fi1, fi2])
        obj.date_tree.selected = ['I001']

        class FakeMenu:
            instances = []

            def __init__(self, *a, **k):
                self.commands = {}
                FakeMenu.instances.append(self)

            def add_command(self, label=None, command=None):
                self.commands[label] = command

            def add_separator(self):
                pass

            def tk_popup(self, *a):
                pass

            def grab_release(self):
                pass

        monkeypatch.setattr(dt.tk, 'Menu', FakeMenu)
        monkeypatch.setattr(dt.messagebox, 'askyesno', lambda *a, **k: True)
        monkeypatch.setattr(dt, 'open_file_with_system', lambda *a, **k: None)
        monkeypatch.setattr(dt, 'show_file_in_explorer', lambda *a, **k: None)
        obj._show_context_menu(SimpleNamespace(y=10, x_root=0, y_root=0))
        menu = FakeMenu.instances[-1]
        # 模拟菜单弹出期间列表刷新：旧树行已全部失效/重建
        obj.date_tree.dead = True
        menu.commands[dt._("从序列中删除")]()
        assert obj.files_to_process == [fi2]
        assert obj.previews == [True]
        assert any('已从序列中删除' in s for s in obj.logs)

    def test_batch_set_dates_uses_captured_file_objects(self, tmp_path, monkeypatch):
        from ui import date_tab as dt
        from models.media_file import FileStatus
        fi1 = {'path': str(tmp_path / 'a.jpg'), 'filename': 'a.jpg',
               'status': FileStatus.PENDING_DATE_CHANGE,
               'new_date': '2024-01-02 03:04:05'}
        fi2 = {'path': str(tmp_path / 'b.jpg'), 'filename': 'b.jpg',
               'status': FileStatus.PENDING_DATE_CHANGE,
               'new_date': '2024-01-03 04:05:06'}
        rows = {
            'I001': ('1', 'a.jpg', '2020-01-01 00:00:00', '2024-01-02 03:04:05',
                     '', '', fi1['path']),
            'I002': ('2', 'b.jpg', '2020-01-01 00:00:00', '2024-01-03 04:05:06',
                     '', '', fi2['path']),
        }
        obj = self._make_obj(tmp_path, rows, ['I001', 'I002'], [fi1, fi2])
        class FakeMenu:
            instances = []

            def __init__(self, *a, **k):
                self.commands = {}
                FakeMenu.instances.append(self)

            def add_command(self, label=None, command=None):
                self.commands[label] = command

            def add_separator(self):
                pass

            def tk_popup(self, *a):
                pass

            def grab_release(self):
                pass

        monkeypatch.setattr(dt.tk, 'Menu', FakeMenu)
        asks = []
        monkeypatch.setattr(dt.messagebox, 'askyesno',
                            lambda *a, **k: asks.append(a[1]) or False)
        monkeypatch.setattr(dt, 'open_file_with_system', lambda *a, **k: None)
        monkeypatch.setattr(dt, 'show_file_in_explorer', lambda *a, **k: None)
        obj._show_context_menu(SimpleNamespace(y=10, x_root=0, y_root=0))
        menu = FakeMenu.instances[-1]
        obj.date_tree.dead = True
        menu.commands[dt._("批量修改拍摄日期")]()
        assert asks and '2' in asks[0]


# ---------------------------------------------------------------------------
# 真实 ExifTool 端到端：旧 QuickTime GPS 覆盖 / CreationDate 同步
# ---------------------------------------------------------------------------

def _make_m4a(tmp_path):
    if not shutil.which('afconvert'):
        pytest.skip('需要 afconvert（macOS）生成音频样本')
    wav = tmp_path / 'tone.wav'
    m4a = tmp_path / 'tone.m4a'
    with wave.open(str(wav), 'wb') as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(8000)
        frames = b''.join(
            struct.pack('<h', int(1000 * math.sin(2 * math.pi * 440 * i / 8000)))
            for i in range(800))
        f.writeframes(frames)
    r = subprocess.run(
        ['afconvert', '-f', 'm4af', '-d', 'aac', '-b', '16000',
         str(wav), str(m4a)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if r.returncode != 0 or not m4a.exists():
        pytest.skip('afconvert 生成 M4A 样本失败: ' + (r.stderr or '')[:100])
    return m4a


class TestRealExifToolRound10:
    def test_video_gps_overwrites_old_quicktime(self, tmp_path):
        import utils.exif_utils as eu
        import services.media_scanner as ms
        if not eu.check_exiftool()[0]:
            pytest.skip('需要 ExifTool')
        m4a = _make_m4a(tmp_path)
        v = tmp_path / 'clip.mov'
        shutil.copyfile(m4a, v)
        eu._run_exiftool(['-QuickTime:GPSCoordinates=40.0,116.0'],
                         str(v), strict=True)
        old = eu.extract_video_gps_with_exiftool(str(v))
        assert old[0] == pytest.approx(40.0, abs=1e-3)
        assert old[1] == pytest.approx(116.0, abs=1e-3)

        loc = {'latitude': -33.86882, 'longitude': -151.20929,
               'altitude': -12.34}
        eu.update_video_gps(str(v), loc)
        got = eu.extract_video_gps_with_exiftool(str(v))
        assert got[0] == pytest.approx(loc['latitude'], abs=1e-4)
        assert got[1] == pytest.approx(loc['longitude'], abs=1e-4)
        assert got[2] == pytest.approx(loc['altitude'], abs=1e-2)
        info = ms._extract_file_info(str(v), True)
        assert info.latitude == pytest.approx(loc['latitude'], abs=1e-4)
        assert info.longitude == pytest.approx(loc['longitude'], abs=1e-4)

    def test_audio_gps_overwrites_old_quicktime(self, tmp_path):
        import utils.exif_utils as eu
        import services.media_scanner as ms
        if not eu.check_exiftool()[0]:
            pytest.skip('需要 ExifTool')
        m4a = _make_m4a(tmp_path)
        eu._run_exiftool(['-QuickTime:GPSCoordinates=40.0,116.0'],
                         str(m4a), strict=True)
        loc = {'latitude': -33.86882, 'longitude': -151.20929,
               'altitude': 12.34}
        eu.update_audio_gps(str(m4a), loc)
        got = eu.extract_audio_metadata_with_exiftool(str(m4a))
        assert got[0] == pytest.approx(loc['latitude'], abs=1e-4)
        assert got[1] == pytest.approx(loc['longitude'], abs=1e-4)
        assert got[2] == pytest.approx(loc['altitude'], abs=1e-2)
        info = ms._extract_file_info(str(m4a), True)
        assert info.latitude == pytest.approx(loc['latitude'], abs=1e-4)
        assert info.longitude == pytest.approx(loc['longitude'], abs=1e-4)

    def test_video_date_updates_keys_creation_date(self, tmp_path):
        import utils.exif_utils as eu
        if not eu.check_exiftool()[0]:
            pytest.skip('需要 ExifTool')
        m4a = _make_m4a(tmp_path)
        v = tmp_path / 'clip.mov'
        shutil.copyfile(m4a, v)
        eu._run_exiftool(['-api', 'QuickTimeUTC=1',
                          '-QuickTime:CreationDate=2025:01:02 03:04:05'],
                         str(v), strict=True)
        target = datetime(2024, 6, 15, 14, 30, 0)
        eu.update_video_date(str(v), target)
        assert eu.extract_media_datetime_exiftool(str(v)) == target
        assert eu.extract_video_gps_with_exiftool(str(v))[3] == target
        assert eu.read_quicktime_datetime(str(v)) == target
