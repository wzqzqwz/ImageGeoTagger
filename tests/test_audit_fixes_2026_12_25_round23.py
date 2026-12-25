"""第二十三轮审核问题（R23-1 ~ R23-5）回归测试

覆盖：
- R23-1：日期页列出/处理的 .igt_bak_* 备份不被收尾自动清理删除
- R23-2：多层嵌套 .igt_bak_ 前缀全部剥离，不把内层备份时间当拍摄日期
- R23-3：RAW 重命名与移至回收站联动 <file>.xmp sidecar
- R23-4：右键改名/批量重命名/移回收站跳过受保护备份；备份暂时找不到时保留待恢复记录并提示
- R23-5：点击停止后不再写入进度状态覆盖「操作被取消」，取消汇总标题一致
"""

import io
import os
import time
import types
from datetime import datetime

import piexif
import pytest
from PIL import Image

import ui.date_tab as dt
import ui.geo_tab as gt
import utils.cleanup_utils as cu
import utils.exif_utils as eu
from utils.media_utils import parse_datetime_from_filename
from services.date_processor import MediaDateRenamer
from models.media_file import FileStatus


def _jpeg_bytes():
    b = io.BytesIO()
    Image.new('RGB', (8, 8), (180, 20, 20)).save(b, 'JPEG')
    return b.getvalue()


def _write_jpeg_with_date(path, dt_str=b'2020:01:02 03:04:05'):
    exif_dict = {'0th': {piexif.ImageIFD.DateTime: dt_str.decode()},
                 'Exif': {piexif.ExifIFD.DateTimeOriginal: dt_str}}
    piexif.insert(piexif.dump(exif_dict), _jpeg_bytes(), str(path))


class _Var:
    def __init__(self, value=''):
        self.value = value

    def get(self):
        return self.value

    def set(self, v):
        self.value = v


class _SyncThread:
    """同步执行目标函数的 Thread 替身（避免测试依赖 sleep 等待）"""

    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self._target = target
        self._args = args or ()
        self._kwargs = kwargs or {}
        self.daemon = daemon

    def start(self):
        self._target(*self._args, **self._kwargs)

    def join(self, timeout=None):
        return None

    def is_alive(self):
        return False


# ---------------------------------------------------------------------------
# R23-1：.igt_bak_* 恢复候选不被自动清理删除
# ---------------------------------------------------------------------------

