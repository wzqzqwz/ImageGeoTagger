"""2026-12-25 第十二轮全面审核问题修复的回归测试（无需创建 Tk 窗口）

覆盖：
  P2-1  RAW 日期写入（update_raw_date）与清除日期（blank_exif_dates，同类根因
        扫描发现）对 RAW 本体使用 overwrite_in_place=True，与 update_raw_gps /
        remove_gps_info 一致
  P2-2  _make_backup 不再继承源照片 mtime（copy2 后 os.utime 设为当前时间）：
        老照片的写前备份不会被 purge_backup_cache 立即删除，人为调旧的备份仍被清理
  P3-1  read_quicktime_datetime 支持 moov 自身使用 64 位扩展尺寸头（size==1）
  P3-2  extract_pil_gps 对 PIL 不支持的扩展名（CR3/RAF/X3F/MRW/EXR/HDR）早退，
        未知格式/损坏图像不写 ERROR traceback；扫描器处理 CR3 不再产生 traceback
"""

import logging
import os
import struct
import time
from datetime import datetime, timezone

import pytest


# ---------------------------------------------------------------------------
# P2-1：RAW 写路径 overwrite_in_place 一致性
# ---------------------------------------------------------------------------

class TestRawWritesUseInPlace:
    @staticmethod
    def _setup(tmp_path, monkeypatch, name):
        import utils.exif_utils as eu
        f = tmp_path / name
        f.write_bytes(b'II*\x00' + b'\x00' * 64)
        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_make_backup', lambda p: None)
        monkeypatch.setattr(eu, '_restore_times', lambda *a, **k: None)
        calls = []

        def fake_exec(tool_path, args, file_path, overwrite_in_place=False):
            calls.append((list(args), overwrite_in_place))
            return '', ''

        monkeypatch.setattr(eu, '_execute_exiftool', fake_exec)
        return eu, str(f), calls

    def test_update_raw_date_uses_in_place(self, tmp_path, monkeypatch):
        eu, path, calls = self._setup(tmp_path, monkeypatch, 'raw.nef')
        eu.update_raw_date(path, datetime(2024, 1, 2, 3, 4, 5))
        assert len(calls) == 1
        args, in_place = calls[0]
        assert '-DateTimeOriginal=2024:01:02 03:04:05' in args
        assert in_place is True

    def test_blank_exif_dates_in_place_only_for_raw(self, tmp_path, monkeypatch):
        eu, raw, calls = self._setup(tmp_path, monkeypatch, 'raw.nef')
        eu.blank_exif_dates(raw)
        assert calls and calls[-1][1] is True

        jpg = tmp_path / 'img.jpg'
        jpg.write_bytes(b'\xff\xd8\xff\xd9')
        eu.blank_exif_dates(str(jpg))
        assert len(calls) == 2
        assert calls[-1][1] is False

    def test_other_raw_body_writes_use_in_place(self, tmp_path, monkeypatch):
        eu, path, calls = self._setup(tmp_path, monkeypatch, 'raw2.NEF')
        monkeypatch.setattr(eu, '_raw_write_sidecar', False)
        eu.update_raw_gps(path, {'latitude': 39.9042, 'longitude': 116.4074,
                                 'altitude': 10})
        assert calls and calls[-1][1] is True

        calls.clear()
        monkeypatch.setattr(eu, '_file_has_gps_tags', lambda p: True)
        eu.remove_gps_info(path)
        assert calls and calls[0][1] is True


# ---------------------------------------------------------------------------
# P2-2：写前备份 mtime 不继承源照片（清理宽限期按备份创建时间计算）
# ---------------------------------------------------------------------------

