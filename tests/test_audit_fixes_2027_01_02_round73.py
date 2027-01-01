"""第七十三轮回归测试：日期页导入 .igtscan 显示数据不正确与导入缓慢修复

覆盖：
  1. 日期页 .igtscan 保存并恢复导出时的操作模式/跳过选项/重命名前后缀
     （修复默认「更改拍摄日期」模式下导入重命名扫描结果时全部显示
     「无需更改日期」、新文件名为空的问题）；
  2. 旧版 .igtscan 缺省导出设置字段时保持原行为（按当前界面设置重算），
     界面导入路径启用旧文件状态推断以恢复导出前模式；
  3. 导入不再对记录所在目录逐个 listdir（SMB 上数百目录耗时数分钟，与
     地理页导入形成差距），仅用记录文件名在内存构造 provisional 目录索引，
     不再把该索引当作完整目录清单（防止漏迁 .xmp）；
  4. 导入开始即清空旧预览，导入失败/启动失败时恢复原预览；
  5. 导出界面把当前模式/选项/前后缀写入 .igtscan。
"""

import json
import os
import threading
from types import SimpleNamespace

import pytest

import services.scan_result_service as srs
import ui.date_tab as dt_mod
from models.media_file import FileStatus


class _Var:
    def __init__(self, v=None):
        self.v = v

    def get(self):
        return self.v

    def set(self, v):
        self.v = v


class _Btn:
    def __init__(self):
        self.cfg = {}

    def config(self, **kw):
        self.cfg.update(kw)


class _FakeText:
    def __init__(self):
        self.text = ''

    def config(self, **kw):
        pass

    def delete(self, *a):
        self.text = ''

    def insert(self, idx, s):
        self.text += s

    def see(self, *a):
        pass

    def get(self, *a):
        return self.text


class _FakeTree:
    def __init__(self, children=()):
        self.children = list(children)
        self.deleted = []

    def get_children(self):
        return list(self.children)

    def delete(self, *ids):
        self.deleted.extend(ids)
        self.children = [c for c in self.children if c not in ids]


def _make_tab(tmp_path, mode='change_date', post_to_ui=None, lock=None):
    tab = dt_mod.DateTab.__new__(dt_mod.DateTab)
    state = {'lock_held': False, 'preview_calls': 0, 'ui_calls': []}
    lock = lock or threading.RLock()

    def acquire():
        if state['lock_held']:
            return False
        state['lock_held'] = True
        return True

    def release():
        state['lock_held'] = False

    tab.app = SimpleNamespace(
        root=None, lock=lock, _closing=False,
        acquire_processing=acquire, release_processing=release,
        register_thread=lambda t: None,
        post_to_ui=post_to_ui if post_to_ui is not None else (lambda fn: fn()),
    )
    tab.files_to_process = []
    tab._dir_entries_cache = {}
    tab._provisional_dir_entries = set()
    tab._pending_preview_dir_entries = None
    tab._scanning = False
    tab._importing = False
    tab._processing = False
    tab._exporting = False
    tab.operation_mode = _Var(mode)
    tab._applied_mode = mode
    tab.skip_files_with_date = _Var(True)
    tab.skip_existing = _Var(True)
    tab.rename_prefix = _Var('')
    tab.rename_suffix = _Var('')
    tab.selected_directory = _Var(str(tmp_path))
    tab.status_var = _Var('就绪')
    tab.progress_var = _Var(0)
    tab.log_text = _FakeText()
    tab._btn_export = _Btn()
    tab._last_scan_folder = str(tmp_path)
    tab._set_ui_processing_state = lambda disabled: None
    tab._append_log = lambda *a, **k: None

    def fake_preview():
        state['preview_calls'] += 1

    tab._update_preview = fake_preview
    tab._apply_mode_ui = lambda: state['ui_calls'].append('apply_mode_ui')
    tab._state_probe = state
    return tab


