"""第二十五轮审核修复回归测试（2026-12-26）

覆盖：
- R25-1 日期页移至回收站结果回调只投递一次；中途受保护的备份保留在列表/树中
- R25-2 批量编辑位置：完成回调/释放互斥锁发生在批末待恢复重试之后
- R25-3 结果窗口「从磁盘中删除」联动 RAW `<file>.xmp` sidecar，计数只按媒体文件
- R25-4 cleanup_utils 清理任务提交到全局共享 io_pool，不再直接创建独立线程
"""
import os
import threading
import types

from concurrent.futures import Future

from ui import date_tab as dt
from ui import dialogs
from ui import results_window as rw
from utils import cleanup_utils as cu

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _SyncThread:
    """同步执行目标函数的 Thread 替身（避免测试等待）"""

    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self._target = target
        self._args = args or ()
        self._kwargs = kwargs or {}
        self.daemon = daemon

    def start(self):
        self._target(*self._args, **self._kwargs)

    def join(self, timeout=None):
        pass

    def is_alive(self):
        return False


class _Var:
    def __init__(self, value=None):
        self.value = value
        self.history = []

    def get(self):
        return self.value

    def set(self, value):
        self.value = value
        self.history.append(value)


class _FakeTree:
    """最小日期页树替身：记录删除行供断言"""

    def __init__(self, rows):
        self.rows = dict(rows)  # iid -> path
        self.deleted = []

    def get_children(self):
        return list(self.rows)

    def item(self, item_id, option=None):
        if option == 'values':
            return ('1', os.path.basename(self.rows[item_id]),
                    '', '', '', '', '', '', self.rows[item_id])
        return self.rows[item_id]

    def delete(self, item_id):
        self.deleted.append(item_id)
        self.rows.pop(item_id, None)


def _make_date_tab():
    tab = dt.DateTab.__new__(dt.DateTab)
    released = []
    tab.released = released
    tab.app = types.SimpleNamespace(
        post_to_ui=lambda fn: fn(),
        root=None,
        lock=threading.Lock(),
        acquire_processing=lambda: True,
        release_processing=lambda: released.append(1),
        register_thread=lambda t: None,
    )
    tab._processing = False
    tab._scanning = False
    tab._stop_event = threading.Event()
    tab.logs = []
    tab._append_log = lambda s, *a, **k: tab.logs.append(s)
    tab._update_preview = lambda *a, **k: None
    tab._set_ui_processing_state = lambda *a, **k: None
    tab._pulse_progress = lambda *a, **k: None
    tab.progress_var = _Var()
    tab.status_var = _Var()
    tab.files_to_process = []
    tab.date_tree = _FakeTree({})
    return tab


# ---------------------------------------------------------------------------
# R25-1
# ---------------------------------------------------------------------------

