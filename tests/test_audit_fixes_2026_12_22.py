"""2026-12-22 全面审核问题修复的回归测试（无需创建 Tk 窗口）

覆盖：
  P1-1  date_processor.process_file 调用 exif_utils 前统一转 str
  P1-2  日期页扫描调用 extract_media_datetime_exiftool 传 str（含音频/webp）
  P2-1  扫描单文件异常生成 FAILED 占位记录并在状态/日志提示
  P3-1  结果窗口 refresh 重建空态 GPX 页并同步计数标签
  P3-2  位置搜索同时匹配显示格式与紧凑格式
  P3-3  结果窗口 messagebox / filedialog 均传 parent
  P3-6  BatchDateEditDialog._apply 异常分支释放全局互斥锁
  P3-7  _parse_coordinates 支持整数坐标与带标签高度
  第二轮：坐标整数兜底收紧（负例不误判）/ 扫描失败占位记录 scan_error 生命周期
"""
import json
import os
from datetime import datetime

import pytest


# ---------------------------------------------------------------------------
# P1-1 / P1-2: Path 入参根因
# ---------------------------------------------------------------------------

class TestDateProcessorPathInputs:
    """process_file 调用 exif_utils 的路径参数必须是 str（Path 会触发 TypeError）"""

    @pytest.mark.parametrize('name, target_attr', [
        ('2020-01-02_03-04-05.nef', 'update_raw_date'),
        ('2020-01-02_03-04-05.cr3', 'update_raw_date'),
        ('2020-01-02_03-04-05.webp', 'update_image_date'),
        ('2020-01-02_03-04-05.mp4', 'update_video_date'),
        ('2020-01-02_03-04-05.mp3', 'update_audio_date'),
        ('2020-01-02_03-04-05.jpg', 'update_image_date'),
    ])
    def test_process_file_passes_str_path(self, tmp_path, monkeypatch,
                                          name, target_attr):
        import services.date_processor as dp
        p = tmp_path / name
        p.write_bytes(b'x')
        update_seen = []
        exiftool_seen = []

        def fake_update(path, dt):
            update_seen.append((path, type(path)))

        def fake_extract_datetime(path):
            exiftool_seen.append((path, type(path)))
            return None

        monkeypatch.setattr(dp, 'get_existing_datetime', lambda *a, **k: None)
        monkeypatch.setattr(dp, 'extract_media_datetime_exiftool',
                            fake_extract_datetime)
        # 所有 update_* 都替换为记录桩，避免触碰真实写盘
        for attr in ('update_raw_date', 'update_video_date',
                     'update_audio_date', 'update_image_date'):
            monkeypatch.setattr(dp, attr, fake_update)

        renamer = dp.MediaDateRenamer(dry_run=False)
        ok, msg, skipped = renamer.process_file(str(p), skip_existing=True)
        assert ok and not skipped, msg
        assert len(update_seen) == 1
        assert update_seen[0][0] == str(p)
        assert update_seen[0][1] is str
        # 非 PIE 扩展名会先经 ExifTool 读取已有日期：也必须传 str
        if p.suffix != '.jpg':
            assert exiftool_seen == [(str(p), str)]

    def test_update_file_and_clear_helpers_accept_path(self, tmp_path, monkeypatch):
        import services.date_processor as dp
        seen = []
        monkeypatch.setattr(dp, 'update_image_date',
                            lambda path, dt: seen.append(('set', path, type(path))))
        monkeypatch.setattr(dp, 'blank_exif_dates',
                            lambda path: seen.append(('clear', path, type(path))))
        p = tmp_path / 'a.jpg'
        dp.update_file_shooting_date(p, datetime(2020, 1, 2, 3, 4, 5), '.jpg')
        dp.clear_file_shooting_date(p, '.jpg')
        assert seen == [('set', str(p), str), ('clear', str(p), str)]


# ---------------------------------------------------------------------------
# P1-2 / P2-1: 日期页扫描
# ---------------------------------------------------------------------------

class _StubVar:
    def __init__(self):
        self.value = None
        self.history = []

    def set(self, value):
        self.value = value
        self.history.append(value)


class _StubApp:
    def __init__(self):
        self.released = 0

    def post_to_ui(self, callback):
        callback()

    def release_processing(self):
        self.released += 1


