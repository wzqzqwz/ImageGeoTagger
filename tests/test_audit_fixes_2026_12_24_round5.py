"""2026-12-24 第三/四/五轮全面审核问题修复的回归测试（无需创建 Tk 窗口）

覆盖：
  第三轮 P2-1  常驻进程池关闭后释放管道 fd 与 atexit 回调（_kill 关流、close 清 workers）
  第三轮 P2-2  rename 挽救分支 tmp 删除失败不得回滚已落盘的新内容
  第三轮 P2-3  地理页扫描音频分支在 only_process_with_date 时读 ExifTool 日期
  第三轮 P3-1/第五轮 P4-3  exifread 不识别格式（音频/视频/GIF/BMP/RAF/CR3）跳过 exifread，
              不再打印 "File format not recognized."
  第三轮 P3-2  日期页批量重命名 worker 不直接改写 fi，主线程统一回填
  第三轮 P4-1  cleanup_folder 根目录隐藏子目录同样过滤
  第三轮 P4-2  地理页日志批量合并器线程安全（不重复投递、不丢日志）
  第四轮 P3-1  GPX 纳秒时间截断到微秒；解析失败一行告警而非完整堆栈
  第四轮 P3-2  scan_folder / 日期页扫描跳过隐藏系统目录
  第四轮 P3-3  导出数据为独立值快照（对象 copy / 字典复制）
  第四轮 P3-4  清空经纬度时高度同步清空（内存与磁盘一致）
  第四轮 P3-5  read_quicktime_datetime 处理 moov 内 64 位扩展子 atom
  第四轮 P4-1  _process_single_file_* 返回待回填字典，worker 不直接改写 fi
  第四轮 P4-3  i18n/窗口配置/RAW 模式配置路径按需解析（不固化 app_data_dir）
  第四轮 P4-4  README 与 spec 的 ExifTool 来源/缺失校验/BMP 只读说明
  第五轮 P2-1  GIF 写入 GPS/日期后扫描可完整回读，清除 GPS 后为空
  第五轮 P3-1  非 JPEG 图像三条日期写入入口标签集一致（process_file 走 update_image_date）
  第五轮 P4-1  BMP 说明（仅文档，写入失败仍明确报错）
  第五轮 P4-2  _parse_video_time_detailed 支持小写 utc 与 >6 位小数秒
  第五轮（补充） extract_image_gps_with_exiftool 读取 XMP/EXIF GPS 键
"""
import atexit
import importlib
import json
import os
import struct
import threading
import time
from datetime import datetime, timezone

import pytest


def _fd_count():
    """当前进程打开的 fd 数；平台无 /proc/self/fd 与 /dev/fd（如 Windows）时返回 None。"""
    for d in ('/proc/self/fd', '/dev/fd'):
        if os.path.isdir(d):
            try:
                return len(os.listdir(d))
            except OSError:
                return None
    return None


def _exiftool_supports_webp_write():
    """当前 ExifTool 是否支持写入 WEBP。

    Ubuntu 22.04 自带的 libimage-exiftool-perl 12.40 会报
    「Writing of WEBP files is not yet supported」；直接用独立临时目录里的
    WEBP 做一次真实写入探测（不写死版本阈值，也不污染用例 tmp_path），
    不支持时由用例 skip。
    """
    import subprocess
    import tempfile
    from PIL import Image
    from utils import exif_utils as eu
    ok, tool = eu.check_exiftool()
    if not ok or not tool:
        return False
    with tempfile.TemporaryDirectory() as td:
        probe = os.path.join(td, 'probe.webp')
        Image.new('RGB', (8, 8), (1, 2, 3)).save(probe, format='WEBP')
        r = subprocess.run(
            eu.exiftool_command(tool, ['-overwrite_original', '-Artist=probe', probe]),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            stdin=subprocess.DEVNULL, timeout=30)
    return r.returncode == 0


# ---------------------------------------------------------------------------
# 第三轮 P2-1：常驻进程池 fd / atexit 泄漏
# ---------------------------------------------------------------------------

