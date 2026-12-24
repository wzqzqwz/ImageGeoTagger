"""第八轮审核（2026-12-25）问题修复回归测试

覆盖：
  P1-1  坐标复制带 lat/lon 标签、按标签解析、内部剪贴板消除顺序歧义
  P2-1  地理页音频分支始终读取 ExifTool 容器日期与 GPS
  P2-2  版本号 __init__.py 与 spec 默认值一致
  P3-1  批量位置粘贴无高度坐标时清空旧高度
  P3-2  extract_image_gps_with_exiftool 识别 EXIF GPSLatitudeRef/GPSLongitudeRef
  P3-3  TGA/WAV 等不支持格式统一本地化报错；README/config 说明同步
  P4-1  get_existing_datetime 对 m4a/m4b/m4r 读取 QuickTime 日期
  P4-2  _DATE_TAG_KEYS 覆盖 ID3/Vorbis 日期标签并支持仅日期格式
  P4-3  update_audio_date 的 QuickTime 同步失败记 warning 日志
  P4-4  独立进程回退路径的不支持格式错误映射为友好文案
"""

import os
import re
from datetime import datetime
from types import SimpleNamespace

import pytest


# ---------------------------------------------------------------------------
# P1-1：坐标复制/粘贴无歧义
# ---------------------------------------------------------------------------

class TestCoordinateCopyPasteRoundTrip:
    @pytest.mark.parametrize('lat, lon, alt', [
        (48.8566, 2.3522, None),
        (48.8566, 2.3522, 10.0),
        (-33.86882, 151.20929, -12.34),
        (39.90882, 116.39747, 12.5),
    ])
    def test_clipboard_text_roundtrip(self, lat, lon, alt):
        from ui.dialogs import _parse_coordinates
        from utils.media_utils import format_gps_for_clipboard

        text = format_gps_for_clipboard(lat, lon, alt)
        assert 'lat:' in text and 'lon:' in text
        parsed = _parse_coordinates(text)
        assert parsed is not None
        assert float(parsed[0]) == pytest.approx(lat, abs=1e-6)
        assert float(parsed[1]) == pytest.approx(lon, abs=1e-6)
        if alt is None:
            assert parsed[2] is None
        else:
            assert float(parsed[2]) == pytest.approx(alt, abs=1e-6)

    def test_labeled_coordinates_follow_labels_regardless_of_order(self):
        from ui.dialogs import _parse_coordinates

        assert _parse_coordinates('纬度: 48.8566, 经度: 2.3522') == (
            '48.8566', '2.3522', None)
        # 经度 ≤ 90 且标签顺序为经度在前：必须按标签而非文本顺序解析
        assert _parse_coordinates('经度: 2.3522, 纬度: 48.8566') == (
            '48.8566', '2.3522', None)
        assert _parse_coordinates('lon: 2.3522, lat: 48.8566') == (
            '48.8566', '2.3522', None)
        assert _parse_coordinates('经度: 2.3522, 纬度: 48.8566, 高度: 10') == (
            '48.8566', '2.3522', '10')

    def test_unlabeled_ambiguous_order_resolved_with_internal_clipboard(self):
        from ui.dialogs import _resolve_paste_order

        clip = {'latitude': 48.8566, 'longitude': 2.3522}
        # 旧格式无标签 "2.3522, 48.8566"（经度在前）解析为 (2.3522, 48.8566)
        # 内部剪贴板记录同一对数值，应交换回 (48.8566, 2.3522)
        assert _resolve_paste_order(
            '2.3522, 48.8566', ('2.3522', '48.8566', None), clip) == (
            '48.8566', '2.3522', None)
        # 已是正确顺序：保持不变
        assert _resolve_paste_order(
            '48.8566, 2.3522', ('48.8566', '2.3522', None), clip) == (
            '48.8566', '2.3522', None)
        # 带显式标签：以标签为准，不被内部剪贴板覆盖
        assert _resolve_paste_order(
            'lat: 2.3522, lon: 48.8566',
            ('2.3522', '48.8566', None), clip) == ('2.3522', '48.8566', None)
        # 数值不匹配：保持不变
        assert _resolve_paste_order(
            '10.0, 20.0', ('10.0', '20.0', None), clip) == (
            '10.0', '20.0', None)

    def test_edit_dialog_copy_then_paste_paris_roundtrip(self, monkeypatch):
        import tkinter as tk
        from ui import dialogs
        from ui.dialogs import EditCoordinatesDialog

        class _Var:
            def __init__(self, value=''):
                self.value = value

            def set(self, v):
                self.value = v

            def get(self):
                return self.value

        class _Window:
            def __init__(self, text=''):
                self.clip = text

            def clipboard_get(self):
                if self.clip is None:
                    raise tk.TclError('empty')
                return self.clip

            def clipboard_clear(self):
                self.clip = ''

            def clipboard_append(self, text):
                self.clip += text

        monkeypatch.setattr(dialogs.messagebox, 'showinfo',
                            lambda *a, **k: None)

        src = object.__new__(EditCoordinatesDialog)
        src.window = _Window()
        src.file_info = SimpleNamespace(
            latitude=48.8566, longitude=2.3522, altitude=10.0,
            filename='paris.jpg')
        src.app = SimpleNamespace(location_clipboard={
            'latitude': None, 'longitude': None, 'altitude': None,
            'source_file': None, 'timestamp': None})
        src._update_clip_status = lambda: None
        src._copy_location()

        copied = src.window.clip
        assert 'lat: 48.8566' in copied and 'lon: 2.3522' in copied
        assert src.app.location_clipboard['latitude'] == 48.8566
        assert src.app.location_clipboard['longitude'] == 2.3522

        dst = object.__new__(EditCoordinatesDialog)
        dst.window = _Window(copied)
        dst.lat_var = _Var()
        dst.lon_var = _Var()
        dst.alt_var = _Var('99')
        # 故意让内部剪贴板为空，验证仅凭复制文本即可无歧义粘贴
        dst.app = SimpleNamespace(location_clipboard={
            'latitude': None, 'longitude': None, 'altitude': None})
        dst._set_coord_system = lambda s: None
        dst._paste_location()
        assert dst.lat_var.value == '48.8566'
        assert dst.lon_var.value == '2.3522'
        assert dst.alt_var.value == '10'

        # 无高度坐标应清空旧高度
        dst.window = _Window('lat: 35.0, lon: 120.0')
        dst._paste_location()
        assert dst.lat_var.value == '35.0'
        assert dst.lon_var.value == '120.0'
        assert dst.alt_var.value == ''