def _run_date_scan(tmp_path, monkeypatch, files, extract_fn,
                   mode='change_date'):
    import ui.date_tab as dt

    for name in files:
        (tmp_path / name).write_bytes(b'x')

    monkeypatch.setattr(dt, 'log_exc', lambda *a, **k: '')
    monkeypatch.setattr(dt, 'get_existing_datetime', lambda *a, **k: None)
    monkeypatch.setattr(dt, 'get_file_creation_datetime', lambda *a, **k: None)
    monkeypatch.setattr(dt, 'parse_datetime_from_filename',
                        lambda name: datetime(2020, 1, 2, 3, 4, 5))
    monkeypatch.setattr(dt, 'extract_media_datetime_exiftool', extract_fn)

    self_obj = dt.DateTab.__new__(dt.DateTab)
    self_obj.app = _StubApp()
    self_obj.status_var = _StubVar()
    self_obj.progress_var = _StubVar()
    logs = []
    self_obj._update_preview = lambda: None
    self_obj._append_log = lambda s: logs.append(s)
    self_obj._set_ui_processing_state = lambda disabled: None
    dt.DateTab._scan_thread(self_obj, str(tmp_path), mode, False, True)
    return self_obj, logs


class TestDateScanThread:
    """P1-2 回归：音频/webp 等非 PIE 格式扫描不因 Path 入参被丢弃"""

    def test_scan_passes_str_to_extract_and_keeps_all_files(self, tmp_path, monkeypatch):
        from models.media_file import FileStatus
        seen = []

        def fake_extract(path):
            seen.append((path, type(path)))
            return None

        names = ['2020-01-02_03-04-05.mp3',
                 '2020-01-02_03-04-05.webp',
                 '2020-01-02_03-04-05.jpg']
        self_obj, _logs = _run_date_scan(tmp_path, monkeypatch, names, fake_extract)

        result_names = sorted(fi['filename'] for fi in self_obj.files_to_process)
        assert result_names == sorted(names)
        # 音频与 webp 经 ExifTool 读取，参数必须是 str
        assert len(seen) == 2
        assert all(isinstance(p, str) for p, _t in seen)
        assert sorted(os.path.basename(p) for p, _t in seen) == [
            '2020-01-02_03-04-05.mp3', '2020-01-02_03-04-05.webp']
        assert all(fi['status'] == FileStatus.PENDING_DATE_CHANGE
                   for fi in self_obj.files_to_process)
        assert self_obj.app.released == 1

    def test_scan_failure_creates_failed_placeholder(self, tmp_path, monkeypatch):
        """P2-1 回归：单文件提取异常不应静默丢文件，产出 FAILED 占位并提示"""
        from models.media_file import FileStatus, status_text

        def fake_extract(path):
            if str(path).endswith('.mp3'):
                raise RuntimeError('boom')
            return None

        names = ['2020-01-02_03-04-05.mp3',
                 '2020-01-02_03-04-05.jpg']
        self_obj, logs = _run_date_scan(tmp_path, monkeypatch, names, fake_extract)

        assert len(self_obj.files_to_process) == 2
        failed = [fi for fi in self_obj.files_to_process
                  if fi['status'] == FileStatus.FAILED]
        assert len(failed) == 1
        assert failed[0]['filename'] == '2020-01-02_03-04-05.mp3'
        assert failed[0]['path'] == str(tmp_path / '2020-01-02_03-04-05.mp3')
        assert failed[0]['status_detail'] and str(tmp_path) not in failed[0]['status_detail']
        assert '失败' in status_text(failed[0]['status'], failed[0]['status_detail'])
        # 状态栏与日志均提示读取失败数量
        assert '1' in (self_obj.status_var.value or '')
        assert '读取失败' in (self_obj.status_var.value or '')
        assert any('读取失败' in s for s in logs)


# ---------------------------------------------------------------------------
# P3-2 / P3-1 / P3-3: 结果窗口
# ---------------------------------------------------------------------------

class TestLocationSearchText:
    def test_matches_display_and_compact_formats(self):
        from ui.results_window import _location_search_text
        text = _location_search_text(39.90882, 116.39747)
        assert '(39.90882, 116.39747)' in text
        assert '39.90882, 116.39747' in text
        assert '39.90882,116.39747' in text
        # 用户按表格显示格式复制文本搜索时应命中
        assert '39.90882, 116.39747' in text