class TestExifToolPoolLeak:
    def test_close_releases_fds_workers_and_atexit(self):
        import utils.exif_utils as eu
        available, tool_path = eu.get_exiftool_cached()
        if not available:
            pytest.skip('需要 ExifTool')
        base_atexit = atexit._ncallbacks()
        base_fd = _fd_count()
        for _ in range(3):
            pool = eu._ExifToolPool(2, tool_path)
            out, _err = pool.run(['-ver'], timeout=30)
            assert out.strip()
            worker = pool.workers[0]
            assert pool.close() is True
            # 关闭后 worker 不应再持有进程/管道引用
            assert worker.proc is None
            assert pool.workers == []
            del worker, pool
        assert atexit._ncallbacks() - base_atexit == 0
        # 每轮已关闭 2 个 worker × 3 条管道：修复前 3 轮会 +18 fd
        # Windows 无 /proc/self/fd 与 /dev/fd（_fd_count 返回 None），只校验 atexit
        after_fd = _fd_count()
        if base_fd is not None and after_fd is not None:
            assert after_fd - base_fd <= 2

    def test_closed_stream_converted_to_pool_error(self):
        """管道被关闭（看门狗超时）时 I/O 错误应转为执行层故障，便于重启/回退"""
        import utils.exif_utils as eu
        available, tool_path = eu.get_exiftool_cached()
        if not available:
            pytest.skip('需要 ExifTool')
        w = eu._StayOpenWorker(tool_path, eu._system_codepage())
        try:
            w.proc.stdin.close()
            with pytest.raises(eu._PoolExecutionError):
                w._run_command(['-ver'], 'utf-8', 10)
        finally:
            w.dead = True
            w._kill()
        assert w.proc is None


# ---------------------------------------------------------------------------
# 第三轮 P2-2：rename 挽救分支
# ---------------------------------------------------------------------------