class TestR23BackupCleanupPreserved:
    def test_cleanup_folder_keep_backup_files_preserves_old_and_empty_backups(
            self, tmp_path, monkeypatch):
        monkeypatch.setenv('IMAGE_TAGGER_DATA_DIR', str(tmp_path / 'data'))
        monkeypatch.setenv('IMAGE_TAGGER_BACKUP_DIR', str(tmp_path / 'bakcache'))
        d = tmp_path / 'photos'
        d.mkdir()
        old_ts = time.time() - 8 * 24 * 3600
        p1 = d / '.igt_bak_20261218-120000_2020-01-02_03-04-05_abcd1234.jpg'
        p1.write_bytes(b'\xff\xd8\xff\xd9' + b'x' * 200)
        os.utime(p1, (old_ts, old_ts))
        p2 = d / '.igt_bak_20261218-120000_empty_eeff0011.jpg'
        p2.write_bytes(b'')
        os.utime(p2, (old_ts, old_ts))

        st = cu.cleanup_folder(str(d), keep_backup_files=True)
        assert os.path.exists(p1)
        assert os.path.exists(p2)
        assert len(st['removed']) == 0

        # 默认清理行为（地理页/缓存）保持不变：超期非空备份仍回收
        cu.cleanup_folder(str(d))  # 默认回收行为：删除超期非空备份
        assert not os.path.exists(p1)

    def test_date_scan_does_not_delete_listed_old_backup(
            self, tmp_path, monkeypatch):
        monkeypatch.setenv('IMAGE_TAGGER_DATA_DIR', str(tmp_path / 'data'))
        monkeypatch.setenv('IMAGE_TAGGER_BACKUP_DIR', str(tmp_path / 'bakcache'))
        d = tmp_path / 'photos'
        d.mkdir()
        name = '.igt_bak_20261218-120000_photo 2019-05-06 07-08-09_abcd1234.jpg'
        p = d / name
        _write_jpeg_with_date(p)
        old_ts = time.time() - 8 * 24 * 3600
        os.utime(p, (old_ts, old_ts))

        calls = []

        def _spy_schedule(folder, **kw):
            calls.append((folder, kw))
            return cu.cleanup_folder(folder, **kw)

        monkeypatch.setattr(dt, 'schedule_folder_cleanup', _spy_schedule)
        tab = dt.DateTab.__new__(dt.DateTab)
        tab.app = types.SimpleNamespace(
            post_to_ui=lambda fn: fn(), release_processing=lambda: None)
        tab.status_var = _Var()
        tab.progress_var = _Var()
        tab._append_log = lambda *a, **k: None
        tab._update_preview = lambda *a, **k: None
        tab._set_ui_processing_state = lambda *a, **k: None

        tab._scan_thread(str(d), 'change_date', False, scan_skip_existing=False)
        assert [fi['filename'] for fi in tab.files_to_process] == [name]
        assert os.path.exists(p), '扫描列入列表的 .igt_bak_ 备份不能在扫描收尾被删除'
        assert calls and all(kw.get('keep_backup_files') is True for _, kw in calls)

    def test_change_date_success_on_old_backup_survives_post_cleanup(
            self, tmp_path, monkeypatch):
        monkeypatch.setenv('IMAGE_TAGGER_DATA_DIR', str(tmp_path / 'data'))
        monkeypatch.setenv('IMAGE_TAGGER_BACKUP_DIR', str(tmp_path / 'bakcache'))
        d = tmp_path / 'photos'
        d.mkdir()
        name = '.igt_bak_20261218-120000_photo 2019-05-06 07-08-09_abcd1234.jpg'
        p = d / name
        _write_jpeg_with_date(p)
        old_ts = time.time() - 8 * 24 * 3600
        os.utime(p, (old_ts, old_ts))

        monkeypatch.setattr(
            dt, 'schedule_folder_cleanup',
            lambda folder, **kw: cu.cleanup_folder(folder, **kw) if folder else None)

        tab = dt.DateTab.__new__(dt.DateTab)
        tab.app = types.SimpleNamespace(
            post_to_ui=lambda fn: fn(), root=None,
            acquire_processing=lambda: True, release_processing=lambda: None)
        tab._append_log = lambda *a, **k: None
        tab._update_preview = lambda *a, **k: None
        tab._set_ui_processing_state = lambda *a, **k: None
        tab.status_var = _Var()
        tab.progress_var = _Var()
        tab.date_renamer = MediaDateRenamer(dry_run=False)
        tab._stop_event = __import__('threading').Event()
        tab._main_task_running = True
        tab._processing = True
        tab._last_scan_folder = str(d)
        fi = {'path': str(p), 'filename': name, 'original_date': None,
              'new_date': '2019-05-06 07:08:09',
              'status': FileStatus.PENDING_DATE_CHANGE, 'scan_error': False}
        tab.files_to_process = [fi]
        monkeypatch.setattr(dt, 'CompletionDialog', lambda *a, **k: None)

        tab._process_thread(False, 'change_date', False, '', '')
        assert fi['status'] == FileStatus.DATE_CHANGED
        assert os.path.exists(p), '改日期成功的 .igt_bak_ 备份不能在批末清理中被删除'


# ---------------------------------------------------------------------------
# R23-2：多层嵌套 .igt_bak_ 前缀剥离
# ---------------------------------------------------------------------------

