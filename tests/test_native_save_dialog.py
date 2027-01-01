"""macOS 原生保存对话框（ui.native_dialog.asksavefilename）测试

覆盖文件类型解析、后缀补全/切换、非 macOS 回退 tkinter、PyObjC 不可用
回退，以及语言包「格式:」键存在性。
"""

import json
import os
import sys

import pytest

import ui.native_dialog as nd


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

FILETYPES = [
    ('GPX文件', '*.gpx'),
    ('文本文件', '*.txt'),
    ('CSV文件', '*.csv'),
    ('JSON文件', '*.json'),
    ('扫描结果', '*.igtscan'),
    ('所有文件', '*.*'),
]


class TestParseFiletypes:
    def test_parses_extensions_in_order(self):
        assert nd._parse_save_filetypes(FILETYPES) == [
            ('GPX文件', '.gpx'), ('文本文件', '.txt'), ('CSV文件', '.csv'),
            ('JSON文件', '.json'), ('扫描结果', '.igtscan'), ('所有文件', ''),
        ]

    def test_uppercase_and_non_glob_patterns(self):
        entries = nd._parse_save_filetypes(
            [('A', '*.JPG'), ('B', '*'), ('C', 'noext'), ('D', '*.')])
        assert entries == [('A', '.jpg'), ('B', ''), ('C', ''), ('D', '')]

    def test_empty_uses_default_extension(self):
        assert nd._parse_save_filetypes([], '.GPX') == [('.gpx', '.gpx')]
        assert nd._parse_save_filetypes([], 'gpx') == [('.gpx', '.gpx')]
        assert nd._parse_save_filetypes(None, '') == []

    def test_malformed_items_are_skipped(self):
        assert nd._parse_save_filetypes(['bad', ('ok', '*.txt'), None]) == [
            ('ok', '.txt')]


class TestExtensionHelpers:
    def test_ensure_extension(self):
        assert nd._ensure_extension('/a/b/foo', '.gpx') == '/a/b/foo.gpx'
        assert nd._ensure_extension('/a/b/foo.csv', '.gpx') == '/a/b/foo.csv'
        assert nd._ensure_extension('/a/b/foo', '') == '/a/b/foo'
        assert nd._ensure_extension('', '.gpx') == ''

    def test_replace_known_extension(self):
        entries = nd._parse_save_filetypes(FILETYPES)
        # 已知后缀替换为新格式
        assert nd._replace_known_extension('未命名.gpx', '.igtscan', entries) == \
            '未命名.igtscan'
        # 无后缀补全
        assert nd._replace_known_extension('foo', '.csv', entries) == 'foo.csv'
        # 未知后缀、空名、全部文件不改名
        assert nd._replace_known_extension('foo.xyz', '.gpx', entries) == 'foo.xyz'
        assert nd._replace_known_extension('', '.gpx', entries) == ''
        assert nd._replace_known_extension('foo.gpx', '', entries) == 'foo.gpx'
        # 大小写不敏感替换
        assert nd._replace_known_extension('Foo.GPX', '.json', entries) == \
            'Foo.json'


class TestFallback:
    def _patch_fd(self, monkeypatch):
        import tkinter.filedialog as fd
        calls = []

        def fake(**kw):
            calls.append(kw)
            return '/out/file.gpx'

        monkeypatch.setattr(fd, 'asksaveasfilename', fake)
        return calls

    def test_non_darwin_uses_tk(self, monkeypatch):
        monkeypatch.setattr(nd.sys, 'platform', 'win32')
        calls = self._patch_fd(monkeypatch)
        result = nd.asksavefilename(parent='root', title='导出结果',
                                    defaultextension='.gpx',
                                    filetypes=FILETYPES)
        assert result == '/out/file.gpx'
        assert calls == [{
            'title': '导出结果', 'defaultextension': '.gpx',
            'filetypes': FILETYPES, 'parent': 'root',
        }]

    def test_non_darwin_forwards_initialdir(self, monkeypatch):
        monkeypatch.setattr(nd.sys, 'platform', 'linux')
        calls = self._patch_fd(monkeypatch)
        nd.asksavefilename(initialdir='/start', title='t')
        assert calls and calls[0]['initialdir'] == '/start'

    def test_darwin_without_pyobjc_falls_back_to_tk(self, monkeypatch):
        monkeypatch.setattr(nd.sys, 'platform', 'darwin')
        monkeypatch.setitem(sys.modules, 'AppKit', None)
        calls = self._patch_fd(monkeypatch)
        assert nd.asksavefilename(title='导出结果', defaultextension='.gpx',
                                  filetypes=FILETYPES) == '/out/file.gpx'
        assert calls

    def test_native_exception_falls_back_to_tk(self, monkeypatch):
        monkeypatch.setattr(nd.sys, 'platform', 'darwin')
        monkeypatch.setattr(nd, '_ask_save_native',
                            lambda *a, **k: (_ for _ in ()).throw(RuntimeError('x')))
        calls = self._patch_fd(monkeypatch)
        assert nd.asksavefilename(title='t') == '/out/file.gpx'
        assert calls


