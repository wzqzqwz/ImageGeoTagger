"""残留临时/备份文件自动回收测试"""

import os
import time

import pytest

from utils import cleanup_utils as cu


def _age(path, seconds):
    t = time.time() - seconds
    os.utime(path, (t, t))


OLD = cu.FRESH_FILE_GRACE_SECONDS + 60


class TestCleanupFolder:
    def test_removes_tmp_when_original_exists(self, tmp_path):
        ori = tmp_path / 'a.NEF'
        ori.write_bytes(b'orig')
        tmp = tmp_path / 'a.NEF_exiftool_tmp'
        tmp.write_bytes(b'partial')
        _age(tmp, OLD)
        stats = cu.cleanup_folder(str(tmp_path))
        assert not tmp.exists()
        assert ori.exists()  # 原文件绝不动
        assert [c for c, _, _ in stats['removed']] == ['exiftool_tmp']
        assert stats['freed_bytes'] == len(b'partial')

    def test_removes_tmp_whose_base_is_backup(self, tmp_path):
        """旧版在备份上跑 ExifTool 留下的 .igt_bak_*_exiftool_tmp 也应清掉"""
        tmp = tmp_path / '.igt_bak_abc12345.NEF_exiftool_tmp'
        tmp.write_bytes(b'x' * 10)
        _age(tmp, OLD)
        stats = cu.cleanup_folder(str(tmp_path))
        assert not tmp.exists()
        assert len(stats['removed']) == 1

    def test_keeps_orphan_tmp_without_original_or_backup(self, tmp_path):
        """原文件已不存在且不是备份：tmp 可能是唯一内容副本，保守保留"""
        tmp = tmp_path / 'lost.NEF_exiftool_tmp'
        tmp.write_bytes(b'maybe-only-copy')
        _age(tmp, OLD)
        stats = cu.cleanup_folder(str(tmp_path))
        assert tmp.exists()
        assert stats['kept_orphan_tmp'] == [str(tmp)]

    def test_fresh_tmp_and_zero_bak_kept(self, tmp_path):
        """新鲜文件（可能是另一实例/外部工具正在写）不自动清"""
        ori = tmp_path / 'fresh.NEF'
        ori.write_bytes(b'orig')
        tmp = tmp_path / 'fresh.NEF_exiftool_tmp'
        tmp.write_bytes(b'p')
        zero = tmp_path / '.igt_bak_fresh001.NEF'
        zero.write_bytes(b'')
        stats = cu.cleanup_folder(str(tmp_path))
        assert tmp.exists()
        assert zero.exists()
        assert not stats['removed']

    def test_stale_tmp_grace(self, tmp_path):
        fresh = tmp_path / '.igt_stale_tmp_fresh'
        fresh.write_bytes(b'x')
        old = tmp_path / '.igt_stale_tmp_old'
        old.write_bytes(b'y')
        _age(old, cu.STALE_TMP_GRACE_SECONDS + 60)
        cu.cleanup_folder(str(tmp_path))
        assert fresh.exists()
        assert not old.exists()

    def test_backup_zero_bytes_removed_after_grace(self, tmp_path):
        zero = tmp_path / '.igt_bak_abcd1234.NEF'
        zero.write_bytes(b'')
        _age(zero, OLD)
        stats = cu.cleanup_folder(str(tmp_path))
        assert not zero.exists()
        assert len(stats['removed']) == 1

    def test_backup_grace_and_old_removed(self, tmp_path):
        recent = tmp_path / '.igt_bak_recent01.NEF'
        recent.write_bytes(b'data')
        old = tmp_path / '.igt_bak_oldbak01.NEF'
        old.write_bytes(b'data')
        _age(old, cu.DEFAULT_BACKUP_GRACE_SECONDS + 3600)
        stats = cu.cleanup_folder(str(tmp_path))
        assert recent.exists()  # 宽限期内保留（崩溃恢复窗口）
        assert not old.exists()
        assert stats['kept_recent'] == [str(recent)]
        assert len(stats['removed']) == 1

    def test_recovery_backup_never_auto_deleted(self, tmp_path):
        keep = tmp_path / 'x.NEF.igt_backup_20260101-000000001'
        keep.write_bytes(b'precious')
        # 即使时间很老也不自动删
        _age(keep, cu.DEFAULT_BACKUP_GRACE_SECONDS * 10)
        stats = cu.cleanup_folder(str(tmp_path))
        assert keep.exists()
        assert stats['protected'] == [str(keep)]
        assert not stats['removed']

    def test_user_files_untouched(self, tmp_path):
        photo = tmp_path / 'DSC_0001.NEF'
        photo.write_bytes(b'nef')
        txt = tmp_path / 'notes.txt'
        txt.write_text('hi', encoding='utf-8')
        cu.cleanup_folder(str(tmp_path))
        assert photo.read_bytes() == b'nef'
        assert txt.exists()

    def test_active_write_skipped(self, tmp_path):
        ori = tmp_path / 'b.NEF'
        ori.write_bytes(b'orig')
        tmp = tmp_path / 'b.NEF_exiftool_tmp'
        tmp.write_bytes(b'partial')
        _age(tmp, OLD)
        stats = cu.cleanup_folder(
            str(tmp_path), active_check=lambda p: os.path.abspath(p) == os.path.abspath(str(ori)))
        assert tmp.exists()
        assert stats['skipped_active'] == [str(tmp)]

    def test_active_write_registry_blocks_cleanup(self, tmp_path):
        """与写入共用同一把锁的活跃集合：正在写入的文件绝不被清掉"""
        import utils.exif_utils as eu
        ori = tmp_path / 'live.NEF'
        ori.write_bytes(b'orig')
        tmp = tmp_path / 'live.NEF_exiftool_tmp'
        tmp.write_bytes(b'partial')
        _age(tmp, OLD)
        key = os.path.abspath(str(ori))
        with eu._ACTIVE_WRITES_LOCK:
            eu._ACTIVE_WRITES.add(key)
        try:
            stats = cu.cleanup_folder(str(tmp_path))
        finally:
            with eu._ACTIVE_WRITES_LOCK:
                eu._ACTIVE_WRITES.discard(key)
        assert tmp.exists()
        assert stats['skipped_active'] == [str(tmp)]

    def test_dry_run_does_not_delete(self, tmp_path):
        ori = tmp_path / 'c.NEF'
        ori.write_bytes(b'orig')
        tmp = tmp_path / 'c.NEF_exiftool_tmp'
        tmp.write_bytes(b'partial')
        _age(tmp, OLD)
        stats = cu.cleanup_folder(str(tmp_path), dry_run=True)
        assert tmp.exists()
        assert len(stats['removed']) == 1

    def test_truncate_release_on_blocked_remove(self, tmp_path, monkeypatch):
        ori = tmp_path / 'd.NEF'
        ori.write_bytes(b'orig')
        tmp = tmp_path / 'd.NEF_exiftool_tmp'
        tmp.write_bytes(b'x' * 100)
        _age(tmp, OLD)
        warnings = []
        monkeypatch.setattr(cu, 'log_warning', warnings.append)

        def blocked(path):
            raise PermissionError('Operation not permitted')

        monkeypatch.setattr(cu.os, 'remove', blocked)
        stats = cu.cleanup_folder(str(tmp_path))
        assert tmp.exists() and tmp.stat().st_size == 0
        assert stats['failed']
        assert stats['freed_bytes'] == 100
        assert any('删除失败' in w and '已截断' in w for w in warnings)

    @pytest.mark.skipif(os.name == 'nt',
                        reason='Windows 创建符号链接需要开发者模式/管理员')
    def test_symlink_never_truncated(self, tmp_path, monkeypatch):
        """符号链接命中残留名字且删除失败时，不得截断到指向的原片"""
        photo = tmp_path / 'real_photo.NEF'
        photo.write_bytes(b'precious-original-data')
        link = tmp_path / 'x.NEF_exiftool_tmp'
        os.symlink(str(photo), str(link))
        _age(photo, OLD)
        os.utime(link, (time.time() - 3600, time.time() - 3600),
                 follow_symlinks=False)
        monkeypatch.setattr(cu, 'log_warning', lambda *a, **k: None)

        def blocked(path):
            raise PermissionError('Operation not permitted')

        monkeypatch.setattr(cu.os, 'remove', blocked)
        cu.cleanup_folder(str(tmp_path))
        assert photo.read_bytes() == b'precious-original-data'
        assert not cu.truncate_release(str(link))

    def test_schedule_folder_cleanup_runs(self, tmp_path):
        ori = tmp_path / 'e.NEF'
        ori.write_bytes(b'orig')
        tmp = tmp_path / 'e.NEF_exiftool_tmp'
        tmp.write_bytes(b'p')
        _age(tmp, OLD)
        fut = cu.schedule_folder_cleanup(str(tmp_path))
        assert fut is not None
        fut.result(timeout=5)
        assert not tmp.exists()

    def test_remove_if_inactive_error_not_reported_as_active(self, monkeypatch):
        """清理动作抛异常时记日志，不伪装成活跃跳过"""
        import utils.exif_utils as eu
        errors = []
        monkeypatch.setattr(cu, 'log_exc', lambda *a, **k: errors.append(1))

        def boom(base, action):
            raise RuntimeError('unexpected')

        monkeypatch.setattr(eu, 'run_if_inactive', boom)
        ran, active = cu._remove_if_inactive('/tmp/x', lambda: None)
        assert (ran, active) == (False, False)
        assert errors


