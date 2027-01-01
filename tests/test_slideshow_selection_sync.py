"""按顺序播放与列表选中同步回归测试

需求：按顺序播放时，播放到哪一个文件，「处理结果详情」窗口
（ResultsWindow）或「日期处理」文件预览（DateTab.date_tree）中即选中该项。
覆盖：
  - SlideshowWindow 切换索引（_show_index / step / _advance）触发 on_change 回调，
    回调异常不影响播放；
  - ResultsWindow._on_slideshow_change 按路径在两个结果标签页中定位并选中、
    滚动可见、设置焦点；路径不在列表/树已销毁/无树时静默忽略；
  - ResultsWindow._play_in_order 把 on_change 回调传给 SlideshowWindow；
  - DateTab._on_slideshow_change 按隐藏路径列在预览树中选中并滚动可见；
  - DateTab._play_in_order 把 on_change 回调传给 SlideshowWindow；
  - 真实 Tk Treeview 下选中/see/focus 调用有效。
"""

import os
from types import SimpleNamespace

import pytest

import ui.slideshow as sw
import ui.date_tab as dt
import ui.results_window as rw
from ui.date_tab import _ROW_PATH_INDEX, _ROW_VALUE_COUNT


class _Var:
    def __init__(self):
        self.value = None

    def set(self, v):
        self.value = v


def _make_show_slideshow(paths, index=0, on_change=None):
    """构造只验证 _show_index 通知路径的最小 SlideshowWindow 替身。"""
    sl = sw.SlideshowWindow.__new__(sw.SlideshowWindow)
    sl._closed = False
    sl.paths = list(paths)
    sl.total = len(paths)
    sl.index = index
    sl._load_token = 0
    sl._header_var = _Var()
    sl._base_title = ''
    sl.window = SimpleNamespace(title=lambda *a, **k: None)
    sl._cancel_timer = lambda: None
    sl._display_size = lambda: (100, 100)
    sl._photo = object()
    # 模拟解码在途：_show_index 记录待加载索引后返回，不启动真实线程
    sl._active_token = 1
    sl._pending_index = None
    sl._on_change = on_change
    return sl


class _Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, index, path):
        self.calls.append((index, path))


class _ResultItem:
    def __init__(self, path):
        self.path = path
        self.filename = os.path.basename(path)


class _FakeResultTree:
    def __init__(self, row_objects, exists=True):
        self._row_objects = list(row_objects)
        self._children = ['I%03d' % i for i in range(len(row_objects))]
        self._exists = exists
        self.selected = []
        self.seen = []
        self.focused = None

    def winfo_exists(self):
        return self._exists

    def get_children(self):
        return tuple(self._children)

    def selection_set(self, iid):
        self.selected = [iid]

    def see(self, iid):
        self.seen.append(iid)

    def focus(self, iid):
        self.focused = iid


class _FakeDateTree:
    def __init__(self, paths, exists=True):
        self._rows = {}
        for i, p in enumerate(paths):
            values = [''] * _ROW_VALUE_COUNT
            values[0] = str(i + 1)
            values[1] = os.path.basename(p)
            values[_ROW_PATH_INDEX] = p
            self._rows['I%03d' % i] = tuple(values)
        self._exists = exists
        self.selected = []
        self.seen = []
        self.focused = None

    def winfo_exists(self):
        return self._exists

    def get_children(self):
        return tuple(self._rows.keys())

    def item(self, iid, option=None):
        if option == 'values':
            return self._rows[iid]
        return {'values': self._rows[iid]}

    def selection_set(self, iid):
        self.selected = [iid]

    def see(self, iid):
        self.seen.append(iid)

    def focus(self, iid):
        self.focused = iid


# ---------------------------------------------------------------------------
# SlideshowWindow 通知
# ---------------------------------------------------------------------------

def test_show_index_notifies_on_change_with_index_and_path():
    rec = _Recorder()
    sl = _make_show_slideshow(['/p/a.jpg', '/p/b.jpg', '/p/c.jpg'],
                              on_change=rec)
    sl._show_index(1)
    assert rec.calls == [(1, '/p/b.jpg')]
    assert sl.index == 1
    sl._show_index(2)
    assert rec.calls == [(1, '/p/b.jpg'), (2, '/p/c.jpg')]


