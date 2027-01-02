"""第七十二轮审核问题修复回归测试（A72-1 ~ A72-6 与观察项）

覆盖：
  A72-1 新增 Tk 测试在无显示环境下跳过而非 error（不阻塞 Linux CI）；
  A72-2 format_write_error 识别各语言本地化短消息（en/fr/es 为纯 ASCII 也不被吞）；
  A72-3 delete_files_permanently Windows 只读文件先清只读属性重试一次；
  A72-4 macOS AppleLanguages 遍历全部偏好候选（跳过多语言偏好中的不支持项）；
  A72-5 语言切换重译已打开的结果窗口与幻灯片窗口；
  A72-6 永久删除确认框明确「不可恢复」，语言包与键数同步；
  观察项 _remove_missing_from_sequence 不虚报删除数量。
"""

import importlib.util
import json
import os
import stat
import sys
import threading
import tkinter
from types import SimpleNamespace

import pytest


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------------------
# A72-1：无显示环境守卫
# ---------------------------------------------------------------------------

def test_r72_1_tk_tests_skip_without_display(monkeypatch):
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        'test_trash_fallback_direct_delete.py')
    spec = importlib.util.spec_from_file_location(
        '_r72_trash_test_module', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class _NoDisplayTk:
        def __init__(self, *a, **k):
            raise tkinter.TclError(
                'no display name and no $DISPLAY environment variable')

    monkeypatch.setattr(tkinter, 'Tk', _NoDisplayTk)

    calls = [
        ('test_custom_msgbox_labels_order_and_confirm_returns_true', ()),
        ('test_custom_msgbox_labels_no_and_default_return_is_no', ()),
        ('test_dialog_hidden_until_final_geometry_set_once', ('msgbox',)),
        ('test_dialog_hidden_until_final_geometry_set_once', ('askstring',)),
        ('test_standard_askyesno_uses_yes_no_buttons', ()),
    ]
    for name, extra in calls:
        fn = getattr(mod, name)
        mp = pytest.MonkeyPatch()
        try:
            with pytest.raises(pytest.skip.Exception):
                fn(mp, *extra)
        finally:
            mp.undo()


# ---------------------------------------------------------------------------
# A72-2：本地化短消息在所有语言下均不被通用提示吞掉
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('lang', ['zh', 'en', 'fr', 'ru', 'es', 'ar'])
def test_r72_2_format_write_error_keeps_localized_reasons(lang):
    from utils import i18n
    import utils.exif_utils as eu

    i18n.load_lang(lang)
    try:
        for key in ('文件不存在', '失败', '操作被取消', 'osascript 执行失败',
                    '未找到垃圾箱工具（需要安装 gio 或 trash-put）'):
            msg = i18n._(key)
            assert eu.format_write_error(Exception(msg)) == msg, (lang, key)
            assert eu.format_write_error(Exception(msg), action='read') == msg

        for prefix_key, tail in (('执行失败: ', 'gio'),
                                 ('错误码: ', '2'),
                                 ('文件已被移动或删除: ', 'a.jpg')):
            msg = i18n._(prefix_key) + tail
            assert eu.format_write_error(Exception(msg)) == msg, (lang, msg)

        unsupported = i18n._('暂不支持写入') + ' .WAV ' + i18n._('文件格式')
        assert eu.format_write_error(Exception(unsupported)) == unsupported

        # 原始英文错误/无信息量文本仍必须回退为通用本地化提示
        generic = i18n._('写入失败（详情见日志）')
        assert eu.format_write_error(Exception('Error creating file')) == generic
        assert eu.format_write_error(
            Exception('Error creating file: /tmp/x.jpg_exiftool_tmp - /tmp/x.jpg')
        ) == generic
        assert eu.format_write_error(Exception('x')) == generic
        assert eu.format_write_error(Exception('x'), action='read') == i18n._(
            '读取失败（详情见日志）')
    finally:
        i18n.load_lang('zh')


def test_r72_2_failure_detail_lines_keep_reason_in_english():
    from utils import i18n
    import ui.results_window as rw
    import ui.date_tab as dt

    i18n.load_lang('en')
    try:
        missing = i18n._('文件不存在')
        assert rw.ResultsWindow._failure_detail_lines([('p.jpg', missing)]) == [
            'p.jpg - ' + missing]
        failed = i18n._('失败')
        assert dt.DateTab._failure_detail_lines([('q.jpg', failed)]) == [
            'q.jpg - ' + failed]
        unsupported = i18n._('暂不支持写入') + ' .WAV ' + i18n._('文件格式')
        assert rw.ResultsWindow._failure_detail_lines(
            [('r.wav', unsupported)]) == ['r.wav - ' + unsupported]
    finally:
        i18n.load_lang('zh')


# ---------------------------------------------------------------------------
# A72-3：Windows 只读文件永久删除重试
# ---------------------------------------------------------------------------

def test_r72_3_windows_readonly_retried_after_chmod(tmp_path, monkeypatch):
    import utils.recycle_bin as rb

    f = tmp_path / 'readonly.jpg'
    f.write_bytes(b'x')
    calls = []
    real_remove = os.remove

    def fake_remove(p):
        calls.append(str(p))
        if len(calls) == 1:
            raise PermissionError(13, 'Permission denied', str(p))
        return real_remove(p)

    chmods = []
    monkeypatch.setattr(rb.platform, 'system', lambda: 'Windows')
    monkeypatch.setattr(rb.os, 'remove', fake_remove)
    monkeypatch.setattr(rb.os, 'chmod',
                        lambda p, m: chmods.append((str(p), m)))

    n, failed = rb.delete_files_permanently([str(f)])
    assert n == 1 and failed == []
    assert chmods == [(str(f), stat.S_IWRITE)]
    assert len(calls) == 2
    assert not f.exists()


def test_r72_3_windows_readonly_retry_failure_reported(tmp_path, monkeypatch):
    import utils.recycle_bin as rb

    f = tmp_path / 'locked.jpg'
    f.write_bytes(b'x')

    def fake_remove(p):
        raise PermissionError(13, 'Permission denied', str(p))

    chmods = []
    monkeypatch.setattr(rb.platform, 'system', lambda: 'Windows')
    monkeypatch.setattr(rb.os, 'remove', fake_remove)
    monkeypatch.setattr(rb.os, 'chmod',
                        lambda p, m: chmods.append((str(p), m)))

    n, failed = rb.delete_files_permanently([str(f)])
    assert n == 0 and len(failed) == 1
    assert failed[0][0] == str(f) and 'Permission denied' in failed[0][1]
    assert chmods == [(str(f), stat.S_IWRITE)]
    assert f.exists()


def test_r72_3_posix_permission_error_does_not_chmod(tmp_path, monkeypatch):
    import utils.recycle_bin as rb

    f = tmp_path / 'locked.jpg'
    f.write_bytes(b'x')
    chmods = []
    monkeypatch.setattr(rb.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(rb.os, 'remove',
                        lambda p: (_ for _ in ()).throw(
                            PermissionError(13, 'Permission denied', str(p))))
    monkeypatch.setattr(rb.os, 'chmod',
                        lambda p, m: chmods.append((str(p), m)))

    n, failed = rb.delete_files_permanently([str(f)])
    assert n == 0 and len(failed) == 1
    assert chmods == []


# ---------------------------------------------------------------------------
# A72-4：macOS AppleLanguages 遍历全部候选
# ---------------------------------------------------------------------------

def _fake_mac_defaults(monkeypatch, stdout):
    from utils import i18n

    monkeypatch.setattr(i18n.locale, 'getlocale', lambda *a, **k: (None, None))
    monkeypatch.setattr(i18n.sys, 'platform', 'darwin')
    for var in ('LC_ALL', 'LC_MESSAGES', 'LANG', 'LANGUAGE'):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(
        sys.modules['subprocess'], 'run',
        lambda *a, **k: SimpleNamespace(returncode=0, stdout=stdout))


def test_r72_4_macos_prefers_first_supported_language(monkeypatch):
    from utils import i18n

    _fake_mac_defaults(
        monkeypatch, '(\n    "de-DE",\n    "zh-Hans-CN",\n    "en-US"\n)\n')
    assert i18n._detect_system_lang() == 'zh'


def test_r72_4_macos_all_unsupported_falls_back_to_english(monkeypatch):
    from utils import i18n

    _fake_mac_defaults(monkeypatch, '(\n    "ja-JP",\n    "ko-KR"\n)\n')
    assert i18n._detect_system_lang() == 'en'


def test_r72_4_macos_underscore_locale_and_second_candidate(monkeypatch):
    from utils import i18n

    _fake_mac_defaults(monkeypatch, '(\n    "pt_BR",\n    "fr_FR"\n)\n')
    assert i18n._detect_system_lang() == 'fr'


# ---------------------------------------------------------------------------
# A72-5：语言切换重译已打开的结果窗口与幻灯片窗口
# ---------------------------------------------------------------------------

def test_r72_5_retranslate_open_result_and_slideshow_windows(monkeypatch):
    tk = pytest.importorskip('tkinter')
    try:
        root = tk.Tk()
        root.withdraw()
    except Exception as exc:
        pytest.skip(f'无可用图形显示环境: {exc!r}')

    from datetime import datetime
    from utils import i18n
    import ui.results_window as rw
    import ui.slideshow as sw

    monkeypatch.setattr(sw.SlideshowWindow, '_start_load',
                        lambda self, *a, **k: None)
    monkeypatch.setattr(sw.SlideshowWindow, '_poll_loaded', lambda self: None)

    item = SimpleNamespace(
        path='/tmp/a.jpg', filename='a.jpg',
        dt=datetime(2020, 1, 1, 10, 0, 0),
        latitude=31.0, longitude=121.0, altitude=None, file_size=2048)
    app = SimpleNamespace(
        root=root, a=[item], b=[], gps_data=[], lock=threading.Lock(),
        initial_a_count=1, initial_b_count=0, updated_count=0)
    geo_tab = SimpleNamespace(app=app, result_window=None)

    i18n.load_lang('zh')
    win = None
    slide = None
    try:
        win = rw.ResultsWindow(geo_tab)
        slide = sw.SlideshowWindow(root, ['/tmp/a.jpg'], 0)
        tree = win._tab_trees['with_location']
        assert win.window.title() == i18n._('处理结果详情')
        assert tree.heading('filename')['text'] == '文件名'
        assert win.progress_label.cget('text') == '就绪'
        assert slide.window.title().startswith('按顺序播放')

        # 模拟主窗口 _switch_lang 切到英文后调用重译入口
        i18n.load_lang('en')
        rw.retranslate_open_result_windows()
        sw.retranslate_open_slideshow_windows()

        assert win.window.title() == 'Processing Results'
        assert win.notebook.tab(0, 'text').startswith('Has Location')
        assert win.notebook.tab(1, 'text').startswith('No Location')
        assert win.notebook.tab(
            win._tab_indices['stats'], 'text') == 'Statistics'
        assert tree.heading('filename')['text'] == 'Filename'
        assert tree.heading('time')['text'] == 'Time Taken'
        assert win.progress_label.cget('text') == 'Ready'
        # 搜索控件与选项同步重译
        texts = []
        for w in win._static_texts:
            try:
                texts.append(w[0].cget('text'))
            except Exception:
                pass
        assert 'Search:' in texts and 'Filename' in texts

        assert slide.window.title().startswith('Play in order')
        assert 'Switch' in slide._hint_var.get()
    finally:
        try:
            if slide is not None:
                slide.close()
        except Exception:
            pass
        try:
            if win is not None:
                win.window.destroy()
        except Exception:
            pass
        try:
            root.destroy()
        except Exception:
            pass
        i18n.load_lang('zh')


def test_r72_5_switch_lang_invokes_window_retranslate(monkeypatch):
    import ui.main_window as mw
    import ui.results_window as rw
    import ui.slideshow as sw

    calls = []
    monkeypatch.setattr(mw, 'set_language', lambda code: calls.append(('set', code)))
    monkeypatch.setattr(rw, 'retranslate_open_result_windows',
                        lambda: calls.append(('results', None)))
    monkeypatch.setattr(sw, 'retranslate_open_slideshow_windows',
                        lambda: calls.append(('slideshow', None)))

    class _Var:
        def __init__(self):
            self.values = []

        def set(self, v):
            self.values.append(v)

    class _Notebook:
        def tab(self, *a, **k):
            pass

        def index(self, *a, **k):
            return 0

        def select(self):
            return 0

    class _Root:
        def title(self, *a, **k):
            pass

        def winfo_height(self):
            return 600

        def winfo_x(self):
            return 0

        def winfo_y(self):
            return 0

        def geometry(self, *a, **k):
            pass

    class _Menu:
        def entryconfig(self, *a, **k):
            pass

    class _Tab:
        def rebuild_ui(self):
            calls.append(('rebuild', None))

    obj = mw.MainWindow.__new__(mw.MainWindow)
    obj.lock = threading.Lock()
    obj.is_processing = False
    obj._lang_vars = {'zh': _Var(), 'en': _Var()}
    obj.root = _Root()
    obj.notebook = _Notebook()
    obj._menubar = _Menu()
    obj._lang_menu_idx = 0
    obj.geo_tab = _Tab()
    obj.date_tab = _Tab()
    obj._calc_tab_width = lambda idx: 800

    obj._switch_lang('en')

    assert ('set', 'en') in calls
    assert ('results', None) in calls
    assert ('slideshow', None) in calls
    # 重译发生在主窗口两标签页 rebuild 之后
    rebuild_idx = max(i for i, c in enumerate(calls) if c[0] == 'rebuild')
    assert calls.index(('results', None)) > rebuild_idx
    assert calls.index(('slideshow', None)) > rebuild_idx


# ---------------------------------------------------------------------------
# A72-6：永久删除确认文案与语言包
# ---------------------------------------------------------------------------

NEW_TITLE_KEY = '永久删除（不可恢复）'
NEW_BODY_KEY = '是否永久删除？删除后无法从回收站恢复。'


def test_r72_6_locales_updated_and_old_key_removed():
    for lang in ('zh', 'en', 'fr', 'ru', 'es', 'ar'):
        path = os.path.join(ROOT, 'locales', lang + '.json')
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
        assert len(data) == 629, (lang, len(data))
        assert '是否直接删除？' not in data, lang
        assert data.get(NEW_TITLE_KEY), (lang, 'title')
        assert data.get(NEW_BODY_KEY), (lang, 'body')
    with open(os.path.join(ROOT, 'locales', 'zh.json'), encoding='utf-8') as f:
        zh = json.load(f)
    assert zh[NEW_TITLE_KEY] == NEW_TITLE_KEY
    assert zh[NEW_BODY_KEY] == NEW_BODY_KEY


def test_r72_6_direct_delete_prompt_uses_irreversible_wording(
        monkeypatch, tmp_path):
    import ui.results_window as rw

    f = tmp_path / 'a.jpg'
    f.write_bytes(b'x')
    item = SimpleNamespace(path=str(f))
    app = SimpleNamespace(
        lock=threading.Lock(), is_processing=True, a=[item], b=[],
        acquire_processing=lambda: False, release_processing=lambda: None,
        post_to_ui=lambda cb: cb(), register_thread=lambda t: None)
    obj = rw.ResultsWindow.__new__(rw.ResultsWindow)
    obj.app = app
    obj.window = SimpleNamespace(winfo_exists=lambda: True,
                                 after=lambda delay, fn: fn())
    obj.progress_label = SimpleNamespace(config=lambda **k: None)
    obj.progress_bar = {}
    obj.refresh = lambda: None
    captured = {}
    monkeypatch.setattr(rw.messagebox, 'showwarning',
                        lambda *a, **k: None)
    monkeypatch.setattr(
        rw.messagebox, 'askyesno_labels',
        lambda title, body, yes, no, **kw: captured.update(
            title=title, body=body, yes=yes, no=no, kw=kw) or False,
        raising=False)

    obj._apply_delete_results([item], 0, [(str(f), 'no trash')], [str(f)])

    assert captured['title'] == NEW_TITLE_KEY
    assert captured['body'].endswith(NEW_BODY_KEY)
    assert captured['yes'] == '是' and captured['no'] == '否'
    assert captured['kw'].get('default_yes') is False


def test_r72_6_date_tab_direct_delete_prompt_uses_irreversible_wording(
        monkeypatch, tmp_path):
    import ui.date_tab as dt

    f = tmp_path / 'a.jpg'
    f.write_bytes(b'x')
    prompts = []
    tab = dt.DateTab.__new__(dt.DateTab)
    app = SimpleNamespace(is_processing=True, _closing=False,
                          root=SimpleNamespace(winfo_exists=lambda: True),
                          acquire_processing=lambda: False,
                          release_processing=lambda: None)
    tab.app = app
    tab.files_to_process = [{'path': str(f)}]
    tab.date_tree = SimpleNamespace(get_children=lambda: [], delete=lambda i: None)
    tab.status_var = SimpleNamespace(set=lambda v: None, get=lambda: '')
    tab._append_log = lambda s, *a, **k: None
    tab._update_preview = lambda *a, **k: None
    tab._pulse_progress = lambda *a, **k: None
    tab._remove_paths_from_list_and_tree = lambda paths: None
    monkeypatch.setattr(dt.messagebox, 'showwarning',
                        lambda *a, **k: None)
    monkeypatch.setattr(
        dt.messagebox, 'askyesno_labels',
        lambda *a, **k: prompts.append((a, k)) or False, raising=False)

    tab._apply_delete_results(0, [(str(f), 'no trash')], [str(f)])

    assert len(prompts) == 1
    args, kw = prompts[0]
    assert args[0] == NEW_TITLE_KEY
    assert args[1].endswith(NEW_BODY_KEY)
    assert args[2] == '是' and args[3] == '否'
    assert kw.get('default_yes') is False


def test_r72_6_trash_test_docstring_matches_buttons():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        'test_trash_fallback_direct_delete.py')
    with open(path, encoding='utf-8') as f:
        first = f.readline()
    assert '是' in first and '否' in first
    assert '确定' not in first


# ---------------------------------------------------------------------------
# 观察项：_remove_missing_from_sequence 不虚报删除数量
# ---------------------------------------------------------------------------

def test_r72_obs_results_remove_missing_does_not_false_report(monkeypatch):
    import ui.results_window as rw

    class _App:
        def __init__(self):
            self.lock = threading.Lock()
            self.a = []
            self.b = []

    app = _App()
    obj = rw.ResultsWindow.__new__(rw.ResultsWindow)
    obj.app = app
    obj.window = SimpleNamespace(winfo_exists=lambda: True,
                                 after=lambda delay, fn: fn())
    obj.progress_label = SimpleNamespace(config=lambda **k: None)
    obj.progress_bar = {}
    obj.refresh = lambda: None
    texts = []
    monkeypatch.setattr(rw, 'pulse_progress',
                        lambda w, bar, lbl, text: texts.append(text))

    obj._remove_missing_from_sequence(['/no/such/file.jpg'])

    assert texts == []


def test_r72_obs_date_tab_remove_missing_does_not_false_report():
    import ui.date_tab as dt

    class _Var:
        def __init__(self):
            self.value = ''

        def get(self):
            return self.value

        def set(self, v):
            self.value = v

    tab = dt.DateTab.__new__(dt.DateTab)
    tab.files_to_process = []
    tab.status_var = _Var()
    logs = []
    tab._append_log = lambda s, *a, **k: logs.append(s)
    tab._update_preview = lambda *a, **k: None
    tab._pulse_progress = lambda *a, **k: None
    tab._remove_paths_from_list_and_tree = lambda paths: None

    tab._remove_missing_from_sequence(['/no/such/file.jpg'])

    assert tab.status_var.get() == ''
    assert logs == []
