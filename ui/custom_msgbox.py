"""自定义消息框对话框（替代系统 tkinter 消息框）"""

import tkinter as tk
from tkinter import ttk
from utils.i18n import _

# 对话框图标字符与颜色：三平台统一用 ASCII 字符（'i' '!' 'X' '?'）。
# 不用 U+2139 / U+26A0 / U+2715（信息/警告/叉号符号）：Windows 默认 Tk 字体
# （Segoe UI）缺这两个码位的字形且 Tk 不做字体回退，会显示为豆腐块。
_DIALOG_ICONS = {
    'info': ('i', '#1565C0'),
    'warning': ('!', '#E65100'),
    'error': ('X', '#C62828'),
    'question': ('?', '#1565C0'),
}


def _dialog_icon(dialog_type):
    """返回对话框图标字符与颜色（未知类型返回空字符与默认色）"""
    return _DIALOG_ICONS.get(dialog_type, ('', '#333'))


def _parent_usable(parent):
    """parent 是否可用于创建子窗口（None/已销毁/所属 Tk 解释器已销毁均不可用）

    已销毁控件在 Tk 解释器仍存活时 winfo_exists() 返回 0；若解释器本身
    已销毁（如 root.destroy() 之后把 root 当 parent 传入），winfo_exists()
    会抛 TclError，必须捕获后按不可用处理，才能回退 tk._default_root /
    临时 Tk。无 winfo_exists 属性的替身对象按可用处理。
    """
    if parent is None:
        return False
    winfo_exists = getattr(parent, 'winfo_exists', None)
    if winfo_exists is None:
        return True
    try:
        return bool(winfo_exists())
    except tk.TclError:
        return False


def _center_geometry(window, parent, w, h):
    """计算窗口在父窗口（或屏幕）居中时的 geometry 字符串，不触发显示"""
    x = y = None
    try:
        pw = parent.winfo_width()
        ph = parent.winfo_height()
        if pw > 1 and ph > 1:
            x = parent.winfo_rootx() + pw // 2 - w // 2
            y = parent.winfo_rooty() + ph // 2 - h // 2
    except Exception:
        x = y = None
    if x is None:
        try:
            x = (window.winfo_screenwidth() - w) // 2
            y = (window.winfo_screenheight() - h) // 2
        except Exception:
            x, y = 100, 100
    return f"{w}x{h}+{max(0, int(x))}+{max(0, int(y))}"


def _reveal_and_grab(window):
    """在最终 geometry 已设置后显示窗口并加模态锁（兼容轻量替身控件）"""
    try:
        window.deiconify()
    except Exception:
        pass
    try:
        window.grab_set()
    except tk.TclError:
        # 嵌套模态（其它窗口已持有 grab）时 grab_set 抛 TclError：
        # 对话框降级为非模态仍可用，不应中断构造
        pass


