"""第二十轮审核修复回归测试（对应 审核报告_2026-12-25_第十九轮）

覆盖：
  - P3-1 结果窗口/状态列只显示可读原因（不含绝对路径、Errno、ExifTool 原文），
         完整错误写入日志；ExifTool 原始错误保留 str 原文供内部逻辑识别
  - P3-2 批量编辑入口（批量改日期/批量改位置/同位置批量/按文件名批量改日期）
         失败原因写日志并在界面给出可读原因
  - P3-3 RAW sidecar 写入预检源文件存在，不存在时失败且不生成孤儿 .xmp
  - P4-1 批量/单文件日期对话框写入前预检文件存在
  - P4-2 删除无调用且未对齐 R18 语义的 batch_update_same_location_files
  - P4-3 日期页空批次同样重试待恢复文件
  - P4-4 视频/音频 GPS 写入后 XMP 同步失败记录可读 warning
  - P4-5 视频扫描在无创建时间平台回退文件修改时间
"""

import errno
import json
import os
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest


def _events():
    return []


class _FakeRoot:
    """模拟 Tk root：收集 after 回调，由 _drain 手动推进事件循环。"""

    def __init__(self):
        self.callbacks = []

    def after(self, delay, fn):
        self.callbacks.append(fn)

    def winfo_exists(self):
        return True


def _drain(threads, root=None, max_rounds=200):
    """等待后台线程结束并执行 root.after 排队的回调（poll 型对话框用）。"""
    for _ in range(max_rounds):
        for t in list(threads):
            if t.ident is not None:
                t.join(5)
        if root is None or not root.callbacks:
            break
        fns, root.callbacks[:] = list(root.callbacks), []
        for fn in fns:
            fn()
        if not any(t.is_alive() for t in threads) and not root.callbacks:
            break


# ---------------------------------------------------------------------------
# P3-1 面向用户的错误文案
# ---------------------------------------------------------------------------

