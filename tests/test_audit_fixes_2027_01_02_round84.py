"""第八十四轮修复回归测试（对应审核报告_2027-01-02_第八十三轮.md 观察项）

覆盖：
- O83-1：_no_clobber_rename 回退分支用 os.path.lexists，悬空符号链接目标不再被覆盖；
- O83-2：_switch_lang 以语言包实际生效语言回填语言单选，加载失败时保持原勾选并写日志；
- O83-3：round80 AST 守卫顺序敏感作用域、exec*/spawn* 全家族与 from os import 别名
  （测试见 tests/test_audit_fixes_2027_01_02_round80.py）；
- O83-4：native_dialog 后缀归一化统一去首尾空白，两分支共用 _normalize_extensions；
- O83-5：smoke_packaged_app 日志缺失直接失败（提取 _check_app_log 便于跨平台测试）。

测试约束：不调用真实模态框、不写系统全局偏好；POSIX 符号链接用例在 Windows 上跳过。
"""

import errno
import importlib.util
import os
import sys
import threading
import types
from pathlib import Path

import pytest

import ui.date_tab as dt_mod
import ui.main_window as mw
import ui.native_dialog as nd

ROOT = Path(__file__).resolve().parent.parent


def _load_smoke_module():
    spec = importlib.util.spec_from_file_location(
        '_smoke_for_r84', str(ROOT / 'scripts' / 'smoke_packaged_app.py'))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


# ---------------------------------------------------------------------------
# O83-1：回退分支悬空符号链接
# ---------------------------------------------------------------------------

@pytest.mark.skipif(os.name == 'nt', reason='Windows 无 POSIX 符号链接语义')
def test_r84_no_clobber_rename_rejects_dangling_symlink_in_fallback(
        tmp_path, monkeypatch):
    monkeypatch.setattr(dt_mod, '_LINK_UNSUPPORTED_DIRS', set())
    src = tmp_path / 'src.jpg'
    src.write_bytes(b'data')
    dst = tmp_path / 'dst.jpg'
    os.symlink(str(tmp_path / 'missing-target'), str(dst))
    assert os.path.islink(str(dst))
    assert not os.path.exists(str(dst))  # exists 对悬空链接返回 False

    def _fail_link(_s, _d):
        raise OSError(errno.EXDEV, 'cross-device link')

    monkeypatch.setattr(dt_mod.os, 'link', _fail_link)

    with pytest.raises(FileExistsError):
        dt_mod._no_clobber_rename(str(src), str(dst))

    # 悬空链接必须完好（覆盖前会被静默删除），源文件也未被移动
    assert os.path.islink(str(dst))
    assert os.readlink(str(dst)) == str(tmp_path / 'missing-target')
    assert src.exists()


@pytest.mark.skipif(os.name == 'nt', reason='Windows 无 POSIX 链接回退分支')
def test_r84_no_clobber_rename_fallback_still_renames_when_dst_absent(
        tmp_path, monkeypatch):
    monkeypatch.setattr(dt_mod, '_LINK_UNSUPPORTED_DIRS', set())
    src = tmp_path / 'src.jpg'
    src.write_bytes(b'data')
    dst = tmp_path / 'dst.jpg'

    def _fail_link(_s, _d):
        raise OSError(errno.EXDEV, 'cross-device link')

    monkeypatch.setattr(dt_mod.os, 'link', _fail_link)
    dt_mod._no_clobber_rename(str(src), str(dst))
    assert dst.read_bytes() == b'data'
    assert not src.exists()


# ---------------------------------------------------------------------------
# O83-2：语言切换失败时单选回填实际生效语言
# ---------------------------------------------------------------------------

class _FakeVar:
    def __init__(self):
        self.values = []

    def set(self, value):
        self.values.append(value)


class _FakeRoot:
    def __init__(self):
        self.title_text = None
        self.geometry_value = None

    def title(self, text=None):
        self.title_text = text

    def winfo_height(self):
        return 720

    def winfo_x(self):
        return 100

    def winfo_y(self):
        return 80

    def geometry(self, value):
        self.geometry_value = value


class _FakeNotebook:
    def __init__(self):
        self.tab_texts = {}

    def tab(self, index, text=None):
        self.tab_texts[index] = text

    def select(self):
        return '.!notebook0'

    def index(self, _what):
        return 0


class _FakeMenubar:
    def __init__(self):
        self.entryconfigs = []

    def entryconfig(self, index, **kwargs):
        self.entryconfigs.append((index, kwargs))


class _FakeTab:
    def __init__(self):
        self.rebuilt = 0

    def rebuild_ui(self):
        self.rebuilt += 1


def _make_switch_window(current):
    other = 'en' if current != 'en' else 'zh'
    window = mw.MainWindow.__new__(mw.MainWindow)
    window.lock = threading.Lock()
    window.is_processing = False
    window._lang_vars = {current: _FakeVar(), other: _FakeVar()}
    window.root = _FakeRoot()
    window.notebook = _FakeNotebook()
    window._menubar = _FakeMenubar()
    window._lang_menu_idx = 7
    window.geo_tab = _FakeTab()
    window.date_tab = _FakeTab()
    window._calc_tab_width = lambda idx: 640
    window._localize_macos_app_menu = lambda: None
    return window, current, other


