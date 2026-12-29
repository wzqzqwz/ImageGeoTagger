"""日期页预览「文件大小」列回归测试（2026-12-29 第三十四轮）

需求：日期处理页「文件预览」增加「文件大小」一列，显示人类可读的文件大小。
实现要点：
- 「文件大小」列追加在 _DATE_COL_IDS 末尾（索引 7），隐藏的文件路径顺延到
  values 最后一项（_ROW_PATH_INDEX == len(_DATE_COL_IDS) == 8）。
- 扫描阶段在后台 worker 内读取文件字节数写入 fi['file_size']，主线程预览
  只读内存数据，不新增逐文件磁盘访问（避免 SMB 网络盘卡死）。
- 大小格式化为 B/KB/MB/GB/TB；缺失/非法值显示语言无关占位符「—」。
- 按「文件大小」排序使用数值键（非字典序），预览刷新保留该排序状态。
- 6 个语言包已有「文件大小」键，无需新增语言键。
"""

import json
import os
import threading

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


def _fi(tmp_path, name, size=1024, status=FileStatus.PENDING_DATE_CHANGE):
    fi = {
        'path': str(tmp_path / name),
        'filename': name,
        'original_date': '2024-01-01 00:00:00',
        'new_date': '2024-01-02 03:04:05',
        'status': status,
    }
    if size is not None:
        fi['file_size'] = size
    return fi


# ---------------------------------------------------------------------------
# 列定义与大小格式化
# ---------------------------------------------------------------------------

def test_date_col_ids_appends_file_size_column_and_path_index():
    assert dt._DATE_COL_IDS[-1] == '文件大小'
    assert dt._DATE_COL_IDS[6] == '类型'
    assert dt._DATE_COL_IDS.count('文件大小') == 1
    assert dt._ROW_PATH_INDEX == len(dt._DATE_COL_IDS) == 8
    assert dt._ROW_VALUE_COUNT == len(dt._DATE_COL_IDS) + 1 == 9


@pytest.mark.parametrize('size, expected', [
    (None, '—'),
    (-1, '—'),
    ('abc', '—'),
    (True, '—'),
    (0, '0 B'),
    (512, '512 B'),
    (1023, '1023 B'),
    (1024, '1.0 KB'),
    (1536, '1.5 KB'),
    (1024 ** 2, '1.00 MB'),
    (5 * 1024 ** 2 + 512 * 1024, '5.50 MB'),
    (1024 ** 3, '1.00 GB'),
    (2 * 1024 ** 4, '2.00 TB'),
])
def test_file_size_text_formats_human_readable(size, expected):
    assert dt._file_size_text(size) == expected


def test_file_size_sort_key_numeric_and_missing():
    assert dt._file_size_sort_key(2048) == 2048
    assert dt._file_size_sort_key(900) < dt._file_size_sort_key(2048)
    assert dt._file_size_sort_key(None) == -1
    assert dt._file_size_sort_key('bad') == -1
    assert dt._file_size_sort_key(-5) == -1
    assert dt._file_size_sort_key(True) == -1


def test_safe_file_size_reads_existing_and_missing(tmp_path):
    f = tmp_path / 'a.bin'
    f.write_bytes(b'x' * 321)
    assert dt._safe_file_size(str(f)) == 321
    assert dt._safe_file_size(str(tmp_path / 'missing.bin')) is None


# ---------------------------------------------------------------------------
# 预览插入与单行刷新
# ---------------------------------------------------------------------------

def test_update_preview_fills_file_size_column_and_keeps_path_hidden(tmp_path):
    files = [
        _fi(tmp_path, 'a.jpg', size=1536),
        _fi(tmp_path, 'b.NEF', size=5 * 1024 ** 2),
        _fi(tmp_path, 'c.jpg', size=None),
    ]
    tab = _make_tab(files=files)
    dt.DateTab._update_preview(tab)

    rows = [tab.date_tree.rows[iid] for iid in tab.date_tree.get_children()]
    assert len(rows) == 3
    for row in rows:
        assert len(row) == dt._ROW_VALUE_COUNT
        assert row[dt._ROW_PATH_INDEX] in {f['path'] for f in files}
    by_name = {row[1]: row for row in rows}
    assert by_name['a.jpg'][7] == '1.5 KB'
    assert by_name['b.NEF'][7] == '5.00 MB'
    assert by_name['c.jpg'][7] == '—'
    assert by_name['b.NEF'][dt._ROW_PATH_INDEX] == files[1]['path']