# ---------------------------------------------------------------------------
# P3-1：批量位置粘贴清空旧高度 / 无标签消歧
# ---------------------------------------------------------------------------

class TestBatchPasteClearsAltitude:
    class _Entry:
        def __init__(self, val=''):
            self.val = val

        def delete(self, *a):
            self.val = ''

        def insert(self, idx, v):
            self.val = v

        def get(self):
            return self.val

    class _Window:
        def __init__(self, text):
            self.text = text

        def clipboard_get(self):
            return self.text

    @classmethod
    def _make_dialog(cls, text, clip, alt=''):
        from ui.dialogs import BatchLocationEditDialog
        dlg = object.__new__(BatchLocationEditDialog)
        dlg.window = cls._Window(text)
        dlg.lat_entry = cls._Entry()
        dlg.lon_entry = cls._Entry()
        dlg.alt_entry = cls._Entry(alt)
        dlg.app = SimpleNamespace(location_clipboard=clip)
        systems = []
        dlg._set_coord_system = lambda s: systems.append(s)
        return dlg, systems

    def test_paste_without_altitude_clears_stale_altitude(self):
        clip = {'latitude': None, 'longitude': None, 'altitude': None}
        dlg, _ = self._make_dialog('lat: 48.8566, lon: 2.3522', clip, alt='50')
        dlg._paste_location()
        assert dlg.lat_entry.val == '48.8566'
        assert dlg.lon_entry.val == '2.3522'
        assert dlg.alt_entry.val == ''

    def test_internal_clipboard_paste_without_altitude_clears_stale_altitude(self):
        clip = {'latitude': 31.2, 'longitude': 121.5, 'altitude': None}
        dlg, _ = self._make_dialog('not coordinates', clip, alt='75')
        dlg._paste_location()
        assert dlg.lat_entry.val == '31.2'
        assert dlg.lon_entry.val == '121.5'
        assert dlg.alt_entry.val == ''

    def test_unlabeled_swap_resolved_via_internal_clipboard(self):
        clip = {'latitude': 48.8566, 'longitude': 2.3522, 'altitude': None}
        dlg, _ = self._make_dialog('2.3522, 48.8566', clip, alt='50')
        dlg._paste_location()
        assert dlg.lat_entry.val == '48.8566'
        assert dlg.lon_entry.val == '2.3522'
        assert dlg.alt_entry.val == ''


