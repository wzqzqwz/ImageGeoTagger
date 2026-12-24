"""2026-12-24 第七轮全面审核问题修复的回归测试（无需创建 Tk 窗口）

覆盖：
  P1-1  音视频日期写入带 -api QuickTimeUTC=1（写→读不再偏移本地时区）
  P2-1  音频扫描同时回读 XMP GPS（一次 ExifTool 调用）
  P2-2  音频日期写入同步 QuickTime 日期，旧 QuickTime 不再遮蔽新日期
  P2-3  QuickTime creation_time=0 不再解析为 1904 年
  P3-1  视频日期提取不再回退 File/System 文件系统时间
  P3-2  语言包覆盖全部 _() 字面量键，6 语言键集合一致
  P3-3  日期页编辑后状态列同步刷新
  P4-1  批量位置粘贴失败回退内部位置剪贴板
  P4-2  树行刷新后按文件对象重定位行 id，避免旧 iid 误操作
"""
import ast
import json
import math
import os
import shutil
import struct
import subprocess
import wave
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest


# ---------------------------------------------------------------------------
# P1-1 / P2-2: 写入参数（-api QuickTimeUTC=1、音频同步 QuickTime）
# ---------------------------------------------------------------------------

class TestDateWriteArgs:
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

    def test_video_date_writes_use_quicktime_utc(self, tmp_path, monkeypatch):
        eu, path, calls = self._setup(tmp_path, monkeypatch, 'v.mp4')
        eu.update_video_date(path, datetime(2023, 7, 8, 9, 10, 11))
        assert len(calls) == 1
        assert calls[0][:2] == ['-api', 'QuickTimeUTC=1']
        assert '-QuickTime:CreateDate=2023:07:08 09:10:11' in calls[0]
        assert '-QuickTime:MediaCreateDate=2023:07:08 09:10:11' in calls[0]
        # 无效的 Keys:CreateDate 方法已清理
        assert not any('Keys:CreateDate' in a for a in calls[0])

    def test_m4a_audio_date_syncs_quicktime(self, tmp_path, monkeypatch):
        eu, path, calls = self._setup(tmp_path, monkeypatch, 'a.m4a')
        eu.update_audio_date(path, datetime(2023, 7, 8, 9, 10, 11))
        assert len(calls) == 2
        for call in calls:
            assert call[:2] == ['-api', 'QuickTimeUTC=1']
        assert any(a.startswith('-XMP:DateCreated=') for a in calls[0])
        assert any(a.startswith('-QuickTime:CreateDate=') for a in calls[1])

    def test_mp3_audio_date_keeps_single_xmp_write(self, tmp_path, monkeypatch):
        eu, path, calls = self._setup(tmp_path, monkeypatch, 'a.mp3')
        eu.update_audio_date(path, datetime(2023, 7, 8, 9, 10, 11))
        assert len(calls) == 1
        assert calls[0][:2] == ['-api', 'QuickTimeUTC=1']
        assert any(a.startswith('-XMP:DateCreated=') for a in calls[0])


# ---------------------------------------------------------------------------
# P2-3: QuickTime 零时间戳
# ---------------------------------------------------------------------------

class TestZeroQuickTimeTimestamp:
    @staticmethod
    def _box(tag, payload):
        return struct.pack('>I4s', 8 + len(payload), tag) + payload

    def test_zero_creation_time_returns_none(self, tmp_path):
        import utils.exif_utils as eu
        mvhd = self._box(b'mvhd', struct.pack('>B3xIIII', 0, 0, 0, 1000, 0))
        p = tmp_path / 'zero.mp4'
        p.write_bytes(self._box(b'ftyp', b'isom\x00\x00\x02\x00isomiso2')
                      + self._box(b'moov', mvhd))
        assert eu.read_quicktime_datetime(str(p)) is None

    def test_nonzero_creation_time_still_parsed(self, tmp_path):
        import utils.exif_utils as eu
        epoch = datetime(1904, 1, 1, tzinfo=timezone.utc)
        target = datetime(2020, 1, 1, tzinfo=timezone.utc)
        ts = int((target - epoch).total_seconds())
        mvhd = self._box(b'mvhd', struct.pack('>B3xIIII', 0, ts, ts, 1000, 0))
        p = tmp_path / 'ok.mp4'
        p.write_bytes(self._box(b'moov', mvhd))
        assert eu.read_quicktime_datetime(str(p)) == \
            target.astimezone().replace(tzinfo=None)