class TestResultsWindowRefreshGpx:
    """P3-1: 空态 GPX 页后续有数据时重建，并同步「共 N 个轨迹点」标签"""

    class FakeApp:
        def __init__(self, gps):
            import threading
            self.lock = threading.Lock()
            self.a = []
            self.b = []
            self.gps_data = gps
            self.initial_a_count = 0
            self.initial_b_count = 0
            self.updated_count = 0

    class FakeTree:
        def __init__(self):
            self.rows = []
            self._gpx_state = {'data': [], 'indices': []}

        def get_children(self):
            return []

        def delete(self, item):
            pass

        def insert(self, *args, **kwargs):
            self.rows.append(kwargs.get('values'))

        def sync_search(self, data_snapshot=None):
            pass

    class FakeNotebook:
        def __init__(self):
            self.tab_texts = {0: '', 1: '', 2: '', 3: ''}

        def tabs(self):
            return ('w', 'b', 'g', 's')

        def tab(self, idx, text=None):
            if text is not None:
                self.tab_texts[idx] = text
            return self.tab_texts.get(idx)

    class FakeLabel:
        def __init__(self):
            self.text = ''

        def config(self, **kwargs):
            self.text = kwargs.get('text', self.text)

    def _make_window(self, gps):
        from ui.results_window import ResultsWindow
        obj = ResultsWindow.__new__(ResultsWindow)
        obj.app = self.FakeApp(gps)
        obj.notebook = self.FakeNotebook()
        obj._tab_indices = {'with_location': 0, 'without_location': 1,
                            'gpx': 2, 'stats': 3}
        obj._tab_trees = {
            'with_location': self.FakeTree(),
            'without_location': self.FakeTree(),
            'stats': None,
        }
        obj._tab_frames = {}
        obj._gpx_count_label = None
        return obj

    def test_rebuilds_empty_gpx_tab(self):
        from models.gps_data import GpsPoint
        from ui.results_window import ResultsWindow
        gps = [GpsPoint(datetime(2024, 1, 1, 0, 0), 39.9, 116.4),
               GpsPoint(datetime(2024, 1, 1, 0, 1), 39.91, 116.41)]
        obj = self._make_window(gps)
        rebuilt = []

        def fake_rebuild():
            rebuilt.append(True)
            obj._tab_trees['gpx'] = self.FakeTree()
            obj._gpx_count_label = self.FakeLabel()

        obj._rebuild_gpx_tab = fake_rebuild
        ResultsWindow.refresh(obj)

        assert rebuilt == [True]
        gpx_tree = obj._tab_trees['gpx']
        assert len(gpx_tree.rows) == 2
        assert '2' in obj._gpx_count_label.text
        assert '2' in obj.notebook.tab_texts[2]

    def test_updates_count_label_when_tree_exists(self):
        from models.gps_data import GpsPoint
        from ui.results_window import ResultsWindow
        gps = [GpsPoint(datetime(2024, 1, 1, 0, 0), 39.9, 116.4)]
        obj = self._make_window(gps)
        obj._tab_trees['gpx'] = self.FakeTree()
        obj._gpx_count_label = self.FakeLabel()

        def should_not_rebuild():
            raise AssertionError('已有 GPX 树时不应重建标签页')

        obj._rebuild_gpx_tab = should_not_rebuild
        ResultsWindow.refresh(obj)

        assert len(obj._tab_trees['gpx'].rows) == 1
        assert '1' in obj._gpx_count_label.text


class TestResultsWindowDialogParents:
    """P3-3: 结果窗口所有消息框/文件对话框调用必须传 parent=self.window"""

    def test_all_dialog_calls_have_parent(self):
        import ast
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(root, 'ui', 'results_window.py')
        with open(path, encoding='utf-8') as f:
            tree = ast.parse(f.read())
        missing = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not isinstance(func, ast.Attribute):
                continue
            if not isinstance(func.value, ast.Name):
                continue
            if func.value.id == 'messagebox' or (
                    func.value.id == 'filedialog'
                    and func.attr.startswith('ask')):
                if func.attr in ('showinfo', 'showwarning', 'showerror',
                                 'askyesno', 'asksaveasfilename',
                                 'askopenfilename', 'askdirectory'):
                    if not any(k.arg == 'parent' for k in node.keywords):
                        missing.append((node.lineno, func.attr))
        assert missing == []


# ---------------------------------------------------------------------------
# P3-6: BatchDateEditDialog 异常分支释放全局锁
# ---------------------------------------------------------------------------

