"""移至回收站/废纸篓功能测试"""
import platform

import pytest

from utils.recycle_bin import send_to_recycle_bin


class TestMacosTrash:
    @pytest.mark.skipif(platform.system() != 'Darwin', reason='macOS only')
    def test_trash_file_removed_from_original_location(self, tmp_path):
        # 回归：原先 AppleScript `POSIX file ... as POSIX file` 报 -1700，
        # 导致「从磁盘中删除」在所有 macOS 上都不生效
        f = tmp_path / 'recycle_probe.txt'
        f.write_text('x', encoding='utf-8')
        success, failed = send_to_recycle_bin([str(f)])
        assert success == 1
        assert failed == []
        assert not f.exists()

    def test_missing_file_reports_failure(self, tmp_path):
        missing = str(tmp_path / 'nope.txt')
        success, failed = send_to_recycle_bin([missing])
        assert success == 0
        assert len(failed) == 1
        assert failed[0][0] == missing
