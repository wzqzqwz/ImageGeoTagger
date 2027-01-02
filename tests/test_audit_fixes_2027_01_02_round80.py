"""第八十轮回归测试：测试代码不得改写真实全局偏好（系统语言）。

背景：round76 的 ``test_r76_macos_apple_languages_real_defaults_end_to_end``
为验证真实 ``defaults`` 端到端读取，用假 ``HOME`` 执行了
``defaults write -g AppleLanguages -array fr en zh-Hans-CN``。macOS 的
``defaults`` 经 cfprefsd（XPC）读写，**不尊重 HOME 环境变量**，结果把宿主机
用户的真实全局首选语言改成了 (fr, en, zh-Hans-CN)，导致系统级界面（苹果菜单、
系统设置等）变成法语。本文件用静态 AST 扫描守护 tests/ 下所有测试，禁止任何
子进程调用对 ``-g`` / ``-globalDomain`` 执行 ``defaults write``。
"""

import ast
import os
import sys

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))

_SUBPROCESS_CALLS = {
    'run', 'Popen', 'call', 'check_call', 'check_output',
    'getoutput', 'getstatusoutput',
}
# 仅子进程 argv 中出现即视为「写全局偏好」的组合
_GLOBAL_DOMAIN_FLAGS = {'-g', '-globalDomain', 'NSGlobalDomain'}
_WRITE_VERBS = {'write', 'delete', 'rename', 'import'}


def _iter_subprocess_invocations(tree):
    """产出 (lineno, argv_literal_list, string_literals)。"""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_sub = (
            isinstance(func, ast.Attribute)
            and func.attr in _SUBPROCESS_CALLS
            and isinstance(func.value, ast.Name)
            and func.value.id == 'subprocess'
        )
        is_os_system = (
            isinstance(func, ast.Attribute)
            and func.attr in {'system', 'popen', 'spawnlp', 'spawnl'}
            and isinstance(func.value, ast.Name)
            and func.value.id == 'os'
        )
        if not (is_sub or is_os_system):
            continue
        argv_node = None
        if node.args:
            argv_node = node.args[0]
        for kw in node.keywords:
            if kw.arg in {'args', 'command', 'cmd'}:
                argv_node = kw.value
        items = []
        if isinstance(argv_node, (ast.List, ast.Tuple)):
            items = [
                elt.value for elt in argv_node.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
            ]
        strings = [
            n.value for n in ast.walk(node)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
        ]
        yield node.lineno, items, strings


def _find_global_defaults_writes(source):
    findings = []
    tree = ast.parse(source)
    for lineno, items, strings in _iter_subprocess_invocations(tree):
        argv_text = ' '.join(items)
        all_text = ' '.join(strings)
        if 'defaults' not in all_text:
            continue
        # 情况 1：参数列表字面量里同时出现 defaults + 写动词 + 全局域标记
        if items and items[0] == 'defaults':
            has_write = any(tok in _WRITE_VERBS for tok in items)
            has_global = any(tok in _GLOBAL_DOMAIN_FLAGS for tok in items)
            if has_write and has_global:
                findings.append((lineno, argv_text or all_text))
            continue
        # 情况 2：shell 字符串形式 "defaults write -g ..."
        if 'defaults' in all_text and any(v in all_text for v in _WRITE_VERBS):
            if any(f in all_text for f in _GLOBAL_DOMAIN_FLAGS):
                findings.append((lineno, all_text))
    return findings


def test_r80_no_test_writes_real_global_defaults():
    offenders = []
    for name in sorted(os.listdir(TESTS_DIR)):
        if not name.endswith('.py'):
            continue
        path = os.path.join(TESTS_DIR, name)
        with open(path, 'r', encoding='utf-8') as f:
            source = f.read()
        try:
            findings = _find_global_defaults_writes(source)
        except SyntaxError as exc:  # 语法错误交给其他测试处理
            offenders.append((name, f'syntax-error: {exc}'))
            continue
        for lineno, text in findings:
            offenders.append((name, f'{lineno}: {text[:160]}'))
    assert not offenders, (
        '测试不得对全局域执行 defaults write/delete（macOS defaults 不尊重 HOME，'
        '会改写宿主机真实偏好）：\n' + '\n'.join(f'{n} {t}' for n, t in offenders))


def test_r80_round76_apple_languages_test_is_read_only():
    path = os.path.join(TESTS_DIR, 'test_audit_fixes_2027_01_02_round76.py')
    with open(path, 'r', encoding='utf-8') as f:
        source = f.read()
    assert 'def test_r76_macos_apple_languages_real_defaults_read_only' in source
    assert _find_global_defaults_writes(source) == []
    # 确保测试里不再出现写 -g AppleLanguages 的字面量调用
    tree = ast.parse(source)
    for _lineno, items, strings in _iter_subprocess_invocations(tree):
        if items[:1] == ['defaults']:
            assert not any(tok in _WRITE_VERBS for tok in items), items
        if 'AppleLanguages' in ' '.join(strings) and any(
                v in ' '.join(strings) for v in _WRITE_VERBS):
            assert '-g' not in items


def test_r80_guard_detects_synthetic_global_write():
    bad_list = (
        "import subprocess\n"
        "subprocess.run(['defaults', 'write', '-g', 'AppleLanguages',"
        " '-array', 'fr'], stdin=subprocess.DEVNULL)\n"
    )
    bad_shell = (
        "import subprocess\n"
        "subprocess.run('defaults write -g AppleLanguages -array fr',"
        " shell=True, stdin=subprocess.DEVNULL)\n"
    )
    safe_read = (
        "import subprocess\n"
        "subprocess.run(['defaults', 'read', '-g', 'AppleLanguages'],"
        " stdin=subprocess.DEVNULL)\n"
    )
    assert _find_global_defaults_writes(bad_list)
    assert _find_global_defaults_writes(bad_shell)
    assert not _find_global_defaults_writes(safe_read)


def test_r80_i18n_parse_handles_quoted_and_unquoted_tokens():
    from utils import i18n
    out = '(\n    fr,\n    en,\n    "zh-Hans-CN"\n)\n'
    assert i18n._parse_apple_languages_output(out) == ['fr', 'en', 'zh-Hans-CN']


if sys.platform == 'darwin':
    import subprocess
    import pytest
    from utils import i18n

    @pytest.mark.skipif(sys.platform != 'darwin', reason='真实 defaults 仅 macOS 可用')
    def test_r80_real_defaults_read_is_supported_language(monkeypatch):
        """只读检查：真实系统首选语言应能被识别为受支持语言。"""
        monkeypatch.setattr(i18n.locale, 'getlocale', lambda *a, **k: (None, None))
        for var in ('LC_ALL', 'LC_MESSAGES', 'LANG', 'LANGUAGE'):
            monkeypatch.delenv(var, raising=False)
        r = subprocess.run(
            ['defaults', 'read', '-g', 'AppleLanguages'],
            capture_output=True, text=True, timeout=10,
            stdin=subprocess.DEVNULL)
        assert r.returncode == 0, r.stderr
        assert i18n._detect_system_lang() in {'zh', 'en', 'fr', 'ru', 'es', 'ar'}
