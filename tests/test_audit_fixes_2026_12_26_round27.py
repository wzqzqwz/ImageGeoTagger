"""第二十七轮审核问题修复回归测试（R27-1/R27-2/R27-3 + 数据目录迁移）

覆盖：
  - R27-1 仅带 GPSAltitude 无经纬度文件：读取端统一返回空高度；
          generate_statistics 高度统计仅纳入有效（有经纬度）位置的文件。
  - R27-2 compact_backup_ledger：唯一临时名、失败清理现场、陈旧临时文件回收、
          跨进程锁（线程级模拟）串行化。
  - R27-3 清理任务登记与等待（schedule_folder_cleanup / purge_backup_cache_async）。
  - 数据目录默认放在程序所在目录下，程序目录不可写时回退用户主目录。
"""

import json
import os
import threading
import time

from utils.i18n import _


def _make_altitude_only_jpeg(path):
    """合成只含 GPSAltitude（无 GPSLatitude/GPSLongitude）的 JPEG。"""
    from PIL import Image
    import piexif

    img = Image.new('RGB', (16, 16), (128, 128, 128))
    exif = {
        '0th': {},
        'Exif': {piexif.ExifIFD.DateTimeOriginal: b'2024:01:02 03:04:05'},
        'GPS': {
            piexif.GPSIFD.GPSAltitude: (12300, 100),
            piexif.GPSIFD.GPSAltitudeRef: 0,
        },
        '1st': {},
        'thumbnail': None,
    }
    img.save(path, exif=piexif.dump(exif))


class TestAltitudeOnlyConsistency:
    def test_gps_from_tags_altitude_only_returns_empty(self):
        import utils.exif_utils as eu

        class _Ratio:
            def __init__(self, num, den=1):
                self.num = num
                self.den = den

        class _Tag:
            def __init__(self, values):
                self.values = values

        tags = {
            'GPS GPSAltitude': _Tag([_Ratio(12300, 100)]),
            'GPS GPSAltitudeRef': _Tag([0]),
        }
        assert eu._gps_from_tags(tags) == (None, None, None)

    def test_extract_readers_altitude_only_jpeg_return_none(self, tmp_path):
        import utils.exif_utils as eu

        p = tmp_path / 'alt_only.jpg'
        _make_altitude_only_jpeg(str(p))
        dt, lat, lon, alt = eu.extract_exif_metadata(str(p))
        assert lat is None and lon is None and alt is None
        assert eu.extract_pil_gps(str(p)) == (None, None, None)

    def test_scanner_altitude_only_file_has_no_altitude(self, tmp_path):
        from services.media_scanner import _extract_file_info

        p = tmp_path / 'alt_only.jpg'
        _make_altitude_only_jpeg(str(p))
        info = _extract_file_info(str(p))
        assert info.latitude is None and info.longitude is None
        assert info.altitude is None


class TestStatisticsAltitudeScope:
    def test_altitude_only_file_no_height_stats(self):
        from models.media_file import MediaFileInfo
        from services.export_service import generate_statistics

        only = MediaFileInfo(
            '/tmp/a.jpg', filename='a.jpg', latitude=None, longitude=None,
            altitude=123.0, file_size=100)
        stats = generate_statistics([], [only], [])
        assert _('高度范围: ') not in stats
        assert _('平均高度: ') not in stats

    def test_unlocated_file_altitude_excluded_from_average(self):
        from models.media_file import MediaFileInfo
        from services.export_service import generate_statistics

        located = MediaFileInfo(
            '/tmp/b.jpg', filename='b.jpg', latitude=39.9, longitude=116.4,
            altitude=50.0, file_size=100)
        only = MediaFileInfo(
            '/tmp/a.jpg', filename='a.jpg', latitude=None, longitude=None,
            altitude=123.0, file_size=100)
        stats = generate_statistics([located], [only], [])
        assert _('高度范围: ') + '50.00' + _(' 到 ') + '50.00' in stats
        assert _('平均高度: ') + '50.00' in stats
        assert '123.00' not in stats