class TestBackupCache:
    def test_make_backup_uses_cache_not_photo_folder(self, tmp_path):
        import utils.exif_utils as eu
        src = tmp_path / 'photo.NEF'
        src.write_bytes(b'content')
        bak = eu._make_backup(str(src))
        try:
            assert os.path.dirname(os.path.abspath(bak)) == os.path.abspath(cu.backup_cache_dir())
            assert not list(tmp_path.glob('.igt_bak_*'))
            assert open(bak, 'rb').read() == b'content'
        finally:
            os.remove(bak)

    def test_purge_cache_removes_old_and_zero_keeps_recent(self, tmp_path, monkeypatch):
        cache = tmp_path / 'cache'
        cache.mkdir()
        old = cache / '.igt_bak_old01.NEF'
        old.write_bytes(b'old')
        _age(old, cu.DEFAULT_BACKUP_GRACE_SECONDS + 60)
        zero = cache / '.igt_bak_zero1.NEF'
        zero.write_bytes(b'')
        _age(zero, OLD)
        recent = cache / '.igt_bak_new01.NEF'
        recent.write_bytes(b'recent')
        fresh_zero = cache / '.igt_bak_fresh0.NEF'
        fresh_zero.write_bytes(b'')
        keep = cache / 'not_ours.bin'
        keep.write_bytes(b'x')
        monkeypatch.setattr(cu, 'backup_cache_dir', lambda: str(cache))
        removed, freed = cu.purge_backup_cache()
        assert removed == 2 and freed == 3
        assert recent.exists() and keep.exists() and fresh_zero.exists()
        assert not old.exists() and not zero.exists()

    def test_purge_cache_async_runs(self, tmp_path, monkeypatch):
        """启动钩子后台清理并记日志"""
        cache = tmp_path / 'cache2'
        cache.mkdir()
        old = cache / '.igt_bak_oldasync.NEF'
        old.write_bytes(b'old')
        _age(old, cu.DEFAULT_BACKUP_GRACE_SECONDS + 60)
        monkeypatch.setattr(cu, 'backup_cache_dir', lambda: str(cache))
        warnings = []
        monkeypatch.setattr(cu, 'log_warning', warnings.append)
        fut = cu.purge_backup_cache_async()
        assert fut is not None
        fut.result(timeout=5)
        assert not old.exists()
        assert any('已清理陈旧写前备份' in w for w in warnings)


