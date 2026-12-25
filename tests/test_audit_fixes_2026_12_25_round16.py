"""2026-12-25 第十六轮审核问题修复回归测试

覆盖：
  P2-1 日期更新后的 XMP 同步补齐：新增 XMP:DateTime（XMP-tiff:DateTime），
       非 JPEG / RAW / 视频 / 音频写入时同步文件既有 XMP 日期，且不给
       无 XMP 的文件新增 XMP 段
  P3-1 常驻池超时后管道抛 OSError/BrokenPipe 的支路：归类为
       _PoolTimeoutError，不重试、不误报为普通执行层故障
  P4-1 视频扫描分支删除空操作死代码后的 only_process_with_date 行为保持
  P4-2 视频/音频全部写入方法失败时，异常消息附带底层原因 last_err
  P4-3 ImageGeoTagger.spec 打包时跳过 exiftool 隐藏目录/隐藏文件，且工作区
       无 `.new.*` 自解压残留
"""

import os
import threading
import time
from collections import deque
from datetime import datetime

import pytest

DS = '2025:03:04 05:06:07'
TARGET = datetime(2025, 3, 4, 5, 6, 7)


# ---------------------------------------------------------------------------
# P2-1：XMP 日期探测/同步
# ---------------------------------------------------------------------------

class TestXmpDateCollector:
    def test_plain_jpeg_skips_exiftool_probe(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        p = tmp_path / 'plain.jpg'
        p.write_bytes(b'\xff\xd8\xff\xd9')

        def boom(*a, **k):
            raise AssertionError('普通 JPEG 不应启动 ExifTool 探测 XMP')

        monkeypatch.setattr(eu, '_run_exiftool_json', boom)
        assert eu._collect_xmp_date_sync_args(str(p), DS) == []

    def test_jpeg_with_xmp_collects_all_six_date_tags(self, tmp_path,
                                                      monkeypatch):
        import utils.exif_utils as eu
        p = tmp_path / 'xmp.jpg'
        p.write_bytes(b'x')
        keys = ['XMP:CreateDate', 'XMP:ModifyDate', 'XMP:DateTimeOriginal',
                'XMP:DateTimeDigitized', 'XMP:DateCreated', 'XMP:DateTime']
        monkeypatch.setattr(eu, 'jpeg_has_xmp', lambda fp: True)
        monkeypatch.setattr(eu, '_run_exiftool_json', lambda targets: [
            {k: '2016:01:02 03:04:05' for k in keys} | {'EXIF:Make': 'X'}])
        args = eu._collect_xmp_date_sync_args(str(p), DS)
        assert args == [f'-{k}={DS}' for k in keys]
        assert f'-XMP:DateTime={DS}' in args

    def test_only_existing_tags_are_collected(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        p = tmp_path / 'xmp.jpg'
        p.write_bytes(b'x')
        monkeypatch.setattr(eu, 'jpeg_has_xmp', lambda fp: True)
        monkeypatch.setattr(eu, '_run_exiftool_json', lambda targets: [
            {'XMP:DateTime': '2016:01:02 03:04:05',
             'EXIF:ModifyDate': '2016:01:02 03:04:05'}])
        assert eu._collect_xmp_date_sync_args(str(p), DS) == [
            f'-XMP:DateTime={DS}']

    @pytest.mark.parametrize('result', [
        None, [], [{'Error': 'Not a valid image'}], ['not-a-dict'],
    ])
    def test_probe_empty_or_error_returns_no_args(self, tmp_path, monkeypatch,
                                                  result):
        import utils.exif_utils as eu
        p = tmp_path / 'xmp.jpg'
        p.write_bytes(b'x')
        monkeypatch.setattr(eu, 'jpeg_has_xmp', lambda fp: True)
        monkeypatch.setattr(eu, '_run_exiftool_json', lambda targets: result)
        assert eu._collect_xmp_date_sync_args(str(p), DS) == []

    def test_probe_exception_is_swallowed(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        p = tmp_path / 'xmp.jpg'
        p.write_bytes(b'x')
        monkeypatch.setattr(eu, 'jpeg_has_xmp', lambda fp: True)
        monkeypatch.setattr(eu, 'log_exc', lambda *a, **k: None)

        def fail(targets):
            raise RuntimeError('boom')

        monkeypatch.setattr(eu, '_run_exiftool_json', fail)
        assert eu._collect_xmp_date_sync_args(str(p), DS) == []

    def test_non_jpeg_probes_without_jpeg_header_check(self, tmp_path,
                                                      monkeypatch):
        import utils.exif_utils as eu
        p = tmp_path / 'a.png'
        p.write_bytes(b'x')

        def no_jpeg(fp):
            raise AssertionError('非 JPEG 不应调用 jpeg_has_xmp')

        monkeypatch.setattr(eu, 'jpeg_has_xmp', no_jpeg)
        monkeypatch.setattr(eu, '_run_exiftool_json', lambda targets: [
            {'XMP:ModifyDate': '2016:01:02 03:04:05'}])
        assert eu._collect_xmp_date_sync_args(str(p), DS) == [
            f'-XMP:ModifyDate={DS}']


class TestXmpDateSyncWrites:
    def test_sync_jpeg_xmp_date_uses_collector_strict_true(self, tmp_path,
                                                          monkeypatch):
        import utils.exif_utils as eu
        p = tmp_path / 'x.jpg'
        p.write_bytes(b'x')
        monkeypatch.setattr(
            eu, '_collect_xmp_date_sync_args',
            lambda fp, d: [f'-XMP:DateTime={d}'])
        calls = []

        def fake_run(args, file_path, **kw):
            calls.append((list(args), file_path, kw))

        monkeypatch.setattr(eu, '_run_exiftool', fake_run)
        eu._sync_jpeg_xmp_date(str(p), DS)
        assert calls == [([f'-XMP:DateTime={DS}'], str(p), {'strict': True})]

    def test_sync_jpeg_xmp_date_no_args_no_call(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        p = tmp_path / 'x.jpg'
        p.write_bytes(b'x')
        monkeypatch.setattr(eu, '_collect_xmp_date_sync_args',
                            lambda fp, d: [])
        calls = []
        monkeypatch.setattr(eu, '_run_exiftool',
                            lambda *a, **k: calls.append(1))
        eu._sync_jpeg_xmp_date(str(p), DS)
        assert calls == []

    def test_write_date_with_exiftool_merges_xmp_into_single_call(
            self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        p = tmp_path / 'a.png'
        p.write_bytes(b'x')
        monkeypatch.setattr(
            eu, '_collect_xmp_date_sync_args',
            lambda fp, d: [f'-XMP:CreateDate={d}', f'-XMP:DateTime={d}'])
        monkeypatch.setattr(eu, '_restore_times', lambda *a, **k: None)
        calls = []

        def fake_run(args, file_path, **kw):
            calls.append((list(args), kw))

        monkeypatch.setattr(eu, '_run_exiftool', fake_run)
        eu._write_date_with_exiftool(str(p), TARGET, 1, 2, 3)
        assert len(calls) == 1
        args, kw = calls[0]
        for a in (f'-DateTimeOriginal={DS}', f'-DateTime={DS}',
                  f'-DateTimeDigitized={DS}', f'-XMP:CreateDate={DS}',
                  f'-XMP:DateTime={DS}'):
            assert a in args
        assert kw.get('strict') is True

    def test_update_raw_date_merges_xmp_and_uses_in_place(self, tmp_path,
                                                          monkeypatch):
        import utils.exif_utils as eu
        p = tmp_path / 'raw.NEF'
        p.write_bytes(b'x')
        monkeypatch.setattr(eu, '_get_stat', lambda fp: (1, 2, 3))
        monkeypatch.setattr(eu, '_restore_times', lambda *a, **k: None)
        monkeypatch.setattr(
            eu, '_collect_xmp_date_sync_args',
            lambda fp, d: [f'-XMP:DateTimeOriginal={d}'])
        calls = []

        def fake_run(args, file_path, **kw):
            calls.append((list(args), kw))

        monkeypatch.setattr(eu, '_run_exiftool', fake_run)
        eu.update_raw_date(str(p), TARGET)
        assert len(calls) == 1
        args, kw = calls[0]
        for a in (f'-DateTimeOriginal={DS}', f'-DateTime={DS}',
                  f'-CreateDate={DS}', f'-XMP:DateTimeOriginal={DS}'):
            assert a in args
        assert kw.get('strict') is True
        assert kw.get('overwrite_in_place') is True


# ---------------------------------------------------------------------------
# P2-1：视频/音频日期写入同步既有 XMP
# ---------------------------------------------------------------------------

def _setup_video_date(monkeypatch, eu, tmp_path, name, xmp_args,
                      fail_plan=()):
    """通用打桩：返回 (_run_exiftool 调用记录, warnings 列表)"""
    p = tmp_path / name
    p.write_bytes(b'x')
    monkeypatch.setattr(eu, '_get_stat', lambda fp: (1, 2, 3))
    monkeypatch.setattr(eu, '_restore_times', lambda *a, **k: None)
    monkeypatch.setattr(eu, '_make_backup', lambda fp: None)
    monkeypatch.setattr(eu, '_collect_xmp_date_sync_args',
                        lambda fp, d: list(xmp_args))
    calls = []
    warnings = []
    monkeypatch.setattr(eu, 'log_warning', warnings.append)
    state = {'i': 0}

    def fake_run(args, file_path, **kw):
        idx = state['i']
        state['i'] += 1
        calls.append((list(args), kw))
        if idx in fail_plan:
            raise Exception(f'fail-{idx}')

    monkeypatch.setattr(eu, '_run_exiftool', fake_run)
    return str(p), calls, warnings


class TestVideoDateXmpSync:
    def test_quicktime_method_then_sync_all_existing_xmp(self, tmp_path,
                                                          monkeypatch):
        import utils.exif_utils as eu
        xmp = [f'-XMP:CreateDate={DS}', f'-XMP:ModifyDate={DS}',
               f'-XMP:DateTimeOriginal={DS}']
        path, calls, _ = _setup_video_date(monkeypatch, eu, tmp_path,
                                           'v.mov', xmp)
        eu.update_video_date(path, TARGET)
        assert len(calls) == 2
        assert calls[0][0][:2] == ['-api', 'QuickTimeUTC=1']
        assert any(a.startswith('-QuickTime:CreateDate=') for a in calls[0][0])
        assert calls[1][0] == xmp
        assert calls[1][1].get('strict') is True
        assert 'external_backup' not in calls[1][1]

    def test_xmp_method_does_not_rewrite_tags_it_already_wrote(
            self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        xmp = [f'-XMP:CreateDate={DS}', f'-XMP:ModifyDate={DS}',
               f'-XMP:DateTimeOriginal={DS}']
        # 索引 0 的 QuickTime 方法失败，索引 1 的 XMP 主方法成功
        path, calls, _ = _setup_video_date(monkeypatch, eu, tmp_path,
                                           'v.mov', xmp, fail_plan=(0,))
        eu.update_video_date(path, TARGET)
        assert len(calls) == 3
        main = calls[1][0]
        assert f'-XMP:CreateDate={DS}' in main
        assert f'-XMP:ModifyDate={DS}' in main
        sync = calls[2][0]
        assert sync == [f'-XMP:DateTimeOriginal={DS}']

    def test_sync_failure_keeps_container_result_and_logs(self, tmp_path,
                                                           monkeypatch):
        import utils.exif_utils as eu
        xmp = [f'-XMP:DateTimeOriginal={DS}']
        path, calls, warnings = _setup_video_date(
            monkeypatch, eu, tmp_path, 'v.mov', xmp, fail_plan=(1,))
        eu.update_video_date(path, TARGET)  # 不应抛出
        assert len(calls) == 2
        assert any('视频 XMP 日期同步写入失败' in w for w in warnings)

    def test_no_xmp_no_extra_write(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        path, calls, warnings = _setup_video_date(
            monkeypatch, eu, tmp_path, 'v.mov', [])
        eu.update_video_date(path, TARGET)
        assert len(calls) == 1
        assert warnings == []


class TestAudioDateXmpSync:
    def test_xmp_method_then_quicktime_and_remaining_xmp(self, tmp_path,
                                                         monkeypatch):
        import utils.exif_utils as eu
        xmp = [f'-XMP:DateCreated={DS}', f'-XMP:ModifyDate={DS}',
               f'-XMP:DateTimeOriginal={DS}', f'-XMP:CreateDate={DS}']
        path, calls, _ = _setup_video_date(monkeypatch, eu, tmp_path,
                                           'a.m4a', xmp)
        eu.update_audio_date(path, TARGET)
        assert len(calls) == 3
        assert f'-XMP:DateCreated={DS}' in calls[0][0]
        assert calls[0][0][:2] == ['-api', 'QuickTimeUTC=1']
        # 第二次为 M4A QuickTime 同步
        assert any(a.startswith('-QuickTime:CreateDate=') for a in calls[1][0])
        # 第三次只同步主方法未写的 XMP 标签
        assert calls[2][0] == [f'-XMP:DateTimeOriginal={DS}',
                               f'-XMP:CreateDate={DS}']
        assert calls[2][1].get('strict') is True

    def test_mp3_xmp_method_syncs_remaining_without_quicktime(
            self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        xmp = [f'-XMP:DateCreated={DS}', f'-XMP:ModifyDate={DS}',
               f'-XMP:DateTimeOriginal={DS}']
        path, calls, _ = _setup_video_date(monkeypatch, eu, tmp_path,
                                           'a.mp3', xmp)
        eu.update_audio_date(path, TARGET)
        assert len(calls) == 2
        assert calls[1][0] == [f'-XMP:DateTimeOriginal={DS}']

    def test_sync_failure_keeps_xmp_result_and_logs(self, tmp_path,
                                                     monkeypatch):
        import utils.exif_utils as eu
        xmp = [f'-XMP:DateTimeOriginal={DS}']
        path, calls, warnings = _setup_video_date(
            monkeypatch, eu, tmp_path, 'a.mp3', xmp, fail_plan=(1,))
        eu.update_audio_date(path, TARGET)  # 不应抛出
        assert len(calls) == 2
        assert any('音频 XMP 日期同步写入失败' in w for w in warnings)

    def test_no_xmp_no_extra_write(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        path, calls, warnings = _setup_video_date(
            monkeypatch, eu, tmp_path, 'a.mp3', [])
        eu.update_audio_date(path, TARGET)
        assert len(calls) == 1
        assert warnings == []


# ---------------------------------------------------------------------------
# P3-1：常驻池超时后的 OSError/BrokenPipe 支路
# ---------------------------------------------------------------------------

class _FakeStream:
    def __init__(self, proc, raise_oserror=False, eof=False):
        self.proc = proc
        self.raise_oserror = raise_oserror
        self.eof = eof
        self.closed = False
        self.writes = 0

    def write(self, data):
        self.writes += 1

    def flush(self):
        pass

    def readline(self):
        if not self.proc.killed.wait(2):
            return b''
        time.sleep(0.01)
        if self.raise_oserror:
            raise OSError(9, 'Bad file descriptor')
        if self.eof:
            return b''
        return b'{ready}\n'

    def close(self):
        self.closed = True


class _FakeProc:
    def __init__(self, raise_oserror=False, eof=False):
        self.killed = threading.Event()
        self.stdin = _FakeStream(self)
        self.stdout = _FakeStream(self, raise_oserror=raise_oserror, eof=eof)
        self.stderr = _FakeStream(self)

    def kill(self):
        self.killed.set()

    def wait(self, timeout=None):
        pass

    def poll(self):
        return None


def _make_worker(eu, proc, monkeypatch=None):
    w = eu._StayOpenWorker.__new__(eu._StayOpenWorker)
    w.tool_path = 'exiftool'
    w.code_page = 65001
    w.lock = threading.Lock()
    w.dead = False
    w._timeout_hit = False
    w._stderr_lines = deque()
    w._stderr_lock = threading.Lock()
    w._stderr_trimmed = 0
    w.proc = proc
    return w


class TestPoolTimeoutOSError:
    def test_oserror_after_watchdog_kill_is_timeout_and_not_retried(
            self, monkeypatch):
        import utils.exif_utils as eu
        proc = _FakeProc(raise_oserror=True)
        w = _make_worker(eu, proc)
        with pytest.raises(eu._PoolTimeoutError):
            w.run(['-ver'], timeout=0.02)
        assert proc.stdin.writes == 1  # 未重试
        assert w._timeout_hit is True
        assert w.dead is True
        assert w.proc is None

    def test_eof_after_watchdog_kill_still_timeout(self):
        import utils.exif_utils as eu
        proc = _FakeProc(eof=True)
        w = _make_worker(eu, proc)
        with pytest.raises(eu._PoolTimeoutError):
            w.run(['-ver'], timeout=0.02)
        assert proc.stdin.writes == 1
        assert w._timeout_hit is True

    def test_oserror_without_timeout_remains_execution_error(self):
        import utils.exif_utils as eu
        proc = _FakeProc(raise_oserror=True)
        # 不触发看门狗：让 killed 事件一开始就置位、但超时标志未置位
        proc.killed.set()
        w = _make_worker(eu, proc)
        with pytest.raises(eu._PoolExecutionError) as ei:
            w._run_command(['-ver'], 'utf-8', 5)
        assert not isinstance(ei.value, eu._PoolTimeoutError)
        assert w._timeout_hit is False

    def test_run_oserror_branch_wraps_as_timeout_when_flag_set(self):
        import utils.exif_utils as eu
        proc = _FakeProc()
        proc.killed.set()
        w = _make_worker(eu, proc)
        calls = []

        def fake_cmd(args, enc, timeout):
            calls.append(1)
            w._timeout_hit = True
            raise OSError(9, 'Bad file descriptor')

        w._run_command = fake_cmd
        with pytest.raises(eu._PoolTimeoutError):
            w.run(['-ver'], timeout=60)
        assert len(calls) == 1

    def test_run_oserror_without_timeout_flag_still_retries(self):
        import utils.exif_utils as eu
        proc = _FakeProc()
        proc.killed.set()
        w = _make_worker(eu, proc)
        w._restart = lambda: None
        calls = []

        def fake_cmd(args, enc, timeout):
            calls.append(1)
            raise OSError(9, 'Bad file descriptor')

        w._run_command = fake_cmd
        with pytest.raises(eu._PoolExecutionError) as ei:
            w.run(['-ver'], timeout=60)
        assert not isinstance(ei.value, eu._PoolTimeoutError)
        assert len(calls) == 2


# ---------------------------------------------------------------------------
# P4-1：视频扫描分支
# ---------------------------------------------------------------------------

class TestVideoScannerBranch:
    def test_only_process_with_date_flag_respected_for_video(
            self, tmp_path, monkeypatch):
        import services.media_scanner as ms
        p = tmp_path / 'v.mp4'
        p.write_bytes(b'x')
        monkeypatch.setattr(ms, 'extract_video_gps_with_exiftool',
                            lambda fp: (None, None, None, None))
        monkeypatch.setattr(ms, 'get_file_creation_datetime',
                            lambda pth: datetime(2020, 1, 2, 3, 4, 5))
        info = ms._extract_file_info(str(p), only_process_with_date=True)
        assert info.dt is None
        info2 = ms._extract_file_info(str(p), only_process_with_date=False)
        assert info2.dt == datetime(2020, 1, 2, 3, 4, 5)


# ---------------------------------------------------------------------------
# P4-2：多方法全部失败时异常附带底层原因
# ---------------------------------------------------------------------------

class TestMethodFailureMessages:
    def _patch_fail(self, eu, monkeypatch, tmp_path, name, err='底层原因-XYZ'):
        p = tmp_path / name
        p.write_bytes(b'x')
        monkeypatch.setattr(eu, '_get_stat', lambda fp: (1, 2, 3))
        monkeypatch.setattr(eu, '_restore_times', lambda *a, **k: None)
        monkeypatch.setattr(eu, '_make_backup', lambda fp: None)
        monkeypatch.setattr(eu, '_collect_xmp_date_sync_args',
                            lambda fp, d: [])
        warnings = []
        monkeypatch.setattr(eu, 'log_warning', warnings.append)

        def fail(args, file_path, **kw):
            raise Exception(err)

        monkeypatch.setattr(eu, '_run_exiftool', fail)
        return str(p), warnings

    def test_video_date_failure_includes_last_error(self, tmp_path,
                                                     monkeypatch):
        import utils.exif_utils as eu
        p, warnings = self._patch_fail(eu, monkeypatch, tmp_path, 'v.mov')
        with pytest.raises(Exception) as ei:
            eu.update_video_date(p, TARGET)
        msg = str(ei.value)
        assert '所有日期写入方法均失败，不支持的视频文件格式' in msg
        assert '底层原因-XYZ' in msg
        assert warnings

    def test_audio_date_failure_includes_last_error(self, tmp_path,
                                                     monkeypatch):
        import utils.exif_utils as eu
        p, _ = self._patch_fail(eu, monkeypatch, tmp_path, 'a.aiff')
        with pytest.raises(Exception) as ei:
            eu.update_audio_date(p, TARGET)
        msg = str(ei.value)
        assert '所有日期写入方法均失败，不支持的音频文件格式' in msg
        assert '底层原因-XYZ' in msg

    def test_video_gps_failure_includes_last_error(self, tmp_path,
                                                    monkeypatch):
        import utils.exif_utils as eu
        p, _ = self._patch_fail(eu, monkeypatch, tmp_path, 'v.mov')
        with pytest.raises(Exception) as ei:
            eu.update_video_gps(p, {'latitude': 1.0, 'longitude': 2.0,
                                    'altitude': None})
        msg = str(ei.value)
        assert '所有GPS写入方法均失败，不支持的视频文件格式' in msg
        assert '底层原因-XYZ' in msg

    def test_audio_gps_failure_includes_last_error(self, tmp_path,
                                                    monkeypatch):
        import utils.exif_utils as eu
        p, _ = self._patch_fail(eu, monkeypatch, tmp_path, 'a.aiff')
        with pytest.raises(Exception) as ei:
            eu.update_audio_gps(p, {'latitude': 1.0, 'longitude': 2.0,
                                    'altitude': None})
        msg = str(ei.value)
        assert '所有GPS写入方法均失败，不支持的音频文件格式' in msg
        assert '底层原因-XYZ' in msg


# ---------------------------------------------------------------------------
# P4-3：spec 跳过 exiftool 隐藏文件、工作区无自解压残留
# ---------------------------------------------------------------------------

class TestSpecSkipsHiddenExifToolFiles:
    def test_spec_filters_hidden_dirs_and_files(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        spec_src = open(os.path.join(root, 'ImageGeoTagger.spec'),
                        encoding='utf-8').read()
        assert "dirs[:] = [d for d in dirs if not d.startswith('.')]" in spec_src
        assert "if f.startswith('.'):" in spec_src
        assert 'continue' in spec_src

    def test_no_new_dot_temp_residue_under_exiftool(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        exiftool_dir = os.path.join(root, 'exiftool')
        residues = []
        for r, _dirs, files in os.walk(exiftool_dir):
            for f in files:
                if f.startswith('.new.'):
                    residues.append(os.path.join(r, f))
        assert residues == []


# ---------------------------------------------------------------------------
# 真实 ExifTool 端到端（无 ExifTool 环境自动跳过）
# ---------------------------------------------------------------------------

class TestRealExifToolXmpDateSync:
    def test_real_jpeg_all_xmp_dates_including_datetime_synced(
            self, tmp_path):
        import utils.exif_utils as eu
        if not eu.check_exiftool()[0]:
            pytest.skip('需要 ExifTool')
        from PIL import Image
        p = tmp_path / 'x.jpg'
        Image.new('RGB', (32, 32), 'red').save(p, 'JPEG')
        old = '2016:01:02 03:04:05'
        eu._run_exiftool([
            f'-XMP:CreateDate={old}', f'-XMP:ModifyDate={old}',
            f'-XMP:DateTimeOriginal={old}', f'-XMP:DateTimeDigitized={old}',
            f'-XMP:DateCreated={old}', f'-XMP:DateTime={old}',
        ], str(p), strict=True)
        eu.update_image_date(str(p), TARGET)
        md = eu._run_exiftool_json([str(p)])[0]
        for key in ('XMP:CreateDate', 'XMP:ModifyDate',
                    'XMP:DateTimeOriginal', 'XMP:DateTimeDigitized',
                    'XMP:DateCreated', 'XMP:DateTime'):
            assert str(md[key]).startswith(DS), key

    def test_real_png_all_xmp_dates_synced_and_plain_gains_none(
            self, tmp_path):
        import utils.exif_utils as eu
        if not eu.check_exiftool()[0]:
            pytest.skip('需要 ExifTool')
        from PIL import Image
        p = tmp_path / 'a.png'
        Image.new('RGB', (32, 32), 'blue').save(p, 'PNG')
        old = '2016:01:02 03:04:05'
        eu._run_exiftool([
            f'-XMP:CreateDate={old}', f'-XMP:ModifyDate={old}',
            f'-XMP:DateCreated={old}', f'-XMP:DateTimeOriginal={old}',
            f'-XMP:DateTimeDigitized={old}', f'-XMP:DateTime={old}',
        ], str(p), strict=True)
        eu.update_image_date(str(p), TARGET)
        md = eu._run_exiftool_json([str(p)])[0]
        for key in ('XMP:CreateDate', 'XMP:ModifyDate', 'XMP:DateCreated',
                    'XMP:DateTimeOriginal', 'XMP:DateTimeDigitized',
                    'XMP:DateTime'):
            assert str(md[key]).startswith(DS), key

        plain = tmp_path / 'plain.png'
        Image.new('RGB', (32, 32), 'white').save(plain, 'PNG')
        eu.update_image_date(str(plain), TARGET)
        md2 = eu._run_exiftool_json([str(plain)])[0]
        # 主写入 -DateTimeOriginal/-DateTime/-DateTimeDigitized 在 PNG 上本身
        # 可能映射出 XMP 标签；但「同步既有 XMP」不得把文件原本没有的
        # CreateDate/ModifyDate/DateCreated 等凭空加上
        for key in ('XMP:CreateDate', 'XMP:ModifyDate', 'XMP:DateCreated',
                    'XMP:DateTimeOriginal'):
            assert key not in md2, key

        plain_jpg = tmp_path / 'plain.jpg'
        Image.new('RGB', (32, 32), 'white').save(plain_jpg, 'JPEG')
        eu.update_image_date(str(plain_jpg), TARGET)
        md3 = eu._run_exiftool_json([str(plain_jpg)])[0]
        assert not [k for k in md3 if k.startswith('XMP:')]
