"""日期处理页「扫描结果（.igtscan）」导出与导入回归测试

与地理位置处理页的 .igtscan 能力对齐：
  1. 日期页导出对话框提供「扫描结果」文件类型，可写出日期扫描结果文件
  2. 导出/导入往返保留 original_date / new_date / file_size / scan_error 与来源目录
  3. 导入过程不逐文件 stat、不读 EXIF、不 listdir 目录（仅用记录文件名在内存
     构造临时目录索引，导入速度与地理页一致，不受网络盘目录枚举延迟影响）
  4. 日期页「扫描文件」在文件夹路径为 .igtscan 时自动走导入；拖放与浏览支持 .igtscan
  5. 导入成功按当前模式/跳过选项重算状态并原子替换列表、刷新预览；失败保留旧列表
  6. 损坏/非日期扫描格式/版本不符/空数据给出可读错误；6 语言包键齐备且数量一致
"""

import ast
import json
import os
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest

import services.scan_result_service as srs
import ui.date_tab as dt_mod
from models.media_file import FileStatus

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LANGS = ('zh', 'en', 'fr', 'ru', 'es', 'ar')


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
        self.state = 'disabled'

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


def _sample_rows(tmp_path):
    f1 = str(tmp_path / 'sub' / '2023-05-06_07-08-09.jpg')
    f2 = str(tmp_path / 'sub' / 'plain.jpg')
    f3 = str(tmp_path / 'bad.mov')
    return [
        {'path': f1, 'filename': '2023-05-06_07-08-09.jpg',
         'original_date': '2023-05-06 07:08:09',
         'new_date': '2023-05-06 07:08:09',
         'status': FileStatus.NO_DATE_NEEDED, 'file_size': 120},
        {'path': f2, 'filename': 'plain.jpg',
         'original_date': None, 'new_date': None,
         'status': FileStatus.PARSE_FAILED, 'file_size': 80},
        {'path': f3, 'filename': 'bad.mov',
         'original_date': None, 'new_date': None,
         'status': FileStatus.FAILED, 'status_detail': '模拟读取失败',
         'scan_error': True, 'file_size': 10},
    ]


def _make_tab(tmp_path, mode='change_date'):
    tab = dt_mod.DateTab.__new__(dt_mod.DateTab)
    state = {'lock_held': False, 'preview_calls': 0}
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
        post_to_ui=lambda fn: fn(),
    )
    tab.files_to_process = []
    tab._exporting = False
    tab._scanning = False
    tab._processing = False
    tab.operation_mode = _Var(mode)
    tab.skip_files_with_date = _Var(True)
    tab.skip_existing = _Var(True)
    tab.selected_directory = _Var(str(tmp_path))
    tab.status_var = _Var('就绪')
    tab.progress_var = _Var(0)
    tab.log_text = _FakeText()
    tab._btn_export = _Btn()
    tab._btn_clear = _Btn()
    tab.scan_btn = _Btn()
    tab.process_btn = _Btn()
    tab._last_scan_folder = str(tmp_path)
    tab._set_ui_processing_state = lambda disabled: None

    def fake_preview():
        state['preview_calls'] += 1
    tab._update_preview = fake_preview
    tab._state_probe = state
    return tab


# ---------------------------------------------------------------------------
# 1. 服务层往返与校验
# ---------------------------------------------------------------------------

