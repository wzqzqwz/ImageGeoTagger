"""utils/exif_utils 核心纯函数单元测试"""
import os
import platform
from datetime import datetime, timezone

import pytest

from utils.exif_utils import (
    to_degrees, parse_video_time, _validate_location,
    _ratio_deg_to_float, _exif_ratio_value,
    _get_stat, _set_creation_time, _restore_times,
    update_image_gps, update_image_date,
)

# 支持读取/恢复创建时间的平台（macOS 用 st_birthtime，Windows 用 st_ctime）
_HAS_CRTIME = platform.system() in ('Darwin', 'Windows')


def _read_crtime(path):
    s = os.stat(path)
    if hasattr(s, 'st_birthtime') and s.st_birthtime and s.st_birthtime > 0:
        return s.st_birthtime
    if platform.system() == 'Windows':
        return s.st_ctime
    return None


def _make_jpeg(path):
    """生成带最小 EXIF 结构的合法 JPEG"""
    import piexif
    from PIL import Image
    img = Image.new('RGB', (8, 8), (255, 0, 0))
    img.save(path, 'JPEG')
    exif_dict = {'0th': {}, 'Exif': {}, 'GPS': {}, '1st': {}, 'thumbnail': None}
    piexif.insert(piexif.dump(exif_dict), str(path))


class TestToDegrees:
    def test_known_value(self):
        # 116.39747° -> 116°23'50.892"（秒分母 1e6）
        assert to_degrees(116.39747) == ((116, 1), (23, 1), (50892000, 1000000))

    def test_zero(self):
        assert to_degrees(0) == ((0, 1), (0, 1), (0, 1000000))

    def test_integer_degrees(self):
        assert to_degrees(90.0) == ((90, 1), (0, 1), (0, 1000000))

    def test_negative(self):
        # 绝对值转换由调用方负责，此处只验证正值；负值同样按整数运算处理
        d, m, s = to_degrees(1.5)
        assert d == (1, 1)
        assert m == (30, 1)
        assert s == (0, 1000000)


class TestRatioDegToFloat:
    def test_three_parts(self):
        # 116°23'50.892" -> 116 + 23/60 + 50.892/3600
        v = _ratio_deg_to_float([
            _exif_ratio_value(116),
            _exif_ratio_value(23),
            _exif_ratio_value(50.892),
        ])
        assert v == pytest.approx(116.39747, abs=1e-6)

    def test_wrong_length(self):
        assert _ratio_deg_to_float([116, 23]) is None

    def test_none_part(self):
        assert _ratio_deg_to_float([116, None, 50]) is None


class TestParseVideoTime:
    def test_plain_naive(self):
        assert parse_video_time("2024:01:15 10:30:45") == datetime(2024, 1, 15, 10, 30, 45)

    def test_iso_naive(self):
        assert parse_video_time("2024-01-15T10:30:45") == datetime(2024, 1, 15, 10, 30, 45)

    def test_utc_z(self):
        # UTC 转本地 naive，结果与时区无关地等价于 astimezone 结果
        dt = parse_video_time("2024-01-15T10:30:45Z")
        expected = datetime(2024, 1, 15, 10, 30, 45, tzinfo=timezone.utc).astimezone().replace(tzinfo=None)
        assert dt == expected

    def test_explicit_offset(self):
        # +08:00 偏移应被识别并转本地 naive
        from datetime import timedelta
        dt = parse_video_time("2024-01-15T10:30:45+08:00")
        expected = (datetime(2024, 1, 15, 10, 30, 45,
                             tzinfo=timezone(timedelta(hours=8)))
                    .astimezone().replace(tzinfo=None))
        assert dt == expected

    def test_invalid(self):
        assert parse_video_time("not-a-date") is None


