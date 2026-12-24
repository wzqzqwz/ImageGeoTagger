"""2026-12-25 第十四轮全面审核问题修复的回归测试（无需创建 Tk 窗口）

覆盖：
  P2-1  blank_exif_dates 除 -AllDates 外同步删除 XMP 日期标签
        （DateTimeDigitized / DateCreated / DateTime），避免旧拍摄日期残留
  P3-1  scan_folder(only_process_with_date=True) 将清空日期后的哨兵
        datetime.min 视为无有效日期跳过，与视频/音频回读 None 一致
  P4-1  _parse_coordinates 支持小数/整数混合坐标对（如 "39.9, 116"）
  P4-2  format_gps_coord 将负零/极小负数归一为 "0"
  P4-3  重命名模式扫描对清空日期后的哨兵也回退文件系统创建/修改时间
  P4-4  _detect_coord_system 仅解析链接主机名识别坐标系，普通文本中的
        gaode/amap.com/google. 字样不误切坐标系
  P4-5  _write_raw_gps_sidecar 注释修正（无行为变化，不单独测试）
"""

from datetime import datetime

import pytest


# ---------------------------------------------------------------------------
# P2-1：blank_exif_dates 清除 XMP 日期残留
# ---------------------------------------------------------------------------

class TestBlankExifDatesClearsXmp:
    @staticmethod
    def _run(tmp_path, monkeypatch, name):
        import utils.exif_utils as eu
        f = tmp_path / name
        f.write_bytes(b'II*\x00' + b'\x00' * 64)
        calls = []

        def fake_run(args, file_path, **kw):
            calls.append((list(args), dict(kw)))
            return '', ''

        monkeypatch.setattr(eu, '_run_exiftool', fake_run)
        monkeypatch.setattr(eu, '_restore_times', lambda *a, **k: None)
        eu.blank_exif_dates(str(f))
        return calls

    def test_jpeg_args_delete_xmp_date_tags(self, tmp_path, monkeypatch):
        calls = self._run(tmp_path, monkeypatch, 'a.jpg')
        assert len(calls) == 1
        args, kw = calls[0]
        assert args[0] == '-AllDates=0001:01:01 00:00:00'
        for tag in ('-XMP:DateTimeDigitized=',
                    '-XMP:DateCreated=',
                    '-XMP:DateTime='):
            assert tag in args
        assert kw.get('overwrite_in_place') is False

    def test_raw_keeps_overwrite_in_place_and_xmp_deletes(
            self, tmp_path, monkeypatch):
        calls = self._run(tmp_path, monkeypatch, 'a.NEF')
        assert len(calls) == 1
        args, kw = calls[0]
        for tag in ('-XMP:DateTimeDigitized=',
                    '-XMP:DateCreated=',
                    '-XMP:DateTime='):
            assert tag in args
        assert kw.get('overwrite_in_place') is True


# ---------------------------------------------------------------------------
# P3-1：只处理有日期文件时跳过清空哨兵 datetime.min
# ---------------------------------------------------------------------------