# ---------------------------------------------------------------------------
# P2-1：音频扫描始终读取容器日期与 GPS
# ---------------------------------------------------------------------------

class TestAudioScannerAlwaysReadsMetadata:
    def test_flag_off_prefers_container_date_and_reads_gps(self, tmp_path, monkeypatch):
        import services.media_scanner as ms
        p = tmp_path / 'a.m4a'
        p.write_bytes(b'x')
        # 文件系统时间设为陈旧值，容器日期应优先
        os.utime(p, (1577836800, 1577836800))  # 2020-01-01 UTC
        target = datetime(2023, 7, 8, 9, 10, 11)
        calls = []
        monkeypatch.setattr(
            ms, 'extract_audio_metadata_with_exiftool',
            lambda fp: calls.append(fp) or (-33.86882, -151.20929, -12.34, target))
        info = ms._extract_file_info(str(p), only_process_with_date=False)
        assert calls == [str(p)]
        assert info.dt == target
        assert info.latitude == pytest.approx(-33.86882)
        assert info.longitude == pytest.approx(-151.20929)
        assert info.altitude == pytest.approx(-12.34)


# ---------------------------------------------------------------------------
# P2-2：版本一致性
# ---------------------------------------------------------------------------

class TestVersionConsistency:
    def test_init_version_matches_spec_default(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        init_src = open(os.path.join(root, '__init__.py'), encoding='utf-8').read()
        spec_src = open(os.path.join(root, 'ImageGeoTagger.spec'), encoding='utf-8').read()
        m = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', init_src)
        assert m
        version = m.group(1)
        assert re.search(
            r"_app_version\s*=\s*['\"]" + re.escape(version) + r"['\"]", spec_src)


# ---------------------------------------------------------------------------
# P3-2：extract_image_gps_with_exiftool EXIF Ref 符号
# ---------------------------------------------------------------------------

class TestExifGpsRefSign:
    def test_exif_group_applies_ref_sign(self, monkeypatch):
        import utils.exif_utils as eu
        monkeypatch.setattr(eu, '_run_exiftool_json', lambda targets: [{
            'EXIF:GPSLatitude': 33.86882, 'EXIF:GPSLongitude': 151.20929,
            'EXIF:GPSLatitudeRef': 'S', 'EXIF:GPSLongitudeRef': 'W',
        }])
        lat, lon, alt = eu.extract_image_gps_with_exiftool('/tmp/x.png')
        assert lat == pytest.approx(-33.86882)
        assert lon == pytest.approx(-151.20929)
        assert alt is None

    def test_exif_group_north_east_positive(self, monkeypatch):
        import utils.exif_utils as eu
        monkeypatch.setattr(eu, '_run_exiftool_json', lambda targets: [{
            'EXIF:GPSLatitude': 39.90882, 'EXIF:GPSLongitude': 116.39747,
            'EXIF:GPSLatitudeRef': 'N', 'EXIF:GPSLongitudeRef': 'E',
        }])
        assert eu.extract_image_gps_with_exiftool('/tmp/x.png') == (
            39.90882, 116.39747, None)

    def test_real_exif_written_negative_gps_read_back(self, tmp_path):
        from PIL import Image
        import utils.exif_utils as eu
        if not eu.check_exiftool()[0]:
            pytest.skip('需要 ExifTool')
        p = tmp_path / 'neg.png'
        Image.new('RGB', (8, 8), (10, 20, 30)).save(p, format='PNG')
        eu.update_image_gps(str(p), {
            'latitude': -33.86882, 'longitude': -151.20929, 'altitude': -12.34})
        lat, lon, alt = eu.extract_image_gps_with_exiftool(str(p))
        assert lat == pytest.approx(-33.86882, abs=1e-4)
        assert lon == pytest.approx(-151.20929, abs=1e-4)
        assert alt == pytest.approx(-12.34, abs=1e-2)


# ---------------------------------------------------------------------------
# P3-3 / P4-4：不支持格式报错文案与文档
# ---------------------------------------------------------------------------

class TestUnsupportedFormatMessages:
    @pytest.mark.parametrize('stderr, ext', [
        ('Error: Writing of this type of file is not supported - /tmp/x.tga\n', '.TGA'),
        ('Error: Writing of BMP files is not yet supported - /tmp/x.bmp\n', '.BMP'),
        ("Error: Can't currently write RIFF WAVE files - /tmp/x.wav\n", '.WAV'),
    ])
    def test_validate_result_maps_unsupported_to_localized_message(self, stderr, ext):
        import utils.exif_utils as eu
        with pytest.raises(Exception) as ei:
            eu._validate_exiftool_result(
                '', stderr, True, '/tmp/x' + ext.lower(), 'exiftool', [])
        msg = str(ei.value)
        assert '暂不支持写入' in msg and ext in msg

    def test_independent_process_path_maps_unsupported(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        f = tmp_path / 'x.tga'
        f.write_bytes(b'x')
        monkeypatch.setattr(eu, '_get_pool', lambda tool: None)

        def fake_run(*a, **k):
            return SimpleNamespace(
                returncode=1, stdout='',
                stderr='Error: Writing of this type of file is not supported - x.tga\n')

        monkeypatch.setattr(eu.subprocess, 'run', fake_run)
        with pytest.raises(Exception) as ei:
            eu._execute_exiftool('exiftool', ['-XMP:GPSLatitude=1'], str(f))
        msg = str(ei.value)
        assert '暂不支持写入' in msg and '.TGA' in msg
        assert '退出码' not in msg

    def test_real_tga_write_reports_localized_message(self, tmp_path):
        from PIL import Image
        import utils.exif_utils as eu
        if not eu.check_exiftool()[0]:
            pytest.skip('需要 ExifTool')
        p = tmp_path / 'a.tga'
        Image.new('RGB', (8, 8), (1, 2, 3)).save(p)
        with pytest.raises(Exception) as ei:
            eu.update_image_gps(str(p), {
                'latitude': 39.9, 'longitude': 116.4, 'altitude': None})
        msg = str(ei.value)
        assert '暂不支持写入' in msg and '.TGA' in msg

    def test_readme_and_config_docs_describe_readonly_formats(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        readme = open(os.path.join(root, 'README.md'), encoding='utf-8').read()
        for word in ('BMP', 'TGA', 'EXR', 'HDR', 'AIFF', '暂不支持写入'):
            assert word in readme, f'README 缺少 {word}'
        cfg = open(os.path.join(root, 'config.py'), encoding='utf-8').read()
        assert '读取兜底集合' in cfg and '可写集合' in cfg


# ---------------------------------------------------------------------------
# P4-1：QUICKTIME_EXTENSIONS 含 m4a/m4b/m4r
# ---------------------------------------------------------------------------

class TestQuickTimeAudioDatetime:
    @pytest.mark.parametrize('name', ['a.m4a', 'a.m4b', 'a.m4r'])
    def test_m4a_family_reads_quicktime_date(self, tmp_path, monkeypatch, name):
        from utils import media_utils as mu
        p = tmp_path / name
        p.write_bytes(b'x')
        target = datetime(2023, 7, 8, 9, 10, 11)
        calls = []

        def fake_qt(fp):
            calls.append(fp)
            return target

        monkeypatch.setattr(mu, 'read_quicktime_datetime', fake_qt)
        assert mu.get_existing_datetime(p, fallback_to_fs=False) == target
        assert calls == [p]

    def test_mp3_not_treated_as_quicktime_container(self, tmp_path, monkeypatch):
        from utils import media_utils as mu
        p = tmp_path / 'a.mp3'
        p.write_bytes(b'x')

        def fail(*a, **k):
            raise AssertionError('mp3 不应走 QuickTime 解析')

        monkeypatch.setattr(mu, 'read_quicktime_datetime', fail)
        assert mu.get_existing_datetime(p, fallback_to_fs=False) is None
        assert '.m4a' in mu.QUICKTIME_EXTENSIONS
        assert '.m4b' in mu.QUICKTIME_EXTENSIONS
        assert '.m4r' in mu.QUICKTIME_EXTENSIONS


# ---------------------------------------------------------------------------
# P4-2：ID3 / Vorbis 日期标签
# ---------------------------------------------------------------------------

class TestId3VorbisDateTags:
    def test_date_keys_and_parsing(self):
        import utils.exif_utils as eu
        for key in ('ID3:RecordingTime', 'ID3:DateTimeOriginal', 'Vorbis:Date'):
            assert key in eu._DATE_TAG_KEYS
        assert eu._parse_datetime_from_md(
            {'ID3:RecordingTime': '2022:03:04 05:06:07'}, eu._DATE_TAG_KEYS
        ) == datetime(2022, 3, 4, 5, 6, 7)
        assert eu._parse_datetime_from_md(
            {'Vorbis:Date': '2022-03-04'}, eu._DATE_TAG_KEYS
        ) == datetime(2022, 3, 4)
        assert eu._parse_datetime_from_md(
            {'ID3:DateTimeOriginal': '2022-03-04T05:06:07'}, eu._DATE_TAG_KEYS
        ) == datetime(2022, 3, 4, 5, 6, 7)
        # 仅年份/年月不完整日期不猜测月日
        assert eu._parse_datetime_from_md(
            {'ID3:RecordingTime': '2022'}, eu._DATE_TAG_KEYS) is None
        assert eu._parse_datetime_from_md(
            {'Vorbis:Date': '2022-03'}, eu._DATE_TAG_KEYS) is None

    def test_real_id3_mp3_date_readable(self, tmp_path):
        import utils.exif_utils as eu
        if not eu.check_exiftool()[0]:
            pytest.skip('需要 ExifTool')

        def synchsafe(n):
            return bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F,
                          (n >> 7) & 0x7F, n & 0x7F])

        payload = b'\x03' + b'2022-03-04T05:06:07'
        frame = b'TDRC' + synchsafe(len(payload)) + b'\x00\x00' + payload
        tag = b'ID3\x04\x00\x00' + synchsafe(len(frame)) + frame
        mp3_frame = bytes([0xFF, 0xFB, 0x90, 0x64]) + b'\x00' * 413
        p = tmp_path / 'id3.mp3'
        p.write_bytes(tag + mp3_frame)

        target = datetime(2022, 3, 4, 5, 6, 7)
        assert eu.extract_media_datetime_exiftool(str(p)) == target
        assert eu.extract_audio_metadata_with_exiftool(str(p))[3] == target


# ---------------------------------------------------------------------------
# P4-3：update_audio_date QuickTime 同步失败记日志
# ---------------------------------------------------------------------------

class TestAudioDateSyncFailureLogged:
    def test_sync_failure_logs_warning_and_keeps_xmp(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        p = tmp_path / 'a.m4a'
        p.write_bytes(b'fake')
        calls = []

        def fake_run(args, file_path, **kw):
            calls.append(list(args))
            if len(calls) == 2:
                raise Exception('sync boom')

        monkeypatch.setattr(eu, '_run_exiftool', fake_run)
        warnings = []
        monkeypatch.setattr(eu, 'log_warning',
                            lambda msg: warnings.append(str(msg)))
        # 不应抛异常：保留已写入的 XMP 日期，但必须记录同步失败
        eu.update_audio_date(str(p), datetime(2023, 7, 8, 9, 10, 11))
        assert len(calls) == 2
        assert any('QuickTime' in w and 'sync boom' in w for w in warnings)
