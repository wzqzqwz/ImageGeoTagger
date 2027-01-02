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
    app_menu = _FakeMenu([preferences])
    main = _FakeMenu([_FakeMenuItem(submenu=app_menu)])
    app = _FakeApplication(main)

    mm.localize_application_menu(app, 'ImageGeoTagger', _translations('en'))
    assert preferences.title() == 'Preferences…'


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
