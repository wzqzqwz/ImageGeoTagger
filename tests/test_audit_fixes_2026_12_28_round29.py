"""第二十九轮审核修复回归测试（2026-12-28）

覆盖：
- R29-1：PIL GPS 读取对零分母 Rational 的安全转换（Pillow 11 抛异常 / 12 返回 nan）
- R29-2：地理页扫描空目录/仅含 GPX 目录时保留已提取的图像结果
- R29-3：切换语言重建界面时保留日志/结果摘要与已处理文件状态
- R29-4：待延迟恢复文件在手动重命名/删除/单文件编辑对话框被拦截
"""

import json
import logging
import os
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest
from PIL import Image
import piexif

import ui.date_tab as dt_mod
import ui.dialogs as dialogs_mod
import ui.geo_tab as gt_mod
from models.gps_data import GpsPoint
from models.media_file import FileStatus
from ui.date_tab import DateTab
from ui.dialogs import EditCoordinatesDialog, EditShootingDateDialog
from ui.geo_tab import GeoTab
from utils import exif_utils
from utils.i18n import _


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------

class _RaisesZeroDiv:
    """模拟 Pillow <12 的 IFDRational：分母为 0 时 float() 抛 ZeroDivisionError。"""

    def __float__(self):
        raise ZeroDivisionError('division by zero')


class _Btn:
    def __init__(self):
        self.kwargs = {}

    def config(self, **kw):
        self.kwargs.update(kw)

    def pack(self, **kw):
        pass

    def pack_forget(self):
        pass


class _Var:
    def __init__(self, value=''):
        self.value = value

    def get(self):
        return self.value

    def set(self, v):
        self.value = v


class _Combo:
    def __init__(self):
        self.data = {}
        self._cur = 0

    def __setitem__(self, k, v):
        self.data[k] = v

    def current(self, v=None):
        if v is not None:
            self._cur = v
        return self._cur


class _Tree:
    def __init__(self):
        self.headings = {}
        self.columns = {}

    def heading(self, cid, **kw):
        self.headings[cid] = kw

    def column(self, cid, **kw):
        self.columns[cid] = kw


class _Frame:
    def pack(self, **kw):
        pass

    def pack_forget(self):
        pass


class _FakeText:
    def __init__(self, text=''):
        self.text = text
        self.state = 'normal'

    def config(self, **kw):
        if 'state' in kw:
            self.state = kw['state']

    def delete(self, *a):
        self.text = ''

    def insert(self, idx, s):
        self.text += s

    def see(self, *a):
        pass

    def get(self, *a):
        return self.text


def _make_geo_tab():
    tab = GeoTab.__new__(GeoTab)
    tab.app = SimpleNamespace(a=[], b=[], gps_data=[], processed_count=0)
    tab.extract_btn = _Btn()
    tab.process_btn = _Btn()
    tab._lbl_folder = _Btn()
    tab._btn_browse = _Btn()
    tab._lbl_threshold = _Btn()
    tab._lbl_default = _Btn()
    tab._chk_only_date = _Btn()
    tab._btn_show = _Btn()
    tab._btn_export = _Btn()
    tab._lbl_result = _Btn()
    tab._lbl_raw_write = _Btn()
    tab._raw_write_combo = _Combo()
    tab.raw_write_sidecar = _Var(True)
    tab.status_var = _Var()
    tab.result_text = _FakeText()
    tab._geo_process_active = False
    return tab