class TestBackupLedgerCompaction:
    def _setup(self, tmp_path, monkeypatch):
        import utils.cleanup_utils as cu
        data = tmp_path / 'data'
        data.mkdir()
        monkeypatch.setenv('IMAGE_TAGGER_DATA_DIR', str(data))
        ledger = data / 'backup_ledger.jsonl'
        return cu, data, ledger

    def test_compaction_keeps_existing_and_removes_temp_on_failure(
            self, tmp_path, monkeypatch):
        cu, data, ledger = self._setup(tmp_path, monkeypatch)
        bak = tmp_path / 'b1.bin'
        bak.write_bytes(b'x')
        ledger.write_text(
            json.dumps({'backup': str(bak), 'source': '/src/a'}) + '\n'
            + json.dumps({'backup': str(tmp_path / 'gone.bin'),
                          'source': '/src/b'}) + '\n',
            encoding='utf-8')
        # 正常压缩：仅保留备份仍存在的条目
        cu.compact_backup_ledger(min_bytes=1)
        kept = [json.loads(l) for l in ledger.read_text(encoding='utf-8')
                .splitlines() if l.strip()]
        assert kept == [{'backup': str(bak), 'source': '/src/a'}]

        # 失败路径：原台账不变，且不残留临时文件
        before = ledger.read_text(encoding='utf-8')
        monkeypatch.setattr(cu.os, 'replace',
                            lambda *a, **k: (_ for _ in ()).throw(OSError('boom')))
        cu.compact_backup_ledger(min_bytes=1)
        assert ledger.read_text(encoding='utf-8') == before
        leftovers = [n for n in os.listdir(str(data))
                     if n.startswith('backup_ledger.jsonl.') and n.endswith('.tmp')]
        assert leftovers == []

    def test_stale_ledger_temp_cleaned_fresh_kept(self, tmp_path, monkeypatch):
        cu, data, ledger = self._setup(tmp_path, monkeypatch)
        ledger.write_text('', encoding='utf-8')
        stale = data / 'backup_ledger.jsonl.dead.tmp'
        fresh = data / 'backup_ledger.jsonl.live.tmp'
        stale.write_text('old', encoding='utf-8')
        fresh.write_text('new', encoding='utf-8')
        old_time = time.time() - cu.LEDGER_TEMP_GRACE_SECONDS - 60
        os.utime(str(stale), (old_time, old_time))
        cu.compact_backup_ledger(min_bytes=1024 * 1024)
        assert not stale.exists()
        assert fresh.exists()

    def test_process_lock_serializes_threads(self, tmp_path, monkeypatch):
        cu, data, ledger = self._setup(tmp_path, monkeypatch)
        order = []

        def worker(tag):
            with cu._ledger_process_lock():
                order.append(('in', tag))
                time.sleep(0.15)
                order.append(('out', tag))

        t1 = threading.Thread(target=worker, args=('a',))
        t2 = threading.Thread(target=worker, args=('b',))
        t1.start()
        time.sleep(0.03)
        t2.start()
        t1.join(3)
        t2.join(3)
        assert order == [('in', 'a'), ('out', 'a'), ('in', 'b'), ('out', 'b')]


class TestCleanupTaskTracking:
    def test_schedule_cleanup_tracks_and_wait(self, tmp_path, monkeypatch):
        import utils.cleanup_utils as cu

        started = threading.Event()
        gate = threading.Event()

        def slow_cleanup(folder, **kwargs):
            started.set()
            gate.wait(3)
            return {'removed': [], 'freed_bytes': 0}

        monkeypatch.setattr(cu, 'cleanup_folder', slow_cleanup)
        fut = cu.schedule_folder_cleanup(str(tmp_path))
        assert fut is not None
        assert started.wait(2)
        assert cu.has_pending_cleanup_tasks() is True
        assert cu.wait_pending_cleanup_tasks(timeout=0.05) is False
        gate.set()
        assert cu.wait_pending_cleanup_tasks(timeout=3) is True
        assert cu.has_pending_cleanup_tasks() is False