class TestOnlyProcessWithDateSkipsBlankSentinel:
    @staticmethod
    def _make_files(tmp_path):
        for name in ('blanked.jpg', 'nodate.jpg', 'dated.jpg'):
            (tmp_path / name).write_bytes(b'x')

    def test_scan_folder_skips_min_sentinel(self, tmp_path, monkeypatch):
        import services.media_scanner as ms
        self._make_files(tmp_path)
        dates = {
            'blanked.jpg': datetime.min,
            'nodate.jpg': None,
            'dated.jpg': datetime(2024, 5, 6, 7, 8, 9),
        }

        def fake_extract(path, only_process_with_date=False):
            info = ms.MediaFileInfo(path)
            info.dt = dates[path.rsplit('/', 1)[-1]]
            return info

        monkeypatch.setattr(ms, '_extract_file_info', fake_extract)
        a_list, b_list, gps, total, skipped = ms.scan_folder(
            str(tmp_path), only_process_with_date=True)
        assert total == 3
        assert skipped == 2
        assert a_list == []
        assert [i.path.rsplit('/', 1)[-1] for i in b_list] == ['dated.jpg']
        assert gps == []

    def test_scan_folder_without_filter_keeps_all(self, tmp_path, monkeypatch):
        import services.media_scanner as ms
        self._make_files(tmp_path)

        def fake_extract(path, only_process_with_date=False):
            info = ms.MediaFileInfo(path)
            info.dt = (datetime.min if path.endswith('blanked.jpg')
                       else datetime(2024, 5, 6, 7, 8, 9))
            return info

        monkeypatch.setattr(ms, '_extract_file_info', fake_extract)
        a_list, b_list, gps, total, skipped = ms.scan_folder(
            str(tmp_path), only_process_with_date=False)
        assert total == 3
        assert skipped == 0
        assert len(a_list) + len(b_list) == 3

    def test_video_does_not_fallback_when_filtering(self, tmp_path, monkeypatch):
        import services.media_scanner as ms
        f = tmp_path / 'clip.mp4'
        f.write_bytes(b'x')
        monkeypatch.setattr(ms, 'extract_video_gps_with_exiftool',
                            lambda p: (None, None, None, None))
        monkeypatch.setattr(ms, 'get_file_creation_datetime',
                            lambda p: datetime(2020, 1, 2, 3, 4, 5))
        info = ms._extract_file_info(str(f), only_process_with_date=True)
        assert info.dt is None
        info2 = ms._extract_file_info(str(f), only_process_with_date=False)
        assert info2.dt == datetime(2020, 1, 2, 3, 4, 5)


# ---------------------------------------------------------------------------
# P4-1：小数/整数混合坐标对
# ---------------------------------------------------------------------------

class TestMixedDecimalIntegerCoordinates:
    @pytest.mark.parametrize('text,expected', [
        ('39.9, 116', ('39.9', '116', None)),
        ('39, 116.4', ('39', '116.4', None)),
        ('39.9, 116, 12.5', ('39.9', '116', '12.5')),
        ('39.9 116', ('39.9', '116', None)),
        ('116 39.9', ('39.9', '116', None)),
        ('-33.9, 151', ('-33.9', '151', None)),
        ('(-33.9, 151)', ('-33.9', '151', None)),
    ])
    def test_mixed_pair_parsed(self, text, expected):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates(text) == expected

    @pytest.mark.parametrize('text', [
        '共 39 人 116 元',
        'IMG 39 116 2024',
        '39 116 2024',
        '30.5',
        '纬度: 30.5',
        '房间 2024 号 39 116',
    ])
    def test_non_coordinate_text_still_rejected(self, text):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates(text) is None


# ---------------------------------------------------------------------------
# P4-2：format_gps_coord 负零归一
# ---------------------------------------------------------------------------

class TestFormatGpsCoordNegativeZero:
    @pytest.mark.parametrize('value,expected', [
        (-0.0, '0'),
        (-1e-9, '0'),
        (-4e-9, '0'),
        (0.0, '0'),
        (-0.5, '-0.5'),
        (35.420289999999994, '35.42029'),
    ])
    def test_format(self, value, expected):
        from utils.media_utils import format_gps_coord
        assert format_gps_coord(value) == expected

    def test_none_is_empty(self):
        from utils.media_utils import format_gps_coord
        assert format_gps_coord(None) == ''


# ---------------------------------------------------------------------------
# P4-3：重命名模式对清空哨兵回退文件系统时间
# ---------------------------------------------------------------------------

class _StubVar:
    def __init__(self):
        self.value = None

    def set(self, v):
        self.value = v

    def get(self):
        return self.value if self.value is not None else ''


class _StubApp:
    def __init__(self):
        self.posted = []

    def post_to_ui(self, callback):
        self.posted.append(callback)
        callback()

    def release_processing(self):
        pass


