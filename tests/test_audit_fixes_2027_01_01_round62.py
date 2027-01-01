"""第六十二轮审核确认问题回归测试（2027-01-01）

覆盖范围：
- R62-1（P2）：日期页 .igtscan 导入预填的目录索引不含 .xmp/非媒体文件/子目录，
  导致 _path_exists 误判不存在、批量重命名漏随迁 .xmp 及同名冲突漏判
- R62-2（P2）：导出/导入丢失 manual_edit_date / manual_rename 与状态，导入后按模式
  重算状态，破坏手动修改保护，可能被旧文件名日期覆盖
- R62-3（P3）：导入 worker 直接写 _dir_entries_cache/_last_scan_folder/_scanning，
  且结果分多个 UI 队列回调非原子应用；导入期间按钮提示误报「正在扫描中」
- O1（观察项加固）：ExifTool 常驻 stderr 兜底路径只滤当前 marker，迟到旧标记可能混入
- O2（观察项加固）：macOS 源码缓存启动清理无差别删除其它存活进程正在构建的 .tmp 目录
"""

import io
import json
import os
import threading
import time
from collections import deque
from types import SimpleNamespace

import pytest

import main as main_mod
import services.scan_result_service as srs
import ui.date_tab as dt
import utils.exif_utils as eu
from models.media_file import FileStatus


class _Var:
    def __init__(self, v=None):
        self.v = v

    def get(self):
        return self.v

    def set(self, v):
        self.v = v


class _Btn:
    def config(self, **kw):
        pass


class _SyncThread:
    def __init__(self, group=None, target=None, name=None, args=(), kwargs=None,
                 daemon=None, **kw):
        self._target = target
        self._args = args or ()
        self._kwargs = kwargs or {}

    def start(self):
        if self._target:
            self._target(*self._args, **self._kwargs)


class _FakeText:
    def config(self, **kw):
        pass

    def delete(self, *a):
        pass

    def insert(self, *a):
        pass


def _make_tab(tmp_path, mode='change_date', post_to_ui=None):
    tab = dt.DateTab.__new__(dt.DateTab)
    state = {'lock_held': False, 'preview_calls': 0, 'ui_states': []}
    lock = threading.RLock()

    def acquire():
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
    tab._pending_preview_dir_entries = None
    tab._scanning = False
    tab._importing = False
    tab._processing = False
    tab._exporting = False
    tab.operation_mode = _Var(mode)
    tab.skip_files_with_date = _Var(True)
    tab.skip_existing = _Var(True)
    tab.selected_directory = _Var(str(tmp_path))
    tab.status_var = _Var('就绪')
    tab.progress_var = _Var(0)
    tab.log_text = _FakeText()
    tab.rename_prefix = _Var('')
    tab.rename_suffix = _Var('')
    tab._stop_event = threading.Event()
    tab._btn_export = _Btn()
    tab._btn_clear = _Btn()
    tab.scan_btn = _Btn()
    tab.process_btn = _Btn()
    tab._last_scan_folder = str(tmp_path)
    tab._set_ui_processing_state = lambda disabled: state['ui_states'].append(disabled)
    tab._update_preview = lambda: state.__setitem__(
        'preview_calls', state['preview_calls'] + 1)
    tab._append_log = lambda *a, **k: None
    tab._state_probe = state
    return tab


def _write_export(tmp_path, rows, name='scan.igtscan', source_folder=''):
    out = tmp_path / name
    srs.export_date_scan_result(
        str(out), rows, source_folder=str(source_folder or tmp_path))
    return str(out)


# ---------------------------------------------------------------------------
# R62-1：目录索引完整性（.xmp / 非媒体 / 子目录 / 冲突预判）
# ---------------------------------------------------------------------------