class TestDateScanResultService:
    def test_export_load_roundtrip_preserves_dates_flags_and_meta(self, tmp_path):
        rows = _sample_rows(tmp_path)
        # datetime 对象也规范化为 'YYYY-MM-DD HH:MM:SS' 字符串
        rows = [dict(r) for r in rows]
        rows[0]['original_date'] = datetime(2023, 5, 6, 7, 8, 9)
        out = tmp_path / 'scan.igtscan'
        srs.export_date_scan_result(str(out), rows, source_folder=str(tmp_path))
        recs, meta = srs.load_date_scan_result(str(out))

        assert len(recs) == 3
        assert recs[0]['original_date'] == '2023-05-06 07:08:09'
        assert recs[0]['new_date'] == '2023-05-06 07:08:09'
        assert recs[0]['file_size'] == 120
        assert recs[1]['original_date'] is None and recs[1]['new_date'] is None
        assert recs[2]['scan_error'] is True
        assert recs[2]['status_detail'] == '模拟读取失败'
        assert meta['source_folder'] == str(tmp_path)

    @pytest.mark.parametrize('mutate', [
        lambda d: d.update({'format': 'imagegeotagger-scan-result'}),
        lambda d: d.update({'version': 99}),
        lambda d: d.update({'files': []}),
        lambda d: d['files'][0].update({'original_date': 'not-a-date'}),
        lambda d: d['files'][0].update({'path': ''}),
    ])
    def test_invalid_payloads_raise_scan_result_error(self, tmp_path, mutate):
        rows = _sample_rows(tmp_path)
        out = tmp_path / 'scan.igtscan'
        srs.export_date_scan_result(str(out), rows, source_folder=str(tmp_path))
        data = json.loads(out.read_text(encoding='utf-8'))
        mutate(data)
        out.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        with pytest.raises(srs.ScanResultError):
            srs.load_date_scan_result(str(out))

    def test_broken_json_and_missing_file_errors(self, tmp_path):
        bad = tmp_path / 'bad.igtscan'
        bad.write_text('{broken', encoding='utf-8')
        with pytest.raises(srs.ScanResultError):
            srs.load_date_scan_result(str(bad))
        with pytest.raises(FileNotFoundError):
            srs.load_date_scan_result(str(tmp_path / 'missing.igtscan'))


# ---------------------------------------------------------------------------
# 2. 导出对话框与导入加速（不逐文件 stat / 不读 EXIF）
# ---------------------------------------------------------------------------