class TestR25DeleteResultsCallbackOnce:
    def test_success_callback_invoked_once(self, tmp_path, monkeypatch):
        f = tmp_path / 'A.jpg'
        f.write_bytes(b'x')
        tab = _make_date_tab()
        tab.files_to_process = [{'path': str(f), 'filename': f.name}]
        tab.date_tree = _FakeTree({'i1': str(f)})
        calls = []
        orig_apply = dt.DateTab._apply_delete_results

        def spy(success, failed, paths):
            calls.append((success, list(failed), list(paths)))
            orig_apply(tab, success, failed, paths)

        tab._apply_delete_results = spy

        def fake_send(paths):
            for p in paths:
                os.remove(p)
            return len(paths), []

        monkeypatch.setattr(dt, 'send_to_recycle_bin', fake_send)
        monkeypatch.setattr(dt.threading, 'Thread', _SyncThread)
        monkeypatch.setattr(dt.messagebox, 'askyesno', lambda *a, **k: True)
        monkeypatch.setattr(dt.messagebox, 'showwarning', lambda *a, **k: None)

        tab._delete_items([], selected_paths=[str(f)])
        assert len(calls) == 1, '结果回调只能投递一次'
        assert calls[0][0] == 1 and calls[0][1] == []
        assert [x for x in tab.logs if '已将 1 个文件移至回收站' in x] == [
            '已将 1 个文件移至回收站\n']
        assert len(tab.released) == 1
        assert tab.files_to_process == []
        assert tab.date_tree.deleted == ['i1']

    def test_failure_warning_and_log_once(self, tmp_path, monkeypatch):
        f = tmp_path / 'B.jpg'
        f.write_bytes(b'x')
        tab = _make_date_tab()
        tab.files_to_process = [{'path': str(f), 'filename': f.name}]
        tab.date_tree = _FakeTree({'i1': str(f)})
        warnings = []
        prompts = []
        logged = []
        monkeypatch.setattr(dt, 'send_to_recycle_bin',
                            lambda paths: (0, [(str(f), 'Permission denied')]))
        monkeypatch.setattr(dt.threading, 'Thread', _SyncThread)
        monkeypatch.setattr(dt.messagebox, 'askyesno', lambda *a, **k: True)
        monkeypatch.setattr(dt.messagebox, 'showwarning',
                            lambda *a, **k: warnings.append(a))
        monkeypatch.setattr(dt.messagebox, 'askyesno_labels',
                            lambda *a, **k: prompts.append((a, k)) or False,
                            raising=False)
        monkeypatch.setattr(dt, 'log_warning', lambda *a, **k: logged.append(a))

        tab._delete_items([], selected_paths=[str(f)])
        assert len(warnings) == 0
        assert len(prompts) == 1 and '是否永久删除？删除后无法从回收站恢复。' in prompts[0][0][1]
        assert len(logged) == 1, '失败日志不应因重复回调写两次'
        assert len([x for x in tab.logs if x.startswith('失败: ')]) == 1
        assert len(tab.released) == 1
        assert f.exists() and len(tab.files_to_process) == 1

    def test_backup_protected_before_worker_stays_in_list(
            self, tmp_path, monkeypatch):
        good = tmp_path / 'P1.NEF'
        good.write_bytes(b'a')
        bak = tmp_path / '.igt_bak_20261218-120000_old_abcd1234.jpg'
        bak.write_bytes(b'b')
        tab = _make_date_tab()
        tab.files_to_process = [
            {'path': str(good), 'filename': good.name},
            {'path': str(bak), 'filename': bak.name},
        ]
        tab.date_tree = _FakeTree({'i1': str(good), 'i2': str(bak)})
        sent = []

        def fake_send(paths):
            sent.extend(paths)
            for p in paths:
                os.remove(p)
            return len(paths), []

        monkeypatch.setattr(dt, 'send_to_recycle_bin', fake_send)
        monkeypatch.setattr(dt.threading, 'Thread', _SyncThread)
        monkeypatch.setattr(dt.messagebox, 'askyesno', lambda *a, **k: True)
        monkeypatch.setattr(dt.messagebox, 'showwarning', lambda *a, **k: None)

        # 模拟确认弹窗后、worker 启动前另一任务登记延迟恢复保护
        tab.app.register_thread = lambda t: cu.protect_backup_path(str(bak))
        try:
            tab._delete_items([], selected_paths=[str(good), str(bak)])
            assert str(good) in sent and str(bak) not in sent
            assert good.exists() is False and bak.exists() is True
            remaining = [f['path'] for f in tab.files_to_process]
            assert str(bak) in remaining, '受保护备份不应被旧路径回调移出列表'
            assert str(good) not in remaining
            assert 'i2' in tab.date_tree.rows, '受保护备份的树行不应被删除'
            assert tab.date_tree.deleted == ['i1']
            assert any('备份正处于延迟恢复保护中' in x for x in tab.logs)
        finally:
            cu.unprotect_backup_path(str(bak))


# ---------------------------------------------------------------------------
# R25-2
# ---------------------------------------------------------------------------