class TestR62DirIndexCompleteness:
    def test_import_builds_provisional_index_without_listdir(
            self, tmp_path, monkeypatch):
        sub = tmp_path / 'sub'
        sub.mkdir()
        raw = sub / 'IMG_0001.CR3'
        raw.write_bytes(b'raw')
        (sub / 'IMG_0001.CR3.xmp').write_text('<xmp/>', encoding='utf-8')
        (sub / 'notes.txt').write_text('keep', encoding='utf-8')
        (sub / '2024-01-01_10-00-00').mkdir()  # 同名候选目标为目录也算冲突
        rows = [
            {'path': str(raw), 'filename': raw.name,
             'original_date': '2024-01-01 10:00:00',
             'new_date': '2024-01-01 10:00:00',
             'status': FileStatus.PENDING_RENAME, 'file_size': 3},
        ]
        out = _write_export(tmp_path, rows)
        tab = _make_tab(tmp_path, mode='rename_file')
        tab._provisional_dir_entries = set()
        real_listdir = os.listdir

        def guard_listdir(p):
            if os.path.abspath(str(p)) == os.path.abspath(str(sub)):
                raise AssertionError('导入不得对目录 listdir（SMB 上极慢）')
            return real_listdir(p)

        monkeypatch.setattr(os, 'listdir', guard_listdir)
        tab._import_scan_result_thread(str(out), 'rename_file', False, False)

        entry = tab._dir_entries_cache.get(str(sub))
        assert entry is not None
        exact, lower = entry
        # 由扫描记录文件名构造的临时索引：已知本批扫描到的媒体文件名
        assert raw.name in exact and raw.name.lower() in lower
        assert str(sub) in tab._provisional_dir_entries

        # 主线程预览查重也只读内存临时索引，不再 listdir
        cache = tab._new_name_cache()
        assert tab._path_exists(str(raw), cache) is True
        assert tab._path_exists(str(sub / 'new_name.jpg'), cache) is False

    def test_import_then_batch_rename_moves_xmp_sidecar_end_to_end(
            self, tmp_path, monkeypatch):
        sub = tmp_path / 'sub'
        sub.mkdir()
        raw = sub / 'IMG_0001.NEF'
        raw.write_bytes(b'raw-bytes')
        xmp = sub / 'IMG_0001.NEF.xmp'
        xmp.write_text('SIDEcar-content', encoding='utf-8')
        out = _write_export(tmp_path, [{
            'path': str(raw), 'filename': raw.name,
            'original_date': '2024-01-01 10:00:00',
            'new_date': '2024-01-01 10:00:00',
            'status': FileStatus.PENDING_RENAME, 'file_size': 9,
        }])
        tab = _make_tab(tmp_path, mode='rename_file')
        tab._import_scan_result_thread(str(out), 'rename_file', False, False)

        fi = next(r for r in tab.files_to_process if r['path'] == str(raw))
        tab._gen_new_name = lambda *a, **kw: '2024-01-01_10-00-00.NEF'

        class _InlinePool:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def submit(self, fn, *a, **kw):
                return fn(*a, **kw)

        # 只让外层批处理线程同步跑；内部 io_pool 用内联池避免 ThreadPoolExecutor
        # 常驻 worker 被 _SyncThread 拉进主线程死循环
        monkeypatch.setattr(dt.threading, 'Thread', _SyncThread)
        monkeypatch.setattr(dt, 'io_pool', lambda: _InlinePool())
        monkeypatch.setattr(dt.messagebox, 'askyesno', lambda *a, **k: True)
        monkeypatch.setattr(dt.messagebox, 'showinfo', lambda *a, **k: None)
        monkeypatch.setattr(dt.messagebox, 'showwarning', lambda *a, **k: None)
        monkeypatch.setattr(dt, 'schedule_folder_cleanup', lambda *a, **k: None)
        monkeypatch.setattr(tab, '_apply_rename_results',
                            lambda items: [r.update(path=t, filename=n)
                                           for r, t, n in items])

        tab._batch_rename_items([], {str(raw): fi}, files=[fi])

        dst = sub / '2024-01-01_10-00-00.NEF'
        assert dst.is_file()
        assert not raw.exists()
        assert (sub / '2024-01-01_10-00-00.NEF.xmp').read_text(
            encoding='utf-8') == 'SIDEcar-content'
        assert not xmp.exists(), '导入后批量重命名不得因残缺索引漏迁 .xmp'

    def test_import_preview_detects_conflict_from_scan_records(
            self, tmp_path, monkeypatch):
        sub = tmp_path / 'sub'
        sub.mkdir()
        src = sub / 'IMG_0001.JPG'
        src.write_bytes(b'a')
        existing = sub / '2024-01-01_10-00-00.JPG'
        existing.write_bytes(b'occupies-target')
        out = _write_export(tmp_path, [
            {'path': str(src), 'filename': src.name,
             'original_date': '2024-01-01 10:00:00',
             'new_date': None, 'status': FileStatus.PENDING_RENAME,
             'file_size': 1},
            {'path': str(existing), 'filename': existing.name,
             'original_date': '2024-01-01 10:00:00',
             'new_date': None, 'status': FileStatus.PENDING_RENAME,
             'file_size': 17},
        ])
        tab = _make_tab(tmp_path, mode='rename_file')
        tab._provisional_dir_entries = set()
        real_listdir = os.listdir

        def guard_listdir(p):
            if os.path.abspath(str(p)) == os.path.abspath(str(sub)):
                raise AssertionError('导入不得对目录 listdir')
            return real_listdir(p)

        monkeypatch.setattr(os, 'listdir', guard_listdir)
        tab._import_scan_result_thread(str(out), 'rename_file', False, False)

        cache = tab._new_name_cache()
        assert tab._path_exists(str(existing), cache) is True
        entry = cache[dt._dir_entries_key(str(sub))]
        assert existing.name in entry[0]
        # 同批另一条记录已占用该目标名：预览应显示 _001 而不是覆盖冲突
        tab._name_exists_cache = cache
        fi = next(r for r in tab.files_to_process if r['path'] == str(src))
        assert tab._compute_new_filename_display(fi) == '2024-01-01_10-00-00_001.JPG'

    def test_import_unmounted_dir_entry_is_marked_provisional(
            self, tmp_path, monkeypatch):
        missing_dir = str(tmp_path / 'not_mounted')
        ghost = os.path.join(missing_dir, 'a.jpg')
        out = _write_export(tmp_path, [{
            'path': ghost, 'filename': 'a.jpg',
            'original_date': '2024-01-01 10:00:00', 'new_date': None,
            'status': FileStatus.PENDING_RENAME, 'file_size': None,
        }])
        tab = _make_tab(tmp_path, mode='rename_file')
        tab._provisional_dir_entries = set()
        real_listdir = os.listdir

        def guard_listdir(p):
            if str(p) == missing_dir:
                raise AssertionError('导入不得对目录 listdir')
            return real_listdir(p)

        monkeypatch.setattr(os, 'listdir', guard_listdir)
        tab._import_scan_result_thread(str(out), 'rename_file', False, False)

        # 未挂载目录仍按记录建临时索引，但登记为 provisional：
        # 预览可查重且不访问磁盘，批量重命名不得据此误判 sidecar 不存在
        assert missing_dir in tab._dir_entries_cache
        assert missing_dir in tab._provisional_dir_entries
        cache = tab._new_name_cache()
        assert tab._path_exists(ghost, cache) is True