class TestUserFacingWriteErrors:
    def test_error_types_mapped_to_readable_reasons(self, tmp_path):
        import utils.exif_utils as eu

        missing = FileNotFoundError(
            2, 'No such file or directory', str(tmp_path / 'x.jpg'))
        assert eu.format_write_error(missing, str(tmp_path / 'x.jpg')) == (
            '文件已被移动或删除: x.jpg')
        perm = PermissionError(
            13, 'Permission denied', str(tmp_path / 'x.jpg'))
        assert eu.format_write_error(perm, str(tmp_path / 'x.jpg')) == '没有写入权限'
        assert eu.format_write_error(
            OSError(errno.ENOSPC, 'No space left on device')) == '磁盘空间不足'
        assert eu.format_write_error(
            OSError(errno.EROFS, 'Read-only file system')) == '没有写入权限'
        assert eu.format_write_error(
            OSError(errno.EBUSY, 'Resource busy')) == (
            '文件正被其他程序占用，请关闭后重试')
        raw = Exception(
            'Error: Error creating file: /tmp/x.jpg_exiftool_tmp - /tmp/x.jpg')
        out = eu.format_write_error(raw, str(tmp_path / 'x.jpg'))
        assert out == '写入失败（详情见日志）'
        assert '/' not in out and 'Errno' not in out

        backup_err = eu.BackupError('无法创建写入前备份：没有写入权限')
        assert eu.format_write_error(backup_err) == '无法创建写入前备份：没有写入权限'
        restore = eu.RestorePendingError(
            '无法恢复原文件，已保留备份，将在其它文件处理完成后自动重试恢复',
            file_path=str(tmp_path / 'x.jpg'), backup_path='/tmp/b')
        assert eu.format_write_error(restore).startswith('无法恢复原文件')
        assert eu.format_write_error(
            Exception('暂不支持写入 .WAV 文件格式')) == '暂不支持写入 .WAV 文件格式'

    def test_validate_exiftool_result_keeps_raw_but_sets_user_message(
            self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        warnings = []
        monkeypatch.setattr(eu, 'log_warning', warnings.append)
        f = str(tmp_path / 'x.jpg')
        with pytest.raises(Exception) as ei:
            eu._validate_exiftool_result(
                '', f'Error: Error creating file: {f}_exiftool_tmp - {f}',
                True, f, '/fake/exiftool', [])
        assert '/tmp' not in eu.format_write_error(ei.value, f)
        assert eu.format_write_error(ei.value, f) == '没有写入权限'
        assert any(f in w and 'Error creating file' in w for w in warnings)
        # 内部逻辑依赖的原文仍在 str(e) 中
        assert 'Error creating file' in str(ei.value)

        with pytest.raises(Exception) as ei2:
            eu._validate_exiftool_result(
                '', 'Error: Error renaming temporary file: /tmp/x_exiftool_tmp',
                True, f, '/fake/exiftool', [])
        assert 'renaming temporary' in str(ei2.value)
        assert eu.format_write_error(ei2.value, f) == '写入失败（详情见日志）'

    def test_pool_timeout_user_message_has_no_path(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu

        class TimeoutPool:
            def run(self, args, timeout=60):
                raise eu._PoolTimeoutError('timeout')

        monkeypatch.setattr(eu, '_get_pool', lambda p: TimeoutPool())
        f = str(tmp_path / 'x.jpg')
        with pytest.raises(Exception) as ei:
            eu._execute_exiftool('/fake/exiftool', ['-XMP:GPSLatitude=1'], f)
        msg = eu.format_write_error(ei.value, f)
        assert 'ExifTool 写入超时' in msg
        assert str(tmp_path) not in msg

    def test_geo_processor_result_line_uses_readable_reason(
            self, tmp_path, monkeypatch):
        import services.geo_processor as gp

        fp = str(tmp_path / 'x.jpg')

        def fail_update(path, loc):
            raise FileNotFoundError(2, 'No such file or directory', path)

        warnings = []
        monkeypatch.setattr(gp, 'preflight_backup_writability',
                            lambda paths: (True, ''))
        monkeypatch.setattr(gp, '_update_file_location', fail_update)
        monkeypatch.setattr(gp, 'log_warning', warnings.append)
        ref = SimpleNamespace(dt=datetime(2020, 1, 1, 0, 0),
                              latitude=1.0, longitude=2.0, altitude=None)
        img = SimpleNamespace(dt=datetime(2020, 1, 1, 0, 5), path=fp,
                              filename='x.jpg', _write_retries=0)
        logs = []
        gp.process_location_info([ref], [img], [], threshold_minutes=60,
                                 max_iterations=1, log_callback=logs.append,
                                 lock=threading.Lock())
        fail_lines = [line for line in logs if line.startswith('写入失败')]
        assert fail_lines == [
            '写入失败(1/3): x.jpg - 文件已被移动或删除: x.jpg']
        for line in logs:
            assert str(tmp_path) not in line
            assert 'Errno' not in line
        assert any(fp in w and 'FileNotFoundError' in w for w in warnings)

    def test_date_processor_concise_message_and_log(
            self, tmp_path, monkeypatch):
        import services.date_processor as dp
        p = tmp_path / '2020-01-02_03-04-05.jpg'
        p.write_bytes(b'x')

        def fail_update(path, dt):
            raise Exception(
                'Error: Error creating file: /tmp/a.jpg_exiftool_tmp - /tmp/a.jpg')

        warnings = []
        monkeypatch.setattr(dp, 'update_image_date', fail_update)
        monkeypatch.setattr(dp, 'log_warning', warnings.append)
        ok, msg, skipped = dp.MediaDateRenamer(dry_run=False).process_file(str(p))
        assert ok is False and skipped is False
        assert msg == '处理文件时出错: 写入失败（详情见日志）'
        assert '/tmp/a.jpg' not in msg and 'Errno' not in msg
        assert any(str(p) in w and 'Error creating file' in w for w in warnings)

        ok2, msg2, _ = dp.MediaDateRenamer(dry_run=False).process_file(
            str(tmp_path / 'nope.jpg'))
        assert ok2 is False
        assert msg2 == '文件不存在: nope.jpg'

    def test_rename_error_localized_and_logged(self, monkeypatch):
        import ui.date_tab as dt

        def fail_rename(src, dst):
            raise PermissionError(
                13, 'Permission denied',
                "/abs/secret/aaa.jpg -> /abs/secret/2020-01-02_03-04-05.jpg")

        warnings = []
        monkeypatch.setattr(dt, '_no_clobber_rename', fail_rename)
        monkeypatch.setattr(dt, 'log_warning', warnings.append)
        tab = dt.DateTab.__new__(dt.DateTab)
        tab._cached_original_dt = lambda fi: datetime(2020, 1, 2, 3, 4, 5)
        tab._gen_new_name = lambda *a, **k: '2020-01-02_03-04-05.jpg'
        fi = {'path': '/abs/secret/aaa.jpg', 'filename': 'aaa.jpg',
              'original_date': '2020-01-02 03:04:05'}
        upd = dt.DateTab._process_single_file_rename(tab, fi, False, '', '')
        assert upd['status'].name == 'FAILED'
        assert upd['status_detail'] == '重命名失败: 没有写入权限'
        assert '/abs' not in upd['status_detail']
        assert any('/abs/secret/aaa.jpg' in w for w in warnings)


# ---------------------------------------------------------------------------
# P3-2 批量入口失败原因可诊断
# ---------------------------------------------------------------------------

class TestBatchFailureDiagnostics:
    def test_batch_date_dialog_logs_and_warns(self, tmp_path, monkeypatch):
        import ui.dialogs as dialogs
        import services.date_processor as dp

        real_file = tmp_path / 'a.jpg'
        real_file.write_bytes(b'x')
        warnings = []
        shown = []
        released = []
        monkeypatch.setattr(dp, 'update_file_shooting_date',
                            lambda *a, **k: (_ for _ in ()).throw(
                                PermissionError(13, 'Permission denied',
                                                '/abs/secret/a.jpg')))
        monkeypatch.setattr(dialogs, 'log_warning', warnings.append)
        monkeypatch.setattr(dialogs, 'retry_pending_restores', lambda *a, **k: None)
        monkeypatch.setattr(dialogs.messagebox, 'showwarning',
                            lambda *a, **k: shown.append((a, k)))

        class FakeEntry:
            def __init__(self, v):
                self.v = v

            def get(self):
                return self.v

        class FakeWindow:
            def destroy(self):
                pass

        class FakeApp:
            geo_tab = SimpleNamespace(result_window=None)

            def __init__(self):
                self.root = _FakeRoot()
                self.threads = []

            def acquire_processing(self):
                return True

            def release_processing(self):
                released.append(1)

            def register_thread(self, t):
                self.threads.append(t)

        obj = dialogs.BatchDateEditDialog.__new__(dialogs.BatchDateEditDialog)
        obj.app = FakeApp()
        obj.date_entry = FakeEntry('2024-01-02')
        obj.time_entry = FakeEntry('03:04:05')
        obj.window = FakeWindow()
        obj.tree = None
        obj.refresh_callback = None
        obj._processing_acquired = False
        obj.selected_files = [{'path': str(real_file), 'filename': 'a.jpg'}]
        dialogs.BatchDateEditDialog._apply(obj)
        _drain(obj.app.threads, obj.app.root)

        assert released
        assert any(str(real_file) in w and '/abs/secret/a.jpg' in w
                   for w in warnings)
        assert shown, '失败时应弹出可读原因'
        body = shown[0][0][1]
        assert 'a.jpg - 没有写入权限' in body
        assert '/abs' not in body and 'Errno' not in body

    def test_batch_date_dialog_prechecks_missing_file(self, tmp_path,
                                                      monkeypatch):
        import ui.dialogs as dialogs
        import services.date_processor as dp

        warnings = []
        shown = []
        calls = []
        monkeypatch.setattr(dp, 'update_file_shooting_date',
                            lambda *a, **k: calls.append(a))
        monkeypatch.setattr(dialogs, 'log_warning', warnings.append)
        monkeypatch.setattr(dialogs, 'retry_pending_restores', lambda *a, **k: None)
        monkeypatch.setattr(dialogs.messagebox, 'showwarning',
                            lambda *a, **k: shown.append((a, k)))

        class FakeEntry:
            def __init__(self, v):
                self.v = v

            def get(self):
                return self.v

        class FakeWindow:
            def destroy(self):
                pass

        released = []

        class FakeApp:
            geo_tab = SimpleNamespace(result_window=None)

            def __init__(self):
                self.root = _FakeRoot()
                self.threads = []

            def acquire_processing(self):
                return True

            def release_processing(self):
                released.append(1)

            def register_thread(self, t):
                self.threads.append(t)

        gone = str(tmp_path / 'gone.jpg')
        obj = dialogs.BatchDateEditDialog.__new__(dialogs.BatchDateEditDialog)
        obj.app = FakeApp()
        obj.date_entry = FakeEntry('2024-01-02')
        obj.time_entry = FakeEntry('03:04:05')
        obj.window = FakeWindow()
        obj.tree = None
        obj.refresh_callback = None
        obj._processing_acquired = False
        obj.selected_files = [{'path': gone, 'filename': 'gone.jpg'}]
        dialogs.BatchDateEditDialog._apply(obj)
        _drain(obj.app.threads, obj.app.root)

        assert calls == [], '缺失文件应在预检阶段拦截，不调用写入函数'
        assert shown
        body = shown[0][0][1]
        assert 'gone.jpg - 文件已被移动或删除: gone.jpg' in body
        assert str(tmp_path) not in body

    def test_same_location_batch_reports_readable_reason(self, tmp_path,
                                                         monkeypatch):
        import ui.dialogs as dialogs

        f = tmp_path / 'b.jpg'
        f.write_bytes(b'x')
        warnings = []
        captured = []
        monkeypatch.setattr(dialogs, 'update_image_gps',
                            lambda *a, **k: (_ for _ in ()).throw(
                                PermissionError(13, 'Permission denied',
                                                '/abs/secret/b.jpg')))
        monkeypatch.setattr(dialogs, 'log_warning', warnings.append)
        monkeypatch.setattr(dialogs, 'retry_pending_restores', lambda *a, **k: None)

        class FakeApp:
            root = None

            def __init__(self):
                self.threads = []

            def post_to_ui(self, fn):
                fn()

            def register_thread(self, t):
                self.threads.append(t)

        obj = dialogs.EditCoordinatesDialog.__new__(dialogs.EditCoordinatesDialog)
        obj.app = FakeApp()
        obj.results_window = None
        obj._finish_same_location_batch = (
            lambda failures, total, moves=None, errors=None:
            captured.append((failures, total, moves, errors)))
        dialogs.EditCoordinatesDialog._start_same_location_batch(
            obj, 30.0, 120.0, None, [SimpleNamespace(path=str(f))])
        for t in obj.app.threads:
            t.join(5)
        assert captured and captured[0][0] == 1
        assert captured[0][3] == [('b.jpg', '没有写入权限')]
        assert any(str(f) in w and '/abs/secret/b.jpg' in w for w in warnings)

    def test_loc_batch_done_warns_with_reasons(self, monkeypatch):
        import ui.dialogs as dialogs

        shown = []
        monkeypatch.setattr(dialogs.messagebox, 'showwarning',
                            lambda *a, **k: shown.append((a, k)))
        app = SimpleNamespace(
            lock=threading.Lock(), root=None,
            geo_tab=SimpleNamespace(show_results=lambda: None,
                                    result_window=None))
        dlg = dialogs.BatchLocationEditDialog.__new__(
            dialogs.BatchLocationEditDialog)
        dlg.app = app
        dlg._processing_acquired = False
        dlg._update_results_progress = lambda *a, **k: None
        dlg._release_if_acquired = lambda: None
        dialogs.BatchLocationEditDialog._on_loc_batch_done(
            dlg, 0, 1, None, [('c.jpg', '没有写入权限')])
        assert shown
        body = shown[0][0][1]
        assert 'c.jpg - 没有写入权限' in body
        assert '/' not in body

    def test_finish_same_location_batch_warns_with_reasons(self, monkeypatch):
        import ui.dialogs as dialogs

        shown = []
        monkeypatch.setattr(dialogs.messagebox, 'showwarning',
                            lambda *a, **k: shown.append((a, k)))
        dlg = dialogs.EditCoordinatesDialog.__new__(dialogs.EditCoordinatesDialog)
        dlg.results_window = None
        dlg.window = SimpleNamespace()
        dlg._finalize_save = lambda: None
        dialogs.EditCoordinatesDialog._finish_same_location_batch(
            dlg, 1, 2, [], [('d.jpg', '文件已被移动或删除: d.jpg')])
        assert shown
        assert 'd.jpg - 文件已被移动或删除: d.jpg' in shown[0][0][1]

    def test_batch_set_dates_logs_all_failures_and_shows_rest_hint(
            self, monkeypatch):
        import ui.date_tab as dt
        from models.media_file import FileStatus

        warnings = []
        logs = []
        inserted = []

        class LogText:
            def config(self, **k):
                pass

            def insert(self, idx, text):
                inserted.append(text)

            def see(self, idx):
                pass

        class Var:
            def __init__(self):
                self.value = None

            def set(self, v):
                self.value = v

        class FakeApp:
            root = None

            def __init__(self):
                self.threads = []

            def acquire_processing(self):
                return True

            def release_processing(self):
                pass

            def post_to_ui(self, fn):
                fn()

            def register_thread(self, t):
                self.threads.append(t)

        monkeypatch.setattr(
            dt, 'update_file_shooting_date',
            lambda *a, **k: (_ for _ in ()).throw(
                PermissionError(13, 'Permission denied', '/abs/secret/1.jpg')))
        monkeypatch.setattr(dt, 'log_warning', warnings.append)
        monkeypatch.setattr(dt, 'retry_pending_restores', lambda *a, **k: None)
        monkeypatch.setattr(dt.messagebox, 'askyesno', lambda *a, **k: True)
        monkeypatch.setattr(dt.messagebox, 'showwarning', lambda *a, **k: None)

        tab = dt.DateTab.__new__(dt.DateTab)
        tab.app = FakeApp()
        tab._processing = False
        tab._scanning = False
        tab.log_text = LogText()
        tab.progress_var = Var()
        tab.status_var = Var()
        tab._set_ui_processing_state = lambda on: None
        tab._apply_batch_date_moves = lambda moves: None
        tab._update_preview = lambda: None
        tab._append_log = lambda s: logs.append(s)
        files = [
            {'path': f'/abs/secret/{i}.jpg', 'status': FileStatus.PENDING_DATE_CHANGE,
             'new_date': '2020-01-02 03:04:05'}
            for i in (1, 2)
        ]
        dt.DateTab._batch_set_dates_from_filename(tab, [], {}, files=files)
        for t in tab.app.threads:
            t.join(5)
        assert len(warnings) == 2
        assert all('/abs/secret/' in w for w in warnings)
        full_log = ''.join(inserted) + ''.join(logs)
        assert '错误: 没有写入权限' in full_log
        assert '（其余失败详见日志）' in full_log
        assert '/abs/secret' not in full_log and 'Errno' not in full_log


# ---------------------------------------------------------------------------
# P3-3 RAW sidecar 源文件预检
# ---------------------------------------------------------------------------

class TestRawSidecarSourceCheck:
    def test_missing_raw_fails_without_creating_orphan_xmp(
            self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        ghost = tmp_path / 'ghost.nef'
        sidecar = tmp_path / 'ghost.nef.xmp'
        warnings = []
        monkeypatch.setattr(eu, 'log_warning', warnings.append)
        with pytest.raises(Exception) as ei:
            eu.update_raw_gps(str(ghost), {'latitude': 30.5,
                                           'longitude': 120.5, 'altitude': None})
        assert not sidecar.exists()
        assert eu.format_write_error(ei.value, str(ghost)) == (
            '文件已被移动或删除: ghost.nef')
        assert any(str(ghost) in w for w in warnings)


# ---------------------------------------------------------------------------
# P4-1 单文件编辑对话框错误文案
# ---------------------------------------------------------------------------

class TestSingleEditDialogErrorMapping:
    def test_missing_file_shown_readable_without_path(self, monkeypatch):
        import ui.dialogs as dialogs

        shown = []
        monkeypatch.setattr(dialogs, 'retry_pending_restores', lambda *a, **k: None)
        monkeypatch.setattr(dialogs.messagebox, 'showerror',
                            lambda *a, **k: shown.append((a, k)))

        class Window:
            def winfo_exists(self):
                return True

        class FakeApp:
            root = None

            def __init__(self):
                self.threads = []

            def post_to_ui(self, fn):
                fn()

            def register_thread(self, t):
                self.threads.append(t)

            def release_processing(self):
                pass

        obj = dialogs.EditShootingDateDialog.__new__(
            dialogs.EditShootingDateDialog)
        obj.window = Window()
        obj.app = FakeApp()
        obj._processing_acquired = False
        obj.file_path = '/abs/secret/pic.jpg'
        obj.file_info = SimpleNamespace(path=obj.file_path)
        dialogs.EditShootingDateDialog._async_apply_to_file(
            obj,
            lambda: (_ for _ in ()).throw(
                FileNotFoundError(2, 'No such file or directory', obj.file_path)),
            lambda: None)
        for t in obj.app.threads:
            t.join(5)
        assert shown
        msg = shown[0][0][1]
        assert '文件已被移动或删除: pic.jpg' in msg
        assert '/abs' not in msg and 'Errno' not in msg


# ---------------------------------------------------------------------------
# P4-2 死代码清理
# ---------------------------------------------------------------------------

class TestDeadCodeRemoved:
    def test_no_dead_batch_update_same_location_function(self):
        import services.geo_processor as gp
        assert not hasattr(gp, 'batch_update_same_location_files')
        assert hasattr(gp, 'find_files_with_same_location')


# ---------------------------------------------------------------------------
# P4-3 日期页空批次也重试待恢复
# ---------------------------------------------------------------------------

class TestEmptyBatchPendingRestoreRetry:
    def _make_tab(self, to_process):
        import ui.date_tab as dt

        calls = {'retry': 0, 'no_files': 0, 'released': 0}

        class Var:
            def set(self, v):
                pass

        class FakeApp:
            root = None

            def post_to_ui(self, fn):
                fn()

            def release_processing(self):
                calls['released'] += 1

        tab = dt.DateTab.__new__(dt.DateTab)
        tab.app = FakeApp()
        tab._get_eligible_files = lambda mode, dry: ([], to_process)
        tab._set_ui_processing_state = lambda on: None
        tab._handle_no_files_to_process = (
            lambda total: calls.__setitem__('no_files', calls['no_files'] + 1))
        tab._last_scan_folder = ''
        tab.status_var = Var()
        tab.progress_var = Var()
        tab.files_to_process = []
        tab._update_preview = lambda: None
        tab._append_log = lambda s: None
        return dt, tab, calls

    def test_empty_batch_still_retries_pending_restores(self, monkeypatch):
        import ui.date_tab as dt
        dt_, tab, calls = self._make_tab([])
        monkeypatch.setattr(dt, 'retry_pending_restores',
                            lambda *a, **k: calls.__setitem__(
                                'retry', calls['retry'] + 1))
        monkeypatch.setattr(dt, 'schedule_folder_cleanup', lambda *a, **k: None)
        monkeypatch.setattr(dt, 'CompletionDialog', lambda *a, **k: None)
        dt.DateTab._process_thread(tab, False, 'rename_file', False)
        assert calls['retry'] == 1, '空批次也必须尝试恢复待恢复文件'
        assert calls['no_files'] == 1
        assert calls['released'] == 1

    def test_non_empty_batch_retries_once(self, monkeypatch):
        import ui.date_tab as dt
        dt_, tab, calls = self._make_tab([{'path': '/tmp/a.jpg'}])
        retried = []
        monkeypatch.setattr(dt, 'retry_pending_restores',
                            lambda *a, **k: retried.append(1))
        monkeypatch.setattr(dt, 'schedule_folder_cleanup', lambda *a, **k: None)
        monkeypatch.setattr(dt, 'CompletionDialog', lambda *a, **k: None)
        tab._execute_retry_loop = lambda *a, **k: None
        dt.DateTab._process_thread(tab, False, 'change_date', False)
        assert len(retried) == 1
        assert calls['no_files'] == 0
        assert calls['released'] == 1


# ---------------------------------------------------------------------------
# P4-4 GPS 同步失败日志可读
# ---------------------------------------------------------------------------

class TestGpsSyncFailureWarnings:
    def _run(self, monkeypatch, tmp_path, fn, name, expect):
        import utils.exif_utils as eu
        p = tmp_path / name
        p.write_bytes(b'x')
        calls = {'n': 0}

        def fake_run(args, file_path, **kw):
            calls['n'] += 1
            if calls['n'] == 1:
                return
            raise Exception('sync boom')

        warnings = []
        monkeypatch.setattr(eu, '_make_backup', lambda fp: None)
        monkeypatch.setattr(eu, '_restore_times', lambda *a, **k: None)
        monkeypatch.setattr(eu, '_run_exiftool', fake_run)
        monkeypatch.setattr(eu, 'log_warning', warnings.append)
        fn(str(p), {'latitude': 1.0, 'longitude': 2.0, 'altitude': None})
        assert any(expect in w and str(p) in w for w in warnings)

    def test_video_gps_sync_failure_logs_warning(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        self._run(monkeypatch, tmp_path, eu.update_video_gps, 'v.mp4',
                  '视频 XMP GPS 同步写入失败')

    def test_audio_gps_sync_failure_logs_warning(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        self._run(monkeypatch, tmp_path, eu.update_audio_gps, 'a.m4a',
                  '音频 XMP GPS 同步写入失败')


# ---------------------------------------------------------------------------
# P4-5 视频扫描回退文件修改时间
# ---------------------------------------------------------------------------

class TestVideoScannerMtimeFallback:
    def test_video_falls_back_to_mtime_without_birthtime(self, tmp_path,
                                                         monkeypatch):
        import services.media_scanner as ms
        p = tmp_path / 'v.mp4'
        p.write_bytes(b'x')
        ts = 1700000000
        os.utime(p, (ts, ts))
        monkeypatch.setattr(ms, 'extract_video_gps_with_exiftool',
                            lambda fp: (None, None, None, None))
        monkeypatch.setattr(ms, 'get_file_creation_datetime',
                            lambda *a, **k: None)
        info = ms._extract_file_info(str(p), only_process_with_date=False)
        assert info.dt == datetime.fromtimestamp(ts)
        info2 = ms._extract_file_info(str(p), only_process_with_date=True)
        assert info2.dt is None


# ---------------------------------------------------------------------------
# 新增语言包键
# ---------------------------------------------------------------------------

class TestRound20LocaleKeys:
    def test_new_keys_present_in_all_locales(self):
        keys = [
            '写入失败（详情见日志）',
            '文件正被其他程序占用，请关闭后重试',
            '（其余失败详见日志）',
        ]
        for lang in ('zh', 'en', 'fr', 'ru', 'es', 'ar'):
            data = json.load(open(
                os.path.join(os.path.dirname(os.path.dirname(
                    os.path.abspath(__file__))), 'locales', lang + '.json'),
                encoding='utf-8'))
            assert len(data) == 575, (lang, len(data))
            for k in keys:
                assert k in data and data[k], (lang, k)
