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
        monkeypatch.setattr(eu, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
        monkeypatch.setattr(eu, '_execute_exiftool',
                            self._fake_exec_raise_rename('tmp', b'new-content'))
        eu._run_exiftool(['-GPSLatitude=1'], str(f), strict=True)
        assert f.read_bytes() == b'new-content'
        assert not (tmp_path / 'a.NEF_exiftool_tmp').exists()
        # 写前备份也应被成功路径清理
        assert not list(tmp_path.glob('.igt_bak_*'))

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