class TestR23NestedBakPrefix:
    def test_double_nested_prefix_no_orig_date_returns_none(self):
        name = ('.igt_bak_20261226-180000_.igt_bak_20261225-170622_'
                'IMG_1234_01y2rr1o_abcd1234.jpg')
        assert parse_datetime_from_filename(name) is None

    def test_double_and_triple_nested_prefix_returns_orig_date(self):
        d2 = ('.igt_bak_20261226-180000_.igt_bak_20261225-170622_'
              '拍摄 2019-05-06 07-08-09_01y2rr1o_abcd1234.jpg')
        d3 = ('.igt_bak_20261227-190000_' + d2)
        assert parse_datetime_from_filename(d2) == datetime(2019, 5, 6, 7, 8, 9)
        assert parse_datetime_from_filename(d3) == datetime(2019, 5, 6, 7, 8, 9)

    def test_renamer_dry_run_rejects_nested_backup_without_orig_date(
            self, tmp_path):
        name = ('.igt_bak_20261226-180000_.igt_bak_20261225-170622_'
                'IMG_1234_01y2rr1o_abcd1234.jpg')
        p = tmp_path / name
        p.write_bytes(b'\xff\xd8\xff\xd9')
        ok, msg, skipped = MediaDateRenamer(dry_run=True).process_file(
            str(p), skip_existing=False)
        assert ok is False and skipped is False
        assert '无法从文件名解析日期时间' in msg


# ---------------------------------------------------------------------------
# R23-3：RAW .xmp sidecar 联动改名与移回收站
# ---------------------------------------------------------------------------

def _make_sidecar_raw(tmp_path, stem='IMG_0001.NEF'):
    p = tmp_path / stem
    p.write_bytes(b'II*\x00\x08\x00\x00\x00' + b'\x00' * 200)
    eu.update_raw_gps(str(p), {'latitude': 31.23, 'longitude': 121.47,
                               'altitude': 12.0})
    assert os.path.isfile(str(p) + '.xmp')
    return p


def _base_date_tab():
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.app = types.SimpleNamespace(
        post_to_ui=lambda fn: fn(), root=None, lock=__import__('threading').Lock(),
        acquire_processing=lambda: True, release_processing=lambda: None,
        register_thread=lambda t: None)
    tab.rename_prefix = _Var('')
    tab.rename_suffix = _Var('')
    tab._stop_event = __import__('threading').Event()
    tab._append_log = lambda *a, **k: None
    tab._update_preview = lambda *a, **k: None
    tab._set_ui_processing_state = lambda *a, **k: None
    tab.progress_var = _Var()
    tab.status_var = _Var()
    return tab


