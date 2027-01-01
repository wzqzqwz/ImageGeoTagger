"""文件夹路径「浏览...」支持选择导出的扫描结果文件（.igtscan）的测试

覆盖 ui.native_dialog.ask_path 的 macOS NSOpenPanel 配置（文件夹+指定后缀
文件混选）、非 macOS 回退、取消返回空字符串，以及 geo_tab.browse_folder
将 .igtscan 作为可选文件类型并设置起始目录。
"""

import sys
import types

import config
import ui.native_dialog as nd
import ui.geo_tab as gt_mod


class _FakeURL:
    @staticmethod
    def fileURLWithPath_(path):
        return ('url', path)


class _FakeURLsResult:
    def __init__(self, path):
        self._path = path

    def path(self):
        return self._path


class _FakePanel:
    def __init__(self, modal_result=1, selected='/tmp/chosen.igtscan'):
        self.modal_result = modal_result
        self.selected = selected
        self.state = {}

    def setCanChooseDirectories_(self, v):
        self.state['can_choose_dirs'] = v

    def setCanChooseFiles_(self, v):
        self.state['can_choose_files'] = v

    def setAllowedFileTypes_(self, v):
        self.state['allowed_types'] = v

    def setAllowsMultipleSelection_(self, v):
        self.state['multi'] = v

    def setCanCreateDirectories_(self, v):
        self.state['create_dirs'] = v

    def setResolvesAliases_(self, v):
        self.state['resolves'] = v

    def setMessage_(self, v):
        self.state['message'] = v

    def setDirectoryURL_(self, v):
        self.state['directory'] = v

    def runModal(self):
        return self.modal_result

    def URLs(self):
        return [_FakeURLsResult(self.selected)]


def _install_fake_appkit(monkeypatch, panel):
    appkit = types.ModuleType('AppKit')

    class _OpenPanel:
        @classmethod
        def openPanel(cls):
            return panel

    appkit.NSOpenPanel = _OpenPanel
    appkit.NSURL = _FakeURL
    monkeypatch.setitem(sys.modules, 'AppKit', appkit)


class TestAskPathMacOS:
    def test_allows_dirs_and_scan_result_file(self, tmp_path, monkeypatch):
        panel = _FakePanel(modal_result=1, selected=str(tmp_path / 'out.igtscan'))
        _install_fake_appkit(monkeypatch, panel)
        monkeypatch.setattr(nd.sys, 'platform', 'darwin')

        result = nd.ask_path(initialdir=str(tmp_path), title='选择文件夹或扫描结果文件',
                             file_extensions=[config.SCAN_RESULT_EXTENSION])

        assert result == str(tmp_path / 'out.igtscan')
        assert panel.state['can_choose_dirs'] is True
        assert panel.state['can_choose_files'] is True
        # 扩展名去点转小写后交给 NSOpenPanel 过滤
        assert panel.state['allowed_types'] == ['igtscan']
        assert panel.state['multi'] is False
        assert panel.state['message'] == '选择文件夹或扫描结果文件'
        assert panel.state['directory'] == ('url', str(tmp_path))

    def test_cancel_returns_empty(self, monkeypatch):
        panel = _FakePanel(modal_result=0)
        _install_fake_appkit(monkeypatch, panel)
        monkeypatch.setattr(nd.sys, 'platform', 'darwin')
        assert nd.ask_path(file_extensions=['.igtscan']) == ''

    def test_directories_only_by_default(self, monkeypatch):
        panel = _FakePanel(modal_result=0)
        _install_fake_appkit(monkeypatch, panel)
        monkeypatch.setattr(nd.sys, 'platform', 'darwin')
        nd.ask_path(title='选择文件夹')
        assert panel.state['can_choose_dirs'] is True
        assert panel.state['can_choose_files'] is False
        assert 'allowed_types' not in panel.state

    def test_allowed_file_types_failure_still_returns_selection(self, monkeypatch):
        panel = _FakePanel(modal_result=1, selected='/x/y.igtscan')

        def boom(_v):
            raise AttributeError('not available')
        panel.setAllowedFileTypes_ = boom
        _install_fake_appkit(monkeypatch, panel)
        monkeypatch.setattr(nd.sys, 'platform', 'darwin')
        assert nd.ask_path(file_extensions=['.igtscan']) == '/x/y.igtscan'

    def test_missing_pyobjc_falls_back_to_tk(self, monkeypatch):
        monkeypatch.setattr(nd.sys, 'platform', 'darwin')
        monkeypatch.setitem(sys.modules, 'AppKit', None)
        called = []
        import tkinter.filedialog as fd
        monkeypatch.setattr(fd, 'askdirectory',
                            lambda **kw: called.append(kw) or '/fallback')
        assert nd.ask_path(title='t', initialdir='/d', file_extensions=['.igtscan']) == '/fallback'
        assert called and called[0]['title'] == 't'