def test_update_preview_rename_mode_fills_file_size_column(tmp_path):
    files = [
        _fi(tmp_path, 'a.JPG', size=2048, status=FileStatus.PENDING_RENAME),
        _fi(tmp_path, 'b', size=0, status=FileStatus.SKIPPED),
    ]
    tab = _make_tab(mode='rename_file', files=files)
    tab._dir_entries_cache = {str(tmp_path): dt._make_dir_entries([])}
    dt.DateTab._update_preview(tab)

    rows = [tab.date_tree.rows[iid] for iid in tab.date_tree.get_children()]
    assert [row[7] for row in rows] == ['2.0 KB', '0 B']
    assert [row[dt._ROW_PATH_INDEX] for row in rows] == [f['path'] for f in files]
    assert rows[0][4].endswith('.JPG')


def test_update_preview_row_preserves_file_size_column(tmp_path):
    fi = _fi(tmp_path, 'a.NEF', size=1024 * 1024)
    tab = _make_tab(files=[fi])
    dt.DateTab._update_preview(tab)
    iid = fi['_tree_id']

    fi['original_date'] = '2023-05-06 07:08:09'
    fi['status'] = FileStatus.PENDING_DATE_CHANGE
    dt.DateTab._update_preview_row(tab, fi)

    row = tab.date_tree.rows[iid]
    assert row[2] == '2023-05-06 07:08:09'
    assert row[7] == '1.00 MB'
    assert row[dt._ROW_PATH_INDEX] == fi['path']


def test_update_preview_row_rename_mode_preserves_file_size_column(tmp_path):
    fi = _fi(tmp_path, 'a.MOV', size=3072, status=FileStatus.PENDING_RENAME)
    fi['_new_filename_display'] = 'new.MOV'
    tab = _make_tab(mode='rename_file', files=[fi])
    dt.DateTab._update_preview(tab)
    iid = fi['_tree_id']
    dt.DateTab._update_preview_row(tab, fi)

    row = tab.date_tree.rows[iid]
    assert row[4] == 'new.MOV'
    assert row[7] == '3.0 KB'
    assert row[dt._ROW_PATH_INDEX] == fi['path']


def test_refresh_new_filenames_keeps_file_size_column(tmp_path):
    fi = _fi(tmp_path, 'a.jpg', size=4096, status=FileStatus.PENDING_RENAME)
    tab = _make_tab(mode='rename_file', files=[fi])
    tab._dir_entries_cache = {str(tmp_path): dt._make_dir_entries([])}
    dt.DateTab._update_preview(tab)
    iid = fi['_tree_id']

    tab._gen_new_name = lambda *a, **k: '2024-01-01_00-00-00.jpg'
    dt.DateTab._refresh_new_filenames(tab)

    row = tab.date_tree.rows[iid]
    assert row[4] == '2024-01-01_00-00-00.jpg'
    assert row[7] == '4.0 KB'
    assert row[dt._ROW_PATH_INDEX] == fi['path']


# ---------------------------------------------------------------------------
# 排序
# ---------------------------------------------------------------------------

def test_sort_tree_by_file_size_orders_numerically(tmp_path):
    files = [
        _fi(tmp_path, 'big.jpg', size=1024 * 1024),
        _fi(tmp_path, 'small.jpg', size=900),
        _fi(tmp_path, 'mid.jpg', size=2048),
    ]
    tab = _make_tab(files=files)
    dt.DateTab._update_preview(tab)
    tab.date_tree.selection_add(files[1]['_tree_id'])

    dt.DateTab._sort_tree(tab, '文件大小')
    rows = [tab.date_tree.rows[iid] for iid in tab.date_tree.get_children()]
    assert [row[1] for row in rows] == ['small.jpg', 'mid.jpg', 'big.jpg']
    assert tab.date_sort_column == dt._('文件大小')
    assert tab.date_sort_reverse is False
    selected_paths = {tab.date_tree.rows[iid][dt._ROW_PATH_INDEX]
                      for iid in tab.date_tree.selection()}
    assert selected_paths == {files[1]['path']}

    dt.DateTab._sort_tree(tab, '文件大小')
    rows = [tab.date_tree.rows[iid] for iid in tab.date_tree.get_children()]
    assert [row[1] for row in rows] == ['big.jpg', 'mid.jpg', 'small.jpg']
    assert tab.date_sort_reverse is True


