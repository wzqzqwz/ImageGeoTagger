"""2026-12-25 第十七轮用户反馈修复回归测试

覆盖：
  - 结果窗口/异常只展示使用者能看懂的简短原因（不暴露完整目录、
    临时备份文件名、Errno）；完整诊断细节只写日志
  - 写前备份最后兜底放到源文件同目录，成功写完删除；失败时能从该备份恢复
  - 批量处理前一次性检查备份位置可写性，全部不可写时只提示一次并中止
"""

import os
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest


class TestUserFacingBackupError:
    def test_permission_denied_message_is_concise_and_details_logged(
            self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        src = tmp_path / '拍摄 2016-02-29 16-28-30.NEF'
        src.write_bytes(b'raw-data')
        cache = tmp_path / 'cache'
        cache.mkdir()
        monkeypatch.setattr(eu, '_backup_cache_dir', lambda: str(cache))
        warnings = []
        monkeypatch.setattr(eu, 'log_warning', warnings.append)

        def fail_mkstemp(*a, **k):
            raise PermissionError(1, 'Operation not permitted')

        monkeypatch.setattr(eu.tempfile, 'mkstemp', fail_mkstemp)
        with pytest.raises(eu.BackupError) as ei:
            eu._make_backup(str(src))
        msg = str(ei.value)
        assert msg == '无法创建写入前备份：没有写入权限'
        # 结果区文案不含完整路径/临时文件名/Errno
        assert str(tmp_path) not in msg
        assert '.igt_bak_' not in msg
        assert 'Errno' not in msg and 'Operation not permitted' not in msg
        # 详细诊断信息在日志（每个候选目录一条 + 最终汇总）
        attempt_logs = [w for w in warnings if '写前备份尝试失败' in w]
        assert len(attempt_logs) == 3  # cache / 临时目录 / 源文件同目录
        assert all('Operation not permitted' in w for w in attempt_logs)
        assert str(cache) in attempt_logs[0]
        assert any('写前备份失败（已尝试全部候选目录）' in w for w in warnings)
        assert 'PermissionError' in ei.value.detail

    def test_mixed_reasons_are_joined_concisely(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        src = tmp_path / 'a.NEF'
        src.write_bytes(b'raw')
        cache = tmp_path / 'cache'
        cache.mkdir()
        monkeypatch.setattr(eu, '_backup_cache_dir', lambda: str(cache))
        monkeypatch.setattr(eu, 'log_warning', lambda *a, **k: None)

        def fail_mkstemp(*a, **k):
            if k.get('dir') == str(cache):
                raise PermissionError(13, 'Permission denied')
            raise OSError(28, 'No space left on device')

        monkeypatch.setattr(eu.tempfile, 'mkstemp', fail_mkstemp)
        with pytest.raises(eu.BackupError) as ei:
            eu._make_backup(str(src))
        assert str(ei.value) == '无法创建写入前备份：没有写入权限、磁盘空间不足'

    def test_missing_source_file_concise_message(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        warnings = []
        monkeypatch.setattr(eu, 'log_warning', warnings.append)
        with pytest.raises(eu.BackupError) as ei:
            eu._make_backup(str(tmp_path / 'missing.NEF'))
        assert str(ei.value) == '无法创建写入前备份：源文件不存在或无法读取'
        assert str(tmp_path) not in str(ei.value)
        assert any('无法读取源文件大小' in w for w in warnings)


class TestBackupSourceDirFallback:
    def test_falls_back_to_source_dir_when_cache_and_temp_unwritable(
            self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        src = tmp_path / 'photo.NEF'
        src.write_bytes(b'RAW-CONTENT')
        cache = tmp_path / 'cache'
        cache.mkdir()
        monkeypatch.setattr(eu, '_backup_cache_dir', lambda: str(cache))
        monkeypatch.setattr(eu, 'log_warning', lambda *a, **k: None)
        real_mkstemp = eu.tempfile.mkstemp

        def fake_mkstemp(*a, **k):
            d = k.get('dir')
            if d is None or d == str(cache):
                raise PermissionError(1, 'Operation not permitted')
            return real_mkstemp(*a, **k)

        monkeypatch.setattr(eu.tempfile, 'mkstemp', fake_mkstemp)
        bak = eu._make_backup(str(src))
        try:
            assert os.path.dirname(bak) == str(src.parent)
            assert os.path.basename(bak).startswith('.igt_bak_')
            with open(bak, 'rb') as fh:
                assert fh.read() == b'RAW-CONTENT'
        finally:
            eu._safe_remove(bak)

    def test_source_dir_backup_deleted_after_successful_write(
            self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        src = tmp_path / 'photo.NEF'
        src.write_bytes(b'ORIGINAL')
        cache = tmp_path / 'cache'
        cache.mkdir()
        monkeypatch.setattr(eu, '_backup_cache_dir', lambda: str(cache))
        monkeypatch.setattr(eu, 'log_warning', lambda *a, **k: None)
        real_mkstemp = eu.tempfile.mkstemp

        def fake_mkstemp(*a, **k):
            d = k.get('dir')
            if d is None or d == str(cache):
                raise PermissionError(1, 'Operation not permitted')
            return real_mkstemp(*a, **k)

        monkeypatch.setattr(eu.tempfile, 'mkstemp', fake_mkstemp)
        monkeypatch.setattr(eu, 'get_exiftool_cached',
                            lambda: (True, '/fake/exiftool'))

        def fake_execute(tool_path, args, file_path, overwrite_in_place=False):
            with open(file_path, 'wb') as fh:
                fh.write(b'UPDATED')
            return '    1 image files updated\n', ''

        monkeypatch.setattr(eu, '_execute_exiftool', fake_execute)
        eu._run_exiftool_impl(['-XMP:GPSLatitude=1'], str(src))
        assert src.read_bytes() == b'UPDATED'
        # 成功后源文件同目录备份应被删除
        assert list(tmp_path.glob('.igt_bak_*')) == []

    def test_failed_write_restores_from_source_dir_backup(
            self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        src = tmp_path / 'photo.NEF'
        src.write_bytes(b'ORIGINAL')
        cache = tmp_path / 'cache'
        cache.mkdir()
        monkeypatch.setattr(eu, '_backup_cache_dir', lambda: str(cache))
        monkeypatch.setattr(eu, 'log_warning', lambda *a, **k: None)
        real_mkstemp = eu.tempfile.mkstemp

        def fake_mkstemp(*a, **k):
            d = k.get('dir')
            if d is None or d == str(cache):
                raise PermissionError(1, 'Operation not permitted')
            return real_mkstemp(*a, **k)

        monkeypatch.setattr(eu.tempfile, 'mkstemp', fake_mkstemp)
        monkeypatch.setattr(eu, 'get_exiftool_cached',
                            lambda: (True, '/fake/exiftool'))

        def fake_execute(tool_path, args, file_path, overwrite_in_place=False):
            with open(file_path, 'wb') as fh:
                fh.write(b'PARTIAL')
            raise Exception('write failed')

        monkeypatch.setattr(eu, '_execute_exiftool', fake_execute)
        with pytest.raises(Exception, match='write failed'):
            eu._run_exiftool_impl(['-XMP:GPSLatitude=1'], str(src))
        assert src.read_bytes() == b'ORIGINAL'
        assert list(tmp_path.glob('.igt_bak_*')) == []


class TestBackupPreflight:
    @staticmethod
    def _patch_probe(eu, monkeypatch, probe):
        calls = []

        def wrapped(d):
            calls.append(d)
            return probe(d)

        monkeypatch.setattr(eu.cleanup_utils, 'probe_writable_dir', wrapped)
        return calls

    def test_all_unwritable_returns_concise_once_and_logs_details(
            self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        cache = tmp_path / 'cache'
        tmpdir = tmp_path / 'sys-tmp'
        src = tmp_path / 'photos' / 'a.NEF'
        monkeypatch.setattr(eu.cleanup_utils, 'backup_cache_probe_dirs',
                            lambda: [str(cache)])
        monkeypatch.setattr(eu.tempfile, 'gettempdir', lambda: str(tmpdir))
        warnings = []
        monkeypatch.setattr(eu, 'log_warning', warnings.append)
        calls = self._patch_probe(
            eu, monkeypatch,
            lambda d: (False, PermissionError(1, 'Operation not permitted')))
        ok, msg = eu.preflight_backup_writability([str(src)])
        assert ok is False
        assert msg == ('无法创建写入前备份：没有写入权限，已中止处理。'
                       '请检查系统权限设置或磁盘空间。')
        assert str(cache) not in msg and str(tmpdir) not in msg
        assert str(src.parent) not in msg
        assert calls == [str(cache), str(tmpdir), str(src.parent)]
        details = [w for w in warnings if '写前备份预检失败' in w]
        assert len(details) == 4  # 3 个目录 + 最终汇总
        assert all('Operation not permitted' in w for w in details)

    def test_disk_full_preflight_message(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        monkeypatch.setattr(eu.cleanup_utils, 'backup_cache_probe_dirs',
                            lambda: [str(tmp_path / 'cache')])
        monkeypatch.setattr(eu.tempfile, 'gettempdir',
                            lambda: str(tmp_path / 'tmp'))
        monkeypatch.setattr(eu, 'log_warning', lambda *a, **k: None)
        self._patch_probe(
            eu, monkeypatch,
            lambda d: (False, OSError(28, 'No space left on device')))
        ok, msg = eu.preflight_backup_writability(
            [str(tmp_path / 'photos' / 'a.NEF')])
        assert ok is False
        assert '磁盘空间不足' in msg

    def test_writable_cache_short_circuits_without_log(self, tmp_path,
                                                       monkeypatch):
        import utils.exif_utils as eu
        cache = tmp_path / 'cache'
        monkeypatch.setattr(eu.cleanup_utils, 'backup_cache_probe_dirs',
                            lambda: [str(cache)])
        warnings = []
        monkeypatch.setattr(eu, 'log_warning', warnings.append)
        calls = self._patch_probe(eu, monkeypatch, lambda d: (True, None))
        ok, msg = eu.preflight_backup_writability(
            [str(tmp_path / 'photos' / 'a.NEF')])
        assert ok is True and msg == ''
        assert calls == [str(cache)]
        assert warnings == []

    def test_temp_writable_after_cache_failure(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        cache = tmp_path / 'cache'
        tmpdir = tmp_path / 'tmp'
        monkeypatch.setattr(eu.cleanup_utils, 'backup_cache_probe_dirs',
                            lambda: [str(cache)])
        monkeypatch.setattr(eu.tempfile, 'gettempdir', lambda: str(tmpdir))

        def probe(d):
            if d == str(cache):
                return False, PermissionError(1, 'Operation not permitted')
            return True, None

        calls = self._patch_probe(eu, monkeypatch, probe)
        ok, msg = eu.preflight_backup_writability(
            [str(tmp_path / 'photos' / 'a.NEF')])
        assert ok is True and msg == ''
        assert calls == [str(cache), str(tmpdir)]

    def test_source_dir_writable_after_standard_failures(self, tmp_path,
                                                         monkeypatch):
        import utils.exif_utils as eu
        cache = tmp_path / 'cache'
        tmpdir = tmp_path / 'tmp'
        src = tmp_path / 'photos' / 'a.NEF'
        monkeypatch.setattr(eu.cleanup_utils, 'backup_cache_probe_dirs',
                            lambda: [str(cache)])
        monkeypatch.setattr(eu.tempfile, 'gettempdir', lambda: str(tmpdir))

        def probe(d):
            if d in (str(cache), str(tmpdir)):
                return False, PermissionError(1, 'Operation not permitted')
            return True, None

        calls = self._patch_probe(eu, monkeypatch, probe)
        ok, msg = eu.preflight_backup_writability([str(src)])
        assert ok is True and msg == ''
        assert calls == [str(cache), str(tmpdir), str(src.parent)]


class TestGeoProcessorPreflightAndMessage:
    def test_preflight_failure_logs_once_and_aborts(self, tmp_path,
                                                    monkeypatch):
        import services.geo_processor as gp
        src = tmp_path / '拍摄 2016-02-29 16-28-30.NEF'
        src.write_bytes(b'x')
        msg = ('无法创建写入前备份：没有写入权限，已中止处理。'
               '请检查系统权限设置或磁盘空间。')
        monkeypatch.setattr(gp, 'preflight_backup_writability',
                            lambda paths: (False, msg))
        called = []
        monkeypatch.setattr(
            gp, '_update_file_location',
            lambda p, loc: called.append(p))

        def fail_if_called(*a, **k):
            raise AssertionError('预检失败后不应进入写入阶段')

        # 只替换写入函数；上面 used monkeypatch 直接设置会使 lambda 记录，
        # 这里改为抛异常确认未被调用
        monkeypatch.setattr(gp, '_update_file_location', fail_if_called)
        b_list = [SimpleNamespace(dt=datetime(2020, 1, 1, 0, 5),
                                  path=str(src), _write_retries=0)]
        logs = []
        updated, a_out, b_out = gp.process_location_info(
            [], b_list, [], log_callback=logs.append,
            lock=threading.Lock())
        assert updated == 0
        assert b_out is b_list and a_out == []
        assert logs == [msg]  # 只提示一次，没有逐文件重试/写入失败刷屏
        assert called == []
        # 预检失败直接返回，b_list 里的重试计数也不应被增加
        assert getattr(b_list[0], '_write_retries', 0) == 0

    def test_write_failure_line_is_user_friendly(self, tmp_path, monkeypatch):
        import services.geo_processor as gp
        import utils.exif_utils as eu
        src = tmp_path / '拍摄 2016-02-29 16-28-30.NEF'
        src.write_bytes(b'x')
        monkeypatch.setattr(gp, 'preflight_backup_writability',
                            lambda paths: (True, ''))

        def fail_write(path, loc):
            raise eu.BackupError('无法创建写入前备份：没有写入权限',
                                 detail='内部完整路径/errno 细节')

        monkeypatch.setattr(gp, '_update_file_location', fail_write)
        ref = SimpleNamespace(dt=datetime(2020, 1, 1, 0, 0),
                              latitude=1.0, longitude=2.0, altitude=None)
        img = SimpleNamespace(dt=datetime(2020, 1, 1, 0, 5),
                              path=str(src),
                              filename='拍摄 2016-02-29 16-28-30.NEF',
                              _write_retries=0)
        logs = []
        updated, _, _ = gp.process_location_info(
            [ref], [img], [], threshold_minutes=60, max_iterations=1,
            log_callback=logs.append, lock=threading.Lock())
        assert updated == 0
        expected = ('写入失败(1/3): 拍摄 2016-02-29 16-28-30.NEF - '
                    '无法创建写入前备份：没有写入权限')
        assert logs == [expected]
        assert str(tmp_path) not in logs[0]
        assert '内部完整路径' not in logs[0]
        assert 'errno' not in logs[0].lower()


class TestProbeWritableDir:
    def test_probe_writable_dir_success_and_failure(self, tmp_path):
        import utils.cleanup_utils as cu
        ok, err = cu.probe_writable_dir(str(tmp_path))
        assert ok is True and err is None
        blocker = tmp_path / 'not-a-dir'
        blocker.write_text('x', encoding='utf-8')
        ok, err = cu.probe_writable_dir(str(blocker))
        assert ok is False and err is not None
        assert cu._ensure_writable_dir(str(tmp_path)) is True
        assert cu._ensure_writable_dir(str(blocker)) is False


class TestNewLocaleKeys:
    def test_new_user_facing_keys_exist_in_all_locales(self):
        import json
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        keys = ['无法创建写入前备份：', '没有写入权限', '磁盘空间不足',
                '存储设备或网络盘不可用', '备份目录或临时目录不可用',
                '源文件不存在或无法读取', '、',
                '，已中止处理。请检查系统权限设置或磁盘空间。']
        for lang in ('zh', 'en', 'fr', 'ru', 'es', 'ar'):
            data = json.load(open(
                os.path.join(root, 'locales', lang + '.json'),
                encoding='utf-8'))
            for k in keys:
                assert k in data and data[k], (lang, k)
            assert '无法创建原文件备份，已中止写入: ' not in data
