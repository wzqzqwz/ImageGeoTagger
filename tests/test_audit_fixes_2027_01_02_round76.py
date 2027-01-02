"""第七十六轮全面审核问题修复回归测试

覆盖审核报告_2027-01-02_第七十六轮.md 中确认的问题与采纳的低风险观察项：
- A76-1：第 75 轮 3 个新增测试缺跨平台守卫/缺 pkgutil mock，在 Windows/Ubuntu CI 必失败；
- A76-2：macOS AppleLanguages 解析漏掉无引号纯语言码（fr/en 等），错判系统首选语言；
- A76-3：_coerce_failure_error 不识别 Windows [WinError N] 字符串，权限/磁盘满/占用
  全部退化为通用「写入失败」；
- A76-4：阿语 ' 到 ' 与时长单位译文缺首尾空格，拼接后数字与词粘连；
- A76-5：幻灯片 ExifTool 内嵌预览直传 argv 绕过 Windows UTF-8 -@ 参数文件通道；
- A76-6：README 与 scan_result_service 模块 docstring 仍描述过时实现；
- O1（采纳）：load_lang 失败时 _CURRENT_LANG 与实际翻译错位且持久化错误语言；
- O4（部分采纳）：_validate_new_filename Windows 未拦控制字符与 CONIN$/CONOUT$。

测试跨平台约束：任何真实 subprocess 调用均显式 stdin=subprocess.DEVNULL 且不依赖
未 mock 的平台工具；弹窗相关调用一律 mock；messagebox 全部 mock。
"""

import ast
import importlib.util
import json
import os
import subprocess
import sys
import types
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

import ui.date_tab as dt_mod
import ui.dialogs as dialogs_mod
import ui.slideshow as ss
import services.export_service as es
import services.scan_result_service as srs
import utils.exif_utils as eu
import utils.i18n as i18n

ROOT = Path(__file__).resolve().parent.parent


def _load_round75_module():
    spec = importlib.util.spec_from_file_location(
        '_round75_test_for_r76',
        str(ROOT / 'tests' / 'test_audit_fixes_2027_01_02_round75.py'))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _load_fake_exiftool_smoke():
    spec = importlib.util.spec_from_file_location(
        '_smoke_for_r76', str(ROOT / 'scripts' / 'smoke_packaged_app.py'))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _lang_val(lang, key):
    data = json.loads(
        (ROOT / 'locales' / f'{lang}.json').read_text(encoding='utf-8'))
    return data[key]


# ---------------------------------------------------------------------------
# A76-1：第 75 轮新增测试的跨平台守卫与 pkgutil mock
# ---------------------------------------------------------------------------

def _func_def(source_text, name):
    tree = ast.parse(source_text)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f'function {name} not found')


def _has_windows_skipif(func_node):
    ns = {
        'os': types.SimpleNamespace(name='nt'),
        'sys': types.SimpleNamespace(platform='win32'),
        'pytest': pytest,
    }
    for dec in func_node.decorator_list:
        if isinstance(dec, ast.Call) and ast.unparse(dec.func) == 'pytest.mark.skipif':
            cond = compile(ast.Expression(body=dec.args[0]), '<skipif>', 'eval')
            if eval(cond, dict(ns)):
                return True
    return False


@pytest.mark.parametrize('func_name', [
    'test_linux_open_file_stderr_not_pipe_and_survives_background_grandchild',
    'test_smoke_check_bundled_exiftool_requires_bundled_perl',
])
def test_r76_round75_posix_shell_tests_are_guarded_on_windows(func_name):
    src = (ROOT / 'tests' / 'test_audit_fixes_2027_01_02_round75.py').read_text(
        encoding='utf-8')
    fn = _func_def(src, func_name)
    assert _has_windows_skipif(fn), (
        f'{func_name} 缺少在 Windows 下生效的 pytest.mark.skipif 守卫')


def test_r76_round75_pkg_verifier_test_mocks_pkgutil_which():
    src = (ROOT / 'tests' / 'test_audit_fixes_2027_01_02_round75.py').read_text(
        encoding='utf-8')
    fn = _func_def(src, 'test_pkg_verifier_expands_and_checks_payload')
    seg = ast.get_source_segment(src, fn) or ''
    assert 'pkgutil' in seg and 'shutil' in seg and 'which' in seg, (
        'test_pkg_verifier_expands_and_checks_payload 未 mock shutil.which(pkgutil)')