def _export(tmp_path, rows, name='scan.igtscan', **kw):
    out = tmp_path / name
    kw.setdefault('source_folder', str(tmp_path))
    srs.export_date_scan_result(str(out), rows, **kw)
    return str(out)


# ---------------------------------------------------------------------------
# 1. 服务层：导出设置字段往返与校验
# ---------------------------------------------------------------------------

class TestR73ServiceOptions:
    def test_roundtrip_saves_and_loads_mode_options_and_rename_params(self, tmp_path):
        out = _export(
            tmp_path,
            [{'path': str(tmp_path / 'a.jpg'), 'filename': 'a.jpg',
              'original_date': '2024-01-01 10:00:00',
              'new_date': '2024-01-01 10:00:00',
              'status': FileStatus.PENDING_RENAME, 'file_size': 1}],
            operation_mode='rename_file', skip_files_with_date=False,
            skip_existing=True, rename_prefix='P_', rename_suffix='_S')
        raw = json.loads(open(out, encoding='utf-8').read())
        assert raw['operation_mode'] == 'rename_file'
        assert raw['skip_files_with_date'] is False
        assert raw['skip_existing'] is True
        assert raw['rename_prefix'] == 'P_'
        assert raw['rename_suffix'] == '_S'
        _recs, meta = srs.load_date_scan_result(out)
        assert meta['operation_mode'] == 'rename_file'
        assert meta['skip_files_with_date'] is False
        assert meta['skip_existing'] is True
        assert meta['rename_prefix'] == 'P_'
        assert meta['rename_suffix'] == '_S'

    def test_legacy_file_without_options_loads_none(self, tmp_path):
        out = tmp_path / 'legacy.igtscan'
        out.write_text(json.dumps({
            'format': srs.DATE_SCAN_RESULT_FORMAT, 'version': 1,
            'files': [{'path': str(tmp_path / 'a.jpg'),
                       'original_date': '2024-01-01 10:00:00'}],
        }, ensure_ascii=False), encoding='utf-8')
        _recs, meta = srs.load_date_scan_result(str(out))
        assert meta['operation_mode'] is None
        assert meta['skip_files_with_date'] is None
        assert meta['skip_existing'] is None
        assert meta['rename_prefix'] is None and meta['rename_suffix'] is None

    @pytest.mark.parametrize('patch', [
        {'operation_mode': 'bogus'}, {'operation_mode': 1},
        {'skip_files_with_date': 'yes'}, {'skip_existing': 1},
        {'rename_prefix': 5}, {'rename_suffix': ['x']},
    ])
    def test_load_rejects_malformed_option_fields(self, tmp_path, patch):
        out = _export(tmp_path, [{
            'path': str(tmp_path / 'a.jpg'), 'filename': 'a.jpg',
            'original_date': '2024-01-01 10:00:00', 'new_date': None,
            'status': FileStatus.PENDING_RENAME,
        }])
        data = json.loads(open(out, encoding='utf-8').read())
        data.update(patch)
        open(out, 'w', encoding='utf-8').write(
            json.dumps(data, ensure_ascii=False))
        with pytest.raises(srs.ScanResultError):
            srs.load_date_scan_result(out)


# ---------------------------------------------------------------------------
# 2. 导出界面写入当前模式/选项/前后缀
# ---------------------------------------------------------------------------

