"""macOS 原生文件夹选择对话框（通过 PyObjC 直接调用 NSOpenPanel）

tkinter.filedialog.askdirectory 在 macOS 上弹出的系统对话框按钮固定英文
（Tk 8.6 未正确本地化 NSOpenPanel），不跟随系统语言。这里绕过 Tk，直接
通过 PyObjC 调用 NSOpenPanel——其按钮/侧边栏由 AppKit 按系统语言本地化，
中文系统显示「选取/取消」。仅在 macOS 生效，其它平台回退 tkinter.filedialog。
"""

import os
import sys

from utils.i18n import _


def _tk_fallback(parent=None, initialdir=None, title=None):
    from tkinter import filedialog
    return filedialog.askdirectory(parent=parent, initialdir=initialdir, title=title)


def askdirectory(parent=None, initialdir=None, title=None):
    """弹出系统原生文件夹选择窗口，返回选中路径，取消返回空字符串

    parent 仅在非 macOS 的 tkinter 回退路径使用（让对话框置顶到父窗口）；
    macOS 的 NSOpenPanel 为系统模态，无需 parent。
    """
    if sys.platform != 'darwin':
        return _tk_fallback(parent=parent, initialdir=initialdir, title=title)

    try:
        import objc  # noqa: F401
        from AppKit import NSOpenPanel, NSURL
    except ImportError:
        # PyObjC 不可用（如精简环境）时回退 tkinter
        return _tk_fallback(initialdir=initialdir, title=title)

    panel = NSOpenPanel.openPanel()
    panel.setCanChooseDirectories_(True)
    panel.setCanChooseFiles_(False)
    panel.setAllowsMultipleSelection_(False)
    panel.setCanCreateDirectories_(True)
    panel.setResolvesAliases_(True)
    if title:
        panel.setMessage_(title)
    if initialdir and os.path.isdir(initialdir):
        panel.setDirectoryURL_(NSURL.fileURLWithPath_(initialdir))

    # runModal 返回 1(NSModalResponseOK) 表示用户点击了「选取」
    if panel.runModal():
        urls = panel.URLs()
        if urls and len(urls) > 0:
            return urls[0].path()
    return ""