class _Entry:
    def __init__(self, value=''):
        self.value = value

    def get(self):
        return self.value


class TestR25BatchLocationOrdering:
    def test_finish_callback_after_pending_restore_retry(
            self, tmp_path, monkeypatch):
        f = tmp_path / 'a.jpg'
        f.write_bytes(b'x')
        fi = types.SimpleNamespace(
            path=str(f), latitude=None, longitude=None, altitude=None)
        events = []
        real_thread = threading.Thread
        created = []

        def make_thread(*args, **kwargs):
            t = real_thread(*args, **kwargs)
            created.append(t)
            return t

        class App:
            def __init__(self):
                self.lock = threading.Lock()
                self.geo_tab = types.SimpleNamespace(result_window=None)
                self.root = None

            def acquire_processing(self):
                events.append('acquire')
                return True

            def post_to_ui(self, cb):
                cb()

            def release_processing(self):
                events.append('release_processing')

            def register_thread(self, t):
                None

        dlg = dialogs.BatchLocationEditDialog.__new__(
            dialogs.BatchLocationEditDialog)
        dlg.app = App()
        dlg.window = types.SimpleNamespace(
            destroy=lambda: events.append('destroy'))
        dlg.lat_entry = _Entry('31.2')
        dlg.lon_entry = _Entry('121.5')
        dlg.alt_entry = _Entry('')
        dlg.selected_files = [fi]
        dlg._get_coord_system = lambda: 'wgs84'
        dlg._update_results_progress = lambda *a, **k: None
        dlg._on_loc_batch_done = lambda *a, **k: events.append('done')
        dlg._release_if_acquired = lambda: events.append('release')
        dlg._app_closing = lambda: False
        dlg._processing_acquired = False

        monkeypatch.setattr(dialogs, 'update_image_gps',
                            lambda path, loc: events.append('write'))
        monkeypatch.setattr(dialogs, 'retry_pending_restores',
                            lambda *a, **k: events.append('retry'))
        monkeypatch.setattr(dialogs.threading, 'Thread', make_thread)

        dialogs.BatchLocationEditDialog._apply(dlg)
        for t in created:
            t.join(timeout=10)
        assert 'done' in events and 'retry' in events
        assert events.index('write') < events.index('retry')
        assert events.index('retry') < events.index('done'), (
            '批末待恢复重试必须早于完成回调/释放全局互斥锁')


# ---------------------------------------------------------------------------
# R25-3
# ---------------------------------------------------------------------------