class TestR23SidecarRename:
    def test_process_single_file_rename_moves_sidecar(self, tmp_path):
        raw = _make_sidecar_raw(tmp_path)
        tab = _base_date_tab()
        fi = {'path': str(raw), 'filename': raw.name,
              'original_date': '2020-01-02 03:04:05',
              'status': FileStatus.PENDING_RENAME, 'scan_error': False}
        kind, updates = tab._process_single_file(
            fi, 'rename_file', False, False, '', '')
        fi.update(updates or {})
        new_path = fi['path']
        assert kind == 'success' and os.path.exists(new_path)
        assert os.path.basename(new_path) == '2020-01-02_03-04-05.NEF'
        assert not os.path.exists(str(raw) + '.xmp'), '旧名 sidecar 不应残留'
        assert os.path.isfile(new_path + '.xmp')
        assert eu.extract_raw_gps_with_exiftool(new_path) == (31.23, 121.47, 12.0)

    def test_rename_single_locked_moves_sidecar(self, tmp_path, monkeypatch):
        raw = _make_sidecar_raw(tmp_path)
        tab = _base_date_tab()
        monkeypatch.setattr(dt.messagebox, 'askstring',
                            lambda *a, **k: '2020-01-02_03-04-05.NEF')
        monkeypatch.setattr(dt.messagebox, 'showerror', lambda *a, **k: None)
        fi = {'path': str(raw), 'filename': raw.name,
              'status': FileStatus.PENDING_RENAME}
        tab._rename_single_locked(fi, 'iid')
        new_path = fi['path']
        assert new_path.endswith('2020-01-02_03-04-05.NEF')
        assert not os.path.exists(str(raw) + '.xmp')
        assert os.path.isfile(new_path + '.xmp')

    def test_batch_rename_items_moves_sidecar(self, tmp_path, monkeypatch):
        raw = _make_sidecar_raw(tmp_path)
        tab = _base_date_tab()
        monkeypatch.setattr(dt.threading, 'Thread', _SyncThread)
        monkeypatch.setattr(dt.messagebox, 'askyesno', lambda *a, **k: True)
        monkeypatch.setattr(dt.messagebox, 'showinfo', lambda *a, **k: None)
        monkeypatch.setattr(tab, '_apply_rename_results',
                            lambda items: [fi.update(path=t, filename=n)
                                           for fi, t, n in items], raising=False)
        fi = {'path': str(raw), 'filename': raw.name,
              'original_date': '2020-01-02 03:04:05',
              'status': FileStatus.PENDING_RENAME}
        tab._batch_rename_items(['i1'], {str(raw): fi}, files=[fi])
        new_path = fi['path']
        assert new_path.endswith('2020-01-02_03-04-05.NEF')
        assert not os.path.exists(str(raw) + '.xmp')
        assert os.path.isfile(new_path + '.xmp')

    def test_sidecar_collision_not_overwritten(self, tmp_path, monkeypatch):
        warnings = []
        monkeypatch.setattr(dt, 'log_warning', lambda m: warnings.append(m))
        src = tmp_path / 'A.NEF'
        dst = tmp_path / 'B.NEF'
        src.write_bytes(b'a')
        src_xmp = tmp_path / 'A.NEF.xmp'
        src_xmp.write_text('NEW-XMP', encoding='utf-8')
        dst.write_bytes(b'b')
        dst_xmp = tmp_path / 'B.NEF.xmp'
        dst_xmp.write_text('EXISTING-XMP', encoding='utf-8')
        helper = getattr(dt, '_move_raw_sidecar_after_rename', None)
        assert helper is not None
        err = helper(str(src), str(dst))
        assert err is not None, '目标 sidecar 冲突时应返回非致命告警信息'
        assert dst_xmp.read_text(encoding='utf-8') == 'EXISTING-XMP'
        assert warnings


class TestR23RecycleSidecarAndProtected:
    def test_delete_items_trashes_sidecar_but_reports_media_count(
            self, tmp_path, monkeypatch):
        raw = tmp_path / 'A.NEF'
        raw.write_bytes(b'raw')
        xmp = tmp_path / 'A.NEF.xmp'
        xmp.write_text('<xmp/>', encoding='utf-8')
        tab = _base_date_tab()
        tab._processing = False
        tab._scanning = False
        tab.files_to_process = [{'path': str(raw), 'filename': raw.name}]
        captured = {}
        applied = {}

        def fake_send(paths):
            paths = list(paths)
            captured['paths'] = paths
            for p in paths:
                os.remove(p)
            return len(paths), []

        monkeypatch.setattr(dt, 'send_to_recycle_bin', fake_send)
        monkeypatch.setattr(dt.threading, 'Thread', _SyncThread)
        monkeypatch.setattr(dt.messagebox, 'askyesno', lambda *a, **k: True)
        monkeypatch.setattr(dt.messagebox, 'showwarning', lambda *a, **k: None)
        monkeypatch.setattr(
            tab, '_apply_delete_results',
            lambda s, f, ps: applied.update(s=s, f=f, ps=ps), raising=False)

        tab._delete_items([], selected_paths=[str(raw)])
        assert str(xmp) in captured['paths'], '移至回收站应一并带走同名 .xmp sidecar'
        assert not xmp.exists()
        assert applied['s'] == 1 and applied['f'] == [], '成功计数应只按媒体文件计（1 而非 2）'