def test_step_and_advance_notify_on_change():
    rec = _Recorder()
    sl = _make_show_slideshow(['/p/a.jpg', '/p/b.jpg', '/p/c.jpg'],
                              on_change=rec)
    sl.step(1)
    sl.step(1)
    assert rec.calls == [(1, '/p/b.jpg'), (2, '/p/c.jpg')]
    sl.index = 0
    sl.playing = True
    sl._advance()
    assert rec.calls[-1] == (1, '/p/b.jpg')
    # 播放到末尾：_advance 不再切换，也不重复通知
    sl.index = 2
    sl._advance()
    assert sl.playing is False
    assert len(rec.calls) == 3


def test_show_index_callback_error_does_not_break_playback(monkeypatch):
    logged = []
    monkeypatch.setattr(sw, 'log_exc', lambda: logged.append(True))

    def boom(_index, _path):
        raise RuntimeError('selection failed')

    sl = _make_show_slideshow(['/p/a.jpg', '/p/b.jpg'], on_change=boom)
    sl._show_index(1)
    assert sl.index == 1
    assert logged


def test_show_index_without_callback_is_safe():
    sl = _make_show_slideshow(['/p/a.jpg'])
    del sl._on_change
    sl._show_index(0)
    assert sl.index == 0


# ---------------------------------------------------------------------------
# ResultsWindow：处理结果详情列表同步选中
# ---------------------------------------------------------------------------

def test_results_window_selects_current_row_in_matching_tab():
    items_a = [_ResultItem('/p/a.jpg')]
    items_b = [_ResultItem('/p/x.jpg'), _ResultItem('/p/y.jpg')]
    tree_a = _FakeResultTree(items_a)
    tree_b = _FakeResultTree(items_b)
    obj = rw.ResultsWindow.__new__(rw.ResultsWindow)
    obj._tab_trees = {'with_location': tree_a, 'without_location': tree_b}
    rw.ResultsWindow._on_slideshow_change(obj, 1, '/p/y.jpg')
    assert tree_b.selected == ['I001']
    assert tree_b.seen == ['I001']
    assert tree_b.focused == 'I001'
    # 另一个标签页不受影响
    assert tree_a.selected == []


def test_results_window_ignores_unknown_path_and_bad_trees():
    tree = _FakeResultTree([_ResultItem('/p/a.jpg')])
    obj = rw.ResultsWindow.__new__(rw.ResultsWindow)
    obj._tab_trees = {'with_location': tree, 'without_location': None}
    rw.ResultsWindow._on_slideshow_change(obj, 0, '/p/missing.jpg')
    assert tree.selected == []
    rw.ResultsWindow._on_slideshow_change(obj, 0, '')
    assert tree.selected == []
    # 树已销毁：跳过不抛异常
    dead = _FakeResultTree([_ResultItem('/p/a.jpg')], exists=False)
    obj._tab_trees = {'with_location': dead}
    rw.ResultsWindow._on_slideshow_change(obj, 0, '/p/a.jpg')
    assert dead.selected == []
    # 无 _tab_trees（测试替身/极端构造）：静默返回
    bare = rw.ResultsWindow.__new__(rw.ResultsWindow)
    rw.ResultsWindow._on_slideshow_change(bare, 0, '/p/a.jpg')


def test_results_window_play_in_order_passes_selection_callback(monkeypatch):
    captured = []

    class _FakeSlideshow:
        def __init__(self, parent, paths, start_index=0, app=None,
                     on_change=None):
            captured.append((parent, list(paths), start_index, app, on_change))

    monkeypatch.setattr(rw, 'SlideshowWindow', _FakeSlideshow)
    items = [_ResultItem('/p/a.jpg'), _ResultItem('/p/b.jpg')]
    tree = _FakeResultTree(items)
    obj = rw.ResultsWindow.__new__(rw.ResultsWindow)
    obj.window = 'win'
    obj.app = 'app'
    obj._tab_trees = {'with_location': tree}
    obj._play_in_order(items, items[1])
    assert len(captured) == 1
    parent, paths, start, app, on_change = captured[0]
    assert (parent, paths, start, app) == ('win', ['/p/a.jpg', '/p/b.jpg'], 1, 'app')
    assert callable(on_change)
    on_change(0, '/p/a.jpg')
    assert tree.selected == ['I000']
    on_change(1, '/p/b.jpg')
    assert tree.selected == ['I001']


