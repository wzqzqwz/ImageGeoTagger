"""第十七轮后续修复回归测试：恢复失败时保留原始备份并批处理后延迟重试恢复

覆盖：
  1. 原文件恢复失败且保留副本复制也失败：原始备份保留并受保护，异常文案精简；
  2. 保留副本成功时同样登记延迟恢复；
  3. 批处理后重试恢复成功（恢复内容+时间戳、清理备份）；重试仍失败时继续保留；
  4. 视频/音频多方法写入遇恢复失败立即停止后续方法，共享备份不被 finally 删除；
  5. 受保护备份不被 _safe_remove / cleanup_folder / purge_backup_cache 删除；
  6. geo_processor 批量处理：待恢复文件本批不再重复写入，其它文件处理完后统一重试。
"""
import json
import os
import shutil
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest


def _fake_exec_corrupt(file_path):
    """模拟 ExifTool 写到一半失败：把原文件截断成 broken 后抛异常。"""
    with open(file_path, 'wb') as fh:
        fh.write(b'broken')
    raise RuntimeError('exiftool failed midway')


def _patch_restore_failure(eu, monkeypatch):
    """让 _restore_from_backup 先失败，可切换为真实实现以验证延迟恢复。"""
    real_restore = eu._restore_from_backup
    state = {'fail': True, 'calls': 0}

    def maybe_restore(*args, **kwargs):
        state['calls'] += 1
        if state['fail']:
            raise OSError(5, 'Input/output error while restoring')
        return real_restore(*args, **kwargs)

    monkeypatch.setattr(eu, '_restore_from_backup', maybe_restore)
    return state


def _patch_keep_copy_failure(eu, monkeypatch):
    """只让 .igt_backup_* 保留副本复制失败，其它复制（备份创建）保持正常。"""
    real_copyfile = shutil.copyfile

    def guarded_copyfile(src, dst, *a, **k):
        if '.igt_backup_' in os.fspath(dst):
            raise PermissionError(13, 'Permission denied')
        return real_copyfile(src, dst, *a, **k)

    monkeypatch.setattr(eu.shutil, 'copyfile', guarded_copyfile)


def _setup_failing_write(tmp_path, monkeypatch, *, fail_keep_copy):
    import utils.exif_utils as eu
    cache = tmp_path / 'cache'
    cache.mkdir()
    monkeypatch.setenv('IMAGE_TAGGER_BACKUP_DIR', str(cache))
    f = tmp_path / 'a.NEF'
    original = b'ORIGINAL-RAW-CONTENT-1234567890'
    f.write_bytes(original)
    old_time = time.time() - 86400
    os.utime(f, (old_time, old_time))
    monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
    monkeypatch.setattr(
        eu, '_execute_exiftool',
        lambda tool, args, fp, overwrite_in_place=False: _fake_exec_corrupt(fp))
    restore_state = _patch_restore_failure(eu, monkeypatch)
    if fail_keep_copy:
        _patch_keep_copy_failure(eu, monkeypatch)
    return eu, f, original, old_time, restore_state