class TestRenameSalvage:
    def test_unlink_failure_does_not_rollback_salvaged_content(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        if not eu.check_exiftool()[0]:
            pytest.skip('需要 ExifTool')
        f = tmp_path / 'a.jpg'
        f.write_bytes(b'A' * 600)
        tmp = str(f) + '_exiftool_tmp'
        new_content = b'B' * 700
        real_remove = os.remove

        def fake_remove(p, *a, **k):
            if os.path.abspath(os.fspath(p)) == os.path.abspath(tmp):
                raise PermissionError('unlink blocked')
            return real_remove(p, *a, **k)

        def fake_exec(tool, args, file_path, **kw):
            with open(tmp, 'wb') as fh:
                fh.write(new_content)
            raise Exception('Error: Error renaming temporary file')

        monkeypatch.setattr(eu, '_execute_exiftool', fake_exec)
        monkeypatch.setattr(os, 'remove', fake_remove)
        # 挽救成功应正常返回（不抛异常），且文件内容为新数据
        eu._run_exiftool(['-DateTime=2020:01:01 00:00:00'], str(f), strict=True)
        assert f.read_bytes() == new_content
        assert not os.path.exists(tmp)


# ---------------------------------------------------------------------------
# 第三轮 P2-3：音频扫描在 only_process_with_date 下读 ExifTool 日期
# ---------------------------------------------------------------------------

class TestAudioScanDate:
    def test_audio_ignored_by_geo_scanner(self, tmp_path):
        # 地理位置处理页只处理图像文件：音频文件不再提取日期/GPS，也不进入扫描结果
        import services.media_scanner as ms
        p = tmp_path / 'a.m4a'
        p.write_bytes(b'x')
        for flag in (True, False):
            info = ms._extract_file_info(str(p), only_process_with_date=flag)
            assert info.dt is None
            assert info.latitude is None and info.longitude is None
            assert info.altitude is None
        a_list, b_list, gps_data, total, skipped = ms.scan_folder(str(tmp_path))
        assert a_list == [] and b_list == [] and gps_data == []
        assert total == 0 and skipped == 0


# ---------------------------------------------------------------------------
# 第三轮 P3-1 / 第五轮 P4-3：exifread 静默（不识别格式跳过 + 日志 handler）
# ---------------------------------------------------------------------------

class TestExifreadSilence:
    @pytest.mark.parametrize('name', ['a.gif', 'a.bmp', 'a.tga', 'a.wav',
                                      'a.mp3', 'a.mp4', 'a.mov', 'a.raf', 'a.cr3'])
    def test_unsupported_formats_skip_exifread(self, monkeypatch, name):
        import utils.exif_utils as eu

        def fail(*a, **k):
            raise AssertionError('exifread 不应被调用')

        monkeypatch.setattr(eu.exifread, 'process_file', fail)
        p = '/tmp/' + name
        assert eu.read_exif_datetime(p) is None
        assert eu.extract_exif_metadata(p) == (None, None, None, None)
        assert eu.extract_exif_gps(p) == (None, None, None)

    def test_supported_format_still_uses_exifread(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        p = tmp_path / 'a.jpg'
        p.write_bytes(b'x')
        calls = []
        monkeypatch.setattr(eu.exifread, 'process_file',
                            lambda f, details=False: calls.append(1) or {})
        assert eu.read_exif_datetime(str(p)) is None
        eu.extract_exif_metadata(str(p))
        assert calls == [1, 1]

    def test_exifread_logger_has_null_handler(self):
        import logging
        importlib.import_module('utils.exif_utils')
        lg = logging.getLogger('exifread')
        assert any(isinstance(h, logging.NullHandler) for h in lg.handlers)

    @pytest.mark.parametrize('name', ['a.mp3', 'a.mp4', 'a.gif', 'a.bmp'])
    def test_get_existing_datetime_skips_exifread_for_unsupported(
            self, tmp_path, monkeypatch, name):
        from utils import media_utils as mu
        p = tmp_path / name
        p.write_bytes(b'x')

        def fail(*a, **k):
            raise AssertionError('exifread 不应被调用')

        monkeypatch.setattr(mu, 'read_exif_datetime', fail)
        assert mu.get_existing_datetime(p, fallback_to_fs=False) is None
        assert mu.get_existing_datetime(p, fallback_to_fs=True) is not None


# ---------------------------------------------------------------------------
# 第三轮 P3-2 / 第四轮 P4-1：worker 不直接改写 fi
# ---------------------------------------------------------------------------

class TestWorkerDoesNotMutateFi:
    def test_change_date_returns_updates_without_mutation(self):
        from ui.date_tab import DateTab
        from models.media_file import FileStatus
        obj = DateTab.__new__(DateTab)
        fi = {'path': '/tmp/x.jpg', 'original_date': None,
              'new_date': '2024-01-01 00:00:00'}
        before = dict(fi)
        updates = DateTab._process_single_file_change_date(
            obj, fi, dry_run=True, skip_existing=False)
        assert fi == before
        assert updates == {'status': FileStatus.DRY_RUN_DATE_CHANGED}

    def test_rename_returns_updates_without_mutation(self, tmp_path, monkeypatch):
        import ui.date_tab as dt
        from models.media_file import FileStatus
        src = tmp_path / '2024-01-15_10-30-45.jpg'
        src.write_bytes(b'x')
        fi = {'path': str(src), 'filename': src.name,
              'original_date': '2024-01-15 10:30:45',
              'status': FileStatus.PENDING_RENAME}
        before = dict(fi)
        monkeypatch.setattr(dt, '_no_clobber_rename', os.rename)

        class FakeSelf:
            def _cached_original_dt(self, info):
                return dt.DateTab._cached_original_dt(self, info)

            def _gen_new_name(self, *a, **kw):
                return 'new_name.jpg'

        updates = dt.DateTab._process_single_file_rename(
            FakeSelf(), fi, False, '', '')
        assert fi == before
        assert updates['status'] == FileStatus.RENAMED
        assert updates['filename'] == 'new_name.jpg'
        assert os.path.isfile(updates['path'])

    def test_apply_rename_results_updates_in_main_thread(self):
        from ui.date_tab import DateTab
        from models.media_file import FileStatus
        calls = []

        class FakeSelf:
            def _update_preview(self):
                calls.append('refresh')

        fi = {'path': '/old/a.jpg', 'filename': 'a.jpg', 'status': FileStatus.PENDING_RENAME}
        DateTab._apply_rename_results(FakeSelf(), [(fi, '/new/b.jpg', 'b.jpg')])
        assert fi['path'] == '/new/b.jpg'
        assert fi['filename'] == 'b.jpg'
        assert fi['status'] == FileStatus.MANUALLY_RENAMED
        assert fi['manual_rename'] is True
        assert calls == ['refresh']


# ---------------------------------------------------------------------------
# 第三轮 P4-1：cleanup_folder 根目录隐藏子目录
# ---------------------------------------------------------------------------

class TestCleanupHiddenDirs:
    def test_root_and_nested_hidden_dirs_are_skipped(self, tmp_path):
        from utils import cleanup_utils as cu
        old = time.time() - 3600
        (tmp_path / 'photo.jpg').write_bytes(b'orig')
        root_tmp = tmp_path / 'photo.jpg_exiftool_tmp'
        root_tmp.write_bytes(b'x')
        hidden_tmp = tmp_path / '.Trashes' / 'photo.jpg_exiftool_tmp'
        hidden_tmp.parent.mkdir()
        hidden_tmp.write_bytes(b'x')
        nested_tmp = tmp_path / 'sub' / '.Spotlight-V100' / 'photo.jpg_exiftool_tmp'
        nested_tmp.parent.mkdir(parents=True)
        nested_tmp.write_bytes(b'x')
        for p in (root_tmp, hidden_tmp, nested_tmp):
            os.utime(p, (old, old))

        stats = cu.cleanup_folder(str(tmp_path), dry_run=True)
        removed = [p for _k, p, _s in stats['removed']]
        assert str(root_tmp) in removed
        assert all('.Trashes' not in p and '.Spotlight-V100' not in p for p in removed)


# ---------------------------------------------------------------------------
# 第三轮 P4-2：日志批量合并器线程安全
# ---------------------------------------------------------------------------

class TestLogBatcher:
    def test_concurrent_appends_deliver_each_message_once(self):
        from ui.geo_tab import _LogBatcher
        emitted = []
        emit_lock = threading.Lock()

        def emit(batch):
            with emit_lock:
                emitted.append(batch)

        batcher = _LogBatcher(emit, batch_size=7)
        n_threads, per_thread = 10, 20
        threads = []
        for t in range(n_threads):
            def run(base=t * per_thread):
                for j in range(per_thread):
                    batcher.append(f'm{base + j}')
            threads.append(threading.Thread(target=run))
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        batcher.flush()
        lines = [line for batch in emitted for line in batch.split('\n')]
        assert sorted(lines) == sorted(f'm{i}' for i in range(n_threads * per_thread))


# ---------------------------------------------------------------------------
# 第四轮 P3-1 / 第五轮 P4-2：时间解析
# ---------------------------------------------------------------------------

class TestTimeParsing:
    def test_gpx_nanoseconds_truncated(self):
        from utils.gpx_utils import parse_gpx_time
        a = parse_gpx_time('2024-01-15T10:30:00.123456789Z')
        b = parse_gpx_time('2024-01-15T10:30:00.123456Z')
        assert a is not None and a == b
        assert parse_gpx_time('2024-01-15T10:30:00.999999999Z') == \
            parse_gpx_time('2024-01-15T10:30:00.999999Z')

    def test_gpx_file_keeps_nanosecond_point(self, tmp_path):
        from utils.gpx_utils import parse_gpx_file
        gpx = tmp_path / 'n.gpx'
        gpx.write_text(
            '<?xml version="1.0"?><gpx version="1.1"><trk><trkseg>'
            '<trkpt lat="39.9" lon="116.4"><time>2024-01-15T10:30:00.123456789Z</time></trkpt>'
            '<trkpt lat="39.91" lon="116.41"><time>2024-01-15T10:30:01Z</time></trkpt>'
            '</trkseg></trk></gpx>', encoding='utf-8')
        pts = parse_gpx_file(str(gpx))
        assert len(pts) == 2

    def test_malformed_gpx_time_warns_once_without_traceback(self, monkeypatch):
        import utils.gpx_utils as gu
        warnings = []
        monkeypatch.setattr(gu, 'log_warning', lambda msg, *a, **k: warnings.append(msg))
        monkeypatch.setattr(gu, 'log_exc',
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError('不应打堆栈')))
        assert gu.parse_gpx_time('not-a-time') is None
        assert gu.parse_gpx_time('2024-01-15 99:99:99') is None
        assert len(warnings) == 2
        assert 'not-a-time' in warnings[0]

    def test_video_time_lowercase_utc_and_nanoseconds(self):
        import utils.exif_utils as eu
        assert eu._parse_video_time_detailed('2024-01-15 10:30:00 utc') == \
            eu._parse_video_time_detailed('2024-01-15 10:30:00Z')
        assert eu._parse_video_time_detailed('2024-01-15 10:30:00 Utc') == \
            eu._parse_video_time_detailed('2024-01-15 10:30:00 UTC')
        a = eu._parse_video_time_detailed('2024-01-15T10:30:00.123456789Z')
        b = eu._parse_video_time_detailed('2024-01-15T10:30:00.123456Z')
        assert a == b and a[0] is not None


# ---------------------------------------------------------------------------
# 第四轮 P3-2：隐藏系统目录不纳入扫描
# ---------------------------------------------------------------------------

class TestHiddenDirsNotScanned:
    def test_scan_folder_skips_hidden_dirs(self, tmp_path, monkeypatch):
        import services.media_scanner as ms
        for sub in ('.Trashes', '.Spotlight-V100', 'normal'):
            d = tmp_path / sub
            d.mkdir()
            (d / 'IMG_0001.jpg').write_bytes(b'x')
        monkeypatch.setattr(ms, 'extract_exif_metadata', lambda fp: (None, None, None, None))
        monkeypatch.setattr(ms, 'extract_pil_gps', lambda fp: (None, None, None))
        monkeypatch.setattr(ms, 'extract_media_datetime_exiftool', lambda fp: None)
        a_list, b_list, _gps, total, _sk = ms.scan_folder(str(tmp_path))
        assert total == 1
        assert [x.filename for x in a_list + b_list] == ['IMG_0001.jpg']
        assert all('.Trashes' not in x.path and '.Spotlight-V100' not in x.path
                   for x in a_list + b_list)

    def test_date_tab_scan_skips_hidden_dirs(self, tmp_path, monkeypatch):
        import ui.date_tab as dt

        class StubVar:
            def set(self, v):
                pass

        class StubApp:
            def post_to_ui(self, cb):
                cb()

            def release_processing(self):
                pass

        for sub in ('.Trashes', 'normal'):
            d = tmp_path / sub
            d.mkdir()
            (d / '2020-01-02_03-04-05.jpg').write_bytes(b'x')
        monkeypatch.setattr(dt, 'log_exc', lambda *a, **k: '')
        monkeypatch.setattr(dt, 'get_existing_datetime', lambda *a, **k: None)
        monkeypatch.setattr(dt, 'get_file_creation_datetime', lambda *a, **k: None)

        obj = dt.DateTab.__new__(dt.DateTab)
        obj.app = StubApp()
        obj.status_var = StubVar()
        obj.progress_var = StubVar()
        obj._update_preview = lambda: None
        obj._append_log = lambda s: None
        obj._set_ui_processing_state = lambda disabled: None
        dt.DateTab._scan_thread(obj, str(tmp_path), 'change_date', False, True)
        names = [fi['filename'] for fi in obj.files_to_process]
        assert names == ['2020-02-01_03-04-05.jpg'] or names == ['2020-01-02_03-04-05.jpg']
        assert all('.Trashes' not in fi['path'] for fi in obj.files_to_process)


# ---------------------------------------------------------------------------
# 第四轮 P3-3：导出值快照
# ---------------------------------------------------------------------------

class TestExportSnapshots:
    def test_geo_snapshot_is_value_copy(self):
        from ui.geo_tab import _snapshot_export_data
        from models.media_file import MediaFileInfo
        from models.gps_data import GpsPoint

        class FakeApp:
            def __init__(self):
                self.lock = threading.Lock()
                self.a = [MediaFileInfo('/x/a.jpg', datetime_val=datetime(2020, 1, 1),
                                        latitude=1.0, longitude=2.0, altitude=3.0)]
                self.b = [MediaFileInfo('/x/b.jpg')]
                self.gps_data = [GpsPoint(datetime(2020, 1, 1), 39.9, 116.4, 10.0)]
                self.initial_a_count = 1
                self.initial_b_count = 1
                self.updated_count = 0

        app = FakeApp()
        a_snap, b_snap, gps_list, init_a, init_b, upd = _snapshot_export_data(app)
        assert len(a_snap) == 1 and a_snap[0] is not app.a[0]
        assert gps_list[0]['latitude'] == 39.9
        # 快照后改写原对象，不影响快照
        app.a[0].latitude = 99.0
        app.a[0].filename = 'changed.jpg'
        app.gps_data[0].latitude = 88.0
        assert a_snap[0].latitude == 1.0
        assert a_snap[0].filename == 'a.jpg'
        assert gps_list[0]['latitude'] == 39.9
        assert (init_a, init_b, upd) == (1, 1, 0)

    def test_date_rows_snapshot_is_independent_copy(self):
        from ui.date_tab import _snapshot_date_rows
        rows = [{'filename': 'a.jpg', 'status': 'pending'}]
        snap = _snapshot_date_rows(rows)
        rows[0]['status'] = 'changed'
        rows.append({'filename': 'b.jpg'})
        assert snap == [{'filename': 'a.jpg', 'status': 'pending'}]


# ---------------------------------------------------------------------------
# 第四轮 P3-4：清空经纬度时高度同步清空
# ---------------------------------------------------------------------------

class TestClearCoordsClearsAltitude:
    def test_clearing_lat_lon_sets_altitude_none_in_memory(self, tmp_path):
        import ui.dialogs as dialogs
        from models.media_file import MediaFileInfo
        from utils import exif_utils as eu
        from PIL import Image

        p = tmp_path / 'a.jpg'
        Image.new('RGB', (16, 16), (10, 20, 30)).save(p, 'JPEG')
        eu.update_image_gps(str(p), {'latitude': 39.9, 'longitude': 116.4, 'altitude': 50.0})
        lat, lon, alt = eu.extract_exif_gps(str(p))
        assert lat == pytest.approx(39.9, abs=1e-5) and alt == pytest.approx(50.0, abs=1e-3)

        class StubVar:
            def __init__(self, v):
                self._v = v

            def get(self):
                return self._v

        class FakeApp:
            def acquire_processing(self):
                return True

            def release_processing(self):
                pass

            def post_to_ui(self, cb):
                cb()

        fi = MediaFileInfo(str(p), latitude=39.9, longitude=116.4, altitude=50.0)
        obj = dialogs.EditCoordinatesDialog.__new__(dialogs.EditCoordinatesDialog)
        obj.app = FakeApp()
        obj.file_info = fi
        obj.lat_var = StubVar('')
        obj.lon_var = StubVar('')
        obj.alt_var = StubVar('50')
        obj.window = None
        obj._processing_acquired = False
        obj._get_coord_system = lambda: 'wgs84'

        def sync_apply(write_job, on_success):
            write_job()
            on_success()

        obj._async_apply_to_file = sync_apply
        obj._finalize_save = lambda: None
        obj._save()

        assert eu.extract_exif_gps(str(p)) == (None, None, None)
        assert fi.latitude is None and fi.longitude is None
        # 内存高度必须与磁盘一致（旧实现残留 50 导致界面显示与磁盘不符）
        assert fi.altitude is None


# ---------------------------------------------------------------------------
# 第四轮 P3-5：QuickTime 64 位扩展子 atom
# ---------------------------------------------------------------------------

class TestQuickTime64BitSubAtom:
    @staticmethod
    def _box(tag, payload):
        return struct.pack('>I4s', 8 + len(payload), tag) + payload

    def _mvhd(self, ts):
        payload = struct.pack('>B3xIIII', 0, ts, ts, 1000, 0)
        return self._box(b'mvhd', payload)

    def _free64(self):
        return struct.pack('>I4sQ', 1, b'free', 16)

    def test_64bit_sub_atom_inside_moov(self, tmp_path):
        import utils.exif_utils as eu
        epoch = datetime(1904, 1, 1, tzinfo=timezone.utc)
        target_utc = datetime(2020, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        ts = int((target_utc - epoch).total_seconds())
        expected = target_utc.astimezone().replace(tzinfo=None)

        p1 = tmp_path / '64.mp4'
        p1.write_bytes(self._box(b'moov', self._free64() + self._mvhd(ts)))
        assert eu.read_quicktime_datetime(str(p1)) == expected

        p2 = tmp_path / 'free64_first.mp4'
        p2.write_bytes(self._box(b'moov', self._free64() * 2 + self._mvhd(ts)))
        assert eu.read_quicktime_datetime(str(p2)) == expected

        p3 = tmp_path / 'ctrl.mp4'
        p3.write_bytes(self._box(b'moov', self._mvhd(ts)))
        assert eu.read_quicktime_datetime(str(p3)) == expected


# ---------------------------------------------------------------------------
# 第四轮 P4-3：配置路径按需解析
# ---------------------------------------------------------------------------

class TestConfigPathsDynamic:
    def test_paths_follow_data_dir_env(self, tmp_path, monkeypatch):
        import utils.i18n as i18n
        import ui.main_window as mw
        import ui.geo_tab as gt
        d1 = tmp_path / 'd1'
        d2 = tmp_path / 'd2'
        monkeypatch.setenv('IMAGE_TAGGER_DATA_DIR', str(d1))
        assert i18n._lang_config_path() == str(d1 / 'lang.json')
        assert mw._window_config_path() == str(d1 / 'window_config.json')
        assert gt._raw_mode_config_path() == str(d1 / 'raw_write_mode.json')
        i18n._save_lang('en')
        gt._save_raw_write_mode(False)
        assert json.loads((d1 / 'lang.json').read_text(encoding='utf-8'))['lang'] == 'en'
        assert json.loads((d1 / 'raw_write_mode.json').read_text(encoding='utf-8'))['sidecar'] is False

        monkeypatch.setenv('IMAGE_TAGGER_DATA_DIR', str(d2))
        assert i18n._lang_config_path() == str(d2 / 'lang.json')
        assert mw._window_config_path() == str(d2 / 'window_config.json')
        assert gt._raw_mode_config_path() == str(d2 / 'raw_write_mode.json')
        i18n._save_lang('fr')
        assert json.loads((d2 / 'lang.json').read_text(encoding='utf-8'))['lang'] == 'fr'
        assert json.loads((d1 / 'lang.json').read_text(encoding='utf-8'))['lang'] == 'en'


# ---------------------------------------------------------------------------
# 第五轮 P2-1：GIF 写入/回读闭环
# ---------------------------------------------------------------------------

class TestGifRoundTrip:
    def test_gif_gps_and_date_roundtrip(self, tmp_path):
        from PIL import Image
        from utils import exif_utils as eu
        from services import media_scanner as ms
        if not eu.check_exiftool()[0]:
            pytest.skip('需要 ExifTool')
        p = tmp_path / 'a.gif'
        Image.new('RGB', (8, 8), (200, 50, 50)).save(p, 'GIF')
        target = datetime(2023, 7, 8, 9, 10, 11)
        eu.update_image_gps(str(p), {'latitude': 39.9042, 'longitude': 116.4074,
                                     'altitude': 10.0})
        eu.update_image_date(str(p), target)
        assert eu.extract_media_datetime_exiftool(str(p)) == target

        info = ms._extract_file_info(str(p), only_process_with_date=True)
        assert info.dt == target
        assert info.latitude == pytest.approx(39.9042, abs=1e-4)
        assert info.longitude == pytest.approx(116.4074, abs=1e-4)
        assert info.altitude == pytest.approx(10.0, abs=1e-3)

        eu.remove_gps_info(str(p))
        info2 = ms._extract_file_info(str(p), only_process_with_date=True)
        assert info2.latitude is None and info2.longitude is None and info2.altitude is None
        assert info2.dt == target

    def test_gif_negative_coordinates(self, tmp_path):
        from PIL import Image
        from utils import exif_utils as eu
        from services import media_scanner as ms
        if not eu.check_exiftool()[0]:
            pytest.skip('需要 ExifTool')
        p = tmp_path / 'b.gif'
        Image.new('RGB', (8, 8), (1, 2, 3)).save(p, 'GIF')
        eu.update_image_gps(str(p), {'latitude': -33.86882, 'longitude': -151.20929,
                                     'altitude': -12.34})
        info = ms._extract_file_info(str(p), only_process_with_date=True)
        assert info.latitude == pytest.approx(-33.86882, abs=1e-4)
        assert info.longitude == pytest.approx(-151.20929, abs=1e-4)
        assert info.altitude == pytest.approx(-12.34, abs=1e-2)

    def test_scanner_uses_exiftool_gps_only_for_xmp_formats(self, tmp_path, monkeypatch):
        import services.media_scanner as ms
        monkeypatch.setattr(ms, 'extract_exif_metadata', lambda fp: (None, None, None, None))
        monkeypatch.setattr(ms, 'extract_pil_gps', lambda fp: (None, None, None))
        monkeypatch.setattr(ms, 'extract_media_datetime_exiftool',
                            lambda fp: datetime(2023, 7, 8, 9, 10, 11))
        calls = []
        monkeypatch.setattr(ms, 'extract_image_gps_with_exiftool',
                            lambda fp: calls.append(fp) or (39.9, 116.4, 10.0))

        gif = tmp_path / 'a.gif'
        gif.write_bytes(b'GIF89a')
        info = ms._extract_file_info(str(gif), only_process_with_date=True)
        assert calls == [str(gif)]
        assert (info.latitude, info.longitude, info.altitude) == (39.9, 116.4, 10.0)

        calls.clear()
        png = tmp_path / 'a.png'
        png.write_bytes(b'x')
        ms._extract_file_info(str(png), only_process_with_date=True)
        assert calls == []

    def test_extract_image_gps_with_exiftool_keys(self, monkeypatch):
        import utils.exif_utils as eu
        monkeypatch.setattr(eu, '_run_exiftool_json', lambda targets: [{
            'XMP:GPSLatitude': -33.86882, 'XMP:GPSLongitude': -151.20929,
            'XMP:GPSAltitude': 12.5}])
        lat, lon, alt = eu.extract_image_gps_with_exiftool('/tmp/x.gif')
        assert lat == pytest.approx(-33.86882)
        assert lon == pytest.approx(-151.20929)
        assert alt == pytest.approx(12.5)

        # 负高度：XMP/EXIF 高度值为无符号，由 GPSAltitudeRef=1 表示海平面以下
        monkeypatch.setattr(eu, '_run_exiftool_json', lambda targets: [{
            'XMP:GPSLatitude': -33.86882, 'XMP:GPSLongitude': -151.20929,
            'XMP:GPSAltitude': 12.5, 'XMP:GPSAltitudeRef': 1}])
        lat, lon, alt = eu.extract_image_gps_with_exiftool('/tmp/x.gif')
        assert lat == pytest.approx(-33.86882)
        assert alt == pytest.approx(-12.5)

        monkeypatch.setattr(eu, '_run_exiftool_json', lambda targets: [{
            'EXIF:GPSLatitude': 1.0, 'EXIF:GPSLongitude': 2.0}])
        assert eu.extract_image_gps_with_exiftool('/tmp/x.png') == (1.0, 2.0, None)

        monkeypatch.setattr(eu, '_run_exiftool_json', lambda targets: None)
        assert eu.extract_image_gps_with_exiftool('/tmp/x.png') == (None, None, None)


# ---------------------------------------------------------------------------
# 第五轮 P3-1：非 JPEG 图像三条日期写入入口标签集一致
# ---------------------------------------------------------------------------

class TestNonJpegDateTagConsistency:
    @staticmethod
    def _date_keys(path):
        import utils.exif_utils as eu
        md = eu._run_exiftool_json([str(path)])[0]
        return {k for k in md if ('Date' in k or 'DateTime' in k) and not k.startswith('File:')}

    def test_process_file_matches_update_image_date(self, tmp_path):
        from PIL import Image
        from utils import exif_utils as eu
        from services import date_processor as dp
        if not eu.check_exiftool()[0]:
            pytest.skip('需要 ExifTool')
        if not _exiftool_supports_webp_write():
            pytest.skip('当前 ExifTool 不支持写入 WEBP（如 Ubuntu 22.04 自带 12.40）')
        target = datetime(2023, 7, 8, 9, 10, 11)

        p_img = tmp_path / 'img.png'
        Image.new('RGB', (8, 8), (10, 20, 30)).save(p_img, 'PNG')
        eu.update_image_date(str(p_img), target)

        p_proc = tmp_path / '2023-07-08_09-10-11.png'
        Image.new('RGB', (8, 8), (10, 20, 30)).save(p_proc, 'PNG')
        ok, msg, skipped = dp.MediaDateRenamer(dry_run=False).process_file(
            str(p_proc), skip_existing=False)
        assert ok and not skipped, msg

        p_helper = tmp_path / 'helper.webp'
        Image.new('RGB', (8, 8), (10, 20, 30)).save(p_helper, 'WEBP')
        dp.update_file_shooting_date(str(p_helper), target, '.webp')

        keys_img = self._date_keys(p_img)
        keys_proc = self._date_keys(p_proc)
        keys_helper = self._date_keys(p_helper)
        assert keys_proc == keys_img
        assert keys_helper == keys_img
        assert 'XMP:DateTimeDigitized' in keys_img
        assert 'EXIF:DateTimeOriginal' in keys_img


# ---------------------------------------------------------------------------
# 第五轮 P4-1 / P4-4 / 配置集合
# ---------------------------------------------------------------------------

class TestConfigAndDocs:
    def test_exifread_extension_set(self):
        import config
        for ext in ('.gif', '.bmp', '.tga', '.exr', '.hdr', '.raf', '.x3f', '.cr3'):
            assert ext not in config.EXIFREAD_EXTENSIONS
        for ext in ('.jpg', '.jpeg', '.png', '.webp', '.heic', '.tif', '.tiff', '.nef', '.cr2'):
            assert ext in config.EXIFREAD_EXTENSIONS
        assert '.gif' in config.EXIFTOOL_XMP_GPS_EXTENSIONS
        assert '.gif' in config.IMAGE_EXTENSIONS

    def test_readme_and_spec_docs(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        readme = open(os.path.join(root, 'README.md'), encoding='utf-8').read()
        spec = open(os.path.join(root, 'ImageGeoTagger.spec'), encoding='utf-8').read()
        # BMP 只读说明与打包前需自行放置 ExifTool 的说明
        assert 'BMP' in readme and '暂不支持写入' in readme
        assert '不包含' in readme and 'exiftool/' in readme
        assert 'IGT_ALLOW_NO_EXIFTOOL' in spec
        assert 'ImageGeoTagger.app' in readme

    def test_gps_altitude_ref_written_as_raw_number(self):
        # ExifTool 对 GPSAltitudeRef 带 PrintConv：必须用 # 强制原始数值，
        # 否则 -GPSAltitudeRef=1 会被写成 0（负高度变正高度）
        import utils.exif_utils as eu
        neg = eu._build_gps_exiftool_args(
            {'latitude': 1.0, 'longitude': 2.0, 'altitude': -12.34})
        assert '-GPSAltitude=12.34' in neg
        assert '-GPSAltitudeRef#=1' in neg
        pos = eu._build_gps_exiftool_args(
            {'latitude': 1.0, 'longitude': 2.0, 'altitude': 5.0})
        assert '-GPSAltitudeRef#=0' in pos

    def test_process_file_routes_nonjpeg_image_to_update_image_date(self, tmp_path, monkeypatch):
        import services.date_processor as dp
        p = tmp_path / '2020-01-02_03-04-05.png'
        p.write_bytes(b'x')
        called = []
        monkeypatch.setattr(dp, 'get_existing_datetime', lambda *a, **k: None)
        monkeypatch.setattr(dp, 'extract_media_datetime_exiftool', lambda path: None)
        for attr in ('update_raw_date', 'update_video_date',
                     'update_audio_date', 'update_image_date'):
            monkeypatch.setattr(
                dp, attr, lambda path, dt, _a=attr: called.append(_a))
        ok, msg, skipped = dp.MediaDateRenamer(dry_run=False).process_file(
            str(p), skip_existing=False)
        assert ok and not skipped, msg
        assert called == ['update_image_date']
