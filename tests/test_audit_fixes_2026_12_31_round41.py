"""第四十一轮审核修复回归测试（2026-12-31）

覆盖：
- R41-1：拖放数据混合格式解析（花括号/引号/裸路径/多个 file: URI/换行分隔/
  嵌套花括号/Windows 反斜杠路径保留），不再丢失路径或把多个 URI 合并成一条
- R41-2：系统语言检测环境变量回退（LC_ALL > LC_MESSAGES > LANG，兼容 LANGUAGE
  列表；不支持的值如 C/POSIX 继续向下回退）
- R41-3：地图选择页 webbrowser.open 返回值检查与备选地址回退、全部失败提示
- R41-4：主窗口居中在非 Windows 平台不再依赖 ctypes.windll 抛异常回退
- R41-5：Windows 设置文件创建时间使用 FILE_WRITE_ATTRIBUTES 且共享删除
"""

import ctypes
import os
import subprocess

import pytest
import types
from unittest import mock

from utils.platform_utils import parse_dropped_paths


# ---------------------------------------------------------------------------
# R41-1：拖放数据混合格式解析
# ---------------------------------------------------------------------------

class TestR41_1ParseDroppedPathsMixed:
    def test_braced_then_bare_path(self):
        assert parse_dropped_paths('{/Users/a/My Photos} /Users/a/b.jpg') == [
            '/Users/a/My Photos', '/Users/a/b.jpg']

    def test_windows_braced_then_bare(self):
        assert parse_dropped_paths('{C:\\Users\\a b\\x.jpg} D:\\y.png') == [
            'C:\\Users\\a b\\x.jpg', 'D:\\y.png']

    def test_multiple_braced_then_bare(self):
        assert parse_dropped_paths('{/Users/a/x} {/Users/a/y} /Users/a/z') == [
            '/Users/a/x', '/Users/a/y', '/Users/a/z']

    def test_space_separated_file_uris_not_merged(self):
        assert parse_dropped_paths(
            'file:///home/u/a%20b.jpg /home/u/c.jpg') == [
            '/home/u/a b.jpg', '/home/u/c.jpg']

    def test_newline_separated_plain_paths(self):
        assert parse_dropped_paths('/a/one.jpg\n/b/two.jpg\n') == [
            '/a/one.jpg', '/b/two.jpg']

    def test_nested_braces_preserved(self):
        assert parse_dropped_paths('{/a/{nested} b} {/c}') == [
            '/a/{nested} b', '/c']

    def test_quoted_mixed_with_braced(self):
        assert parse_dropped_paths('"/Users/x/a b" {/Users/x/c d}') == [
            '/Users/x/a b', '/Users/x/c d']

    def test_escaped_space_in_bare_token(self):
        assert parse_dropped_paths('{/x} /Users/a\\ b/y.jpg') == [
            '/x', '/Users/a b/y.jpg']

    def test_plain_path_with_spaces_kept_as_one(self):
        assert parse_dropped_paths('/Users/a b/My Photos') == [
            '/Users/a b/My Photos']

    def test_plain_windows_path_backslashes_kept(self):
        raw = 'C:\\Users\\a b\\x.jpg'
        assert parse_dropped_paths(raw) == [raw]

    def test_literal_percent_in_mixed_tokens(self):
        assert parse_dropped_paths('{/x/100%20done} /y/a%20b.jpg') == [
            '/x/100%20done', '/y/a%20b.jpg']

    def test_mixed_file_uri_and_local_path(self):
        assert parse_dropped_paths(
            '{file:///home/u/a%20b.jpg} /home/u/c.jpg') == [
            '/home/u/a b.jpg', '/home/u/c.jpg']

    def test_unbalanced_brace_takes_rest(self):
        assert parse_dropped_paths('{/a/b') == ['/a/b']

    def test_blank_tokens_ignored(self):
        assert parse_dropped_paths('  {/a}   "/b"  ') == ['/a', '/b']


# ---------------------------------------------------------------------------
# R41-2：系统语言检测环境变量回退
# ---------------------------------------------------------------------------

@pytest.mark.skipif(os.name == 'nt',
                    reason='Windows 走 GetUserDefaultUILanguage，不读 POSIX locale 环境变量')
class TestR41_2I18nEnvFallback:
    @staticmethod
    def _detect(env):
        import utils.i18n as i18n
        with mock.patch.object(i18n.locale, 'getlocale',
                               return_value=(None, None)), \
                mock.patch.object(subprocess, 'run',
                                  side_effect=OSError('no defaults')), \
                mock.patch.dict(os.environ, env, clear=True):
            return i18n._detect_system_lang()

    def test_lc_all(self):
        assert self._detect({'LC_ALL': 'zh_CN.UTF-8'}) == 'zh'

    def test_lc_messages(self):
        assert self._detect({'LC_MESSAGES': 'fr_FR.UTF-8'}) == 'fr'

    def test_lang(self):
        assert self._detect({'LANG': 'es_ES.UTF-8'}) == 'es'

    def test_language_list(self):
        assert self._detect({'LANGUAGE': 'ru_RU:en_US'}) == 'ru'

    def test_precedence_lc_all_over_lang(self):
        assert self._detect({'LC_ALL': 'fr_FR.UTF-8',
                             'LANG': 'zh_CN.UTF-8'}) == 'fr'

    def test_unsupported_c_falls_through_to_lang(self):
        assert self._detect({'LC_ALL': 'C.UTF-8',
                             'LANG': 'zh_CN.UTF-8'}) == 'zh'

    def test_posix_falls_back_to_en(self):
        assert self._detect({'LC_ALL': 'C', 'LANG': 'POSIX'}) == 'en'

    def test_empty_env_falls_back_to_en(self):
        assert self._detect({}) == 'en'