# ---------------------------------------------------------------------------
# R23-4：右键保护检查与延迟恢复记录保留
# ---------------------------------------------------------------------------

class TestR23ProtectedContextMenuAndRetry:
    def test_rename_single_locked_skips_protected_backup(
            self, tmp_path, monkeypatch):
        bak = tmp_path / '.igt_bak_20261218-120000_a_abcd1234.jpg'
        bak.write_bytes(b'orig')
        cu.protect_backup_path(str(bak))
        try:
            tab = _base_date_tab()
            warns = []
            monkeypatch.setattr(dt.messagebox, 'askstring',
                                lambda *a, **k: pytest.fail('受保护备份不应弹出改名输入框'))
            monkeypatch.setattr(dt.messagebox, 'showwarning',
                                lambda *a, **k: warns.append(a))
            monkeypatch.setattr(dt.messagebox, 'showerror',
                                lambda *a, **k: pytest.fail('不应进入文件系统改名'))
            fi = {'path': str(bak), 'filename': bak.name}
            tab._rename_single_locked(fi, 'iid')
            assert warns, '应给出受保护提示'
            assert bak.read_bytes() == b'orig' and fi['path'] == str(bak)
        finally:
            cu.unprotect_backup_path(str(bak))

    def test_batch_rename_items_skips_protected_backup(
            self, tmp_path, monkeypatch):
        bak = tmp_path / '.igt_bak_20261218-120000_a_abcd1234.jpg'
        bak.write_bytes(b'orig')
        cu.protect_backup_path(str(bak))
        try:
            tab = _base_date_tab()
            monkeypatch.setattr(dt.threading, 'Thread', _SyncThread)
            monkeypatch.setattr(dt.messagebox, 'showinfo', lambda *a, **k: None)
            monkeypatch.setattr(dt.messagebox, 'askyesno',
                                lambda *a, **k: pytest.fail('全部受保护时不应弹确认'))
            fi = {'path': str(bak), 'filename': bak.name,
                  'original_date': '2020-01-02 03:04:05',
                  'status': FileStatus.PENDING_RENAME}
            tab._batch_rename_items(['i1'], {str(bak): fi}, files=[fi])
            assert bak.name.startswith('.igt_bak_')
        finally:
            cu.unprotect_backup_path(str(bak))

    def test_delete_items_skips_protected_backup(
            self, tmp_path, monkeypatch):
        bak = tmp_path / '.igt_bak_20261218-120000_a_abcd1234.jpg'
        bak.write_bytes(b'orig')
        cu.protect_backup_path(str(bak))
        try:
            tab = _base_date_tab()
            tab._processing = False
            tab._scanning = False
            monkeypatch.setattr(dt.messagebox, 'showwarning', lambda *a, **k: None)
            monkeypatch.setattr(dt.messagebox, 'askyesno',
                                lambda *a, **k: pytest.fail('全受保护时不应弹确认'))
            monkeypatch.setattr(dt, 'send_to_recycle_bin',
                                lambda *a, **k: pytest.fail('不应调用回收站'))
            tab._delete_items([], selected_paths=[str(bak)])
            assert bak.exists()
        finally:
            cu.unprotect_backup_path(str(bak))

    def test_retry_pending_restores_keeps_record_when_backup_temporarily_missing(
            self, tmp_path, monkeypatch):
        monkeypatch.setenv('IMAGE_TAGGER_BACKUP_DIR', str(tmp_path / 'bak'))
        f = tmp_path / 'b.NEF'
        f.write_bytes(b'broken-123')
        bak = tmp_path / 'external' / 'vol_backup.igt_bak_NEF'
        eu._register_pending_restore(str(f), str(bak), orig_times=None, orig_size=10)

        logs = []
        restored, remaining = eu.retry_pending_restores(logs.append)
        assert (restored, remaining) == (0, 1)
        assert eu.has_pending_restore(str(f)) is True
        assert eu.cleanup_utils.is_protected_backup_path(str(bak)) is True
        assert len(logs) == 1 and 'b.NEF' in logs[0]
        assert str(tmp_path) not in logs[0]
        assert '已保留备份' not in logs[0], '备份暂不在原路径时不能误报「已保留备份」'

        # 外部盘重新挂载/备份恢复出现后即可真正恢复成功
        bak.parent.mkdir(parents=True, exist_ok=True)
        bak.write_bytes(b'0123456789')
        logs2 = []
        restored2, remaining2 = eu.retry_pending_restores(logs2.append)
        assert (restored2, remaining2) == (1, 0)
        assert f.read_bytes() == b'0123456789'


