"""地理位置处理页「扫描结果」导出/导入测试

覆盖：
  1. export_scan_result / load_scan_result 往返：文件（有/无位置）、GPX 轨迹点、
     日期（含 None / datetime.min 哨兵）、坐标/高度/大小与元信息保持一致
  2. 导入时不逐文件 stat（避免网络盘导入比扫描还慢）
  3. 导入按实际经纬度重新分类并排序；dict 项与非有限数值处理
  4. 损坏/格式错误/版本不支持/空数据/非法坐标均给出可读错误
  5. 地理页导出对话框包含「扫描结果」类型并能写出 .igtscan
  6. 文件夹路径为 .igtscan 时点击「提取图像信息」自动走导入；拖放支持
  7. 导入成功替换 app 数据并显示摘要；导入失败保留原数据
  8. 新增界面文案键在 6 个语言包中齐备
"""

import ast
import json
import os
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest

import services.scan_result_service as srs
import ui.geo_tab as gt_mod
from models.gps_data import GpsPoint
from models.media_file import MediaFileInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

class _Btn:
    def __init__(self):
        self.kwargs = {}

    def config(self, **kw):
        self.kwargs.update(kw)

    def pack(self, **kw):
        pass


class _Var:
    def __init__(self, value=''):
        self.value = value

    def get(self):
        return self.value

    def set(self, v):
        self.value = v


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


class _SyncThread:
    """threading.Thread 替身：start() 同步执行 target"""

    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self._target = target
        self._args = args

    def start(self):
        self._target(*self._args)

    def is_alive(self):
        return False


def _make_info(path, dt=None, lat=None, lon=None, alt=None, size=1024):
    return MediaFileInfo(path, datetime_val=dt, latitude=lat, longitude=lon,
                         altitude=alt, file_size=size)


def _make_export_data():
    a = _make_info('/photos/a.jpg', datetime(2024, 5, 6, 7, 8, 9),
                   31.2304, 121.4737, 12.5, 2048)
    b1 = _make_info('/photos/sub/b.png', datetime(2024, 5, 6, 8, 0, 0),
                    None, None, None, 3072)
    b2 = _make_info('/photos/c.nef', None, None, None, None, 4096)
    b2.file_size = None
    points = [
        GpsPoint(datetime(2024, 5, 6, 7, 0, 0), 31.2, 121.4, 10.0,
                 source='GPX', source_file='track.gpx'),
        {'datetime': '2024-05-06 07:01:00', 'latitude': 31.21,
         'longitude': 121.41, 'altitude': None, 'source': 'GPX',
         'source_file': 'track.gpx'},
    ]
    return a, [b1, b2], points


# ---------------------------------------------------------------------------
# 服务层
# ---------------------------------------------------------------------------

