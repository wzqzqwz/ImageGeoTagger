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
_OS_CALLS = {
    'system', 'popen', 'spawnlp', 'spawnl',
    # exec*/spawn* 全家族：同样可以拉起 defaults 进程写全局偏好
    'execl', 'execle', 'execlp', 'execlpe',
    'execv', 'execve', 'execvp', 'execvpe',
    'spawnle', 'spawnlpe', 'spawnv', 'spawnve', 'spawnvp', 'spawnvpe',
    'posix_spawn', 'posix_spawnp',
}
# 仅子进程 argv 中出现即视为「写全局偏好」的组合
_GLOBAL_DOMAIN_FLAGS = {'-g', '-globalDomain', 'NSGlobalDomain'}
_WRITE_VERBS = {'write', 'delete', 'rename', 'import'}


def _collect_aliases(tree):
    """收集 subprocess / os 的导入别名（import as 与 from ... import ... as）。"""
    aliases = {
        'subprocess_modules': set(),
        'subprocess_funcs': set(),
        'os_modules': set(),
        'os_funcs': set(),
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == 'subprocess':
                    aliases['subprocess_modules'].add(alias.asname or 'subprocess')
                elif alias.name == 'os':
                    aliases['os_modules'].add(alias.asname or 'os')
        elif isinstance(node, ast.ImportFrom):
            if node.module == 'subprocess':
                for alias in node.names:
                    if alias.name in _SUBPROCESS_CALLS:
                        aliases['subprocess_funcs'].add(alias.asname or alias.name)
            elif node.module == 'os':
                for alias in node.names:
                    if alias.name in _OS_CALLS:
                        aliases['os_funcs'].add(alias.asname or alias.name)
    return aliases


def _resolve_str(node, env):
    """把简单表达式解析为字符串常量（常量/变量/常量拼接/f-string）。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        val = env.get(node.id)
        if val is not None and val[0] == 'str':
            return val[1]
        return None
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            else:
                # 含占位符（FormattedValue）时保留字面量片段，用占位符拼回：
                # 只要字面量里出现 'defaults write -g' 即可被守卫识别，不因
                # 动态变量放弃整条 f-string（如 f'defaults write -g ... {lang}'）
                parts.append('{}')
        return ''.join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _resolve_str(node.left, env)
        right = _resolve_str(node.right, env)
        if left is not None and right is not None:
            return left + right
    return None


def _resolve_seq(node, env):
    """把参数表达式解析为字符串列表（字面量 list/tuple 或同作用域变量）。"""
    if isinstance(node, ast.Name):
        val = env.get(node.id)
        if val is not None and val[0] == 'seq':
            return list(val[1])
        return None
    if isinstance(node, (ast.List, ast.Tuple)):
        items = []
        for elt in node.elts:
            item = _resolve_str(elt, env)
            if item is not None:
                items.append(item)
        return items
    return None


def _collect_assignments(node, env):
    """收集同一作用域内简单变量对字符串/字符串列表的赋值（不进入嵌套函数/类）。"""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                         ast.ClassDef, ast.Lambda)):
        return
    if isinstance(node, ast.Assign):
        seq = _resolve_seq(node.value, env)
        if seq is not None:
            for target in node.targets:
                if isinstance(target, ast.Name):
                    env[target.id] = ('seq', list(seq))
            return
        sval = _resolve_str(node.value, env)
        if sval is not None:
            for target in node.targets:
                if isinstance(target, ast.Name):
                    env[target.id] = ('str', sval)
        return
    if isinstance(node, ast.AnnAssign) and node.value is not None:
        if isinstance(node.target, ast.Name):
            seq = _resolve_seq(node.value, env)
            if seq is not None:
                env[node.target.id] = ('seq', list(seq))
            else:
                sval = _resolve_str(node.value, env)
                if sval is not None:
                    env[node.target.id] = ('str', sval)
        return
    for child in ast.iter_child_nodes(node):
        _collect_assignments(child, env)


def _getattr_target(func):
    """解析 ``getattr(mod, 'attr')``：返回 (模块变量名, 属性名)，否则 (None, None)。"""
    if (isinstance(func, ast.Call)
            and isinstance(func.func, ast.Name)
            and func.func.id == 'getattr'
            and len(func.args) >= 2
            and isinstance(func.args[0], ast.Name)
            and isinstance(func.args[1], ast.Constant)
            and isinstance(func.args[1].value, str)):
        return func.args[0].id, func.args[1].value
    return None, None


def _is_subprocess_call(func, aliases):
    if isinstance(func, ast.Attribute):
        return (func.attr in _SUBPROCESS_CALLS
                and isinstance(func.value, ast.Name)
                and func.value.id in aliases['subprocess_modules'])
    if isinstance(func, ast.Name):
        return func.id in aliases['subprocess_funcs']
    mod_name, attr = _getattr_target(func)
    if mod_name is not None:
        return (mod_name in aliases['subprocess_modules']
                and attr in _SUBPROCESS_CALLS)
    return False


def _is_os_call(func, aliases):
    if isinstance(func, ast.Attribute):
        return (func.attr in _OS_CALLS
                and isinstance(func.value, ast.Name)
                and func.value.id in aliases['os_modules'])
    if isinstance(func, ast.Name):
        return func.id in aliases['os_funcs']
    mod_name, attr = _getattr_target(func)
    if mod_name is not None:
        return mod_name in aliases['os_modules'] and attr in _OS_CALLS
    return False


def _describe_call(node, env):
    argv_node = None
    if node.args:
        argv_node = node.args[0]
    for kw in node.keywords:
        if kw.arg in {'args', 'command', 'cmd'}:
            argv_node = kw.value
    items = []
    extra_strings = []
    if argv_node is not None:
        seq = _resolve_seq(argv_node, env)
        if seq is not None:
            items = seq
            extra_strings.extend(seq)
        else:
            sval = _resolve_str(argv_node, env)
            if sval is not None:
                extra_strings.append(sval)
    strings = [
        n.value for n in ast.walk(node)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]
    strings.extend(extra_strings)
    return node.lineno, items, strings


def _walk_scope(body, env, aliases):
    """按语句顺序处理作用域：先收集当前语句赋值，再检查该语句内的调用。

    顺序敏感使同一变量「先写后读」重赋值时首次调用按写值命中、而
    「先读后写（写值未被使用）」不会把先前的读调用误判为写调用。
    """
    local_env = dict(env)
    for stmt in body:
        _collect_assignments(stmt, local_env)
        yield from _walk_node(stmt, local_env, aliases)


def _walk_node(node, env, aliases):
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for dec in node.decorator_list:
            yield from _walk_node(dec, env, aliases)
        for default in list(node.args.defaults) + [
                d for d in node.args.kw_defaults if d is not None]:
            yield from _walk_node(default, env, aliases)
        yield from _walk_scope(node.body, env, aliases)
        return
    if isinstance(node, ast.Lambda):
        yield from _walk_node(node.body, env, aliases)
        return
    if isinstance(node, ast.ClassDef):
        for child in list(node.decorator_list) + list(node.bases):
            yield from _walk_node(child, env, aliases)
        yield from _walk_scope(node.body, env, aliases)
        return
    if isinstance(node, ast.Call) and (
            _is_subprocess_call(node.func, aliases)
            or _is_os_call(node.func, aliases)):
        yield _describe_call(node, env)
    for child in ast.iter_child_nodes(node):
        yield from _walk_node(child, env, aliases)


def _iter_subprocess_invocations(tree):
    """产出 (lineno, argv 字符串列表, 字符串常量)：识别导入别名与变量常量。"""
    aliases = _collect_aliases(tree)
    yield from _walk_scope(tree.body, {}, aliases)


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


def test_r80_guard_detects_aliased_and_variable_global_writes():
    cases = {
        'alias_subprocess': (
            "import subprocess as sp\n"
            "sp.run(['defaults', 'write', '-g', 'AppleLanguages',"
            " '-array', 'fr'])\n"),
        'from_import': (
            "from subprocess import run\n"
            "run(['defaults', 'write', '-g', 'AppleLanguages',"
            " '-array', 'fr'])\n"),
        'from_import_alias': (
            "from subprocess import Popen as pop\n"
            "pop(['defaults', 'delete', '-g', 'AppleLanguages'])\n"),
        'var_list_in_function': (
            "import subprocess\n"
            "def f():\n"
            "    cmd = ['defaults', 'write', '-g', 'AppleLanguages', 'fr']\n"
            "    subprocess.run(cmd, stdin=subprocess.DEVNULL)\n"),
        'var_string_shell': (
            "import subprocess\n"
            "cmd = 'defaults write -g AppleLanguages -array fr'\n"
            "subprocess.run(cmd, shell=True)\n"),
        'module_const_in_function': (
            "import subprocess\n"
            "CMD = ['defaults', 'write', '-g', 'AppleLanguages', 'fr']\n"
            "def f():\n"
            "    subprocess.run(CMD)\n"),
        'os_system_var': (
            "import os\n"
            "c = 'defaults write -g AppleLanguages -array fr'\n"
            "os.system(c)\n"),
        'os_alias_system': (
            "import os as o\n"
            "o.system('defaults write -g AppleLanguages -array fr')\n"),
        'from_os_system': (
            "from os import system\n"
            "system('defaults write -g AppleLanguages -array fr')\n"),
        'keyword_args': (
            "import subprocess as sp\n"
            "sp.run(args=['defaults', 'write', '-g', 'AppleLanguages', 'fr'])\n"),
        # 同作用域先写后读重赋值：旧实现只保留最后一次赋值会漏掉前面的写调用
        'write_then_read_reassigned': (
            "import subprocess\n"
            "cmd = ['defaults', 'write', '-g', 'AppleLanguages', 'fr']\n"
            "subprocess.run(cmd)\n"
            "cmd = ['defaults', 'read', '-g', 'AppleLanguages']\n"
            "subprocess.run(cmd)\n"),
        # os.exec*/spawn* 家族同样可执行 defaults write
        'os_execvp': (
            "import os\n"
            "os.execvp('defaults', ['defaults', 'write', '-g',"
            " 'AppleLanguages', 'fr'])\n"),
        'os_spawnvp': (
            "import os\n"
            "os.spawnvp(os.P_WAIT, 'defaults', ['defaults', 'write', '-g',"
            " 'AppleLanguages', 'fr'])\n"),
        'from_os_posix_spawn': (
            "from os import posix_spawn\n"
            "posix_spawn(None, 'defaults', [], {},"
            " ['defaults', 'write', '-g', 'AppleLanguages', 'fr'])\n"),
        # 含占位符的 f-string 变量（shell 字符串形式）
        'placeholder_fstring_var': (
            "import subprocess\n"
            "lang = 'fr'\n"
            "cmd = f'defaults write -g AppleLanguages -array {lang}'\n"
            "subprocess.run(cmd, shell=True)\n"),
        # getattr 动态取属性调用
        'getattr_subprocess_run': (
            "import subprocess\n"
            "getattr(subprocess, 'run')(['defaults', 'write', '-g',"
            " 'AppleLanguages', 'fr'])\n"),
        'getattr_os_system': (
            "import os\n"
            "getattr(os, 'system')('defaults write -g AppleLanguages -array fr')\n"),
    }
    for name, source in cases.items():
        assert _find_global_defaults_writes(source), name


def test_r80_guard_allows_aliased_and_variable_reads():
    safe_cases = {
        'alias_read': (
            "import subprocess as sp\n"
            "sp.run(['defaults', 'read', '-g', 'AppleLanguages'])\n"),
        'var_read': (
            "import subprocess\n"
            "cmd = ['defaults', 'read', '-g', 'AppleLanguages']\n"
            "subprocess.run(cmd)\n"),
        'os_system_read': (
            "import os\n"
            "os.system('defaults read -g AppleLanguages')\n"),
        'global_write_without_global_domain': (
            "import subprocess\n"
            "subprocess.run(['defaults', 'write', 'com.example.app', 'k', 'v'])\n"),
        # 读值先被使用，之后变量被重赋为写值但未再传给子进程：不应误报
        'read_then_unused_write_reassign': (
            "import subprocess\n"
            "cmd = ['defaults', 'read', '-g', 'AppleLanguages']\n"
            "subprocess.run(cmd)\n"
            "cmd = ['defaults', 'write', '-g', 'AppleLanguages', 'fr']\n"),
        # 含占位符的 f-string 只读命令不应误报
        'placeholder_fstring_read': (
            "import subprocess\n"
            "key = 'AppleLanguages'\n"
            "cmd = f'defaults read -g {key}'\n"
            "subprocess.run(cmd, shell=True)\n"),
        # getattr 读取同样放行
        'getattr_subprocess_read': (
            "import subprocess\n"
            "getattr(subprocess, 'run')(['defaults', 'read', '-g',"
            " 'AppleLanguages'])\n"),
    }
    for name, source in safe_cases.items():
        assert not _find_global_defaults_writes(source), name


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
