"""macOS 原生文件/文件夹选择对话框（通过 PyObjC 直接调用 NSOpenPanel）

tkinter.filedialog.askdirectory 在 macOS 上弹出的系统对话框按钮固定英文
（Tk 8.6 未正确本地化 NSOpenPanel），不跟随系统语言。这里绕过 Tk，直接
通过 PyObjC 调用 NSOpenPanel——其按钮/侧边栏由 AppKit 按系统语言本地化，
中文系统显示「选取/取消」。仅在 macOS 生效，其它平台回退 tkinter.filedialog。
"""

import os
import sys


def _tk_fallback(parent=None, initialdir=None, title=None):
    from tkinter import filedialog
    return filedialog.askdirectory(parent=parent, initialdir=initialdir, title=title)


def ask_path(parent=None, initialdir=None, title=None, file_extensions=None):
    """弹出系统原生选择窗口，可同时选择文件夹或指定后缀的文件。

    返回选中路径，取消返回空字符串。``file_extensions`` 为空/None 时仅允许
    选择文件夹；非 macOS 平台 tkinter 不支持文件夹与文件混合选择，回退为
    仅选择文件夹。
    """
    if sys.platform != 'darwin':
        return _tk_fallback(parent=parent, initialdir=initialdir, title=title)

    try:
        from AppKit import NSOpenPanel, NSURL
    except ImportError:
        # PyObjC 不可用（如精简环境）时回退 tkinter
        return _tk_fallback(initialdir=initialdir, title=title)

    exts = [str(e).lstrip('.').lower()
            for e in (file_extensions or ()) if str(e).strip()]
    panel = NSOpenPanel.openPanel()
    panel.setCanChooseDirectories_(True)
    panel.setCanChooseFiles_(bool(exts))
    if exts:
        # 仅允许选择指定后缀的文件，文件夹仍可浏览/选择
        try:
            panel.setAllowedFileTypes_(exts)
        except Exception:
            # 个别系统版本 API 不可用时退回不过滤（文件仍可选）
            pass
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


def askdirectory(parent=None, initialdir=None, title=None):
    """弹出系统原生文件夹选择窗口，返回选中路径，取消返回空字符串

    parent 仅在非 macOS 的 tkinter 回退路径使用（让对话框置顶到父窗口）；
    macOS 的 NSOpenPanel 为系统模态，无需 parent。
    """
    return ask_path(parent=parent, initialdir=initialdir, title=title)


def _parse_save_filetypes(filetypes, default_ext=''):
    """把 Tk 风格 [(标签, '*.ext'), ...] 规范化为 [(标签, '.ext'), ...]

    '所有文件' 的 '*.*'/'*' 记为 ''（不限制后缀）；无有效条目时用
    default_ext 兜底。保留顺序，最后一个用于全部文件。
    """
    entries = []
    for item in filetypes or ():
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        try:
            label, pattern = item[0], str(item[1]).strip()
        except Exception:
            continue
        ext = ''
        if pattern not in ('*', '*.*'):
            if (pattern.startswith('*.') and len(pattern) > 2
                    and '*' not in pattern[2:]):
                ext = '.' + pattern[2:].lower()
        entries.append((str(label), ext))
    if not entries and default_ext:
        ext = str(default_ext).lower()
        if ext and not ext.startswith('.'):
            ext = '.' + ext
        entries.append((ext, ext))
    return entries


def _ensure_extension(path, ext):
    """用户未输入后缀时补上当前所选格式的后缀（与 Tk defaultextension 一致）"""
    if path and ext and os.path.splitext(path)[1] == '':
        return path + ext
    return path


def _replace_known_extension(name, ext, entries):
    """切换保存格式时同步文件名后缀：仅替换已知格式后缀或补全无后缀名称"""
    if not (ext and name):
        return name
    base, old = os.path.splitext(name)
    known = {e.lower() for _, e in entries if e}
    if old == '' or old.lower() in known:
        return (base or name) + ext
    return name


def _tk_save_fallback(parent, title, defaultextension, filetypes, initialdir):
    from tkinter import filedialog
    kwargs = {
        'title': title,
        'defaultextension': defaultextension,
        'filetypes': filetypes,
        'parent': parent,
    }
    if initialdir:
        kwargs['initialdir'] = initialdir
    return filedialog.asksaveasfilename(**kwargs)


