"""第七十九轮回归测试：macOS 原生应用菜单随程序语言本地化。

只使用轻量 NSMenu 替身，不创建 Tk/NSApplication，不弹出窗口。
"""

import json
from pathlib import Path

import pytest

from ui import macos_menu as mm


ROOT = Path(__file__).resolve().parent.parent
LANGS = ('zh', 'en', 'fr', 'ru', 'es', 'ar')


class _FakeMenuItem:
    def __init__(self, title='', action=None, submenu=None):
        self._title = title
        self._action = action
        self._submenu = submenu
        self.enabled = True

    def title(self):
        return self._title

    def setTitle_(self, title):
        self._title = title

    def action(self):
        return self._action

    def submenu(self):
        return self._submenu

    def isEnabled(self):
        return self.enabled


class _FakeMenu:
    def __init__(self, items=(), title=''):
        self._items = list(items)
        self._title = title

    def itemArray(self):
        return list(self._items)

    def numberOfItems(self):
        return len(self._items)

    def itemAtIndex_(self, index):
        return self._items[index]

    def title(self):
        return self._title

    def setTitle_(self, title):
        self._title = title


class _FakeApplication:
    def __init__(self, main_menu):
        self._main_menu = main_menu

    def mainMenu(self):
        return self._main_menu


def _app_with_standard_menu():
    services = _FakeMenu(title='Services')
    items = [
        _FakeMenuItem('About ImageGeoTagger', 'orderFrontStandardAboutPanel:'),
        _FakeMenuItem(),  # 分隔线
        _FakeMenuItem('Preferences…', 'preferences:'),
        _FakeMenuItem(),
        _FakeMenuItem('Services', 'submenuAction:', services),
        _FakeMenuItem(),
        _FakeMenuItem('Hide ImageGeoTagger', 'hide:'),
        _FakeMenuItem('Hide Others', 'hideOtherApplications:'),
        _FakeMenuItem('Show All', 'unhideAllApplications:'),
        _FakeMenuItem(),
        _FakeMenuItem('Quit ImageGeoTagger', 'terminate:'),
    ]
    app_menu = _FakeMenu(items)
    main_menu = _FakeMenu([_FakeMenuItem('ImageGeoTagger', submenu=app_menu)])
    return _FakeApplication(main_menu), app_menu, services


def _translations(lang):
    data = json.loads((ROOT / 'locales' / f'{lang}.json').read_text(encoding='utf-8'))
    return lambda key: data[key]


def test_r79_native_application_menu_uses_action_selectors_not_english_titles():
    app, menu, services = _app_with_standard_menu()
    original_actions = [item.action() for item in menu.itemArray()]
    original_enabled = [item.isEnabled() for item in menu.itemArray()]
    original_count = menu.numberOfItems()

    assert mm.localize_application_menu(app, 'ImageGeoTagger', _translations('zh'))

    assert [item.title() for item in menu.itemArray()] == [
        '关于 ImageGeoTagger', '', '偏好设置…', '', '服务', '',
        '隐藏 ImageGeoTagger', '隐藏其他应用程序', '全部显示', '',
        '退出 ImageGeoTagger',
    ]
    assert services.title() == '服务'
    assert [item.action() for item in menu.itemArray()] == original_actions
    assert [item.isEnabled() for item in menu.itemArray()] == original_enabled
    assert menu.numberOfItems() == original_count


@pytest.mark.parametrize('lang', LANGS)
def test_r79_menu_language_can_be_reapplied_without_duplicates(lang):
    app, menu, services = _app_with_standard_menu()
    translate = _translations(lang)

    assert mm.localize_application_menu(app, 'ImageGeoTagger', translate)
    first_titles = [item.title() for item in menu.itemArray()]
    # 同一语言重复应用（如 after_idle 与手动切换连续发生）必须幂等。
    assert mm.localize_application_menu(app, 'ImageGeoTagger', translate)
    assert [item.title() for item in menu.itemArray()] == first_titles
    assert menu.numberOfItems() == 11
    assert all('{app}' not in title for title in first_titles)
    assert first_titles[0] and first_titles[2] and services.title()


def test_r79_switching_language_replaces_existing_localized_titles():
    app, menu, _ = _app_with_standard_menu()
    mm.localize_application_menu(app, 'ImageGeoTagger', _translations('zh'))
    mm.localize_application_menu(app, 'ImageGeoTagger', _translations('fr'))

    titles = [item.title() for item in menu.itemArray()]
    assert titles[0] == 'À propos de ImageGeoTagger'
    assert titles[2] == 'Préférences…'
    assert titles[4] == 'Services'
    assert titles[6] == 'Masquer ImageGeoTagger'
    assert titles[7] == 'Masquer les autres'
    assert titles[8] == 'Tout afficher'
    assert titles[10] == 'Quitter ImageGeoTagger'