class TestBackupNamingAndLedger:
    def test_backup_name_contains_original_filename_and_ledger(self, tmp_path):
        import utils.exif_utils as eu
        src = tmp_path / 'DSC_1234.NEF'
        src.write_bytes(b'rawdata')
        bak = eu._make_backup(str(src))
        try:
            base = os.path.basename(bak)
            assert base.startswith('.igt_bak_')
            assert 'DSC_1234' in base          # 人工可读：知道对应哪张原片
            assert base.endswith('.NEF')
            assert cu.lookup_backup_source(bak) == os.path.abspath(str(src))
        finally:
            os.remove(bak)

    def test_backup_name_sanitizes_and_truncates(self, tmp_path):
        import utils.exif_utils as eu
        long_name = '照片' * 60 + '.NEF'      # 远超 255 字节的 UTF-8 文件名上限
        root, ext = eu._backup_name_parts(str(tmp_path / long_name))
        assert len(root.encode('utf-8')) <= 100
        assert ext == '.NEF'
        weird = 'a/b:c*d?e"f<g>h|i\x01.NEF'
        root2, _ = eu._backup_name_parts(str(tmp_path / weird))
        assert not any(ch in root2 for ch in '/:*?"<>|')

    def test_lookup_unknown_returns_none(self, tmp_path):
        assert cu.lookup_backup_source(str(tmp_path / '.igt_bak_none.NEF')) is None

    def test_compact_ledger_drops_missing_backups(self, tmp_path, monkeypatch):
        existing = tmp_path / '.igt_bak_keep.NEF'
        existing.write_bytes(b'x')
        cu.record_backup(str(existing), str(tmp_path / 'keep_src.NEF'))
        gone = tmp_path / '.igt_bak_gone.NEF'
        cu.record_backup(str(gone), str(tmp_path / 'gone_src.NEF'))
        cu.compact_backup_ledger(min_bytes=0)
        assert cu.lookup_backup_source(str(existing)) == os.path.abspath(str(tmp_path / 'keep_src.NEF'))
        assert cu.lookup_backup_source(str(gone)) is None

    def test_make_backup_failure_does_not_record_ledger(self, tmp_path, monkeypatch):
        """备份复制失败时不应留下指向无效备份的台账条目"""
        import utils.exif_utils as eu
        src = tmp_path / 'p.NEF'
        src.write_bytes(b'data')
        cache = tmp_path / 'cache'
        cache.mkdir()
        ledger = tmp_path / 'ledger.jsonl'
        monkeypatch.setattr(eu, '_backup_cache_dir', lambda: str(cache))
        monkeypatch.setattr(cu, 'ledger_path', lambda: str(ledger))

        def fail_copy(a, b, *args, **kw):
            raise OSError('disk full')

        monkeypatch.setattr(eu.shutil, 'copyfile', fail_copy)
        from utils.i18n import _
        with pytest.raises(Exception, match=_('无法创建写入前备份：')):
            eu._make_backup(str(src))
        assert not ledger.exists() or ledger.read_text(encoding='utf-8').strip() == ''


