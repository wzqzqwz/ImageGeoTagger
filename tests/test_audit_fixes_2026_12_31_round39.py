"""第三十九轮审核修复回归测试（2026-12-31）

覆盖：
- R39-1：`ui/custom_msgbox.py` 对 parent 的存活判断在 parent 所属 Tk 解释器
  已销毁（winfo_exists 抛 TclError，如 root.destroy() 之后把 root 当 parent
  传入）时不再抛异常，回退 `tk._default_root` / 临时 Tk；已销毁 Toplevel
  （root 存活）与 parent=None 的回退行为保持正常。
"""

import tkinter as tk

import pytest

from ui import custom_msgbox as mb


# ---------------------------------------------------------------------------
# 替身
# ---------------------------------------------------------------------------

class _RaisingWin:
    """已销毁 Tk 解释器下的控件：winfo_exists 抛 TclError（真实 Tk 行为）"""

    def winfo_exists(self):
        raise tk.TclError('can\'t invoke "winfo" command: application has been destroyed')


class _DeadToplevel:
    """已销毁但 Tk 解释器仍存活的控件：winfo_exists 返回 0"""

    def winfo_exists(self):
        return False


class _Alive:
    def winfo_exists(self):
        return True


class _FakeWidget:
    """轻量 Tk 控件替身：覆盖 _MessageBoxDialog / _AskStringDialog 用到的接口"""

    def __init__(self, master=None, *args, **kwargs):
        self.master = master
        self.opts = {}
        self.destroyed = False
        self.bindings = {}

    def pack(self, *a, **k):
        pass

    def pack_forget(self):
        pass

    def title(self, *a, **k):
        pass

    def geometry(self, *a, **k):
        pass

    def resizable(self, *a, **k):
        pass

    def transient(self, *a, **k):
        pass

    def grab_set(self):
        pass

    def protocol(self, *a, **k):
        pass

    def bind(self, *a, **k):
        pass

    def update_idletasks(self):
        pass

    def wait_window(self, *a, **k):
        pass

    def withdraw(self):
        pass

    def destroy(self):
        self.destroyed = True

    def winfo_reqwidth(self):
        return 320

    def winfo_reqheight(self):
        return 150

    def winfo_rootx(self):
        return 0

    def winfo_rooty(self):
        return 0

    def winfo_width(self):
        return 100

    def winfo_height(self):
        return 100

    def winfo_exists(self):
        return not self.destroyed

    def select_range(self, *a, **k):
        pass

    def icursor(self, *a, **k):
        pass

    def focus_set(self):
        pass


class _FakeRoot(_FakeWidget):
    def __init__(self):
        super().__init__(None)
        self.title_text = ''


class _FakeStringVar:
    def __init__(self, value=''):
        self.value = value

    def get(self):
        return self.value


@pytest.fixture
def fake_tk(monkeypatch):
    """把 custom_msgbox 用到的 Tk 控件类替换为替身，记录创建出的顶层窗口"""
    created_toplevels = []
    created_roots = []

    def _toplevel(master=None, *a, **k):
        w = _FakeWidget(master)
        created_toplevels.append(w)
        return w

    def _root(*a, **k):
        r = _FakeRoot()
        created_roots.append(r)
        return r

    monkeypatch.setattr(mb.tk, 'Toplevel', _toplevel)
    monkeypatch.setattr(mb.tk, 'Tk', _root)
    monkeypatch.setattr(mb.tk, 'Label', _FakeWidget)
    monkeypatch.setattr(mb.tk, 'StringVar', _FakeStringVar)
    monkeypatch.setattr(mb.ttk, 'Frame', _FakeWidget)
    monkeypatch.setattr(mb.ttk, 'Button', _FakeWidget)
    monkeypatch.setattr(mb.ttk, 'Entry', _FakeWidget)
    return created_toplevels, created_roots


# ---------------------------------------------------------------------------
# R39-1
# ---------------------------------------------------------------------------

def test_r39_1_parent_usable_handles_destroyed_interpreter():
    assert mb._parent_usable(None) is False
    assert mb._parent_usable(_RaisingWin()) is False
    assert mb._parent_usable(_DeadToplevel()) is False
    assert mb._parent_usable(_Alive()) is True
    # 无 winfo_exists 属性的替身按可用处理
    assert mb._parent_usable(object()) is True


def test_r39_1_destroyed_toplevel_parent_falls_back_to_default_root(
        fake_tk, monkeypatch):
    toplevels, roots = fake_tk
    root = _FakeRoot()
    monkeypatch.setattr(mb.tk, '_default_root', root)

    mb.showwarning('标题', '内容', parent=_DeadToplevel())

    # 回退到已存活的 default_root，不创建临时根
    assert roots == []
    assert len(toplevels) == 1
    assert toplevels[0].master is root


def test_r39_1_destroyed_root_parent_falls_back_to_temp_root(
        fake_tk, monkeypatch):
    toplevels, roots = fake_tk
    monkeypatch.setattr(mb.tk, '_default_root', None)
    dead_root = _RaisingWin()

    # 修复前：parent.winfo_exists() 抛 TclError 直接冒出
    mb.showwarning('标题', '内容', parent=dead_root)

    assert len(roots) == 1
    assert len(toplevels) == 1
    assert toplevels[0].master is roots[0]
    # 临时根在对话框关闭后释放
    assert roots[0].destroyed is True


def test_r39_1_parent_none_without_default_root_uses_temp_root(
        fake_tk, monkeypatch):
    toplevels, roots = fake_tk
    monkeypatch.setattr(mb.tk, '_default_root', None)

    mb.showinfo('标题', '内容', parent=None)

    assert len(roots) == 1
    assert toplevels[0].master is roots[0]
    assert roots[0].destroyed is True


def test_r39_1_askstring_destroyed_root_parent_falls_back(
        fake_tk, monkeypatch):
    toplevels, roots = fake_tk
    monkeypatch.setattr(mb.tk, '_default_root', None)

    result = mb.askstring('标题', '提示', parent=_RaisingWin())

    assert result is None
    assert len(roots) == 1
    assert toplevels[0].master is roots[0]
    assert roots[0].destroyed is True


def test_r39_1_askstring_destroyed_toplevel_parent_uses_default_root(
        fake_tk, monkeypatch):
    toplevels, roots = fake_tk
    root = _FakeRoot()
    monkeypatch.setattr(mb.tk, '_default_root', root)

    mb.askstring('标题', '提示', parent=_DeadToplevel())

    assert roots == []
    assert toplevels[0].master is root