class TestLocaleFormatLabel:
    def test_format_label_key_present_in_all_locales(self):
        for lang in ('zh', 'en', 'fr', 'ru', 'es', 'ar'):
            data = json.load(open(
                os.path.join(ROOT, 'locales', lang + '.json'),
                encoding='utf-8'))
            assert data.get('格式:'), lang
        assert json.load(open(os.path.join(ROOT, 'locales', 'zh.json'),
                              encoding='utf-8'))['格式:'] == '格式:'

    def test_geo_export_uses_native_save_dialog(self):
        src = open(os.path.join(ROOT, 'ui', 'geo_tab.py'),
                   encoding='utf-8').read()
        assert 'from ui.native_dialog import asksavefilename' in src
        # 导出保存对话框不再直接走 Tk（其附件区 Format: 标签为硬编码英文）
        export_src = src[src.index('def export_results'):]
        assert 'filedialog.asksaveasfilename' not in export_src


class TestSelectedExtensionLogic:
    def test_resolve_extension_exact_and_partial_label(self):
        entries = nd._parse_save_filetypes(FILETYPES, '.gpx')
        assert nd._resolve_save_extension('CSV文件', '/tmp/a.gpx', entries, '.gpx') == '.csv'
        assert nd._resolve_save_extension(
            'CSV文件 (.csv)', '/tmp/a.gpx', entries, '.gpx') == '.csv'
        # 「所有文件」显式选中时不加默认后缀
        assert nd._resolve_save_extension('所有文件', '/tmp/a.gpx', entries, '.gpx') == ''

    def test_resolve_extension_fallback_to_path_or_default(self):
        entries = nd._parse_save_filetypes(FILETYPES, '.gpx')
        assert nd._resolve_save_extension('', '/tmp/a.json', entries, '.gpx') == '.json'
        assert nd._resolve_save_extension('', '/tmp/a.xyz', entries, '.gpx') == '.gpx'
        assert nd._resolve_save_extension('', '/tmp/a.xyz', [], 'gpx') == '.gpx'

    def test_finalize_save_path(self):
        entries = nd._parse_save_filetypes(FILETYPES, '.gpx')
        # 无后缀补全；已有目标后缀（含大小写）不重复追加
        assert nd._finalize_save_path('/tmp/foo', '.csv', entries) == '/tmp/foo.csv'
        assert nd._finalize_save_path('/tmp/foo.csv', '.csv', entries) == '/tmp/foo.csv'
        assert nd._finalize_save_path('/tmp/FOO.CSV', '.csv', entries) == '/tmp/FOO.CSV'
        # 遗留其它已知格式后缀同步为新格式
        assert nd._finalize_save_path('/tmp/foo.gpx', '.csv', entries) == '/tmp/foo.csv'
        assert nd._finalize_save_path(
            '/tmp/foo.gpx', '.igtscan', entries) == '/tmp/foo.igtscan'
        # 用户显式输入的未知后缀保留；「所有文件」不改后缀
        assert nd._finalize_save_path('/tmp/foo.xyz', '.csv', entries) == '/tmp/foo.xyz'
        assert nd._finalize_save_path('/tmp/foo.xyz', '', entries) == '/tmp/foo.xyz'
        assert nd._finalize_save_path('', '.csv', entries) == ''
        assert nd._finalize_save_path('None', '.gpx', entries) == ''


class TestLabelSwizzle:
    @pytest.mark.skipif(sys.platform != 'darwin', reason='仅 macOS')
    def test_format_label_localized_only_inside_context(self):
        pytest.importorskip('AppKit')
        from AppKit import NSBundle
        b = NSBundle.mainBundle()
        with nd._localized_format_label('格式:'):
            assert str(b.localizedStringForKey_value_table_('Format:', None, None)) == '格式:'
            assert str(b.localizedStringForKey_value_table_('OtherKey', 'orig', None)) == 'orig'
        assert str(b.localizedStringForKey_value_table_('Format:', None, None)) == 'Format:'

    @pytest.mark.skipif(sys.platform != 'darwin', reason='仅 macOS')
    def test_format_label_restored_on_exception(self):
        pytest.importorskip('AppKit')
        from AppKit import NSBundle
        b = NSBundle.mainBundle()
        with pytest.raises(ValueError):
            with nd._localized_format_label('格式:'):
                raise ValueError('boom')
        assert str(b.localizedStringForKey_value_table_('Format:', None, None)) == 'Format:'