# ---------------------------------------------------------------------------
# P3-1: 视频日期不回退文件系统时间
# ---------------------------------------------------------------------------

class TestVideoNoFileSystemDateFallback:
    def test_only_file_modify_date_is_ignored(self, monkeypatch):
        import utils.exif_utils as eu
        monkeypatch.setattr(eu, '_run_exiftool_json', lambda targets: [{
            'SourceFile': '/tmp/x.mp4',
            'File:FileModifyDate': '2023:01:01 00:00:00+08:00',
            'System:FileModifyDate': '2023:01:01 00:00:00+08:00',
        }])
        assert eu.extract_video_gps_with_exiftool('/tmp/x.mp4') == \
            (None, None, None, None)

    def test_quicktime_date_still_used(self, monkeypatch):
        import utils.exif_utils as eu
        monkeypatch.setattr(eu, '_run_exiftool_json', lambda targets: [{
            'SourceFile': '/tmp/x.mp4',
            'QuickTime:CreateDate': '2023:07:08 01:10:11',
        }])
        dt = eu.extract_video_gps_with_exiftool('/tmp/x.mp4')[3]
        expected = datetime(2023, 7, 8, 1, 10, 11, tzinfo=timezone.utc) \
            .astimezone().replace(tzinfo=None)
        assert dt == expected

    def test_scanner_only_skips_no_date_video(self, tmp_path, monkeypatch):
        import services.media_scanner as ms
        p = tmp_path / 'nodate.mp4'
        p.write_bytes(b'x')
        monkeypatch.setattr(ms, 'extract_video_gps_with_exiftool',
                            lambda fp: (None, None, None, None))
        info = ms._extract_file_info(str(p), only_process_with_date=True)
        assert info.dt is None
        info2 = ms._extract_file_info(str(p), only_process_with_date=False)
        assert info2.dt is not None  # 关闭选项后才回退文件系统时间


# ---------------------------------------------------------------------------
# P2-1: 音频元数据一次读取（日期 + GPS）
# ---------------------------------------------------------------------------

class TestAudioMetadataExtraction:
    def test_audio_combined_reads_gps_and_date(self, monkeypatch):
        import utils.exif_utils as eu
        monkeypatch.setattr(eu, '_run_exiftool_json', lambda targets: [{
            'QuickTime:CreateDate': '2023:07:08 01:10:11',
            'XMP:GPSLatitude': 39.90882,
            'XMP:GPSLongitude': 116.39747,
            'XMP:GPSAltitude': 12.5,
            'XMP:GPSAltitudeRef': 1,
        }])
        lat, lon, alt, dt = eu.extract_audio_metadata_with_exiftool('/tmp/a.m4a')
        assert lat == pytest.approx(39.90882)
        assert lon == pytest.approx(116.39747)
        assert alt == pytest.approx(-12.5)  # Ref=1 表示海平面以下
        expected = datetime(2023, 7, 8, 1, 10, 11, tzinfo=timezone.utc) \
            .astimezone().replace(tzinfo=None)
        assert dt == expected


# ---------------------------------------------------------------------------
# P3-2: 语言包完整性
# ---------------------------------------------------------------------------

class TestLocaleCompleteness:
    REQUIRED_KEYS = ('ExifTool 常驻进程不存在', 'ExifTool 常驻进程已关闭')

    def test_all_translation_literals_exist_in_all_locales(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        literals = set()

        def collect(path):
            with open(path, encoding='utf-8') as fh:
                tree = ast.parse(fh.read())
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Name)
                        and node.func.id == '_'
                        and node.args
                        and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)):
                    literals.add(node.args[0].value)

        for name in ('main.py', 'config.py', '__init__.py', '__main__.py'):
            collect(os.path.join(root, name))
        for top in ('models', 'services', 'utils', 'ui'):
            for dirpath, dirs, files in os.walk(os.path.join(top, root)):
                dirs[:] = [d for d in dirs if d != '__pycache__']
                for fn in files:
                    if fn.endswith('.py'):
                        collect(os.path.join(dirpath, fn))

        locale_keys = []
        for lang in ('zh', 'en', 'fr', 'ru', 'es', 'ar'):
            with open(os.path.join(root, 'locales', lang + '.json'),
                      encoding='utf-8') as fh:
                data = json.load(fh)
            assert literals.issubset(data), \
                f'{lang} 缺少键: {sorted(literals - set(data))[:5]}'
            for key in self.REQUIRED_KEYS:
                assert data.get(key)
            locale_keys.append(set(data))
        for keys in locale_keys[1:]:
            assert keys == locale_keys[0]


