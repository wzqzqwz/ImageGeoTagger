"""写前备份目录位置：默认放在程序所在目录/backups 的回归测试"""

import os
import sys
import time

import pytest

from utils import app_paths


class TestProgramDir:
    def test_source_mode_returns_project_root(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        assert app_paths.program_dir() == root
        assert os.path.isfile(os.path.join(root, 'main.py'))

    @pytest.mark.skipif(sys.platform == 'win32',
                        reason='模拟 POSIX 冻结路径，Windows 上 ntpath 语义不同')
    def test_frozen_macos_app_returns_bundle_parent(self, monkeypatch):
        monkeypatch.setattr(sys, 'frozen', True, raising=False)
        monkeypatch.setattr(
            sys, 'executable',
            '/Applications/ImageGeoTagger.app/Contents/MacOS/ImageGeoTagger')
        monkeypatch.setattr(
            sys, '_MEIPASS',
            '/Applications/ImageGeoTagger.app/Contents/Frameworks', raising=False)
        assert app_paths.program_dir() == '/Applications'

    @pytest.mark.skipif(sys.platform == 'win32',
                        reason='模拟 POSIX 冻结路径，Windows 上 ntpath 语义不同')
    def test_frozen_standalone_exe_returns_exe_dir(self, monkeypatch):
        monkeypatch.setattr(sys, 'frozen', True, raising=False)
        monkeypatch.setattr(sys, 'executable', '/opt/igt/ImageGeoTagger')
        monkeypatch.setattr(sys, '_MEIPASS', '/tmp/_MEI123', raising=False)
        assert app_paths.program_dir() == '/opt/igt'


class TestNetworkPathDetection:
    def test_real_local_tmp_not_network(self, tmp_path):
        # 本机临时目录必为本地盘（macOS APFS / Linux 本地挂载）
        assert app_paths.is_network_path(str(tmp_path)) is False

    def test_darwin_uses_mnt_local_flag(self, tmp_path, monkeypatch):
        monkeypatch.setattr(app_paths.platform, 'system', lambda: 'Darwin')
        # MNT_LOCAL 置位 → 本地盘
        monkeypatch.setattr(app_paths, '_darwin_statfs_flags',
                            lambda p: 0x4909080)
        assert app_paths.is_network_path(str(tmp_path)) is False
        # MNT_LOCAL 未置位 → 网络盘
        monkeypatch.setattr(app_paths, '_darwin_statfs_flags', lambda p: 0x2080)
        assert app_paths.is_network_path(str(tmp_path)) is True
        # statfs 调用失败 → 保守按本地盘（不限流）
        monkeypatch.setattr(app_paths, '_darwin_statfs_flags', lambda p: None)
        assert app_paths.is_network_path(str(tmp_path)) is False

    def test_windows_unc_is_network(self):
        assert app_paths._windows_is_network_path(r'\\nas\share\photo.NEF') is True

    def test_linux_helper_missing_proc_returns_false(self, tmp_path, monkeypatch):
        monkeypatch.setattr(app_paths.platform, 'system', lambda: 'Linux')
        assert app_paths.is_network_path(str(tmp_path)) is False


class TestBackupCacheDir:
    @pytest.fixture
    def isolated(self, tmp_path, monkeypatch):
        import utils.cleanup_utils as cu
        monkeypatch.delenv('IMAGE_TAGGER_BACKUP_DIR', raising=False)
        app_dir = tmp_path / 'app'
        app_dir.mkdir()
        data_dir = tmp_path / 'data'
        data_dir.mkdir()
        monkeypatch.setattr(cu, 'program_dir', lambda: str(app_dir))
        monkeypatch.setattr(cu, 'app_data_dir', lambda: str(data_dir))
        return cu, app_dir, data_dir

    def test_default_is_program_dir_backups(self, isolated):
        cu, app_dir, _data_dir = isolated
        d = cu.backup_cache_dir()
        assert d == str(app_dir / 'backups')
        assert os.path.isdir(d)

    def test_env_override_wins(self, isolated, monkeypatch, tmp_path):
        cu, _app_dir, _data_dir = isolated
        custom = tmp_path / 'my_backups'
        monkeypatch.setenv('IMAGE_TAGGER_BACKUP_DIR', str(custom))
        assert cu.backup_cache_dir() == str(custom)
        assert custom.is_dir()

    def test_fallback_to_data_dir_when_program_dir_unusable(self, isolated):
        cu, app_dir, data_dir = isolated
        # 程序目录下 backups 被同名普通文件占住 → 无法建目录
        (app_dir / 'backups').write_text('blocker', encoding='utf-8')
        assert cu.backup_cache_dir() == str(data_dir / 'backups')
        assert (data_dir / 'backups').is_dir()

    def test_make_backup_lands_in_program_dir(self, isolated, monkeypatch):
        import utils.exif_utils as eu
        cu, app_dir, data_dir = isolated
        monkeypatch.setattr(cu, 'record_backup', lambda *a, **k: None)
        src = app_dir / 'DSC_0001.NEF'
        src.write_bytes(b'raw-bytes')
        bak = eu._make_backup(str(src))
        try:
            assert os.path.dirname(os.path.abspath(bak)) == str(app_dir / 'backups')
            assert open(bak, 'rb').read() == b'raw-bytes'
        finally:
            os.remove(bak)

    def test_purge_also_cleans_legacy_data_dir_backups(self, isolated):
        cu, app_dir, data_dir = isolated
        new_cache = app_dir / 'backups'
        new_cache.mkdir()
        legacy = data_dir / 'backups'
        legacy.mkdir()
        old = legacy / '.igt_bak_old.NEF'
        old.write_bytes(b'old')
        stale = time.time() - cu.DEFAULT_BACKUP_GRACE_SECONDS - 60
        os.utime(old, (stale, stale))
        removed, freed = cu.purge_backup_cache()
        assert removed == 1 and freed == 3
        assert not old.exists()
