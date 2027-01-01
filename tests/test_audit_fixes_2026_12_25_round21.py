"""第二十一轮审核修复回归测试（对应 审核报告_2026-12-25_第二十一轮.md）。"""

import gc
import inspect
import math
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest
from PIL import Image


def _pending(eu, path):
    return eu.RestorePendingError(
        '无法恢复原文件，已保留备份，将在其它文件处理完成后自动重试恢复',
        file_path=str(path), backup_path='/tmp/pending-backup')


def _patch_video_common(eu, monkeypatch, path):
    path.write_bytes(b'x')
    monkeypatch.setattr(eu, '_get_stat', lambda fp: (1, 2, 3))
    monkeypatch.setattr(eu, '_restore_times', lambda *a, **k: None)
    monkeypatch.setattr(eu, '_make_backup', lambda fp: None)
    monkeypatch.setattr(eu, 'log_warning', lambda *a, **k: None)


@pytest.mark.parametrize('kind', [
    'video_gps', 'audio_gps', 'video_date', 'audio_date_qt',
    'audio_date_xmp', 'jpeg_gps', 'jpeg_date', 'remove_gps_xmp',
])
def test_sync_restore_pending_never_swallowed(tmp_path, monkeypatch, kind):
    import utils.exif_utils as eu
    p = tmp_path / (kind + ('.jpg' if kind.startswith('jpeg') or kind.startswith('remove') else '.dat'))
    _patch_video_common(eu, monkeypatch, p)
    err = _pending(eu, p)
    calls = []

    def fake_run(args, file_path, **kw):
        calls.append(args)
        if kind == 'video_gps':
            fail_at = 2
        elif kind == 'audio_gps':
            fail_at = 2
        elif kind == 'video_date':
            fail_at = 2
        elif kind == 'audio_date_qt':
            fail_at = 2
        elif kind == 'audio_date_xmp':
            fail_at = 3
        else:
            fail_at = 1
        if len(calls) == fail_at:
            raise err

    monkeypatch.setattr(eu, '_run_exiftool', fake_run)
    monkeypatch.setattr(eu, '_collect_xmp_date_sync_args',
                        lambda fp, d: ['-XMP:CreateDate=2020:01:01 00:00:00'])

    with pytest.raises(eu.RestorePendingError):
        if kind == 'video_gps':
            eu.update_video_gps(str(p), {'latitude': 1, 'longitude': 2})
        elif kind == 'audio_gps':
            eu.update_audio_gps(str(p), {'latitude': 1, 'longitude': 2})
        elif kind == 'video_date':
            eu.update_video_date(str(p), datetime(2020, 1, 1))
        elif kind in ('audio_date_qt', 'audio_date_xmp'):
            p = tmp_path / (kind + '.m4a')
            _patch_video_common(eu, monkeypatch, p)
            eu.update_audio_date(str(p), datetime(2020, 1, 1))
        elif kind == 'jpeg_gps':
            monkeypatch.setattr(eu, 'jpeg_has_xmp', lambda fp: True)
            monkeypatch.setattr(eu, '_run_exiftool_json', lambda t: [{'XMP:GPSLatitude': 1}])
            eu._sync_jpeg_xmp_gps(str(p), 1, 2, None)
        elif kind == 'jpeg_date':
            eu._sync_jpeg_xmp_date(str(p), '2020:01:01 00:00:00')
        else:
            Image.new('RGB', (4, 4)).save(p, 'JPEG')
            monkeypatch.setattr(eu, '_run_exiftool_json', lambda t: [{'XMP:GPSLatitude': 1}])
            eu.remove_gps_info(str(p))


class _TimeoutPool:
    def run(self, args, timeout=60):
        import utils.exif_utils as eu
        raise eu._PoolTimeoutError('pool timeout')


@pytest.mark.parametrize('sidecar', [False, True])
def test_timeout_exception_type_preserved(tmp_path, monkeypatch, sidecar):
    import utils.exif_utils as eu
    p = tmp_path / 'large.mov'
    p.write_bytes(b'x')
    monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
    monkeypatch.setattr(eu, '_get_pool', lambda tool: _TimeoutPool())
    with pytest.raises(eu.WriteTimeoutError) as ei:
        if sidecar:
            eu._run_exiftool_sidecar(['-XMP:GPSLatitude=1'], str(p), str(p) + '.xmp')
        else:
            eu._execute_exiftool('/fake/exiftool', ['-XMP:GPSLatitude=1'], str(p))
    assert ei.value.is_timeout is True
    assert '超时' in eu.format_write_error(ei.value, str(p))
    assert str(tmp_path) not in eu.format_write_error(ei.value, str(p))


