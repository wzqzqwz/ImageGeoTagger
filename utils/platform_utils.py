"""跨平台工具函数

提供在不同操作系统（Windows、macOS、Linux）上
运行一致性的功能：控制台隐藏、文件打开、路径查找等。
"""

import os
import re
import sys
import platform
import subprocess
import tempfile
import urllib.parse
from utils.i18n import _
from utils.logging_utils import log_exc, log_warning


_BARE_ESCAPABLE = set(' \t\r\n{}"\\')


def _split_tkdnd_tokens(raw):
    """按 Tcl 列表 / tkdnd 规则把拖放数据切分为原始条目列表

    逐字符词法扫描，支持同一字符串中混合出现多种形式：
      - `{...}`：花括号包裹条目（可含空格、反斜杠、`%`，支持嵌套花括号）；
      - `"..."`：双引号包裹条目（支持 `\\"`、`\\\\` 转义）；
      - 裸条目：以空白分隔，支持 `\\ ` 转义空白；
        其它反斜杠（如 Windows 路径 `C:\\Users\\a`）按字面保留，
        避免把路径分隔符当转义符吞掉。
    """
    tokens = []
    n = len(raw)
    i = 0
    while i < n:
        while i < n and raw[i].isspace():
            i += 1
        if i >= n:
            break
        ch = raw[i]
        if ch == '{':
            i += 1
            depth = 1
            buf = []
            while i < n:
                c = raw[i]
                if c == '{':
                    depth += 1
                    buf.append(c)
                elif c == '}':
                    depth -= 1
                    if depth == 0:
                        i += 1
                        break
                    buf.append(c)
                else:
                    buf.append(c)
                i += 1
            tokens.append(''.join(buf))
        elif ch == '"':
            i += 1
            buf = []
            while i < n:
                c = raw[i]
                if c == '\\' and i + 1 < n and raw[i + 1] in '"\\':
                    buf.append(raw[i + 1])
                    i += 2
                    continue
                if c == '"':
                    i += 1
                    break
                buf.append(c)
                i += 1
            tokens.append(''.join(buf))
        else:
            buf = []
            while i < n and not raw[i].isspace():
                c = raw[i]
                if c == '\\' and i + 1 < n and raw[i + 1] in _BARE_ESCAPABLE:
                    buf.append(raw[i + 1])
                    i += 2
                    continue
                buf.append(c)
                i += 1
            tokens.append(''.join(buf))
    return tokens


def parse_dropped_paths(data):
    """把 Tk 拖放事件数据解析为本地路径列表

    tkdnd 的 DND_FILES 数据在不同平台格式不同：
      - macOS/Windows 常见 `{/路径 含空格}` 或 `C:\\路径` 列表；
      - Linux/xdnd 可能是 `file:///路径%20带空格`（percent 编码）URI，
        或 `{file://localhost/...}` 形式；
      - 同一字符串可能混合花括号、引号与裸路径（或空格分隔的多个 URI），
        不能只提取花括号内条目，否则会丢失其余路径；
      - 普通路径含字面 `%` 字符时不能做 percent 解码。

    返回解码后的路径字符串列表（保持原顺序），调用方按需判断
    `os.path.isdir`/`os.path.exists`。

    Args:
        data: event.data 字符串

    Returns:
        list[str]: 路径列表
    """
    raw = (data or '').strip()
    if not raw:
        return []
    lower_raw = raw.lower()
    if '{' not in raw and '"' not in raw and 'file:' not in lower_raw:
        # 无包裹符且不含 file: URI：整串视为一个本地路径（含空格/字面 % 原样保留），
        # 仅当存在换行分隔的多行路径时按行拆分
        if '\n' in raw:
            candidates = [line for line in raw.splitlines() if line.strip()]
        else:
            candidates = [raw]
    else:
        candidates = _split_tkdnd_tokens(raw)

    paths = []
    for item in candidates:
        p = item.strip().strip('"\'')
        if not p:
            continue
        if p.lower().startswith('file:'):
            try:
                parsed = urllib.parse.urlparse(p)
                path = urllib.parse.unquote(parsed.path)
                netloc = parsed.netloc
                if netloc and netloc.lower() != 'localhost':
                    # UNC 路径（file://server/share/...）
                    path = '//' + netloc + path
                elif os.name == 'nt' and re.match(r'^/[A-Za-z]:', path):
                    # Windows 盘符 URI：file:///C:/... → C:/...
                    path = path[1:]
                if path:
                    p = path
            except Exception:
                pass
        paths.append(p)
    return paths


def _thread_is_alive(t):
    """线程是否存活（未启动或已停止均视为不存活，避免 is_alive 抛 RuntimeError"""
    try:
        return t.is_alive()
    except (RuntimeError, AttributeError):
        return False