class TestBatchDateEditLockRelease:
    def test_apply_releases_lock_when_destroy_raises(self, monkeypatch):
        import ui.dialogs as dialogs

        released = []

        class FakeApp:
            def acquire_processing(self):
                return True

            def release_processing(self):
                released.append('released')

        class FakeEntry:
            def __init__(self, value):
                self._value = value

            def get(self):
                return self._value

        class BrokenWindow:
            def destroy(self):
                raise RuntimeError('destroy failed')

        obj = dialogs.BatchDateEditDialog.__new__(dialogs.BatchDateEditDialog)
        obj.app = FakeApp()
        obj.date_entry = FakeEntry('2024-01-02')
        obj.time_entry = FakeEntry('03:04:05')
        obj.window = BrokenWindow()
        obj.refresh_callback = None
        obj._processing_acquired = False

        monkeypatch.setattr(dialogs, 'log_exc', lambda *a, **k: '')
        monkeypatch.setattr(dialogs.messagebox, 'showerror',
                            lambda *a, **k: None)

        dialogs.BatchDateEditDialog._apply(obj)

        assert released == ['released']
        assert obj._processing_acquired is False


# ---------------------------------------------------------------------------
# P3-7: 坐标解析补强
# ---------------------------------------------------------------------------

class TestParseCoordinatesEnhancements:
    def test_integer_coordinates(self):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates('39, 116') == ('39', '116', None)
        assert _parse_coordinates('(-33, -151)') == ('-33', '-151', None)

    def test_display_format_parentheses(self):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates('(39.90882, 116.39747)') == (
            '39.90882', '116.39747', None)

    def test_labeled_altitude_kept(self):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates(
            '纬度: 39.90882\n经度: 116.39747\n高度: 50') == (
            '39.90882', '116.39747', '50')
        assert _parse_coordinates(
            '纬度: 39\n经度: 116\n高度: 50') == ('39', '116', '50')
        assert _parse_coordinates(
            'lat: 39.9\nlon: 116.4\naltitude: 50m') == (
            '39.9', '116.4', '50')

    def test_many_unlabelled_integers_not_misparsed(self):
        from ui.dialogs import _parse_coordinates
        # 全文超过两个整数时不猜坐标（避免把门牌号/年份当坐标）
        assert _parse_coordinates('房间 2024 号 39 116') is None

    def test_no_altitude_label_keeps_none(self):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates('39.90882, 116.39747') == (
            '39.90882', '116.39747', None)


# ---------------------------------------------------------------------------
# 第二轮审核修复：坐标整数兜底收紧 / 扫描失败占位记录生命周期
# ---------------------------------------------------------------------------

class TestParseCoordinatesTightened:
    """P2-1 复修：无关整数文本不得被整数兜底误判为坐标"""

    @pytest.mark.parametrize('text', [
        '共 39 人 116 元',
        '距离 39 公里 116 米',
        '订单 39 数量 116',
        '房间 2024 号 39 116',
    ])
    def test_unrelated_integers_not_misparsed(self, text):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates(text) is None

    @pytest.mark.parametrize('text, expected', [
        ('39, 116', ('39', '116', None)),
        ('(-33, -151)', ('-33', '-151', None)),
        ('39 116', ('39', '116', None)),
        ('纬度: 39\n经度: 116', ('39', '116', None)),
        ('经度：116 纬度：39', ('39', '116', None)),
        ('lat: 39, lon: 116', ('39', '116', None)),
        ('纬度: 39\n经度: 116\n高度: 50', ('39', '116', '50')),
    ])
    def test_explicit_pairs_still_parse(self, text, expected):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates(text) == expected


class _ModeVar:
    def __init__(self, value):
        self.value = value

    def get(self):
        return self.value


