"""macOS 原生文件/文件夹选择与保存对话框

- ask_path / askdirectory：macOS 直接调用 NSOpenPanel（支持选择文件夹或
  指定后缀文件，如 .igtscan）；其它平台因 Tk 不支持文件夹与文件混选，
  在传入 ``file_extensions`` 时先以三态对话框询问「扫描结果文件 / 选择文件夹 /
  取消」，再分别走 ``askopenfilename`` 或 ``askdirectory``；未传后缀时直接
  回退 ``askdirectory``。
- asksavefilename：macOS 使用 Tk 自带 tk_getSaveFile 弹出原生 NSSavePanel
  （在 C 层 Tcl 调用栈内运行，避免 Python 层直接 runModal 展开菜单时的 GIL
  崩溃），并通过临时 NSBundle 本地化「Format:」标签、-typevariable 同步后缀；
  其它平台或异常时回退 tkinter.filedialog.asksaveasfilename。
"""

import os
import sys

from ui import custom_msgbox


def _tk_fallback(parent=None, initialdir=None, title=None):
    from tkinter import filedialog
    return filedialog.askdirectory(parent=parent, initialdir=initialdir, title=title)


def _normalize_extensions(file_extensions):
    """把后缀列表归一化为不带点的小写后缀（去首尾空白、跳过空项）

    macOS 的 NSOpenPanel（setAllowedFileTypes_）与非 macOS 的 askopenfilename
    过滤串共用同一规则，避免两分支对带空白的后缀归一化不一致导致过滤失效。
    """
    exts = []
    for e in file_extensions or ():
        ext = str(e).strip().lstrip('.').lower()
        if ext:
            exts.append(ext)
    return exts


def ask_path(parent=None, initialdir=None, title=None, file_extensions=None):
    """弹出系统选择窗口，支持选择文件夹或指定后缀的扫描结果文件。

    返回选中路径，取消返回空字符串。``file_extensions`` 为空/None 时仅允许
    选择文件夹；非 macOS 平台 tkinter 不支持文件夹与文件混合选择，先弹三态
    对话框让用户明确选择文件或目录（取消则不弹后续对话框）。
    """
    if sys.platform != 'darwin':
        exts = _normalize_extensions(file_extensions)
        if not exts:
            return _tk_fallback(parent=parent, initialdir=initialdir, title=title)
        from tkinter import filedialog
        from utils.i18n import _
        title_text = title or _("选择文件夹或扫描结果文件")
        try:
            choice = custom_msgbox.askthree_labels(
                title=title_text, message=title_text,
                yes_label=_("扫描结果"), no_label=_("选择文件夹"),
                cancel_label=_("取消"), parent=parent)
        except Exception:
            # 询问对话框异常时保守回退原目录选择路径，不阻断主功能
            choice = 'no'
        if choice == 'yes':
            pattern = ' '.join(f'*.{e}' for e in exts)
            picked = filedialog.askopenfilename(
                parent=parent, initialdir=initialdir, title=title,
                filetypes=[(_("扫描结果"), pattern), (_("所有文件"), '*.*')])
            return picked if isinstance(picked, str) else ''
        if choice == 'no':
            return _tk_fallback(parent=parent, initialdir=initialdir, title=title)
        return ''

    try:
        from AppKit import NSOpenPanel, NSURL
    except ImportError:
        # PyObjC 不可用（如精简环境）时回退 tkinter
        return _tk_fallback(initialdir=initialdir, title=title)

    exts = _normalize_extensions(file_extensions)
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


def _tk_save_fallback(parent, title, defaultextension, filetypes, initialdir,
                      initialfile=None):
    from tkinter import filedialog
    kwargs = {
        'title': title,
        'defaultextension': defaultextension,
        'filetypes': filetypes,
        'parent': parent,
    }
    if initialdir:
        kwargs['initialdir'] = initialdir
    if initialfile:
        kwargs['initialfile'] = initialfile
    return filedialog.asksaveasfilename(**kwargs)


def _default_initial_filename(initialfile, title, defaultextension, entries):
    """生成保存框默认文件名（Tk 未传 initialfile 时会把名称栏设为空串）"""
    first_ext = entries[0][1] if entries else ''
    ext = (defaultextension or first_ext or '').strip().lower()
    if ext and not ext.startswith('.'):
        ext = '.' + ext
    if initialfile:
        name = str(initialfile)
        if os.path.splitext(name)[1] == '' and ext:
            return name + ext
        return name
    base = str(title or '').strip()
    base = ''.join(ch for ch in base if ch not in '/\\:').strip()
    if base:
        return (base + ext) if ext else base
    return ('untitled' + ext) if ext else ''


# 「Format:」标签临时替换的模块级状态（仅对话框打开期间生效）
_FORMAT_SWIZZLE_CLASS = None
_FORMAT_LABEL_TEXT = '格式:'