def _make_date_tab():
    tab = DateTab.__new__(DateTab)
    tab.app = SimpleNamespace(root=None)
    tab.status_var = _Var()
    tab.process_btn = _Btn()
    tab.scan_btn = _Btn()
    tab._lbl_folder = _Btn()
    tab._btn_browse = _Btn()
    tab._lbl_mode = _Btn()
    tab._rb_change_date = _Btn()
    tab._rb_rename = _Btn()
    tab._lbl_prefix = _Btn()
    tab._lbl_date_label = _Btn()
    tab._lbl_suffix = _Btn()
    tab._chk_skip_date = _Btn()
    tab.dry_run_check = _Btn()
    tab._chk_skip_existing = _Btn()
    tab._btn_clear = _Btn()
    tab._btn_export = _Btn()
    tab._preview_frame = _Btn()
    tab._log_frame = _Btn()
    tab.date_tree = _Tree()
    tab.rename_frame = _Frame()
    tab.operation_mode = _Var('change_date')
    tab.log_text = _FakeText()
    tab.files_to_process = []
    tab._main_task_running = False
    tab._processing = False
    return tab


def _register_pending(path, tmp_path, size=4):
    backup = tmp_path / 'bak.bin'
    backup.write_bytes(b'orig')
    exif_utils._register_pending_restore(
        str(path), str(backup), orig_size=size)
    assert exif_utils.has_pending_restore(str(path))


def _write_jpeg_with_gps(path, lat, lon, alt=None):
    Image.new('RGB', (8, 8), (150, 100, 50)).save(str(path), 'JPEG')
    gps = {
        piexif.GPSIFD.GPSLatitudeRef: b'N',
        piexif.GPSIFD.GPSLatitude: lat,
        piexif.GPSIFD.GPSLongitudeRef: b'E',
        piexif.GPSIFD.GPSLongitude: lon,
    }
    if alt is not None:
        gps[piexif.GPSIFD.GPSAltitude] = alt
    exif = {
        '0th': {},
        'Exif': {piexif.ExifIFD.DateTimeOriginal: b'2024:01:02 03:04:05'},
        'GPS': gps,
        '1st': {},
        'thumbnail': None,
    }
    piexif.insert(piexif.dump(exif), str(path))


# ---------------------------------------------------------------------------
# R29-1：extract_pil_gps 零分母 Rational 防护
# ---------------------------------------------------------------------------

def test_safe_pil_rational_and_dms_handling():
    assert exif_utils._safe_pil_rational(_RaisesZeroDiv()) is None
    assert exif_utils._safe_pil_rational(float('nan')) is None
    assert exif_utils._safe_pil_rational(float('inf')) is None
    assert exif_utils._safe_pil_rational(2) == 2.0
    assert exif_utils._pil_dms_to_degrees([31, 12, _RaisesZeroDiv()]) == pytest.approx(31.2)
    assert exif_utils._pil_dms_to_degrees([31, _RaisesZeroDiv(), 0]) == pytest.approx(31.0)
    assert exif_utils._pil_dms_to_degrees([_RaisesZeroDiv(), 12, 3]) is None
    assert exif_utils._pil_dms_to_degrees([31, 12]) is None
    assert exif_utils._pil_dms_to_degrees(None) is None
    assert exif_utils._pil_dms_to_degrees(123) is None
    assert exif_utils._pil_dms_to_degrees(['x', 1, 2]) is None


def test_extract_pil_gps_zero_denominator_seconds_recovers_coords(tmp_path, caplog):
    # 秒为 0/0 占位：度/分合法，修复前整份坐标被丢弃且 Pillow 11 会写 ERROR traceback
    p = tmp_path / 'zd.jpg'
    _write_jpeg_with_gps(p, ((31, 1), (12, 1), (0, 0)), ((121, 1), (28, 1), (0, 0)))
    with caplog.at_level(logging.ERROR, logger='igt'):
        lat, lon, alt = exif_utils.extract_pil_gps(str(p))
    assert lat == pytest.approx(31 + 12 / 60)
    assert lon == pytest.approx(121 + 28 / 60)
    assert alt is None
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_extract_pil_gps_zero_denominator_altitude_keeps_coords(tmp_path, caplog):
    p = tmp_path / 'zd_alt.jpg'
    _write_jpeg_with_gps(p, ((31, 1), (30, 1), (0, 1)),
                         ((121, 1), (28, 1), (0, 1)), alt=(123, 0))
    with caplog.at_level(logging.ERROR, logger='igt'):
        lat, lon, alt = exif_utils.extract_pil_gps(str(p))
    assert lat == pytest.approx(31.5)
    assert lon == pytest.approx(121 + 28 / 60)
    assert alt is None
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