# ---------------------------------------------------------------------------
# R23-5：停止后进度状态不覆盖取消状态、结果区标题一致
# ---------------------------------------------------------------------------

class TestR23StopStatusConsistency:
    def test_geo_progress_and_iteration_suppressed_after_stop(
            self, monkeypatch):
        tab = gt.GeoTab.__new__(gt.GeoTab)
        app = types.SimpleNamespace(
            lock=__import__('threading').Lock(), a=[1], b=[2], gps_data=[],
            post_to_ui=lambda fn: fn())
        tab.app = app
        tab.status_values = []
        tab.status_var = types.SimpleNamespace(set=lambda v: tab.status_values.append(v))
        tab.progress_var = _Var()
        inserts = []
        tab.result_text = types.SimpleNamespace(
            config=lambda **k: None, see=lambda *a: None, delete=lambda *a: None,
            insert=lambda pos, txt: inserts.append(txt))
        tab._threshold_min_cache = 30
        tab._stop_event = __import__('threading').Event()
        tab.root_after = lambda fn: fn()

        def fake_service(*a, **kw):
            ev = tab._stop_event
            ev.set()  # 模拟处理过程中用户点击停止
            # 停止后由 worker 继续投递的回调不应再改 status_var
            cb = kw.get('progress_callback')
            icb = kw.get('iteration_callback')
            cb(50, 1, 2, '比对进度')
            icb(1, 10)
            return 0, list(app.a), list(app.b)

        monkeypatch.setattr(gt, 'process_location_info', fake_service)
        tab.process_location_info()
        assert tab.status_var is not None
        assert tab.status_values == [_('操作被取消')] or all(
            not s.startswith('比对进度') and not s.startswith('迭代 ')
            for s in tab.status_values if s != _('操作被取消'))
        assert not any('比对进度:' in s for s in tab.status_values)
        assert not any(_('===== 处理完成 =====') in s for s in inserts), (
            '已取消任务不应在结果区打印「===== 处理完成 =====」标题')
        assert any(_('操作被取消') in s for s in inserts)

    def test_date_retry_loop_does_not_post_progress_status_after_stop(self):
        tab = dt.DateTab.__new__(dt.DateTab)
        status_sets = []
        tab.status_var = types.SimpleNamespace(set=lambda v: status_sets.append(v))
        tab.progress_var = _Var()
        tab._update_preview_row = lambda *a, **k: None
        tab.app = types.SimpleNamespace(post_to_ui=lambda fn: fn())
        ev = __import__('threading').Event()
        tab._stop_event = ev

        def fake_one(fi, *a, **k):
            ev.set()
            return 'skipped', None

        tab._process_single_file = fake_one
        tab._execute_retry_loop(
            [{'path': '/nonexistent/a.jpg', 'status': FileStatus.PENDING_DATE_CHANGE}],
            'change_date', False, False, '', '', stop_event=ev)
        assert not any(s.startswith('进度:') or s.startswith('重试第')
                       for s in status_sets if isinstance(s, str))


def _(s):
    from utils.i18n import _ as tr
    return tr(s)