def _install_format_swizzle_api():
    """准备 NSBundle 方法替换所需的 Objective-C runtime 接口（惰性初始化）"""
    global _FORMAT_SWIZZLE_CLASS
    if _FORMAT_SWIZZLE_CLASS is not None:
        return _FORMAT_SWIZZLE_CLASS
    import threading
    import ctypes
    import objc
    from AppKit import NSBundle, NSObject

    lib = ctypes.CDLL('/usr/lib/libobjc.A.dylib')
    lib.object_getClass.restype = ctypes.c_void_p
    lib.object_getClass.argtypes = [ctypes.c_void_p]
    lib.sel_registerName.restype = ctypes.c_void_p
    lib.sel_registerName.argtypes = [ctypes.c_char_p]
    lib.class_getInstanceMethod.restype = ctypes.c_void_p
    lib.class_getInstanceMethod.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    lib.method_getImplementation.restype = ctypes.c_void_p
    lib.method_getImplementation.argtypes = [ctypes.c_void_p]
    lib.method_getTypeEncoding.restype = ctypes.c_char_p
    lib.method_getTypeEncoding.argtypes = [ctypes.c_void_p]
    lib.class_addMethod.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p]
    lib.class_replaceMethod.restype = ctypes.c_void_p
    lib.class_replaceMethod.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_char_p]

    class _IgtFormatLabelHelper(NSObject):
        def localizedStringForKey_value_table_(self, key, value, table):
            try:
                # 收窄拦截范围：仅主 bundle 且无显式 value 兜底的 'Format:'
                # 查询（Tk tk_getSaveFile 的 NSLocalizedString(@"Format:", nil)），
                # 避免对话框期间误伤其它库传入 value 默认值或查私有表的场景
                if key is not None and str(key) == 'Format:' and value is None:
                    try:
                        if self == NSBundle.mainBundle():
                            return _FORMAT_LABEL_TEXT
                    except Exception:
                        return _FORMAT_LABEL_TEXT
                return self.igt_originalLocalizedStringForKey_value_table_(
                    key, value, table)
            except Exception:
                return key

    # 先把原方法实现复制到别名 selector，供 Python 替换函数回调原实现
    sample = NSBundle.mainBundle()
    cls = lib.object_getClass(objc.pyobjc_id(sample))
    sel_orig = lib.sel_registerName(b'localizedStringForKey:value:table:')
    sel_copy = lib.sel_registerName(
        b'igt_originalLocalizedStringForKey:value:table:')
    m_orig = lib.class_getInstanceMethod(cls, sel_orig)
    orig_imp = lib.method_getImplementation(m_orig)
    orig_enc = lib.method_getTypeEncoding(m_orig)
    lib.class_addMethod(cls, sel_copy, orig_imp, orig_enc)

    helper = _IgtFormatLabelHelper.alloc().init()
    helper_cls = lib.object_getClass(objc.pyobjc_id(helper))
    m_new = lib.class_getInstanceMethod(helper_cls, sel_orig)
    new_imp = lib.method_getImplementation(m_new)
    new_enc = lib.method_getTypeEncoding(m_new)

    _FORMAT_SWIZZLE_CLASS = {
        'lib': lib, 'cls': cls, 'sel': sel_orig,
        'orig_imp': orig_imp, 'orig_enc': orig_enc,
        'new_imp': new_imp, 'new_enc': new_enc,
        'helper_cls_obj': _IgtFormatLabelHelper, 'lock': threading.RLock(),
    }
    return _FORMAT_SWIZZLE_CLASS


class _localized_format_label:
    """上下文管理器：仅在块内把主 bundle 的「Format:」替换为本地化文本

    只改内存中的 Objective-C 方法实现，不修改任何 app/Python 包文件，
    退出（含异常）时恢复原 IMP。
    """

    def __init__(self, text):
        self._text = text
        self._api = None
        self._prev = None

    def __enter__(self):
        global _FORMAT_LABEL_TEXT
        self._api = _install_format_swizzle_api()
        self._api['lock'].acquire()
        self._prev = _FORMAT_LABEL_TEXT
        _FORMAT_LABEL_TEXT = self._text or self._prev
        self._api['lib'].class_replaceMethod(
            self._api['cls'], self._api['sel'],
            self._api['new_imp'], self._api['new_enc'])
        return self

    def __exit__(self, exc_type, exc, tb):
        global _FORMAT_LABEL_TEXT
        if self._api is not None:
            self._api['lib'].class_replaceMethod(
                self._api['cls'], self._api['sel'],
                self._api['orig_imp'], self._api['orig_enc'])
            _FORMAT_LABEL_TEXT = self._prev
            self._api['lock'].release()
        return False


def _resolve_save_extension(selected_label, path, entries, default_ext=''):
    """根据 typevariable 记录的下拉选中项确定目标扩展名"""
    entries = entries or []
    if selected_label:
        # 优先精确匹配标签（Tk 的 fileTypeNames 一般为标签文本）
        for label_, ext_ in entries:
            if label_ == selected_label:
                return ext_
        # 部分版本回传文件名过滤串等，做包含标签的兼容匹配
        matches = [(len(label_), ext_) for label_, ext_ in entries
                   if label_ and label_ in str(selected_label)]
        if matches:
            return sorted(matches, reverse=True)[0][1]
    if path:
        cur = os.path.splitext(path)[1].lower()
        for _label, ext_ in entries:
            if ext_ and ext_.lower() == cur:
                return ext_
    if default_ext:
        ext = str(default_ext).lower()
        return ext if ext.startswith('.') else '.' + ext
    return entries[0][1] if entries else ''