# ---------------------------------------------------------------------------
# R62-2：手动编辑/手动重命名标记与状态保护
# ---------------------------------------------------------------------------

class TestR62ManualFlagsPreserved:
    def test_service_roundtrip_serializes_flags_and_status_as_json_scalars(
            self, tmp_path):
        p1 = str(tmp_path / 'm1.jpg')
        p2 = str(tmp_path / 'm2.jpg')
        rows = [
            {'path': p1, 'filename': 'm1.jpg',
             'original_date': '2030-01-02 03:04:05', 'new_date': '2020-01-01 10:00:00',
             'status': FileStatus.MANUALLY_EDITED, 'manual_edit_date': True,
             'file_size': 10},
            {'path': p2, 'filename': 'm2.jpg',
             'original_date': '2024-02-03 04:05:06', 'new_date': None,
             'status': FileStatus.MANUALLY_RENAMED, 'manual_rename': True,
             'file_size': 11},
        ]
        out = _write_export(tmp_path, rows)
        raw_json = json.loads(open(out, encoding='utf-8').read())
        assert raw_json['files'][0]['status'] == 'manually_edited'
        assert raw_json['files'][0]['manual_edit_date'] is True
        assert raw_json['files'][1]['status'] == 'manually_renamed'
        assert raw_json['files'][1]['manual_rename'] is True

        recs, _meta = srs.load_date_scan_result(out)
        assert recs[0]['manual_edit_date'] is True
        assert recs[0]['status'] == FileStatus.MANUALLY_EDITED
        assert recs[1]['manual_rename'] is True
        assert recs[1]['status'] == FileStatus.MANUALLY_RENAMED

    @pytest.mark.parametrize('patch', [
        {'manual_edit_date': 'yes'},
        {'manual_rename': 1},
        {'status': 'not-a-real-status'},
        {'status': 123},
    ])
    def test_service_load_rejects_malformed_manual_fields(self, tmp_path, patch):
        out = _write_export(tmp_path, [{
            'path': str(tmp_path / 'a.jpg'), 'filename': 'a.jpg',
            'original_date': None, 'new_date': '2024-01-01 00:00:00',
            'status': FileStatus.PENDING_DATE_CHANGE,
        }])
        data = json.load(open(out, encoding='utf-8'))
        data['files'][0].update(patch)
        open(out, 'w', encoding='utf-8').write(json.dumps(data, ensure_ascii=False))
        with pytest.raises(srs.ScanResultError):
            srs.load_date_scan_result(out)

    def test_import_manual_edit_not_overwritten_by_filename_date(self, tmp_path):
        out = _write_export(tmp_path, [{
            'path': str(tmp_path / 'manual.jpg'), 'filename': 'manual.jpg',
            'original_date': '2030-01-02 03:04:05',
            'new_date': '2020-01-01 10:00:00',
            'status': FileStatus.MANUALLY_EDITED,
            'manual_edit_date': True, 'file_size': 10,
        }])
        tab = _make_tab(tmp_path, mode='change_date')
        tab.skip_existing.set(False)
        tab._import_scan_result_thread(str(out), 'change_date', True, False)

        fi = tab.files_to_process[0]
        assert fi.get('manual_edit_date') is True
        assert fi['original_date'] == '2030-01-02 03:04:05'
        assert fi['status'] == FileStatus.MANUALLY_EDITED
        # 处理资格过滤与模式切换重筛都必须继续保护手动修改记录
        _, to_process = tab._get_eligible_files('change_date', False)
        assert to_process == []
        tab._refilter_files_for_mode(preserve_processed=False)
        assert fi['status'] == FileStatus.MANUALLY_EDITED

    def test_import_manual_edit_from_batch_move_keeps_saved_status(self, tmp_path):
        # 批量改日期只改内存预览时写 manual_edit_date=True + DATE_CHANGED
        out = _write_export(tmp_path, [{
            'path': str(tmp_path / 'b.jpg'), 'filename': 'b.jpg',
            'original_date': '2030-01-02 03:04:05',
            'new_date': '2020-01-01 10:00:00',
            'status': FileStatus.DATE_CHANGED,
            'manual_edit_date': True, 'file_size': 10,
        }])
        tab = _make_tab(tmp_path, mode='change_date')
        tab._import_scan_result_thread(str(out), 'change_date', True, False)
        fi = tab.files_to_process[0]
        assert fi.get('manual_edit_date') is True
        assert fi['status'] == FileStatus.DATE_CHANGED
        _, to_process = tab._get_eligible_files('change_date', False)
        assert to_process == []

    def test_import_manual_rename_protected_in_both_modes(self, tmp_path):
        out = _write_export(tmp_path, [{
            'path': str(tmp_path / 'renamed_custom.jpg'),
            'filename': 'renamed_custom.jpg',
            'original_date': '2024-02-03 04:05:06',
            'new_date': None, 'status': FileStatus.MANUALLY_RENAMED,
            'manual_rename': True, 'file_size': 20,
        }])
        tab = _make_tab(tmp_path, mode='rename_file')
        tab._import_scan_result_thread(str(out), 'rename_file', True, True)
        fi = tab.files_to_process[0]
        assert fi.get('manual_rename') is True
        assert fi['status'] == FileStatus.MANUALLY_RENAMED
        _, to_process = tab._get_eligible_files('rename_file', False)
        assert to_process == []
        tab._refilter_files_for_mode()
        assert fi['status'] == FileStatus.MANUALLY_RENAMED

    def test_legacy_export_without_new_fields_imports_and_recomputes(self, tmp_path):
        out = tmp_path / 'legacy.igtscan'
        payload = {
            'format': srs.DATE_SCAN_RESULT_FORMAT,
            'version': srs.SCAN_RESULT_VERSION,
            'created_at': '2027-01-01T10:00:00',
            'source_folder': str(tmp_path),
            'files': [{
                'path': str(tmp_path / 'old.jpg'), 'filename': 'old.jpg',
                'original_date': '2024-05-06 07:08:09',
                'new_date': '2024-05-06 07:08:09',
                'file_size': 5, 'scan_error': False, 'status_detail': '',
            }],
        }
        open(out, 'w', encoding='utf-8').write(json.dumps(payload, ensure_ascii=False))
        tab = _make_tab(tmp_path, mode='change_date')
        # 参数依次为 (filepath, scan_mode, scan_skip_with_date, scan_skip_existing)
        tab._import_scan_result_thread(str(out), 'change_date', True, True)
        assert tab.files_to_process[0]['status'] == FileStatus.NO_DATE_NEEDED