class TestScanErrorPlaceholderLifecycle:
    """P3-1 复修：扫描失败占位记录保持 FAILED，不因模式切换/处理被降级"""

    def _prepare(self, tmp_path, monkeypatch):
        import ui.date_tab as dt
        from models.media_file import FileStatus

        def fake_extract(path):
            if str(path).endswith('.mp3'):
                raise RuntimeError('boom')
            return None

        names = ['2020-01-02_03-04-05.mp3', '2020-01-02_03-04-05.jpg']
        tab, _logs = _run_date_scan(tmp_path, monkeypatch, names, fake_extract)
        tab.operation_mode = _ModeVar('change_date')
        tab.skip_existing = _ModeVar(False)
        tab.skip_files_with_date = _ModeVar(False)
        tab._update_preview = lambda: None
        tab._cached_original_dt = lambda fi: None
        failed = [fi for fi in tab.files_to_process
                  if fi['status'] == FileStatus.FAILED]
        assert len(failed) == 1
        assert failed[0].get('scan_error') is True
        return dt, tab, FileStatus, failed[0]

    def test_refilter_keeps_failed_after_mode_switch(self, tmp_path, monkeypatch):
        dt, tab, FileStatus, failed = self._prepare(tmp_path, monkeypatch)
        for mode in ('rename_file', 'change_date'):
            tab.operation_mode = _ModeVar(mode)
            dt.DateTab._refilter_files_for_mode(tab)
            assert failed['status'] == FileStatus.FAILED
            assert failed['status_detail'] and str(tmp_path) not in failed['status_detail']
            assert failed.get('scan_error') is True

    def test_excluded_from_eligible_and_kept_failed_on_process(self, tmp_path, monkeypatch):
        dt, tab, FileStatus, failed = self._prepare(tmp_path, monkeypatch)
        files_copy, to_process = dt.DateTab._get_eligible_files(tab, 'rename_file', False)
        assert len(files_copy) == 2
        assert failed not in to_process
        # 直接调用也保持 FAILED（尤其重命名分支不能降级为"无拍摄日期"）
        upd = dt.DateTab._process_single_file_rename(tab, failed, False, '', '')
        assert upd['status'] == FileStatus.FAILED
        upd = dt.DateTab._process_single_file_change_date(tab, failed, False, False)
        assert upd['status'] == FileStatus.FAILED
        # 占位记录上原有的失败原因不被覆盖
        assert failed['status_detail'] and str(tmp_path) not in failed['status_detail']
        for mode in ('change_date', 'rename_file'):
            outcome, updates = dt.DateTab._process_single_file(
                tab, failed, mode, False, False, '', '')
            assert outcome == 'failed'
            assert updates['status'] == FileStatus.FAILED
            failed.update(updates)
            assert failed['status'] == FileStatus.FAILED
            assert failed['status_detail'] and str(tmp_path) not in failed['status_detail']

    def test_no_eligible_files_counts_placeholder_as_failed(self, tmp_path, monkeypatch):
        import ui.date_tab as dt

        def fake_extract(path):
            raise RuntimeError('cannot read')

        tab, _logs = _run_date_scan(
            tmp_path, monkeypatch, ['2020-01-02_03-04-05.mp3'], fake_extract)
        tab.app.root = None
        logs = []
        tab._append_log = lambda s: logs.append(s)
        captured = []

        class FakeDialog:
            def __init__(self, root, success, skipped, failed):
                captured.append((success, skipped, failed))

        monkeypatch.setattr(dt, 'CompletionDialog', FakeDialog)
        dt.DateTab._handle_no_files_to_process(tab, len(tab.files_to_process))
        assert captured == [(0, 0, 1)]
        assert any('失败: 1' in s for s in logs)


# ---------------------------------------------------------------------------
# 第三轮审核修复：扫描错误状态栏 i18n 分隔符 / 占位记录重命名模式显示
# ---------------------------------------------------------------------------

