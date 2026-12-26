"""地理位置处理页仅处理图像文件（不处理音频、视频）的回归测试

需求（2026-12-26）：
  地理位置处理 标签下只处理各种图像文件，不再处理声音和视频文件。
覆盖：
  1. GEO_SCAN_EXTENSIONS 仅包含 IMAGE_EXTENSIONS，与音视频扩展名无交集
  2. scan_folder 只扫描/提取图像与 GPX，忽略音频与视频（含子目录）
  3. _extract_file_info 对音频/视频直接返回空信息，不调用 ExifTool
  4. geo_processor / 对话框 GPS 写入链路不再路由音视频
  5. 地理页使用说明与语言包更新为仅图像文案
"""

import ast
import os
from datetime import datetime


def test_geo_scan_extensions_are_images_only():
    import config
    assert config.GEO_SCAN_EXTENSIONS == config.IMAGE_EXTENSIONS
    assert not (config.GEO_SCAN_EXTENSIONS & config.VIDEO_EXTENSIONS)
    assert not (config.GEO_SCAN_EXTENSIONS & config.AUDIO_EXTENSIONS)


def test_scan_folder_ignores_audio_and_video(tmp_path, monkeypatch):
    import services.media_scanner as ms
    from models.media_file import MediaFileInfo

    for name in ('photo.jpg', 'sub/raw.nef', 'sub/anim.gif',
                 'clip.mp4', 'sub/movie.mov', 'song.mp3',
                 'sub/voice.m4a', 'sound.wav'):
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b'x')
    gpx = tmp_path / 'track.gpx'
    gpx.write_text(
        '<gpx><trk><trkseg><trkpt lat="39.9" lon="116.4">'
        '<time>2024-01-01T00:00:00Z</time></trkpt></trkseg></trk></gpx>',
        encoding='utf-8')

    seen = []

    def fake_extract(path, only_process_with_date=False):
        seen.append(os.path.basename(path))
        info = MediaFileInfo(path)
        info.dt = datetime(2024, 1, 1)
        return info

    monkeypatch.setattr(ms, '_extract_file_info', fake_extract)
    a_list, b_list, gps_data, total, skipped = ms.scan_folder(str(tmp_path))
    assert total == 3
    assert sorted(seen) == ['anim.gif', 'photo.jpg', 'raw.nef']
    assert sorted(x.filename for x in a_list + b_list) == \
        ['anim.gif', 'photo.jpg', 'raw.nef']
    assert len(gps_data) == 1
    assert skipped == 0


def test_extract_file_info_ignores_audio_and_video(tmp_path):
    import services.media_scanner as ms
    for name in ('v.mp4', 'v.mov', 'a.mp3', 'a.m4a', 'a.wav'):
        p = tmp_path / name
        p.write_bytes(b'x')
        for flag in (True, False):
            info = ms._extract_file_info(str(p), only_process_with_date=flag)
            assert info.dt is None
            assert info.latitude is None and info.longitude is None
            assert info.altitude is None


def test_geo_processor_routes_images_only(monkeypatch):
    import services.geo_processor as gp
    calls = []
    monkeypatch.setattr(gp, 'update_image_gps',
                        lambda path, loc: calls.append(('image', path)))
    monkeypatch.setattr(gp, 'update_raw_gps',
                        lambda path, loc: calls.append(('raw', path)))
    assert not hasattr(gp, 'update_video_gps')
    assert not hasattr(gp, 'update_audio_gps')
    gp._update_file_location('/tmp/a.jpg', {'latitude': 1, 'longitude': 2})
    gp._update_file_location('/tmp/a.png', {'latitude': 1, 'longitude': 2})
    gp._update_file_location('/tmp/a.nef', {'latitude': 1, 'longitude': 2})
    assert calls == [('image', '/tmp/a.jpg'), ('image', '/tmp/a.png'),
                     ('raw', '/tmp/a.nef')]


def test_geo_tab_instructions_are_image_only():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    src = open(os.path.join(root, 'ui', 'geo_tab.py'),
               encoding='utf-8').read()
    literals = set()

    def collect(path):
        tree = ast.parse(open(path, encoding='utf-8').read())
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == '_'
                    and node.args and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)):
                literals.add(node.args[0].value)

    collect(os.path.join(root, 'ui', 'geo_tab.py'))
    assert '=== 图像地理位置信息处理工具使用说明 ===' in literals
    assert any('不处理音频、视频文件' in s for s in literals)
    assert not any('图像及视频' in s for s in literals)
    assert not any('.mov, .mp4' in s for s in literals)
    # 新文案键在全部语言包中存在且非空
    import json
    for lang in ('zh', 'en', 'es', 'fr', 'ru', 'ar'):
        data = json.load(open(
            os.path.join(root, 'locales', lang + '.json'),
            encoding='utf-8'))
        for s in literals:
            assert s in data and data[s], (lang, s)