# ---------------------------------------------------------------------------
# R62-3：主线程原子应用导入结果 + 导入忙碌提示准确
# ---------------------------------------------------------------------------

class TestR62AtomicImportApply:
    def test_worker_queues_single_atomic_apply_and_resets_flags_on_ui_queue(
            self, tmp_path):
        sub = tmp_path / 'sub'
        sub.mkdir()
        fpath = sub / 'new.jpg'
        fpath.write_bytes(b'x')
        out = _write_export(tmp_path, [{
            'path': str(fpath), 'filename': 'new.jpg',
            'original_date': '2024-01-01 10:00:00', 'new_date': None,
            'status': FileStatus.PENDING_DATE_CHANGE, 'file_size': 1,
        }], source_folder=str(sub))

        queued = []
        tab = _make_tab(tmp_path, mode='change_date',
                        post_to_ui=lambda fn: queued.append(fn))
        old_rows = [{'path': '/old/x.jpg', 'filename': 'x.jpg'}]
        tab.files_to_process = old_rows
        old_cache = {'/old': (set(), set())}
        tab._dir_entries_cache = old_cache
        tab._last_scan_folder = '/old'
        tab._scanning = True
        tab._importing = True

        tab._import_scan_result_thread(str(out), 'change_date', True, True)

        # 队列尚未排空时：共享 UI 状态完全未被 worker 改写
        assert tab.files_to_process is old_rows
        assert tab._dir_entries_cache is old_cache
        assert tab._last_scan_folder == '/old'
        assert tab._scanning is True and tab._importing is True
        assert tab._state_probe['preview_calls'] == 0
        assert tab._state_probe['lock_held'] is False  # 尚未释放（由队列末尾释放）

        # 仅执行第一个回调即已原子应用 列表+目录索引+来源目录+预览
        queued[0]()
        assert len(tab.files_to_process) == 1
        assert str(sub) in tab._dir_entries_cache
        assert tab._last_scan_folder == str(sub)
        assert tab._state_probe['preview_calls'] == 1

        # 排空其余收尾回调后解锁 UI 并释放全局互斥锁
        for fn in queued[1:]:
            fn()
        assert tab._scanning is False and tab._importing is False
        assert tab.status_var.get() == dt._('导入完成: ') + '1' + dt._(' 个文件')
        assert tab.progress_var.get() == 100
        assert tab._state_probe['lock_held'] is False

    def test_busy_hint_during_import_uses_import_message_in_clear_list(
            self, tmp_path, monkeypatch):
        tab = _make_tab(tmp_path)
        warns = []
        monkeypatch.setattr(dt.messagebox, 'showwarning',
                            lambda *a, **k: warns.append(a))
        tab._scanning = True
        tab._importing = True
        tab.files_to_process = [{'path': '/a.jpg', 'filename': 'a.jpg'}]
        tab.clear_list()
        assert warns and warns[0][1] == dt._('正在导入扫描结果...')
        assert tab.files_to_process  # 未清空

        tab._importing = False
        warns.clear()
        tab.clear_list()
        assert warns and warns[0][1] == dt._('正在扫描中，请等待扫描完成')

    def test_start_scan_import_failure_releases_importing_flag(self, tmp_path, monkeypatch):
        f = tmp_path / 'ok.igtscan'
        f.write_text('{}', encoding='utf-8')
        tab = _make_tab(tmp_path)
        tab.acquire_state = False

        class _BadThread:
            def __init__(self, *a, **k):
                pass

            def start(self):
                raise RuntimeError('thread start failed')

        monkeypatch.setattr(dt.threading, 'Thread', _BadThread)
        with pytest.raises(RuntimeError):
            tab.start_scan_import(str(f))
        assert tab._scanning is False and tab._importing is False
        assert tab._state_probe['lock_held'] is False


