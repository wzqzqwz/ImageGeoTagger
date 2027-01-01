"""2026-12-24 第二轮全面审核问题修复的回归测试（无需创建 Tk 窗口）

覆盖：
  P2-1  PIE_SUPPORTED_EXTENSIONS 仅保留 JPEG；PNG/TIFF/WebP 等非 JPEG 图像
        的 GPS/日期/清 GPS 写入直接走 ExifTool，不再先让 piexif 失败一次
  P2-1  date_processor.process_file 对 PNG/TIFF 也补读 ExifTool 日期并路由到
        ExifTool 写入路径
  P2-2  EXIF/视频/GPX 日期时间字符串带首尾空白时仍可解析
  P3-1  语言包清理未使用键后 6 种语言键集合保持一致，动态列标题键保留
"""
import json
import os
from datetime import datetime

import pytest


def _exiftool_supports_webp_write():
    """当前 ExifTool 是否支持写入 WEBP。

    Ubuntu 22.04 自带的 libimage-exiftool-perl 12.40 会报
    「Writing of WEBP files is not yet supported」；直接用独立临时目录里的
    WEBP 做一次真实写入探测（不写死版本阈值，也不污染用例 tmp_path），
    不支持时由用例 skip。
    """
    import subprocess
    import tempfile
    from PIL import Image
    from utils import exif_utils as eu
    ok, tool = eu.check_exiftool()
    if not ok or not tool:
        return False
    with tempfile.TemporaryDirectory() as td:
        probe = os.path.join(td, 'probe.webp')
        Image.new('RGB', (8, 8), (1, 2, 3)).save(probe, format='WEBP')
        r = subprocess.run(
            eu.exiftool_command(tool, ['-overwrite_original', '-Artist=probe', probe]),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            stdin=subprocess.DEVNULL, timeout=30)
    return r.returncode == 0


# ---------------------------------------------------------------------------
# P2-1: piexif 能力与扩展名集合一致 + 非 JPEG 图像直接走 ExifTool
# ---------------------------------------------------------------------------

class TestPieSupportedExtensions:
    def test_only_jpeg_can_use_piexif_insert(self):
        import config
        # piexif.insert 只支持 JPEG/WebP；无 EXIF 的 WebP 在 load 阶段就会失败，
        # 因此可直接走 piexif 的图像扩展名只有 JPEG
        assert config.PIE_SUPPORTED_EXTENSIONS == {'.jpg', '.jpeg'}
        for ext in ('.png', '.tif', '.tiff', '.webp', '.heic', '.bmp', '.gif'):
            assert ext not in config.PIE_SUPPORTED_EXTENSIONS


