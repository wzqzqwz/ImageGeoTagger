"""程序数据目录解析测试"""

import os

from utils import app_paths


def test_env_override(monkeypatch, tmp_path):
    custom = tmp_path / 'custom_data'
    monkeypatch.setenv('IMAGE_TAGGER_DATA_DIR', str(custom))
    assert app_paths.app_data_dir() == str(custom)
    assert not custom.exists()  # 默认不创建
    assert app_paths.app_data_dir(create=True) == str(custom)
    assert custom.is_dir()


def test_default_is_home_dot_dir(monkeypatch):
    monkeypatch.delenv('IMAGE_TAGGER_DATA_DIR', raising=False)
    expected = os.path.join(os.path.expanduser('~'), '.imagegeotagger')
    assert app_paths.app_data_dir() == expected


def test_create_failure_does_not_raise(monkeypatch, tmp_path):
    blocker = tmp_path / 'file'
    blocker.write_text('x', encoding='utf-8')
    monkeypatch.setenv('IMAGE_TAGGER_DATA_DIR', str(blocker / 'sub'))
    # 父路径是文件，无法建目录：create=True 仍返回路径不抛异常
    assert app_paths.app_data_dir(create=True) == str(blocker / 'sub')
