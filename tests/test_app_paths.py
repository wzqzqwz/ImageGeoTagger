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


def test_default_is_program_dir_dot_dir(monkeypatch):
    monkeypatch.delenv('IMAGE_TAGGER_DATA_DIR', raising=False)
    expected = os.path.join(app_paths.program_dir(), '.imagegeotagger')
    assert app_paths.app_data_dir() == expected


def test_default_falls_back_to_home_when_program_dir_unusable(
        monkeypatch, tmp_path):
    monkeypatch.delenv('IMAGE_TAGGER_DATA_DIR', raising=False)
    monkeypatch.setattr(app_paths, 'program_dir',
                        lambda: str(tmp_path / 'missing_program_dir'))
    expected = os.path.join(os.path.expanduser('~'), '.imagegeotagger')
    assert app_paths.app_data_dir() == expected


def test_default_falls_back_to_home_when_program_dir_not_writable(
        monkeypatch, tmp_path):
    monkeypatch.delenv('IMAGE_TAGGER_DATA_DIR', raising=False)
    prog = tmp_path / 'prog'
    prog.mkdir()
    monkeypatch.setattr(app_paths, 'program_dir', lambda: str(prog))
    monkeypatch.setattr(app_paths.os, 'access', lambda p, m: False)
    expected = os.path.join(os.path.expanduser('~'), '.imagegeotagger')
    assert app_paths.app_data_dir() == expected


def test_create_failure_does_not_raise(monkeypatch, tmp_path):
    blocker = tmp_path / 'file'
    blocker.write_text('x', encoding='utf-8')
    monkeypatch.setenv('IMAGE_TAGGER_DATA_DIR', str(blocker / 'sub'))
    # 父路径是文件，无法建目录：create=True 仍返回路径不抛异常
    assert app_paths.app_data_dir(create=True) == str(blocker / 'sub')
