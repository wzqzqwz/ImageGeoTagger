"""主入口模块 - 应用程序启动入口

负责初始化 tkinter 根窗口、设置窗口图标、处理窗口关闭事件，
以及捕获启动时的异常并显示错误信息。
"""

import tkinter as tk
from ui import custom_msgbox as messagebox
import os
import platform
import shutil
import sys
import time
import traceback

# 拖拽支持库，允许用户拖拽文件夹到窗口中
try:
    from tkinterdnd2 import TkinterDnD
    _HAS_DND = True
except ImportError:
    _HAS_DND = False
    TkinterDnD = None
from ui.main_window import MainWindow
from utils.platform_utils import hide_console_window, get_app_dir, enable_dpi_awareness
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
            capture_output=True, text=True, errors='replace',
            stdin=subprocess.DEVNULL)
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


def _source_bundle_signature(src_app, src_info):
    """用于判断缓存的本地化 bundle 是否与当前 Python.app 对应的签名信息"""
    exe_name = src_info.get('CFBundleExecutable') or 'Python'
    pybin = os.path.join(src_app, 'Contents', 'MacOS', exe_name)
    st = os.stat(pybin)
    return {
        'src_app': os.path.abspath(src_app),
        'version': str(src_info.get('CFBundleVersion')
                       or src_info.get('CFBundleShortVersionString') or ''),
        'size': int(st.st_size),
        'mtime_ns': int(st.st_mtime_ns),
    }


def _macos_source_exec_argv(wrapper_python, script, argv):
    """构造重执行 argv：透传 orig_argv 中脚本参数之前的解释器 flags（如 -u/-W/-X）"""
    flags = []
    orig = getattr(sys, 'orig_argv', None)
    script_arg = argv[0] if argv else None
    if orig and len(orig) > 1 and script_arg:
        for i in range(1, len(orig)):
            if orig[i] == script_arg:
                flags = [str(x) for x in orig[1:i]]
                break
    return [wrapper_python] + flags + [script] + list(argv[1:])


def _pid_is_alive_windows(pid):
    """Windows 进程存活检测：调用 WinAPI 查询，绝不使用 os.kill。

    Windows 的 os.kill(pid, 0) 等价于 TerminateProcess（会结束目标进程），
    不能用于探活。这里用 OpenProcess + WaitForSingleObject 判断进程是否仍
    在运行；打不开句柄且错误为 ERROR_ACCESS_DENIED 时按存活处理（与 POSIX
    PermissionError 语义一致），其余异常保守返回 False。
    """
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    except Exception:
        return False
    try:
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        SYNCHRONIZE = 0x00100000
        WAIT_TIMEOUT = 0x00000102
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        kernel32.OpenProcess.argtypes = [
            wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.WaitForSingleObject.argtypes = [
            wintypes.HANDLE, wintypes.DWORD]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.GetExitCodeProcess.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, int(pid))
        if not handle:
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        try:
            res = kernel32.WaitForSingleObject(handle, 0)
            if res == WAIT_TIMEOUT:
                return True
            if res == 0:
                return False
            code = wintypes.DWORD(0)
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return False


def _pid_is_alive(pid):
    """判断本机进程是否存在（PermissionError 视为存在：进程在但无权发信号）"""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == 'nt':
        return _pid_is_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _cleanup_stale_macos_bundle_temps(cache_root):
    """清理源码 bundle 缓存目录中上次异常退出遗留的 .tmp/.old 临时项

    临时目录/文件名均以 ``.tmp<PID>`` / ``.old<PID>`` 结尾：若对应 PID 进程
    仍然存活，说明另一实例可能正在构建该副本，绝不能删除；无 PID 后缀的
    异常命名项仅在闲置超过 1 小时后清理，避免误删正在写入的文件。
    """
    try:
        names = os.listdir(cache_root)
    except OSError:
        return
    now = time.time()
    for name in names:
        if '.tmp' not in name and '.old' not in name:
            continue
        pid = None
        for tag in ('.tmp', '.old'):
            idx = name.rfind(tag)
            if idx >= 0:
                tail = name[idx + len(tag):]
                if tail.isdigit():
                    pid = int(tail)
                break
        p = os.path.join(cache_root, name)
        if pid is not None:
            if _pid_is_alive(pid):
                continue
        else:
            try:
                if now - os.path.getmtime(p) < 3600:
                    continue
            except OSError:
                continue
        if os.path.isdir(p) and not os.path.islink(p):
            shutil.rmtree(p, ignore_errors=True)
        else:
            try:
                os.remove(p)
            except OSError:
                pass