# ---------------------------------------------------------------------------
# O1：常驻 ExifTool stderr 兜底滤除历史迟到标记
# ---------------------------------------------------------------------------

class TestO1StderrFallbackMarkerCleanup:
    def test_fallback_tail_strips_stale_igt_markers_even_without_thread(self):
        worker = eu._StayOpenWorker.__new__(eu._StayOpenWorker)
        lock = threading.RLock()
        lines = deque()
        worker._stderr_lock = lock
        worker._stderr_lines = lines
        worker._stderr_trimmed = 0
        worker._stderr_cond = threading.Condition(lock)
        worker._stderr_thread = None  # 无后台线程 -> 走兜底路径，marker=None
        worker._echo_seq = 0

        def on_write():
            # 模拟上一条命令超时后迟到的标记行与本条命令真实 stderr 一同到达
            lines.append('{igt_ready_abc123_41}\n')
            lines.append('Warning: minor tag issue\n')
            lines.append('{igt_ready_def456_42}\n')

        class _Stdin(io.BytesIO):
            def write(self, b):
                n = super().write(b)
                on_write()
                return n

        class _Stdout:
            def __init__(self):
                self._items = [b'{"SourceFile":"x"}\n', b'{ready}\n']

            def readline(self):
                return self._items.pop(0) if self._items else b''

        worker.proc = SimpleNamespace(stdin=_Stdin(), stdout=_Stdout())
        out, err = worker._run_command(['-j'], 'utf-8', 10)
        assert out.strip() == '{"SourceFile":"x"}'
        assert 'igt_ready' not in err
        assert 'Warning: minor tag issue' in err