class TestRoundTrip:
    def test_export_and_load_roundtrip(self, tmp_path, monkeypatch):
        a, b_list, points = _make_export_data()
        out = tmp_path / 'result.igtscan'
        srs.export_scan_result(str(out), [a], b_list, points,
                               source_folder='/photos',
                               only_process_with_date=True)

        raw = json.loads(out.read_text(encoding='utf-8'))
        assert raw['format'] == srs.SCAN_RESULT_FORMAT
        assert raw['version'] == srs.SCAN_RESULT_VERSION
        assert raw['source_folder'] == '/photos'
        assert raw['only_process_with_date'] is True
        assert len(raw['files_with_location']) == 1
        assert len(raw['files_without_location']) == 2
        assert len(raw['gps_track_data']) == 2

        # 导入阶段不应逐文件 stat（扫描缓存的意义在于跳过文件系统访问）
        def _no_getsize(_p):
            raise AssertionError('import must not stat files')
        monkeypatch.setattr(os.path, 'getsize', _no_getsize)

        a2, b2, gps2, meta = srs.load_scan_result(str(out))
        assert len(a2) == 1 and len(b2) == 2
        ia = a2[0]
        assert ia.path == a.path and ia.filename == 'a.jpg'
        assert ia.dt == datetime(2024, 5, 6, 7, 8, 9)
        assert ia.latitude == pytest.approx(31.2304)
        assert ia.longitude == pytest.approx(121.4737)
        assert ia.altitude == pytest.approx(12.5)
        assert ia.file_size == 2048

        by_name = {x.filename: x for x in b2}
        assert by_name['b.png'].dt == datetime(2024, 5, 6, 8, 0, 0)
        assert by_name['b.png'].file_size == 3072
        assert by_name['c.nef'].dt is None
        assert by_name['c.nef'].file_size is None
        assert by_name['c.nef'].latitude is None

        assert len(gps2) == 2
        assert gps2[0].timestamp == datetime(2024, 5, 6, 7, 0, 0)
        assert gps2[0].latitude == pytest.approx(31.2)
        assert gps2[0].altitude == pytest.approx(10.0)
        assert gps2[0].source_file == 'track.gpx'
        assert gps2[1].timestamp == datetime(2024, 5, 6, 7, 1, 0)
        assert gps2[1].altitude is None

        assert meta['source_folder'] == '/photos'
        assert meta['only_process_with_date'] is True

    def test_datetime_min_sentinel_exported_as_null(self, tmp_path):
        info = _make_info('/photos/blank.jpg', datetime.min, None, None, None, 10)
        out = tmp_path / 'r.igtscan'
        srs.export_scan_result(str(out), [], [info], [])
        raw = json.loads(out.read_text(encoding='utf-8'))
        assert raw['files_without_location'][0]['datetime'] is None
        _, b2, _, _ = srs.load_scan_result(str(out))
        assert b2[0].dt is None

    def test_dict_items_and_nonfinite_values(self, tmp_path):
        items = [{
            'path': '/photos/x.jpg', 'filename': 'x.jpg',
            'dt': '2024-01-02 03:04:05', 'latitude': 10.0,
            'longitude': 20.0, 'altitude': float('nan'), 'file_size': 128,
        }]
        out = tmp_path / 'r.igtscan'
        srs.export_scan_result(str(out), items, [], [])
        raw = json.loads(out.read_text(encoding='utf-8'))
        rec = raw['files_with_location'][0]
        assert rec['altitude'] is None
        assert rec['datetime'] == '2024-01-02 03:04:05'
        a2, b2, gps, _ = srs.load_scan_result(str(out))
        assert len(a2) == 1 and b2 == [] and gps == []
        assert a2[0].dt == datetime(2024, 1, 2, 3, 4, 5)
        assert a2[0].altitude is None

    def test_import_reclassifies_and_sorts(self, tmp_path):
        data = {
            'format': srs.SCAN_RESULT_FORMAT,
            'version': srs.SCAN_RESULT_VERSION,
            'files_with_location': [
                {'path': '/p/no_gps.jpg', 'filename': 'no_gps.jpg',
                 'datetime': '2024-01-01T12:00:00', 'latitude': None,
                 'longitude': None},
                {'path': '/p/late.jpg', 'filename': 'late.jpg',
                 'datetime': '2024-01-02T12:00:00', 'latitude': 1.0,
                 'longitude': 2.0},
            ],
            'files_without_location': [
                {'path': '/p/early.jpg', 'filename': 'early.jpg',
                 'datetime': '2024-01-01T06:00:00', 'latitude': 3.0,
                 'longitude': 4.0},
            ],
        }
        p = tmp_path / 'r.igtscan'
        p.write_text(json.dumps(data), encoding='utf-8')
        a2, b2, gps, meta = srs.load_scan_result(str(p))
        assert [x.filename for x in a2] == ['early.jpg', 'late.jpg']
        assert [x.filename for x in b2] == ['no_gps.jpg']
        assert gps == []
        assert meta['source_folder'] == ''

    def test_import_allows_gps_only(self, tmp_path):
        data = {
            'format': srs.SCAN_RESULT_FORMAT,
            'version': srs.SCAN_RESULT_VERSION,
            'gps_track_data': [
                {'datetime': '2024-01-01T00:00:00', 'latitude': 1.0,
                 'longitude': 2.0, 'altitude': 3.0}
            ],
        }
        p = tmp_path / 'g.igtscan'
        p.write_text(json.dumps(data), encoding='utf-8')
        a2, b2, gps, _ = srs.load_scan_result(str(p))
        assert a2 == [] and b2 == []
        assert len(gps) == 1
        assert gps[0].source == 'GPX'


