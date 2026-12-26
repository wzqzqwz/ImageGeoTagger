"""2026-12-26 第二十六轮问题修复的回归测试

缺陷（现场日志 2026-12-26 16:45:35）：
  写前备份在 SMB 网络卷（/Volumes/wzqzq）照片上失败：
  PermissionError [Errno 1] Operation not permitted，且两个候选目录
  （程序目录/backups 与 /var/folders 临时目录）都报同样错误，被误报为
  “没有写入权限”。实测目录完全可写，真正原因：
    - shutil.copy2 在 macOS 上经 copystat 调用 os.chflags(dst, st.st_flags)
      复制 BSD 文件标志；
    - SMB 卷上的照片带 SF_ARCHIVED（arch，0x10000）标志；
    - macOS 禁止对文件设置 arch 标志，chflags 直接返回 EPERM；
    - copy2 在 copystat 阶段抛 PermissionError，错误路径显示为目标备份文件，
      看起来像备份目录不可写。
  修复：新增 _copy_file（copyfile + 尽力 copymode/utime，不复制 st_flags /
  xattr），替换 exif_utils 全部 7 处 shutil.copy2 调用（写前备份、恢复、
  挽救覆写、保留副本、piexif 临时副本等）。
"""

import os
import shutil
import stat
import time

import pytest


def _deny_chflags(monkeypatch):
    """模拟 macOS 对 chflags(arch) 的拒绝：任何 chflags 都返回 EPERM。"""
    if not hasattr(os, 'chflags'):
        pytest.skip('chflags only available on macOS/BSD')

    def deny(path, flags, *a, **k):
        raise PermissionError(1, 'Operation not permitted', str(path))

    monkeypatch.setattr(os, 'chflags', deny)


class TestCopyFileIgnoresChflags:
    def test_copy2_would_fail_under_chflags_denial(self, tmp_path, monkeypatch):
        """先复现根因：同样的 chflags 拒绝下 shutil.copy2 确实会 PermissionError"""
        _deny_chflags(monkeypatch)
        src = tmp_path / 'src.NEF'
        src.write_bytes(b'raw-data')
        dst = tmp_path / 'dst.NEF'
        with pytest.raises(PermissionError) as ei:
            shutil.copy2(src, dst)
        assert 'Operation not permitted' in str(ei.value)
        assert str(dst) in str(ei.value)  # 错误指向目标文件，误导为“目录不可写”

    def test_copy_file_succeeds_under_chflags_denial(self, tmp_path, monkeypatch):
        """修复后的 _copy_file：chflags 被拒也能完整复制内容/权限/时间"""
        import utils.exif_utils as eu
        _deny_chflags(monkeypatch)
        src = tmp_path / 'src.NEF'
        src.write_bytes(b'raw-data-1234567890')
        os.chmod(src, 0o640)
        old = time.time() - 86400
        os.utime(src, (old, old))
        dst = tmp_path / 'dst.NEF'

        eu._copy_file(str(src), str(dst))

        assert dst.read_bytes() == b'raw-data-1234567890'
        assert stat.S_IMODE(os.stat(dst).st_mode) == 0o640
        assert os.stat(dst).st_mtime == pytest.approx(old, abs=2)

    def test_copy_file_does_not_require_xattrs(self, tmp_path, monkeypatch):
        """_copy_file 不调用 copystat / copy2（避免 xattr、st_flags 等受保护元数据）"""
        import utils.exif_utils as eu

        def boom(*a, **k):
            raise AssertionError('must not call copy2/copystat')

        monkeypatch.setattr(eu.shutil, 'copy2', boom)
        monkeypatch.setattr(eu.shutil, 'copystat', boom)
        src = tmp_path / 'a.bin'
        src.write_bytes(b'abc')
        dst = tmp_path / 'b.bin'
        eu._copy_file(str(src), str(dst))
        assert dst.read_bytes() == b'abc'


class TestMakeBackupSurvivesArchFlag:
    def test_make_backup_succeeds_when_chflags_denied(self, tmp_path, monkeypatch):
        """写前备份在 chflags 被拒（SMB arch 标志场景）下应成功且不落源目录"""
        import utils.exif_utils as eu
        _deny_chflags(monkeypatch)
        cache = tmp_path / 'cache'
        cache.mkdir()
        monkeypatch.setattr(eu, '_backup_cache_dir', lambda: str(cache))
        monkeypatch.setattr(eu.cleanup_utils, 'ledger_path',
                            lambda: str(tmp_path / 'ledger.jsonl'))
        src = tmp_path / '拍摄 2015-09-13 18-47-06.NEF'
        src.write_bytes(b'nef-original-content')
        old = time.time() - 30 * 86400
        os.utime(src, (old, old))

        bak = eu._make_backup(str(src))
        try:
            assert os.path.dirname(os.path.abspath(bak)) == str(cache)
            assert os.path.getsize(bak) == os.path.getsize(src)
            with open(bak, 'rb') as fh:
                assert fh.read() == b'nef-original-content'
            # 备份 mtime 仍被重置为“现在”（不能继承老照片时间被清理）
            assert time.time() - os.stat(bak).st_mtime < 60
        finally:
            if os.path.exists(bak):
                os.remove(bak)

    def test_restore_from_backup_succeeds_when_chflags_denied(self, tmp_path,
                                                              monkeypatch):
        """失败回滚同样不依赖 chflags"""
        import utils.exif_utils as eu
        _deny_chflags(monkeypatch)
        src = tmp_path / 'a.NEF'
        src.write_bytes(b'corrupted')
        backup = tmp_path / 'bak.NEF'
        backup.write_bytes(b'original-good-content')

        eu._restore_from_backup(str(backup), str(src), consume_backup=False)

        assert src.read_bytes() == b'original-good-content'
        assert backup.exists()
        assert not list(tmp_path.glob('.igt_restore_*'))

    def test_update_image_gps_piexif_path_succeeds_when_chflags_denied(
            self, tmp_path, monkeypatch):
        """JPEG 的 piexif 临时副本链路（update_image_gps）不再因 chflags 回退失败"""
        import utils.exif_utils as eu
        from PIL import Image

        _deny_chflags(monkeypatch)
        jpg = tmp_path / 'img.jpg'
        Image.new('RGB', (16, 16), 'red').save(str(jpg), format='JPEG')
        backup_dir = tmp_path / 'cache'
        backup_dir.mkdir()
        monkeypatch.setattr(eu, '_backup_cache_dir', lambda: str(backup_dir))
        monkeypatch.setattr(eu.cleanup_utils, 'ledger_path',
                            lambda: str(tmp_path / 'ledger.jsonl'))

        eu.update_image_gps(str(jpg), {'latitude': 39.9042, 'longitude': 116.4074})

        # GPS 已写入（piexif 同目录临时副本+原子替换成功，而非回退 ExifTool）
        import piexif
        gps = piexif.load(str(jpg)).get('GPS', {})
        assert gps.get(piexif.GPSIFD.GPSLatitudeRef) == b'N'
        assert not [p for p in os.listdir(str(tmp_path)) if 'igt_' in p]