class TestRenameScanSentinelFallback:
    @staticmethod
    def _scan(tmp_path, monkeypatch, mode='rename_file',
              existing=datetime.min, fs_creation=datetime(2023, 5, 6, 7, 8, 9),
              names=('a.jpg',)):
        import ui.date_tab as dt
        for n in names:
            (tmp_path / n).write_bytes(b'x')
        monkeypatch.setattr(dt, 'log_exc', lambda *a, **k: '')
        monkeypatch.setattr(dt, 'get_existing_datetime',
                            lambda *a, **k: existing)
        monkeypatch.setattr(dt, 'get_file_creation_datetime',
                            lambda *a, **k: fs_creation)
        monkeypatch.setattr(dt, 'parse_datetime_from_filename',
                            lambda name: datetime(2020, 1, 2, 3, 4, 5))
        monkeypatch.setattr(dt, 'extract_media_datetime_exiftool',
                            lambda *a, **k: None)

        obj = dt.DateTab.__new__(dt.DateTab)
        obj.app = _StubApp()
        obj.status_var = _StubVar()
        obj.progress_var = _StubVar()
        obj.files_to_process = []
        obj._update_preview = lambda: None
        obj._append_log = lambda s: None
        obj._set_ui_processing_state = lambda disabled: None
        dt.DateTab._scan_thread(obj, str(tmp_path), mode, False, True)
        return obj.files_to_process

    def test_blank_sentinel_falls_back_to_fs_time(self, tmp_path, monkeypatch):
        from models.media_file import FileStatus
        rows = self._scan(tmp_path, monkeypatch)
        assert len(rows) == 1
        row = rows[0]
        assert row['status'] == FileStatus.PENDING_RENAME
        assert row['original_date'] == '2023-05-06 07:08:09'

    def test_none_existing_falls_back_same_way(self, tmp_path, monkeypatch):
        from models.media_file import FileStatus
        rows = self._scan(tmp_path, monkeypatch, existing=None)
        assert rows[0]['status'] == FileStatus.PENDING_RENAME
        assert rows[0]['original_date'] == '2023-05-06 07:08:09'

    def test_real_metadata_date_not_overridden(self, tmp_path, monkeypatch):
        from models.media_file import FileStatus
        rows = self._scan(tmp_path, monkeypatch,
                          existing=datetime(2022, 8, 9, 10, 11, 12))
        assert rows[0]['status'] == FileStatus.PENDING_RENAME
        assert rows[0]['original_date'] == '2022-08-09 10:11:12'


# ---------------------------------------------------------------------------
# P4-4：坐标系识别仅按 URL 主机名
# ---------------------------------------------------------------------------

class TestCoordSystemUrlHostOnly:
    @pytest.mark.parametrize('content,expected', [
        # 链接主机名识别（含子域/精确主机名）
        ('https://uri.amap.com/marker?position=116.4,39.9', 'gcj02'),
        ('https://gaode.com/x', 'gcj02'),
        ('https://guihuayun.com/maps/getxy.php?xy=116.4,39.9', 'gcj02'),
        ('https://map.qq.com/?type=marker', 'gcj02'),
        ('https://apis.map.qq.com/uri/v1/marker?marker=coord:39.9,116.4',
         'gcj02'),
        ('https://maps.apple.com/place?coordinate=39.9,116.4', 'gcj02'),
        ('https://maps.apple.com.cn/place?coordinate=39.9,116.4', 'gcj02'),
        ('https://api.map.baidu.com/marker?location=39.9,116.4', 'bd09'),
        ('https://www.google.com/maps/@39.9,116.4,15z', 'wgs84'),
        ('https://maps.google.co.jp/maps/@39.9,116.4,15z', 'wgs84'),
        ('https://www.openstreetmap.org/?mlat=39.9&mlon=116.4', 'wgs84'),
        ('www.google.com/maps/@39.9,116.4,15z', 'wgs84'),
        ('uri.amap.com/marker?position=116.4,39.9', 'gcj02'),
        # 无链接或非地图域名不得误判
        ('39.9, 116.4', None),
        ('', None),
        ('lat: 39.9042, lon: 116.4074 备注 gaode', None),
        ('坐标来自 amap.com 与 google. 的说明', None),
        ('https://im.qq.com/news', None),
        ('https://notamap.com/x', None),
        ('https://amap.com.evil.com/x?position=116.4,39.9', None),
        ('https://google.evil.com/maps/@39.9,116.4', None),
        ('含链接 见 https://uri.amap.com/marker?position=116.4,39.9 请查收',
         'gcj02'),
    ])
    def test_detect(self, content, expected):
        from ui.dialogs import _detect_coord_system
        assert _detect_coord_system(content) == expected