def _ask_save_native(title, defaultextension, filetypes, initialdir):
    """macOS 原生 NSSavePanel：格式下拉的「格式:」标签跟随程序语言

    Tk 8.6 自带的保存对话框（tk_getSaveFile）会插入硬编码英文「Format:」
    标签，与中文界面混排。这里直接用 NSSavePanel + 自建本地化格式下拉。
    """
    from utils.i18n import _
    from AppKit import (NSFont, NSMakeRect, NSPopUpButton, NSSavePanel,
                        NSTextField, NSURL, NSView)
    import objc  # noqa: F401  (PyObjC 动态子类需要)

    entries = _parse_save_filetypes(filetypes, defaultextension)
    panel = NSSavePanel.savePanel()
    panel.setCanCreateDirectories_(True)
    panel.setExtensionHidden_(False)
    if title:
        panel.setMessage_(title)
    if initialdir and os.path.isdir(initialdir):
        panel.setDirectoryURL_(NSURL.fileURLWithPath_(initialdir))

    def _set_allowed(ext):
        try:
            panel.setAllowedFileTypes_([ext[1:]] if ext else None)
        except Exception:
            pass

    first_ext = entries[0][1] if entries else ''
    if first_ext:
        _set_allowed(first_ext)

    controller = None
    popup = None
    if len(entries) > 1:
        NSObject = objc.lookUpClass('NSObject')

        class _FormatController(NSObject):
            def initWithPanel_entries_(self, p, items):
                self = self.init()
                if self is None:
                    return None
                self._panel = p
                self._entries = items
                return self

            def changeFormat_(self, sender):
                try:
                    idx = int(sender.indexOfSelectedItem())
                    if idx < 0 or idx >= len(self._entries):
                        return
                    ext = self._entries[idx][1]
                    _set_allowed(ext)
                    name = self._panel.nameFieldStringValue()
                    new_name = _replace_known_extension(
                        name, ext, self._entries)
                    if new_name != name:
                        self._panel.setNameFieldStringValue_(new_name)
                except Exception:
                    pass

        view = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, 460, 36))
        label = NSTextField.labelWithString_(_("格式:"))
        label.setFrame_(NSMakeRect(0, 8, 108, 20))
        label.setAlignment_(1)  # 右对齐，贴近下拉框
        label.setFont_(NSFont.systemFontOfSize_(13))
        popup = NSPopUpButton.alloc().initWithFrame_pullsDown_(
            NSMakeRect(120, 4, 330, 28), False)
        titles = []
        for label_, ext_ in entries:
            if ext_ and ext_.lower() not in label_.lower():
                titles.append(f"{label_} ({ext_})")
            else:
                titles.append(label_)
        popup.addItemsWithTitles_(titles)
        popup.selectItemAtIndex_(0)
        controller = _FormatController.alloc().initWithPanel_entries_(
            panel, entries)
        popup.setTarget_(controller)
        popup.setAction_("changeFormat:")
        view.addSubview_(label)
        view.addSubview_(popup)
        panel.setAccessoryView_(view)

    if panel.runModal() != 1:
        return ""
    url = panel.URL()
    if not url:
        return ""
    path = url.path() or ''
    if path and entries:
        idx = 0
        if popup is not None:
            try:
                idx = int(popup.indexOfSelectedItem())
            except Exception:
                idx = 0
        if 0 <= idx < len(entries):
            path = _ensure_extension(path, entries[idx][1])
    return path


def asksavefilename(parent=None, title=None, defaultextension='',
                    filetypes=None, initialdir=None):
    """弹出系统原生保存窗口，返回目标路径，取消返回空字符串

    macOS 使用 NSSavePanel（格式下拉标签为本地化「格式:」）；其它平台或
    PyObjC 不可用时回退 tkinter.filedialog.asksaveasfilename。
    """
    if sys.platform == 'darwin':
        try:
            return _ask_save_native(title, defaultextension, filetypes,
                                    initialdir)
        except Exception:
            pass
    return _tk_save_fallback(parent, title, defaultextension, filetypes,
                             initialdir)