def test_r79_alternate_preferences_selector_is_localized():
    services = _FakeMenu(title='Services')
    preferences = _FakeMenuItem('Preferences…', 'orderFrontPreferencesPanel:')
    services_item = _FakeMenuItem('Services', 'submenuAction:', services)
    app_menu = _FakeMenu([preferences, services_item])
    main = _FakeMenu([_FakeMenuItem(submenu=app_menu)])
    app = _FakeApplication(main)

    assert mm.localize_application_menu(app, 'ImageGeoTagger', _translations('en'))
    assert preferences.title() == 'Preferences…'
    assert services_item.title() == 'Services'
    assert services.title() == 'Services'


def test_r79_missing_native_menu_is_safe_noop():
    assert not mm.localize_application_menu(
        _FakeApplication(None), 'ImageGeoTagger', _translations('zh'))
    app_menu = _FakeMenu([])
    no_top_submenu = _FakeMenu([_FakeMenuItem(submenu=None)])
    assert not mm.localize_application_menu(
        _FakeApplication(no_top_submenu), 'ImageGeoTagger', _translations('zh'))
    assert app_menu.numberOfItems() == 0


def test_r79_all_locale_packs_contain_seven_nonempty_menu_keys():
    packs = [json.loads((ROOT / 'locales' / f'{lang}.json').read_text(encoding='utf-8'))
             for lang in LANGS]
    assert len(packs[0]) == 629
    assert all(set(pack) == set(packs[0]) for pack in packs)
    for pack in packs:
        for key in mm._ACTION_LABEL_KEYS.values():
            assert pack[key].strip()


class _FakeTkVariable:
    def __init__(self, value=False):
        self.value = value


class _FakeTkMenu:
    def __init__(self, master=None, **kwargs):
        self.master = master
        self.kwargs = kwargs
        self.cascades = []
        self.checkbuttons = []

    def add_cascade(self, **kwargs):
        self.cascades.append(kwargs)

    def add_checkbutton(self, **kwargs):
        self.checkbuttons.append(kwargs)

    def index(self, what):
        assert what == 'end'
        return len(self.cascades) - 1


class _FakeMenuRoot:
    def __init__(self):
        self.menu = None
        self.idle_callbacks = []
        self.delayed_callbacks = []

    def config(self, **kwargs):
        self.menu = kwargs.get('menu')

    def after_idle(self, callback):
        self.idle_callbacks.append(callback)

    def after(self, delay, callback):
        self.delayed_callbacks.append((delay, callback))


def test_r79_main_window_schedules_early_and_late_native_menu_passes(monkeypatch):
    from ui import main_window as mw

    monkeypatch.setattr(mw.platform, 'system', lambda: 'Darwin')
    monkeypatch.setattr(mw.tk, 'Menu', _FakeTkMenu)
    monkeypatch.setattr(mw.tk, 'BooleanVar', _FakeTkVariable)
    window = mw.MainWindow.__new__(mw.MainWindow)
    window.root = _FakeMenuRoot()

    window._create_menu()

    assert window.root.idle_callbacks == [window._localize_macos_app_menu]
    assert window.root.delayed_callbacks == [
        (200, window._localize_macos_app_menu)]
    assert window.root.menu.cascades[0]['label'] == 'ImageGeoTagger'
    assert window.root.menu.cascades[0]['menu'].kwargs.get('name') == 'apple'


# ---------------------------------------------------------------------------
# O81-4：_switch_lang 联动重译菜单 + _localize_macos_app_menu 降级分支
# ---------------------------------------------------------------------------


class _FakeVar:
    def __init__(self):
        self.values = []

    def set(self, value):
        self.values.append(value)


class _FakeSwitchRoot:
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


class _FakeSwitchNotebook:
    def __init__(self):
        self.tab_texts = {}

    def tab(self, index, text=None):
        self.tab_texts[index] = text

    def select(self):
        return '.!notebook0'

    def index(self, _what):
        return 0


class _FakeSwitchMenubar:
    def __init__(self):
        self.entryconfigs = []

    def entryconfig(self, index, **kwargs):
        self.entryconfigs.append((index, kwargs))


class _FakeRebuildTab:
    def __init__(self):
        self.rebuilt = 0

    def rebuild_ui(self):
        self.rebuilt += 1


def _make_switch_window(mw):
    import threading
    from utils import i18n as i18n_mod

    window = mw.MainWindow.__new__(mw.MainWindow)
    window.lock = threading.Lock()
    window.is_processing = False
    current = i18n_mod.get_language()
    other = 'en' if current != 'en' else 'zh'
    window._lang_vars = {current: _FakeVar(), other: _FakeVar()}
    window.root = _FakeSwitchRoot()
    window.notebook = _FakeSwitchNotebook()
    window._menubar = _FakeSwitchMenubar()
    window._lang_menu_idx = 7
    window.geo_tab = _FakeRebuildTab()
    window.date_tab = _FakeRebuildTab()
    window._calc_tab_width = lambda idx: 640
    return window, current, other