class TestRestoreFailurePreservesOriginalBackup:
    def test_keep_copy_failure_preserves_original_backup_and_retries(
            self, tmp_path, monkeypatch):
        eu, f, original, old_time, state = _setup_failing_write(
            tmp_path, monkeypatch, fail_keep_copy=True)
        with pytest.raises(eu.RestorePendingError) as ei:
            eu._run_exiftool(['-GPSLatitude=1'], str(f), strict=True)
        e = ei.value
        assert str(e) == ('无法恢复原文件，已保留备份，将在其它文件处理完成后'
                          '自动重试恢复')
        assert str(tmp_path) not in str(e)
        assert '.igt_bak_' not in str(e) and 'Errno' not in str(e)
        assert e.keep_copy_ok is False and e.keep_path == ''
        assert e.backup_path and os.path.exists(e.backup_path)
        assert Path(e.backup_path).read_bytes() == original
        # 保留副本复制失败：不应抛出复制异常盖住恢复失败，也不应残留副本
        assert not list(tmp_path.glob('a.NEF.igt_backup_*'))
        assert eu.has_pending_restore(str(f))
        assert eu.pending_restore_count() == 1
        assert eu.cleanup_utils.is_protected_backup_path(e.backup_path)
        # 受保护：直接删除调用不生效
        eu._safe_remove(e.backup_path)
        assert os.path.exists(e.backup_path)
        assert f.read_bytes() == b'broken'
        # 其它文件处理完后重试恢复成功：内容与时间戳还原，备份清理
        state['fail'] = False
        logs = []
        restored, remaining = eu.retry_pending_restores(logs.append)
        assert (restored, remaining) == (1, 0)
        assert f.read_bytes() == original
        assert abs(f.stat().st_mtime - old_time) < 2
        assert not os.path.exists(e.backup_path)
        assert not list(tmp_path.glob('.igt_backup_*'))
        assert eu.pending_restore_count() == 0
        assert not eu.cleanup_utils.is_protected_backup_path(e.backup_path)
        assert logs == ['已从备份恢复原文件: a.NEF']

    def test_keep_copy_success_still_registers_retry_and_cleans_both(
            self, tmp_path, monkeypatch):
        eu, f, original, _old, state = _setup_failing_write(
            tmp_path, monkeypatch, fail_keep_copy=False)
        warnings = []
        monkeypatch.setattr(eu, 'log_warning', warnings.append)
        with pytest.raises(eu.RestorePendingError) as ei:
            eu._run_exiftool(['-GPSLatitude=1'], str(f), strict=True)
        e = ei.value
        assert e.keep_copy_ok is True
        assert e.keep_path and os.path.exists(e.keep_path)
        assert Path(e.keep_path).read_bytes() == original
        assert os.path.exists(e.backup_path)
        assert eu.has_pending_restore(str(f))
        # 异常文案不含路径，完整路径只写日志
        assert str(tmp_path) not in str(e) and e.keep_path not in str(e)
        assert any('写入失败且原文件恢复失败' in w and '原始备份' in w
                   for w in warnings)
        state['fail'] = False
        logs = []
        restored, remaining = eu.retry_pending_restores(logs.append)
        assert (restored, remaining) == (1, 0)
        assert f.read_bytes() == original
        assert not os.path.exists(e.backup_path)
        assert not os.path.exists(e.keep_path)  # 已自动恢复，清理重复副本
        assert logs == ['已从备份恢复原文件: a.NEF']

    def test_retry_still_failing_keeps_backup_for_next_batch(
            self, tmp_path, monkeypatch):
        eu, f, original, _old, state = _setup_failing_write(
            tmp_path, monkeypatch, fail_keep_copy=True)
        with pytest.raises(eu.RestorePendingError) as ei:
            eu._run_exiftool(['-GPSLatitude=1'], str(f), strict=True)
        e = ei.value
        logs = []
        restored, remaining = eu.retry_pending_restores(logs.append)
        assert (restored, remaining) == (0, 1)
        assert os.path.exists(e.backup_path)
        assert Path(e.backup_path).read_bytes() == original
        assert eu.has_pending_restore(str(f))
        assert eu.cleanup_utils.is_protected_backup_path(e.backup_path)
        assert logs == ['自动重试恢复原文件仍失败，已保留备份: a.NEF']
        assert str(tmp_path) not in logs[0]
        assert f.read_bytes() == b'broken'
        # 下一批：恢复条件恢复后可再次成功
        state['fail'] = False
        logs2 = []
        restored2, remaining2 = eu.retry_pending_restores(logs2.append)
        assert (restored2, remaining2) == (1, 0)
        assert f.read_bytes() == original
        assert not os.path.exists(e.backup_path)

    def test_missing_backup_keeps_pending_with_accurate_message(
            self, tmp_path, monkeypatch):
        # R23-4 更新：备份暂缺（如外置盘未挂载）时不再丢弃待恢复记录、不再静默，
        # 而是保留记录与保护，并发出不误报「已保留备份」的可读提示。
        import utils.exif_utils as eu
        f = tmp_path / 'b.NEF'
        f.write_bytes(b'broken')
        fake_backup = tmp_path / 'gone.igt_bak_x.NEF'
        eu._register_pending_restore(str(f), str(fake_backup),
                                     orig_times=None, orig_size=10)
        logs = []
        restored, remaining = eu.retry_pending_restores(logs.append)
        assert (restored, remaining) == (0, 1)
        assert eu.pending_restore_count() == 1
        assert len(logs) == 1 and 'b.NEF' in logs[0]
        assert '暂未找到完整恢复备份' in logs[0]
        assert '已保留备份' not in logs[0]
        assert str(tmp_path) not in logs[0]
        assert eu.cleanup_utils.is_protected_backup_path(str(fake_backup))