class TestValidateLocation:
    def test_valid(self):
        assert _validate_location({'latitude': 35.42, 'longitude': 116.39}) == (35.42, 116.39, None)

    def test_string_coords(self):
        assert _validate_location({'latitude': '35.42', 'longitude': '116.39', 'altitude': '50'}) == \
            (35.42, 116.39, 50.0)

    def test_out_of_range_lat(self):
        with pytest.raises(ValueError):
            _validate_location({'latitude': 91, 'longitude': 116.39})

    def test_out_of_range_lon(self):
        with pytest.raises(ValueError):
            _validate_location({'latitude': 35.42, 'longitude': -181})

    def test_nan(self):
        with pytest.raises(ValueError):
            _validate_location({'latitude': float('nan'), 'longitude': 116.39})

    def test_inf(self):
        with pytest.raises(ValueError):
            _validate_location({'latitude': 35.42, 'longitude': float('inf')})

    def test_missing_key(self):
        with pytest.raises(ValueError):
            _validate_location({'latitude': 35.42})


class TestFileTimes:
    """写入后恢复原访问/修改/创建时间"""

    def test_get_stat_returns_three_values(self, tmp_path):
        f = tmp_path / 'a.jpg'
        f.write_bytes(b'x')
        atime, mtime, crtime = _get_stat(f)
        assert atime > 0 and mtime > 0
        if _HAS_CRTIME:
            assert crtime is not None and crtime > 0

    @pytest.mark.skipif(not _HAS_CRTIME, reason='该平台不支持修改创建时间')
    def test_set_creation_time_roundtrip(self, tmp_path):
        f = tmp_path / 'a.jpg'
        f.write_bytes(b'x')
        target = 1577836800.0  # 2020-01-01 08:00:00 +08:00（UTC 00:00）
        _set_creation_time(f, target)
        assert _read_crtime(f) == pytest.approx(target, abs=2)

    def test_restore_times(self, tmp_path):
        f = tmp_path / 'a.jpg'
        f.write_bytes(b'x')
        atime, mtime, crtime = _get_stat(f)
        # 模拟一次写入：内容变化导致 mtime（及 macOS 下替换语义）改变
        f.write_bytes(b'xyz')
        _restore_times(f, atime, mtime, crtime)
        s = os.stat(f)
        assert s.st_mtime == pytest.approx(mtime, abs=1e-3)
        assert s.st_atime == pytest.approx(atime, abs=1e-3)
        if _HAS_CRTIME and crtime is not None:
            assert _read_crtime(f) == pytest.approx(crtime, abs=2)

    def test_update_image_gps_preserves_all_times(self, tmp_path):
        f = tmp_path / 'gps.jpg'
        _make_jpeg(f)
        # 把 mtime 调到过去，便于区分"被修改"与"恢复原值"
        old = 1577836800.0
        os.utime(f, (old, old))
        atime, mtime, crtime = _get_stat(f)
        update_image_gps(str(f), {'latitude': 35.42, 'longitude': 116.39})
        s = os.stat(f)
        assert s.st_mtime == pytest.approx(mtime, abs=1e-3)
        if _HAS_CRTIME and crtime is not None:
            # os.replace 原子替换产生新 inode，创建时间必须被显式恢复
            assert _read_crtime(f) == pytest.approx(crtime, abs=2)

    def test_update_image_date_preserves_all_times(self, tmp_path):
        f = tmp_path / 'date.jpg'
        _make_jpeg(f)
        old = 1577836800.0
        os.utime(f, (old, old))
        atime, mtime, crtime = _get_stat(f)
        update_image_date(str(f), datetime(2024, 1, 15, 10, 30, 45))
        s = os.stat(f)
        assert s.st_mtime == pytest.approx(mtime, abs=1e-3)
        if _HAS_CRTIME and crtime is not None:
            assert _read_crtime(f) == pytest.approx(crtime, abs=2)