def test_extract_pil_gps_valid_altitude_still_returned(tmp_path):
    p = tmp_path / 'alt_ok.jpg'
    _write_jpeg_with_gps(p, ((31, 1), (30, 1), (0, 1)),
                         ((121, 1), (28, 1), (0, 1)), alt=(100, 2))
    lat, lon, alt = exif_utils.extract_pil_gps(str(p))
    assert lat == pytest.approx(31.5)
    assert alt == pytest.approx(50.0)


# ---------------------------------------------------------------------------
# R29-2：地理页空扫描保留上次提取结果
# ---------------------------------------------------------------------------

def _make_extract_tab(a=None, b=None, gps=None):
    tab = GeoTab.__new__(GeoTab)
    tab.app = SimpleNamespace(
        lock=threading.Lock(),
        a=list(a or []), b=list(b or []), gps_data=list(gps or []),
        initial_a_count=len(a or []), initial_b_count=len(b or []),
        processed_count=len(a or []) + len(b or []),
    )
    tab.root_after = lambda fn: fn()
    tab.status_var = _Var()
    tab.progress_var = _Var()
    tab.result_text = _FakeText('正在提取图像信息...\n')
    tab._last_scan_folder = None
    tab.show_messagebox = lambda *a, **k: None
    return tab


def test_geo_extract_empty_dir_preserves_old_results(tmp_path):
    old_a = object()
    old_b = object()
    tab = _make_extract_tab(a=[old_a], b=[old_b], gps=['old-point'])
    empty = tmp_path / 'empty'
    empty.mkdir()

    tab.extract_image_info(str(empty))

    assert tab.app.a == [old_a]
    assert tab.app.b == [old_b]
    assert tab.app.gps_data == ['old-point']
    assert tab.app.initial_a_count == 1
    assert tab.app.initial_b_count == 1
    assert tab.app.processed_count == 2
    assert tab.progress_var.value == ''
    assert '已保留上次提取结果' in tab.status_var.value
    assert '已保留上次提取结果' in tab.result_text.text


def test_geo_extract_gpx_only_updates_gps_keeps_images(tmp_path):
    old_a = object()
    tab = _make_extract_tab(a=[old_a], b=[], gps=['old-point'])
    folder = tmp_path / 'gpx_only'
    folder.mkdir()
    (folder / 'track.gpx').write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<gpx version="1.1" creator="t" xmlns="http://www.topografix.com/GPX/1/1">'
        '<trk><trkseg><trkpt lat="31.2" lon="121.4">'
        '<time>2024-01-02T03:04:05Z</time></trkpt></trkseg></trk></gpx>',
        encoding='utf-8')

    tab.extract_image_info(str(folder))

    assert tab.app.a == [old_a]
    assert tab.app.b == []
    assert tab.app.initial_a_count == 1
    assert len(tab.app.gps_data) == 1
    assert isinstance(tab.app.gps_data[0], GpsPoint)
    assert tab.app.gps_data[0].source == 'GPX'
    assert 'GPX' in tab.status_var.value
    assert '已保留上次提取的图像结果' in tab.result_text.text


# ---------------------------------------------------------------------------
# R29-3：切换语言重建界面保留结果内容与已处理状态
# ---------------------------------------------------------------------------

def test_geo_rebuild_ui_preserves_result_text():
    tab = _make_geo_tab()
    tab.result_text.text = '===== 提取结果摘要 =====\n处理的图像总数: 3'
    tab._usage_text = '旧的说明文本'
    GeoTab.rebuild_ui(tab)
    assert tab.result_text.text == '===== 提取结果摘要 =====\n处理的图像总数: 3'


