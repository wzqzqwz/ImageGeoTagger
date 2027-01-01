"""多语言支持引擎"""

import json
import locale
import os
import sys
import tempfile

from utils.app_paths import app_data_dir

_TRANSLATIONS = {}
_CURRENT_LANG = 'zh'

_LANG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'locales')

# 用户手动选择的语言偏好持久化文件（与日志同目录）。
# 路径按需解析：不在模块导入期固化 app_data_dir()，运行时/测试修改
# IMAGE_TAGGER_DATA_DIR 后才能立即生效。
def _lang_config_path():
    return os.path.join(app_data_dir(), 'lang.json')

_SUPPORTED = {
    'zh': '中文',
    'en': 'English',
    'fr': 'Français',
    'ru': 'Русский',
    'es': 'Español',
    'ar': 'العربية',
}

def _parse_apple_languages_output(stdout):
    """解析 ``defaults read -g AppleLanguages`` 输出的候选项列表。

    OpenStep 文本格式只给含连字符/特殊字符的字符串加双引号（如 ``"zh-Hans-CN"``），
    纯语言码 ``fr``/``en``/``es`` 通常**不带引号**；不能用只匹配引号的正则，
    应按括号内逗号分隔后逐项去引号与空白，空项跳过。
    """
    body = (stdout or '').strip()
    if body.startswith('(') and body.endswith(')'):
        body = body[1:-1]
    candidates = []
    for part in body.split(','):
        item = part.strip().strip('"').strip()
        if item and item not in ('(', ')'):
            candidates.append(item)
    return candidates


def _detect_system_lang():
    """检测系统语言，返回语言代码

    优先使用 locale 检测；Windows 上 locale 返回值是
    'Chinese (Simplified)_China' 这类格式，无法直接匹配语言码，
    改用 GetUserDefaultUILanguage 获取真实的系统 UI 语言。
    """
    try:
        code = locale.getlocale()[0]
        if code:
            code = code.split('_')[0].lower()
            if code in _SUPPORTED:
                return code
    except Exception:
        pass
    if sys.platform == 'win32':
        try:
            import ctypes
            lcid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            name = locale.windows_locale.get(lcid)
            if name:
                code = name.split('_')[0].lower()
                if code in _SUPPORTED:
                    return code
        except Exception:
            pass
    elif sys.platform == 'darwin':
        # macOS：GUI 应用通常无 LANG 环境变量、locale 未初始化，
        # 用 defaults read -g AppleLanguages 读取系统首选语言
        # （输出形如 ( "zh-Hans-CN", "en-CN" )，按偏好顺序遍历全部候选，
        # 取首个受支持语言，跳过不支持的语言如 de-DE/ja-JP）。
        try:
            import subprocess
            out = subprocess.run(
                ['defaults', 'read', '-g', 'AppleLanguages'],
                capture_output=True, text=True, timeout=3, errors='replace',
                stdin=subprocess.DEVNULL)
            if out.returncode == 0:
                for candidate in _parse_apple_languages_output(out.stdout):
                    lang = (candidate.split('-')[0].split('_')[0]).lower()
                    if lang in _SUPPORTED:
                        return lang
        except Exception:
            pass
    # Linux/macOS 兜底：locale 相关环境变量
    # 优先级参照 POSIX/glibc：LC_ALL > LC_MESSAGES > LANG，另兼容 LANGUAGE 列表
    # （如 zh_CN.UTF-8 / zh_CN@euro / zh-CN / "zh_CN:en_US"）
    for var in ('LC_ALL', 'LC_MESSAGES', 'LANG', 'LANGUAGE'):
        try:
            env = os.environ.get(var, '')
        except Exception:
            env = ''
        for item in env.split(':'):
            code = (item.split('.')[0].split('@')[0]
                    .split('_')[0].split('-')[0].strip().lower())
            if code in _SUPPORTED:
                return code
    return 'en'

def _load_saved_lang():
    """读取用户保存的语言偏好，无偏好/损坏时返回 None"""
    try:
        with open(_lang_config_path(), 'r', encoding='utf-8') as f:
            data = json.load(f)
            code = data.get('lang')
            if code in _SUPPORTED:
                return code
    except Exception:
        pass
    return None


def _save_lang(lang_code):
    """持久化用户选择的语言（同目录临时文件 + os.replace 原子替换）"""
    tmp_path = None
    try:
        path = _lang_config_path()
        dirpath = os.path.dirname(path)
        os.makedirs(dirpath, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix='.lang_', suffix='.tmp', dir=dirpath)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump({'lang': lang_code}, f)
        os.replace(tmp_path, path)
        tmp_path = None
    except Exception:
        pass
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _read_lang_dict(lang_code):
    """读取指定语言包 JSON 为字典；失败或为空/非字典时返回 None。"""
    filepath = os.path.join(_LANG_DIR, f'{lang_code}.json')
    try:
        with open(filepath, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) and data else None
    except Exception:
        return None


def _warn_lang_load_failed(lang_code):
    filepath = os.path.join(_LANG_DIR, f'{lang_code}.json')
    # PyInstaller windowed 打包（console=False）下 sys.stderr 为 None，
    # print 会抛 AttributeError 打穿降级路径，必须防护
    try:
        print(f"Warning: Failed to load language file: {filepath}", file=sys.stderr)
    except Exception:
        pass


def load_lang(lang_code=None):
    """加载指定语言包，None 则优先读用户偏好、再自动检测系统语言。

    ``_CURRENT_LANG`` 始终与实际装入的 ``_TRANSLATIONS`` 一致：仅当目标语言包
    真正读取成功才切换语言码；加载失败时保留当前可用翻译与原语言码（首次无可用
    翻译才回退中文包并把语言码同步为 ``zh``），避免菜单显示语言与界面文案错位。
    """
    global _TRANSLATIONS, _CURRENT_LANG
    if lang_code is None:
        lang_code = _load_saved_lang() or _detect_system_lang()
    target = lang_code if lang_code in _SUPPORTED else 'zh'
    loaded = _read_lang_dict(target)
    if loaded is not None:
        _TRANSLATIONS = loaded
        _CURRENT_LANG = target
        return
    _warn_lang_load_failed(target)
    if _TRANSLATIONS:
        # 已有可用翻译：保持 _CURRENT_LANG 与现有翻译不动
        return
    # 一份翻译都没有（如首次启动即遇到损坏的语言包）：回退中文包
    if target != 'zh':
        zh_loaded = _read_lang_dict('zh')
        if zh_loaded is not None:
            _TRANSLATIONS = zh_loaded
            _CURRENT_LANG = 'zh'
            return
    _CURRENT_LANG = target

def set_language(lang_code):
    """手动切换语言并持久化"""
    load_lang(lang_code)
    _save_lang(_CURRENT_LANG)

def get_language():
    """返回当前语言代码"""
    return _CURRENT_LANG

def get_language_name():
    """返回当前语言显示名"""
    return _SUPPORTED.get(_CURRENT_LANG, _CURRENT_LANG)

def get_supported_languages():
    """返回 {code: name} 字典"""
    return dict(_SUPPORTED)

def _(text):
    """翻译函数，找不到翻译则返回原文"""
    return _TRANSLATIONS.get(text, text)


def is_translation_value(text):
    """判断文本是否恰好为当前语言包中的某条译文。

    供识别「已本地化短消息」使用（如 en/fr/es 下纯 ASCII 的失败原因），
    避免仅凭字符集判断把英文/西文本地化文案当成原始英文错误吞掉。
    """
    if not text:
        return False
    try:
        return text in _TRANSLATIONS.values()
    except Exception:
        return False
