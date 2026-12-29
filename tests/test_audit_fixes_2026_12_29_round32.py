"""日期页预览「类型」列（显示文件后缀名）回归测试（2026-12-29 第三十二轮）

需求：日期处理页「文件预览」增加「类型」一列，显示文件后缀名。
实现要点：
- 「类型」列位于索引 6（后续第三十四轮又在末尾追加了「文件大小」列），
  隐藏的文件路径始终位于 values 最后一项（_ROW_PATH_INDEX == len(_DATE_COL_IDS)）。
- 预览插入/单行刷新/按列排序/上下文菜单取路径统一以常量推导，不再硬编码。
- 无后缀文件显示已有语言包键「无扩展名」；6 个语言包新增「类型」键。
"""

import json
import os

import pytest

import ui.date_tab as dt
from models.media_file import FileStatus


class _Var:
    def __init__(self, value=None):
        self.value = value

    def get(self):
        return self.value

    def set(self, v):
        self.value = v


class _FakeTree:
    def __init__(self):
        self.rows = {}
        self._order = []
        self._next = 0
        self.deleted = []
        self.selected = set()
        self.yview_value = (0.0, 1.0)

    def get_children(self, parent=''):
        return list(self._order)

    def delete(self, *items):
        for it in items:
            self.deleted.append(it)
            self.rows.pop(it, None)
            self.selected.discard(it)
            if it in self._order:
                self._order.remove(it)

    def insert(self, parent, index, values=None, **kwargs):
        self._next += 1
        iid = f'I{self._next}'
        self.rows[iid] = list(values)
        self._order.append(iid)
        return iid

    def exists(self, item):
        return item in self.rows

    def item(self, iid, option=None, **kwargs):
        if 'values' in kwargs:
            self.rows[iid] = list(kwargs['values'])
            return None
        if option == 'values':
            return tuple(self.rows[iid])
        return self.rows[iid]

    def index(self, iid):
        return self._order.index(iid)

    def selection(self):
        return tuple(self.selected)

    def selection_add(self, iid):
        self.selected.add(iid)

    def yview(self):
        return self.yview_value

    def yview_moveto(self, frac):
        pass

    def heading(self, cid, **kwargs):
        pass


def _make_tab(mode='change_date', files=None):
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.date_tree = _FakeTree()
    tab.operation_mode = _Var(mode)
    tab.rename_prefix = _Var('')
    tab.rename_suffix = _Var('')
    tab.date_sort_column = None
    tab.date_sort_reverse = False
    tab.files_to_process = files or []
    tab._name_exists_cache = None
    tab._pending_preview_dir_entries = None
    tab.status_var = _Var()
    tab._append_log = lambda *a, **k: None
    tab._pulse_progress = lambda *a, **k: None
    return tab


def _fi(tmp_path, name, status=FileStatus.PENDING_DATE_CHANGE):
    return {
        'path': str(tmp_path / name),
        'filename': name,
        'original_date': '2024-01-01 00:00:00',
        'new_date': '2024-01-02 03:04:05',
        'status': status,
    }


# ---------------------------------------------------------------------------
# 列定义与后缀文本
# ---------------------------------------------------------------------------

def test_date_col_ids_appends_type_column_and_path_index():
    assert dt._DATE_COL_IDS[6] == '类型'
    assert dt._DATE_COL_IDS.count('类型') == 1
    assert dt._ROW_PATH_INDEX == len(dt._DATE_COL_IDS)
    assert dt._ROW_VALUE_COUNT == len(dt._DATE_COL_IDS) + 1


@pytest.mark.parametrize('filename, expected', [
    ('a.jpg', '.jpg'),
    ('IMG_0001.JPG', '.JPG'),
    ('DSC_0001.NEF', '.NEF'),
    ('clip.MOV', '.MOV'),
    ('archive.tar.gz', '.gz'),
    ('README', '无扩展名'),
    ('', '无扩展名'),
])
def test_file_type_text_shows_extension(filename, expected):
    assert dt._file_type_text(filename) == dt._(expected)


def test_row_path_reads_last_hidden_value_and_tolerates_short_rows():
    full = ('1', 'a.jpg', '', '', '', '', '.jpg', '1.0 KB', '/p/a.jpg')
    assert dt._row_path(full) == '/p/a.jpg'
    assert dt._row_path(('1', 'a.jpg')) is None
    assert dt._row_path(None) is None
    assert dt._row_path(()) is None


# ---------------------------------------------------------------------------
# 预览插入与单行刷新
# ---------------------------------------------------------------------------

