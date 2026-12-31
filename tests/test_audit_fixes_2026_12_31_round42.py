"""第四十二轮修复回归测试（2026-12-31）

覆盖：
- R42-1：「跳过已有拍摄日期的文件」仅在「更改拍摄日期」模式生效，
  重命名模式下必须隐藏该复选框，避免出现可见可点却对流程无影响的控件；
  切回更改日期模式或 rebuild_ui 后应恢复显示

说明：_apply_mode_ui 同时会刷新 Treeview 表头/列宽与按钮文案，测试用
轻量桩对象记录 pack/pack_forget 调用序列。
"""

from types import SimpleNamespace

import ui.date_tab as dt_mod


class _Var:
    def __init__(self, value=None):
        self.value = value

    def get(self):
        return self.value

    def set(self, v):
        self.value = v


class _Widget:
    """记录 pack/pack_forget 调用与 config 参数。"""

    def __init__(self):
        self.kwargs = {}
        self.packed = None
        self.calls = []

    def config(self, **kw):
        self.kwargs.update(kw)

    def pack(self, **kw):
        self.packed = True
        self.calls.append(('pack', kw))

    def pack_forget(self):
        self.packed = False
        self.calls.append(('pack_forget', None))


class _Tree:
    def __init__(self):
        self.headings = {}
        self.columns = {}

    def heading(self, cid, **kw):
        self.headings[cid] = kw

    def column(self, cid, **kw):
        self.columns[cid] = kw


def _make_tab(mode):
    tab = dt_mod.DateTab.__new__(dt_mod.DateTab)
    tab.app = SimpleNamespace(root=None)
    tab.status_var = _Var()
    tab.process_btn = _Widget()
    tab.scan_btn = _Widget()
    tab._lbl_folder = _Widget()
    tab._btn_browse = _Widget()
    tab._lbl_mode = _Widget()
    tab._rb_change_date = _Widget()
    tab._rb_rename = _Widget()
    tab._lbl_prefix = _Widget()
    tab._lbl_date_label = _Widget()
    tab._lbl_suffix = _Widget()
    tab._chk_skip_date = _Widget()
    tab.dry_run_check = _Widget()
    tab._chk_skip_existing = _Widget()
    tab._btn_clear = _Widget()
    tab._btn_export = _Widget()
    tab._preview_frame = _Widget()
    tab._log_frame = _Widget()
    tab.date_tree = _Tree()
    tab.rename_frame = _Widget()
    tab.operation_mode = _Var(mode)
    tab.files_to_process = []
    tab._main_task_running = False
    tab._processing = False
    tab.date_sort_column = None
    tab.date_sort_reverse = False
    return tab


def test_r42_1_change_date_mode_shows_skip_existing_and_hides_rename_frame():
    tab = _make_tab('change_date')

    tab._apply_mode_ui()

    assert tab._chk_skip_existing.packed is True
    assert tab.rename_frame.packed is False


def test_r42_1_rename_mode_hides_skip_existing_and_shows_rename_frame():
    tab = _make_tab('rename_file')

    tab._apply_mode_ui()

    assert tab._chk_skip_existing.packed is False
    assert tab.rename_frame.packed is True
    # 重命名模式下用来控制跳过的是「文件名有日期跳过」
    assert tab._chk_skip_date.packed is None


def test_r42_1_switching_modes_toggles_skip_existing_visibility():
    tab = _make_tab('change_date')

    tab._apply_mode_ui()
    assert tab._chk_skip_existing.packed is True

    tab.operation_mode.set('rename_file')
    tab._apply_mode_ui()
    assert tab._chk_skip_existing.packed is False

    tab.operation_mode.set('change_date')
    tab._apply_mode_ui()
    assert tab._chk_skip_existing.packed is True
    # 重新 pack 时仍带 side=LEFT（opts2_frame 内横向排列）
    assert tab._chk_skip_existing.calls[-1] == (
        'pack', {'side': dt_mod.tk.LEFT})


def test_r42_1_rename_mode_skip_existing_ignored_by_refilter(monkeypatch):
    """重命名模式重新筛选不读取 skip_existing（隐藏后其值不应影响状态）"""
    from datetime import datetime
    import models.media_file as mf

    tab = _make_tab('rename_file')
    tab.skip_existing = _Var(True)
    tab.skip_files_with_date = _Var(False)
    tab._update_preview = lambda: None
    monkeypatch.setattr(dt_mod, 'parse_datetime_from_filename',
                        lambda p: datetime(2024, 1, 2, 3, 4, 5))
    tab.files_to_process = [{
        'path': '/tmp/IMG_20240102_030405.jpg',
        'original_date': '2020-01-01 00:00:00',
        'new_date': '2024-01-02 03:04:05',
    }]

    tab._refilter_files_for_mode()

    # 已有拍摄日期且未勾选「文件名有日期跳过」→ 仍进入待重命名
    assert (tab.files_to_process[0]['status']
            == mf.FileStatus.PENDING_RENAME)