# ---------------------------------------------------------------------------
# R41-3：地图选择页打开失败回退与提示
# ---------------------------------------------------------------------------

class TestR41_3OpenUrlFallback:
    def test_first_success_no_warning(self):
        import ui.dialogs as dialogs
        with mock.patch.object(dialogs.webbrowser, 'open',
                               return_value=True) as m_open, \
                mock.patch.object(dialogs.messagebox, 'showwarning') as m_warn:
            assert dialogs._open_url_with_fallback(['u1', 'u2']) is True
        assert m_open.call_args_list == [mock.call('u1')]
        m_warn.assert_not_called()

    def test_fallback_to_second_url(self):
        import ui.dialogs as dialogs
        with mock.patch.object(dialogs.webbrowser, 'open',
                               side_effect=[False, True]) as m_open, \
                mock.patch.object(dialogs.messagebox, 'showwarning') as m_warn:
            assert dialogs._open_url_with_fallback(['u1', 'u2']) is True
        assert [c.args[0] for c in m_open.call_args_list] == ['u1', 'u2']
        m_warn.assert_not_called()

    def test_exception_then_fallback(self):
        import ui.dialogs as dialogs
        with mock.patch.object(dialogs.webbrowser, 'open',
                               side_effect=[RuntimeError('boom'), True]) as m_open, \
                mock.patch.object(dialogs.messagebox, 'showwarning') as m_warn:
            assert dialogs._open_url_with_fallback(['u1', 'u2']) is True
        assert [c.args[0] for c in m_open.call_args_list] == ['u1', 'u2']
        m_warn.assert_not_called()

    def test_all_failed_warns_once(self):
        import ui.dialogs as dialogs
        parent = object()
        with mock.patch.object(dialogs.webbrowser, 'open',
                               return_value=False) as m_open, \
                mock.patch.object(dialogs.messagebox, 'showwarning') as m_warn:
            assert dialogs._open_url_with_fallback(['u1', 'u2'], parent=parent) is False
        assert [c.args[0] for c in m_open.call_args_list] == ['u1', 'u2']
        assert m_warn.call_count == 1
        assert m_warn.call_args.kwargs.get('parent') is parent

    def test_dialog_uses_primary_order_and_reverse(self):
        import ui.dialogs as dialogs
        for cls in (dialogs.EditCoordinatesDialog,
                    dialogs.BatchLocationEditDialog):
            obj = cls.__new__(cls)
            obj.window = object()
            with mock.patch.object(dialogs, '_open_url_with_fallback') as m_fb:
                obj._open_selected_map(True)
                assert m_fb.call_args.args[0] == [
                    dialogs.MAP_SELECTOR_URL, dialogs.MAP_SELECTOR_URL_BACKUP]
                obj._open_selected_map(False)
                assert m_fb.call_args.args[0] == [
                    dialogs.MAP_SELECTOR_URL_BACKUP, dialogs.MAP_SELECTOR_URL]


# ---------------------------------------------------------------------------
# R41-4：主窗口居中平台分支
# ---------------------------------------------------------------------------

class _FakeRoot:
    def __init__(self, sw=1920, sh=1080):
        self.sw = sw
        self.sh = sh
        self.geometry_value = None
        self.deiconified = False

    def winfo_screenwidth(self):
        return self.sw

    def winfo_screenheight(self):
        return self.sh

    def geometry(self, value):
        self.geometry_value = value

    def deiconify(self):
        self.deiconified = True


class TestR41_4CenterWindow:
    @staticmethod
    def _make_app():
        import ui.main_window as mw
        app = mw.MainWindow.__new__(mw.MainWindow)
        app.root = _FakeRoot()
        app._calc_tab_width = lambda idx: 600
        return mw, app

    def test_non_windows_uses_defaults_without_windll(self):
        mw, app = self._make_app()
        with mock.patch.object(mw.platform, 'system', return_value='Linux'):
            mw.MainWindow._center_window(app)
        # w=600,h=600, title=31,border=8: total 616x639
        assert app.root.geometry_value == '+652+220'
        assert app.root.deiconified is True

    def test_windows_uses_system_metrics(self):
        mw, app = self._make_app()

        class _User32:
            def GetSystemMetrics(self, idx):
                return {4: 20, 32: 4, 33: 5}[idx]

        fake_windll = types.SimpleNamespace(user32=_User32())
        with mock.patch.object(mw.platform, 'system', return_value='Windows'), \
                mock.patch.object(ctypes, 'windll', fake_windll, create=True):
            mw.MainWindow._center_window(app)
        # total_w=608, total_h=625 -> x=656, y=227
        assert app.root.geometry_value == '+656+227'

    def test_darwin_uses_defaults(self):
        mw, app = self._make_app()
        with mock.patch.object(mw.platform, 'system', return_value='Darwin'):
            mw.MainWindow._center_window(app)
        assert app.root.geometry_value == '+652+220'


# ---------------------------------------------------------------------------
# R41-5：Windows 设置创建时间的句柄权限与共享模式
# ---------------------------------------------------------------------------

class TestR41_5WindowsCreationTime:
    def test_uses_write_attributes_and_share_delete(self):
        import utils.exif_utils as exif_utils
        src = open(exif_utils.__file__, encoding='utf-8').read()
        assert 'FILE_WRITE_ATTRIBUTES = 0x0100' in src
        assert 'FILE_SHARE_DELETE = 0x00000004' in src
        start = src.index('def _set_creation_time_windows')
        end = src.index('def _set_creation_time(', start)
        body = src[start:end]
        assert 'os.fspath(path), FILE_WRITE_ATTRIBUTES' in body
        assert 'FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE' in body
        assert 'GENERIC_WRITE = 0x40000000' not in body