class _MessageBoxDialog:
    """通用的应用程序内对话框"""

    def __init__(self, title, message, parent=None, dialog_type='info',
                 yes_label=None, no_label=None, default_yes=False,
                 extra_label=None):
        self._three_mode = extra_label is not None
        self.result = 'cancel' if self._three_mode else False
        _temp_root = None

        if not _parent_usable(parent):
            parent = tk._default_root
            if not _parent_usable(parent):
                try:
                    _temp_root = tk.Tk()
                    _temp_root.withdraw()
                    parent = _temp_root
                except Exception:
                    import sys
                    print(f"FATAL: {title}: {message}", file=sys.stderr)
                    return
        self.parent = parent

        self.window = tk.Toplevel(parent)
        # 先隐藏窗口，完成所有布局与最终定位后再一次性显示，避免窗口
        # 先在默认/初始位置闪现再跳到父窗口中心的视觉跳变
        try:
            self.window.withdraw()
        except Exception:
            pass
        self.window.title(title)
        self.window.resizable(False, False)
        self.window.transient(parent)
        self.window.protocol("WM_DELETE_WINDOW", self._on_close)

        icon_char, icon_color = _dialog_icon(dialog_type)

        main = ttk.Frame(self.window, padding=16)
        main.pack(fill=tk.BOTH, expand=True)

        top = ttk.Frame(main)
        top.pack(fill=tk.BOTH, expand=True)

        icon_label = tk.Label(top, text=icon_char, font=('', 28, 'bold'),
                              fg=icon_color, width=2)
        icon_label.pack(side=tk.LEFT, padx=(0, 12))

        msg_frame = ttk.Frame(top)
        msg_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        msg_label = tk.Label(msg_frame, text=message, font=('', 10),
                             anchor=tk.W, justify=tk.LEFT, wraplength=260)
        msg_label.pack(fill=tk.BOTH, expand=True)

        btn_frame = ttk.Frame(main)
        btn_frame.pack(pady=(10, 0))

        if extra_label is not None:
            # 三态选择模式：左肯定、中否定、右取消；Esc/关窗均返回 'cancel'
            self._question_mode = True
            texts = [
                yes_label if yes_label is not None else _("是"),
                no_label if no_label is not None else _("否"),
                extra_label,
            ]
            # 等宽动态宽度：取最长标签字符数 + 2，下限 10，避免俄/西/法等长标签被截字
            btn_width = max(10, max(len(str(t)) for t in texts) + 2)
            ttk.Button(btn_frame, text=texts[0],
                       width=btn_width, command=self._on_yes).pack(side=tk.LEFT, padx=5)
            ttk.Button(btn_frame, text=texts[1],
                       width=btn_width, command=self._on_no).pack(side=tk.LEFT, padx=5)
            ttk.Button(btn_frame, text=texts[2], width=btn_width,
                       command=self._on_close).pack(side=tk.LEFT, padx=5)
            self.window.bind('<Return>', lambda e: self._on_yes())
            self.window.bind('<Escape>', lambda e: self._on_close())
        elif yes_label is not None or no_label is not None:
            # 自定义按钮文字，顺序与 askyesno 一致：左「是」类肯定、右「否」类否定
            self._question_mode = True
            ttk.Button(btn_frame, text=yes_label if yes_label is not None else _("是"),
                       width=8, command=self._on_yes).pack(side=tk.LEFT, padx=5)
            ttk.Button(btn_frame, text=no_label if no_label is not None else _("否"),
                       width=8, command=self._on_no).pack(side=tk.LEFT, padx=5)
            self.window.bind(
                '<Return>',
                lambda e: self._on_yes() if default_yes else self._on_no())
            self.window.bind('<Escape>', lambda e: self._on_no())
        elif dialog_type == 'question':
            self._question_mode = True
            ttk.Button(btn_frame, text=_("是"), width=8,
                       command=self._on_yes).pack(side=tk.LEFT, padx=5)
            ttk.Button(btn_frame, text=_("否"), width=8,
                       command=self._on_no).pack(side=tk.LEFT, padx=5)
            self.window.bind('<Return>', lambda e: self._on_yes())
            self.window.bind('<Escape>', lambda e: self._on_no())
        else:
            ttk.Button(btn_frame, text=_("确定"), width=10,
                       command=self._on_close).pack()
            self.window.bind('<Return>', lambda e: self._on_close())
            self.window.bind('<Escape>', lambda e: self._on_close())

        self.window.update_idletasks()
        w = max(300, self.window.winfo_reqwidth())
        h = self.window.winfo_reqheight()
        self.window.geometry(_center_geometry(self.window, parent, w, h))
        _reveal_and_grab(self.window)
        self.window.wait_window()
        # 释放隐式创建的临时根窗口，避免泄漏
        if _temp_root is not None:
            try:
                _temp_root.destroy()
            except Exception:
                pass

    def _on_yes(self):
        self.result = 'yes' if self._three_mode else True
        self.window.destroy()

    def _on_no(self):
        self.result = 'no' if self._three_mode else False
        self.window.destroy()

    def _on_close(self):
        if self._three_mode:
            self.result = 'cancel'
        elif hasattr(self, '_question_mode') and self._question_mode:
            self.result = False
        self.window.destroy()