@pytest.mark.parametrize('fn_name,file_name,args', [
    ('update_video_gps', 'v.mp4', ({'latitude': 1, 'longitude': 2},)),
    ('update_audio_gps', 'a.m4a', ({'latitude': 1, 'longitude': 2},)),
    ('update_video_date', 'v.mp4', (datetime(2020, 1, 1),)),
    ('update_audio_date', 'a.m4a', (datetime(2020, 1, 1),)),
])
def test_multimethod_timeout_short_circuits(tmp_path, monkeypatch, fn_name, file_name, args):
    import utils.exif_utils as eu
    p = tmp_path / file_name
    _patch_video_common(eu, monkeypatch, p)
    monkeypatch.setattr(eu, '_collect_xmp_date_sync_args', lambda fp, d: [])
    timeout = eu.WriteTimeoutError('ExifTool 写入超时（60 秒）', 'detail path=' + str(p))
    calls = []

    def fake_run(*a, **k):
        calls.append(1)
        raise timeout

    monkeypatch.setattr(eu, '_run_exiftool', fake_run)
    with pytest.raises(eu.WriteTimeoutError):
        getattr(eu, fn_name)(str(p), *args)
    assert len(calls) == 1


def test_geo_timeout_not_retried_across_iterations(monkeypatch):
    import services.geo_processor as gp
    import utils.exif_utils as eu
    calls = []
    timeout = eu.WriteTimeoutError('ExifTool 写入超时（60 秒）', 'detail')
    monkeypatch.setattr(gp, 'preflight_backup_writability', lambda paths: (True, ''))
    monkeypatch.setattr(gp, 'retry_pending_restores', lambda **kw: (0, 0))
    monkeypatch.setattr(gp, '_update_file_location',
                        lambda *a: (calls.append(1), (_ for _ in ()).throw(timeout))[1])
    img = SimpleNamespace(dt=datetime(2020, 1, 1, 0, 5), path='/tmp/x.mov',
                          filename='x.mov', _write_retries=0)
    ref = SimpleNamespace(dt=datetime(2020, 1, 1), latitude=1, longitude=2, altitude=None)
    gp.process_location_info([ref], [img], [], threshold_minutes=60, max_iterations=10)
    assert len(calls) == 1


def test_date_timeout_marked_no_retry(monkeypatch):
    import ui.date_tab as dt
    import utils.exif_utils as eu
    timeout = eu.WriteTimeoutError('ExifTool 写入超时（60 秒）', 'detail')
    fi = {'path': '/tmp/x.mov', 'filename': 'x.mov'}

    class Renamer:
        def process_file_detailed(self, path, skip_existing=False):
            return False, eu.format_write_error(timeout, path), False, timeout

    tab = dt.DateTab.__new__(dt.DateTab)
    tab.date_renamer = Renamer()
    outcome, updates = tab._process_single_file(fi, 'change_date', False, False, '', '')
    assert outcome == 'failed'
    fi.update(updates)
    assert fi['_timed_out'] is True

    tab.app = SimpleNamespace(post_to_ui=lambda fn: None)
    tab.status_var = SimpleNamespace(set=lambda v: None)
    tab.progress_var = SimpleNamespace(set=lambda v: None)
    tab._update_preview_row = lambda f: None
    tab._process_single_file = lambda *a: (calls.append(1), ('failed', dict(updates)))[1]
    calls = []
    monkeypatch.setattr(dt.time, 'sleep', lambda s: None)
    tab._execute_retry_loop([fi], 'change_date', False, False, '', '')
    assert len(calls) == 1


def test_geo_preflight_failure_still_retries_pending(monkeypatch):
    import services.geo_processor as gp
    retries = []
    monkeypatch.setattr(gp, 'preflight_backup_writability', lambda paths: (False, '预检失败'))
    monkeypatch.setattr(gp, 'retry_pending_restores',
                        lambda **kw: retries.append(kw) or (0, 0))
    img = SimpleNamespace(dt=datetime(2020, 1, 1), path='/tmp/a.jpg')
    result = gp.process_location_info([], [img], [], log_callback=lambda s: None)
    assert result[0] == 0 and len(retries) == 1


def test_per_file_locks_reclaimed():
    import utils.exif_utils as eu
    for i in range(500):
        with eu._per_file_lock('/tmp/igt-round21-lock-%d.jpg' % i):
            pass
    gc.collect()
    assert len(eu._file_locks) < 20


@pytest.mark.parametrize('value', ['inf', '-inf', 'nan', 'Infinity'])
def test_gpx_nonfinite_altitude_not_serialized(tmp_path, value):
    from utils.gpx_utils import parse_gpx_file, create_gpx_element
    p = tmp_path / 'alt.gpx'
    p.write_text(
        '<gpx><trk><trkseg><trkpt lat="30" lon="120"><ele>' + value +
        '</ele><time>2024-01-01T00:00:00Z</time></trkpt></trkseg></trk></gpx>')
    points = parse_gpx_file(str(p))
    assert len(points) == 1 and points[0]['altitude'] is None
    out = create_gpx_element(points)
    assert out.find('.//ele') is None


def test_gpx_export_filters_nonfinite_altitude_from_caller_data():
    from utils.gpx_utils import create_gpx_element
    pts = [{'latitude': 30, 'longitude': 120, 'altitude': math.inf,
            'datetime': datetime(2024, 1, 1)}]
    assert create_gpx_element(pts).find('.//ele') is None