class TestExiftoolTmpSalvage:
    """rename 被拦截的环境：用 ExifTool 遗留的 tmp 内容覆写完成写入"""

    def _fake_exec_raise_rename(self, tmp_name, new_content):
        def fake(tool_path, args, file_path, overwrite_in_place=False):
            with open(file_path + '_exiftool_tmp', 'wb') as fh:
                fh.write(new_content)
            raise Exception('Error renaming temporary file to ' + file_path)
        return fake

    def test_salvage_when_original_survives(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        f = tmp_path / 'a.NEF'
        f.write_bytes(b'original-content')
        old = 1577836800.0
        os.utime(f, (old, old))
        atime, mtime, crtime = _get_stat(f)
        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_execute_exiftool',
                            self._fake_exec_raise_rename('tmp', b'new-content'))
        eu._run_exiftool(['-GPSLatitude=1'], str(f), strict=True)
        assert f.read_bytes() == b'new-content'
        assert not (tmp_path / 'a.NEF_exiftool_tmp').exists()
        # 写前备份也应被成功路径清理
        assert not list(tmp_path.glob('.igt_bak_*'))
        # 挽救分支用 copy2 覆盖原文件（mtime 会变成 tmp 的写入时间），
        # 必须在函数内恢复原访问/修改/创建时间，不能依赖调用方
        s = os.stat(f)
        assert s.st_mtime == pytest.approx(mtime, abs=1e-3)
        if _HAS_CRTIME and crtime is not None:
            assert _read_crtime(f) == pytest.approx(crtime, abs=2)

    def test_success_path_restores_times(self, tmp_path, monkeypatch):
        """ExifTool 整文件重写改变了 mtime/创建时间时，成功路径同样恢复原值"""
        import utils.exif_utils as eu
        f = tmp_path / 'd.NEF'
        f.write_bytes(b'original-content')
        old = 1577836800.0
        os.utime(f, (old, old))
        atime, mtime, crtime = _get_stat(f)

        def fake(tool_path, args, file_path, overwrite_in_place=False):
            os.remove(file_path)
            with open(file_path, 'wb') as fh:
                fh.write(b'new-content')
            return '', ''

        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_execute_exiftool', fake)
        eu._run_exiftool(['-GPSLatitude=1'], str(f), strict=True)
        assert f.read_bytes() == b'new-content'
        s = os.stat(f)
        assert s.st_mtime == pytest.approx(mtime, abs=1e-3)
        if _HAS_CRTIME and crtime is not None:
            assert _read_crtime(f) == pytest.approx(crtime, abs=2)

    def test_salvage_when_original_deleted(self, tmp_path, monkeypatch):
        """ExifTool unlink 原文件成功后第二次 rename 仍失败的情形"""
        import utils.exif_utils as eu
        f = tmp_path / 'b.NEF'
        f.write_bytes(b'original-content')

        def fake(tool_path, args, file_path, overwrite_in_place=False):
            with open(file_path + '_exiftool_tmp', 'wb') as fh:
                fh.write(b'new-content')
            os.remove(file_path)  # 模拟 ExifTool 的 unlink 成功
            raise Exception('Error renaming temporary file to ' + file_path)

        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_execute_exiftool', fake)
        eu._run_exiftool(['-GPSLatitude=1'], str(f), strict=True)
        assert f.read_bytes() == b'new-content'

    def test_real_error_still_restores_backup(self, tmp_path, monkeypatch):
        """非 rename 类错误不触发挽救，仍走备份恢复并抛错"""
        import utils.exif_utils as eu
        f = tmp_path / 'c.NEF'
        f.write_bytes(b'original-content')

        def fake(tool_path, args, file_path, overwrite_in_place=False):
            raise Exception('some other exiftool error')

        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_execute_exiftool', fake)
        with pytest.raises(Exception):
            eu._run_exiftool(['-GPSLatitude=1'], str(f), strict=True)
        assert f.read_bytes() == b'original-content'