class TestAskPathNonMacOS:
    def test_fallback_uses_tk_askdirectory(self, monkeypatch):
        monkeypatch.setattr(nd.sys, 'platform', 'win32')
        import tkinter.filedialog as fd
        calls = []
        monkeypatch.setattr(fd, 'askdirectory',
                            lambda **kw: calls.append(kw) or 'D:/chosen')
        # 非 macOS 混合选择先弹三态询问：此处选「选择文件夹」分支（选文件分支见 round77 测试）
        monkeypatch.setattr(nd.custom_msgbox, 'askthree_labels',
                            lambda *a, **kw: 'no', raising=False)
        assert nd.ask_path(parent='root', initialdir='D:/photos', title='选择文件夹或扫描结果文件',
                           file_extensions=['.igtscan']) == 'D:/chosen'
        assert calls == [{'parent': 'root', 'initialdir': 'D:/photos',
                          'title': '选择文件夹或扫描结果文件'}]

    def test_askdirectory_delegates_to_ask_path(self, monkeypatch):
        seen = {}
        monkeypatch.setattr(nd, 'ask_path',
                            lambda **kw: seen.update(kw) or '/p')
        assert nd.askdirectory(parent='p', initialdir='/i', title='t') == '/p'
        assert seen == {'parent': 'p', 'initialdir': '/i', 'title': 't'}


class _Var:
    def __init__(self, value=''):
        self.value = value

    def get(self):
        return self.value

    def set(self, v):
        self.value = v


class TestGeoTabBrowseFolder:
    def _tab(self, current=''):
        tab = gt_mod.GeoTab.__new__(gt_mod.GeoTab)
        tab.app = types.SimpleNamespace(root=object())
        tab.geo_selected_directory = _Var(current)
        return tab

    def test_browse_passes_scan_result_extension(self, monkeypatch, tmp_path):
        rec = {}

        def fake_ask_path(**kw):
            rec.update(kw)
            return str(tmp_path / 'export.igtscan')

        monkeypatch.setattr(nd, 'ask_path', fake_ask_path)
        tab = self._tab()
        tab.browse_folder()
        assert tab.geo_selected_directory.get() == str(tmp_path / 'export.igtscan')
        assert rec['file_extensions'] == [config.SCAN_RESULT_EXTENSION]
        assert rec['title'] == gt_mod._('选择文件夹或扫描结果文件')
        assert rec['initialdir'] is None

    def test_browse_initialdir_is_parent_of_scan_file(self, monkeypatch, tmp_path):
        current = tmp_path / 'sub' / 'export.igtscan'
        current.parent.mkdir()
        current.write_text('{}', encoding='utf-8')
        rec = {}
        monkeypatch.setattr(nd, 'ask_path',
                            lambda **kw: rec.update(kw) or '')
        tab = self._tab(str(current))
        tab.browse_folder()
        assert rec['initialdir'] == str(current.parent)
        # 取消时不改动路径栏
        assert tab.geo_selected_directory.get() == str(current)

    def test_browse_typed_directory_keeps_initialdir(self, monkeypatch, tmp_path):
        rec = {}
        monkeypatch.setattr(nd, 'ask_path',
                            lambda **kw: rec.update(kw) or str(tmp_path))
        tab = self._tab(str(tmp_path))
        tab.browse_folder()
        assert rec['initialdir'] == str(tmp_path)
        assert rec['file_extensions'] == [config.SCAN_RESULT_EXTENSION]
        assert tab.geo_selected_directory.get() == str(tmp_path)