class TestNonJpegImageWritesRouteToExiftool:
    """非 JPEG 图像写入不得再触碰 piexif，也不能产生 ERROR 日志"""

    @staticmethod
    def _dummy(tmp_path, name):
        p = tmp_path / name
        p.write_bytes(b'not a real image')
        return str(p)

    @staticmethod
    def _forbid(monkeypatch, eu):
        def fail(*args, **kwargs):
            raise AssertionError('piexif 不应被调用')
        monkeypatch.setattr(eu.piexif, 'load', fail)
        monkeypatch.setattr(eu.piexif, 'insert', fail)
        monkeypatch.setattr(
            eu, 'log_exc',
            lambda *a, **k: (_ for _ in ()).throw(AssertionError('不应记录异常日志')))

    @pytest.mark.parametrize('name', ['a.png', 'a.tif', 'a.tiff', 'a.webp', 'a.heic'])
    def test_update_image_gps_non_jpeg_uses_exiftool(self, tmp_path, monkeypatch, name):
        import utils.exif_utils as eu
        self._forbid(monkeypatch, eu)
        calls = []
        monkeypatch.setattr(
            eu, '_write_gps_with_exiftool',
            lambda fp, loc, a, m, c: calls.append((fp, dict(loc))))
        p = self._dummy(tmp_path, name)
        loc = {'latitude': 31.2, 'longitude': 121.5, 'altitude': 10.0}
        eu.update_image_gps(p, loc)
        assert calls == [(p, loc)]

    @pytest.mark.parametrize('name', ['a.png', 'a.tif', 'a.webp', 'a.gif', 'a.bmp'])
    def test_update_image_date_non_jpeg_uses_exiftool(self, tmp_path, monkeypatch, name):
        import utils.exif_utils as eu
        self._forbid(monkeypatch, eu)
        calls = []
        monkeypatch.setattr(
            eu, '_write_date_with_exiftool',
            lambda fp, dt, a, m, c: calls.append((fp, dt)))
        p = self._dummy(tmp_path, name)
        dt = datetime(2022, 3, 4, 5, 6, 7)
        eu.update_image_date(p, dt)
        assert calls == [(p, dt)]

    @pytest.mark.parametrize('name', ['a.png', 'a.tif', 'a.webp', 'a.bmp'])
    def test_remove_gps_info_non_jpeg_uses_exiftool(self, tmp_path, monkeypatch, name):
        import utils.exif_utils as eu
        self._forbid(monkeypatch, eu)
        calls = []
        monkeypatch.setattr(
            eu, '_run_exiftool',
            lambda args, fp, **kw: calls.append((list(args), fp)))
        p = self._dummy(tmp_path, name)
        eu.remove_gps_info(p)
        assert calls == [(['-GPS*=', '-XMP:GPS*='], p)]

    def test_jpeg_still_uses_piexif(self, tmp_path, monkeypatch):
        """JPEG 仍走 piexif 快路径：不应调用 ExifTool 后备写入"""
        import piexif
        from PIL import Image
        import utils.exif_utils as eu
        p = tmp_path / 'a.jpg'
        Image.new('RGB', (16, 16), (10, 20, 30)).save(p, 'JPEG')
        piexif.insert(piexif.dump(
            {'0th': {}, 'Exif': {}, 'GPS': {}, '1st': {}, 'thumbnail': None}),
            str(p))
        called = []
        monkeypatch.setattr(
            eu, '_write_gps_with_exiftool',
            lambda *a, **k: called.append('gps'))
        monkeypatch.setattr(
            eu, '_write_date_with_exiftool',
            lambda *a, **k: called.append('date'))
        eu.update_image_gps(str(p), {'latitude': 31.2, 'longitude': 121.5})
        eu.update_image_date(str(p), datetime(2022, 3, 4, 5, 6, 7))
        assert called == []
        assert eu.read_exif_datetime(str(p)) == datetime(2022, 3, 4, 5, 6, 7)
        lat, lon, _alt = eu.extract_exif_gps(str(p))
        assert lat == pytest.approx(31.2, abs=1e-5)
        assert lon == pytest.approx(121.5, abs=1e-5)


class TestDateProcessorNonJpegDispatch:
    """PNG/TIFF 等非 JPEG 图像在日期处理服务中的读写分发"""

    @pytest.mark.parametrize('name, target_attr', [
        ('2020-01-02_03-04-05.jpg', 'update_image_date'),
        ('2020-01-02_03-04-05.jpeg', 'update_image_date'),
        # 第五轮审核 P3-1：非 JPEG 图像统一走 update_image_date（ExifTool，
        # 标签集 DateTimeOriginal/DateTime/DateTimeDigitized 与其它入口一致）
        ('2020-01-02_03-04-05.png', 'update_image_date'),
        ('2020-01-02_03-04-05.tif', 'update_image_date'),
        ('2020-01-02_03-04-05.webp', 'update_image_date'),
    ])
    def test_process_file_dispatch_and_exiftool_read(self, tmp_path, monkeypatch,
                                                     name, target_attr):
        import services.date_processor as dp
        p = tmp_path / name
        p.write_bytes(b'x')
        exiftool_reads = []
        called = []

        def fake_extract(path):
            exiftool_reads.append((path, type(path)))
            return None

        monkeypatch.setattr(dp, 'get_existing_datetime', lambda *a, **k: None)
        monkeypatch.setattr(dp, 'extract_media_datetime_exiftool', fake_extract)
        for attr in ('update_raw_date', 'update_video_date',
                     'update_audio_date', 'update_image_date'):
            monkeypatch.setattr(
                dp, attr,
                lambda path, dt, _a=attr: called.append((_a, path, type(path))))

        ok, msg, skipped = dp.MediaDateRenamer(dry_run=False).process_file(
            str(p), skip_existing=True)
        assert ok and not skipped, msg
        assert called == [(target_attr, str(p), str)]
        # JPEG 由 exifread 负责读取，不需要 ExifTool 补读；其余格式需要
        if name.endswith(('.jpg', '.jpeg')):
            assert exiftool_reads == []
        else:
            assert exiftool_reads == [(str(p), str)]