class TestParseGpsCoordinates:
    """P3-2: GPSCoordinates 解析兼容空格/逗号分隔"""

    def test_space_separated(self):
        from utils.exif_utils import _parse_gps_coordinates
        # ExifTool -n 输出为空格分隔（如 "39.9 116.4"）
        assert _parse_gps_coordinates("39.9 116.4") == (39.9, 116.4)

    def test_comma_separated(self):
        from utils.exif_utils import _parse_gps_coordinates
        assert _parse_gps_coordinates("39.9,116.4") == (39.9, 116.4)

    def test_comma_space_and_altitude(self):
        from utils.exif_utils import _parse_gps_coordinates
        assert _parse_gps_coordinates("39.9, 116.4, 50.5") == (39.9, 116.4)

    def test_list_value(self):
        from utils.exif_utils import _parse_gps_coordinates
        assert _parse_gps_coordinates([-33.86, -151.2, 12.5]) == (-33.86, -151.2)

    def test_iso6709_compact(self):
        from utils.exif_utils import _parse_gps_coordinates
        assert _parse_gps_coordinates("+39.9000+116.4000+050.000/") == (39.9, 116.4)

    def test_invalid(self):
        from utils.exif_utils import _parse_gps_coordinates
        assert _parse_gps_coordinates("garbage") == (None, None)
        assert _parse_gps_coordinates(None) == (None, None)
        assert _parse_gps_coordinates("") == (None, None)


class TestExiftoolJsonHelpers:
    """只读 ExifTool JSON 调用走常驻池 + 解析容错"""

    def test_parse_json_invalid(self):
        import utils.exif_utils as eu
        assert eu._parse_exiftool_json('') is None
        assert eu._parse_exiftool_json('not json') is None
        assert eu._parse_exiftool_json('{"a": 1}') is None
        assert eu._parse_exiftool_json('[1, "x", {"a": 1}]') == [{'a': 1}]

    def test_pool_failure_falls_back_to_independent(self, monkeypatch):
        import utils.exif_utils as eu

        class FakePool:
            def run(self, args, timeout=60):
                raise eu._PoolExecutionError('boom')

        class FakeResult:
            returncode = 0
            stdout = '[{"SourceFile": "a.jpg", "XMP:GPSLatitude": 1.5}]'
            stderr = ''

        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_get_pool', lambda p: FakePool())
        monkeypatch.setattr(eu, '_arm_pool_idle_close', lambda: None)
        monkeypatch.setattr(eu.subprocess, 'run', lambda *a, **kw: FakeResult())
        assert eu._run_exiftool_json(['a.jpg']) == [
            {'SourceFile': 'a.jpg', 'XMP:GPSLatitude': 1.5}]

    def test_unavailable_returns_none(self, monkeypatch):
        import utils.exif_utils as eu
        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (False, None))
        assert eu._run_exiftool_json(['a.jpg']) is None