class TestNativeSaveFlow:
    def test_darwin_calls_tk_save_file_with_typevariable(self, monkeypatch):
        import tkinter as tk
        monkeypatch.setattr(nd.sys, 'platform', 'darwin')
        seen = {}
        tv_value = {'v': 'CSV文件'}

        class _FakeVar:
            _name = 'PY_VAR_TEST_SAVE'
            def get(self):
                return tv_value['v']
            def set(self, v):
                pass

        monkeypatch.setattr(tk, 'StringVar', lambda master=None: _FakeVar())

        class _FakeCtx:
            def __init__(self, text):
                self.text = text
            def __enter__(self):
                seen['label'] = self.text
            def __exit__(self, *a):
                pass

        monkeypatch.setattr(nd, '_localized_format_label', _FakeCtx)

        def fake_save(**kw):
            seen.update(kw)
            return '/tmp/report.gpx'

        monkeypatch.setattr('tkinter.filedialog.asksaveasfilename', fake_save)
        result = nd._ask_save_native('导出结果', '.gpx', FILETYPES, '/tmp',
                                     parent='should_not_be_passed_to_tk')
        assert seen['label']
        assert seen['typevariable'] == 'PY_VAR_TEST_SAVE'
        # macOS 原生路径故意不把 parent 传给 Tk（避免 sheet+runModal 丢焦点）
        assert seen['parent'] is None
        assert seen['initialfile'] == '导出结果.gpx'
        assert seen['initialdir'] == '/tmp'
        # 用户在格式下拉中切到 CSV，而 Tk 返回路径仍是 .gpx 时同步为 .csv
        assert result == '/tmp/report.csv'

    def test_darwin_none_or_abnormal_result_returns_empty(self, monkeypatch):
        import tkinter as tk
        monkeypatch.setattr(nd.sys, 'platform', 'darwin')

        class _FakeVar:
            _name = 'PY_VAR_TEST_SAVE2'
            def get(self):
                return ''
            def set(self, v):
                pass

        monkeypatch.setattr(tk, 'StringVar', lambda master=None: _FakeVar())
        monkeypatch.setattr(nd, '_localized_format_label',
                           lambda text: __import__('contextlib').nullcontext())

        monkeypatch.setattr('tkinter.filedialog.asksaveasfilename', lambda **kw: '')
        assert nd._ask_save_native('t', '.gpx', FILETYPES, None, None) == ''
        monkeypatch.setattr('tkinter.filedialog.asksaveasfilename', lambda **kw: 'None')
        assert nd._ask_save_native('t', '.gpx', FILETYPES, None, None) == ''

    def test_default_initial_filename(self):
        entries = nd._parse_save_filetypes(FILETYPES, '.gpx')
        assert nd._default_initial_filename(None, '导出结果', '.gpx', entries) == '导出结果.gpx'
        assert nd._default_initial_filename('a.txt', '导出结果', '.gpx', entries) == 'a.txt'
        assert nd._default_initial_filename('a', '导出结果', '.gpx', entries) == 'a.gpx'
        assert nd._default_initial_filename(None, 'a/b:c', '.csv', entries) == 'abc.csv'
        assert nd._default_initial_filename(None, '', '.csv', entries) == 'untitled.csv'

    def test_non_darwin_forwards_explicit_initialfile_only(self, monkeypatch):
        monkeypatch.setattr(nd.sys, 'platform', 'win32')
        import tkinter.filedialog as fd
        calls = []
        monkeypatch.setattr(fd, 'asksaveasfilename',
                            lambda **kw: calls.append(kw) or '/out/a.csv')
        nd.asksavefilename(parent='root', title='t', defaultextension='.csv',
                           initialfile='a.csv')
        assert calls[0]['initialfile'] == 'a.csv' and calls[0]['parent'] == 'root'

    # 真实 tk_getSaveFile 窗口联调记录（用系统 Python 3.13 + Tk 8.6 手工执行验证）：
    # 对话框内 label 为「格式:」，nameFieldStringValue == 预填默认文件名，
    # keyWindow 为 NSSavePanel 本身，cancel: 后返回 '' 且标签恢复为 Format:。
    # 不放进 pytest：WorkBuddy 测试解释器捆绑的 Tcl 9 缺失 init.tcl，
    # tk.Tk() 在部分 Cocoa 初始化顺序下会直接 abort() 而非抛 TclError。


def test_save_dialog_does_not_call_panel_runmodal_directly():
    """防回归：保存对话框不得在 Python 层直接调 panel.runModal()（GIL 崩溃根因）"""
    import ast
    src = open(os.path.join(ROOT, 'ui', 'native_dialog.py'),
               encoding='utf-8').read()
    tree = ast.parse(src)
    fn = next(n for n in tree.body
              if isinstance(n, ast.FunctionDef) and n.name == '_ask_save_native')
    calls = []
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            calls.append(node.func.attr)
    assert 'runModal' not in calls
    assert 'asksaveasfilename' in calls
    assert '_run_modal_releasing_gil' not in src