# ---------------------------------------------------------------------------
# P2-2: 日期时间字符串首尾空白
# ---------------------------------------------------------------------------

class TestDatetimeWhitespaceTolerance:
    def test_exif_tags_trailing_space(self):
        import utils.exif_utils as eu

        class _Val:
            def __str__(self):
                return '2024:03:04 05:06:07 '

        tags = {'EXIF DateTimeOriginal': _Val()}
        assert eu._exif_datetime_from_tags(tags) == datetime(2024, 3, 4, 5, 6, 7)

    def test_read_exif_datetime_jpeg_with_trailing_space(self, tmp_path):
        import piexif
        from PIL import Image
        import utils.exif_utils as eu
        p = tmp_path / 'space.jpg'
        Image.new('RGB', (16, 16)).save(p, 'JPEG')
        exif = piexif.dump({
            '0th': {piexif.ImageIFD.DateTime: b'2024:03:04 05:06:07 '},
            'Exif': {piexif.ExifIFD.DateTimeOriginal: b'2024:03:04 05:06:07 '},
            'GPS': {}, '1st': {}, 'thumbnail': None,
        })
        piexif.insert(exif, str(p))
        assert eu.read_exif_datetime(str(p)) == datetime(2024, 3, 4, 5, 6, 7)

    def test_video_time_strips_whitespace(self):
        import utils.exif_utils as eu
        assert eu._parse_video_time_detailed(' 2024:03:04 05:06:07 ') == (
            datetime(2024, 3, 4, 5, 6, 7), False)
        assert eu._parse_video_time_detailed(' 2024-01-15T10:30:00Z ') == (
            eu._parse_video_time_detailed('2024-01-15T10:30:00Z'))

    def test_video_time_none_or_empty(self):
        import utils.exif_utils as eu
        assert eu._parse_video_time_detailed(None) == (None, False)
        assert eu._parse_video_time_detailed('   ') == (None, False)

    def test_parse_gpx_time_strips_whitespace(self):
        from utils.gpx_utils import parse_gpx_time
        expected = parse_gpx_time('2024-01-15T10:30:00Z')
        assert expected is not None
        assert parse_gpx_time('\n 2024-01-15T10:30:00Z \n') == expected
        assert parse_gpx_time(None) is None
        assert parse_gpx_time('   ') is None

    def test_parse_gpx_file_multiline_time_text(self, tmp_path):
        from utils.gpx_utils import parse_gpx_file
        gpx = tmp_path / 'a.gpx'
        gpx.write_text(
            '<?xml version="1.0"?><gpx version="1.1"><trk><trkseg>'
            '<trkpt lat="39.9" lon="116.4"><time>\n  2024-01-15T10:30:00Z\n'
            '</time></trkpt></trkseg></trk></gpx>',
            encoding='utf-8')
        pts = parse_gpx_file(str(gpx))
        assert len(pts) == 1
        assert pts[0]['datetime'] is not None