def get_app_dir():
    """获取应用程序目录（兼容 PyInstaller 打包模式）

    在开发模式下返回项目根目录，
    在打包为 exe 后返回可执行文件所在目录或 _MEIPASS 临时目录。

    Returns:
        str: 应用程序目录的绝对路径
    """
    if getattr(sys, 'frozen', False):
        # PyInstaller 打包后的路径
        meipass = getattr(sys, '_MEIPASS', None)
        if meipass:
            return meipass
        return os.path.dirname(sys.executable)
    else:
        # 开发模式：返回项目根目录（utils 的父目录的父目录）
        return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def hide_console_window():
    """隐藏 Windows 控制台窗口

    在 Windows 上运行 .pyw 或打包后的 exe 时，
    隐藏后台的控制台窗口，只显示 GUI 窗口。
    同时设置 UTF-8 编码以支持中文输出。
    """
    if platform.system() != "Windows":
        return
    os.environ['PYTHONIOENCODING'] = 'utf-8'
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        user32 = ctypes.windll.user32
        console_window = kernel32.GetConsoleWindow()
        if console_window:
            user32.ShowWindow(console_window, 0)  # SW_HIDE = 0
    except Exception:
        log_exc()


def enable_dpi_awareness():
    """在 Windows 上启用 DPI 感知，避免高缩放屏下窗口被系统位图拉伸模糊

    必须在创建 ``tk.Tk()`` 根窗口之前调用（进程级 DPI 模式通常在首个 HWND
    创建后锁定）。按新到旧顺序回退：
      1. Per Monitor V2（Windows 10 1703+ ``SetProcessDpiAwarenessContext(-4)``）
      2. Per Monitor（Windows 8.1+ ``shcore.SetProcessDpiAwareness(2)``，HRESULT 0 为成功）
      3. System DPI aware（Vista/7/8 ``SetProcessDPIAware()``，Windows 8 亦可）
    所有调用均容错：返回是否成功启用；非 Windows 或全部失败时不抛异常返回 False。
    """
    if platform.system() != 'Windows':
        return False
    try:
        import ctypes as ct
    except Exception:
        return False
    # 1) Per Monitor V2：参数是 HANDLE 语义指针值 -4
    try:
        fn = ct.windll.user32.SetProcessDpiAwarenessContext
        if fn(ct.c_void_p(-4)):
            return True
    except Exception:
        pass
    # 2) shcore SetProcessDpiAwareness(PROCESS_PER_MONITOR_DPI_AWARE=2)
    try:
        hr = ct.windll.shcore.SetProcessDpiAwareness(2)
        if hr == 0:
            return True
    except Exception:
        pass
    # 3) Vista+ SetProcessDPIAware
    try:
        if ct.windll.user32.SetProcessDPIAware():
            return True
    except Exception:
        pass
    return False


def get_startupinfo():
    """返回 STARTUPINFO 配置以隐藏子进程的控制台窗口

    在通过 subprocess 调用外部命令（如 ExifTool）时使用，
    防止弹出的命令行窗口干扰 GUI。

    Returns:
        subprocess.STARTUPINFO or None: Windows 上返回配置对象，其他系统返回 None
    """
    if platform.system() == "Windows":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = subprocess.SW_HIDE
        return si
    return None


def _run_returncode(result):
    """subprocess.run 结果的退出码；测试替身可能返回 None（按成功 0 处理）。"""
    rc = getattr(result, 'returncode', 0)
    return 0 if rc is None else rc