def test_update_preview_fills_type_column_and_keeps_path_hidden(tmp_path):
    files = [
        _fi(tmp_path, 'a.jpg'),
        _fi(tmp_path, 'b.NEF'),
        _fi(tmp_path, 'README'),
    ]
    tab = _make_tab(files=files)
    dt.DateTab._update_preview(tab)

    rows = [tab.date_tree.rows[iid] for iid in tab.date_tree.get_children()]
    assert len(rows) == 3
    for row in rows:
        assert len(row) == dt._ROW_VALUE_COUNT
        assert row[dt._ROW_PATH_INDEX] in {f['path'] for f in files}
    by_name = {row[1]: row for row in rows}
    assert by_name['a.jpg'][6] == '.jpg'
    assert by_name['b.NEF'][6] == '.NEF'
    assert by_name['README'][6] == dt._('无扩展名')
    assert by_name['b.NEF'][dt._ROW_PATH_INDEX] == files[1]['path']


def test_update_preview_rename_mode_fills_type_column(tmp_path):
    files = [
        _fi(tmp_path, 'a.JPG', status=FileStatus.PENDING_RENAME),
        _fi(tmp_path, 'b', status=FileStatus.SKIPPED),
    ]
    tab = _make_tab(mode='rename_file', files=files)
    tab._dir_entries_cache = {str(tmp_path): dt._make_dir_entries([])}
    dt.DateTab._update_preview(tab)

    rows = [tab.date_tree.rows[iid] for iid in tab.date_tree.get_children()]
    assert [row[6] for row in rows] == ['.JPG', dt._('无扩展名')]
    assert [row[dt._ROW_PATH_INDEX] for row in rows] == [f['path'] for f in files]
    # 新文件名仍位于第 4 列（索引不变）
    assert rows[0][4].startswith('2024-01-01_00-00-00')
    assert rows[0][4].endswith('.JPG')


def test_update_preview_row_preserves_type_column(tmp_path):
    fi = _fi(tmp_path, 'a.NEF')
    tab = _make_tab(files=[fi])
    dt.DateTab._update_preview(tab)
    iid = fi['_tree_id']

    fi['original_date'] = '2023-05-06 07:08:09'
    fi['status'] = FileStatus.PENDING_DATE_CHANGE
    dt.DateTab._update_preview_row(tab, fi)

    row = tab.date_tree.rows[iid]
    assert row[0] == 1
    assert row[2] == '2023-05-06 07:08:09'
    assert row[6] == '.NEF'
    assert row[dt._ROW_PATH_INDEX] == fi['path']


def test_update_preview_row_rename_mode_preserves_type_column(tmp_path):
    fi = _fi(tmp_path, 'a.MOV', status=FileStatus.PENDING_RENAME)
    fi['_new_filename_display'] = 'new.MOV'
    tab = _make_tab(mode='rename_file', files=[fi])
    dt.DateTab._update_preview(tab)
    iid = fi['_tree_id']
    dt.DateTab._update_preview_row(tab, fi)

    row = tab.date_tree.rows[iid]
    assert row[4] == 'new.MOV'
    assert row[6] == '.MOV'
    assert row[dt._ROW_PATH_INDEX] == fi['path']


def test_refresh_new_filenames_keeps_type_column(tmp_path):
    fi = _fi(tmp_path, 'a.jpg', status=FileStatus.PENDING_RENAME)
    tab = _make_tab(mode='rename_file', files=[fi])
    tab._dir_entries_cache = {str(tmp_path): dt._make_dir_entries([])}
    dt.DateTab._update_preview(tab)
    iid = fi['_tree_id']

    tab._gen_new_name = lambda *a, **k: '2024-01-01_00-00-00.jpg'
    dt.DateTab._refresh_new_filenames(tab)

    row = tab.date_tree.rows[iid]
    assert row[4] == '2024-01-01_00-00-00.jpg'
    assert row[6] == '.jpg'
    assert row[dt._ROW_PATH_INDEX] == fi['path']


# ---------------------------------------------------------------------------
# 排序
# ---------------------------------------------------------------------------

def test_sort_tree_by_type_orders_rows_and_preserves_selection(tmp_path):
    files = [
        _fi(tmp_path, 'b.NEF'),
        _fi(tmp_path, 'a.jpg'),
        _fi(tmp_path, 'noext'),
    ]
    tab = _make_tab(files=files)
    dt.DateTab._update_preview(tab)
    second_iid = files[1]['_tree_id']
    tab.date_tree.selection_add(second_iid)

    dt.DateTab._sort_tree(tab, '类型')
    rows = [tab.date_tree.rows[iid] for iid in tab.date_tree.get_children()]
    assert [row[6] for row in rows] == ['.jpg', '.NEF', dt._('无扩展名')]
    assert tab.date_sort_column == dt._('类型')
    assert tab.date_sort_reverse is False
    # 选中行（a.jpg）重建后仍保持选中，且 _tree_id 同步为新 id
    selected_paths = {tab.date_tree.rows[iid][dt._ROW_PATH_INDEX] for iid in tab.date_tree.selection()}
    assert selected_paths == {files[1]['path']}
    assert all(fi.get('_tree_id') in tab.date_tree.rows for fi in files)

    dt.DateTab._sort_tree(tab, '类型')
    rows = [tab.date_tree.rows[iid] for iid in tab.date_tree.get_children()]
    assert [row[6] for row in rows] == [dt._('无扩展名'), '.NEF', '.jpg']
    assert tab.date_sort_reverse is True