def test_r76_pkg_verifier_rejects_missing_pkgutil_and_accepts_mocked_expand(
        tmp_path, monkeypatch):
    bcp_spec = importlib.util.spec_from_file_location(
        '_bcp_r76_verify', str(ROOT / 'scripts' / 'build_cross_platform.py'))
    mod = importlib.util.module_from_spec(bcp_spec)
    bcp_spec.loader.exec_module(mod)
    r75 = _load_round75_module()

    app_dir = tmp_path / 'fake_app' / 'ImageGeoTagger.app'
    r75._make_fake_app_tree(str(app_dir), minos='11.0', marker=True)
    pkg_path = tmp_path / 'sample.pkg'
    pkg_path.write_bytes(b'xar!fake')
    def fake_expand_to(_pkg, dest):
        import shutil as _sh
        _sh.copytree(app_dir, Path(dest) / 'Payload' / 'ImageGeoTagger.app')

    monkeypatch.setattr(mod, '_expand_macos_pkg', fake_expand_to)
    # 1) 无 pkgutil 时明确拒绝
    monkeypatch.setattr(mod.shutil, 'which', lambda name: None)
    with pytest.raises(Exception):
        mod._verify_macos_pkg_bundled_perl(str(pkg_path))

    # 2) 有 pkgutil（模拟其它平台 patched which）且展开成功时通过
    real_which = mod.shutil.which
    monkeypatch.setattr(
        mod.shutil, 'which',
        lambda name: '/usr/sbin/pkgutil' if name == 'pkgutil' else real_which(name))
    mod._verify_macos_pkg_bundled_perl(str(pkg_path))


def test_r76_smoke_check_bundled_exiftool_logic_is_cross_platform_with_mock(
        tmp_path, monkeypatch):
    """纯 mock 版检查：不执行 shell 脚本，在 Windows CI 也能验证参数与清理 PATH 逻辑"""
    smoke = _load_fake_exiftool_smoke()
    mei = tmp_path / '_MEI999'
    ex_dir = mei / 'exiftool'
    perl_dir = ex_dir / 'perl' / 'bin'
    perl_dir.mkdir(parents=True)
    found = ex_dir / 'exiftool'
    perl_bin = perl_dir / 'perl'
    found.write_bytes(b'perl-script-placeholder')
    perl_bin.write_bytes(b'perl-placeholder')
    monkeypatch.setattr(smoke.os, 'access', lambda p, m: True)
    monkeypatch.setenv('PERL5LIB', '/host/perl/lib')
    monkeypatch.setenv('PERL5OPT', '-Mhost')

    captured = {}

    def fake_run(cmd, **kw):
        env = kw.get('env') or {}
        captured['cmd'] = list(cmd)
        captured['kw'] = dict(kw)
        captured['path_listing'] = os.listdir(env['PATH'])
        captured['perl_lib'] = env.get('PERL5LIB')
        captured['perl_opt'] = env.get('PERL5OPT')
        return subprocess.CompletedProcess(cmd, 0, stdout='13.68\n', stderr='')

    monkeypatch.setattr(smoke.subprocess, 'run', fake_run)
    ver = smoke._check_bundled_exiftool([str(mei)], require_bundled_perl=True)
    assert ver == '13.68'
    assert captured['cmd'] == [str(perl_bin), str(found), '-ver']
    assert captured['kw']['stdin'] is subprocess.DEVNULL
    assert captured['path_listing'] == []  # PATH 指向空临时目录
    assert captured['perl_lib'] is None and captured['perl_opt'] is None


# ---------------------------------------------------------------------------
# A76-2：macOS AppleLanguages 无引号纯语言码解析
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('stdout,expected', [
    ('(\n    fr,\n    en,\n    "zh-Hans-CN"\n)\n', 'fr'),
    ('(\n    fr,\n    en\n)\n', 'fr'),
    ('(\n    de,\n    es,\n    "en-US"\n)\n', 'es'),
    ('(\n    "zh-Hans-CN", en\n)\n', 'zh'),
    ('(\n    ru_RU,\n    "en-US"\n)\n', 'ru'),
    ('(\n)\n', 'en'),  # 空列表回退默认英文而不抛异常
])
def test_r76_macos_apple_languages_handles_unquoted_tokens(
        stdout, expected, monkeypatch):
    monkeypatch.setattr(i18n.locale, 'getlocale', lambda *a, **k: (None, None))
    monkeypatch.setattr(i18n.sys, 'platform', 'darwin')
    for var in ('LC_ALL', 'LC_MESSAGES', 'LANG', 'LANGUAGE'):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(
        subprocess, 'run',
        lambda *a, **k: types.SimpleNamespace(returncode=0, stdout=stdout, stderr=''))
    assert i18n._detect_system_lang() == expected


