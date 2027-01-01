"""Windows / Linux 预编译包构建工作流与 README 产物说明回归测试

- workflow `.github/workflows/build_packages.yml` 支持手动触发，覆盖 Windows
  与 Linux 原生构建、ExifTool 内置准备、隔离冒烟与 artifact 上传；
- 冒烟脚本 `scripts/smoke_packaged_app.py` 可编译且检查内置 ExifTool `-ver`；
- README 下载安装章节同步列出 win64.zip 与 Linux .deb/.tar.gz 产物及说明。
"""

import os
import py_compile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _read(rel):
    with open(os.path.join(ROOT, rel), 'r', encoding='utf-8') as fh:
        return fh.read()


def test_workflow_covers_windows_and_linux_packaging():
    text = _read('.github/workflows/build_packages.yml')
    assert 'workflow_dispatch:' in text
    assert 'windows-latest' in text and 'ubuntu-22.04' in text
    # 工作流直接复用跨平台打包脚本（脚本内部调用 PyInstaller spec 与 smoke_packaged_app.py）
    assert 'scripts/build_cross_platform.py' in text
    assert '_win64.zip' in text
    assert '_linux-x86_64.tar.gz' in text and '_linux-x86_64.deb' in text
    assert 'actions/upload-artifact@v4' in text
    assert 'build_macos_pkg.sh' not in text  # 该工作流仅负责 Windows/Linux


def test_smoke_script_compiles_and_checks_bundled_exiftool(tmp_path):
    path = os.path.join(ROOT, 'scripts', 'smoke_packaged_app.py')
    assert os.path.isfile(path)
    cfile = tmp_path / 'smoke.pyc'
    py_compile.compile(path, cfile=str(cfile), doraise=True)
    text = _read('scripts/smoke_packaged_app.py')
    assert "IMAGE_TAGGER_DATA_DIR" in text
    assert "'-ver'" in text
    assert 'taskkill' in text  # Windows 清理进程树


def test_readme_documents_windows_and_linux_packages():
    text = _read('README.md')
    dl = text[text.index('## 下载安装'):text.index('## 快速开始')]
    assert 'win64.zip' in dl and 'SmartScreen' in dl
    assert 'linux-x86_64.deb' in dl and 'linux-x86_64.tar.gz' in dl
    assert 'apt install' in dl