class TestR73ExportOptions:
    def test_export_results_writes_current_mode_options_and_params(
            self, tmp_path, monkeypatch):
        tab = _make_tab(tmp_path, mode='rename_file')
        tab.skip_files_with_date.set(False)
        tab.skip_existing.set(False)
        tab.rename_prefix.set('PRE_')
        tab.rename_suffix.set('_SUF')
        tab.files_to_process = [{
            'path': str(tmp_path / 'a.jpg'), 'filename': 'a.jpg',
            'original_date': '2024-01-01 10:00:00', 'new_date': None,
            'status': FileStatus.PENDING_RENAME, 'file_size': 1,
        }]
        target = tmp_path / 'out.igtscan'
        monkeypatch.setattr('ui.native_dialog.asksavefilename',
                            lambda **kw: str(target))
        monkeypatch.setattr(dt_mod, 'messagebox', SimpleNamespace(
            showinfo=lambda *a, **k: None, showwarning=lambda *a, **k: None,
            showerror=lambda *a, **k: None))

        class _SyncThread:
            def __init__(self, target=None, **kw):
                self._t = target

            def start(self):
                self._t()

        monkeypatch.setattr(dt_mod.threading, 'Thread', _SyncThread)
        tab.export_results()

        raw = json.loads(target.read_text(encoding='utf-8'))
        assert raw['operation_mode'] == 'rename_file'
        assert raw['skip_files_with_date'] is False
        assert raw['skip_existing'] is False
        assert raw['rename_prefix'] == 'PRE_'
        assert raw['rename_suffix'] == '_SUF'


# ---------------------------------------------------------------------------
# 3. 导入恢复模式/选项/前后缀（修复默认模式下全部显示「无需更改日期」）
# ---------------------------------------------------------------------------