class TestBackupMtimeFresh:
    def test_old_photo_backup_is_fresh_and_purge_keeps_it(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        import utils.cleanup_utils as cu
        cache = tmp_path / 'backups'
        cache.mkdir()
        monkeypatch.setattr(cu, 'backup_cache_dir', lambda: str(cache))
        monkeypatch.setattr(cu, 'record_backup', lambda *a, **k: None)

        src = tmp_path / 'old_photo.jpg'
        src.write_bytes(b'\xff\xd8' + b'x' * 2048 + b'\xff\xd9')
        old = time.time() - 30 * 24 * 3600
        os.utime(src, (old, old))  # 30 天前拍摄的老照片

        bak = eu._make_backup(str(src))
        assert bak and os.path.dirname(bak) == str(cache)
        assert time.time() - os.stat(bak).st_mtime < 60
        assert open(bak, 'rb').read() == src.read_bytes()

        removed, _freed = cu.purge_backup_cache()
        assert removed == 0
        assert os.path.exists(bak)

        # 人为把备份调旧到超过宽限期：仍应被清理，保留原有回收能力
        stale = time.time() - cu.DEFAULT_BACKUP_GRACE_SECONDS - 60
        os.utime(bak, (stale, stale))
        removed, freed = cu.purge_backup_cache()
        assert removed == 1 and freed == src.stat().st_size
        assert not os.path.exists(bak)


# ---------------------------------------------------------------------------
# P3-1：QuickTime 解析支持 moov 自身 64 位扩展尺寸头
# ---------------------------------------------------------------------------

class TestQuickTimeMoov64Header:
    @staticmethod
    def _box(tag, payload):
        return struct.pack('>I4s', 8 + len(payload), tag) + payload

    @staticmethod
    def _box64(tag, payload):
        return struct.pack('>I4sQ', 1, tag, 16 + len(payload)) + payload

    def _mvhd(self, ts):
        payload = struct.pack('>B3xIIII', 0, ts, ts, 1000, 0)
        return self._box(b'mvhd', payload)

    def _expected(self):
        epoch = datetime(1904, 1, 1, tzinfo=timezone.utc)
        target_utc = datetime(2020, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        ts = int((target_utc - epoch).total_seconds())
        return ts, target_utc.astimezone().replace(tzinfo=None)

    def test_64bit_moov_header_found(self, tmp_path):
        import utils.exif_utils as eu
        ts, expected = self._expected()
        ftyp = self._box(b'ftyp', b'qt  \x00\x00\x00\x00')
        p = tmp_path / 'moov64.mov'
        p.write_bytes(ftyp + self._box64(b'moov', self._mvhd(ts)))
        assert eu.read_quicktime_datetime(str(p)) == expected

    def test_32bit_moov_header_still_works(self, tmp_path):
        import utils.exif_utils as eu
        ts, expected = self._expected()
        p = tmp_path / 'moov32.mov'
        p.write_bytes(self._box(b'moov', self._mvhd(ts)))
        assert eu.read_quicktime_datetime(str(p)) == expected

    def test_64bit_moov_ignores_leading_free(self, tmp_path):
        import utils.exif_utils as eu
        ts, expected = self._expected()
        free64 = struct.pack('>I4sQ', 1, b'free', 16)
        p = tmp_path / 'moov64_fp.mov'
        p.write_bytes(self._box(b'mdat', b'x' * 16)
                      + self._box64(b'moov', free64 + self._mvhd(ts)))
        assert eu.read_quicktime_datetime(str(p)) == expected


# ---------------------------------------------------------------------------
# P3-2：extract_pil_gps 非 PIL 格式不刷 traceback 日志
# ---------------------------------------------------------------------------

class TestPilGpsQuietOnUnsupported:
    @pytest.mark.parametrize('ext', ['.cr3', '.raf', '.x3f', '.mrw', '.exr', '.hdr'])
    def test_unsupported_extension_short_circuits(self, tmp_path, monkeypatch, ext):
        import utils.exif_utils as eu
        p = tmp_path / ('photo' + ext)
        p.write_bytes(b'\x00' * 64)

        def _boom(*a, **k):
            raise AssertionError('extract_pil_gps should skip unsupported ext before Image.open')

        monkeypatch.setattr(eu.Image, 'open', _boom)
        assert eu.extract_pil_gps(str(p)) == (None, None, None)

    def test_unknown_or_corrupt_image_logs_no_traceback(self, tmp_path, caplog):
        import utils.exif_utils as eu
        p = tmp_path / 'unknown.bin'
        p.write_bytes(b'not an image data ' * 4)
        with caplog.at_level(logging.ERROR, logger='igt'):
            assert eu.extract_pil_gps(str(p)) == (None, None, None)
        assert not any('Traceback' in r.getMessage()
                       or 'UnidentifiedImageError' in r.getMessage()
                       for r in caplog.records)

    def test_scanner_cr3_logs_no_traceback(self, tmp_path, monkeypatch, caplog):
        import services.media_scanner as ms
        p = tmp_path / 'photo.cr3'
        p.write_bytes(b'\x00\x00\x00\x18ftypcrx \x00\x00\x00\x00mif1crx ' + b'\x00' * 128)
        monkeypatch.setattr(ms, 'extract_exif_metadata', lambda fp: (None, None, None, None))
        monkeypatch.setattr(ms, 'extract_media_datetime_exiftool', lambda fp: None)
        monkeypatch.setattr(ms, 'extract_image_gps_with_exiftool', lambda fp: (None, None, None))
        monkeypatch.setattr(ms, 'extract_raw_gps_with_exiftool', lambda fp: (None, None, None))

        with caplog.at_level(logging.ERROR, logger='igt'):
            info = ms._extract_file_info(str(p))
        assert (info.latitude, info.longitude, info.altitude) == (None, None, None)
        assert not any('Traceback' in r.getMessage()
                       or 'UnidentifiedImageError' in r.getMessage()
                       for r in caplog.records)