class TestRound3ScanErrorDisplay:
    class _Var:
        def __init__(self, value):
            self.value = value

        def get(self):
            return self.value

    class _Tree:
        def __init__(self):
            self.rows = {}

        def get_children(self):
            return tuple(self.rows)

        def delete(self, *ids):
            self.rows.clear()

        def insert(self, *a, **k):
            iid = 'i%d' % len(self.rows)
            self.rows[iid] = list(k.get('values'))
            return iid

        def exists(self, iid):
            return iid in self.rows

        def item(self, iid, values=None):
            if values is not None:
                self.rows[iid] = list(values)
            return self.rows[iid]

    def test_scan_error_status_separator_follows_language(self, tmp_path, monkeypatch):
        import ui.date_tab as dt

        trans = {
            '扫描完成，找到 ': 'Scan complete, found ',
            ' 个文件': ' file(s)',
            ' 个文件读取失败，详见日志': ' file(s) failed to read, see log for details',
        }

        def fake_extract(path):
            raise RuntimeError('boom')

        def run(lang):
            sub = tmp_path / lang
            sub.mkdir(parents=True, exist_ok=True)
            monkeypatch.setattr(dt, 'get_language', lambda: lang)
            monkeypatch.setattr(dt, '_', lambda s: trans.get(s, s) if lang != 'zh' else s)
            tab, _logs = _run_date_scan(sub, monkeypatch, ['a.mp3'], fake_extract)
            return tab.status_var.value or ''

        en = run('en')
        assert en == ('Scan complete, found 1 file(s), 1 file(s) failed to read, '
                      'see log for details')
        assert '，' not in en
        zh = run('zh')
        assert '，1' in zh

    def _make_tab(self):
        import ui.date_tab as dt
        from models.media_file import FileStatus
        tab = dt.DateTab.__new__(dt.DateTab)
        tab.date_tree = self._Tree()
        tab.operation_mode = self._Var('rename_file')
        tab._name_exists_cache = {}
        tab._cached_original_dt = lambda fi: None
        tab._gen_new_name = lambda *a, **k: None
        fi = {
            'path': '/tmp/broken.mp3', 'filename': 'broken.mp3',
            'original_date': None, 'new_date': None,
            'status': FileStatus.FAILED, 'status_detail': 'boom',
            'scan_error': True,
        }
        tab.files_to_process = [fi]
        return dt, tab, fi

    def test_rename_preview_shows_placeholder_not_no_date(self):
        dt, tab, _fi = self._make_tab()
        dt.DateTab._update_preview(tab)
        row = next(iter(tab.date_tree.rows.values()))
        assert row[4] == '—'
        assert row[4] != '无拍摄日期'
        assert row[5].startswith('失败')

    def test_refresh_new_filenames_keeps_placeholder(self):
        dt, tab, fi = self._make_tab()
        dt.DateTab._update_preview(tab)
        fi['_tree_id'] = next(iter(tab.date_tree.rows))
        dt.DateTab._refresh_new_filenames(tab)
        row = tab.date_tree.rows[fi['_tree_id']]
        assert row[4] == '—'
        assert row[4] != '无拍摄日期'

    def test_change_date_preview_shows_placeholder_not_parse_failed(self):
        dt, tab, _fi = self._make_tab()
        tab.operation_mode = self._Var('change_date')
        dt.DateTab._update_preview(tab)
        row = next(iter(tab.date_tree.rows.values()))
        # 第 4 列为「文件名日期」（更改日期模式）：扫描失败显示占位符而非「无法解析」
        assert row[3] == '—'
        assert row[3] != '无法解析'
        assert row[5].startswith('失败')


class TestRound4PunctuationLocale:
    """第四轮审核修复：非中文界面日志/状态文案不再混入中文全角标点"""

    def test_punct_helper_selects_by_language(self, monkeypatch):
        import ui.date_tab as dt
        monkeypatch.setattr(dt, 'get_language', lambda: 'zh')
        assert dt._punct('！', '!') == '！'
        assert dt._punct('：', ': ') == '：'
        monkeypatch.setattr(dt, 'get_language', lambda: 'en')
        assert dt._punct('！', '!') == '!'
        assert dt._punct('：', ': ') == ': '

    def test_completion_log_uses_halfwidth_in_english(self, tmp_path, monkeypatch):
        import ui.date_tab as dt
        trans = {'处理完成': 'Complete', '成功: ': 'Success: ',
                 '跳过: ': 'Skip: ', '失败: ': 'Failed: '}
        monkeypatch.setattr(dt, 'get_language', lambda: 'en')
        monkeypatch.setattr(dt, '_', lambda s: trans.get(s, s))

        def fake_extract(path):
            raise RuntimeError('boom')

        tab, _logs = _run_date_scan(tmp_path, monkeypatch, ['a.mp3'], fake_extract)
        tab.app.root = None
        logs = []
        tab._append_log = lambda s: logs.append(s)

        class FakeDialog:
            def __init__(self, *a):
                pass

        monkeypatch.setattr(dt, 'CompletionDialog', FakeDialog)
        dt.DateTab._handle_no_files_to_process(tab, 1)
        assert logs and logs[0].startswith('\nComplete!\n')
        assert '！' not in logs[0]

    def test_date_tab_has_no_untranslated_cjk_punctuation(self):
        import ast
        import re
        path = os.path.join(os.path.dirname(__file__), '..', 'ui', 'date_tab.py')
        src = open(path, encoding='utf-8').read()
        tree = ast.parse(src)
        docstrings = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                                 ast.AsyncFunctionDef)):
                if node.body and isinstance(node.body[0], ast.Expr) and \
                        isinstance(node.body[0].value, ast.Constant):
                    docstrings.add(id(node.body[0].value))
        allowed = set(docstrings)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                    and node.func.id in ('_', '_punct'):
                for a in node.args:
                    allowed.add(id(a))
        punct = re.compile(r'[\u3000-\u303f\uff00-\uffef]')
        offenders = [(n.lineno, n.value) for n in ast.walk(tree)
                     if isinstance(n, ast.Constant) and isinstance(n.value, str)
                     and id(n) not in allowed and punct.search(n.value)]
        assert offenders == []


