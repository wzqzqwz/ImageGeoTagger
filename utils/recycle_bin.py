"""跨平台文件删除（移至回收站/垃圾箱）

提供在 Windows、macOS、Linux 上将文件移至回收站的功能。
删除的文件不会被永久删除，而是可以恢复。
"""

import os
import platform
import stat
import subprocess
import shutil
from pathlib import Path

from utils.i18n import _


def send_to_recycle_bin(file_paths):
    """将文件发送到回收站/垃圾箱（跨平台）

    Args:
        file_paths: 单个文件路径或路径列表

    Returns:
        tuple: (成功数, 失败列表[(文件名, 错误信息)])
    """
    if isinstance(file_paths, (str, Path)):
        file_paths = [str(file_paths)]
    else:
        file_paths = [str(p) for p in file_paths]

    success_count = 0
    failed = []
    system = platform.system()

    if system == "Windows":
        success_count, failed = _windows_recycle(file_paths)
    elif system == "Darwin":
        success_count, failed = _macos_trash(file_paths)
    else:
        success_count, failed = _linux_trash(file_paths)

    return success_count, failed


def _try_remove_windows_readonly(fp):
    """Windows 只读文件：清除只读属性后重试一次 os.remove。

    Windows 上 os.remove 删除带只读属性的文件会抛 PermissionError（与
    「文件被占用」同类）；用户已确认永久删除，先仅清除文件自身只读位
    （不递归、不改目录权限）重试一次。非 Windows 不自动改权限，避免在
    POSIX 上无谓改动失败文件的权限位。
    """
    if platform.system() != "Windows":
        return False
    try:
        os.chmod(fp, stat.S_IWRITE)
    except OSError:
        return False
    try:
        os.remove(fp)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def delete_files_permanently(file_paths):
    """永久删除文件（不经过回收站，不可恢复）

    仅在用户于「移至回收站失败」弹窗中明确确认永久删除后调用。
    只删除普通文件（``os.remove``），绝不递归删除目录；文件已不存在
    视为达成删除目标计入成功数。Windows 只读文件先清只读属性重试一次。

    Args:
        file_paths: 单个文件路径或路径列表

    Returns:
        tuple: (成功数, 失败列表[(文件路径, 错误信息)])
    """
    if isinstance(file_paths, (str, Path)):
        file_paths = [str(file_paths)]
    else:
        file_paths = [str(p) for p in file_paths]

    success_count = 0
    failed = []
    for fp in file_paths:
        try:
            os.remove(fp)
            success_count += 1
        except FileNotFoundError:
            success_count += 1
        except PermissionError as e:
            if _try_remove_windows_readonly(fp):
                success_count += 1
            else:
                failed.append((fp, str(e)))
        except Exception as e:
            failed.append((fp, str(e)))
    return success_count, failed


if platform.system() == "Windows":
    import ctypes
    from ctypes import wintypes

    class _SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR),
            ("pTo", wintypes.LPCWSTR),
            ("fFlags", ctypes.c_uint),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    _FO_DELETE = 0x0003
    _FOF_ALLOWUNDO = 0x0040
    _FOF_NOCONFIRMATION = 0x0010
    _FOF_SILENT = 0x0004
    _FOF_NOERRORUI = 0x0400


def _windows_recycle(file_paths):
    """Windows 回收站操作（通过 Windows Shell API）"""
    success_count = 0
    failed = []

    # SHFileOperation 在无 COM 初始化的线程中调用个别环境可能失败：
    # 官方推荐线程内 CoInitialize（失败可忽略，多数环境无需）
    co_initialized = False
    try:
        import ctypes as _ct
        # S_OK(0) 与 S_FALSE(1) 都表示 COM 已在当前线程成功初始化，
        # 按 COM 规则两者都需配对 CoUninitialize（仅 RPC_E_CHANGED_MODE 等失败不需）
        if _ct.windll.ole32.CoInitialize(None) in (0, 1):
            co_initialized = True
    except Exception:
        pass

    try:
        for fp in file_paths:
            if not os.path.exists(fp):
                failed.append((fp, _("文件不存在")))
                continue
            try:
                path_buf = fp + '\0\0'
                op = _SHFILEOPSTRUCTW()
                op.hwnd = None
                op.wFunc = _FO_DELETE
                op.pFrom = path_buf
                # _FOF_NOERRORUI：后台批量删除遇权限/占用错误时返回错误码交由
                # failed 列表反馈，不弹系统错误对话框打断用户或阻塞工作线程
                op.fFlags = (_FOF_ALLOWUNDO | _FOF_NOCONFIRMATION | _FOF_SILENT
                             | _FOF_NOERRORUI)
                result = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
                if result == 0 and not op.fAnyOperationsAborted:
                    success_count += 1
                else:
                    failed.append((fp, _("错误码: ") + str(result) if result else _("操作被取消")))
            except Exception as e:
                failed.append((fp, str(e)))
    finally:
        if co_initialized:
            try:
                ctypes.windll.ole32.CoUninitialize()
            except Exception:
                pass

    return success_count, failed


