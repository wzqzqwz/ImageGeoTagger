"""2026-12-26 第二十四轮：写前备份与恢复保留副本绝不写入原照片所在目录

用户明确要求：备份文件应写入到程序所在的目录，不要写入到原照片所在目录。
覆盖：
- _make_backup：候选仅包含程序/数据目录备份缓存与系统临时目录，不含源文件同目录
- preflight_backup_writability：不再探测源文件目录可写性作为兜底
- 恢复失败保留副本（.igt_backup_）：写入备份缓存目录而非原照片旁边，并可随延迟恢复清理
"""

import os
from pathlib import Path

import pytest


class TestMakeBackupNeverInSourceDir:
    def test_default_backup_lands_in_cache_dir(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        cache = tmp_path / 'cache'
        cache.mkdir()
        src_dir = tmp_path / 'photos'
        src_dir.mkdir()
        src = src_dir / 'DSC_0001.NEF'
        src.write_bytes(b'RAW-CONTENT')
        monkeypatch.setattr(eu, '_backup_cache_dir', lambda: str(cache))
        monkeypatch.setattr(eu.cleanup_utils, 'record_backup', lambda *a, **k: None)
        bak = eu._make_backup(str(src))
        try:
            assert os.path.dirname(os.path.abspath(bak)) == str(cache)
            assert list(src_dir.iterdir()) == [src]
        finally:
            eu._safe_remove(bak)

    def test_never_falls_back_to_source_dir_when_cache_and_temp_fail(
            self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        src_dir = tmp_path / 'photos'
        src_dir.mkdir()
        src = src_dir / 'DSC_0002.NEF'
        src.write_bytes(b'RAW-CONTENT')
        cache = tmp_path / 'cache'
        cache.mkdir()
        sys_tmp = tmp_path / 'sys_tmp'
        sys_tmp.mkdir()
        monkeypatch.setattr(eu, '_backup_cache_dir', lambda: str(cache))
        monkeypatch.setattr(eu.tempfile, 'gettempdir', lambda: str(sys_tmp))
        monkeypatch.setattr(eu, 'log_warning', lambda *a, **k: None)
        tried_dirs = []
        real_mkstemp = eu.tempfile.mkstemp

        def fake_mkstemp(*a, **k):
            d = k.get('dir')
            tried_dirs.append(d)
            # 缓存目录直接失败；None（系统临时目录）重定向到测试用 sys_tmp 以便观测
            if d == str(cache):
                raise PermissionError(13, 'Operation not permitted')
            if d is None:
                k['dir'] = str(sys_tmp)
            return real_mkstemp(*a, **k)

        monkeypatch.setattr(eu.tempfile, 'mkstemp', fake_mkstemp)
        # 缓存失败、系统临时目录可用：应使用系统临时目录，绝不回退源目录
        bak = eu._make_backup(str(src))
        try:
            assert os.path.dirname(os.path.abspath(bak)) == str(sys_tmp)
            assert str(src_dir) not in tried_dirs
            assert list(src_dir.iterdir()) == [src]
        finally:
            eu._safe_remove(bak)

    def test_all_fallbacks_unwritable_raises_without_touching_source_dir(
            self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        src_dir = tmp_path / 'photos'
        src_dir.mkdir()
        src = src_dir / 'DSC_0003.NEF'
        src.write_bytes(b'RAW-CONTENT')
        cache = tmp_path / 'cache'
        cache.mkdir()
        monkeypatch.setattr(eu, '_backup_cache_dir', lambda: str(cache))
        monkeypatch.setattr(eu, 'log_warning', lambda *a, **k: None)
        tried_dirs = []

        def fail_mkstemp(*a, **k):
            tried_dirs.append(k.get('dir'))
            raise PermissionError(13, 'Operation not permitted')

        monkeypatch.setattr(eu.tempfile, 'mkstemp', fail_mkstemp)
        with pytest.raises(eu.BackupError):
            eu._make_backup(str(src))
        assert str(src_dir) not in tried_dirs
        assert list(src_dir.iterdir()) == [src]


class TestPreflightNeverProbesSourceDir:
    def test_source_dir_writable_does_not_rescue_preflight(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        cache = tmp_path / 'cache'
        sys_tmp = tmp_path / 'sys_tmp'
        src = tmp_path / 'photos' / 'a.NEF'
        monkeypatch.setattr(eu.cleanup_utils, 'backup_cache_probe_dirs',
                            lambda: [str(cache)])
        monkeypatch.setattr(eu.tempfile, 'gettempdir', lambda: str(sys_tmp))
        monkeypatch.setattr(eu, 'log_warning', lambda *a, **k: None)
        probed = []

        def probe(d):
            probed.append(d)
            if d in (str(cache), str(sys_tmp)):
                return False, PermissionError(13, 'Operation not permitted')
            return True, None

        monkeypatch.setattr(eu.cleanup_utils, 'probe_writable_dir', probe)
        ok, msg = eu.preflight_backup_writability([str(src)])
        assert ok is False
        assert msg.startswith('无法创建写入前备份：')
        assert probed == [str(cache), str(sys_tmp)]
        assert str(src.parent) not in probed


class TestKeepCopyInBackupDir:
    def test_keep_copy_written_to_cache_dir_and_cleaned_after_retry(
            self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        cache = tmp_path / 'cache'
        cache.mkdir()
        src_dir = tmp_path / 'photos'
        src_dir.mkdir()
        f = src_dir / 'a.NEF'
        original = b'ORIGINAL-RAW-CONTENT-1234567890'
        f.write_bytes(original)
        monkeypatch.setenv('IMAGE_TAGGER_BACKUP_DIR', str(cache))
        monkeypatch.setattr(eu.cleanup_utils, 'record_backup', lambda *a, **k: None)
        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, 'log_warning', lambda *a, **k: None)

        def fake_execute(tool, args, fp, overwrite_in_place=False):
            with open(fp, 'wb') as fh:
                fh.write(b'broken')
            raise RuntimeError('exiftool failed midway')

        monkeypatch.setattr(eu, '_execute_exiftool', fake_execute)
        real_restore = eu._restore_from_backup
        state = {'fail': True}

        def maybe_restore(*args, **kwargs):
            if state['fail']:
                raise OSError(5, 'I/O error while restoring')
            return real_restore(*args, **kwargs)

        monkeypatch.setattr(eu, '_restore_from_backup', maybe_restore)

        with pytest.raises(eu.RestorePendingError) as ei:
            eu._run_exiftool(['-GPSLatitude=1'], str(f), strict=True)
        e = ei.value
        try:
            assert e.keep_copy_ok is True
            assert e.keep_path and os.path.exists(e.keep_path)
            assert os.path.dirname(os.path.abspath(e.keep_path)) == str(cache)
            assert os.path.dirname(os.path.abspath(e.backup_path)) == str(cache)
            assert os.path.basename(e.keep_path).startswith('a.NEF.igt_backup_')
            assert Path(e.keep_path).read_bytes() == original
            # 原照片目录里绝不残留任何备份/保留副本
            assert list(src_dir.iterdir()) == [f]

            state['fail'] = False
            restored, remaining = eu.retry_pending_restores(lambda *a, **k: None)
            assert (restored, remaining) == (1, 0)
            assert f.read_bytes() == original
            assert not os.path.exists(e.keep_path)
            assert not os.path.exists(e.backup_path)
        finally:
            # 清理本测试登记的待恢复记录与保护，避免污染同进程其它测试
            with eu._PENDING_RESTORE_LOCK:
                eu._PENDING_RESTORES.clear()
            eu.cleanup_utils._protected_backup_paths.clear()

    def test_keep_copy_primary_cache_unwritable_falls_back_to_backup_dir_not_source(
            self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        cache = tmp_path / 'cache'
        cache.mkdir()
        src_dir = tmp_path / 'photos'
        src_dir.mkdir()
        f = src_dir / 'b.NEF'
        original = b'ORIGINAL-B'
        f.write_bytes(original)
        bak_dir = tmp_path / 'alt_bak'
        bak_dir.mkdir()
        monkeypatch.setenv('IMAGE_TAGGER_BACKUP_DIR', str(cache))
        monkeypatch.setattr(eu, '_make_backup',
                            lambda p: str(bak_dir / 'manual_bak.NEF'))
        (bak_dir / 'manual_bak.NEF').write_bytes(original)
        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, 'log_warning', lambda *a, **k: None)

        def fake_execute(tool, args, fp, overwrite_in_place=False):
            with open(fp, 'wb') as fh:
                fh.write(b'broken')
            raise RuntimeError('exiftool failed midway')

        monkeypatch.setattr(eu, '_execute_exiftool', fake_execute)
        monkeypatch.setattr(
            eu, '_restore_from_backup',
            lambda *a, **k: (_ for _ in ()).throw(OSError(5, 'restore blocked')))

        real_copyfile = eu.shutil.copyfile

        def guarded_copyfile(src, dst, *a, **k):
            if '.igt_backup_' in os.fspath(dst) and os.path.dirname(os.fspath(dst)) == str(cache):
                raise PermissionError(13, 'cache dir keep copy denied')
            return real_copyfile(src, dst, *a, **k)

        monkeypatch.setattr(eu.shutil, 'copyfile', guarded_copyfile)
        with pytest.raises(eu.RestorePendingError) as ei:
            eu._run_exiftool(['-GPSLatitude=1'], str(f), strict=True)
        e = ei.value
        try:
            assert e.keep_copy_ok is True
            assert os.path.dirname(os.path.abspath(e.keep_path)) == str(bak_dir)
            assert list(src_dir.iterdir()) == [f]
        finally:
            with eu._PENDING_RESTORE_LOCK:
                eu._PENDING_RESTORES.clear()
            eu.cleanup_utils._protected_backup_paths.clear()