def open_file_with_system(file_path):
    """使用系统默认程序打开文件

    跨平台实现：
      - Windows: os.startfile
      - macOS: open 命令
      - Linux: xdg-open 命令

    Args:
        file_path: 文件路径

    Raises:
        Exception: 打开失败时抛出异常
    """
    abs_path = os.path.abspath(file_path)
    # 前置存在性检查：文件已被移动/删除时不调系统命令，直接给出本地化原因
    if not os.path.exists(abs_path):
        raise FileNotFoundError(_("文件不存在"))
    system = platform.system()
    if system == "Windows":
        try:
            os.startfile(abs_path)
        except FileNotFoundError:
            raise FileNotFoundError(_("文件不存在"))
        except PermissionError as e:
            log_warning(f"打开文件权限不足: {abs_path} ({e})")
            raise Exception(_("无法打开文件") + " - " + _("没有读取权限"))
        except OSError as e:
            log_warning(f"打开文件失败: {abs_path} ({e})")
            raise Exception(_("无法打开文件：没有关联的默认程序或文件已损坏"))
    elif system == "Darwin":
        try:
            r = subprocess.run(["open", abs_path], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                               text=True, encoding='utf-8', errors='replace',
                               check=False, timeout=5)
        except subprocess.TimeoutExpired:
            raise Exception(_("打开文件超时"))
        # open 失败（无关联程序/文件不存在等）返回非 0：不检查会静默无反应；
        # 原始退出码与 stderr 只记日志，界面给本地化可读原因（如「open (1)」无意义）
        rc = _run_returncode(r)
        if rc != 0:
            stderr_text = (getattr(r, 'stderr', '') or '').strip()
            log_warning(f"打开文件失败 (open 退出码 {rc}): {abs_path}"
                        + (f" - {stderr_text}" if stderr_text else ""))
            if not os.path.exists(abs_path):
                raise FileNotFoundError(_("文件不存在"))
            raise Exception(_("无法打开文件：没有关联的默认程序或文件已损坏"))
    else:
        # stderr 不能用 PIPE：xdg-open 拉起的桌面程序/后台孙进程会继承管道写端，
        # subprocess.run 的 communicate() 会等所有写端关闭（EOF）才返回，导致
        # 主程序已退出仍阻塞到 timeout 误报「打开文件超时」。改用临时普通文件
        # 只等待直接子进程退出，同时保留失败时的 stderr 诊断内容。
        with tempfile.TemporaryFile() as err_f:
            try:
                r = subprocess.run(
                    ["xdg-open", abs_path], stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=err_f,
                    check=False, timeout=5)
            except subprocess.TimeoutExpired:
                raise Exception(_("打开文件超时"))
            except FileNotFoundError:
                raise Exception(_("当前系统不支持自动打开文件（未找到 xdg-open）"))
            # xdg-open 找不到可用程序/无桌面会话时返回非 0：不检查会静默无反应
            rc = _run_returncode(r)
            if rc != 0:
                err_f.seek(0)
                stderr_text = err_f.read().decode('utf-8', 'replace').strip()
                if not stderr_text:
                    mock_err = getattr(r, 'stderr', None)
                    if isinstance(mock_err, str):
                        stderr_text = mock_err.strip()
                log_warning(f"打开文件失败 (xdg-open 退出码 {rc}): {abs_path}"
                            + (f" - {stderr_text}" if stderr_text else ""))
                if not os.path.exists(abs_path):
                    raise FileNotFoundError(_("文件不存在"))
                raise Exception(_("无法打开文件：没有关联的默认程序或文件已损坏"))


def show_file_in_explorer(file_path):
    """在文件管理器中显示文件位置

    跨平台实现：
      - Windows: explorer /select
      - macOS: open -R
      - Linux: xdg-open 目录

    Args:
        file_path: 文件路径

    Returns:
        str: 'ok' 成功发起；'timeout' 文件管理器响应超时；
             'unavailable' 未找到文件管理器命令；'error' 其它异常
    """
    abs_path = os.path.abspath(file_path)
    system = platform.system()
    try:
        if system == "Windows":
            # /select, 与路径须分开传参：subprocess 会分别为含空格的路径加引号
            # （生成 `explorer /select, "D:\...\Lrc Smart Previews.lrdata\..."`）。
            # 若合并成单个参数（'/select,' + 路径），explorer 会把含空格路径
            # 截断（只取到空格前一段），定位失败并回退到默认位置（文档）。
            # explorer 成功时退出码也可能为 1，不检查退出码。
            subprocess.run(['explorer', '/select,', abs_path],
                           stdin=subprocess.DEVNULL, check=False, timeout=5)
        elif system == "Darwin":
            r = subprocess.run(['open', '-R', abs_path],
                               stdin=subprocess.DEVNULL, check=False, timeout=5)
            rc = _run_returncode(r)
            if rc != 0:
                log_warning(
                    f"在文件管理器中显示失败（open 退出码 {rc}）: "
                    f"{os.path.basename(abs_path)}")
                return 'error'
        else:
            directory = os.path.dirname(abs_path)
            try:
                r = subprocess.run(['xdg-open', directory],
                                   stdin=subprocess.DEVNULL, check=False, timeout=5)
            except FileNotFoundError:
                log_warning("未找到文件管理器命令，无法显示文件位置: xdg-open")
                return 'unavailable'
            rc = _run_returncode(r)
            if rc != 0:
                log_warning(
                    f"在文件管理器中显示失败（xdg-open 退出码 {rc}）: "
                    f"{os.path.basename(abs_path)}")
                return 'error'
    except subprocess.TimeoutExpired:
        # 慢速卷（如 SMB）上 open -R/explorer 可能超时：只记一行 WARNING，
        # 仅写文件名不写完整路径/堆栈，避免污染 ERROR 日志与泄露用户目录
        log_warning(
            f"在文件管理器中显示超时，已忽略: {os.path.basename(abs_path)}")
        return 'timeout'
    except FileNotFoundError:
        log_warning(
            f"在文件管理器中显示失败（未找到命令）: {os.path.basename(abs_path)}")
        return 'unavailable'
    except Exception:
        log_exc()
        return 'error'
    return 'ok'