# ---------------------------------------------------------------------------
# O2：源码 bundle 临时缓存清理不互踩并发存活进程
# ---------------------------------------------------------------------------

class TestO2BundleTempCleanupSafety:
    def test_cleanup_preserves_live_pid_tmp_dirs_and_removes_dead_ones(
            self, tmp_path, monkeypatch):
        live_pid = 424242
        dead_pid = 979797
        monkeypatch.setattr(main_mod, '_pid_is_alive',
                            lambda pid: pid == live_pid, raising=False)

        live_tmp = tmp_path / f'ImageGeoTaggerSource.app.tmp{live_pid}'
        live_old = tmp_path / f'ImageGeoTaggerSource.app.old{live_pid}'
        dead_tmp = tmp_path / f'ImageGeoTaggerSource.app.tmp{dead_pid}'
        dead_meta_tmp = tmp_path / f'source_bundle_meta.json.tmp{dead_pid}'
        for d in (live_tmp, live_old, dead_tmp):
            d.mkdir()
            (d / 'inner').write_text('x')
        dead_meta_tmp.write_text('{}')
        final_app = tmp_path / 'ImageGeoTaggerSource.app'
        final_app.mkdir()

        # 无 PID 后缀目录：新近的保留、陈旧的清理
        fresh_nonpid = tmp_path / 'foo.tmpbar'
        fresh_nonpid.mkdir()
        stale_nonpid = tmp_path / 'baz.oldqux'
        stale_nonpid.mkdir()
        old_ts = time.time() - 7200
        os.utime(stale_nonpid, (old_ts, old_ts))

        main_mod._cleanup_stale_macos_bundle_temps(str(tmp_path))

        assert live_tmp.is_dir() and live_old.is_dir()
        assert final_app.is_dir()
        assert fresh_nonpid.is_dir()
        assert not dead_tmp.exists()
        assert not dead_meta_tmp.exists()
        assert not stale_nonpid.exists()