def test_update_preview_respects_file_size_sort(tmp_path):
    files = [
        _fi(tmp_path, 'big.jpg', size=1024 * 1024),
        _fi(tmp_path, 'small.jpg', size=900),
        _fi(tmp_path, 'mid.jpg', size=2048),
    ]
    tab = _make_tab(files=files)
    tab.date_sort_column = '文件大小'
    tab.date_sort_reverse = False
    dt.DateTab._update_preview(tab)
    rows = [tab.date_tree.rows[iid] for iid in tab.date_tree.get_children()]
    assert [row[1] for row in rows] == ['small.jpg', 'mid.jpg', 'big.jpg']


# ---------------------------------------------------------------------------
# 扫描阶段写入 file_size
# ---------------------------------------------------------------------------

class _App:
    def __init__(self):
        self.root = None
        self.lock = threading.Lock()

    def post_to_ui(self, fn):
        fn()

    def acquire_processing(self):
        return True

    def release_processing(self):
        pass


def test_scan_thread_records_file_size(tmp_path, monkeypatch):
    (tmp_path / 'photo.jpg').write_bytes(b'x' * 123)
    monkeypatch.setattr(dt, 'log_exc', lambda *a, **k: '')
    monkeypatch.setattr(dt, 'log_warning', lambda *a, **k: '')
    monkeypatch.setattr(dt, 'schedule_folder_cleanup', lambda *a, **k: None)
    monkeypatch.setattr(dt, 'get_existing_datetime', lambda *a, **k: None)
    monkeypatch.setattr(dt, 'get_file_creation_datetime', lambda *a, **k: None)
    monkeypatch.setattr(dt, 'extract_media_datetime_exiftool', lambda *a, **k: None)

    tab = dt.DateTab.__new__(dt.DateTab)
    tab.app = _App()
    tab.status_var = _Var()
    tab.progress_var = _Var()
    tab.files_to_process = []
    tab._update_preview = lambda: None
    tab._append_log = lambda s: None
    tab._set_ui_processing_state = lambda disabled: None
    dt.DateTab._scan_thread(tab, str(tmp_path), 'change_date', False, True)

    assert len(tab.files_to_process) == 1
    assert tab.files_to_process[0]['file_size'] == 123


# ---------------------------------------------------------------------------
# 手动编辑日期后行刷新保留新列
# ---------------------------------------------------------------------------

def test_refresh_date_tab_row_keeps_file_size_and_path(tmp_path):
    from ui.dialogs import _refresh_date_tab_row
    fi = _fi(tmp_path, 'a.JPG', size=2048)
    tree = _FakeTree()
    iid = tree.insert('', 'end', values=(
        '1', 'a.JPG', '', '', '', '', '.JPG', '2.0 KB', fi['path']))
    _refresh_date_tab_row(tree, iid, fi, None, None, fi['path'])
    row = tree.rows[iid]
    assert row[2] == '2024-01-01 00:00:00'
    assert row[6] == '.JPG'
    assert row[7] == '2.0 KB'
    assert row[dt._ROW_PATH_INDEX] == fi['path']


# ---------------------------------------------------------------------------
# 语言包（复用既有「文件大小」键，键集合保持一致）
# ---------------------------------------------------------------------------

def test_all_locales_define_file_size_header_and_keep_key_parity():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    locales = ['zh', 'en', 'fr', 'ru', 'es', 'ar']
    data = {}
    for lang in locales:
        with open(os.path.join(root, 'locales', f'{lang}.json'),
                  encoding='utf-8') as fh:
            data[lang] = json.load(fh)
        assert data[lang].get('文件大小'), f'{lang} 缺少「文件大小」键'
        assert data[lang].get('类型'), f'{lang} 缺少「类型」键'
    keys = set(data['zh'])
    for lang in locales[1:]:
        assert set(data[lang]) == keys, f'{lang} 语言包键集合与 zh 不一致'
