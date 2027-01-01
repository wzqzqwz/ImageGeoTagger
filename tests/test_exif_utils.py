"""utils/exif_utils 核心纯函数单元测试"""
import os
import platform
import shutil
from datetime import datetime, timezone
from pathlib import Path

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
        # 挽救分支用 _copy_file 覆盖原文件（mtime 会变成 tmp 的写入时间），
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
                       check=True, capture_output=True,
                       stdin=subprocess.DEVNULL)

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


class TestPathInputsAndAtomicRestore:
    """P1-1/P2-2/P3-4/P3-5 回归：Path 入参、原子恢复、跳过无谓恢复、XMP 探测"""

    def test_extract_media_datetime_accepts_path(self, monkeypatch):
        import utils.exif_utils as eu
        seen = []

        def fake_json(targets, timeout=30):
            seen.append(list(targets))
            return [{'EXIF:DateTimeOriginal': '2021:05:06 07:08:09'}]

        monkeypatch.setattr(eu, '_run_exiftool_json', fake_json)
        dt = eu.extract_media_datetime_exiftool(Path('/tmp/clip.mov'))
        assert dt == datetime(2021, 5, 6, 7, 8, 9)
        assert seen == [[os.fspath(Path('/tmp/clip.mov'))]]
        assert all(isinstance(t, str) for t in seen[0])

    def test_update_raw_date_accepts_path(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        f = tmp_path / 'a.nef'
        f.write_bytes(b'II*\x00' + b'\x00' * 16)
        seen = []

        def fake_exec(tool_path, args, file_path, overwrite_in_place=False):
            seen.append(file_path)
            return '', ''

        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_execute_exiftool', fake_exec)
        eu.update_raw_date(f, datetime(2021, 5, 6, 7, 8, 9))
        assert seen == [str(f)]

    def test_owned_backup_restore_is_atomic_replace(self, tmp_path, monkeypatch):
        """失败恢复不能直接覆盖原文件：改为临时文件原子替换"""
        import utils.exif_utils as eu
        f = tmp_path / 'b.NEF'
        f.write_bytes(b'original-content-1234567890')
        real_copyfile = shutil.copyfile

        def guarded_copyfile(src, dst, *a, **k):
            if os.path.abspath(str(dst)) == os.path.abspath(str(f)):
                raise AssertionError('restore must not write onto original directly')
            return real_copyfile(src, dst, *a, **k)

        def fake_exec(tool_path, args, file_path, overwrite_in_place=False):
            # 模拟 ExifTool 写入中途失败，原文件已被截断
            with open(file_path, 'wb') as fh:
                fh.write(b'broken')
            raise Exception('exiftool failed midway')

        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_execute_exiftool', fake_exec)
        monkeypatch.setattr(eu.shutil, 'copyfile', guarded_copyfile)
        with pytest.raises(Exception, match='exiftool failed midway'):
            eu._run_exiftool(['-GPSLatitude=1'], str(f), strict=True)
        assert f.read_bytes() == b'original-content-1234567890'
        assert not list(tmp_path.glob('.igt_restore_*'))

    def test_untouched_file_skips_restore(self, tmp_path, monkeypatch):
        """失败但原文件未被改动：跳过整文件恢复，外部共享备份保留"""
        import utils.exif_utils as eu
        f = tmp_path / 'c.mp4'
        f.write_bytes(b'video-content')
        restore_calls = []

        def fake_exec(tool_path, args, file_path, overwrite_in_place=False):
            raise Exception('unsupported tag')

        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_execute_exiftool', fake_exec)
        monkeypatch.setattr(eu, '_restore_from_backup',
                            lambda *a, **k: restore_calls.append((a, k)))
        backup = str(tmp_path / '.igt_bak_shared.mp4')
        shutil.copy2(f, backup)
        with pytest.raises(Exception, match='unsupported tag'):
            eu._run_exiftool(['-Keys:CreateDate=x'], str(f), strict=True,
                             external_backup=backup)
        assert restore_calls == []
        assert os.path.exists(backup)
        assert f.read_bytes() == b'video-content'

    def test_shared_backup_preserved_on_restore(self, tmp_path, monkeypatch):
        """external_backup 归调用方共享：恢复用临时文件原子替换且保留备份"""
        import utils.exif_utils as eu
        f = tmp_path / 'd.mp4'
        f.write_bytes(b'original-video')
        real_copyfile = shutil.copyfile

        def guarded_copyfile(src, dst, *a, **k):
            if os.path.abspath(str(dst)) == os.path.abspath(str(f)):
                raise AssertionError('restore must not write onto original directly')
            return real_copyfile(src, dst, *a, **k)

        def fake_exec(tool_path, args, file_path, overwrite_in_place=False):
            with open(file_path, 'wb') as fh:
                fh.write(b'partial')
            raise Exception('write failed')

        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_execute_exiftool', fake_exec)
        monkeypatch.setattr(eu.shutil, 'copyfile', guarded_copyfile)
        backup = str(tmp_path / '.igt_bak_shared.mp4')
        shutil.copyfile(f, backup)
        with pytest.raises(Exception, match='write failed'):
            eu._run_exiftool(['-Keys:CreateDate=x'], str(f), strict=True,
                             external_backup=backup)
        assert f.read_bytes() == b'original-video'
        assert os.path.exists(backup)
        assert not list(tmp_path.glob('.igt_restore_*'))

    def test_remove_gps_image_skips_exiftool_without_xmp_gps(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        f = tmp_path / 'p.jpg'
        _make_jpeg(f)
        calls = []
        monkeypatch.setattr(eu, '_run_exiftool_json',
                            lambda targets, timeout=30: [{'SourceFile': str(f)}])
        monkeypatch.setattr(eu, '_run_exiftool',
                            lambda *a, **k: calls.append(a))
        eu.remove_gps_info(str(f))
        assert calls == []

    def test_remove_gps_image_clears_xmp_only_when_present(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        f = tmp_path / 'q.jpg'
        _make_jpeg(f)
        calls = []
        md = [{'SourceFile': str(f),
               'XMP:GPSLatitude': 39.9, 'XMP:GPSLongitude': 116.4}]
        monkeypatch.setattr(eu, '_run_exiftool_json',
                            lambda targets, timeout=30: md)
        monkeypatch.setattr(eu, '_run_exiftool',
                            lambda *a, **k: calls.append(a))
        eu.remove_gps_info(str(f))
        assert calls == [(['-XMP:GPS*='], str(f))]

    def test_multi_method_failure_logs_single_warning(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        f = tmp_path / 'v.avi'
        f.write_bytes(b'x')
        warnings = []
        monkeypatch.setattr(eu, 'log_warning', warnings.append)

        def boom(*a, **k):
            raise Exception('not supported')

        monkeypatch.setattr(eu, '_run_exiftool', boom)
        monkeypatch.setattr(eu, '_make_backup', lambda p: None)
        with pytest.raises(Exception):
            eu.update_video_date(str(f), datetime(2020, 1, 1))
        assert len(warnings) == 1
        assert 'v.avi' in warnings[0]


class TestFileStateSigContentDigest:
    """第二轮审核 P3-2：状态签名含首尾内容摘要，就地覆写也能发现改动"""

    def test_same_size_same_mtime_content_change_detected(self, tmp_path):
        import utils.exif_utils as eu
        f = tmp_path / 'inplace.bin'
        f.write_bytes(b'A' * 4096)
        st = os.stat(f)
        before = eu._file_state_sig(str(f))
        # 同大小就地覆写并恢复 mtime（模拟 -overwrite_original_in_place -P
        # 在 FAT/exFAT 粗粒度时间戳下 stat 全部不变的情形）
        with open(f, 'r+b') as fh:
            fh.seek(0)
            fh.write(b'B' * 4096)
        os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))
        after = eu._file_state_sig(str(f))
        assert before[0] == after[0]  # 大小一致
        assert before[1] == after[1]  # mtime 一致
        assert before[3] == after[3]  # inode 一致
        assert before[4] != after[4]  # 内容摘要发现改动

    def test_tail_change_detected_on_large_file(self, tmp_path):
        import utils.exif_utils as eu
        f = tmp_path / 'big.bin'
        f.write_bytes(b'\x00' * (256 * 1024))
        before = eu._file_state_sig(str(f))
        with open(f, 'r+b') as fh:
            fh.seek(256 * 1024 - 16)
            fh.write(b'X' * 16)
        after = eu._file_state_sig(str(f))
        assert before[0] == after[0]
        assert before[4] != after[4]

    def test_same_content_stable_and_missing_returns_none(self, tmp_path):
        import utils.exif_utils as eu
        f = tmp_path / 'same.bin'
        f.write_bytes(b'abc' * 1000)
        assert eu._file_state_sig(str(f)) == eu._file_state_sig(str(f))
        assert eu._file_state_sig(str(tmp_path / 'nope.bin')) is None

    def test_inplace_overwrite_same_size_restores_backup(self, tmp_path, monkeypatch):
        """in-place 覆写同大小内容并保留 mtime，失败后仍应还原备份"""
        import utils.exif_utils as eu
        f = tmp_path / 'e.mp4'
        f.write_bytes(b'original-video-001')
        st = os.stat(f)

        def fake_exec(tool_path, args, file_path, overwrite_in_place=False):
            with open(file_path, 'r+b') as fh:
                fh.write(b'BROKEN-VIDEO-999')
            os.utime(file_path, ns=(st.st_atime_ns, st.st_mtime_ns))
            raise Exception('write failed in place')

        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_execute_exiftool', fake_exec)
        with pytest.raises(Exception, match='write failed in place'):
            eu._run_exiftool(['-Keys:CreateDate=x'], str(f), strict=True,
                             overwrite_in_place=True)
        assert f.read_bytes() == b'original-video-001'
        assert not list(tmp_path.glob('.igt_restore_*'))


class TestRemoveGpsXmpProbe:
    """第三轮审核 P3-3：XMP 探测失败（ExifTool 不可用/读取失败）时记录 warning"""

    def test_probe_none_logs_warning_and_skips_exiftool(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        f = tmp_path / 'r.jpg'
        _make_jpeg(f)
        warnings = []
        calls = []
        monkeypatch.setattr(eu, 'log_warning', warnings.append)
        monkeypatch.setattr(eu, '_run_exiftool_json',
                            lambda targets, timeout=30: None)
        monkeypatch.setattr(eu, '_run_exiftool', lambda *a, **k: calls.append(a))
        eu.remove_gps_info(str(f))
        assert calls == []
        assert len(warnings) == 1
        assert 'XMP' in warnings[0]
        assert str(f) in warnings[0]

    def test_probe_without_xmp_gps_stays_quiet(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        f = tmp_path / 's.jpg'
        _make_jpeg(f)
        warnings = []
        calls = []
        monkeypatch.setattr(eu, 'log_warning', warnings.append)
        monkeypatch.setattr(eu, '_run_exiftool_json',
                            lambda targets, timeout=30: [{'SourceFile': str(f)}])
        monkeypatch.setattr(eu, '_run_exiftool', lambda *a, **k: calls.append(a))
        eu.remove_gps_info(str(f))
        assert calls == []
        assert warnings == []


class TestBackupCleanupHardening:
    """清理备份/临时文件失败（含非 OSError 拦截异常）不得影响写入结果与批流程"""

    def test_safe_remove_swallows_non_oserror_and_logs(self, monkeypatch):
        import utils.exif_utils as eu
        warnings = []
        monkeypatch.setattr(eu, 'log_warning', warnings.append)

        def blocked(path):
            raise RuntimeError('blocked by sandbox guard')

        monkeypatch.setattr(eu.os, 'remove', blocked)
        assert eu._safe_remove('/tmp/whatever.igt_bak_x') is None
        assert len(warnings) == 1
        assert '/tmp/whatever.igt_bak_x' in warnings[0]
        assert '删除失败' in warnings[0]

    def test_safe_remove_missing_file_is_silent(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        warnings = []
        monkeypatch.setattr(eu, 'log_warning', warnings.append)
        eu._safe_remove(str(tmp_path / 'nope.bin'))
        assert warnings == []

    def test_backup_remove_blocked_does_not_fail_successful_write(self, tmp_path, monkeypatch):
        """备份删除被拦截时：写入仍算成功，仅告警并留下残留备份"""
        import utils.exif_utils as eu
        f = tmp_path / 'h.NEF'
        f.write_bytes(b'original-content')
        warnings = []
        monkeypatch.setattr(eu, 'log_warning', warnings.append)
        # 写前备份现在落在本地备份缓存目录；测试固定到 tmp_path 方便断言残留
        monkeypatch.setattr(eu, '_backup_cache_dir', lambda: str(tmp_path))

        def fake_exec(tool_path, args, file_path, overwrite_in_place=False):
            with open(file_path, 'wb') as fh:
                fh.write(b'new-content')
            return '', ''

        real_remove = eu.os.remove

        def blocked_remove(path):
            if '.igt_bak_' in str(path):
                raise RuntimeError('SAFE_DELETE_BULK_CONFIRM_REQUIRED')
            return real_remove(path)

        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_execute_exiftool', fake_exec)
        monkeypatch.setattr(eu.os, 'remove', blocked_remove)

        # 不得抛出异常、不得走失败恢复分支
        eu._run_exiftool(['-GPS*='], str(f), strict=True, overwrite_in_place=True)
        assert f.read_bytes() == b'new-content'
        left = list(tmp_path.glob('.igt_bak_*'))
        assert len(left) == 1  # 残留备份保留，供用户手动清理
        assert any('删除失败' in w and '.igt_bak_' in w for w in warnings)

    def test_stale_tmp_remove_blocked_does_not_abort_write(self, tmp_path, monkeypatch):
        """入口清理旧 _exiftool_tmp 被拦截时继续写入，不把文件判为失败"""
        import utils.exif_utils as eu
        f = tmp_path / 'k.NEF'
        f.write_bytes(b'original-content')
        stale = str(f) + '_exiftool_tmp'
        with open(stale, 'wb') as fh:
            fh.write(b'stale')
        warnings = []
        monkeypatch.setattr(eu, 'log_warning', warnings.append)

        def fake_exec(tool_path, args, file_path, overwrite_in_place=False):
            with open(file_path, 'wb') as fh:
                fh.write(b'new-content')
            return '', ''

        real_remove = eu.os.remove

        def blocked_remove(path):
            if str(path) == stale:
                raise RuntimeError('blocked unlink')
            return real_remove(path)

        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_execute_exiftool', fake_exec)
        monkeypatch.setattr(eu.os, 'remove', blocked_remove)

        eu._run_exiftool(['-GPS*='], str(f), strict=True)
        assert f.read_bytes() == b'new-content'
        assert not os.path.exists(stale)  # 原路径必须让位，否则 ExifTool 拒绝写入
        assert any('删除失败' in w and stale in w for w in warnings)
        assert any('已改名让位' in w and stale in w for w in warnings)
        moved = list(tmp_path.glob('.igt_stale_tmp_*'))
        # 删除失败时已先截断为 0 字节释放空间，让位后的文件内容为空
        assert len(moved) == 1 and moved[0].read_bytes() == b''
        assert not list(tmp_path.glob('.igt_bak_*'))  # 本次备份仍被正常清理

    def test_stale_tmp_rename_also_blocked_keeps_going(self, tmp_path, monkeypatch):
        """删除和改名双重被拒时仍不抛异常，残留仅告警，写入流程由调用方决定"""
        import utils.exif_utils as eu
        f = tmp_path / 'n.NEF'
        f.write_bytes(b'original-content')
        stale = str(f) + '_exiftool_tmp'
        with open(stale, 'wb') as fh:
            fh.write(b'stale')
        warnings = []
        monkeypatch.setattr(eu, 'log_warning', warnings.append)

        def fake_exec(tool_path, args, file_path, overwrite_in_place=False):
            raise Exception('Temporary file already exists: ' + stale)

        real_remove = eu.os.remove
        real_replace = eu.os.replace

        def blocked_remove(path):
            if str(path) == stale:
                raise RuntimeError('blocked unlink')
            return real_remove(path)

        def blocked_replace(src, dst):
            if str(src) == stale:
                raise RuntimeError('blocked rename')
            return real_replace(src, dst)

        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_execute_exiftool', fake_exec)
        monkeypatch.setattr(eu.os, 'remove', blocked_remove)
        monkeypatch.setattr(eu.os, 'replace', blocked_replace)

        with pytest.raises(Exception, match='Temporary file already exists'):
            eu._run_exiftool(['-GPS*='], str(f), strict=True)
        assert os.path.exists(stale)
        assert any('清理失败' in w and stale in w for w in warnings)
        assert f.read_bytes() == b'original-content'  # 原文件未被破坏

    def test_make_backup_falls_back_when_cleanup_blocked(self, tmp_path, monkeypatch):
        """同目录备份失败且清理残留备份也被拦截时，仍回退系统临时目录完成备份"""
        import utils.exif_utils as eu
        f = tmp_path / 'm.NEF'
        f.write_bytes(b'data')
        real_copyfile = eu.shutil.copyfile
        real_remove = eu.os.remove
        calls = {'n': 0}

        def flaky_copyfile(src, dst, *a, **k):
            calls['n'] += 1
            if calls['n'] == 1:
                raise IOError('copy interrupted')
            return real_copyfile(src, dst, *a, **k)

        def blocked_remove(path):
            if '.igt_bak_' in str(path):
                raise RuntimeError('blocked unlink')
            return real_remove(path)

        monkeypatch.setattr(eu.shutil, 'copyfile', flaky_copyfile)
        monkeypatch.setattr(eu.os, 'remove', blocked_remove)
        monkeypatch.setattr(eu, 'log_warning', lambda *a, **k: None)

        bak = eu._make_backup(str(f))
        try:
            assert os.path.exists(bak)
            assert os.path.dirname(os.path.abspath(bak)) != str(tmp_path)
        finally:
            real_remove(bak)


class TestPiexifTempFallback:
    """第六轮审核修复：_piexif_temp_path 失败（只读目录/配额满等）必须回退 ExifTool"""

    def test_update_image_gps_falls_back_when_temp_path_fails(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        f = tmp_path / 'gps.jpg'
        _make_jpeg(f)
        calls = []

        def fail_temp(file_path, ext):
            raise PermissionError('read-only directory')

        def fake_write_gps(file_path, location_info, *rest):
            calls.append((file_path, dict(location_info)))

        monkeypatch.setattr(eu, '_piexif_temp_path', fail_temp)
        monkeypatch.setattr(eu, '_write_gps_with_exiftool', fake_write_gps)
        monkeypatch.setattr(eu, 'log_exc', lambda *a, **k: '')

        update_image_gps(str(f), {'latitude': 35.42, 'longitude': 116.39})

        assert calls == [(str(f), {'latitude': 35.42, 'longitude': 116.39})]

    def test_update_image_date_falls_back_when_temp_path_fails(self, tmp_path, monkeypatch):
        import utils.exif_utils as eu
        f = tmp_path / 'date.jpg'
        _make_jpeg(f)
        calls = []

        def fail_temp(file_path, ext):
            raise PermissionError('read-only directory')

        def fake_write_date(file_path, new_datetime, *rest):
            calls.append((file_path, new_datetime))

        monkeypatch.setattr(eu, '_piexif_temp_path', fail_temp)
        monkeypatch.setattr(eu, '_write_date_with_exiftool', fake_write_date)
        monkeypatch.setattr(eu, 'log_exc', lambda *a, **k: '')

        dt = datetime(2024, 1, 15, 10, 30, 45)
        update_image_date(str(f), dt)

        assert calls == [(str(f), dt)]


class TestExtractPilGpsRefs:
    """第六轮审核修复：Pillow 返回 bytes 方向标记（b'S'/b'W'）时不得丢失符号"""

    @staticmethod
    def _patch_image(monkeypatch, gps_ifd):
        import utils.exif_utils as eu

        class FakeImg:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def getexif(self):
                # 34853 = GPSInfo（PIL.ExifTags.TAGS 映射为 'GPSInfo'）
                return {34853: gps_ifd}

        monkeypatch.setattr(eu.Image, 'open', lambda path: FakeImg())

    def test_bytes_south_west_refs_negate(self, monkeypatch):
        from utils.exif_utils import extract_pil_gps
        self._patch_image(monkeypatch, {
            1: b'S', 2: (30.0, 0.0, 0.0),
            3: b'W', 4: (120.0, 0.0, 0.0),
            5: 0, 6: (50.0, 1.0),
        })
        assert extract_pil_gps('fake.jpg') == (-30.0, -120.0, 50.0)

    def test_str_north_east_refs_positive(self, monkeypatch):
        from utils.exif_utils import extract_pil_gps
        self._patch_image(monkeypatch, {
            1: 'N', 2: (30.0, 0.0, 0.0),
            3: 'E', 4: (120.0, 0.0, 0.0),
            5: 0, 6: (50.0, 1.0),
        })
        assert extract_pil_gps('fake.jpg') == (30.0, 120.0, 50.0)

    def test_bytes_below_sea_level_altitude(self, monkeypatch):
        from utils.exif_utils import extract_pil_gps
        self._patch_image(monkeypatch, {
            1: b'S', 2: (30.0, 0.0, 0.0),
            3: b'W', 4: (120.0, 0.0, 0.0),
            5: b'\x01', 6: (50.0, 1.0),
        })
        assert extract_pil_gps('fake.jpg') == (-30.0, -120.0, -50.0)
