"""macOS 原生保存对话框（ui.native_dialog.asksavefilename）测试

覆盖文件类型解析、后缀补全/切换、非 macOS 回退 tkinter、PyObjC 不可用
回退，以及语言包「格式:」键存在性。
"""

import json
import os
import sys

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