# ---------------------------------------------------------------------------
# 第六轮审核修复：相等经纬度坐标解析 / 语言包换行 / 保存对话框 parent
# ---------------------------------------------------------------------------

class TestParseCoordinatesEqualValues:
    """相同数值出现在两个位置时（赤道/本初子午线/测试坐标）应正常解析"""

    def test_equal_decimal_coordinates(self):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates('30.5, 30.5') == ('30.5', '30.5', None)
        assert _parse_coordinates('(30.5, 30.5)') == ('30.5', '30.5', None)
        assert _parse_coordinates('0.0, 0.0') == ('0.0', '0.0', None)
        assert _parse_coordinates('30.6 30.6') == ('30.6', '30.6', None)

    def test_equal_integer_coordinates(self):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates('30, 30') == ('30', '30', None)
        assert _parse_coordinates('纬度: 30 经度: 30') == ('30', '30', None)

    def test_equal_coordinates_with_labeled_altitude(self):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates(
            '30.5, 30.5\n高度: 50') == ('30.5', '30.5', '50')

    def test_single_number_still_rejected(self):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates('30.5') is None
        assert _parse_coordinates('纬度: 30.5') is None


class TestRound6LocaleNewlines:
    """第六轮审核修复：语言包值中的换行必须是真实换行，不能是字面反斜杠 n"""

    LOCALES = ('zh', 'en', 'fr', 'ru', 'es', 'ar')

    @staticmethod
    def _load(name):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(root, 'locales', name + '.json')
        with open(path, encoding='utf-8') as f:
            return json.load(f)

    def test_no_literal_backslash_in_values(self):
        import re
        pat = re.compile(r'\\+n')
        for name in self.LOCALES:
            data = self._load(name)
            bad = {k: v for k, v in data.items()
                   if isinstance(v, str) and pat.search(v)}
            assert bad == {}, f'{name}.json 存在字面 \\n: {bad!r}'

    def test_newline_count_matches_key(self):
        for name in self.LOCALES:
            data = self._load(name)
            bad = {k: v for k, v in data.items()
                   if isinstance(v, str) and k.count('\n') != v.count('\n')}
            assert bad == {}, f'{name}.json 换行数不一致: {bad!r}'

    def test_i18n_returns_real_newlines(self, monkeypatch):
        import utils.i18n as i18n
        prev = i18n._CURRENT_LANG
        try:
            for name in self.LOCALES:
                i18n.load_lang(name)
                assert i18n._('   大小: 未知\n').endswith('\n')
                assert i18n._('扫描失败\n').endswith('\n')
                val = i18n._(')。\n\n')
                assert val.count('\n') == 2 and '\\n' not in val
                val = i18n._('列表已清空\n')
                assert val.endswith('\n') and '\\n' not in val
                val = i18n._('小时前复制），\n')
                assert val.endswith('\n') and '\\n' not in val
        finally:
            # 恢复全局语言状态，避免污染后续依赖默认（zh）语言的测试
            i18n.load_lang(prev)


class TestRound6DialogParents:
    """第六轮审核修复：其它 UI 模块的文件保存对话框也必须传 parent"""

    def test_asksaveasfilename_calls_have_parent(self):
        import ast
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        missing = []
        for rel in ('ui/geo_tab.py', 'ui/date_tab.py', 'ui/dialogs.py',
                    'ui/results_window.py', 'ui/main_window.py'):
            with open(os.path.join(root, rel), encoding='utf-8') as f:
                tree = ast.parse(f.read())
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                if isinstance(func, ast.Attribute) and \
                        isinstance(func.value, ast.Name) and \
                        func.value.id == 'filedialog' and \
                        func.attr.startswith('ask'):
                    if not any(k.arg == 'parent' for k in node.keywords):
                        missing.append((rel, node.lineno, func.attr))
        assert missing == []


# ---------------------------------------------------------------------------
# 第七轮审核修复：Google 地图缩放级别误当高度 / 纯整数空格三元组 / GPX 导出文件名
# ---------------------------------------------------------------------------