def test_sort_tree_rebuilds_short_legacy_rows_to_full_width():
    tab = _make_tab()
    tab.date_tree.rows['S1'] = ['1', 'a.jpg', '', '', '', '', '/p/a.jpg']
    tab.date_tree._order.append('S1')
    tab.files_to_process = [{'path': '/p/a.jpg', 'filename': 'a.jpg'}]
    dt.DateTab._sort_tree(tab, '文件名')
    row = tab.date_tree.rows[tab.date_tree.get_children()[0]]
    assert len(row) == dt._ROW_VALUE_COUNT


def test_update_preview_respects_type_sort(tmp_path):
    files = [
        _fi(tmp_path, 'b.NEF'),
        _fi(tmp_path, 'a.jpg'),
    ]
    tab = _make_tab(files=files)
    tab.date_sort_column = '类型'
    tab.date_sort_reverse = False
    dt.DateTab._update_preview(tab)
    rows = [tab.date_tree.rows[iid] for iid in tab.date_tree.get_children()]
    assert [row[6] for row in rows] == ['.jpg', '.NEF']


# ---------------------------------------------------------------------------
# 行路径读取（上下文菜单/删除/批量操作统一走 _row_path）
# ---------------------------------------------------------------------------

def test_remove_items_reads_path_from_new_path_index(tmp_path, monkeypatch):
    keep = _fi(tmp_path, 'keep.jpg')
    drop = _fi(tmp_path, 'drop.jpg')
    tab = _make_tab(files=[keep, drop])
    dt.DateTab._update_preview(tab)
    drop_iid = drop['_tree_id']

    shown = []
    monkeypatch.setattr(dt.messagebox, 'askyesno', lambda *a, **k: True)
    monkeypatch.setattr(dt.messagebox, 'showwarning', lambda *a, **k: shown.append(a))
    dt.DateTab._remove_items(tab, [drop_iid])

    assert [f['path'] for f in tab.files_to_process] == [keep['path']]
    assert shown == []


def test_apply_delete_results_deletes_row_by_new_path_index(tmp_path):
    tab = _make_tab()
    tab.app = type('_App', (), {'release_processing': lambda self: None})()
    tab.status_var = _Var()
    tab._append_log = lambda *a, **k: None
    tab._pulse_progress = lambda *a, **k: None
    f = _fi(tmp_path, 'a.jpg')
    tab.files_to_process = [f]
    dt.DateTab._update_preview(tab)
    iid = f['_tree_id']

    dt.DateTab._apply_delete_results(tab, 1, [], [f['path']])
    assert iid in tab.date_tree.deleted
    assert tab.files_to_process == []


def test_refresh_date_tab_row_keeps_type_and_path(tmp_path):
    from ui.dialogs import _refresh_date_tab_row
    fi = _fi(tmp_path, 'a.JPG')
    tree = _FakeTree()
    iid = tree.insert('', 'end', values=(
        '1', 'a.JPG', '', '', '', '', '.JPG', '2.0 KB', fi['path']))
    _refresh_date_tab_row(tree, iid, fi, None, None, fi['path'])
    row = tree.rows[iid]
    assert row[2] == '2024-01-01 00:00:00'
    assert row[6] == '.JPG'
    assert row[dt._ROW_PATH_INDEX] == fi['path']


# ---------------------------------------------------------------------------
# 语言包
# ---------------------------------------------------------------------------

def test_all_locales_define_type_header_and_keep_key_parity():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    locales = ['zh', 'en', 'fr', 'ru', 'es', 'ar']
    data = {}
    for lang in locales:
        with open(os.path.join(root, 'locales', f'{lang}.json'),
                  encoding='utf-8') as fh:
            data[lang] = json.load(fh)
        assert data[lang].get('类型'), f'{lang} 缺少「类型」键'
        assert data[lang].get('无扩展名'), f'{lang} 缺少「无扩展名」键'
    keys = set(data['zh'])
    for lang in locales[1:]:
        assert set(data[lang]) == keys, f'{lang} 语言包键集合与 zh 不一致'
