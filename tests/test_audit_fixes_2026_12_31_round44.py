"""第四十四轮：多选右键「按顺序播放」只播放选中的全部文件回归测试

覆盖：
  - 日期页多选右键菜单含「按顺序播放」，命令只播放选中的文件且按预览树显示顺序
  - 日期页 _play_in_order(selected_paths=...) 过滤未选中文件、忽略已不在树中的路径、空选择不启动
  - 结果窗口 _play_selected_in_order 按列表当前显示顺序重排选中的文件、缺失项回退、空选择不启动
"""

import os
from types import SimpleNamespace

import ui.date_tab as dt
from ui.date_tab import _ROW_PATH_INDEX


class _MenuTree:
    def __init__(self, rows, selected):
        self.rows = dict(rows)
        self.selected = list(selected)

    def identify_row(self, y):
        return self.selected[0]

    def selection(self):
        return tuple(self.selected)

    def selection_set(self, iid):
        self.selected = [iid]

    def item(self, iid, option=None):
        return self.rows[iid]

    def get_children(self):
        return list(self.rows.keys())


def _date_row(idx, path):
    values = [''] * dt._ROW_VALUE_COUNT
    values[0] = str(idx)
    values[1] = os.path.basename(path)
    values[_ROW_PATH_INDEX] = path
    return tuple(values)


class _FakeMenu:
    instances = []

    def __init__(self, parent=None, tearoff=0):
        self.commands = {}
        self.separators = 0
        _FakeMenu.instances.append(self)

    def add_command(self, label=None, command=None):
        self.commands[label] = command

    def add_separator(self):
        self.separators += 1

    def tk_popup(self, x, y):
        pass

    def grab_release(self):
        pass


def _setup_date_tab(monkeypatch, paths, selected_ids, captured):
    _FakeMenu.instances = []

    class _FakeSlideshow:
        def __init__(self, parent, paths, start_index=0, app=None, on_change=None):
            captured.append((parent, list(paths), start_index, app))

    monkeypatch.setattr(dt.tk, 'Menu', _FakeMenu)
    monkeypatch.setattr(dt, 'SlideshowWindow', _FakeSlideshow)
    monkeypatch.setattr(dt, 'open_file_with_system', lambda *a, **k: None)
    monkeypatch.setattr(dt, 'show_file_in_explorer', lambda *a, **k: None)
    rows = {f'I{i + 1:03d}': _date_row(i + 1, p) for i, p in enumerate(paths)}
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.date_tree = _MenuTree(rows, selected_ids)
    tab.files_to_process = [{'path': p, 'filename': os.path.basename(p)}
                            for p in paths]
    tab.app = SimpleNamespace(root='root')
    return tab


def test_date_tab_multi_select_menu_plays_only_selected_in_tree_order(monkeypatch):
    paths = ['/p/a.jpg', '/p/b.jpg', '/p/c.jpg', '/p/d.jpg']
    captured = []
    tab = _setup_date_tab(monkeypatch, paths, ['I004', 'I002'], captured)
    dt.DateTab._show_context_menu(tab, SimpleNamespace(y=5, x_root=0, y_root=0))

    menu = _FakeMenu.instances[-1]
    assert dt._("按顺序播放") in menu.commands
    menu.commands[dt._("按顺序播放")]()
    # 选中第二个和第四个：按预览树显示顺序 b、d，从第一个选中项开始
    assert captured == [('root', ['/p/b.jpg', '/p/d.jpg'], 0, tab.app)]


def test_date_tab_multi_select_menu_keeps_delete_and_batch_items(monkeypatch):
    paths = ['/p/a.jpg', '/p/b.jpg']
    captured = []
    tab = _setup_date_tab(monkeypatch, paths, ['I001', 'I002'], captured)
    dt.DateTab._show_context_menu(tab, SimpleNamespace(y=5, x_root=0, y_root=0))

    menu = _FakeMenu.instances[-1]
    labels = list(menu.commands)
    assert labels[0] == dt._("按顺序播放")
    assert dt._("从序列中删除") in labels
    assert dt._("从磁盘中删除") in labels
    assert dt._("批量重命名文件") in labels
    assert dt._("批量修改拍摄日期") in labels
    assert menu.separators >= 2


def test_date_tab_play_in_order_selected_paths_filters_and_dedupes(monkeypatch):
    paths = ['/p/a.jpg', '/p/b.jpg', '/p/c.jpg']
    captured = []
    tab = _setup_date_tab(monkeypatch, paths, ['I001'], captured)
    dt.DateTab._play_in_order(
        tab, selected_paths=['/p/c.jpg', '/p/a.jpg', '/p/c.jpg', '/p/gone.jpg'])
    assert captured == [('root', ['/p/a.jpg', '/p/c.jpg'], 0, tab.app)]


def test_date_tab_play_in_order_empty_selected_does_nothing(monkeypatch):
    paths = ['/p/a.jpg']
    captured = []
    tab = _setup_date_tab(monkeypatch, paths, ['I001'], captured)
    dt.DateTab._play_in_order(tab, selected_paths=[])
    dt.DateTab._play_in_order(tab, selected_paths=['/p/missing.jpg'])
    assert captured == []


class _ResultItem:
    def __init__(self, path):
        self.path = path
        self.filename = os.path.basename(path)
        self.latitude = None
        self.longitude = None


def test_results_window_play_selected_in_order_uses_display_order(monkeypatch):
    from ui import results_window as rw
    captured = []

    class _FakeSlideshow:
        def __init__(self, parent, paths, start_index=0, app=None, on_change=None):
            captured.append((parent, list(paths), start_index, app))

    monkeypatch.setattr(rw, 'SlideshowWindow', _FakeSlideshow)
    obj = rw.ResultsWindow.__new__(rw.ResultsWindow)
    obj.window = 'win'
    obj.app = 'app'
    items = [_ResultItem('/p/a.jpg'), _ResultItem('/p/b.jpg'),
             _ResultItem('/p/c.jpg'), _ResultItem('/p/d.jpg')]
    # 选中顺序为 d、b（与显示顺序相反）：应按列表显示顺序 b、d 播放
    obj._play_selected_in_order(items, [items[3], items[1]])
    assert captured == [('win', ['/p/b.jpg', '/p/d.jpg'], 0, 'app')]


def test_results_window_play_selected_in_order_falls_back_when_not_in_list(monkeypatch):
    from ui import results_window as rw
    captured = []
    monkeypatch.setattr(
        rw, 'SlideshowWindow',
        lambda parent, paths, start_index=0, app=None, on_change=None: captured.append(paths))
    obj = rw.ResultsWindow.__new__(rw.ResultsWindow)
    obj.window = None
    obj.app = None
    outsider = _ResultItem('/p/out.jpg')
    obj._play_selected_in_order([_ResultItem('/p/a.jpg')], [outsider])
    assert captured == [['/p/out.jpg']]


def test_results_window_play_selected_in_order_empty_does_nothing(monkeypatch):
    from ui import results_window as rw
    monkeypatch.setattr(rw, 'SlideshowWindow',
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError()))
    obj = rw.ResultsWindow.__new__(rw.ResultsWindow)
    obj.window = None
    obj.app = None
    obj._play_selected_in_order([], [])
    obj._play_selected_in_order([_ResultItem('/p/a.jpg')], [])