def test_geo_rebuild_ui_refreshes_usage_when_untouched():
    tab = _make_geo_tab()
    GeoTab.show_usage_instructions(tab)
    old_usage = tab._usage_text
    tab._usage_text = '旧的说明文本'
    tab.result_text.text = '旧的说明文本'
    GeoTab.rebuild_ui(tab)
    assert tab.result_text.text != '旧的说明文本'
    assert tab.result_text.text == old_usage


def test_date_rebuild_ui_preserves_log_and_processed_status():
    tab = _make_date_tab()
    fi = {
        'path': '/tmp/a.jpg', 'filename': 'a.jpg',
        'original_date': '2020-05-01 08:00:00',
        'new_date': '2020-05-01 08:00:00',
        'status': FileStatus.DATE_CHANGED,
    }
    tab.files_to_process = [fi]
    tab.result_text = _FakeText()  # 不应被使用
    tab.log_text.text = '处理日志: 已修改 a.jpg\n完成: 成功 1 个\n'
    tab._usage_text = '旧的说明文本'
    tab.status_var.value = '处理完成'
    tab.operation_mode.value = 'change_date'

    tab.rebuild_ui()

    assert fi['status'] == FileStatus.DATE_CHANGED
    assert tab.log_text.text == '处理日志: 已修改 a.jpg\n完成: 成功 1 个\n'
    assert tab.status_var.value == '处理完成'
    assert tab.process_btn.kwargs.get('text') == _('开始更改日期')
    # 未触发 _on_mode_change 的整表重判：否则 DATE_CHANGED 会被改写
    assert fi['status'] != FileStatus.NO_DATE_NEEDED


def test_date_rebuild_ui_refreshes_usage_when_untouched():
    tab = _make_date_tab()
    tab.file_info = None
    expected_tab = _make_date_tab()
    DateTab._show_usage_instructions(expected_tab, refresh_mode=False)
    expected = expected_tab.log_text.text
    tab.log_text.text = '旧的说明文本'
    tab._usage_text = '旧的说明文本'

    tab.rebuild_ui()

    assert tab.log_text.text == expected
    assert '旧的说明文本' not in tab.log_text.text


# ---------------------------------------------------------------------------
# R29-4：待延迟恢复文件的手动操作拦截
# ---------------------------------------------------------------------------

def test_date_rename_single_blocked_pending_restore(tmp_path, monkeypatch):
    f = tmp_path / 'photo.jpg'
    f.write_bytes(b'1234')
    _register_pending(f, tmp_path)
    tab = DateTab.__new__(DateTab)
    tab.app = SimpleNamespace(root=None)
    warns = []
    asked = []
    monkeypatch.setattr(dt_mod.messagebox, 'showwarning',
                        lambda *a, **k: warns.append(a))
    monkeypatch.setattr(dt_mod.messagebox, 'askstring',
                        lambda *a, **k: asked.append(a) or 'new.jpg')

    tab._rename_single_locked({'filename': 'photo.jpg', 'path': str(f)}, None)

    assert warns and '尚待自动恢复' in warns[0][1]
    assert not asked
    assert f.exists() and not (tmp_path / 'new.jpg').exists()


def test_date_delete_items_blocked_pending_restore(tmp_path, monkeypatch):
    f = tmp_path / 'photo.jpg'
    f.write_bytes(b'1234')
    _register_pending(f, tmp_path)
    tab = DateTab.__new__(DateTab)

    def _no_acquire():
        raise AssertionError('不应获取互斥锁')

    tab.app = SimpleNamespace(root=None, acquire_processing=_no_acquire)
    warns = []
    asked = []
    monkeypatch.setattr(dt_mod.messagebox, 'showwarning',
                        lambda *a, **k: warns.append(a))
    monkeypatch.setattr(dt_mod.messagebox, 'askyesno',
                        lambda *a, **k: asked.append(a) or True)

    tab._delete_items([], selected_paths=[str(f)])

    assert warns and '尚待自动恢复' in warns[0][1]
    assert not asked
    assert f.exists()