class TestMultiMethodStopsOnRestorePending:
    @pytest.mark.parametrize('kind', ['video_gps', 'audio_gps',
                                      'video_date', 'audio_date'])
    def test_multi_method_does_not_continue_after_restore_failure(
            self, tmp_path, monkeypatch, kind):
        import utils.exif_utils as eu
        cache = tmp_path / 'cache'
        cache.mkdir()
        monkeypatch.setenv('IMAGE_TAGGER_BACKUP_DIR', str(cache))
        suffix = '.m4a' if kind.startswith('audio') else '.mp4'
        f = tmp_path / ('a' + suffix)
        original = b'ORIGINAL-MEDIA-DATA-1234567890'
        f.write_bytes(original)
        calls = []

        def fake_exec(tool, args, file_path, overwrite_in_place=False):
            calls.append(1)
            with open(file_path, 'wb') as fh:
                fh.write(b'broken')
            raise RuntimeError('write failed method')

        monkeypatch.setattr(eu, 'get_exiftool_cached',
                            lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_execute_exiftool', fake_exec)
        monkeypatch.setattr(eu, '_collect_xmp_date_sync_args',
                            lambda *a, **k: [])
        state = _patch_restore_failure(eu, monkeypatch)
        _patch_keep_copy_failure(eu, monkeypatch)

        with pytest.raises(eu.RestorePendingError) as ei:
            if kind == 'video_gps':
                eu.update_video_gps(str(f), {'latitude': 39.9,
                                             'longitude': 116.4})
            elif kind == 'audio_gps':
                eu.update_audio_gps(str(f), {'latitude': 39.9,
                                             'longitude': 116.4})
            elif kind == 'video_date':
                eu.update_video_date(str(f), datetime(2024, 1, 2, 3, 4, 5))
            else:
                eu.update_audio_date(str(f), datetime(2024, 1, 2, 3, 4, 5))
        e = ei.value
        # 恢复失败（RestorePendingError）立即停止尝试其它写入方法
        assert len(calls) == 1
        assert str(e) == ('无法恢复原文件，已保留备份，将在其它文件处理完成后'
                          '自动重试恢复')
        assert str(tmp_path) not in str(e)
        # 共享 external backup 在外层 finally 中未被删除（受保护）
        assert e.backup_path and os.path.exists(e.backup_path)
        assert Path(e.backup_path).read_bytes() == original
        assert eu.cleanup_utils.is_protected_backup_path(e.backup_path)
        assert eu.has_pending_restore(str(f))
        assert not list(tmp_path.glob('*.igt_backup_*'))
        # 批处理后重试恢复
        state['fail'] = False
        logs = []
        restored, remaining = eu.retry_pending_restores(logs.append)
        assert (restored, remaining) == (1, 0)
        assert f.read_bytes() == original
        assert not os.path.exists(e.backup_path)
        assert not list(tmp_path.glob('*.igt_backup_*'))
        assert logs == ['已从备份恢复原文件: ' + f.name]


class TestProtectedBackupNotCleaned:
    def test_safe_remove_skips_protected_backup(self, tmp_path):
        import utils.exif_utils as eu
        import utils.cleanup_utils as cu
        backup = tmp_path / '.igt_bak_keep.NEF'
        backup.write_bytes(b'original')
        cu.protect_backup_path(str(backup))
        eu._safe_remove(str(backup))
        assert backup.exists()
        cu.unprotect_backup_path(str(backup))
        eu._safe_remove(str(backup))
        assert not backup.exists()

    def test_cleanup_folder_and_purge_keep_protected_backups(
            self, tmp_path, monkeypatch):
        import utils.cleanup_utils as cu
        folder = tmp_path / 'photos'
        folder.mkdir()
        backup = folder / '.igt_bak_20200101-old_NEF_abcd.NEF'
        backup.write_bytes(b'original')
        old = time.time() - cu.DEFAULT_BACKUP_GRACE_SECONDS * 3
        os.utime(backup, (old, old))
        cu.protect_backup_path(str(backup))
        stats = cu.cleanup_folder(str(folder))
        assert backup.exists()
        assert str(backup) in stats['protected']
        assert stats['removed'] == []

        cache = tmp_path / 'cache'
        cache.mkdir()
        monkeypatch.setenv('IMAGE_TAGGER_BACKUP_DIR', str(cache))
        cached = cache / '.igt_bak_20200101-old_NEF_cdef.NEF'
        cached.write_bytes(b'original')
        os.utime(cached, (old, old))
        cu.protect_backup_path(str(cached))
        removed, _freed = cu.purge_backup_cache()
        assert removed == 0 and cached.exists()
        # 解除保护后可正常清理
        cu.unprotect_backup_path(str(backup))
        cu.unprotect_backup_path(str(cached))
        stats2 = cu.cleanup_folder(str(folder))
        assert not backup.exists() and stats2['removed']
        removed2, _ = cu.purge_backup_cache()
        assert removed2 == 1 and not cached.exists()


class TestGeoProcessorDeferredRestore:
    def test_geo_batch_skips_pending_then_retries_after_all_files(
            self, tmp_path, monkeypatch):
        import services.geo_processor as gp
        import utils.exif_utils as eu
        monkeypatch.setattr(gp, 'preflight_backup_writability',
                            lambda paths: (True, ''))
        f1 = tmp_path / '1.NEF'
        f2 = tmp_path / '2.NEF'
        original = b'ORIGINAL-NEF-1'
        f1.write_bytes(original)
        f2.write_bytes(b'x')
        backup = tmp_path / '.igt_bak_keep_1.NEF'

        events = []
        write_counts = {'1.NEF': 0, '2.NEF': 0}
        msg = '无法恢复原文件，已保留备份，将在其它文件处理完成后自动重试恢复'

        def fake_update(path, loc):
            name = os.path.basename(path)
            events.append(('write', name))
            write_counts[name] += 1
            if name == '1.NEF':
                # 模拟写入失败且恢复失败：原文件被截断、清理保留备份并登记待恢复
                backup.write_bytes(original)
                f1.write_bytes(b'broken')
                eu._register_pending_restore(
                    str(f1), str(backup), orig_times=None,
                    orig_size=len(original))
                raise eu.RestorePendingError(
                    msg, file_path=path, backup_path=str(backup))
            # 文件 2 正常写入成功（无需真实改文件）

        monkeypatch.setattr(gp, '_update_file_location', fake_update)
        real_retry = eu.retry_pending_restores

        def wrapped_retry(log_callback=None):
            events.append(('retry', None))
            return real_retry(log_callback=log_callback)

        monkeypatch.setattr(gp, 'retry_pending_restores', wrapped_retry)

        ref = SimpleNamespace(dt=datetime(2020, 1, 1, 0, 0),
                              latitude=1.0, longitude=2.0, altitude=None)
        img1 = SimpleNamespace(dt=datetime(2020, 1, 1, 0, 5), path=str(f1),
                               filename='1.NEF', _write_retries=0)
        img2 = SimpleNamespace(dt=datetime(2020, 1, 1, 0, 6), path=str(f2),
                               filename='2.NEF', _write_retries=0)
        logs = []
        updated, _, _ = gp.process_location_info(
            [ref], [img1, img2], [], threshold_minutes=60,
            max_iterations=3, log_callback=logs.append,
            lock=threading.Lock())
        # 文件 2 成功移出 b_list；文件 1 保持无位置信息
        assert updated == 1
        # 文件 1 只尝试写入一次：待恢复期间下一轮不会再重复写入
        assert write_counts['1.NEF'] == 1
        assert write_counts['2.NEF'] == 1
        # 重试恢复发生在其它所有文件写入完成之后（最后一个事件）
        assert events[-1] == ('retry', None)
        assert sorted(e[1] for e in events[:-1]) == ['1.NEF', '2.NEF']
        # 原文件已从保留备份恢复，备份与队列清理
        assert f1.read_bytes() == original
        assert not backup.exists()
        assert eu.pending_restore_count() == 0
        # 结果窗口文案精简：失败行无 (1/3)、不含路径，随后给出恢复成功行
        fail_lines = [line for line in logs if line.startswith('写入失败')]
        assert fail_lines == ['写入失败: 1.NEF - ' + msg]
        assert '已从备份恢复原文件: 1.NEF' in logs
        success = [line for line in logs if line.startswith('已更新: ')]
        assert len(success) == 1 and '2.NEF' in success[0]
        for line in logs:
            assert str(tmp_path) not in line
            assert '.igt_bak_' not in line


class TestRound18LocaleKeys:
    def test_new_keys_present_old_key_removed(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        keys = [
            '无法恢复原文件，已保留备份，将在其它文件处理完成后自动重试恢复',
            '已从备份恢复原文件: ',
            '自动重试恢复原文件仍失败，已保留备份: ',
        ]
        old = '写入失败且原文件恢复失败，已保留备份: '
        for lang in ('zh', 'en', 'fr', 'ru', 'es', 'ar'):
            data = json.load(open(
                os.path.join(root, 'locales', lang + '.json'),
                encoding='utf-8'))
            assert len(data) == 575, (lang, len(data))
            for k in keys:
                assert k in data and data[k], (lang, k)
            assert old not in data