@pytest.mark.skipif(sys.platform != 'darwin', reason='真实 defaults 仅 macOS 可用')
def test_r76_macos_apple_languages_real_defaults_read_only(monkeypatch):
    """只读调用真实 ``defaults read -g AppleLanguages``，验证端到端首选语言识别。

    严禁在测试里执行真实 ``defaults write -g``：macOS 的 ``defaults`` 经
    cfprefsd（XPC）读写，**不尊重 HOME 环境变量**，伪造 ``HOME`` 仍会改写
    当前用户真实的全局偏好。此前用假 HOME 写 ``-g AppleLanguages`` 的用例
    曾把宿主机系统首选语言改成 (fr, en, zh-Hans-CN)，故这里只允许只读查询。
    """
    monkeypatch.setattr(i18n.locale, 'getlocale', lambda *a, **k: (None, None))
    for var in ('LC_ALL', 'LC_MESSAGES', 'LANG', 'LANGUAGE'):
        monkeypatch.delenv(var, raising=False)
    r = subprocess.run(
        ['defaults', 'read', '-g', 'AppleLanguages'],
        capture_output=True, text=True, timeout=10,
        stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stderr
    candidates = i18n._parse_apple_languages_output(r.stdout)
    supported = ('zh', 'en', 'fr', 'ru', 'es', 'ar')
    expected = 'en'
    for candidate in candidates:
        code = candidate.split('-')[0].split('_')[0].lower()
        if code in supported:
            expected = code
            break
    assert i18n._detect_system_lang() == expected


# ---------------------------------------------------------------------------
# A76-3：Windows [WinError N] 删除失败原因分类（6 语言）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('lang', ['zh', 'en', 'fr', 'ru', 'es', 'ar'])
def test_r76_delete_failure_winerror_strings_classified_in_all_languages(lang):
    prev = i18n.get_language()
    try:
        i18n.load_lang(lang)
        # file_path 用正斜杠形式（POSIX 与 Windows ntpath 均识别为分隔符），
        # 错误字符串内部保留真实 Windows 反斜杠格式模拟系统 str(e)
        rows = [
            ('C:/Users/alice/secret/IMG_1.jpg',
             "[WinError 5] Access is denied: 'C:\\Users\\alice\\secret\\IMG_1.jpg'",
             '没有写入权限'),
            ('D:/pics/IMG_2.jpg',
             "[WinError 112] There is not enough space on the disk: 'D:\\pics\\IMG_2.jpg'",
             '磁盘空间不足'),
            ('C:/pics/IMG_3.jpg',
             "[WinError 32] 另一个程序正在使用此文件，进程无法访问。: 'C:\\pics\\IMG_3.jpg'",
             '文件正被其他程序占用，请关闭后重试'),
            ('C:/pics/IMG_4.jpg',
             "[WinError 2] The system cannot find the file specified: 'C:\\pics\\IMG_4.jpg'",
             None),  # 文件缺失：不显示原始路径
        ]
        lines = dialogs_mod.format_delete_failure_lines(
            [(p, err) for p, err, _key in rows], limit=10)
        assert len(lines) == 4
        for idx, (p, _err, key) in enumerate(rows):
            expected_base = os.path.basename(p)
            assert lines[idx].startswith(expected_base + ' - ')
            for bad in ('WinError', 'Errno', 'alice', 'C:\\'):
                assert bad not in lines[idx]
            if key is not None:
                assert _lang_val(lang, key) in lines[idx]
            else:
                assert lines[idx] != f'{expected_base} - '
    finally:
        i18n.load_lang(prev)


# ---------------------------------------------------------------------------
# A76-4：阿语拼接空格（第七十九轮新增 7 个原生应用菜单键后共 629）
# ---------------------------------------------------------------------------

def test_r76_arabic_separator_and_duration_spacing_in_real_output():
    ar_data = json.loads((ROOT / 'locales' / 'ar.json').read_text(encoding='utf-8'))
    assert len(ar_data) == 629
    assert ar_data[' 到 '].endswith(' ') and ar_data[' 到 '].startswith(' ')
    for k in (' 天 ', ' 小时 ', ' 分钟'):
        assert ar_data[k].startswith(' '), f'{k} 缺少前导空格'

    prev = i18n.get_language()
    try:
        i18n.load_lang('ar')
        pts = [
            {'datetime': '2024-01-01T10:00:00',
             'latitude': 30.0, 'longitude': 120.0, 'altitude': 50.0},
            {'datetime': '2024-01-03T13:04:00',
             'latitude': 40.0, 'longitude': 130.0, 'altitude': 80.0},
        ]
        stats = es.generate_statistics([], [], pts)
        # 时间跨度中的 到 两侧必须有空格
        assert ' إلى ' in stats
        # 时长 2 天 3 小时 4 分钟：每段数字与单位之间以及相邻段之间均有空格
        dur_label = ar_data['时长: '].strip()
        dur_line = next(ln for ln in stats.splitlines() if dur_label in ln)
        assert '2' in dur_line and '3' in dur_line and '4' in dur_line
        assert '2 ي ' in dur_line and '3 س ' in dur_line
    finally:
        i18n.load_lang(prev)


# ---------------------------------------------------------------------------
# A76-5：幻灯片 ExifTool 内嵌预览在 Windows 走 UTF-8 -@ 参数文件且保留二进制
# ---------------------------------------------------------------------------

class _OSProxy:
    """只覆盖 name='nt' 而不污染全局 os 模块，避免 tempfile 走错分支"""
    def __init__(self, real_os, name):
        self._real_os = real_os
        self.name = name

    def __getattr__(self, attr):
        return getattr(self._real_os, attr)


def test_r76_run_exiftool_binary_windows_utf8_argfile_and_binary_stdout(monkeypatch):
    assert hasattr(eu, 'run_exiftool_binary'), '缺少二进制专用 run_exiftool_binary 入口'
    proxy = _OSProxy(os, 'nt')
    monkeypatch.setattr(eu, 'os', proxy)
    monkeypatch.setattr(eu, 'get_bundled_perl', lambda tool=None: None)

    seen = {}
    path_arg = r'C:\照片\日本語_中文🌄.jpg'

    def fake_run(cmd, **kw):
        seen['cmd'] = list(cmd)
        seen['kw'] = dict(kw)
        assert '-charset' in cmd and 'filename=utf8' in cmd
        assert cmd.index('filename=utf8') < cmd.index('-@')
        argfile = cmd[cmd.index('-@') + 1]
        seen['argfile'] = argfile
        seen['argfile_text'] = Path(argfile).read_text(encoding='utf-8')
        assert Path(argfile).is_file()
        assert 'text' not in kw or not kw['text']
        assert 'encoding' not in kw
        assert kw.get('stdin') is subprocess.DEVNULL
        return subprocess.CompletedProcess(cmd, 0, stdout=b'\xff\xd8binary', stderr=b'')

    monkeypatch.setattr(eu.subprocess, 'run', fake_run)
    cp = eu.run_exiftool_binary(
        '/fake/exiftool', ['-b', '-JpgFromRaw', path_arg], timeout=17)
    assert cp.stdout == b'\xff\xd8binary'
    assert isinstance(cp.stdout, bytes)
    lines = seen['argfile_text'].splitlines()
    assert lines == ['-b', '-JpgFromRaw', path_arg]
    assert not Path(seen['argfile']).exists(), '临时参数文件必须在 finally 中清理'


def test_r76_slideshow_preview_uses_binary_helper(monkeypatch, tmp_path):
    img_buf = BytesIO()
    Image.new('RGB', (32, 24), (10, 20, 30)).save(img_buf, format='JPEG')
    jpeg_bytes = img_buf.getvalue()

    monkeypatch.setattr(ss, 'get_exiftool_cached', lambda: (True, '/fake/exiftool'))
    monkeypatch.setattr(ss, '_PREVIEW_TAG_ORDER', ('JpgFromRaw',))
    calls = []

    def fake_binary(tool, args, timeout):
        calls.append((tool, list(args), timeout))
        return subprocess.CompletedProcess(args, 0, stdout=jpeg_bytes, stderr=b'')

    monkeypatch.setattr(ss, 'run_exiftool_binary', fake_binary)
    src_path = str(tmp_path / '测试_日本語.NEF')
    im = ss._decode_via_exiftool_preview(src_path, 100, 100)
    assert im.size == (32, 24)
    assert len(calls) == 1
    assert calls[0][1][0] == '-b' and calls[0][1][1] == '-JpgFromRaw'
    assert calls[0][1][2] == eu._exiftool_path_arg(src_path)


# ---------------------------------------------------------------------------
# A76-6：文档与模块 docstring 同步
# ---------------------------------------------------------------------------

def test_r76_readme_and_module_docstring_consistent_with_implementation():
    raw = (ROOT / 'README.md').read_bytes()
    assert raw.startswith(b'\xef\xbb\xbf'), 'README UTF-8 BOM 必须保留'
    text = raw.decode('utf-8-sig')
    line184 = next(ln for ln in text.splitlines()
                   if '一键全平台打包（一次出' in ln)
    assert '默认 30' not in line184
    assert '默认 45' in line184
    assert 'CI 打出的 macOS 包内置 Homebrew ExifTool 并用系统 Perl' not in line184
    assert '内置 Perl' in line184

    doc = srs.__doc__ or ''
    assert '仅后台按目录一次 listdir' not in doc
    assert 'provisional' in doc or '临时预览索引' in doc or '临时索引' in doc


# ---------------------------------------------------------------------------
# O1（采纳）：load_lang 失败时状态一致 + _save_lang 原子写入
# ---------------------------------------------------------------------------

def test_r76_load_lang_failure_keeps_language_and_translations_consistent(
        tmp_path, monkeypatch):
    saved_path = tmp_path / 'lang.json'
    prev_translations = dict(i18n._TRANSLATIONS)
    prev_lang = i18n.get_language()
    try:
        # 已有英文翻译时加载不存在的 fr.json：语言码与实际文案都不能变成 fr
        i18n.load_lang('en')
        empty_dir = tmp_path / 'locales_missing'
        empty_dir.mkdir()
        monkeypatch.setattr(i18n, '_LANG_DIR', str(empty_dir))
        monkeypatch.setattr(
            i18n, '_lang_config_path', lambda: str(saved_path))
        i18n.load_lang('fr')
        assert i18n.get_language() == 'en'
        assert i18n._('文件不存在') != _lang_val('zh', '文件不存在')

        # set_language 失败回退时持久化的必须是实际生效语言而非失败的 fr
        i18n.set_language('fr')
        saved = json.loads(saved_path.read_text(encoding='utf-8'))
        assert saved['lang'] == i18n.get_language() == 'en'

        # 首次启动无旧翻译：临时目录仅放一份可用 zh.json、不放 fr.json，
        # 回退中文包后语言码必须同步为 zh
        import shutil as _sh
        real_locales = Path(__file__).resolve().parent.parent / 'locales'
        zh_only_dir = tmp_path / 'locales_zh_only'
        zh_only_dir.mkdir()
        _sh.copy2(real_locales / 'zh.json', zh_only_dir / 'zh.json')
        monkeypatch.setattr(i18n, '_LANG_DIR', str(zh_only_dir))
        i18n._TRANSLATIONS = {}
        i18n.load_lang('fr')
        assert i18n.get_language() == 'zh'
        assert i18n._('文件不存在') == _lang_val('zh', '文件不存在')
    finally:
        monkeypatch.setattr(i18n, '_LANG_DIR',
                            str(Path(__file__).resolve().parent.parent / 'locales'))
        i18n._TRANSLATIONS = prev_translations
        i18n._CURRENT_LANG = prev_lang


def test_r76_save_lang_is_atomic(tmp_path, monkeypatch):
    monkeypatch.setenv('IMAGE_TAGGER_DATA_DIR', str(tmp_path))
    replace_calls = []
    real_replace = os.replace

    def tracking_replace(src, dst):
        replace_calls.append((src, dst))
        # 替换前目标文件若存在也不能被破坏，且临时文件已完整写入合法 JSON
        data = json.loads(Path(src).read_text(encoding='utf-8'))
        assert data['lang'] == 'ru'
        real_replace(src, dst)

    monkeypatch.setattr(i18n.os, 'replace', tracking_replace)
    i18n._save_lang('ru')
    assert replace_calls, '_save_lang 应使用同目录临时文件 + os.replace 原子替换'
    assert json.loads((tmp_path / 'lang.json').read_text(encoding='utf-8'))['lang'] == 'ru'
    leftovers = [p.name for p in tmp_path.iterdir() if p.name != 'lang.json']
    assert leftovers == []


# ---------------------------------------------------------------------------
# O4（部分采纳）：Windows 文件名控制字符与 CONIN$/CONOUT$ 校验
# ---------------------------------------------------------------------------

def test_r76_windows_filename_control_chars_and_dos_device_names_rejected():
    for bad in ('bad\x01name.jpg', 'a\x00b.jpg', 'tab\tname.jpg',
                'CONIN$.jpg', 'CONOUT$.jpg', 'conin$', 'CONOUT$'):
        assert dt_mod._validate_new_filename(bad, system='Windows') != '', bad
    for good in ('正常照片_01.jpg', 'CONIN2.jpg', 'CONSOLE.log', 'photo.jpg'):
        assert dt_mod._validate_new_filename(good, system='Windows') == '', good