class TestDateTabScanResultUi:
    def test_export_dialog_includes_scan_result_and_writes_file(self, tmp_path, monkeypatch):
        tab = _make_tab(tmp_path)
        tab.files_to_process = _sample_rows(tmp_path)
        target = tmp_path / 'out.igtscan'
        seen = {}

        def fake_save(**kw):
            seen.update(kw)
            return str(target)

        monkeypatch.setattr('ui.native_dialog.asksavefilename', fake_save)
        # 必须 mock 消息框：全量测试若前面已初始化消息框上下文，真实模态框会阻塞等待点击
        monkeypatch.setattr(dt_mod, 'messagebox', SimpleNamespace(
            showinfo=lambda *a, **k: None, showwarning=lambda *a, **k: None,
            showerror=lambda *a, **k: None))

        class _SyncThread:
            def __init__(self, target=None, **kw):
                self._t = target

            def start(self):
                self._t()

        monkeypatch.setattr(dt_mod, 'threading',
                            SimpleNamespace(Thread=_SyncThread, Event=threading.Event))
        tab.export_results()

        ft_texts = [pat for _label, pat in seen['filetypes']]
        assert '*' + dt_mod.SCAN_RESULT_EXTENSION in ft_texts
        recs, meta = srs.load_date_scan_result(str(target))
        assert len(recs) == 3
        assert meta['source_folder'] == str(tmp_path)
        assert tab._exporting is False and tab._state_probe['lock_held'] is False

    def test_import_does_not_stat_read_exif_or_listdir(self, tmp_path, monkeypatch):
        out = tmp_path / 'scan.igtscan'
        srs.export_date_scan_result(str(out), _sample_rows(tmp_path),
                                    source_folder=str(tmp_path))
        tab = _make_tab(tmp_path)
        # 子目录与媒体文件真实存在于磁盘，但导入不应访问目录（SMB 上单次
        # listdir 可达数秒到数十秒）：只用记录文件名在内存建临时索引
        sub_dir = str(tmp_path / 'sub')
        os.makedirs(sub_dir, exist_ok=True)
        open(os.path.join(sub_dir, 'plain.jpg'), 'w').close()
        open(os.path.join(sub_dir, 'plain.jpg.xmp'), 'w').close()
        open(os.path.join(sub_dir, 'notes.txt'), 'w').close()

        # 任何针对记录路径的 stat / EXIF 读取 / 目录 listdir 都视为破坏加速语义
        real_stat = os.stat
        real_listdir = os.listdir

        def guard_stat(p, *a, **kw):
            if str(p) in {r['path'] for r in _sample_rows(tmp_path)}:
                raise AssertionError(f'import must not stat media files: {p}')
            return real_stat(p, *a, **kw)

        def guard_listdir(p):
            if str(p) == sub_dir:
                raise AssertionError(f'import must not listdir directories: {p}')
            return real_listdir(p)

        monkeypatch.setattr(os, 'stat', guard_stat)
        monkeypatch.setattr(os, 'listdir', guard_listdir)
        monkeypatch.setattr(dt_mod, 'get_existing_datetime',
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError('EXIF read')))
        monkeypatch.setattr(dt_mod, 'extract_media_datetime_exiftool',
                            lambda *a, **k: (_ for _ in ()).throw(AssertionError('ExifTool read')))

        tab._import_scan_result_thread(str(out), 'change_date', True, True)

        assert len(tab.files_to_process) == 3
        assert tab._state_probe['preview_calls'] == 1
        assert tab.status_var.get() == dt_mod._('导入完成: ') + '3' + dt_mod._(' 个文件')
        assert tab._scanning is False and tab._state_probe['lock_held'] is False
        # 目录索引由记录文件名构造（含子目录记录名），并标记为 provisional
        # （非真实 listdir 结果，不含 .xmp/非媒体文件）
        assert sub_dir in tab._dir_entries_cache
        exact, lower = tab._dir_entries_cache[sub_dir]
        assert isinstance(exact, set) and isinstance(lower, set)
        assert '2023-05-06_07-08-09.jpg' in exact and 'plain.jpg' in lower
        assert sub_dir in tab._provisional_dir_entries
        assert 'notes.txt' not in exact

    def test_import_recomputes_status_for_current_mode_and_options(self, tmp_path):
        rows = _sample_rows(tmp_path)
        out = tmp_path / 'scan.igtscan'
        srs.export_date_scan_result(str(out), rows, source_folder=str(tmp_path))

        # 更改日期模式 + 不跳过已有日期 -> 已有 EXIF 的条目为 PENDING_DATE_CHANGE
        tab = _make_tab(tmp_path, mode='change_date')
        tab._import_scan_result_thread(str(out), 'change_date', True, False)
        by_name = {r['filename']: r for r in tab.files_to_process}
        assert by_name['2023-05-06_07-08-09.jpg']['status'] == FileStatus.PENDING_DATE_CHANGE
        assert by_name['plain.jpg']['status'] == FileStatus.PARSE_FAILED
        # scan_error 占位记录始终保持 FAILED，不降级为 PARSE_FAILED/SKIPPED
        assert by_name['bad.mov']['status'] == FileStatus.FAILED
        assert by_name['bad.mov']['status_detail'] == '模拟读取失败'

        # 重命名模式：文件名含日期跳过 -> SKIPPED
        tab._import_scan_result_thread(str(out), 'rename_file', True, True)
        by_name = {r['filename']: r for r in tab.files_to_process}
        assert by_name['2023-05-06_07-08-09.jpg']['status'] == FileStatus.SKIPPED

    def test_failed_import_preserves_old_files_and_releases_lock(self, tmp_path, monkeypatch):
        tab = _make_tab(tmp_path)
        old = _sample_rows(tmp_path)
        tab.files_to_process = list(old)
        bad = tmp_path / 'bad.igtscan'
        bad.write_text('not json', encoding='utf-8')
        errors = []
        monkeypatch.setattr(dt_mod, 'messagebox',
                            SimpleNamespace(showerror=lambda *a, **k: errors.append(a),
                                            showwarning=lambda *a, **k: None))

        tab._scanning = True
        tab.app.acquire_processing()
        tab._import_scan_result_thread(str(bad), 'change_date', True, True)

        assert tab.files_to_process == old
        assert len(errors) == 1
        assert dt_mod._('失败: ') in tab.status_var.get()
        assert tab._scanning is False and tab._state_probe['lock_held'] is False

    def test_scan_files_routes_igtscan_to_import(self, tmp_path, monkeypatch):
        tab = _make_tab(tmp_path)
        target = tmp_path / 'saved.IGTSCAN'
        target.write_text('{}')
        tab.selected_directory.set(str(target))
        called = []
        tab.start_scan_import = lambda fp: called.append(fp)
        monkeypatch.setattr(dt_mod, 'messagebox',
                            SimpleNamespace(showwarning=lambda *a, **k: None))
        tab.scan_files()
        assert called == [str(target)]

    def test_scan_files_non_igtscan_file_still_warns_missing_folder(self, tmp_path, monkeypatch):
        tab = _make_tab(tmp_path)
        other = tmp_path / 'a.txt'
        other.write_text('x')
        tab.selected_directory.set(str(other))
        warns = []
        monkeypatch.setattr(dt_mod, 'messagebox',
                            SimpleNamespace(showwarning=lambda *a, **k: warns.append(a)))
        tab.scan_files()
        assert warns and tab._scanning is False

    def test_browse_folder_allows_igtscan_and_starts_from_parent_dir(self, tmp_path, monkeypatch):
        tab = _make_tab(tmp_path)
        scan_file = tmp_path / 'a.igtscan'
        scan_file.write_text('{}')
        tab.selected_directory.set(str(scan_file))
        seen = {}
        monkeypatch.setattr('ui.native_dialog.ask_path',
                            lambda **kw: seen.update(kw) or str(tmp_path))
        tab.browse_folder()
        assert seen.get('file_extensions') == [dt_mod.SCAN_RESULT_EXTENSION]
        assert seen.get('initialdir') == str(tmp_path)
        assert tab.selected_directory.get() == str(tmp_path)

    def test_drop_accepts_igtscan_file_and_ignores_other_files(self, tmp_path):
        tab = _make_tab(tmp_path)
        scan_file = tmp_path / 'b.igtscan'
        scan_file.write_text('{}')
        tab._on_folder_drop(SimpleNamespace(data=f'{{{scan_file}}}'))
        assert tab.selected_directory.get() == str(scan_file)

        tab.selected_directory.set('/unchanged')
        other = tmp_path / 'note.txt'
        other.write_text('x')
        tab._on_folder_drop(SimpleNamespace(data=str(other)))
        assert tab.selected_directory.get() == '/unchanged'