def test_results_recycle_failures_hide_paths_and_log_details(monkeypatch):
    import ui.results_window as rw
    warnings = []
    prompts = []
    logs = []
    monkeypatch.setattr(rw.messagebox, 'showwarning',
                        lambda *a, **k: warnings.append(a))
    monkeypatch.setattr(rw.messagebox, 'askyesno_labels',
                        lambda *a, **k: prompts.append((a, k)) or False,
                        raising=False)
    monkeypatch.setattr(rw, 'log_warning', logs.append)
    obj = rw.ResultsWindow.__new__(rw.ResultsWindow)
    obj.app = SimpleNamespace(lock=threading.Lock(), a=[], b=[],
                              release_processing=lambda: None)
    obj.window = SimpleNamespace(winfo_exists=lambda: True,
                                 after=lambda delay, fn: None)
    obj.progress_label = SimpleNamespace(config=lambda **k: None)
    obj.progress_bar = {'value': 0}
    obj.refresh = lambda: None
    obj._apply_delete_results(
        [], 0, [('/secret/dir/a.jpg', "Permission denied: '/secret/dir/a.jpg'")])
    assert warnings == []
    body = prompts[0][0][1]
    assert 'a.jpg' in body and '是否永久删除？删除后无法从回收站恢复。' in body
    assert '/secret' not in body and 'Permission denied' not in body
    assert any('/secret' in s for s in logs)


def test_geo_wrappers_format_errors(monkeypatch):
    import ui.geo_tab as gt
    shown = []
    monkeypatch.setattr(gt.messagebox, 'showerror', lambda *a, **k: shown.append(a))
    monkeypatch.setattr(gt, 'schedule_folder_cleanup', lambda folder: None)

    class App:
        root = None

        def post_to_ui(self, fn):
            fn()

    obj = gt.GeoTab.__new__(gt.GeoTab)
    obj.app = App()
    obj.update_ui_state = lambda *a: None
    obj.extract_image_info = lambda *a, **k: (_ for _ in ()).throw(
        PermissionError(13, 'Permission denied', '/secret/a.jpg'))
    obj.process_location_info = obj.extract_image_info
    obj._extract_wrapper('/secret')
    obj._process_wrapper()
    assert len(shown) == 2
    assert all('/secret' not in s and 'Errno' not in s for a in shown for s in a)


def test_ui_error_channels_no_raw_str_e():
    import ui.date_tab as dt
    import ui.geo_tab as gt
    import ui.dialogs as dlg
    import ui.results_window as rw
    date_src = inspect.getsource(dt)
    geo_src = inspect.getsource(gt)
    dialog_src = inspect.getsource(dlg)
    results_src = inspect.getsource(rw)
    assert "'status_detail': str(e)" not in date_src
    assert '处理失败") + ": " + str(e)' not in date_src
    assert date_src.count('lambda e=str(e)') == 0
    assert geo_src.count('lambda e=str(e)') == 0
    assert '处理位置信息时出错: ") + str(e)' not in geo_src
    assert '提取图像信息时出错: ") + str(e)' not in geo_src
    assert dialog_src.count('_("文件已被移动或删除: ") + self.file_info.path') == 0
    assert 'str(p) + " - " + str(err)' not in results_src


def test_batch_bad_new_date_isolates_failure_without_unbound_fp(monkeypatch):
    import ui.date_tab as dt
    from models.media_file import FileStatus
    inserted = []

    class Text:
        def config(self, **k): pass
        def insert(self, idx, text): inserted.append(text)
        def see(self, idx): pass

    class Var:
        def set(self, value): pass

    threads = []
    app = SimpleNamespace(root=None, lock=threading.Lock(),
                          post_to_ui=lambda fn: fn(), release_processing=lambda: None,
                          acquire_processing=lambda: True,
                          register_thread=threads.append)
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.app = app
    tab.log_text = Text()
    tab.progress_var = Var()
    tab.status_var = Var()
    tab._retry_pending_restores_logged = lambda: None
    tab._set_ui_processing_state = lambda disabled: None
    tab._apply_batch_date_moves = lambda moves: None
    tab._update_preview = lambda: None
    monkeypatch.setattr(dt.messagebox, 'askyesno', lambda *a, **k: True)
    monkeypatch.setattr(dt.messagebox, 'showinfo', lambda *a, **k: None)
    monkeypatch.setattr(dt.messagebox, 'showwarning', lambda *a, **k: None)
    files = [{'path': '/tmp/bad.jpg', 'new_date': 'not-a-date',
              'status': FileStatus.PENDING_DATE_CHANGE}]
    dt.DateTab._batch_set_dates_from_filename(tab, [], {}, files=files)
    for t in threads:
        t.join(5) if hasattr(t, 'join') else None
    import time
    deadline = time.time() + 5
    while getattr(tab, '_processing', False) and time.time() < deadline:
        time.sleep(0.02)
    text = ''.join(inserted)
    assert 'not defined' not in text and 'UnboundLocalError' not in text
    assert '失败: 1' in text
