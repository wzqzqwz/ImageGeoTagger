"""macOS 原生应用菜单本地化。

Tk/Aqua 自动创建的 About、Preferences、Services、Hide、Quit 等菜单项
不走程序的 tk.Menu 文案。这里按 AppKit action selector 识别菜单项并只修改
标题，保留原有 action、target、快捷键、启用状态和系统服务子菜单。
本模块不主动导入 AppKit，也不创建事件循环，便于跨平台导入和测试。
"""


_ACTION_LABEL_KEYS = {
    'orderFrontStandardAboutPanel:': '关于 {app}',
    'preferences:': '偏好设置…',
    'orderFrontPreferencesPanel:': '偏好设置…',
    'submenuAction:': '服务',
    'hide:': '隐藏 {app}',
    'hideOtherApplications:': '隐藏其他应用程序',
    'unhideAllApplications:': '全部显示',
    'terminate:': '退出 {app}',
}


def localize_application_menu(ns_application, app_name, translate):
    """将 NSApplication 首个应用菜单翻译为当前程序语言。

    Args:
        ns_application: 已初始化的 NSApplication（须在 Tk 根窗口创建后获取）。
        app_name: 应用显示名，用于 About/Hide/Quit 标题。
        translate: 与 utils.i18n._ 一致的单参数翻译函数。

    Returns:
        bool: 找到并处理应用菜单时返回 True；原生菜单尚未就绪时返回 False。
    """
    main_menu = ns_application.mainMenu()
    if main_menu is None or main_menu.numberOfItems() < 1:
        return False
    app_menu = main_menu.itemAtIndex_(0).submenu()
    if app_menu is None:
        return False

    for item in list(app_menu.itemArray()):
        action = item.action()
        selector = str(action) if action is not None else ''
        key = _ACTION_LABEL_KEYS.get(selector)
        if key is None:
            continue
        item.setTitle_(translate(key).format(app=app_name))
        if selector == 'submenuAction:':
            services_menu = item.submenu()
            if services_menu is not None:
                services_menu.setTitle_(translate(key).format(app=app_name))
    return True