class _AskStringDialog:
    """自定义输入对话框"""

    def __init__(self, title, prompt, parent=None, initialvalue=''):
        self.result = None
        _temp_root = None

        if not _parent_usable(parent):
            parent = tk._default_root
            if not _parent_usable(parent):
                try:
                    _temp_root = tk.Tk()
                    _temp_root.withdraw()
                    parent = _temp_root
                except Exception:
                    import sys
                    print(f"FATAL: {title}: {prompt}", file=sys.stderr)
                    return
        self.parent = parent

        self.window = tk.Toplevel(parent)
        # 同消息框：先隐藏再布局定位，最终只显示一次，避免位置/尺寸跳变
        try:
            self.window.withdraw()
        except Exception:
            pass
        self.window.title(title)
        self.window.resizable(False, False)
        self.window.transient(parent)
        self.window.protocol("WM_DELETE_WINDOW", self._on_cancel)

        main = ttk.Frame(self.window, padding=16)
        main.pack(fill=tk.BOTH, expand=True)

        prompt_label = tk.Label(main, text=prompt, font=('', 10),
                                anchor=tk.W, justify=tk.LEFT, wraplength=360)
        prompt_label.pack(fill=tk.X, pady=(0, 8))

        self.entry_var = tk.StringVar(value=initialvalue)
        self.entry = ttk.Entry(main, textvariable=self.entry_var, font=('', 10))
        self.entry.pack(fill=tk.X, pady=(0, 12))
        self.entry.select_range(0, tk.END)
        self.entry.icursor(tk.END)
        self.entry.focus_set()

        btn_frame = ttk.Frame(main)
        btn_frame.pack(pady=(4, 0))
        ttk.Button(btn_frame, text=_("确定"), width=8,
                   command=self._on_ok).pack(side=tk.LEFT, padx=5)
        ttk.Button(btn_frame, text=_("取消"), width=8,
                   command=self._on_cancel).pack(side=tk.LEFT, padx=5)

        self.window.bind('<Return>', lambda e: self._on_ok())
        self.window.bind('<Escape>', lambda e: self._on_cancel())

        self.window.update_idletasks()
        w = max(360, self.window.winfo_reqwidth())
        h = self.window.winfo_reqheight()
        self.window.geometry(_center_geometry(self.window, parent, w, h))
        _reveal_and_grab(self.window)
        self.window.wait_window()
        # 释放隐式创建的临时根窗口，避免泄漏
        if _temp_root is not None:
            try:
                _temp_root.destroy()
            except Exception:
                pass

    def _on_ok(self):
        self.result = self.entry_var.get()
        self.window.destroy()

    def _on_cancel(self):
        self.result = None
        self.window.destroy()


def askstring(title, prompt, parent=None, initialvalue=''):
    dlg = _AskStringDialog(title, prompt, parent, initialvalue)
    return dlg.result


def showinfo(title, message, parent=None):
    _MessageBoxDialog(title, message, parent, 'info')


def showwarning(title, message, parent=None):
    _MessageBoxDialog(title, message, parent, 'warning')


def showerror(title, message, parent=None):
    _MessageBoxDialog(title, message, parent, 'error')


def askyesno(title, message, parent=None):
    dlg = _MessageBoxDialog(title, message, parent, 'question')
    return dlg.result


def askyesno_labels(title, message, yes_label, no_label, parent=None,
                    dialog_type='question', default_yes=False):
    """自定义确认/否定按钮文字的模态对话框

    按钮从左到右依次为 ``yes_label``（肯定/确认）、``no_label``（否定），
    与 ``askyesno`` 左「是」右「否」排布一致；点击 ``yes_label`` 返回 True，
    其余（``no_label``、Esc、关闭窗口，以及 default_yes=False 时的回车）
    均返回 False。图标样式由 ``dialog_type`` 决定。
    """
    dlg = _MessageBoxDialog(title, message, parent, dialog_type,
                            yes_label=yes_label, no_label=no_label,
                            default_yes=default_yes)
    return bool(dlg.result)


def askthree_labels(title, message, yes_label, no_label, cancel_label=None,
                    parent=None, dialog_type='question'):
    """三按钮自定义标签模态对话框，返回 ``'yes'`` / ``'no'`` / ``'cancel'``。

    与 ``askyesno_labels`` 不同，Esc、窗口关闭与异常无可用父窗口均明确返回
    ``'cancel'``（不会与 ``'no'`` 混淆）。用于非 macOS 下「选文件 / 选目录 /
    取消」这类三态选择场景。
    """
    dlg = _MessageBoxDialog(
        title, message, parent, dialog_type,
        yes_label=yes_label, no_label=no_label,
        extra_label=cancel_label if cancel_label is not None else _("取消"))
    return dlg.result if dlg.result in ('yes', 'no') else 'cancel'