class TestR25ResultsWindowSidecarDelete:
    def _make_window(self, monkeypatch, paths_in_a):
        obj = rw.ResultsWindow.__new__(rw.ResultsWindow)
        obj.window = None
        obj.app = types.SimpleNamespace(
            acquire_processing=lambda: True,
            release_processing=lambda: None,
            post_to_ui=lambda fn: fn(),
            register_thread=lambda t: None,
            lock=threading.Lock(),
            a=list(paths_in_a),
            b=[],
            gps_data=[],
        )
        obj.refresh = lambda: None
        obj.progress_label = types.SimpleNamespace(
            config=lambda **k: None)
        obj.progress_bar = {}
        return obj

    def test_delete_raw_moves_sidecar_and_counts_media_only(
            self, tmp_path, monkeypatch):
        raw = tmp_path / 'A.NEF'
        raw.write_bytes(b'raw')
        xmp = tmp_path / 'A.NEF.xmp'
        xmp.write_text('<xmp/>', encoding='utf-8')
        item = types.SimpleNamespace(path=str(raw))
        obj = self._make_window(monkeypatch, [item])
        seen = {}
        progress = []

        def fake_send(paths):
            seen['paths'] = list(paths)
            for p in paths:
                os.remove(p)
            return len(paths), []

        monkeypatch.setattr(rw, 'send_to_recycle_bin', fake_send)
        monkeypatch.setattr(rw, 'pulse_progress',
                            lambda *a, **k: progress.append(a))
        monkeypatch.setattr(rw.threading, 'Thread', _SyncThread)
        monkeypatch.setattr(rw.messagebox, 'askyesno', lambda *a, **k: True)
        monkeypatch.setattr(rw.messagebox, 'showwarning',
                            lambda *a, **k: None)

        obj._delete_items(None, [item], None)
        names = [os.path.basename(p) for p in seen['paths']]
        assert names == ['A.NEF', 'A.NEF.xmp']
        assert not raw.exists() and not xmp.exists()
        assert item not in obj.app.a
        assert progress and '已将 1 个文件移至回收站' in progress[-1][3]

    def test_sidecar_delete_failure_logged_not_counted_as_media_failure(
            self, tmp_path, monkeypatch):
        raw = tmp_path / 'B.NEF'
        raw.write_bytes(b'raw')
        xmp = tmp_path / 'B.NEF.xmp'
        xmp.write_text('<xmp/>', encoding='utf-8')
        item = types.SimpleNamespace(path=str(raw))
        obj = self._make_window(monkeypatch, [item])
        logs = []
        progress = []

        def fake_send(paths):
            # 媒体本体进入回收站，sidecar 被拒
            for p in paths:
                if not p.endswith('.xmp'):
                    os.remove(p)
            return 1, [(str(xmp), 'Operation not permitted')]

        monkeypatch.setattr(rw, 'send_to_recycle_bin', fake_send)
        monkeypatch.setattr(rw, 'log_warning', lambda m: logs.append(m))
        monkeypatch.setattr(rw, 'pulse_progress',
                            lambda *a, **k: progress.append(a))
        monkeypatch.setattr(rw.threading, 'Thread', _SyncThread)
        monkeypatch.setattr(rw.messagebox, 'askyesno', lambda *a, **k: True)
        monkeypatch.setattr(rw.messagebox, 'showwarning',
                            lambda *a, **k: None)

        obj._delete_items(None, [item], None)
        assert not raw.exists() and xmp.exists()
        assert item not in obj.app.a
        assert any('sidecar 移至回收站失败' in m for m in logs)
        assert progress and '已将 1 个文件移至回收站' in progress[-1][3]


# ---------------------------------------------------------------------------
# R25-4
# ---------------------------------------------------------------------------

class TestR25CleanupUsesGlobalPool:
    def test_cleanup_module_has_no_direct_thread_spawn(self):
        src = open(os.path.join(ROOT, 'utils', 'cleanup_utils.py'),
                   encoding='utf-8').read()
        assert 'threading.Thread(' not in src
        assert 'from utils.io_pool import io_pool' in src

    def test_schedule_folder_cleanup_runs_on_io_pool_worker(
            self, tmp_path, monkeypatch):
        names = []
        orig_cleanup = cu.cleanup_folder

        def spy(folder, **kwargs):
            names.append(threading.current_thread().name)
            return orig_cleanup(folder, **kwargs)

        monkeypatch.setattr(cu, 'cleanup_folder', spy)
        monkeypatch.setattr(cu, 'log_warning', lambda *a, **k: None)
        fut = cu.schedule_folder_cleanup(str(tmp_path))
        assert isinstance(fut, Future)
        fut.result(timeout=5)
        assert names and names[0].startswith('igt-io')

    def test_purge_backup_cache_async_runs_on_io_pool_worker(
            self, tmp_path, monkeypatch):
        names = []

        def fake_purge(max_age_seconds):
            names.append(threading.current_thread().name)
            return 0, 0

        monkeypatch.setattr(cu, 'purge_backup_cache', fake_purge)
        monkeypatch.setattr(cu, 'compact_backup_ledger', lambda: None)
        fut = cu.purge_backup_cache_async()
        assert isinstance(fut, Future)
        fut.result(timeout=5)
        assert names and names[0].startswith('igt-io')
