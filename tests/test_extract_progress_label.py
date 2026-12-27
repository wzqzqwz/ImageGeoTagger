"""提取图像信息阶段的状态栏文案应为「提取进度」，与位置匹配阶段的「迭代」区分。"""
import json
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LANGS = ['zh', 'en', 'fr', 'es', 'ar', 'ru']


def _read(path):
    with open(path, encoding='utf-8') as f:
        return f.read()


def test_geo_tab_uses_extract_progress_label():
    src = _read(os.path.join(ROOT, 'ui', 'geo_tab.py'))
    assert '迭代进度' not in src
    assert src.count('_("提取进度: 0/0")') == 1
    assert src.count('_("提取进度: ")') == 2
    # 位置匹配阶段的多轮迭代文案保持不变
    assert '_("迭代 ") + str(i)' in src


def test_extract_progress_keys_in_all_locales():
    for lang in LANGS:
        data = json.loads(_read(os.path.join(ROOT, 'locales', lang + '.json')))
        assert '迭代进度: 0/0' not in data
        assert '迭代进度: ' not in data
        assert data['提取进度: 0/0'].startswith(('提取进度', 'Extraction', 'Progression', 'Progreso', 'تقدم', 'Прогресс'))
        assert data['提取进度: '].strip() != ''
        assert data['提取进度: '] + '1/2' == data['提取进度: 0/0'].replace('0/0', '1/2')