class TestDateScanLocaleAndDocs:
    def test_all_date_tab_and_service_literals_in_locales(self):
        literals = set()
        for rel in ('ui/date_tab.py', 'services/scan_result_service.py'):
            tree = ast.parse(open(os.path.join(ROOT, rel), encoding='utf-8').read())
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Name)
                        and node.func.id == '_'
                        and node.args
                        and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)):
                    literals.add(node.args[0].value)
        for lang in LANGS:
            data = json.load(open(os.path.join(ROOT, 'locales', lang + '.json'),
                                  encoding='utf-8'))
            for text in literals:
                assert text in data and data[text], (lang, text)

    def test_locales_consistent_and_usage_mentions_scan_result(self):
        key_sets = []
        for lang in LANGS:
            data = json.load(open(os.path.join(ROOT, 'locales', lang + '.json'),
                                  encoding='utf-8'))
            key_sets.append(set(data.keys()))
        assert all(s == key_sets[0] for s in key_sets)
        for lang in LANGS:
            data = json.load(open(os.path.join(ROOT, 'locales', lang + '.json'),
                                  encoding='utf-8'))
            assert data.get(
                '   • 选择"扫描结果"文件类型保存日期扫描结果，之后可在扫描文件时导入以节省时间')
            assert data.get(
                '   • 将之前导出的扫描结果文件（.igtscan）路径填入文件夹路径（或直接拖入该文件），点击"扫描文件"即可直接导入，跳过重复扫描')
        src = open(os.path.join(ROOT, 'ui', 'date_tab.py'), encoding='utf-8').read()
        assert 'SCAN_RESULT_EXTENSION' in src