class TestR73ImportRestoreOptions:
    def test_import_restores_saved_rename_mode_and_params(self, tmp_path):
        rows = [
            {'path': str(tmp_path / 'a.jpg'), 'filename': 'a.jpg',
             'original_date': '2024-01-01 10:00:00', 'new_date': None,
             'status': FileStatus.PENDING_RENAME, 'file_size': 1},
            {'path': str(tmp_path / '2024-02-02_03-04-05.jpg'),
             'filename': '2024-02-02_03-04-05.jpg',
             'original_date': '2024-02-02 03:04:05',
             'new_date': '2024-02-02 03:04:05',
             'status': FileStatus.PENDING_RENAME, 'file_size': 2},
        ]
        out = _export(tmp_path, rows, operation_mode='rename_file',
                      skip_files_with_date=False, skip_existing=True,
                      rename_prefix='PRE_', rename_suffix='_SUF')
        queued = []
        tab = _make_tab(tmp_path, mode='change_date',
                        post_to_ui=lambda fn: queued.append(fn))
        tab.skip_files_with_date.set(True)
        old_rows = [{'path': '/old.jpg', 'filename': 'old.jpg'}]
        tab.files_to_process = list(old_rows)

        tab._import_scan_result_thread(str(out), 'change_date', True, True)

        # 队列：先同步界面设置，再原子应用导入结果，最后解锁
        assert len(queued) >= 2
        assert tab.files_to_process == old_rows, '执行回调前未应用任何结果'
        queued[0]()
        assert tab.operation_mode.get() == 'rename_file'
        assert tab._applied_mode == 'rename_file'
        assert tab.skip_files_with_date.get() is False
        assert tab.skip_existing.get() is True
        assert tab.rename_prefix.get() == 'PRE_'
        assert tab.rename_suffix.get() == '_SUF'
        assert tab._state_probe['ui_calls'] == ['apply_mode_ui']
        assert tab.files_to_process == old_rows, '同步设置不提前替换列表'

        queued[1]()
        by_name = {r['filename']: r for r in tab.files_to_process}
        assert len(by_name) == 2
        assert by_name['a.jpg']['status'] == FileStatus.PENDING_RENAME
        assert by_name['2024-02-02_03-04-05.jpg']['status'] == FileStatus.PENDING_RENAME
        assert tab._state_probe['preview_calls'] == 1
        assert tab.status_var.get() == dt_mod._('导入完成: ') + '2' + dt_mod._(' 个文件')

        for fn in queued[2:]:
            fn()
        assert tab._scanning is False and tab._importing is False
        assert tab._state_probe['lock_held'] is False

    def test_import_rename_mode_saved_with_skip_restores_skipped_status(self, tmp_path):
        rows = [
            {'path': str(tmp_path / '2024-02-02_03-04-05.jpg'),
             'filename': '2024-02-02_03-04-05.jpg',
             'original_date': '2024-02-02 03:04:05',
             'new_date': '2024-02-02 03:04:05',
             'status': FileStatus.SKIPPED, 'file_size': 2},
            {'path': str(tmp_path / 'plain.jpg'), 'filename': 'plain.jpg',
             'original_date': '2024-02-02 03:04:05', 'new_date': None,
             'status': FileStatus.PENDING_RENAME, 'file_size': 1},
        ]
        # 导出时勾选了「文件名有日期跳过」，状态为 SKIPPED + PENDING_RENAME
        out = _export(tmp_path, rows, operation_mode='rename_file',
                      skip_files_with_date=True, skip_existing=True)
        # 当前界面为默认更改日期模式，导入后应恢复为重命名模式并按导出选项重算
        tab = _make_tab(tmp_path, mode='change_date')
        tab._import_scan_result_thread(str(out), 'change_date', True, True)
        by_name = {r['filename']: r for r in tab.files_to_process}
        assert tab.operation_mode.get() == 'rename_file'
        assert by_name['2024-02-02_03-04-05.jpg']['status'] == FileStatus.SKIPPED
        assert by_name['plain.jpg']['status'] == FileStatus.PENDING_RENAME

    def test_import_legacy_file_keeps_current_mode_behavior(self, tmp_path):
        out = _export(tmp_path, [{
            'path': str(tmp_path / 'a.jpg'), 'filename': 'a.jpg',
            'original_date': '2024-01-01 10:00:00',
            'new_date': '2024-01-01 10:00:00',
            'status': FileStatus.PENDING_RENAME, 'file_size': 1,
        }], source_folder=str(tmp_path))
        queued = []
        tab = _make_tab(tmp_path, mode='change_date',
                        post_to_ui=lambda fn: queued.append(fn))
        tab._import_scan_result_thread(str(out), 'change_date', True, True)
        # 未启用旧文件推断时：无导出设置字段不多投递同步回调，首个回调即应用
        queued[0]()
        assert tab.operation_mode.get() == 'change_date'
        assert tab._state_probe['ui_calls'] == []
        assert tab.files_to_process[0]['status'] == FileStatus.NO_DATE_NEEDED

    def test_infer_legacy_options_from_saved_statuses(self):
        records = [
            {'path': '/a.jpg', 'filename': 'a.jpg',
             'original_date': '2024-01-01 10:00:00',
             'new_date': '2024-01-01 10:00:00',
             'status': FileStatus.PENDING_RENAME},
            {'path': '/b.jpg', 'filename': 'b.jpg',
             'original_date': '2024-01-01 10:00:00', 'new_date': None,
             'status': FileStatus.PENDING_RENAME},
        ]
        info = srs.infer_date_scan_options(records)
        assert info == {'operation_mode': 'rename_file',
                        'skip_files_with_date': False,
                        'skip_existing': None}
        # 全部带文件名日期记录被跳过 → 导出时勾选了「文件名有日期跳过」
        records[0]['status'] = FileStatus.SKIPPED
        info = srs.infer_date_scan_options(records)
        assert info['operation_mode'] == 'rename_file'
        assert info['skip_files_with_date'] is True
        # 更改日期模式：已有日期记录全为无需更改 → skip_existing True
        cd = [
            {'original_date': '2024-01-01 10:00:00',
             'new_date': '2024-01-01 10:00:00',
             'status': FileStatus.NO_DATE_NEEDED},
        ]
        info = srs.infer_date_scan_options(cd)
        assert info == {'operation_mode': 'change_date',
                        'skip_files_with_date': None,
                        'skip_existing': True}
        # 模式混杂/无状态 → 无法判定
        mixed = [dict(records[0], status=FileStatus.PENDING_RENAME),
                 dict(cd[0])]
        assert srs.infer_date_scan_options(mixed) == {
            'operation_mode': None,
            'skip_files_with_date': None, 'skip_existing': None}

    def test_legacy_rename_export_imported_in_default_mode_restores_rename_preview(
            self, tmp_path):
        # 复现用户文件：v3.1.69 导出的旧 .igtscan（无设置字段），全部状态
        # pending_rename、部分记录带文件名日期；默认更改日期模式导入
        rows = [
            {'path': str(tmp_path / 'IMG_20240318_140243.jpg'),
             'filename': 'IMG_20240318_140243.jpg',
             'original_date': '2024-03-18 14:02:44',
             'new_date': '2024-03-18 14:02:43',
             'status': FileStatus.PENDING_RENAME, 'file_size': 100},
            {'path': str(tmp_path / 'plain.jpg'), 'filename': 'plain.jpg',
             'original_date': '2024-01-01 10:00:00', 'new_date': None,
             'status': FileStatus.PENDING_RENAME, 'file_size': 50},
        ]
        out = _export(tmp_path, rows, source_folder=str(tmp_path))
        queued = []
        tab = _make_tab(tmp_path, mode='change_date',
                        post_to_ui=lambda fn: queued.append(fn))
        tab._import_scan_result_thread(str(out), 'change_date', True, True,
                                       infer_legacy=True)
        assert len(queued) >= 2
        queued[0]()
        assert tab.operation_mode.get() == 'rename_file'
        assert tab._applied_mode == 'rename_file'
        assert tab.skip_files_with_date.get() is False
        assert tab._state_probe['ui_calls'] == ['apply_mode_ui']
        queued[1]()
        by_name = {r['filename']: r for r in tab.files_to_process}
        assert by_name['IMG_20240318_140243.jpg']['status'] == FileStatus.PENDING_RENAME
        assert by_name['plain.jpg']['status'] == FileStatus.PENDING_RENAME


