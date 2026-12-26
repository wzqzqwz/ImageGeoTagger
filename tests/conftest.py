"""pytest 全局配置：将项目根目录加入 sys.path，使测试可直接 import 项目模块"""
import atexit
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# 测试隔离：程序数据目录默认 <程序所在目录>/.imagegeotagger（程序目录不可写
# 时回退 ~/.imagegeotagger；存日志/备份缓存与台账/语言与窗口配置），测试期间
# 通过环境变量改到独立临时目录，避免读写用户真实程序目录与主目录。
_TEST_DATA_DIR = tempfile.mkdtemp(prefix='igt-test-data-')
os.environ['IMAGE_TAGGER_DATA_DIR'] = _TEST_DATA_DIR
os.environ['IMAGE_TAGGER_BACKUP_DIR'] = os.path.join(_TEST_DATA_DIR, 'backups')
atexit.register(lambda: shutil.rmtree(_TEST_DATA_DIR, ignore_errors=True))

import pytest


@pytest.fixture(autouse=True)
def _reset_pending_restores():
    """隔离每个用例的延迟恢复队列与备份保护登记，避免跨用例污染。"""
    try:
        from utils import exif_utils
        exif_utils.clear_pending_restores()
    except Exception:
        pass
    yield
    try:
        from utils import exif_utils
        exif_utils.clear_pending_restores()
    except Exception:
        pass