# ---------------------------------------------------------------------------
# 第二轮复审发现：地理页扫描对 exifread 读不到日期的图像未回退 ExifTool
# ---------------------------------------------------------------------------

class TestScannerImageDatetimeFallback:
    @staticmethod
    def _stub_common(monkeypatch, ms, et_dt, calls):
        monkeypatch.setattr(ms, 'extract_exif_metadata',
                            lambda fp: (None, None, None, None))
        monkeypatch.setattr(ms, 'extract_pil_gps', lambda fp: (None, None, None))
        monkeypatch.setattr(
            ms, 'extract_media_datetime_exiftool',
            lambda fp: calls.append(fp) or et_dt)

    @pytest.mark.parametrize('name', ['a.webp', 'a.heic', 'a.cr3', 'a.raf', 'a.png'])
    def test_non_jpeg_image_reads_datetime_via_exiftool(self, tmp_path, monkeypatch, name):
        import services.media_scanner as ms
        p = tmp_path / name
        p.write_bytes(b'x')
        calls = []
        dt = datetime(2022, 3, 4, 5, 6, 7)
        self._stub_common(monkeypatch, ms, dt, calls)
        # only_process_with_date=True 时也应按 ExifTool 读到的日期纳入处理
        info = ms._extract_file_info(str(p), only_process_with_date=True)
        assert calls == [str(p)]
        assert info.dt == dt

    def test_jpeg_without_exif_date_does_not_call_exiftool(self, tmp_path, monkeypatch):
        import services.media_scanner as ms
        p = tmp_path / 'a.jpg'
        p.write_bytes(b'x')
        calls = []
        self._stub_common(monkeypatch, ms, datetime(2022, 3, 4), calls)
        info = ms._extract_file_info(str(p), only_process_with_date=False)
        assert calls == []
        # 保持原有回退：无 EXIF 日期的 JPEG 使用文件修改时间
        assert info.dt is not None

    def test_webp_scan_reads_exif_date_end_to_end(self, tmp_path):
        """真实写入 WebP 日期后 scan_folder 应读回 EXIF 日期而非文件修改时间"""
        from PIL import Image
        from utils import exif_utils as eu
        if not eu.check_exiftool()[0]:
            pytest.skip('需要 ExifTool')
        if not _exiftool_supports_webp_write():
            pytest.skip('当前 ExifTool 不支持写入 WEBP（如 Ubuntu 22.04 自带 12.40）')
        p = tmp_path / 'a.webp'
        Image.new('RGB', (32, 32), (10, 20, 30)).save(p, format='WEBP')
        target = datetime(2022, 3, 4, 5, 6, 7)
        eu.update_image_date(str(p), target)
        import services.media_scanner as ms
        a_list, b_list, _gps, total, _skipped = ms.scan_folder(str(tmp_path))
        assert total == 1
        infos = a_list + b_list
        assert len(infos) == 1
        assert infos[0].dt == target


# ---------------------------------------------------------------------------
# P3-1: 语言包一致性
# ---------------------------------------------------------------------------

class TestLocaleKeyConsistency:
    LOCALES = ('zh', 'en', 'fr', 'ru', 'es', 'ar')

    @staticmethod
    def _load(name):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, 'locales', name + '.json'), encoding='utf-8') as f:
            return json.load(f)

    def test_all_locales_share_identical_keys(self):
        base = set(self._load('zh'))
        assert base, 'zh.json 不应为空'
        for name in self.LOCALES:
            data = self._load(name)
            assert set(data) == base, f'{name}.json 与 zh.json 键集合不一致'
            for key, value in data.items():
                assert isinstance(value, str) and value, f'{name}.json 键值为空: {key!r}'

    def test_dynamic_column_keys_kept(self):
        """日期页列标题经 _(cid) 动态翻译，清理未使用键时不得误删"""
        zh = self._load('zh')
        for col in ('序号', '文件名', '文件拍摄日期', '文件名日期', '新文件名', '状态'):
            assert col in zh