# ---------------------------------------------------------------------------
# 4. 导入零目录 listdir、内存 provisional 索引与已有索引复用
# ---------------------------------------------------------------------------

class TestR73NoDirListingImport:
    def test_import_does_not_listdir_dirs_and_marks_provisional(
            self, tmp_path, monkeypatch):
        rows = []
        dirs = []
        for i in range(12):
            d = tmp_path / f'd{i}'
            d.mkdir()
            f = d / f'f{i}.jpg'
            f.write_bytes(b'x')
            dirs.append(str(d))
            rows.append({'path': str(f), 'filename': f.name,
                         'original_date': '2024-01-01 10:00:00',
                         'new_date': None,
                         'status': FileStatus.PENDING_RENAME, 'file_size': 1})
        out = _export(tmp_path, rows, operation_mode='rename_file',
                      skip_files_with_date=False)
        tab = _make_tab(tmp_path, mode='rename_file')

        real_listdir = os.listdir
        calls = []

        def wrapped(path):
            if str(path) in set(dirs):
                calls.append(str(path))
            return real_listdir(path)

        monkeypatch.setattr(dt_mod.os, 'listdir', wrapped)
        tab._import_scan_result_thread(str(out), 'rename_file', False, True)

        assert calls == [], '导入不得对记录目录 listdir'
        for d in dirs:
            assert d in tab._dir_entries_cache
            assert d in tab._provisional_dir_entries
        cache = tab._new_name_cache()
        # 临时索引只含记录文件名，可 O(1) 判重且不触发磁盘 listdir
        assert tab._path_exists(os.path.join(dirs[0], 'f0.jpg'), cache) is True
        assert tab._path_exists(os.path.join(dirs[0], 'other.jpg'), cache) is False

    def test_reuses_verified_session_dir_index_without_listdir(
            self, tmp_path, monkeypatch):
        sub = tmp_path / 'sub'
        sub.mkdir()
        src = sub / 'a.jpg'
        src.write_bytes(b'x')
        out = _export(tmp_path, [{
            'path': str(src), 'filename': src.name,
            'original_date': '2024-01-01 10:00:00', 'new_date': None,
            'status': FileStatus.PENDING_RENAME, 'file_size': 1,
        }], operation_mode='rename_file', skip_files_with_date=False)
        tab = _make_tab(tmp_path, mode='rename_file')
        cached = (set(['a.jpg', 'a.jpg.xmp', 'notes.txt']),
                  set(['a.jpg', 'a.jpg.xmp', 'notes.txt']))
        tab._dir_entries_cache = {str(sub): cached}

        real_listdir = os.listdir

        def guard(path):
            if str(path) == str(sub):
                raise AssertionError('已有索引目录不应重复 listdir')
            return real_listdir(path)

        monkeypatch.setattr(dt_mod.os, 'listdir', guard)
        tab._import_scan_result_thread(str(out), 'rename_file', False, True)

        assert len(tab.files_to_process) == 1
        entry = tab._dir_entries_cache[str(sub)]
        assert 'a.jpg.xmp' in entry[0] and 'notes.txt' in entry[0]
        # 复用已验证索引的目录不再是 provisional（可继续做 sidecar 预判优化）
        assert str(sub) not in tab._provisional_dir_entries
        # 复制的集合与旧索引隔离，后续改名预留不会污染原集合
        entry[0].add('new_reserved.jpg')
        assert 'new_reserved.jpg' not in cached[0]

    def test_preview_new_names_compute_without_listdir(
            self, tmp_path, monkeypatch):
        # 用户真实场景规模缩影：12 个目录 12 条待重命名记录，导入与预览
        # 新文件名计算都不对目录 listdir
        rows = []
        dirs = []
        for i in range(12):
            d = tmp_path / f'd{i}'
            d.mkdir()
            f = d / f'IMG_{i:04d}.JPG'
            f.write_bytes(b'x')
            dirs.append(str(d))
            rows.append({'path': str(f), 'filename': f.name,
                         'original_date': '2024-03-18 14:02:44',
                         'new_date': None,
                         'status': FileStatus.PENDING_RENAME, 'file_size': 1})
        out = _export(tmp_path, rows, operation_mode='rename_file',
                      skip_files_with_date=False)
        tab = _make_tab(tmp_path, mode='rename_file')
        tab.skip_files_with_date.set(False)

        real_listdir = os.listdir

        def guard(path):
            if str(path) in set(dirs):
                raise AssertionError('导入/预览不得 listdir 记录目录')
            return real_listdir(path)

        monkeypatch.setattr(dt_mod.os, 'listdir', guard)
        tab._import_scan_result_thread(str(out), 'rename_file', False, True)
        tab._name_exists_cache = tab._new_name_cache()
        names = [tab._compute_new_filename_display(r)
                 for r in tab.files_to_process]
        assert names == ['2024-03-18_14-02-44.JPG'] * 12

    def test_batch_rename_handles_disk_conflict_absent_from_provisional_index(
            self, tmp_path, monkeypatch):
        sub = tmp_path / 'sub'
        sub.mkdir()
        raw = sub / 'IMG_0001.jpg'
        raw.write_bytes(b'source')
        out = _export(tmp_path, [{
            'path': str(raw), 'filename': raw.name,
            'original_date': '2024-01-01 10:00:00', 'new_date': None,
            'status': FileStatus.PENDING_RENAME, 'file_size': 6,
        }], operation_mode='rename_file', skip_files_with_date=False)
        # 导出后磁盘上新增了目标名文件（不在扫描记录里，provisional 索引看不到）
        extra = sub / '2024-01-01_10-00-00.jpg'
        extra.write_bytes(b'occupy')
        tab = _make_tab(tmp_path, mode='rename_file')
        tab._import_scan_result_thread(str(out), 'rename_file', False, True)
        fi = tab.files_to_process[0]
        assert str(sub) in tab._provisional_dir_entries

        tab._gen_new_name = lambda *a, **kw: '2024-01-01_10-00-00.jpg'

        class _InlinePool:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def submit(self, fn, *a, **kw):
                return fn(*a, **kw)

        class _SyncThread:
            def __init__(self, target=None, **kw):
                self._t = target

            def start(self):
                self._t()

        monkeypatch.setattr(dt_mod.threading, 'Thread', _SyncThread)
        monkeypatch.setattr(dt_mod, 'io_pool', lambda: _InlinePool())
        monkeypatch.setattr(dt_mod.messagebox, 'askyesno', lambda *a, **k: True)
        monkeypatch.setattr(dt_mod.messagebox, 'showinfo', lambda *a, **k: None)
        monkeypatch.setattr(dt_mod.messagebox, 'showwarning', lambda *a, **k: None)
        monkeypatch.setattr(dt_mod, 'schedule_folder_cleanup', lambda *a, **k: None)
        tab._apply_rename_results = lambda items: [
            r.update(path=t, filename=n) for r, t, n in items]

        tab._batch_rename_items([], {str(raw): fi}, files=[fi])

        # 实际 rename 由 _no_clobber_rename 防覆盖并自动递增 _001，绝不覆盖磁盘文件
        assert extra.read_bytes() == b'occupy'
        assert (sub / '2024-01-01_10-00-00_001.jpg').read_bytes() == b'source'
        assert not raw.exists()


