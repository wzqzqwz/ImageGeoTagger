"""主入口模块 - 应用程序启动入口

负责初始化 tkinter 根窗口、设置窗口图标、处理窗口关闭事件，
以及捕获启动时的异常并显示错误信息。
"""

import tkinter as tk
from ui import custom_msgbox as messagebox
import os
import platform
import sys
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


_MACOS_SOURCE_BUNDLE_ENV = 'IGT_MACOS_SOURCE_BUNDLE'


def _find_macos_app_bundle(path):
    """返回包含给定可执行路径的 .app 包路径，找不到返回 None"""
    p = os.path.abspath(path)
    while True:
        if p.endswith('.app') and os.path.isdir(os.path.join(p, 'Contents')):
            return p
        parent = os.path.dirname(p)
        if parent == p:
            return None
        p = parent


def _macos_source_app_bundle():
    """定位当前源码解释器对应的 Python.app 包（仅 macOS framework 构建）"""
    for candidate in (os.path.realpath(sys.executable), sys.executable):
        app = _find_macos_app_bundle(candidate)
        if app:
            return app
    framework_app = os.path.join(sys.prefix, 'Resources', 'Python.app')
    if os.path.isdir(os.path.join(framework_app, 'Contents')):
        return framework_app
    return None


def _ensure_macos_localized_source_bundle():
    """源码运行时让 macOS 原生面板跟随本地化（与打包版一致）

    原生 NSOpenPanel 的按钮/侧边栏文字取决于主程序包 Info.plist 的
    CFBundleLocalizations。打包版已声明；源码运行时主包是 Python.app，
    其 Info.plist 只带英文，会出现英文/中英混排。这里把 Python.app 复制到
    程序数据目录、补上 CFBundleLocalizations 与 bundle id 并 ad-hoc 签名后
    重新执行当前脚本（环境变量防循环）。失败时保持原进程继续启动。
    """
    if sys.platform != 'darwin' or getattr(sys, 'frozen', False):
        return
    if os.environ.get(_MACOS_SOURCE_BUNDLE_ENV) == '1':
        return
    if 'pytest' in sys.modules:
        return
    try:
        import plistlib
        import shutil
        import subprocess
        src_app = _macos_source_app_bundle()
        if not src_app:
            return
        src_plist = os.path.join(src_app, 'Contents', 'Info.plist')
        with open(src_plist, 'rb') as f:
            info = plistlib.load(f)
        if info.get('CFBundleLocalizations'):
            return
        from utils.app_paths import app_data_dir
        cache_root = os.path.join(app_data_dir(), 'macos_source_bundle')
        os.makedirs(cache_root, exist_ok=True)
        dst_app = os.path.join(cache_root, 'ImageGeoTaggerSource.app')
        dst_plist = os.path.join(dst_app, 'Contents', 'Info.plist')
        if not (os.path.isfile(dst_plist)
                and os.path.isdir(os.path.join(dst_app, 'Contents', 'MacOS'))):
            tmp_app = dst_app + f'.tmp{os.getpid()}'
            shutil.rmtree(tmp_app, ignore_errors=True)
            shutil.copytree(src_app, tmp_app, symlinks=True)
            tmp_plist = os.path.join(tmp_app, 'Contents', 'Info.plist')
            with open(tmp_plist, 'rb') as f:
                tmp_info = plistlib.load(f)
            tmp_info.update({
                'CFBundleIdentifier': _MACOS_BUNDLE_ID,
                'CFBundleName': 'ImageGeoTagger',
                'CFBundleDisplayName': 'ImageGeoTagger',
                'CFBundleLocalizations': ['zh_CN', 'en', 'fr', 'ru', 'es', 'ar'],
                'CFBundleDevelopmentRegion': 'zh_CN',
            })
            with open(tmp_plist, 'wb') as f:
                plistlib.dump(tmp_info, f)
            sign = subprocess.run(
                ['codesign', '--force', '--deep', '--sign', '-', tmp_app],
                capture_output=True, text=True, timeout=30)
            if sign.returncode != 0:
                shutil.rmtree(tmp_app, ignore_errors=True)
                return
            try:
                os.rename(tmp_app, dst_app)
            except OSError:
                # 并发启动时目标已由另一进程创建：复用目标，丢弃临时副本
                shutil.rmtree(tmp_app, ignore_errors=True)
                if not os.path.isfile(dst_plist):
                    return
        with open(dst_plist, 'rb') as f:
            dst_info = plistlib.load(f)
        exe_name = dst_info.get('CFBundleExecutable') or os.path.basename(sys.executable)
        wrapper_python = os.path.join(dst_app, 'Contents', 'MacOS', exe_name)
        if not os.path.isfile(wrapper_python):
            return
        script = sys.argv[0] if sys.argv and os.path.isfile(sys.argv[0]) else __file__
        script = os.path.abspath(script)
        env = os.environ.copy()
        env[_MACOS_SOURCE_BUNDLE_ENV] = '1'
        os.execve(wrapper_python, [wrapper_python, script] + sys.argv[1:], env)
    except Exception:
        try:
            log_exc()
        except Exception:
            pass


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
    # 源码运行 macOS 时切换到带本地化声明的 Python.app 副本，
    # 让原生 NSOpenPanel 按钮/侧边栏与打包版一样跟随本地化（失败不影响启动）
    _ensure_macos_localized_source_bundle()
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
