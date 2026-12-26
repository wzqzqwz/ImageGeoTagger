"""2026-12-25 第十五轮：批量写 RAW 失败（备份失败/残留 tmp/超时）修复回归测试

覆盖用户实际运行日志暴露的连锁故障：
  R15-1 _make_backup 失败时保留真实原因（日志 + 异常消息），并去重回退目录
  R15-2 残留 `<file>_exiftool_tmp` 无法清理时，在创建备份之前就明确中止
        （中文提示 + 保留 "Temporary file already exists" 关键词）
  R15-3 常驻池写入超时（看门狗杀进程）不误报为 tmp 冲突：
        不再重试/不再回退独立进程重跑，直接抛出带「写入超时」说明的异常
  R15-4 池执行层故障回退独立进程前先清理崩溃残留的 tmp
  R15-5 网络盘上的大文件（RAW/视频）整文件重写+备份受并发上限约束，
        本地盘大文件与小于阈值的小文件不受限（保持原有并发）
  R15-6 `_validate_exiftool_result` 兜底翻译 "Temporary file already exists"
"""

import os
import threading
import time
from types import SimpleNamespace

import pytest


class TestBackupFailureReason:
    def test_failure_message_and_log_keep_real_cause(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        src = tmp_path / '拍摄 2016-03-04 14-25-34.NEF'
        src.write_bytes(b'raw-data')
        cache = tmp_path / 'cache'
        cache.mkdir()
        monkeypatch.setattr(eu, '_backup_cache_dir', lambda: str(cache))
        warnings = []
        monkeypatch.setattr(eu, 'log_warning', warnings.append)

        def fail_copy(a, b, *args, **kw):
            raise OSError(28, 'No space left on device')

        monkeypatch.setattr(eu.shutil, 'copyfile', fail_copy)

        with pytest.raises(Exception) as ei:
            eu._make_backup(str(src))
        msg = str(ei.value)
        # 用户可见异常只含简短原因，不再拼完整路径/errno/临时文件名
        assert msg == '无法创建写入前备份：磁盘空间不足'
        assert 'No space left on device' not in msg
        assert str(cache) not in msg
        assert '.igt_bak_' not in msg
        # 完整诊断细节写日志：每个候选目录（缓存/系统临时目录，不含源文件目录）逐条记录
        attempt_warnings = [w for w in warnings if '写前备份尝试失败' in w]
        assert len(attempt_warnings) == 2
        assert all('No space left on device' in w for w in attempt_warnings)
        assert str(cache) in attempt_warnings[0]
        assert any('写前备份失败（已尝试全部候选目录）' in w
                   and 'No space left on device' in w for w in warnings)
        assert 'No space left on device' in getattr(ei.value, 'detail', '')

    def test_duplicate_fallback_dir_not_tried_twice(self, tmp_path, monkeypatch):
        """缓存目录不可用时只回退系统临时目录一次，绝不回退源文件同目录"""
        import utils.exif_utils as eu
        src = tmp_path / 'a.NEF'
        src.write_bytes(b'data')
        monkeypatch.setattr(eu, '_backup_cache_dir', lambda: None)
        dirs = []

        def fail_mkstemp(*a, **k):
            dirs.append(k.get('dir'))
            raise OSError(28, 'No space left on device')

        monkeypatch.setattr(eu.tempfile, 'mkstemp', fail_mkstemp)
        monkeypatch.setattr(eu, 'log_warning', lambda *a, **k: None)
        with pytest.raises(Exception, match='无法创建写入前备份'):
            eu._make_backup(str(src))
        assert dirs == [None]


class TestStaleTmpBlocked:
    def test_clear_stale_returns_true_when_removed(self, tmp_path):
        import utils.exif_utils as eu
        stale = tmp_path / 'a.NEF_exiftool_tmp'
        stale.write_bytes(b'x')
        assert eu._clear_stale_exiftool_tmp(str(stale)) is True
        assert not stale.exists()

    def test_clear_stale_returns_false_when_blocked(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        stale = tmp_path / 'a.NEF_exiftool_tmp'
        stale.write_bytes(b'x')
        real_remove = eu.os.remove
        real_replace = eu.os.replace
        monkeypatch.setattr(eu, 'log_warning', lambda *a, **k: None)
        monkeypatch.setattr(
            eu.os, 'remove',
            lambda p: (_ for _ in ()).throw(RuntimeError('blocked'))
            if str(p) == str(stale) else real_remove(p))
        monkeypatch.setattr(
            eu.os, 'replace',
            lambda s, d: (_ for _ in ()).throw(RuntimeError('blocked'))
            if str(s) == str(stale) else real_replace(s, d))
        assert eu._clear_stale_exiftool_tmp(str(stale)) is False
        assert stale.exists()

    def test_unremovable_stale_tmp_aborts_before_backup(self, tmp_path, monkeypatch):
        """清理不掉残留 tmp 时必须在备份前中止：不白复制 30MB 备份，提示可操作"""
        import utils.exif_utils as eu
        f = tmp_path / 'x.NEF'
        f.write_bytes(b'ORIGINAL')
        stale = str(f) + '_exiftool_tmp'
        with open(stale, 'wb') as fh:
            fh.write(b'stale')
        backup_calls = []
        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_make_backup', lambda p: backup_calls.append(p))
        monkeypatch.setattr(eu, 'log_warning', lambda *a, **k: None)
        real_remove = eu.os.remove
        real_replace = eu.os.replace
        monkeypatch.setattr(
            eu.os, 'remove',
            lambda p: (_ for _ in ()).throw(RuntimeError('blocked'))
            if str(p) == stale else real_remove(p))
        monkeypatch.setattr(
            eu.os, 'replace',
            lambda s, d: (_ for _ in ()).throw(RuntimeError('blocked'))
            if str(s) == stale else real_replace(s, d))

        with pytest.raises(Exception) as ei:
            eu._run_exiftool(['-XMP:GPSLatitude=1'], str(f), strict=True)
        msg = str(ei.value)
        assert '无法清理上次残留的临时文件' in msg
        assert 'Temporary file already exists' in msg
        assert stale in msg
        assert backup_calls == []
        assert f.read_bytes() == b'ORIGINAL'

    def test_validate_translates_tmp_error(self, tmp_path):
        import utils.exif_utils as eu
        target = tmp_path / 'a.NEF'
        with pytest.raises(Exception) as ei:
            eu._validate_exiftool_result(
                '', f'Error: Temporary file already exists: {target}_exiftool_tmp\n',
                False, str(target), '/fake/exiftool', [])
        msg = str(ei.value)
        assert '残留的临时文件' in msg
        assert 'Temporary file already exists' in msg
        assert str(target) + '_exiftool_tmp' in msg


class TestPoolTimeout:
    @staticmethod
    def _fake_worker(eu):
        w = eu._StayOpenWorker.__new__(eu._StayOpenWorker)
        w.lock = threading.Lock()
        w.dead = False
        w.proc = SimpleNamespace(poll=lambda: None)
        return w

    def test_worker_does_not_retry_after_timeout(self, monkeypatch):
        import utils.exif_utils as eu
        w = self._fake_worker(eu)
        calls = []

        def fake_cmd(args, enc, timeout):
            calls.append(1)
            raise eu._PoolTimeoutError('ExifTool 写入超时（60 秒）')

        w._run_command = fake_cmd
        with pytest.raises(eu._PoolTimeoutError):
            w.run(['-overwrite_original', '-P', '-XMP:GPSLatitude=1', 'a.NEF'],
                  timeout=60)
        assert len(calls) == 1
        assert w.dead is True

    def test_worker_still_retries_generic_execution_error(self):
        import utils.exif_utils as eu
        w = self._fake_worker(eu)
        calls = []
        w._restart = lambda: None

        def fake_cmd(args, enc, timeout):
            calls.append(1)
            raise eu._PoolExecutionError('process died')

        w._run_command = fake_cmd
        with pytest.raises(eu._PoolExecutionError):
            w.run(['-overwrite_original', '-P', 'a.NEF'], timeout=60)
        assert len(calls) == 2

    def test_pool_timeout_no_independent_fallback(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        f = tmp_path / 't.NEF'
        f.write_bytes(b'data')

        class FakePool:
            def run(self, args, timeout=60):
                raise eu._PoolTimeoutError('timeout')

        monkeypatch.setattr(eu, '_get_pool', lambda p: FakePool())
        fallback = []
        monkeypatch.setattr(eu.subprocess, 'run',
                            lambda *a, **k: fallback.append(1))
        with pytest.raises(Exception) as ei:
            eu._execute_exiftool('/fake/exiftool', ['-XMP:GPSLatitude=1'], str(f))
        msg = str(ei.value)
        assert 'ExifTool 写入超时' in msg
        assert '60' in msg and str(f) in msg
        assert fallback == []

    def test_pool_generic_failure_cleans_tmp_before_fallback(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        f = tmp_path / 'c.NEF'
        f.write_bytes(b'data')
        stale = str(f) + '_exiftool_tmp'
        with open(stale, 'wb') as fh:
            fh.write(b'half-written')

        class FakePool:
            def run(self, args, timeout=60):
                raise eu._PoolExecutionError('crashed')

        monkeypatch.setattr(eu, '_get_pool', lambda p: FakePool())
        seen = []

        def fake_subprocess_run(*a, **k):
            seen.append(os.path.exists(stale))
            return SimpleNamespace(returncode=0, stdout='', stderr='')

        monkeypatch.setattr(eu.subprocess, 'run', fake_subprocess_run)
        out, err = eu._execute_exiftool(
            '/fake/exiftool', ['-XMP:GPSLatitude=1'], str(f))
        assert out == '' and err == ''
        assert seen == [False]  # 回退独立进程前残留 tmp 已让位

    def test_timeout_propagates_and_restores_original(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        f = tmp_path / 'r.NEF'
        f.write_bytes(b'ORIGINAL-CONTENT')
        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))

        def fake_exec(tool_path, args, file_path, overwrite_in_place=False):
            with open(file_path, 'wb') as fh:
                fh.write(b'PARTIAL')
            raise Exception('ExifTool 写入超时（60 秒）: ' + str(f))

        monkeypatch.setattr(eu, '_execute_exiftool', fake_exec)
        with pytest.raises(Exception, match='ExifTool 写入超时'):
            eu._run_exiftool(['-XMP:GPSLatitude=1'], str(f), strict=True)
        assert f.read_bytes() == b'ORIGINAL-CONTENT'


class TestBigWriteConcurrency:
    def test_network_big_files_limited_to_configured_concurrency(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        monkeypatch.setattr(eu, 'BIG_WRITE_THRESHOLD_BYTES', 4)
        monkeypatch.setattr(eu, '_big_write_semaphore',
                            threading.BoundedSemaphore(2))
        monkeypatch.setattr(eu, 'is_network_path', lambda p: True)
        state = {'active': 0, 'max': 0}
        lock = threading.Lock()

        def fake_impl(args, file_path, strict=False, external_backup=None,
                      overwrite_in_place=False):
            with lock:
                state['active'] += 1
                state['max'] = max(state['max'], state['active'])
            time.sleep(0.05)
            with lock:
                state['active'] -= 1
            return '', ''

        monkeypatch.setattr(eu, '_run_exiftool_impl', fake_impl)
        files = []
        for i in range(6):
            p = tmp_path / f'big{i}.NEF'
            p.write_bytes(b'x' * 16)
            files.append(str(p))
        threads = [threading.Thread(target=eu._run_exiftool,
                                    args=(['-XMP:GPSLatitude=1'], p))
                   for p in files]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
            assert not t.is_alive()
        assert state['max'] == 2

    def test_local_big_files_not_limited(self, tmp_path, monkeypatch):
        """本地盘上的大文件不经过网络盘限流信号量（保持原有并发）"""
        import utils.exif_utils as eu
        monkeypatch.setattr(eu, 'BIG_WRITE_THRESHOLD_BYTES', 4)
        monkeypatch.setattr(eu, '_big_write_semaphore',
                            threading.BoundedSemaphore(1))
        monkeypatch.setattr(eu, 'is_network_path', lambda p: False)
        barrier = threading.Barrier(2, timeout=3)
        errors = []

        def fake_impl(args, file_path, strict=False, external_backup=None,
                      overwrite_in_place=False):
            try:
                barrier.wait()
            except threading.BrokenBarrierError as e:  # pragma: no cover
                errors.append(e)
            return '', ''

        monkeypatch.setattr(eu, '_run_exiftool_impl', fake_impl)
        paths = []
        for i in range(2):
            p = tmp_path / f'local_big{i}.NEF'
            p.write_bytes(b'x' * 16)
            paths.append(str(p))
        threads = [threading.Thread(target=eu._run_exiftool,
                                    args=(['-XMP:GPSLatitude=1'], p))
                   for p in paths]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert errors == []
        assert all(not t.is_alive() for t in threads)

    def test_small_files_not_limited(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        monkeypatch.setattr(eu, 'BIG_WRITE_THRESHOLD_BYTES', 1024 * 1024)
        monkeypatch.setattr(eu, '_big_write_semaphore',
                            threading.BoundedSemaphore(1))
        monkeypatch.setattr(eu, 'is_network_path', lambda p: True)
        barrier = threading.Barrier(2, timeout=3)
        errors = []

        def fake_impl(args, file_path, strict=False, external_backup=None,
                      overwrite_in_place=False):
            try:
                barrier.wait()
            except threading.BrokenBarrierError as e:  # pragma: no cover
                errors.append(e)
            return '', ''

        monkeypatch.setattr(eu, '_run_exiftool_impl', fake_impl)
        paths = []
        for i in range(2):
            p = tmp_path / f'small{i}.jpg'
            p.write_bytes(b'x' * 8)
            paths.append(str(p))
        threads = [threading.Thread(target=eu._run_exiftool,
                                    args=(['-XMP:GPSLatitude=1'], p))
                   for p in paths]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert errors == []
        assert all(not t.is_alive() for t in threads)