# ---------------------------------------------------------------------------
# DateTab：日期处理文件预览同步选中
# ---------------------------------------------------------------------------

def test_date_tab_selects_current_row_by_hidden_path():
    tree = _FakeDateTree(['/p/a.jpg', '/p/b.jpg', '/p/c.jpg'])
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.date_tree = tree
    dt.DateTab._on_slideshow_change(tab, 2, '/p/c.jpg')
    assert tree.selected == ['I002']
    assert tree.seen == ['I002']
    assert tree.focused == 'I002'


def test_date_tab_ignores_unknown_path_and_dead_tree():
    tree = _FakeDateTree(['/p/a.jpg'])
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.date_tree = tree
    dt.DateTab._on_slideshow_change(tab, 0, '/p/missing.jpg')
    assert tree.selected == []
    dt.DateTab._on_slideshow_change(tab, 0, '')
    assert tree.selected == []
    dead = _FakeDateTree(['/p/a.jpg'], exists=False)
    tab.date_tree = dead
    dt.DateTab._on_slideshow_change(tab, 0, '/p/a.jpg')
    assert dead.selected == []
    tab.date_tree = None
    dt.DateTab._on_slideshow_change(tab, 0, '/p/a.jpg')


def test_date_tab_play_in_order_passes_selection_callback(monkeypatch):
    captured = []

    class _FakeSlideshow:
        def __init__(self, parent, paths, start_index=0, app=None,
                     on_change=None):
            captured.append((parent, list(paths), start_index, app, on_change))

    monkeypatch.setattr(dt, 'SlideshowWindow', _FakeSlideshow)
    paths = ['/p/a.jpg', '/p/b.jpg', '/p/c.jpg']
    tree = _FakeDateTree(paths)
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.date_tree = tree
    tab.app = SimpleNamespace(root='root')
    tab._play_in_order('/p/b.jpg')
    assert len(captured) == 1
    parent, got_paths, start, app, on_change = captured[0]
    assert (parent, got_paths, start, app) == ('root', paths, 1, tab.app)
    assert callable(on_change)
    on_change(0, '/p/a.jpg')
    assert tree.selected == ['I000']
    on_change(2, '/p/c.jpg')
    assert tree.selected == ['I002']


# ---------------------------------------------------------------------------
# 真实 Tk Treeview 集成
# ---------------------------------------------------------------------------

def test_real_treeview_selection_sync():
    tk = pytest.importorskip('tkinter')
    from tkinter import ttk
    try:
        root = tk.Tk()
        root.withdraw()
    except Exception:
        pytest.skip('无可用图形显示环境')
    try:
        # 结果窗口：Treeview 无路径列，靠 _row_objects 映射行
        rtree = ttk.Treeview(root, columns=('seq', 'filename'), show='headings')
        items = [_ResultItem('/p/a.jpg'), _ResultItem('/p/b.jpg')]
        ids = [rtree.insert('', 'end', values=(i + 1, it.filename))
               for i, it in enumerate(items)]
        rtree._row_objects = items
        obj = rw.ResultsWindow.__new__(rw.ResultsWindow)
        obj._tab_trees = {'with_location': rtree}
        rw.ResultsWindow._on_slideshow_change(obj, 1, '/p/b.jpg')
        assert tuple(rtree.selection()) == (ids[1],)
        assert rtree.focus() == ids[1]
        # 日期页：路径存放在隐藏列 values[_ROW_PATH_INDEX]
        dtree = ttk.Treeview(root, columns=tuple('c%d' % i
                                                 for i in range(_ROW_VALUE_COUNT)),
                             show='headings')
        dpaths = ['/p/a.jpg', '/p/b.jpg']
        dids = []
        for i, p in enumerate(dpaths):
            values = [''] * _ROW_VALUE_COUNT
            values[0] = str(i + 1)
            values[1] = os.path.basename(p)
            values[_ROW_PATH_INDEX] = p
            dids.append(dtree.insert('', 'end', values=tuple(values)))
        tab = dt.DateTab.__new__(dt.DateTab)
        tab.date_tree = dtree
        dt.DateTab._on_slideshow_change(tab, 1, '/p/b.jpg')
        assert tuple(dtree.selection()) == (dids[1],)
        assert dtree.focus() == dids[1]
    finally:
        try:
            root.destroy()
        except Exception:
            pass