# ---------------------------------------------------------------------------
# 5. 导入开始清空旧预览，失败时恢复
# ---------------------------------------------------------------------------

class TestR73PreviewClearing:
    def _prep_import_tab(self, tmp_path, monkeypatch):
        scan_file = tmp_path / 'd.igtscan'
        srs.export_date_scan_result(str(scan_file), [{
            'path': str(tmp_path / 'a.jpg'), 'filename': 'a.jpg',
            'original_date': '2024-01-01 10:00:00', 'new_date': None,
            'status': FileStatus.PENDING_DATE_CHANGE, 'file_size': 1,
        }], source_folder=str(tmp_path))
        tab = _make_tab(tmp_path)
        tab.files_to_process = [{'path': str(tmp_path / 'old.jpg'),
                                 'filename': 'old.jpg'}]
        tab._date_row_index = {'x': 'i1'}
        tab.date_tree = _FakeTree(['i1', 'i2'])
        monkeypatch.setattr(dt_mod, 'messagebox', SimpleNamespace(
            showinfo=lambda *a, **k: None, showwarning=lambda *a, **k: None,
            showerror=lambda *a, **k: None))

        class _NoStartThread:
            def __init__(self, target=None, args=(), **kw):
                self.target, self.args = target, args

            def start(self):
                pass

        monkeypatch.setattr(dt_mod.threading, 'Thread', _NoStartThread)
        return tab, scan_file

    def test_start_import_clears_stale_preview_and_failure_restores(self, tmp_path,
                                                                     monkeypatch):
        tab, scan_file = self._prep_import_tab(tmp_path, monkeypatch)
        ok = tab.start_scan_import(str(scan_file))
        assert ok is True
        assert tab.date_tree.deleted == ['i1', 'i2']
        assert tab.date_tree.get_children() == []
        assert tab._import_preview_cleared is True
        # 列表数据在应用成功前保留，供失败恢复
        assert tab.files_to_process[0]['filename'] == 'old.jpg'

        tab._fail_import_scan('模拟读取失败')
        assert tab._import_preview_cleared is False
        assert tab._state_probe['preview_calls'] == 1
        assert tab.files_to_process[0]['filename'] == 'old.jpg'

    def test_start_import_thread_failure_restores_preview_and_lock(self, tmp_path,
                                                                    monkeypatch):
        tab, scan_file = self._prep_import_tab(tmp_path, monkeypatch)

        class _BadThread:
            def __init__(self, *a, **k):
                pass

            def start(self):
                raise RuntimeError('thread start failed')

        monkeypatch.setattr(dt_mod.threading, 'Thread', _BadThread)
        with pytest.raises(RuntimeError):
            tab.start_scan_import(str(scan_file))
        assert tab._import_preview_cleared is False
        assert tab._state_probe['preview_calls'] == 1
        assert tab._scanning is False and tab._importing is False
        assert tab._state_probe['lock_held'] is False