def _finalize_save_path(path, sel_ext, entries):
    """把 Tk 原生面板返回的路径整理为与所选格式一致的最终路径"""
    if not path:
        return ''
    if path == 'None':
        return ''
    sel_ext = (sel_ext or '').lower()
    if not sel_ext:
        return path
    base, cur = os.path.splitext(path)
    cur_lower = cur.lower()
    # 用户未写后缀时直接补上所选格式后缀
    if not cur:
        return path + sel_ext
    known = {e.lower() for _l, e in (entries or []) if e}
    # 面板已把扩展名替换为所选格式时不重复处理；否则若后缀属于已知格式则同步
    if cur_lower == sel_ext:
        return path
    if cur_lower in known:
        return base + sel_ext
    return path


def _ask_save_native(title, defaultextension, filetypes, initialdir,
                     parent=None, initialfile=None):
    """通过 Tk 自带 tk_getSaveFile 弹出原生 NSSavePanel，并本地化「Format:」标签

    不用 PyObjC 直接调 NSSavePanel.runModal：那种方式不在 Tcl 调用栈内
    （_tkinter 线程局部 tcl_tstate 为空），展开格式下拉菜单进入
    NSMenuTrackingSession 嵌套循环并派发 Tk 事件时会触发
    PyEval_RestoreThread(NULL) 致命错误导致 SIGABRT 崩溃。Tk 自带的
    tk_getSaveFile 在 C 层 Tcl_EvalObjv 内运行模态循环，全程处于
    _tkinter ENTER_TCL 保护下，不会触发该问题。

    同时通过 -typevariable 读取用户切换后的格式，同步最终文件名后缀。

    注意不传 -parent 给 tk_getSaveFile：Tk 8.6 在 macOS 11+ 遇到 parent 时
    会「先 beginSheet 再 runModal」，导致远程面板（NSRemoteView）的「保存为」
    输入框拿不到键盘焦点（无焦点框、Save 按钮置灰，用户打字长时间无响应）。
    改为独立应用模态窗口并预填 initialfile，打开即聚焦名称栏并选中文件名。
    """
    from tkinter import StringVar, filedialog
    from utils.i18n import _

    entries = _parse_save_filetypes(filetypes, defaultextension)
    # 仅用于承接类型下拉框名；Tcl 变量名在 dialog 返回后清理
    type_var = StringVar(master=parent) if parent is not None else StringVar()

    # 显式激活应用，避免窗口已打开但进程仍非前台导致键盘事件发往其它程序
    try:
        from AppKit import NSApplication
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
    except Exception:
        pass

    kwargs = {
        'title': title,
        'defaultextension': defaultextension,
        'filetypes': filetypes,
        # 故意不传 parent，避免 sheet+runModal 混合模式丢键盘焦点
        'parent': None,
        'initialfile': _default_initial_filename(
            initialfile, title, defaultextension, entries),
        'typevariable': type_var._name,
    }
    if initialdir:
        kwargs['initialdir'] = initialdir

    with _localized_format_label(_("格式:")):
        path = filedialog.asksaveasfilename(**kwargs) or ''
    selected_label = ''
    try:
        selected_label = type_var.get()
    except Exception:
        selected_label = ''
    finally:
        try:
            type_var.set('')
        except Exception:
            pass
        try:
            type_var.destroy()
        except Exception:
            pass

    # 注意：弹窗已正常返回，此后所有后处理异常必须内部消化，不能抛给外层
    # asksavefilename 的 except 再次弹出回退保存框（否则用户被二次弹窗覆盖选择）
    try:
        if not path or path == 'None' or not isinstance(path, str):
            return ''
        sel_ext = _resolve_save_extension(
            selected_label, path, entries, defaultextension)
        return _finalize_save_path(path, sel_ext, entries)
    except Exception:
        return path if isinstance(path, str) else ''


def asksavefilename(parent=None, title=None, defaultextension='',
                    filetypes=None, initialdir=None, initialfile=None):
    """弹出系统原生保存窗口，返回目标路径，取消返回空字符串

    macOS 使用本地化「格式:」标签的 Tk 原生 NSSavePanel（独立模态、预填
    默认文件名以便立即输入）；其它平台或弹窗前异常时回退
    tkinter.filedialog.asksaveasfilename。
    """
    if sys.platform == 'darwin':
        try:
            return _ask_save_native(title, defaultextension, filetypes,
                                    initialdir, parent=parent,
                                    initialfile=initialfile)
        except Exception:
            # 弹窗未能完成的回退路径同样预填默认文件名，避免名称栏为空
            entries = _parse_save_filetypes(filetypes, defaultextension)
            fb_initial = initialfile or _default_initial_filename(
                None, title, defaultextension, entries)
            return _tk_save_fallback(parent, title, defaultextension,
                                     filetypes, initialdir,
                                     initialfile=fb_initial)
    return _tk_save_fallback(parent, title, defaultextension, filetypes,
                             initialdir, initialfile=initialfile)