# ---------------------------------------------------------------------------
# P3-3 / P4-2: 日期页状态列刷新 + 行 id 按对象重定位
# ---------------------------------------------------------------------------

class TestLiveTreeRowResolution:
    @staticmethod
    def _make_tree():
        from ui.dialogs import _resolve_live_item_id, _refresh_date_tab_row

        class FakeTree:
            def __init__(self, values, row_objects=None):
                self.values = values
                self._row_objects = row_objects

            def get_children(self):
                return tuple(self.values)

            def exists(self, iid):
                return iid in self.values

            def item(self, iid, option=None, **kw):
                if option == 'values':
                    return tuple(self.values[iid])
                if 'values' in kw:
                    self.values[iid] = list(kw['values'])

        return FakeTree, _resolve_live_item_id, _refresh_date_tab_row

    def test_result_tree_resolves_by_object_not_stale_iid(self):
        FakeTree, resolve, _refresh = self._make_tree()
        o1, o2 = object(), object()
        tree = FakeTree({'i1': [1], 'i2': [2]}, row_objects=[o1, o2])
        assert resolve(tree, 'i1', o2) == 'i2'
        # 已移除对象不得退回旧 iid（可能指向别的文件）
        assert resolve(tree, 'i1', object()) is None

    def test_date_tab_uses_updated_tree_id(self):
        FakeTree, resolve, _refresh = self._make_tree()
        tree = FakeTree({'i1': [1], 'i2': [2]}, row_objects=None)
        assert resolve(tree, 'i1', {'_tree_id': 'i2'}) == 'i2'

    def test_edit_date_refreshes_status_column(self):
        from models.media_file import FileStatus, status_text
        FakeTree, _resolve, refresh = self._make_tree()
        fi = {
            'path': '/p/a.jpg', 'filename': 'a.jpg',
            'original_date': '2023-07-08 09:10:11',
            'status': FileStatus.MANUALLY_EDITED, 'status_detail': '',
            '_tree_id': 'i1',
        }
        tree = FakeTree({
            'i1': ['1', 'a.jpg', '无', '', '', '待处理', '/p/a.jpg'],
        })
        refresh(tree, 'i1', fi, datetime(2023, 7, 8, 9, 10, 11), None, '/p/a.jpg')
        values = tree.item('i1', 'values')
        assert values[2] == '2023-07-08 09:10:11'
        assert values[5] == status_text(FileStatus.MANUALLY_EDITED, '')
        assert values[6] == '/p/a.jpg'

    def test_edit_date_in_rename_mode_updates_new_filename(self):
        FakeTree, _resolve, refresh = self._make_tree()
        fi = {
            'path': '/p/a.jpg', 'filename': 'a.jpg',
            'original_date': '2023-07-08 09:10:11',
            'status': 'manually_edited', 'status_detail': '',
            'manual_rename': False, '_tree_id': 'i1',
        }
        tree = FakeTree({
            'i1': ['1', 'a.jpg', '无', '', '', '待处理', '/p/a.jpg'],
        })
        rw = SimpleNamespace(
            operation_mode=SimpleNamespace(get=lambda: 'rename_file'),
            _gen_new_name=lambda fp, dt, info: 'NAMED.jpg')
        refresh(tree, 'i1', fi, datetime(2023, 7, 8, 9, 10, 11), rw, '/p/a.jpg')
        values = tree.item('i1', 'values')
        assert values[4] == 'NAMED.jpg'
        assert fi['_new_filename_display'] == 'NAMED.jpg'


# ---------------------------------------------------------------------------
# P4-1: 批量位置粘贴回退内部位置剪贴板
# ---------------------------------------------------------------------------