class TestSidecarWriteValidation:
    """P2-1: sidecar 池路径必须校验 ExifTool 输出并确认文件已生成"""

    def test_pool_error_text_raises(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        raw = tmp_path / 'a.nef'
        raw.write_bytes(b'II*\x00')
        side = str(tmp_path / 'a.nef.xmp')

        class FakePool:
            def run(self, args, timeout=60):
                return ('', 'Error: Error creating file')

        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_get_pool', lambda p: FakePool())
        monkeypatch.setattr(eu, '_arm_pool_idle_close', lambda: None)
        with pytest.raises(Exception):
            eu._run_exiftool_sidecar(['-XMP:GPSLatitude=1'], str(raw), side)

    def test_missing_output_file_raises(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        raw = tmp_path / 'a.nef'
        raw.write_bytes(b'II*\x00')
        side = str(tmp_path / 'a.nef.xmp')

        class QuietPool:
            def run(self, args, timeout=60):
                return ('1 image files created', '')

        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_get_pool', lambda p: QuietPool())
        monkeypatch.setattr(eu, '_arm_pool_idle_close', lambda: None)
        with pytest.raises(Exception):
            eu._run_exiftool_sidecar(['-XMP:GPSLatitude=1'], str(raw), side)

    def test_existing_sidecar_updated_in_place(self, tmp_path, monkeypatch):
        """已存在 sidecar 时不能用 -o（会报 already exists），应就地更新"""
        import utils.exif_utils as eu
        raw = tmp_path / 'a.nef'
        raw.write_bytes(b'II*\x00')
        side = tmp_path / 'a.nef.xmp'
        side.write_text('<x:xmpmeta/>', encoding='utf-8')
        calls = []

        def fake_run(args, fp, **kw):
            calls.append((list(args), fp, kw))

        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_run_exiftool', fake_run)
        eu._run_exiftool_sidecar(['-XMP:GPSLatitude=1'], str(raw), str(side))
        assert len(calls) == 1
        assert calls[0][1] == str(side)
        assert calls[0][2].get('strict') is True


def _make_tiff_raw(path):
    """生成 TIFF 系伪 RAW（.nef），供 ExifTool sidecar 集成测试使用"""
    from PIL import Image
    img = Image.new('RGB', (16, 16), (10, 20, 30))
    ex = img.getexif()
    ex[271] = 'TestCam'
    ex[272] = 'X1'
    img.save(path, 'TIFF', exif=ex.tobytes())


def _has_exiftool():
    import utils.exif_utils as eu
    return bool(eu.get_exiftool_cached()[0])


@pytest.mark.skipif(not _has_exiftool(), reason='需要 ExifTool')
class TestRawSidecarIntegration:
    """P2-2/P2-4/P3-10: sidecar 写入/更新/清理与回读闭环（真实 ExifTool）"""

    def teardown_method(self):
        import utils.exif_utils as eu
        eu.set_raw_write_sidecar(True)
        eu.close_exiftool_pool()

    def test_write_update_and_readback(self, tmp_path):
        import utils.exif_utils as eu
        raw = tmp_path / 'a.nef'
        _make_tiff_raw(raw)
        eu.set_raw_write_sidecar(True)

        eu.update_raw_gps(str(raw), {'latitude': 35.42, 'longitude': 116.39, 'altitude': 50.5})
        side = str(raw) + '.xmp'
        assert os.path.isfile(side)
        # 新建 sidecar 不应复制 RAW 的 TIFF 结构标签
        md = eu._run_exiftool_json([side])[0]
        assert 'XMP:GPSLatitude' in md and 'XMP:ImageWidth' not in md
        assert eu.extract_raw_gps_with_exiftool(str(raw)) == pytest.approx((35.42, 116.39, 50.5))

        # 已有 sidecar 再次写入：更新坐标且不报 "already exists"
        eu.update_raw_gps(str(raw), {'latitude': -33.86, 'longitude': -151.2, 'altitude': 12.5})
        assert eu.extract_raw_gps_with_exiftool(str(raw)) == pytest.approx((-33.86, -151.2, 12.5))

    def test_remove_gps_keeps_sidecar_metadata(self, tmp_path):
        import subprocess
        import utils.exif_utils as eu
        raw = tmp_path / 'b.nef'
        _make_tiff_raw(raw)
        eu.set_raw_write_sidecar(True)
        eu.update_raw_gps(str(raw), {'latitude': 35.42, 'longitude': 116.39})
        side = str(raw) + '.xmp'
        et = eu.get_exiftool_cached()[1]
        subprocess.run([et, '-overwrite_original', '-P',
                        '-XMP:Rating=4', '-XMP:Subject=keepme', side],
                       check=True, capture_output=True)

        eu.remove_gps_info(str(raw))
        assert os.path.isfile(side)
        md = eu._run_exiftool_json([side])[0]
        assert md.get('XMP:Rating') == 4
        assert md.get('XMP:Subject') == 'keepme'
        assert 'XMP:GPSLatitude' not in md and 'XMP:GPSLongitude' not in md
        assert eu.extract_raw_gps_with_exiftool(str(raw)) == (None, None, None)

    def test_remove_gps_deletes_empty_sidecar(self, tmp_path):
        import utils.exif_utils as eu
        raw = tmp_path / 'c.nef'
        _make_tiff_raw(raw)
        eu.set_raw_write_sidecar(True)
        eu.update_raw_gps(str(raw), {'latitude': 10.0, 'longitude': 20.0})
        side = str(raw) + '.xmp'
        assert os.path.isfile(side)
        eu.remove_gps_info(str(raw))
        assert not os.path.exists(side)

    def test_remove_gps_raw_body_direct_write(self, tmp_path):
        import utils.exif_utils as eu
        raw = tmp_path / 'd.nef'
        _make_tiff_raw(raw)
        eu.set_raw_write_sidecar(False)
        eu.update_raw_gps(str(raw), {'latitude': 11.0, 'longitude': 22.0})
        md = eu._run_exiftool_json([str(raw)])[0]
        assert any('GPS' in k for k in md)
        eu.remove_gps_info(str(raw))
        md = eu._run_exiftool_json([str(raw)])[0]
        assert not any('GPS' in k for k in md)


class TestRawGpsShortCircuit:
    """P2-4: 非 TIFF 系 RAW 不能因 sidecar 不存在而短路"""

    def test_non_tiff_raw_reads_body(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        cr3 = tmp_path / 'x.cr3'
        cr3.write_bytes(b'\x00\x00\x00\x18ftypcr3\x00\x00\x00\x00')
        calls = []

        def spy(targets, timeout=30):
            calls.append(list(targets))
            return []

        monkeypatch.setattr(eu, '_run_exiftool_json', spy)
        assert eu.extract_raw_gps_with_exiftool(str(cr3)) == (None, None, None)
        assert calls == [[str(cr3)]]

    def test_tiff_raw_without_sidecar_short_circuits(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        nef = tmp_path / 'y.nef'
        nef.write_bytes(b'II*\x00' + b'\x00' * 16)
        calls = []
        monkeypatch.setattr(eu, '_run_exiftool_json',
                            lambda targets, timeout=30: calls.append(targets) or [])
        assert eu.extract_raw_gps_with_exiftool(str(nef)) == (None, None, None)
        assert calls == []


class TestXmpWriteArgs:
    """P2-3: 视频/音频 XMP 写入方法不得包含不可写的 Ref 标签"""

    def test_video_xmp_method_no_ref(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        f = tmp_path / 'v.mp4'
        f.write_bytes(b'x')
        seen = []

        def fake_run(args, file_path, strict=False, external_backup=None,
                     overwrite_in_place=False):
            seen.append(list(args))
            if '-XMP:GPSLatitude=1.0' in args:
                return
            raise Exception('not supported')

        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_run_exiftool', fake_run)
        monkeypatch.setattr(eu, '_make_backup', lambda p: None)
        eu.update_video_gps(str(f), {'latitude': 1.0, 'longitude': 2.0})
        flat = [a for args in seen for a in args]
        assert any(a == '-XMP:GPSLatitude=1.0' for a in flat)
        assert not any('GPSLatitudeRef' in a or 'GPSLongitudeRef' in a
                       for a in flat if a.startswith('-XMP:'))

    def test_audio_xmp_method_no_ref(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        f = tmp_path / 'a.flac'
        f.write_bytes(b'x')
        seen = []

        def fake_run(args, file_path, strict=False, external_backup=None,
                     overwrite_in_place=False):
            seen.append(list(args))
            if '-XMP:GPSLatitude=1.0' in args:
                return
            raise Exception('not supported')

        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_run_exiftool', fake_run)
        monkeypatch.setattr(eu, '_make_backup', lambda p: None)
        eu.update_audio_gps(str(f), {'latitude': 1.0, 'longitude': 2.0})
        flat = [a for args in seen for a in args]
        assert any(a == '-XMP:GPSLatitude=1.0' for a in flat)
        assert not any('GPSLatitudeRef' in a or 'GPSLongitudeRef' in a
                       for a in flat if a.startswith('-XMP:'))
