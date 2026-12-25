"""日期页「扫描文件」纳入 .igt_bak_* 备份的回归测试

需求确认（2026-12-25）：
- 仅日期处理入口（date_tab 扫描）纳入 .igt_bak_* 媒体扩展名备份；
- 其它隐藏文件（._ AppleDouble、.DS_Store、.hidden.jpg、.igt_tmp_*）仍排除；
- 地理页「提取图像信息」（media_scanner.scan_folder）保持排除所有隐藏文件/备份；
- 仍处于延迟恢复保护（is_protected_backup_path）的备份不纳入扫描与处理；
- 文件名解析先剥掉 .igt_bak_YYYYMMDD-HHMMSS_ 前缀，不误取备份生成时间。
"""

import os
import threading
from datetime import datetime

import ui.date_tab as dt
import utils.cleanup_utils as cu
from models.media_file import FileStatus


class _Var:
    def __init__(self, value=None):
        self.value = value

    def get(self):
        return self.value

    def set(self, v):
        self.value = v


class _App:
    def __init__(self):
        self.root = None
        self.released = 0
        self.acquired = 0
        self.lock = threading.Lock()

    def post_to_ui(self, fn):
        fn()

    def acquire_processing(self):
        self.acquired += 1
        return True

    def release_processing(self):
        self.released += 1


def _run_date_scan(tmp_path, monkeypatch, mode='change_date'):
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
    dt.DateTab._scan_thread(tab, str(tmp_path), mode, False, True)
    return tab


def test_date_scan_includes_igt_bak_and_excludes_other_hidden(tmp_path, monkeypatch):
    bak_name = '.igt_bak_20261225-170622_拍摄 2015-06-24 11-46-23_01y2rr1o.NEF'
    (tmp_path / bak_name).write_bytes(b'x' * 32)
    (tmp_path / 'normal.jpg').write_bytes(b'x' * 32)
    (tmp_path / '._normal.jpg').write_bytes(b'x' * 32)
    (tmp_path / '.hidden.jpg').write_bytes(b'x' * 32)
    (tmp_path / '.DS_Store').write_bytes(b'x' * 32)
    (tmp_path / '.igt_tmp_abcdef.jpg').write_bytes(b'x' * 32)
    # 非隐藏子目录里的 .igt_bak_* 也应被扫到
    bdir = tmp_path / 'backups'
    bdir.mkdir()
    (bdir / '.igt_bak_20261225-170621_普通备份.jpg').write_bytes(b'x' * 32)
    # 隐藏子目录仍跳过
    hdir = tmp_path / '.Trashes'
    hdir.mkdir()
    (hdir / '.igt_bak_20261225-170620_废纸篓.jpg').write_bytes(b'x' * 32)

    tab = _run_date_scan(tmp_path, monkeypatch)
    names = sorted(fi['filename'] for fi in tab.files_to_process)
    assert names == sorted([
        bak_name, 'normal.jpg', '.igt_bak_20261225-170621_普通备份.jpg'])
    by_name = {fi['filename']: fi for fi in tab.files_to_process}
    assert by_name[bak_name]['new_date'] == '2015-06-24 11:46:23'
    assert by_name[bak_name]['status'] == FileStatus.PENDING_DATE_CHANGE


def test_geo_scan_folder_still_excludes_igt_bak(tmp_path):
    from PIL import Image
    from services.media_scanner import scan_folder
    Image.new('RGB', (8, 8)).save(str(tmp_path / 'normal.jpg'), 'JPEG')
    (tmp_path / '.igt_bak_20261225-170622_a.NEF').write_bytes(b'x' * 32)
    a_list, b_list, _gps, total, _skip = scan_folder(str(tmp_path))
    assert total == 1
    paths = [getattr(x, 'path', str(x)) for x in (a_list + b_list)]
    assert len(paths) == 1 and paths[0].endswith('normal.jpg')


def test_date_scan_skips_protected_backups(tmp_path, monkeypatch):
    protected = tmp_path / '.igt_bak_protected1.NEF'
    free = tmp_path / '.igt_bak_freebak22.NEF'
    protected.write_bytes(b'original-copy')
    free.write_bytes(b'leftover-copy')
    cu.protect_backup_path(str(protected))
    try:
        tab = _run_date_scan(tmp_path, monkeypatch)
        names = [fi['filename'] for fi in tab.files_to_process]
        assert names == [free.name]
    finally:
        cu.unprotect_backup_path(str(protected))


def test_parse_datetime_strips_backup_timestamp_prefix():
    from utils.media_utils import parse_datetime_from_filename
    assert parse_datetime_from_filename(
        '.igt_bak_20261225-170622_20200102_030405_abcd1234.NEF'
    ) == datetime(2020, 1, 2, 3, 4, 5)
    assert parse_datetime_from_filename(
        '.igt_bak_20261225-170622_no_date_abcd1234.NEF'
    ) is None
    # 普通非备份文件名行为不变
    assert parse_datetime_from_filename('20261225-170622_photo.jpg') is not None


def test_processing_skips_backup_that_becomes_protected_after_scan(
        tmp_path, monkeypatch):
    fp = str(tmp_path / '.igt_bak_lateprot.NEF')
    open(fp, 'wb').write(b'orig')
    monkeypatch.setattr(dt, 'update_file_shooting_date',
                       lambda *a, **k: (_ for _ in ()).throw(AssertionError('must not write')))
    monkeypatch.setattr(dt, '_no_clobber_rename',
                       lambda *a, **k: (_ for _ in ()).throw(AssertionError('must not rename')))

    fi = {'path': fp, 'filename': os.path.basename(fp),
          'new_date': '2015-06-24 11:46:23', 'original_date': '2015-06-24 11:46:23',
          'status': FileStatus.PENDING_DATE_CHANGE}
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.files_to_process = [fi]

    cu.protect_backup_path(fp)
    try:
        _fc, to_process = dt.DateTab._get_eligible_files(tab, 'change_date', False)
        assert to_process == []
        assert dt.DateTab._process_single_file_change_date(tab, fi, False, False)['status'] == FileStatus.SKIPPED
        assert dt.DateTab._process_single_file_rename(tab, fi, False, '', '')['status'] == FileStatus.SKIPPED
        kind, upd = dt.DateTab._process_single_file(tab, fi, 'change_date', False, False, '', '')
        assert kind == 'skipped' and upd['status'] == FileStatus.SKIPPED
    finally:
        cu.unprotect_backup_path(fp)


def test_batch_from_filename_excludes_protected_backup(tmp_path, monkeypatch):
    fp = str(tmp_path / '.igt_bak_batchprot.NEF')
    open(fp, 'wb').write(b'orig')
    cu.protect_backup_path(fp)
    infos = []
    monkeypatch.setattr(dt.messagebox, 'showinfo', lambda *a, **k: infos.append(a))
    monkeypatch.setattr(dt.messagebox, 'showwarning', lambda *a, **k: None)
    app = _App()
    tab = dt.DateTab.__new__(dt.DateTab)
    tab.app = app
    try:
        fi = {'path': fp, 'status': FileStatus.PENDING_DATE_CHANGE,
              'new_date': '2015-06-24 11:46:23'}
        dt.DateTab._batch_set_dates_from_filename(tab, [], {}, files=[fi])
        assert app.acquired == 0  # 未进入实际处理
        assert infos  # 弹出了“没有符合条件的文件可处理”说明
    finally:
        cu.unprotect_backup_path(fp)