def _cocoa_error_trash_reason(err):
    """把 macOS Foundation NSError 按 code 映射为本地化可读原因（不直出英文长句）。

    常见 NSCocoaError 码：4=NSFileNoSuchFileError、513=NSFileWriteNoPermissionError、
    640=NSFileWriteOutOfSpaceError；未识别码返回本地化短文案「失败」，原始
    localizedDescription 与 code 只写入日志供排查。
    """
    code = None
    if err is not None:
        try:
            c = getattr(err, 'code', None)
            code = c() if callable(c) else c
        except Exception:
            code = None
    if code == 4:
        return _("文件不存在")
    if code == 513:
        return _("没有写入权限")
    if code == 640:
        return _("磁盘空间不足")
    desc = ''
    try:
        if err is not None:
            d = err.localizedDescription
            desc = str(d() if callable(d) else d)
    except Exception:
        pass
    try:
        from utils.logging_utils import log_warning
        log_warning(f"macOS 移至回收站失败 (NSCocoaError code={code}): {desc[:300]}")
    except Exception:
        pass
    return _("失败")


def _macos_trash(file_paths):
    """macOS 垃圾箱操作

    优先调用 Foundation（PyObjC）的 NSFileManager.trashItemAtURL:resultingItemURL:error:：
    这是系统级移入废纸篓 API，返回真实错误原因，不依赖 Finder 自动化授权。
    原先用 AppleScript ``(POSIX file "..." as POSIX file)`` 在 Finder 的 tell 块内
    会报 -1700「不能将 file 转换为 POSIX file」导致全部删除失败。
    PyObjC 不可用时回退到语法正确的 osascript（POSIX file 不再二次强制转换）。
    """
    success_count = 0
    failed = []

    fm = None
    NSURL = None
    try:
        from Foundation import NSFileManager, NSURL as _NSURL
        fm = NSFileManager.defaultManager()
        NSURL = _NSURL
    except Exception:
        fm = None

    for fp in file_paths:
        if not os.path.exists(fp):
            failed.append((fp, _("文件不存在")))
            continue
        posix_path = os.path.abspath(fp)

        if fm is not None:
            try:
                ok, _resulting, err = fm.trashItemAtURL_resultingItemURL_error_(
                    NSURL.fileURLWithPath_(posix_path), None, None)
                if ok or not os.path.exists(posix_path):
                    success_count += 1
                    continue
                failed.append((fp, _cocoa_error_trash_reason(err)))
            except Exception as e:
                failed.append((fp, str(e)))
            continue

        try:
            # AppleScript 字符串必须使用双引号（shlex.quote 的 POSIX 单引号会导致语法错误），
            # 需要转义路径中可能存在的双引号与反斜杠
            safe_path = posix_path.replace('\\', '\\\\').replace('"', '\\"')
            result = subprocess.run(
                ['osascript', '-e',
                 'tell application "Finder" to delete (POSIX file "' + safe_path + '")'],
                capture_output=True, text=True, timeout=15,
                errors='replace', encoding='utf-8',
                stdin=subprocess.DEVNULL
            )
            if result.returncode == 0 and not os.path.exists(posix_path):
                success_count += 1
            else:
                failed.append((fp, result.stderr.strip() or _("osascript 执行失败")))
        except Exception as e:
            failed.append((fp, str(e)))
    return success_count, failed


def _linux_trash(file_paths):
    """Linux 垃圾箱操作

    优先 gio trash（GNOME/gvfs），失败时回退 trash-put（trash-cli）：
    gio 在无 gvfs 守护进程、FAT/exFAT U 盘或部分网络挂载上会报
    「Unable to trash file」而 trash-put 仍可用，只按 which 选一个工具
    会导致整批失败。两个工具都不可用/都失败才报错，错误取最后一次失败原因。
    """
    tools = [name for name in ('gio', 'trash-put') if shutil.which(name)]

    success_count = 0
    failed = []
    for fp in file_paths:
        if not os.path.exists(fp):
            failed.append((fp, _("文件不存在")))
            continue
        if not tools:
            failed.append((fp, _("未找到垃圾箱工具（需要安装 gio 或 trash-put）")))
            continue
        last_err = ''
        trashed = False
        # 使用绝对路径传给外部命令：以 '-' 开头的相对文件名（如 -foo.jpg）
        # 若原样传入会被 gio/trash-put 解析成命令行选项而非目标文件
        fp_arg = os.path.abspath(fp)
        for cmd_name in tools:
            cmd = ['gio', 'trash', fp_arg] if cmd_name == 'gio' else ['trash-put', fp_arg]
            try:
                result = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=15,
                    errors='replace', encoding='utf-8',
                    stdin=subprocess.DEVNULL
                )
            except Exception as e:
                last_err = str(e)
                continue
            if result.returncode == 0:
                trashed = True
                break
            last_err = (result.stderr or '').strip() or (_("执行失败: ") + cmd_name)
        if trashed:
            success_count += 1
        else:
            failed.append((fp, last_err or _("失败")))
    return success_count, failed