def _ensure_macos_localized_source_bundle():
    """源码运行时让 macOS 原生面板跟随本地化（与打包版一致）

    原生 NSOpenPanel 的按钮/侧边栏文字取决于主程序包 Info.plist 的
    CFBundleLocalizations。打包版已声明；源码运行时主包是 Python.app，
    其 Info.plist 只带英文，会出现英文/中英混排。这里把 Python.app 复制到
    程序数据目录、补上 CFBundleLocalizations 与 bundle id 并 ad-hoc 签名后
    重新执行当前脚本（环境变量防循环，保留解释器启动参数）。
    缓存副本记录源 Python.app 的版本/二进制大小与 mtime 签名，Python 升级
    或切换解释器后自动重建，避免长期复用过期解释器。失败时原进程继续启动。
    """
    if sys.platform != 'darwin' or getattr(sys, 'frozen', False):
        return
    if os.environ.get(_MACOS_SOURCE_BUNDLE_ENV) == '1':
        return
    if 'pytest' in sys.modules:
        return
    try:
        import json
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
        sig = _source_bundle_signature(src_app, info)
        from utils.app_paths import app_data_dir
        cache_root = os.path.join(app_data_dir(), 'macos_source_bundle')
        os.makedirs(cache_root, exist_ok=True)
        meta_path = os.path.join(cache_root, 'source_bundle_meta.json')
        # 仅清理异常退出遗留（所属进程已退出）的旧临时副本与 meta 临时文件，
        # 不动并发存活实例正在构建的 .tmp<PID> 目录
        _cleanup_stale_macos_bundle_temps(cache_root)
        dst_app = os.path.join(cache_root, 'ImageGeoTaggerSource.app')
        dst_plist = os.path.join(dst_app, 'Contents', 'Info.plist')
        cached_meta = None
        try:
            with open(meta_path, 'r', encoding='utf-8') as f:
                cached_meta = json.load(f)
        except Exception:
            cached_meta = None
        cache_valid = (
            cached_meta == sig
            and os.path.isfile(dst_plist)
            and os.path.isdir(os.path.join(dst_app, 'Contents', 'MacOS')))
        if not cache_valid:
            tmp_app = dst_app + f'.tmp{os.getpid()}'
            old_app = dst_app + f'.old{os.getpid()}'
            shutil.rmtree(tmp_app, ignore_errors=True)
            shutil.rmtree(old_app, ignore_errors=True)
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
                capture_output=True, text=True, timeout=30,
                errors='replace', stdin=subprocess.DEVNULL)
            if sign.returncode != 0:
                shutil.rmtree(tmp_app, ignore_errors=True)
                return
            # 签名成功后再原子替换目标（避免非空目录 rename 失败；失败可回滚旧包）
            moved_old = False
            if os.path.isdir(dst_app):
                try:
                    os.rename(dst_app, old_app)
                    moved_old = True
                except OSError:
                    moved_old = False
            try:
                os.rename(tmp_app, dst_app)
            except OSError:
                shutil.rmtree(tmp_app, ignore_errors=True)
                if moved_old and os.path.isdir(old_app) and not os.path.isdir(dst_app):
                    try:
                        os.rename(old_app, dst_app)
                    except OSError:
                        pass
                if not os.path.isfile(dst_plist):
                    shutil.rmtree(old_app, ignore_errors=True)
                    return
            shutil.rmtree(old_app, ignore_errors=True)
            # 元数据写在 .app 外部（写入包内 Content 会破坏 codesign 密封）
            tmp_meta = meta_path + f'.tmp{os.getpid()}'
            try:
                with open(tmp_meta, 'w', encoding='utf-8') as f:
                    json.dump(sig, f)
                os.replace(tmp_meta, meta_path)
            except Exception:
                try:
                    os.remove(tmp_meta)
                except OSError:
                    pass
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
        exec_argv = _macos_source_exec_argv(wrapper_python, script, sys.argv)
        os.execve(wrapper_python, exec_argv, env)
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
    # Windows 高缩放屏启用 DPI 感知（须在创建任何 Tk 根窗口/HWND 之前完成）
    enable_dpi_awareness()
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
