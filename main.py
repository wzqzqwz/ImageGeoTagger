"""主入口模块 - 应用程序启动入口

负责初始化 tkinter 根窗口、设置窗口图标、处理窗口关闭事件，
以及捕获启动时的异常并显示错误信息。
"""

import tkinter as tk
from ui import custom_msgbox as messagebox
import os
import platform
import traceback

# 拖拽支持库，允许用户拖拽文件夹到窗口中
try:
    from tkinterdnd2 import TkinterDnD
    _HAS_DND = True
except ImportError:
    _HAS_DND = False
    TkinterDnD = None
from ui.main_window import MainWindow
from utils.platform_utils import hide_console_window, get_app_dir
from utils.i18n import _, load_lang
from utils.logging_utils import setup_logging, log_exc, log_warning
from utils.cleanup_utils import purge_backup_cache_async

# macOS 打包版 .app 的 bundle identifier，须与 ImageGeoTagger.spec 中
# EXE(bundle_identifier=...) 保持一致；不一致时系统对话框语言跟随失效。
_MACOS_BUNDLE_ID = 'com.imagegeotagger.app'


def _apply_macos_system_dialog_language():
    """让 macOS 系统对话框（NSOpenPanel/NSAlert 等）跟随程序语言

    macOS 系统对话框（如 ui.native_dialog 通过 PyObjC 调用的 NSOpenPanel）
    的按钮与侧边栏文字由「应用的 AppleLanguages 偏好」决定，与程序界面语言
    无关。当系统语言与程序语言不一致时（如英文系统 + 中文界面），需在
    NSApplication 初始化（首次创建 Tk 窗口）之前写入该偏好才能生效，
    故必须在 tk.Tk() 之前调用。仅在 macOS 上执行。
    """
    if platform.system() != 'Darwin':
        return
    try:
        load_lang()
        from utils.i18n import get_language
        lang = get_language()
        apple_lang = {
            'zh': 'zh-Hans', 'en': 'en', 'fr': 'fr',
            'ru': 'ru', 'es': 'es', 'ar': 'ar',
        }.get(lang, 'en')
        import subprocess
        result = subprocess.run(
            ['defaults', 'write', _MACOS_BUNDLE_ID,
             'AppleLanguages', '-array', apple_lang],
            check=False, timeout=5,
            capture_output=True, text=True, errors='replace')
        if result.returncode != 0:
            # 写入失败（如 bundle id 不匹配）时系统对话框仍会按系统语言显示，
            # 记录日志便于排查，但不阻断启动
            log_warning(
                f"macOS 系统对话框语言偏好写入失败(退出码 {result.returncode}): "
                + (result.stderr or '').strip())
    except Exception:
        log_exc()


def _tk_callback_exception(exc, val, tb):
    """Tk 回调未捕获异常写入应用日志

    Tk 默认把回调异常 print 到 stderr；打包版隐藏控制台（console=False）时
    sys.stderr 为 None，异常会被完全吞掉，用户点击后无反应且日志无记录。
    统一转写进 imagegeotagger.log 便于排查（同时保留 stderr 输出）。
    """
    try:
        from utils.logging_utils import get_logger
        get_logger().error(
            'Tk 回调异常 | %s',
            ''.join(traceback.format_exception(exc, val, tb)).rstrip())
    except Exception:
        pass


def main():
    """应用程序主入口函数"""
    # 隐藏 Windows 控制台窗口（对于打包后的 exe 程序）
    hide_console_window()
    # 初始化文件日志（打包版隐藏控制台后异常仍可写入程序目录/.imagegeotagger/ 排查）
    setup_logging()
    # 后台清理陈旧的写前备份缓存（程序所在目录/backups 与程序数据目录/backups）
    purge_backup_cache_async()

    root = None
    try:
        # 让 macOS 系统对话框跟随程序语言（须在创建 Tk 根窗口前执行）
        _apply_macos_system_dialog_language()

        # 创建支持拖拽的 Tk 根窗口（先隐藏避免闪现）
        root = None
        if _HAS_DND:
            try:
                root = TkinterDnD.Tk()
            except Exception:
                # tkinterdnd2 原生库（tkdnd）在 Tk() 创建期才加载，异常架构或
                # 打包漏带 tkdnd 时会抛 RuntimeError：降级为普通 Tk（仅无拖放），
                # 而不是让整个应用启动失败
                log_exc('tkinterdnd2 原生库加载失败，回退普通 Tk（无拖放）')
                root = None
        if root is None:
            root = tk.Tk()
        root.withdraw()
        # 接管 Tk 回调异常（须在创建任何界面/回调之前设置）
        root.report_callback_exception = _tk_callback_exception

        # 尝试设置窗口图标
        # 先尝试 .ico 格式（Windows 原生），再尝试 .png 格式
        try:
            app_dir = get_app_dir()
            icon_ico = os.path.join(app_dir, 'icon.ico')
            # PNG 图标存放在 icons/ 子目录（Windows 图标是 .ico，Linux 等平台使用 .png）
            icon_png = os.path.join(app_dir, 'icons', 'icon.png')
            if not os.path.isfile(icon_png):
                icon_png = os.path.join(app_dir, 'icon.png')
            if platform.system() == "Windows" and os.path.isfile(icon_ico):
                root.iconbitmap(icon_ico)
            if os.path.isfile(icon_png):
                root._icon_photo = tk.PhotoImage(file=icon_png)
                root.iconphoto(True, root._icon_photo)
        except Exception:
            log_exc()

        MainWindow(root)

        root.mainloop()

    except Exception as e:
        # 如果启动失败，先落日志再显示错误信息
        # （打包版隐藏控制台，日志是唯一的排查途径；
        # 原来只在 messagebox 自身失败时才记日志，且记的是弹窗异常而非根因）
        log_exc()
        try:
            load_lang()
            messagebox.showerror(_("启动错误"), _("应用程序启动失败:\n") + str(e), parent=root)
        except Exception:
            log_exc()


if __name__ == "__main__":
    main()