def _stub_other_windows(monkeypatch):
    monkeypatch.setattr(
        mw, 'retranslate_open_result_windows', lambda: None, raising=False)
    import ui.results_window as rw
    import ui.slideshow as ss
    monkeypatch.setattr(rw, 'retranslate_open_result_windows', lambda: None)
    monkeypatch.setattr(ss, 'retranslate_open_slideshow_windows', lambda: None)


def test_r84_switch_lang_failed_load_keeps_radio_and_logs_warning(monkeypatch):
    from utils import i18n as i18n_mod

    current = i18n_mod.get_language()
    window, current, other = _make_switch_window(current)
    _stub_other_windows(monkeypatch)

    # 模拟语言包加载失败：set_language 不改变 get_language 结果
    monkeypatch.setattr(mw, 'set_language', lambda code: None)
    monkeypatch.setattr(mw, 'get_language', lambda: current)
    warnings = []
    monkeypatch.setattr(
        mw, 'log_warning', lambda msg: warnings.append(msg))

    window._switch_lang(other)

    assert len(warnings) == 1
    assert other in warnings[0] and current in warnings[0]
    assert window._lang_vars[current].values == [True]
    assert window._lang_vars[other].values == [False]
    # 界面仍按当前生效语言重译/重建
    assert window.geo_tab.rebuilt == 1
    assert window.date_tab.rebuilt == 1


def test_r84_switch_lang_success_no_warning_and_radio_follows_new(monkeypatch):
    from utils import i18n as i18n_mod

    current = i18n_mod.get_language()
    window, current, other = _make_switch_window(current)
    _stub_other_windows(monkeypatch)
    lang_state = {'lang': current}

    def _fake_set_language(code):
        lang_state['lang'] = code

    monkeypatch.setattr(mw, 'set_language', _fake_set_language)
    monkeypatch.setattr(mw, 'get_language', lambda: lang_state['lang'])
    warnings = []
    monkeypatch.setattr(
        mw, 'log_warning', lambda msg: warnings.append(msg))

    window._switch_lang(other)

    assert warnings == []
    assert window._lang_vars[current].values == [False]
    assert window._lang_vars[other].values == [True]


# ---------------------------------------------------------------------------
# O83-4：后缀归一化去空白（两分支共用）
# ---------------------------------------------------------------------------

def test_r84_normalize_extensions_strips_whitespace_and_dots():
    assert nd._normalize_extensions(
        [' .IGTSCAN ', 'jpg', '', '  ', '.png ', ' .Jpeg']) == [
        'igtscan', 'jpg', 'png', 'jpeg']
    assert nd._normalize_extensions(None) == []
    assert nd._normalize_extensions(['   ', '.', '...']) == []


def test_r84_ask_path_darwin_normalizes_whitespace_extensions(monkeypatch):
    panel_state = {}

    class _Panel:
        def setCanChooseDirectories_(self, v):
            panel_state['dirs'] = v

        def setCanChooseFiles_(self, v):
            panel_state['files'] = v

        def setAllowedFileTypes_(self, v):
            panel_state['allowed'] = v

        def setAllowsMultipleSelection_(self, v):
            pass

        def setCanCreateDirectories_(self, v):
            pass

        def setResolvesAliases_(self, v):
            pass

        def setMessage_(self, v):
            pass

        def setDirectoryURL_(self, v):
            pass

        def runModal(self):
            return 0

    class _NSOpenPanel:
        @classmethod
        def openPanel(cls):
            return _Panel()

    appkit = types.ModuleType('AppKit')
    appkit.NSOpenPanel = _NSOpenPanel
    appkit.NSURL = type('NSURL', (), {
        'fileURLWithPath_': staticmethod(lambda p: ('url', p))})
    monkeypatch.setitem(sys.modules, 'AppKit', appkit)
    monkeypatch.setattr(nd.sys, 'platform', 'darwin')

    assert nd.ask_path(file_extensions=['  .IGTSCAN  ']) == ''
    assert panel_state['allowed'] == ['igtscan']
    assert panel_state['files'] is True


# ---------------------------------------------------------------------------
# O83-5：冒烟脚本日志缺失必须失败
# ---------------------------------------------------------------------------

def test_r84_smoke_app_log_missing_fails(tmp_path, capsys):
    smoke = _load_smoke_module()
    with pytest.raises(SystemExit) as ei:
        smoke._check_app_log(str(tmp_path))
    assert 'app log not created' in str(ei.value)


def test_r84_smoke_app_log_clean_passes(tmp_path, capsys):
    smoke = _load_smoke_module()
    (tmp_path / 'imagegeotagger.log').write_text(
        '2027-01-02 INFO app started\n', encoding='utf-8')
    smoke._check_app_log(str(tmp_path))
    out = capsys.readouterr().out
    assert 'app log OK' in out


def test_r84_smoke_app_log_traceback_fails(tmp_path):
    smoke = _load_smoke_module()
    (tmp_path / 'imagegeotagger.log').write_text(
        'ERROR boom\nTraceback (most recent call last):\n  File "x.py"\n',
        encoding='utf-8')
    with pytest.raises(SystemExit) as ei:
        smoke._check_app_log(str(tmp_path))
    assert 'Traceback in app log' in str(ei.value)