class TestRound7CoordinateAltitudeGuard:
    """Google 地图 URL 的缩放级别不是高度；空格分隔整数三元组不当坐标"""

    def test_google_map_at_zoom_not_altitude(self):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates(
            'https://www.google.com/maps/@39.90882,116.39747,15z'
        ) == ('39.90882', '116.39747', None)
        assert _parse_coordinates(
            'https://www.google.com/maps/@39.90882,116.39747,17z/data=!3m1!4b1'
        ) == ('39.90882', '116.39747', None)
        assert _parse_coordinates(
            'https://www.google.com/maps/place/Beijing/@39.9042,116.4074,12z'
        ) == ('39.9042', '116.4074', None)
        # 无 scheme 的地址栏文本同样可解析
        assert _parse_coordinates(
            'www.google.com/maps/@39.90882,116.39747,15z'
        ) == ('39.90882', '116.39747', None)

    def test_google_map_place_and_data_coordinates(self):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates(
            'https://maps.google.com/maps/place/39.9042,116.4074'
        ) == ('39.9042', '116.4074', None)
        assert _parse_coordinates(
            'https://www.google.com/maps/place/Beijing/data='
            '!4m2!3m1!1s0x0:0x0!3d39.9087!4d116.3975'
        ) == ('39.9087', '116.3975', None)
        # 查询参数形式保持兼容
        assert _parse_coordinates(
            'https://maps.google.com/?q=39.9,116.4'
        ) == ('39.9', '116.4', None)

    def test_whitespace_integer_triple_not_altitude(self):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates('IMG 39 116 2024') is None
        assert _parse_coordinates('39 116 2024') is None

    def test_explicit_or_decimal_triple_still_keeps_altitude(self):
        from ui.dialogs import _parse_coordinates
        assert _parse_coordinates('39.9 116.4 50.0') == (
            '39.9', '116.4', '50.0')
        assert _parse_coordinates('39.9, 116.4, 50') == (
            '39.9', '116.4', '50')
        assert _parse_coordinates('39, 116, 50') == ('39', '116', '50')
        assert _parse_coordinates(
            '纬度: 39\n经度: 116\n高度: 50') == ('39', '116', '50')


class TestRound7GpxExportWaypointName:
    """轨迹点导出 GPX 时，航点名称应取 source_file 而非退化为 Point"""

    def test_export_maps_source_file_to_wpt_name(self, tmp_path, monkeypatch):
        import xml.etree.ElementTree as ET
        from datetime import datetime as _dt
        import tkinter.filedialog as filedialog
        import ui.results_window as rw
        from ui.results_window import ResultsWindow
        from models.gps_data import GpsPoint

        out = tmp_path / 'out.gpx'
        import ui.native_dialog as native_dialog
        monkeypatch.setattr(
            native_dialog, 'asksavefilename', lambda **kw: str(out))
        info_calls = []
        monkeypatch.setattr(
            rw.messagebox, 'showinfo',
            lambda *a, **k: info_calls.append((a, k)))

        obj = ResultsWindow.__new__(ResultsWindow)
        obj.window = object()

        p1 = GpsPoint(_dt(2024, 1, 1, 10, 0, 0), 39.9, 116.4,
                      altitude=50.0, source_file='a.jpg').to_dict()
        p2 = dict(p1, latitude=31.2, longitude=121.5,
                  source_file='b.jpg', filename='keep.jpg')

        ResultsWindow._export_gpx_point(obj, [p1, p2])
        assert info_calls and 'out.gpx' in str(info_calls[0])

        root = ET.parse(str(out)).getroot()
        ns = {'g': 'http://www.topografix.com/GPX/1/1'}
        names = [w.find('g:name', ns).text for w in root.findall('g:wpt', ns)]
        assert names == ['a.jpg', 'keep.jpg']
        trkpts = root.findall('.//g:trkpt', ns)
        assert len(trkpts) == 2
        assert trkpts[0].get('lat') == '39.90000000'

    def test_export_single_point(self, tmp_path, monkeypatch):
        import xml.etree.ElementTree as ET
        from datetime import datetime as _dt
        import tkinter.filedialog as filedialog
        import ui.results_window as rw
        from ui.results_window import ResultsWindow
        from models.gps_data import GpsPoint

        out = tmp_path / 'one.gpx'
        import ui.native_dialog as native_dialog
        monkeypatch.setattr(
            native_dialog, 'asksavefilename', lambda **kw: str(out))
        monkeypatch.setattr(rw.messagebox, 'showinfo', lambda *a, **k: None)

        obj = ResultsWindow.__new__(ResultsWindow)
        obj.window = object()
        p = GpsPoint(_dt(2024, 1, 1, 10, 0, 0), 39.9, 116.4,
                     source_file='only.mp4').to_dict()
        ResultsWindow._export_gpx_point(obj, p)

        root = ET.parse(str(out)).getroot()
        ns = {'g': 'http://www.topografix.com/GPX/1/1'}
        assert root.find('g:wpt/g:name', ns).text == 'only.mp4'