class TestLoadErrors:
    @pytest.mark.parametrize('content', [
        '{not json',
        json.dumps([]),
        json.dumps({'format': 'other', 'version': 1}),
        json.dumps({'format': srs.SCAN_RESULT_FORMAT, 'version': '1'}),
        json.dumps({'format': srs.SCAN_RESULT_FORMAT, 'version': True}),
        json.dumps({'format': srs.SCAN_RESULT_FORMAT, 'version': 1}),
        json.dumps({'format': srs.SCAN_RESULT_FORMAT, 'version': 1,
                    'files_with_location': 'bad'}),
        json.dumps({'format': srs.SCAN_RESULT_FORMAT, 'version': 1,
                    'files_without_location': [{'path': ''}]}),
        json.dumps({'format': srs.SCAN_RESULT_FORMAT, 'version': 1,
                    'files_with_location': [{'path': '/a.jpg',
                                             'latitude': 95.0,
                                             'longitude': 0.0}]}),
        json.dumps({'format': srs.SCAN_RESULT_FORMAT, 'version': 1,
                    'files_with_location': [{'path': '/a.jpg',
                                             'latitude': '1.0',
                                             'longitude': 2.0}]}),
        json.dumps({'format': srs.SCAN_RESULT_FORMAT, 'version': 1,
                    'files_with_location': [{'path': '/a.jpg',
                                             'datetime': 'not-a-date'}]}),
        json.dumps({'format': srs.SCAN_RESULT_FORMAT, 'version': 1,
                    'gps_track_data': [{'datetime': '2024-01-01T00:00:00',
                                        'latitude': 1.0}]}),
        json.dumps({'format': srs.SCAN_RESULT_FORMAT, 'version': 1,
                    'gps_track_data': [{'datetime': 'bad',
                                        'latitude': 1.0, 'longitude': 2.0}]}),
    ])
    def test_invalid_content_raises_scan_result_error(self, tmp_path, content):
        p = tmp_path / 'bad.igtscan'
        p.write_text(content, encoding='utf-8')
        with pytest.raises(srs.ScanResultError) as exc:
            srs.load_scan_result(str(p))
        assert exc.value.user_message == str(exc.value)
        assert exc.value.user_message

    def test_unsupported_version_message(self, tmp_path):
        p = tmp_path / 'v2.igtscan'
        p.write_text(json.dumps({
            'format': srs.SCAN_RESULT_FORMAT, 'version': 2,
            'files_with_location': [{'path': '/a.jpg', 'latitude': 1.0,
                                     'longitude': 2.0}],
        }), encoding='utf-8')
        with pytest.raises(srs.ScanResultError) as exc:
            srs.load_scan_result(str(p))
        assert '2' in str(exc.value)

    def test_missing_file_raises_filenotfound(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            srs.load_scan_result(str(tmp_path / 'nope.igtscan'))


# ---------------------------------------------------------------------------
# UI 逻辑
# ---------------------------------------------------------------------------

def _make_app(a=None, b=None, gps=None):
    return SimpleNamespace(
        a=list(a or []), b=list(b or []), gps_data=list(gps or []),
        initial_a_count=0, initial_b_count=0, processed_count=0,
        updated_count=0, lock=threading.Lock(), current_thread=None,
        is_processing=False,
        acquire_processing=lambda: True,
        release_processing=lambda: None,
        post_to_ui=lambda fn: fn(),
        register_thread=lambda t: None,
        root=None,
    )


class TestGeoUi:
    def test_export_filetypes_include_scan_result_and_write(self, tmp_path,
                                                           monkeypatch):
        a, b_list, _ = _make_export_data()
        app = _make_app(a=[a], b=b_list)
        tab = gt_mod.GeoTab.__new__(gt_mod.GeoTab)
        tab.app = app
        tab._exporting = False
        tab._btn_export = _Btn()
        tab._last_scan_folder = None
        tab._only_wpd_cache = None
        captured = []
        infos = []

        def fake_save(**kwargs):
            captured.append(kwargs)
            return str(tmp_path / 'export.igtscan')

        import ui.native_dialog as native_dialog
        monkeypatch.setattr(native_dialog, 'asksavefilename',
                            lambda **kw: fake_save(**kw))
        monkeypatch.setattr(gt_mod.threading, 'Thread', _SyncThread)
        tab.show_messagebox = lambda *args, **kw: infos.append(args)

        tab.export_results()

        assert captured
        filetypes = captured[0]['filetypes']
        assert any(label == gt_mod._('扫描结果') and pat == '*.igtscan'
                   for label, pat in filetypes)
        out = tmp_path / 'export.igtscan'
        assert out.is_file()
        a2, b2, _gps, _meta = srs.load_scan_result(str(out))
        assert [x.filename for x in a2] == ['a.jpg']
        assert sorted(x.filename for x in b2) == ['b.png', 'c.nef']
        assert infos and infos[0][0] == 'info'

    def test_start_extract_routes_scan_result_file_to_import(self, tmp_path,
                                                             monkeypatch):
        scan_file = tmp_path / 'x.igtscan'
        scan_file.write_text('{}', encoding='utf-8')
        tab = gt_mod.GeoTab.__new__(gt_mod.GeoTab)
        tab.app = _make_app()
        tab.geo_selected_directory = _Var(str(scan_file))
        routed = []
        tab.start_scan_import = routed.append
        warns = []
        monkeypatch.setattr(gt_mod.messagebox, 'showwarning',
                            lambda *a, **k: warns.append(a))

        tab.start_extract_thread()

        assert routed == [str(scan_file)]
        assert warns == []

    def test_start_extract_non_scan_file_still_warns_missing(self, tmp_path,
                                                            monkeypatch):
        other = tmp_path / 'x.txt'
        other.write_text('x', encoding='utf-8')
        tab = gt_mod.GeoTab.__new__(gt_mod.GeoTab)
        tab.app = _make_app()
        tab.geo_selected_directory = _Var(str(other))
        warns = []
        monkeypatch.setattr(gt_mod.messagebox, 'showwarning',
                            lambda *a, **k: warns.append(a))
        tab.start_extract_thread()
        assert warns

    def test_on_folder_drop_accepts_scan_result_file(self, tmp_path):
        scan_file = tmp_path / 'x.igtscan'
        scan_file.write_text('{}', encoding='utf-8')
        tab = gt_mod.GeoTab.__new__(gt_mod.GeoTab)
        tab.geo_selected_directory = _Var('')
        event = SimpleNamespace(data=str(scan_file))
        tab._on_folder_drop(event)
        assert tab.geo_selected_directory.get() == str(scan_file)

    def test_import_wrapper_populates_app_and_shows_summary(self, tmp_path):
        a, b_list, points = _make_export_data()
        out = tmp_path / 'in.igtscan'
        srs.export_scan_result(str(out), [a], b_list, points,
                               source_folder='/photos',
                               only_process_with_date=False)
        old = _make_info('/old.jpg')
        tab = gt_mod.GeoTab.__new__(gt_mod.GeoTab)
        tab.app = _make_app(a=[old], b=[old], gps=['old'])
        tab.root_after = lambda fn: fn()
        tab.status_var = _Var()
        tab.progress_var = _Var()
        tab.result_text = _FakeText()
        tab.update_ui_state = lambda *a: None
        tab._scan_source_folder = None

        tab._import_wrapper(str(out))

        assert len(tab.app.a) == 1 and tab.app.a[0].path == a.path
        assert len(tab.app.b) == 2
        assert len(tab.app.gps_data) == 2
        assert tab.app.initial_a_count == 1
        assert tab.app.initial_b_count == 2
        assert tab.app.processed_count == 3
        assert tab._scan_source_folder == '/photos'
        text = tab.result_text.get()
        assert gt_mod._('===== 扫描结果导入摘要 =====') in text
        assert 'in.igtscan' in text and '/photos' in text
        assert tab.status_var.get().startswith(gt_mod._('导入完成: '))

    def test_import_wrapper_error_preserves_old_data(self, tmp_path,
                                                     monkeypatch):
        bad = tmp_path / 'bad.igtscan'
        bad.write_text('not json', encoding='utf-8')
        old_a = _make_info('/old_a.jpg', datetime(2024, 1, 1), 1.0, 2.0)
        old_b = _make_info('/old_b.jpg')
        tab = gt_mod.GeoTab.__new__(gt_mod.GeoTab)
        tab.app = _make_app(a=[old_a], b=[old_b], gps=['g'])
        tab.root_after = lambda fn: fn()
        tab.status_var = _Var()
        tab.progress_var = _Var()
        tab.result_text = _FakeText()
        tab.update_ui_state = lambda *a: None
        tab._scan_source_folder = '/keep'
        errors = []
        monkeypatch.setattr(gt_mod.messagebox, 'showerror',
                            lambda *args, **kw: errors.append(args))

        tab._import_wrapper(str(bad))

        assert tab.app.a == [old_a]
        assert tab.app.b == [old_b]
        assert tab.app.gps_data == ['g']
        assert tab._scan_source_folder == '/keep'
        assert errors
        assert gt_mod._('导入扫描结果时出错: ') in errors[0][1]

    def test_start_scan_import_missing_file_warns(self, tmp_path, monkeypatch):
        tab = gt_mod.GeoTab.__new__(gt_mod.GeoTab)
        tab.app = _make_app()
        warns = []
        monkeypatch.setattr(gt_mod.messagebox, 'showwarning',
                            lambda *a, **k: warns.append(a))
        tab.start_scan_import(str(tmp_path / 'missing.igtscan'))
        assert warns


class TestLocaleAndInstructions:
    def test_all_geo_tab_and_service_literals_in_locales(self):
        literals = set()
        for rel in ('ui/geo_tab.py', 'services/scan_result_service.py'):
            tree = ast.parse(open(os.path.join(ROOT, rel), encoding='utf-8')
                             .read())
            for node in ast.walk(tree):
                if (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Name)
                        and node.func.id == '_'
                        and node.args
                        and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)):
                    literals.add(node.args[0].value)
        for lang in ('zh', 'en', 'fr', 'ru', 'es', 'ar'):
            data = json.load(open(
                os.path.join(ROOT, 'locales', lang + '.json'),
                encoding='utf-8'))
            for text in literals:
                assert text in data and data[text], (lang, text)

    def test_new_keys_present_in_all_locales(self):
        keys = [
            '扫描结果', '正在导入扫描结果...',
            '导入扫描结果时出错: ', '扫描结果文件格式无效或已损坏',
            '扫描结果文件版本不受支持: ', '扫描结果文件中没有可导入的数据',
            '===== 扫描结果导入摘要 =====', '原扫描文件夹', '导入完成: ',
        ]
        for lang in ('zh', 'en', 'fr', 'ru', 'es', 'ar'):
            data = json.load(open(
                os.path.join(ROOT, 'locales', lang + '.json'),
                encoding='utf-8'))
            for k in keys:
                assert k in data and data[k], (lang, k)

    def test_usage_instructions_mention_scan_result(self):
        src = open(os.path.join(ROOT, 'ui', 'geo_tab.py'), encoding='utf-8').read()
        assert '将之前导出的扫描结果文件（.igtscan）路径填入文件夹路径' in src
        assert 'SCAN_RESULT_EXTENSION' in src

    def test_import_scan_result_button_removed_and_merged_into_extract(self):
        # 「导入扫描结果」按钮与独立选择弹窗已取消，导入功能并入「提取图像信息」
        src = open(os.path.join(ROOT, 'ui', 'geo_tab.py'), encoding='utf-8').read()
        assert '_btn_import' not in src
        assert 'import_scan_results_dialog' not in src
        assert not hasattr(gt_mod.GeoTab, 'import_scan_results_dialog')
        # 使用说明不再引导点击该按钮
        assert '点击\"导入扫描结果\"' not in src
        # 旧的独立按钮语言键已清理
        for lang in ('zh', 'en', 'fr', 'ru', 'es', 'ar'):
            data = json.load(open(
                os.path.join(ROOT, 'locales', lang + '.json'),
                encoding='utf-8'))
            assert '导入扫描结果' not in data, lang