class TestBatchPasteFallback:
    class _Entry:
        def __init__(self):
            self.val = ''

        def delete(self, *a):
            self.val = ''

        def insert(self, idx, v):
            self.val = v

    class _Window:
        def __init__(self, text):
            self.text = text

        def clipboard_get(self):
            return self.text

    @staticmethod
    def _make_dialog(text, clip):
        from ui.dialogs import BatchLocationEditDialog
        dlg = object.__new__(BatchLocationEditDialog)
        dlg.window = TestBatchPasteFallback._Window(text)
        dlg.lat_entry = TestBatchPasteFallback._Entry()
        dlg.lon_entry = TestBatchPasteFallback._Entry()
        dlg.alt_entry = TestBatchPasteFallback._Entry()
        dlg.app = SimpleNamespace(location_clipboard=clip)
        systems = []
        dlg._set_coord_system = lambda s: systems.append(s)
        return dlg, systems

    def test_invalid_system_clipboard_falls_back_to_internal(self, monkeypatch):
        from ui import dialogs
        from utils.media_utils import format_gps_coord
        warnings = []
        monkeypatch.setattr(dialogs.messagebox, 'showwarning',
                            lambda *a, **k: warnings.append(a))
        dlg, systems = self._make_dialog(
            'not coordinates',
            {'latitude': 31.2, 'longitude': 121.5, 'altitude': None})
        dlg._paste_location()
        assert warnings == []
        assert dlg.lat_entry.val == format_gps_coord(31.2)
        assert dlg.lon_entry.val == format_gps_coord(121.5)
        assert systems == ['wgs84']

    def test_both_empty_shows_warning(self, monkeypatch):
        from ui import dialogs
        warnings = []
        monkeypatch.setattr(dialogs.messagebox, 'showwarning',
                            lambda *a, **k: warnings.append(a))
        dlg, _systems = self._make_dialog(
            'not coordinates',
            {'latitude': None, 'longitude': None, 'altitude': None})
        dlg._paste_location()
        assert len(warnings) == 1
        assert '不包含有效坐标' in warnings[0][1]


# ---------------------------------------------------------------------------
# 真实 ExifTool 端到端：音视频日期/GPS 写入→回读闭环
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


class TestRealExifToolRoundTrip:
    def test_audio_date_and_gps_roundtrip(self, tmp_path):
        import utils.exif_utils as eu
        import services.media_scanner as ms
        if not eu.check_exiftool()[0]:
            pytest.skip('需要 ExifTool')
        m4a = _make_m4a(tmp_path)
        target = datetime(2023, 7, 8, 9, 10, 11)

        eu.update_audio_date(str(m4a), target)
        # 写入 XMP + QuickTime（UTC 存储），所有读取路径一致回到输入时间
        assert eu.read_quicktime_datetime(str(m4a)) == target
        assert eu.extract_media_datetime_exiftool(str(m4a)) == target
        assert eu.extract_video_gps_with_exiftool(str(m4a))[3] == target
        assert ms._extract_file_info(str(m4a), True).dt == target

        loc = {'latitude': -33.86882, 'longitude': -151.20929,
               'altitude': -12.34}
        eu.update_audio_gps(str(m4a), loc)
        info = ms._extract_file_info(str(m4a), True)
        assert info.dt == target
        assert info.latitude == pytest.approx(loc['latitude'], abs=1e-4)
        assert info.longitude == pytest.approx(loc['longitude'], abs=1e-4)
        assert info.altitude == pytest.approx(loc['altitude'], abs=1e-2)

    def test_video_date_roundtrip(self, tmp_path):
        import utils.exif_utils as eu
        import services.media_scanner as ms
        if not eu.check_exiftool()[0]:
            pytest.skip('需要 ExifTool')
        m4a = _make_m4a(tmp_path)
        # 同一 QuickTime 容器内容以 .mp4 扩展名走视频日期写入路径
        v = tmp_path / 'clip.mp4'
        shutil.copyfile(m4a, v)
        target = datetime(2023, 7, 8, 9, 10, 11)

        eu.update_video_date(str(v), target)
        assert eu.read_quicktime_datetime(str(v)) == target
        assert eu.extract_media_datetime_exiftool(str(v)) == target
        assert eu.extract_video_gps_with_exiftool(str(v))[3] == target
        assert ms._extract_file_info(str(v), True).dt == target