def test_r79_switch_lang_relocalizes_native_menu(monkeypatch):
    from ui import main_window as mw
    from ui import results_window as rw
    from ui import slideshow as ss

    window, current, other = _make_switch_window(mw)
    calls = []
    window._localize_macos_app_menu = lambda: calls.append('localize')
    lang_state = {'lang': current}

    def _fake_set_language(code):
        calls.append(('set_language', code))
        lang_state['lang'] = code

    monkeypatch.setattr(mw, 'set_language', _fake_set_language)
    # 第八十四轮起 _switch_lang 以 get_language() 回填单选（语言包加载失败时
    # 保持实际生效语言），故 mock 的 set_language 需同步更新 get_language 结果
    monkeypatch.setattr(mw, 'get_language', lambda: lang_state['lang'])
    monkeypatch.setattr(
        rw, 'retranslate_open_result_windows',
        lambda: calls.append('results'))
    monkeypatch.setattr(
        ss, 'retranslate_open_slideshow_windows',
        lambda: calls.append('slideshow'))

    window._switch_lang(other)

    assert calls == [
        ('set_language', other), 'localize', 'results', 'slideshow']
    assert window._lang_vars[current].values == [False]
    assert window._lang_vars[other].values == [True]
    assert window.geo_tab.rebuilt == 1
    assert window.date_tab.rebuilt == 1
    assert window._menubar.entryconfigs == [(7, {'label': 'Language'})]
    assert window.root.geometry_value is not None


def test_r79_switch_lang_busy_does_not_relocalize(monkeypatch):
    from ui import main_window as mw

    window, current, other = _make_switch_window(mw)
    window.is_processing = True
    warnings = []
    monkeypatch.setattr(
        mw.messagebox, 'showwarning',
        lambda *a, **k: warnings.append((a, k)))
    invoked = []
    window._localize_macos_app_menu = lambda: invoked.append('localize')
    monkeypatch.setattr(
        mw, 'set_language', lambda code: invoked.append(('set_language', code)))

    window._switch_lang(other)

    assert len(warnings) == 1
    assert invoked == []
    assert window._lang_vars[current].values == [True]
    assert window._lang_vars[other].values == [False]
    assert window.geo_tab.rebuilt == 0
    assert window.date_tab.rebuilt == 0


def test_r79_localize_macos_app_menu_skips_non_darwin(monkeypatch):
    from ui import main_window as mw

    window = mw.MainWindow.__new__(mw.MainWindow)
    monkeypatch.setattr(mw.platform, 'system', lambda: 'Windows')
    called = []
    monkeypatch.setattr(
        mw, 'localize_application_menu',
        lambda *a, **k: called.append((a, k)) or True)

    assert window._localize_macos_app_menu() is False
    assert called == []


def test_r79_localize_macos_app_menu_appkit_import_error_degrades(monkeypatch):
    import sys
    import types
    from ui import main_window as mw

    window = mw.MainWindow.__new__(mw.MainWindow)
    monkeypatch.setattr(mw.platform, 'system', lambda: 'Darwin')

    class _PoisonAppKit(types.ModuleType):
        def __getattr__(self, name):
            raise RuntimeError('appkit unavailable: ' + name)

    monkeypatch.setitem(sys.modules, 'AppKit', _PoisonAppKit('AppKit'))
    errors = []
    monkeypatch.setattr(mw, 'log_exc', lambda: errors.append('logged'))

    assert window._localize_macos_app_menu() is False
    assert errors == ['logged']


def test_r79_localize_macos_app_menu_localize_failure_degrades(monkeypatch):
    import sys
    import types
    from ui import main_window as mw

    window = mw.MainWindow.__new__(mw.MainWindow)
    monkeypatch.setattr(mw.platform, 'system', lambda: 'Darwin')

    fake_app = object()

    class _FakeNSApplication:
        @staticmethod
        def sharedApplication():
            return fake_app

    fake_appkit = types.ModuleType('AppKit')
    fake_appkit.NSApplication = _FakeNSApplication
    monkeypatch.setitem(sys.modules, 'AppKit', fake_appkit)

    seen = []

    def _boom(app, app_name, translate):
        seen.append((app, app_name))
        raise RuntimeError('menu not ready')

    monkeypatch.setattr(mw, 'localize_application_menu', _boom)
    errors = []
    monkeypatch.setattr(mw, 'log_exc', lambda: errors.append('logged'))

    assert window._localize_macos_app_menu() is False
    assert seen == [(fake_app, 'ImageGeoTagger')]
    assert errors == ['logged']


def test_r79_localize_macos_app_menu_delegates_to_appkit(monkeypatch):
    import sys
    import types
    from ui import main_window as mw

    window = mw.MainWindow.__new__(mw.MainWindow)
    monkeypatch.setattr(mw.platform, 'system', lambda: 'Darwin')

    fake_app = object()

    class _FakeNSApplication:
        @staticmethod
        def sharedApplication():
            return fake_app

    fake_appkit = types.ModuleType('AppKit')
    fake_appkit.NSApplication = _FakeNSApplication
    monkeypatch.setitem(sys.modules, 'AppKit', fake_appkit)

    seen = []
    monkeypatch.setattr(
        mw, 'localize_application_menu',
        lambda app, app_name, translate: seen.append((app, app_name)) or True)

    assert window._localize_macos_app_menu() is True
    assert seen == [(fake_app, 'ImageGeoTagger')]