def test_coord_dialog_save_blocked_pending_restore(tmp_path, monkeypatch):
    f = tmp_path / 'photo.jpg'
    f.write_bytes(b'1234')
    _register_pending(f, tmp_path)
    dlg = EditCoordinatesDialog.__new__(EditCoordinatesDialog)
    released = []
    dlg.app = SimpleNamespace(acquire_processing=lambda: True,
                              release_processing=lambda: released.append(1))
    dlg.file_info = SimpleNamespace(path=str(f))
    dlg._processing_acquired = False
    dlg.window = None
    warns = []
    monkeypatch.setattr(dialogs_mod.messagebox, 'showwarning',
                        lambda *a, **k: warns.append(a))
    monkeypatch.setattr(dialogs_mod.messagebox, 'showerror',
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError('不应进入校验/写入流程')))

    dlg._save()

    assert warns and '尚待自动恢复' in warns[0][1]
    assert released == [1]


def test_coord_dialog_clear_gps_blocked_pending_restore(tmp_path, monkeypatch):
    f = tmp_path / 'photo.jpg'
    f.write_bytes(b'1234')
    _register_pending(f, tmp_path)
    dlg = EditCoordinatesDialog.__new__(EditCoordinatesDialog)
    dlg.file_info = SimpleNamespace(path=str(f), filename='photo.jpg')
    dlg.window = None
    warns = []
    asked = []
    monkeypatch.setattr(dialogs_mod.messagebox, 'showwarning',
                        lambda *a, **k: warns.append(a))
    monkeypatch.setattr(dialogs_mod.messagebox, 'askyesno',
                        lambda *a, **k: asked.append(a) or True)

    dlg._clear_gps()

    assert warns and '尚待自动恢复' in warns[0][1]
    assert not asked


def test_date_dialog_save_blocked_pending_restore(tmp_path, monkeypatch):
    f = tmp_path / 'photo.jpg'
    f.write_bytes(b'1234')
    _register_pending(f, tmp_path)
    dlg = EditShootingDateDialog.__new__(EditShootingDateDialog)
    released = []
    dlg.app = SimpleNamespace(acquire_processing=lambda: True,
                              release_processing=lambda: released.append(1))
    dlg.file_path = str(f)
    dlg.file_info = None
    dlg._processing_acquired = False
    dlg.window = None
    warns = []
    monkeypatch.setattr(dialogs_mod.messagebox, 'showwarning',
                        lambda *a, **k: warns.append(a))
    monkeypatch.setattr(dialogs_mod.messagebox, 'showerror',
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError('不应进入校验/写入流程')))

    dlg._save()

    assert warns and '尚待自动恢复' in warns[0][1]
    assert released == [1]


def test_new_locale_keys_present():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    keys = [
        '提取完成: 仅解析到 GPX 轨迹点（已保留上次图像结果）',
        '未找到支持的图像文件，已更新 GPX 轨迹点（共 ',
        ' 个），已保留上次提取的图像结果。',
        '提取完成: 未找到支持的图像或 GPX 文件（已保留上次提取结果）',
        '未找到支持的图像或 GPX 文件，已保留上次提取结果。',
        '该文件上次写入失败，原文件尚待自动恢复，请等待恢复完成后再操作',
        '该文件上次写入失败，原文件尚待自动恢复，已跳过',
        '部分文件上次写入失败、原文件尚待自动恢复，已跳过',
        '原文件尚待自动恢复，已跳过',
        '选中的文件中有 ',
        ' 个上次写入失败、原文件尚待自动恢复，已跳过',
    ]
    all_keys = None
    for lang in ('zh', 'en', 'fr', 'ru', 'es', 'ar'):
        with open(os.path.join(root, 'locales', lang + '.json'), encoding='utf-8') as fh:
            data = json.load(fh)
        for k in keys:
            assert data.get(k), (lang, k)
        if all_keys is None:
            all_keys = set(data)
        assert set(data) == all_keys