class TestImmutableFlag:
    def test_uchg_backup_cleared_and_removed(self, tmp_path):
        """带 macOS uchg 不可变标记的历史备份也能自动清掉"""
        import stat as _stat
        if not hasattr(os, 'chflags') or not hasattr(_stat, 'UF_IMMUTABLE'):
            pytest.skip('chflags not supported')
        bak = tmp_path / '.igt_bak_locked1.NEF'
        bak.write_bytes(b'data')
        _age(bak, cu.DEFAULT_BACKUP_GRACE_SECONDS + 3600)
        os.chflags(str(bak), _stat.UF_IMMUTABLE)
        try:
            stats = cu.cleanup_folder(str(tmp_path))
            assert not bak.exists()
            assert len(stats['removed']) == 1
        finally:
            if os.path.exists(bak):
                try:
                    os.chflags(str(bak), 0)
                except OSError:
                    pass

    def test_clear_immutable_rejects_symlink(self, tmp_path):
        """清除不可变标记绝不能跟随符号链接改动链接目标（原片）"""
        import stat as _stat
        if not hasattr(os, 'chflags') or not hasattr(_stat, 'UF_IMMUTABLE'):
            pytest.skip('chflags not supported')
        target = tmp_path / 'real_photo.NEF'
        target.write_bytes(b'precious')
        os.chflags(str(target), _stat.UF_IMMUTABLE)
        link = tmp_path / 'link.NEF'
        os.symlink(str(target), str(link))
        try:
            assert cu._clear_immutable(str(link)) is False
            assert cu._clear_immutable(str(tmp_path)) is False  # 非普通文件
            assert os.lstat(str(target)).st_flags & _stat.UF_IMMUTABLE
        finally:
            os.chflags(str(target), 0)

    def test_symlink_leftover_keeps_target_immutable_and_intact(self, tmp_path, monkeypatch):
        """命中残留命名的符号链接删除被拒时，不改目标标志也不截断目标"""
        import stat as _stat
        if not hasattr(os, 'chflags') or not hasattr(_stat, 'UF_IMMUTABLE'):
            pytest.skip('chflags not supported')
        target = tmp_path / 'real_photo.NEF'
        target.write_bytes(b'precious')
        os.chflags(str(target), _stat.UF_IMMUTABLE)
        link = tmp_path / '.igt_bak_link1.NEF'
        os.symlink(str(target), str(link))
        try:
            t = time.time() - (cu.DEFAULT_BACKUP_GRACE_SECONDS + 3600)
            os.utime(str(link), (t, t), follow_symlinks=False)
            monkeypatch.setattr(cu, 'log_warning', lambda *a, **k: None)
            real_remove = os.remove
            link_abs = os.path.abspath(str(link))

            def blocked(path):
                if os.path.abspath(str(path)) == link_abs:
                    raise PermissionError('Operation not permitted')
                return real_remove(path)

            monkeypatch.setattr(cu.os, 'remove', blocked)
            stats = cu.cleanup_folder(str(tmp_path))
            assert target.read_bytes() == b'precious'
            assert os.lstat(str(target)).st_flags & _stat.UF_IMMUTABLE
            assert any(p == str(link) for _, p, _ in stats['failed'])
            assert os.path.islink(str(link))
        finally:
            os.chflags(str(target), 0)
