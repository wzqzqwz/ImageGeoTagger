"""EXIF/GPS 读写工具函数

提供了完整的 EXIF 元数据读写功能，支持：
  - 读取图像文件的 EXIF 日期和 GPS 信息（使用 exifread / Pillow）
  - 读取 QuickTime 视频文件的创建日期（通过二进制解析）
  - 写入 GPS 坐标到图像/RAW/视频/音频文件（piexif + ExifTool 双方案）
  - 写入/清除拍摄日期
  - ExifTool 自动检测和调用

技术说明：
  - 图像文件优先使用 piexif（纯 Python EXIF 库）写入
  - RAW/视频/音频文件必须依赖 ExifTool 外部工具
  - piexif 失败时自动回退到 ExifTool
"""

import os
import platform
import re
import struct
import shutil
import tempfile
import subprocess
import json
import math
import errno
import threading
import atexit
import time
import functools
import hashlib
import logging
import weakref
from collections import deque
from datetime import datetime, timezone, timedelta

import exifread
from PIL import Image
from PIL.ExifTags import TAGS, GPSTAGS
import piexif
from utils.i18n import _
from utils.logging_utils import log_exc, log_warning
from utils import cleanup_utils

# exifread 未配置 logging handler 时会经 logging.lastResort 把每条 WARNING
# （如 "File format not recognized."、"PNG file does not have exif data."）
# 直接打印到控制台，不进应用日志。挂 NullHandler 阻止这种刷屏：读取失败已由
# 空标签/None 返回值正常表达，调用方无需控制台噪音。
try:
    logging.getLogger('exifread').addHandler(logging.NullHandler())
except Exception:
    pass

from config import (
    RAW_EXTENSIONS, VIDEO_EXTENSIONS, AUDIO_EXTENSIONS, RAW_XMP_SIDECAR,
    PIE_SUPPORTED_EXTENSIONS, EXIFREAD_EXTENSIONS, PIL_UNSUPPORTED_EXTENSIONS,
    MAX_THREAD_WORKERS,
)
from utils.platform_utils import get_startupinfo, get_app_dir
from utils.app_paths import is_network_path


# RAW GPS 写入方式（运行时可切换，默认值来自 config.RAW_XMP_SIDECAR）
# True  = 写 XMP sidecar（<file>.xmp），RAW 本体不动，相机必能读回
# False = 直接改写 RAW 本体（旧行为，部分相机可能读不回）
_raw_write_sidecar = RAW_XMP_SIDECAR


def set_raw_write_sidecar(enabled):
    """设置 RAW GPS 写入方式：True=写 sidecar，False=直接改写本体。

    供界面设置项调用；默认取 config.RAW_XMP_SIDECAR。
    """
    global _raw_write_sidecar
    _raw_write_sidecar = bool(enabled)


def get_raw_write_sidecar():
    """返回当前 RAW GPS 写入方式（True=sidecar，False=改写本体）"""
    return _raw_write_sidecar

# ExifTool 探测结果缓存：避免每个文件都启动一次子进程探测
_exiftool_cache_lock = threading.Lock()
_exiftool_cache = {'available': None, 'path': None}

# 并发 ExifTool 子进程信号量：限制同时运行的 exiftool 数量，
# 防止线程池全开时同时启动数十个 exiftool 进程导致低内存 OOM。
# 上限不超过全局最大线程数（MAX_THREAD_WORKERS），与线程池 worker 数保持一致。
EXIFTOOL_MAX_CONCURRENT = MAX_THREAD_WORKERS


class _PoolExecutionError(Exception):
    """常驻进程池执行层故障（超时/进程退出等），调用方应回退独立进程模式"""


class _PoolTimeoutError(_PoolExecutionError):
    """ExifTool 常驻池执行超时（看门狗已杀进程）

    与普通执行层故障不同：超时说明单文件写入已耗时超过上限（常见于
    网络盘/慢盘上的 RAW、视频大文件），回退独立进程再跑一遍只会让用户
    再等一个 timeout 并留下新的 _exiftool_tmp 残留，因此调用方应直接
    报错并恢复原文件，不再重试。
    """


class BackupError(Exception):
    """写前备份失败（中止写入）的异常。

    面向用户/结果窗口的异常文案只包含「无法创建写入前备份：<简短原因>」，
    不拼接目录路径、临时备份文件名和底层 errno（这些细节只写日志）；
    完整诊断信息保存在 detail 属性，便于日志/排障使用。
    """

    def __init__(self, user_message, detail=''):
        super().__init__(user_message)
        self.detail = detail


class WriteTimeoutError(Exception):
    """ExifTool 写入超时；调用方不得更换容器方法或再次批内重试。"""

    def __init__(self, user_message, detail=''):
        super().__init__(detail or user_message)
        self.user_message = user_message
        self.is_timeout = True
        self.detail = detail or user_message


class RestorePendingError(Exception):
    """写入失败且原文件自动恢复失败：备份已保留，待本批其它文件处理完后重试恢复。

    面向结果窗口只显示精简提示（不含任何路径/Errno）；完整路径与底层异常
    保存在属性里并写入 imagegeotagger.log，供延迟恢复与排障使用。
    """

    def __init__(self, user_message, file_path, backup_path, keep_path='',
                 detail='', write_error=None, keep_copy_ok=False):
        super().__init__(user_message)
        self.file_path = os.fspath(file_path) if file_path else ''
        self.backup_path = os.fspath(backup_path) if backup_path else ''
        self.keep_path = os.fspath(keep_path) if keep_path else ''
        self.detail = detail
        self.write_error = write_error
        self.keep_copy_ok = bool(keep_copy_ok)
        # 标记异常类别：批量处理器据此不对同一文件继续重复写入/重试
        self.restore_pending = True


def _classify_storage_error(exc):
    """把备份/存储异常归类为使用者能看懂的原因（用于结果区文案）。

    详细异常类型/errno/路径只写 imagegeotagger.log，不展示给最终使用者。
    """
    code = getattr(exc, 'errno', None)
    text = str(exc).lower() if exc is not None else ''
    if isinstance(exc, PermissionError) or code in (
            errno.EACCES, errno.EPERM, errno.EROFS):
        return _("没有写入权限")
    if code in (errno.ENOSPC, getattr(errno, 'EDQUOT', errno.ENOSPC)) or \
            'no space' in text or 'disk full' in text:
        return _("磁盘空间不足")
    _busy_codes = tuple(getattr(errno, name) for name in (
        'EBUSY', 'ETXTBSY') if hasattr(errno, name))
    if code in _busy_codes:
        return _("文件正被其他程序占用，请关闭后重试")
    _io_codes = tuple(getattr(errno, name) for name in (
        'EIO', 'ENXIO', 'ESTALE', 'ETIMEDOUT', 'ENOTCONN',
        'EHOSTUNREACH', 'ENETUNREACH') if hasattr(errno, name))
    if code in _io_codes:
        return _("存储设备或网络盘不可用")
    if isinstance(exc, (IsADirectoryError, NotADirectoryError,
                        FileNotFoundError)):
        return _("备份目录或临时目录不可用")
    if 'permission' in text or 'operation not permitted' in text:
        return _("没有写入权限")
    return _("备份目录或临时目录不可用")


def _join_reasons(reasons):
    """去重后拼接简短原因（保持出现顺序）。"""
    uniq = []
    for r in reasons:
        if r and r not in uniq:
            uniq.append(r)
    return _("、").join(uniq)


def _copy_file(src, dst):
    """按内容复制文件，并尽力复制权限位与时间戳；不复制 BSD 文件标志（st_flags）。

    不能直接用 shutil.copy2 / shutil.copystat：macOS 上 copystat 会调用
    os.chflags(dst, st.st_flags) 复制源文件的 BSD 标志。SMB/AFP 等网络卷上的
    照片常带 SF_ARCHIVED（arch，0x10000）标志，而 macOS 禁止对本地文件设置
    arch 标志，chflags 直接返回 EPERM（Operation not permitted），copy2 因此
    中止——明明目标目录完全可写，却被误报为“没有写入权限”。
    写前备份、临时副本与回滚只需要完整字节内容与权限位，故改为 copyfile +
    尽力 copymode/utime；xattr、st_flags 等受保护元数据一律不复制，避免
    chflags/隔离属性等再成为写入阻断点。
    """
    shutil.copyfile(src, dst)
    try:
        shutil.copymode(src, dst)
    except OSError:
        pass
    try:
        st = os.stat(src)
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))
    except OSError:
        pass


def _attach_user_message(exc, message):
    """给异常附加面向用户的简短原因（不改动 str(exc)，供内部逻辑/日志使用）。

    内部逻辑（如识别 "renaming temporary"、测试断言底层原因）依赖原始异常文本，
    结果窗口/状态列则通过 format_write_error 读取 user_message 显示可读原因。
    """
    try:
        exc.user_message = message
    except Exception:
        pass
    return exc


# 判定一段文本是否已适合直接展示给用户：不能含绝对路径/Errno/临时文件名，
# 且必须是本地化短消息。不能只看“含非 ASCII 字符”：en/fr/es 等多条本地化
# 短消息为纯 ASCII（如 File not found / Fail / Archivo no encontrado），
# 需要按当前语言包译文与固定模板识别；英文 ExifTool 原文一律走通用提示。
_ABS_PATH_RE = re.compile(
    r"(?:^|[\s'\"(（:：])(?:[A-Za-z]:[\\/]|/[^\s'\"）)]+)")
_RAW_ERROR_MARKERS = (
    'Errno', '.igt_bak_', '.igt_restore_', '_exiftool_tmp', 'Traceback',
)
# 本地化模板前缀：实际原因 = _("前缀") + 动态片段（如错误码/执行失败命令）
_LOCALIZED_REASON_PREFIX_KEYS = (
    '文件已被移动或删除: ',
    '错误码: ',
    '执行失败: ',
    'ExifTool 未成功写入: ',
    '无效的 GPS 坐标: ',
    'GPS 坐标超出有效范围: ',
    '无效的 GPS 高度: ',
)
_LOCALIZED_REASON_UNSUPPORTED_PREFIX = '暂不支持写入'
_LOCALIZED_REASON_UNSUPPORTED_SUFFIX = '文件格式'


def _is_localized_reason(text):
    """文本是否为 _() 生成的本地化短消息（含纯 ASCII 语种与模板拼接形式）"""
    try:
        from utils.i18n import is_translation_value
        if is_translation_value(text):
            return True
    except Exception:
        pass
    for key in _LOCALIZED_REASON_PREFIX_KEYS:
        prefix = _(key)
        if prefix and text.startswith(prefix):
            return True
    up_prefix = _(_LOCALIZED_REASON_UNSUPPORTED_PREFIX)
    up_suffix = _(_LOCALIZED_REASON_UNSUPPORTED_SUFFIX)
    if (up_prefix and up_suffix and text.startswith(up_prefix)
            and text.endswith(up_suffix)
            and len(text) > len(up_prefix) + len(up_suffix)):
        return True
    return False


def _is_displayable_reason(text):
    if not text or '\n' in text or '\r' in text:
        return False
    if any(m in text for m in _RAW_ERROR_MARKERS):
        return False
    if _ABS_PATH_RE.search(text):
        return False
    if any(ord(ch) > 127 for ch in text):
        return True
    return _is_localized_reason(text)


def _missing_file_reason(file_path=None):
    """缺失文件的面向用户提示（只带文件名，不带目录）。"""
    name = ''
    if file_path:
        try:
            name = os.path.basename(os.fspath(file_path))
        except Exception:
            name = ''
    return (_("文件已被移动或删除: ") + name) if name else _("文件不存在")


def format_write_error(error, file_path=None, action='write'):
    """把写入/重命名/读取异常转换为面向用户的简短原因（不含完整路径与 Errno）。

    - ``action='read'`` 时权限与通用兜底文案返回读取类措辞（默认 ``'write'`` 保持原行为）；
    - BackupError / RestorePendingError 已是面向用户文案，原样返回；
    - exif_utils 内已附加 user_message 的异常（ExifTool 原始 stderr、超时等）优先；
    - 文件缺失/权限/存储类 OSError 按类型与 errno 归类；
    - 其余已本地化且不含路径的短消息沿用（含纯 ASCII 语种的本地化文案），
      英文/含路径原始错误统一为通用提示。
    完整异常原文由各抛错点/调用方写入 imagegeotagger.log。
    """
    if error is None:
        return ''
    if isinstance(error, (BackupError, RestorePendingError)):
        return str(error)
    user_msg = getattr(error, 'user_message', None)
    if user_msg:
        return user_msg
    if isinstance(error, FileNotFoundError):
        return _missing_file_reason(file_path)
    if isinstance(error, PermissionError):
        return _("没有读取权限") if action == 'read' else _("没有写入权限")
    if isinstance(error, OSError):
        reason = _classify_storage_error(error)
        # 目录类默认原因不适用于普通文件操作失败：退回通用提示，避免误导为“备份目录”
        if reason == _("备份目录或临时目录不可用"):
            reason = _("写入失败（详情见日志）")
        if action == 'read':
            if reason == _("没有写入权限"):
                return _("没有读取权限")
            if reason == _("写入失败（详情见日志）"):
                return _("读取失败（详情见日志）")
        return reason
    text = (str(error) or '').strip()
    if _is_displayable_reason(text):
        return text
    return _("读取失败（详情见日志）") if action == 'read' else _("写入失败（详情见日志）")


def _timeout_user_message(timeout):
    """写入超时的面向用户提示（不含路径；完整路径只写日志）。"""
    return (_("ExifTool 写入超时") + f"（{timeout} " + _("秒") + "） - "
            + _("文件过大或存储/网络盘速度过慢"))


def _make_write_timeout_error(timeout, file_path):
    """构造带专用类型的超时异常，完整路径只放 detail/str 供日志使用。"""
    user_message = _timeout_user_message(timeout)
    detail = (_("ExifTool 写入超时") + f"（{timeout} " + _("秒") + "）: "
              + str(file_path) + " - " + _("文件过大或存储/网络盘速度过慢"))
    return WriteTimeoutError(user_message, detail)


def _classified_exiftool_error(raw_text, file_path=None):
    """把 ExifTool 原始 stderr 包装为异常：str 保留原文，user_message 为可读原因。

    保留 str(exc) 原文是为了让 _run_exiftool_impl 继续识别
    "renaming temporary" 等关键字并执行 tmp 内容挽救；结果窗口通过
    format_write_error 只显示 user_message，完整原文写入日志。
    """
    raw = (raw_text or '').strip()[:500]
    low = raw.lower()
    if ('no such file or directory' in low or 'file not found' in low
            or "doesn't exist" in low or "not found or can't be read" in low):
        msg = _missing_file_reason(file_path)
    elif ('permission denied' in low or 'error creating file' in low
          or 'error opening file' in low or 'access is denied' in low
          or 'operation not permitted' in low or 'read-only' in low
          or 'read only' in low or 'error writing' in low):
        msg = _("没有写入权限")
    elif ('no space left' in low or 'disk quota' in low
          or 'disk full' in low):
        msg = _("磁盘空间不足")
    elif ('resource busy' in low or 'in use' in low
          or 'sharing violation' in low or 'being used by another' in low):
        msg = _("文件正被其他程序占用，请关闭后重试")
    else:
        msg = _("写入失败（详情见日志）")
    try:
        log_warning(f"ExifTool 写入失败: {file_path} - {raw}")
    except Exception:
        pass
    return _attach_user_message(Exception(raw), msg)


# 网络盘上大文件整文件重写的并发上限：每次写入都要先完整复制原文件做备份，
# 再让 ExifTool 整文件重写。网络盘（SMB/NAS/NFS）上同时十几路 30MB 级读写
# 会把带宽打满，导致备份复制超时失败（"无法创建写入前备份"）、ExifTool 写
# 超时（进程被杀留下 _exiftool_tmp）等连锁失败。仅对「网络盘 + 超过阈值」
# 的文件限流；本地盘（SSD/HDD/APFS）保持原有并发，不受此限制。
BIG_WRITE_THRESHOLD_BYTES = 8 * 1024 * 1024
BIG_WRITE_MAX_CONCURRENT = 3
_big_write_semaphore = threading.BoundedSemaphore(BIG_WRITE_MAX_CONCURRENT)


# per-file 写锁：日期页/地理页/编辑对话框的任务可能并发写同一文件
# （ExifTool 同名 tmp 文件互删、备份互相覆盖），按绝对路径串行化。
_file_locks_guard = threading.Lock()
# 仅保存弱引用：持锁或等待中的调用方持有强引用，并发互斥不受影响；
# 文件处理完成后条目可被回收，避免大批量不同路径永久累积锁对象。
_file_locks = weakref.WeakValueDictionary()


def _per_file_lock(file_path):
    # Windows 文件系统默认大小写不敏感：不同大小写/分隔符写法指向同一文件，
    # 必须经 normcase 归一锁键，否则 per-file 互斥形同虚设；POSIX 卷保持原路径
    # 以兼容大小写敏感文件系统上的两个不同文件。
    key = os.path.abspath(file_path)
    if os.name == 'nt':
        key = os.path.normcase(key)
    with _file_locks_guard:
        lk = _file_locks.get(key)
        if lk is None:
            lk = threading.Lock()
            _file_locks[key] = lk
        return lk


def _synchronized_file(func):
    """装饰公开写入口：对同一文件的写入加 per-file 锁

    库边界统一用 os.fspath 归一化路径：调用方传入 pathlib.Path 时，
    后续按 str 处理的路径拼接 / 常驻池参数检查不会抛 TypeError。
    """
    @functools.wraps(func)
    def wrapper(file_path, *args, **kwargs):
        file_path = os.fspath(file_path)
        with _per_file_lock(file_path):
            return func(file_path, *args, **kwargs)
    return wrapper


def _piexif_temp_path(file_path, ext):
    """在目标同目录创建临时副本路径

    与目标同卷，之后 os.replace 才是原子替换；
    系统临时目录与目标跨卷时 shutil.move 会退化为
    copy+delete，失败会截断原文件。
    """
    fd, temp_path = tempfile.mkstemp(prefix='.igt_tmp_', suffix=ext,
                                     dir=os.path.dirname(os.path.abspath(file_path)))
    os.close(fd)
    return temp_path


def _is_igt_echo_marker(text):
    """判断一行文本是否为本进程 -echo4 结束标记 ``{igt_ready_<hex>_<seq>}``

    仅匹配严格的标记结构，不会把普通 Warning/Error 文案误判为标记；用于
    兜底路径一次性滤除当前命令标记以及此前超时命令迟到的历史标记。
    """
    if not (isinstance(text, str)
            and text.startswith('{igt_ready_') and text.endswith('}')):
        return False
    inner = text[len('{igt_ready_'):-1]
    hex_part, sep, seq_part = inner.partition('_')
    if not (sep and hex_part and seq_part.isdigit()):
        return False
    return all(c in '0123456789abcdef' for c in hex_part)


class _StayOpenWorker:
    """单个 ExifTool 常驻进程（-stay_open 模式）

    通过 stdin 逐条发送命令（每行一个参数，以 -execute 结尾），
    从 stdout 读到空行判定命令结束，避免每个文件启动一次 perl 进程。
    同一 worker 串行执行命令，由外部信号量控制整体并发。
    """

    _ENCODING_HINT = 'FileName encoding must be specified'

    def __init__(self, tool_path, code_page):
        self.tool_path = tool_path
        self.code_page = code_page
        self.lock = threading.Lock()
        self.dead = False
        # 本次命令是否因看门狗超时被终止：run() 的 OSError/BrokenPipe 分支
        # 据此避免把超时误判为普通进程故障而重启重放命令
        self._timeout_hit = False
        self._stderr_lines = deque()
        # stderr 行由守护线程 append、命令线程读取，需要同一把锁，
        # 否则迭代/长度读取与 append 并发会抛 RuntimeError（deque mutated）。
        # 使用 RLock + Condition：守护线程追加行后 notify_all，命令线程在
        # -echo4 标记到达前基于 Condition 精确等待，不再盲睡 5ms 猜排空。
        self._stderr_lock = threading.RLock()
        self._stderr_cond = threading.Condition(self._stderr_lock)
        self._stderr_trimmed = 0
        self._stderr_eof = False
        self._echo_seq = 0
        self._start()

    # ---------- 进程生命周期 ----------
    def _start(self):
        self._stderr_eof = False
        # Windows：-@ 参数流本身不做系统代码页重编码，必须显式指定文件名编码为 UTF8
        # 并置于 -@ 之前（ExifTool 文档：-charset filename= 必须在 -@ 前才生效），
        # 否则 GBK/cp949 等字节流会被 ExifTool 按 UTF-8 嗅探误判为其他文件名。
        charset_args = ['-charset', 'filename=utf8'] if os.name == 'nt' else []
        self.proc = subprocess.Popen(
            exiftool_command(self.tool_path,
                             [*charset_args, '-stay_open', 'True', '-@', '-']),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            bufsize=0, startupinfo=get_startupinfo())
        self._stderr_thread = threading.Thread(
            target=self._read_stderr, args=(self.proc,), daemon=True,
            name='exiftool-stderr')
        self._stderr_thread.start()

    def _read_stderr(self, proc=None):
        # 统一按 UTF-8 解码：Windows 池协议已切 UTF-8（-charset filename=utf8），
        # stderr 中回显的文件路径字节同为 UTF-8；ASCII 错误/警告关键字不受影响。
        enc = 'utf-8'
        target = proc if proc is not None else self.proc
        if target is None:
            return
        try:
            while True:
                line = target.stderr.readline()
                if not line:
                    break
                with self._stderr_lock:
                    self._stderr_lines.append(line.decode(enc, errors='replace'))
                    # 只保留最近 2 万行：长会话大量 Warning 时避免内存无界增长
                    while len(self._stderr_lines) > 20000:
                        self._stderr_lines.popleft()
                        self._stderr_trimmed += 1
                    cond = getattr(self, '_stderr_cond', None)
                    if cond is not None:
                        cond.notify_all()
        except Exception:
            pass
        finally:
            try:
                with self._stderr_lock:
                    self._stderr_eof = True
                    cond = getattr(self, '_stderr_cond', None)
                    if cond is not None:
                        cond.notify_all()
            except Exception:
                pass

    def _kill(self, proc=None):
        # 超时看门狗必须杀"创建时捕获的那个进程"：若期间进程已被
        # _restart 替换，操作 self.proc 会杀掉新进程导致无谓失败
        target = proc if proc is not None else self.proc
        if target is None:
            return
        if os.name == 'nt':
            # Windows 上 PATH 里的 exiftool 可能是包装器/shim（如 Chocolatey
            # shim，由 shim 进程再启动真正的 exiftool.exe）：TerminateProcess
            # 只终止包装器，真正的 exiftool 子进程仍持有 stdout/stderr 管道写端，
            # 读取线程永远等不到 EOF；随后关闭管道时 FileIO.close() 会等待阻塞读
            # 持有的锁而永久死锁（表现为常驻池关闭/超时后整个进程卡死）。
            # 必须在 kill 包装器之前用 taskkill /T 连同子进程树一起终止——包装器
            # 先退出后 taskkill 就找不到子进程树了。
            try:
                if target.poll() is None:
                    subprocess.run(
                        ['taskkill', '/F', '/T', '/PID', str(target.pid)],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        stdin=subprocess.DEVNULL, timeout=5,
                        startupinfo=get_startupinfo())
            except Exception:
                pass
        try:
            target.kill()
        except Exception:
            pass
        exited = False
        try:
            target.wait(timeout=5)
            exited = True
        except Exception:
            pass
        # 关闭三条管道（stdin/stdout/stderr）并释放 Popen 引用：只 kill+wait
        # 不关流会泄漏管道两端的 fd，空闲回收后反复重建进程池时会持续累积，
        # 长时间运行最终耗尽进程 fd 上限（Too many open files）。
        # 仅在进程确认已退出时关闭：进程仍存活时读线程可能仍阻塞在 readline，
        # Windows 上 close() 会等待读锁而永久阻塞。即使已退出也放到辅助线程里
        # 带超时地关闭，避免任何情况下把调用方（UI 线程/看门狗）卡死。
        if exited:
            def _close_streams():
                for stream in (target.stdin, target.stdout, target.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            pass

            closer = threading.Thread(
                target=_close_streams, daemon=True, name='exiftool-close')
            closer.start()
            closer.join(timeout=2)
        if target is self.proc:
            self.proc = None

    def _restart(self):
        self._kill()
        self.dead = False
        self._timeout_hit = False
        with self._stderr_lock:
            self._stderr_lines.clear()
            self._stderr_trimmed = 0
            self._stderr_eof = False
        self._start()

    @staticmethod
    def _timeout_error(timeout):
        """构造超时异常（统一文案，供 EOF / ValueError / OSError 路径复用）"""
        return _PoolTimeoutError(
            _("ExifTool 写入超时") + f"（{timeout} " + _("秒") + "）")

    # ---------- 命令执行 ----------
    def _run_command(self, args, enc, timeout):
        # 固定本次命令使用的进程对象：看门狗超时时会 kill 并置 self.proc=None，
        # 后续读写必须基于同一个局部引用，避免与重启/回收交错时访问到 None
        proc = self.proc
        if proc is None:
            raise _PoolExecutionError(_("ExifTool 常驻进程不存在"))
        self._timeout_hit = False
        # 超时看门狗：readline 是阻塞调用，超时只能靠杀进程解除。
        # 单独记录超时标志：杀进程后读管道只会看到 EOF/ValueError/OSError，
        # 需要靠该标志把失败归类为「超时」并给用户明确提示，而不是误报
        # 成进程意外退出后再次重试撞上残留 tmp。
        timed_out = threading.Event()

        def _on_timeout():
            timed_out.set()
            self._kill(proc)

        watchdog = threading.Timer(timeout, _on_timeout)
        watchdog.daemon = True
        watchdog.start()
        try:
            def _stderr_count():
                with self._stderr_lock:
                    return self._stderr_trimmed + len(self._stderr_lines)

            # 仅在真实后台 stderr 读取线程运行时启用 -echo4 stderr 结束标记
            # （__new__ 构造的无后台线程测试替身保持原有 stdin 字节与行为）。
            stderr_thread = getattr(self, '_stderr_thread', None)
            use_marker = (
                stderr_thread is not None and stderr_thread.is_alive()
                and getattr(self, '_stderr_cond', None) is not None)
            marker = None
            send_args = list(args)
            if use_marker:
                with self._stderr_lock:
                    self._echo_seq = getattr(self, '_echo_seq', 0) + 1
                    seq = self._echo_seq
                marker = f'{{igt_ready_{id(self):x}_{seq}}}'
                # -echo4 把参数写到 STDERR，放在参数表末尾，ExifTool 处理完
                # 本条所有文件与警告后才输出该标记，且早于 stdout 的 {ready}
                send_args.extend(['-echo4', marker])

            stderr_start_total = _stderr_count()
            data = ''.join(a + '\n' for a in send_args) + '-execute\n'
            proc.stdin.write(data.encode(enc, errors='replace'))
            proc.stdin.flush()

            out_parts = []
            while True:
                line = proc.stdout.readline()
                if not line:
                    if timed_out.is_set():
                        self._timeout_hit = True
                        raise self._timeout_error(timeout)
                    raise _PoolExecutionError(_("ExifTool 常驻进程意外退出"))
                # stdout 固定按 UTF-8 解码：ExifTool 的 -j JSON 输出恒为 UTF-8
                # （与 -L/-charset 无关，且脚本对 STDOUT 执行 binmode 不做代码页
                # 转换）；Windows 上若按系统 ANSI 代码页（cp936/cp932/cp1252…）
                # 解码，非 ASCII 值会乱码，且 cp932 等双字节代码页的 trail 字节
                # 范围包含 0x5C（反斜杠），非 ASCII 值后紧跟 JSON 转义时可能吞掉
                # 反斜杠导致 JSON 解析失败。stdin 仍按 enc（系统代码页）编码。
                text = line.decode('utf-8', errors='replace')
                # 只有独占一行的 {ready} 才是命令结束标记：元数据值里可能
                # 恰好包含 "{ready}" 子串（如描述/注释），用 in 判断会提前
                # 截断 JSON 输出并使后续命令读取错位
                if text.strip() == '{ready}':
                    break
                out_parts.append(text)

            if use_marker:
                cond = self._stderr_cond

                def _marker_ready_or_eof():
                    # Condition.wait_for 调用本谓词时已持有 _stderr_lock
                    if getattr(self, '_stderr_eof', False):
                        return True
                    total_trim = self._stderr_trimmed
                    begin = max(0, stderr_start_total - total_trim)
                    texts = list(self._stderr_lines)
                    for i in range(begin, len(texts)):
                        if texts[i].strip() == marker:
                            return True
                    return False

                # stderr 标记在 Perl 输出顺序上早于 stdout {ready}，正常在毫秒级
                # 内到达；2 秒兜底超时仅用于异常丢行场景，绝不无限阻塞 worker。
                with cond:
                    cond.wait_for(_marker_ready_or_eof, timeout=2.0)
                    total_trim = self._stderr_trimmed
                    begin = max(0, stderr_start_total - total_trim)
                    texts = list(self._stderr_lines)
                    for i in range(begin, len(texts)):
                        if texts[i].strip() == marker:
                            start_idx = max(0, begin)
                            stderr_text = ''.join(
                                texts[start_idx:i]).rstrip('\n')
                            return ''.join(out_parts), stderr_text
                # 若标记未找到（异常/不支持），落入下方保守兜底，不丢输出

            # 兜底路径（无后台 stderr 线程或标记超时）：等待 stderr 队列长度
            # 连续 50ms 无增长后再取尾部新增行，避免单次 5ms 窗口误判已排空。
            quiet_deadline = time.monotonic() + 0.25
            stable_since = None
            last_count = _stderr_count()
            while time.monotonic() < quiet_deadline:
                time.sleep(0.01)
                cur = _stderr_count()
                now = time.monotonic()
                if cur != last_count:
                    last_count = cur
                    stable_since = now
                elif stable_since is None:
                    stable_since = now
                if stable_since is not None and (now - stable_since) >= 0.05:
                    break
            lines_this_cmd = _stderr_count() - stderr_start_total
            with self._stderr_lock:
                texts = list(self._stderr_lines)
            if lines_this_cmd > 0:
                tail = texts[max(0, len(texts) - lines_this_cmd):]
                # 滤除全部本进程标记行（含此前命令超时后迟到的标记与当前
                # 命令 marker 在超时后落入窗口的行），即使当前无 marker
                # （无后台线程路径）也执行过滤，避免历史标记串入 stderr
                tail = [t for t in tail if not _is_igt_echo_marker(t.strip())]
                stderr_text = ''.join(tail).rstrip('\n')
            else:
                stderr_text = ''
            return ''.join(out_parts), stderr_text
        except _PoolExecutionError:
            raise
        except (ValueError, AttributeError, OSError) as e:
            # 超时看门狗调用的 _kill 会关闭管道并把 self.proc 置 None：
            # 对已关闭流读写可能抛 ValueError，也可能抛 OSError/BrokenPipeError
            # （如 EBADF/EIO），统一按超时标志归类为 _PoolTimeoutError，
            # 避免 run() 的 OSError 分支把超时误当普通故障重试一次。
            if timed_out.is_set():
                self._timeout_hit = True
                raise self._timeout_error(timeout) from e
            raise _PoolExecutionError(_("ExifTool 常驻进程已关闭")) from e
        finally:
            watchdog.cancel()

    def run(self, args, timeout=60):
        """执行一条命令，返回 (stdout_text, stderr_text)

        执行层故障（超时/进程退出/编码异常）会重启进程后重试一次，
        仍失败则抛 _PoolExecutionError 交由调用方回退独立模式。
        """
        with self.lock:
            # stay_open stdin 固定 UTF-8：Windows 启动参数已加 -charset filename=utf8，
            # 既避免 ACP 字节被 UTF-8 嗅探误判，也让超出系统 ACP 的非 ASCII 文件名
            # （如中文系统上的西里尔文/阿拉伯文名）可直接经池传输而无需回退 argv。
            enc = 'utf-8'
            # stay_open 协议按行传参：先兜底把 Path 等路径对象归一化为 str，
            # 否则下面的 `ch in a` 会抛 TypeError（Path 不可迭代）
            args = [os.fspath(a) if isinstance(a, os.PathLike) else a
                    for a in args]
            # stay_open 协议按行传参：参数值含换行/回车会被 ExifTool
            # 解析为额外参数行（POSIX 文件名可合法包含换行，属于注入面）；
            # 孤立代理项等 UTF-8 无法编码的字符若用 errors='replace' 会静默写错路径。
            # 两种情况均拒绝执行，由调用方回退独立进程模式。
            for a in args:
                if any(ch in a for ch in ('\n', '\r')):
                    raise _PoolExecutionError(
                        _("参数包含换行符，已回退独立进程模式"))
                # ExifTool ReadStayOpen 对 stdin（-@ -）每行同样调用
                # FilterArgfileLine：'#' 开头视为注释丢弃、剥除前导空白、
                # 空行直接丢弃（会让后续参数位置前移错位）。这类参数若在池内
                # 传输会被静默改写（例如 ' normal.jpg' 被写成 'normal.jpg'），
                # 必须在进入读写循环前抛 _PoolExecutionError 回退独立进程 argv。
                # 此处不标记 worker.dead：进程本身完好，直接交调用方回退即可。
                if a == '' or a.startswith('#') or a[0].isspace():
                    raise _PoolExecutionError(
                        _("参数不适合常驻进程按行传输，已回退独立进程模式"))
                try:
                    a.encode(enc)
                except UnicodeEncodeError:
                    raise _PoolExecutionError(
                        _("文件名包含当前编码无法表示的字符，已回退独立进程模式"))
            for attempt in range(2):
                try:
                    if self.dead or self.proc is None or self.proc.poll() is not None:
                        self._restart()
                    return self._run_command(args, enc, timeout)
                except _PoolTimeoutError:
                    # 超时不重试：再跑一遍只会在同一文件上撞到刚被杀进程
                    # 留下的 <file>_exiftool_tmp，报出与根因无关的
                    # "Temporary file already exists"
                    self.dead = True
                    raise
                except _PoolExecutionError:
                    self.dead = True
                    continue
                except (BrokenPipeError, OSError, UnicodeError) as e:
                    self.dead = True
                    # 兜底：即使异常从 _run_command 的 OSError 捕获之外逸出
                    # （如重启过程），只要本次命令已因超时被杀，也绝不重试
                    if getattr(self, '_timeout_hit', False):
                        raise self._timeout_error(timeout) from e
                    if attempt == 0:
                        continue
                    raise _PoolExecutionError(str(e)) from e
            raise _PoolExecutionError(_("ExifTool 常驻进程连续两次执行失败"))


class _ExifToolPool:
    """ExifTool 常驻进程池

    池内进程通过 -stay_open 常驻，命令经 stdin 交互式发送，
    省去每文件一次 perl 进程启动的开销。任何执行层故障都会回退
    到独立进程模式（_run_exiftool 内的原逻辑），保证写入安全性。

    生命周期：任务空闲 EXIFTOOL_POOL_IDLE_SECONDS 后自动关闭
    （见 close_exiftool_pool），下次使用时由 _get_pool 重新创建，
    避免任务结束后进程长时间驻留。
    """

    def __init__(self, size, tool_path):
        self.size = size
        self.tool_path = tool_path
        self.closed = False
        self._sem = threading.BoundedSemaphore(size)
        self._lock = threading.Lock()
        # 正在执行的命令数：close 时若 >0 说明有命令在途，推迟关闭，
        # 避免空闲回收计时器与命令执行竞争导致进程被杀/孤儿进程泄漏
        self._in_use = 0
        self._in_use_lock = threading.Lock()
        self.workers = []
        self._next = 0
        try:
            for i in range(size):
                self.workers.append(_StayOpenWorker(tool_path, _system_codepage()))
        except Exception:
            # 部分 worker 启动失败：立即清理已启动的进程，
            # 否则前序 worker 变成无主的孤儿 perl 进程（构造泄漏）
            for w in self.workers:
                try:
                    w.dead = True
                    w._kill()
                except Exception:
                    pass
            self.workers = []
            raise
        # 不在此处 atexit.register(self.close)：每次注册绑定方法，CPython
        # atexit.unregister 无法可靠移除，重建一轮就永久累积一条回调并
        # 持有整个池对象。改由模块级单一回调遍历弱引用集合统一关闭
        _live_pools.add(self)

    def run(self, args, timeout=60):
        with self._sem:
            with self._in_use_lock:
                if self.closed:
                    # close() 已标记关闭并杀掉全部 worker：拒绝新命令，
                    # 由调用方回退独立进程模式。若放行，worker.run 会在
                    # 发现进程已死后 _restart() 复活孤儿 perl 进程
                    # （池已不在缓存中，空闲回收计时器也不会再触发）。
                    raise _PoolExecutionError(_("ExifTool 进程池已关闭"))
                self._in_use += 1
            try:
                with self._lock:
                    worker = None
                    for i in range(self.size):
                        w = self.workers[self._next]
                        self._next = (self._next + 1) % self.size
                        if not w.dead:
                            worker = w
                            break
                    if worker is None:
                        raise _PoolExecutionError(_("ExifTool 常驻进程池全部失效"))
                return worker.run(args, timeout)
            finally:
                with self._in_use_lock:
                    self._in_use -= 1

    def close(self):
        """关闭全部常驻进程；有命令在途时返回 False（由调用方延后重试）"""
        with self._in_use_lock:
            if self._in_use > 0:
                return False
            # 与 run() 的 closed 检查处于同一把锁：closed 置位后任何
            # 新到达的命令都会在进入前被拒绝，不会出现
            # "close 完成后 worker 被 _restart() 复活"的孤儿进程竞态
            self.closed = True
        for w in getattr(self, 'workers', []):
            try:
                w.dead = True
                w._kill()
            except Exception:
                pass
        # 释放 worker 引用并移出存活集合：否则已关闭的池对象仍被模块级
        # 容器持有（含全部 worker 与进程对象）。close 可能被空闲回收与
        # 进程退出重复调用，discard 对不存在的对象安全
        self.workers = []
        try:
            _live_pools.discard(self)
        except Exception:
            pass
        return True


_pool_lock = threading.Lock()
_pool_cache = {}
# 存活进程池的弱引用集合：仅供模块级退出回调使用，不阻止对象回收
_live_pools = weakref.WeakSet()


def _close_pools_at_exit():
    """解释器退出时关闭仍存活（尚未关闭）的 ExifTool 常驻进程池"""
    for pool in list(_live_pools):
        try:
            pool.close()
        except Exception:
            pass


atexit.register(_close_pools_at_exit)
_pool_idle_timer = None
# 池创建失败后的重试冷却（秒）：期间直接返回 None，
# 避免 exiftool 不可用时每次写入都重复构造整个进程池（数十次进程启动）
_POOL_RETRY_COOLDOWN = 5.0
# tool_path -> 最近一次池创建失败的时间（monotonic）
_pool_fail_time = {}
# 最后一次 exiftool 调用后空闲多久自动关闭常驻进程池
EXIFTOOL_POOL_IDLE_SECONDS = 30


def _get_pool(tool_path):
    """获取常驻进程池；已关闭/不存在的池自动重建，启动失败返回 None"""
    with _pool_lock:
        pool = _pool_cache.get(tool_path)
        if pool is not None and not pool.closed:
            return pool
        last_fail = _pool_fail_time.get(tool_path, 0)
        if time.monotonic() - last_fail < _POOL_RETRY_COOLDOWN:
            return None
        try:
            pool = _ExifToolPool(EXIFTOOL_MAX_CONCURRENT, tool_path)
            _pool_fail_time.pop(tool_path, None)
        except Exception:
            log_exc('ExifTool 常驻进程池创建失败')
            _pool_fail_time[tool_path] = time.monotonic()
            pool = None
        if pool is not None:
            _pool_cache[tool_path] = pool
        return pool


def close_exiftool_pool():
    """关闭 ExifTool 常驻进程池，释放全部 perl 进程

    任务执行完毕后调用；下次任何写入任务开始时 _get_pool 会自动重建。
    供外部任务收尾调用，也由空闲计时器自动触发。
    若关闭时仍有命令在途（空闲回收与执行竞争的竞态），
    保留该池并推迟到下一个空闲周期再关闭。
    """
    global _pool_cache, _pool_idle_timer
    with _pool_lock:
        if _pool_idle_timer is not None:
            _pool_idle_timer.cancel()
            _pool_idle_timer = None
        still_busy = {}
        for path, pool in _pool_cache.items():
            if pool.close():
                continue
            still_busy[path] = pool
        if still_busy:
            # 有命令在途：池保持可用（closed=False），空闲周期结束后再关
            _pool_cache = still_busy
            t = threading.Timer(EXIFTOOL_POOL_IDLE_SECONDS, close_exiftool_pool)
            t.daemon = True
            _pool_idle_timer = t
            t.start()
        else:
            _pool_cache = {}


def _arm_pool_idle_close():
    """每次成功使用池后重置空闲计时器：空闲超过阈值自动关闭池"""
    global _pool_idle_timer
    with _pool_lock:
        if _pool_idle_timer is not None:
            _pool_idle_timer.cancel()
        t = threading.Timer(EXIFTOOL_POOL_IDLE_SECONDS, close_exiftool_pool)
        t.daemon = True
        _pool_idle_timer = t
        t.start()


# 独立进程模式（常驻池故障回退路径）的信号量：限制并发 exiftool 子进程数
_exiftool_semaphore = threading.BoundedSemaphore(EXIFTOOL_MAX_CONCURRENT)


def _system_codepage():
    """Windows 活动代码页（中文系统=936/GBK，英文=1252）。

    subprocess 经 CreateProcessW 传参后 ExifTool 侧得到的是系统代码页字节串；
    常驻池 stdin 通道也必须用该编码写文件名参数。
    """
    if os.name == 'nt':
        try:
            import ctypes
            return int(ctypes.windll.kernel32.GetACP())
        except Exception:
            pass
    return 65001


def _get_stat(file_path):
    """读取文件的访问/修改/创建时间戳

    创建时间（crtime）的获取与 media_utils.get_file_creation_datetime 一致：
      - macOS/BSD: st_birthtime（真正的创建时间）
      - Windows: st_ctime（文件创建时间）
      - Linux: 无可移植 API，返回 None（恢复时跳过创建时间）
    """
    s = os.stat(file_path)
    crtime = None
    if hasattr(s, 'st_birthtime') and s.st_birthtime and s.st_birthtime > 0:
        crtime = s.st_birthtime
    elif platform.system() == 'Windows':
        crtime = s.st_ctime
    return s.st_atime, s.st_mtime, crtime


def _set_creation_time_macos(path, ts):
    """macOS: 通过 setattrlist(2) 设置文件创建时间（st_birthtime）"""
    import ctypes
    import ctypes.util

    ATTR_BIT_MAP_COUNT = 5
    ATTR_CMN_CRTIME = 0x00000200

    class _AttrList(ctypes.Structure):
        _fields_ = [
            ("bitmapcount", ctypes.c_ushort),
            ("reserved", ctypes.c_ushort),
            ("commonattr", ctypes.c_uint32),
            ("volattr", ctypes.c_uint32),
            ("dirattr", ctypes.c_uint32),
            ("fileattr", ctypes.c_uint32),
            ("forkattr", ctypes.c_uint32),
        ]

    class _TimeSpec(ctypes.Structure):
        _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]

    libc_name = ctypes.util.find_library("c") or "/usr/lib/libc.dylib"
    libc = ctypes.CDLL(libc_name, use_errno=True)
    attrlist = _AttrList()
    attrlist.bitmapcount = ATTR_BIT_MAP_COUNT
    attrlist.commonattr = ATTR_CMN_CRTIME
    sec = int(ts)
    buf = _TimeSpec(sec, int((ts - sec) * 1e9))
    ret = libc.setattrlist(os.fsencode(os.fspath(path)),
                           ctypes.byref(attrlist), ctypes.byref(buf),
                           ctypes.sizeof(buf), 0)
    if ret != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), os.fspath(path))


def _set_creation_time_windows(path, ts):
    """Windows: 通过 SetFileTime 设置文件创建时间"""
    import ctypes
    from ctypes import wintypes

    # 仅需写属性权限：GENERIC_WRITE 在只读文件/被占用文件上会被拒绝，
    # 而 SetFileTime 只需要 FILE_WRITE_ATTRIBUTES；共享删除避免阻塞其它程序
    FILE_WRITE_ATTRIBUTES = 0x0100
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    FILE_SHARE_DELETE = 0x00000004
    OPEN_EXISTING = 3
    FILE_ATTRIBUTE_NORMAL = 0x00000080
    INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
    # Unix 时间戳 → FILETIME（1601-01-01 起的 100 纳秒计数）
    EPOCH_DIFF_100NS = 116444736000000000

    class _FileTime(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD),
                    ("dwHighDateTime", wintypes.DWORD)]

    kernel32 = ctypes.windll.kernel32
    # 必须声明 restype/argtypes：默认 restype=c_int 会把 64 位句柄
    # 截断为 32 位，导致 INVALID_HANDLE_VALUE 比较与 CloseHandle 出错
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel32.SetFileTime.restype = wintypes.BOOL
    kernel32.SetFileTime.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.CreateFileW(
        os.fspath(path), FILE_WRITE_ATTRIBUTES,
        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
        None, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None)
    if handle == INVALID_HANDLE_VALUE or handle is None:
        raise ctypes.WinError()
    try:
        ft_value = int(ts * 10_000_000) + EPOCH_DIFF_100NS
        ctime = _FileTime(ft_value & 0xFFFFFFFF, (ft_value >> 32) & 0xFFFFFFFF)
        # 只传 lpCreationTime，访问/修改时间传 None 表示不改动
        if not kernel32.SetFileTime(handle, ctypes.byref(ctime), None, None):
            raise ctypes.WinError()
    finally:
        kernel32.CloseHandle(handle)


def _set_creation_time(file_path, crtime):
    """设置文件创建时间（macOS/Windows），不支持的平台静默跳过

    恢复时间戳失败不应让已成功的元数据写入被判定失败，
    因此异常只记录不上抛。
    """
    if crtime is None:
        return
    try:
        system = platform.system()
        if system == 'Darwin':
            _set_creation_time_macos(file_path, crtime)
        elif system == 'Windows':
            _set_creation_time_windows(file_path, crtime)
        # Linux: 无可移植的创建时间修改 API，跳过
    except Exception:
        log_exc()


def _restore_times(file_path, atime, mtime, crtime):
    """恢复文件的访问/修改/创建时间（写文件后调用）"""
    os.utime(file_path, (atime, mtime))
    _set_creation_time(file_path, crtime)


def _now_str():
    # 毫秒精度：同一秒内多次备份保留时不会被互相覆盖
    return datetime.now().strftime('%Y%m%d-%H%M%S%f')[:-3]


def _exif_datetime_from_tags(tags):
    """从 exifread 解析出的 tags 中提取拍摄日期

    Returns:
        datetime or None: 解析成功返回 datetime 对象，失败返回 None
    """
    for tag in ['EXIF DateTimeOriginal', 'Image DateTime', 'EXIF DateTimeDigitized']:
        if tag in tags:
            # 部分相机/软件写入的日期带尾随空格（如 "2024:03:04 05:06:07 "），
            # 不 strip 会导致 strptime 全部失败、日期被判为无
            dt_str = str(tags[tag]).strip()
            if dt_str:
                for fmt in ['%Y:%m:%d %H:%M:%S', '%Y-%m-%d %H:%M:%S']:
                    try:
                        return datetime.strptime(dt_str, fmt)
                    except ValueError:
                        continue
    return None


def _can_exifread(file_path):
    """扩展名是否在 exifread 可识别范围内（否则 exifread 会打印 unrecognized）"""
    ext = os.path.splitext(os.fspath(file_path))[1].lower()
    return ext in EXIFREAD_EXTENSIONS


def read_exif_datetime(file_path):
    """读取图像文件的 EXIF 拍摄日期

    按优先级尝试三种 EXIF 标签：
      - DateTimeOriginal（原始拍摄日期）
      - Image DateTime（图像修改日期）
      - DateTimeDigitized（数字化日期）

    Args:
        file_path: 文件路径

    Returns:
        datetime or None: 解析成功返回 datetime 对象，失败返回 None
        如果 EXIF 中存在日期标签但解析失败，返回 None
    """
    # 音频/视频/GIF/BMP 等 exifread 不能识别的格式直接返回 None：
    # exifread 会向标准输出打印 "File format not recognized."，且拿不到标签
    if not _can_exifread(file_path):
        return None
    try:
        with open(file_path, 'rb') as f:
            tags = exifread.process_file(f, details=False)
        return _exif_datetime_from_tags(tags)
    except Exception:
        # exifread 对畸形文件可能抛 TypeError/IndexError/AttributeError/
        # UnicodeDecodeError 等非标准异常，统一兜底避免打穿调用线程
        log_exc()
        return None


def extract_exif_metadata(file_path):
    """一次解析 EXIF 同时提取拍摄日期与 GPS 坐标

    扫描阶段对同一图像文件只解析一次 EXIF，
    避免 read_exif_datetime + extract_exif_gps 各自打开文件重复解析。

    Args:
        file_path: 文件路径

    Returns:
        tuple: (拍摄日期, 纬度, 经度, 高度)，失败返回 (None, None, None, None)
    """
    if not _can_exifread(file_path):
        return None, None, None, None
    try:
        with open(file_path, 'rb') as f:
            tags = exifread.process_file(f, details=False)
    except Exception:
        # exifread 对畸形文件可能抛非标准异常（见 read_exif_datetime 说明）
        log_exc()
        return None, None, None, None
    return _exif_datetime_from_tags(tags), *_gps_from_tags(tags)


def read_quicktime_datetime(file_path):
    """从 QuickTime 视频文件中读取创建日期

    通过解析 QuickTime 的二进制容器格式（atom 结构）来提取创建时间。
    QuickTime 时间基准是 1904-01-01（Mac 标准纪元）。
    使用增量读取方式避免将整个大视频文件加载到内存。

    Args:
        file_path: 视频文件路径

    Returns:
        datetime or None: 解析成功返回本地时间，失败返回 None
    """
    ATOM_HEADER_SIZE = 8
    try:
        with open(file_path, 'rb') as f:
            # 逐层查找 moov → mvhd，只读取 atom header 和必要的 payload
            def _find_moov(fh, file_size):
                pos = 0
                while pos + ATOM_HEADER_SIZE <= file_size:
                    fh.seek(pos)
                    header = fh.read(ATOM_HEADER_SIZE)
                    if len(header) < ATOM_HEADER_SIZE:
                        break
                    atom_size, atom_type = struct.unpack('>I4s', header)
                    header_len = ATOM_HEADER_SIZE
                    if atom_size == 1:
                        # 64 位扩展尺寸（QuickTime 合法值），否则逐字节扫描大文件会卡死；
                        # atom 头共 16 字节，数据区从 pos+16 开始
                        ext = fh.read(8)
                        if len(ext) < 8:
                            break
                        atom_size = struct.unpack('>Q', ext)[0]
                        header_len = ATOM_HEADER_SIZE + 8
                    if atom_size == 0:
                        # 0 表示延伸至文件尾（规范允许），按文件尾处理
                        atom_size = file_size - pos
                    # 损坏防护：atom_size 小于实际头长（32 位头 8 字节、64 位头 16 字节）
                    # 是非法值。若不拦截，每次 pos 仅前进几个字节，大文件会被逐字节
                    # seek/read 拖慢
                    if atom_size < header_len:
                        break
                    if atom_type == b'moov':
                        # 返回 moov 数据区起始位置与数据长度（跳过 8/16 字节头），
                        # 外层据此搜索 mvhd；不能固定按 8 字节头偏移
                        return pos + header_len, atom_size - header_len
                    pos += atom_size
                return None, None

            f.seek(0, 2)
            file_size = f.tell()
            if file_size < ATOM_HEADER_SIZE:
                return None

            moov_pos, moov_size = _find_moov(f, file_size)
            if moov_pos is None or moov_size is None:
                return None

            # 在 moov atom 中查找 'mvhd'（moov_pos 已是数据区起始，不重复加头长）
            moov_end = min(moov_pos + moov_size, file_size)
            search_pos = moov_pos
            while search_pos + ATOM_HEADER_SIZE <= moov_end:
                f.seek(search_pos)
                sub_header = f.read(ATOM_HEADER_SIZE)
                if len(sub_header) < ATOM_HEADER_SIZE:
                    break
                sub_size, sub_type = struct.unpack('>I4s', sub_header)
                header_len = ATOM_HEADER_SIZE
                if sub_size == 1:
                    # 64 位扩展尺寸（QuickTime 合法值，大视频的 free/wide 常见）：
                    # atom 头共 16 字节；不处理会按 1 字节步进逐字节扫描 moov，
                    # 通常再也找不到 mvhd，返回 None（与 _find_moov 的处理保持一致）
                    ext = f.read(8)
                    if len(ext) < 8:
                        break
                    sub_size = struct.unpack('>Q', ext)[0]
                    header_len = ATOM_HEADER_SIZE + 8
                    if sub_size < header_len:
                        break
                elif sub_size == 0:
                    # 0 表示延伸至 moov 末尾（规范允许）
                    sub_size = moov_end - search_pos
                elif sub_size < ATOM_HEADER_SIZE:
                    # 损坏防护：2~7 是非法尺寸（atom 头至少 8 字节）
                    break
                if sub_type == b'mvhd':
                    # mvhd: 读取版本字节和 creation time
                    # 布局：atom头 + 1字节版本 + 3字节flags，
                    # v0: creation_time 4字节（偏移 +4）；v1: creation_time 8字节（偏移 +4）
                    read_len = min(sub_size, header_len + 28)
                    f.seek(search_pos)
                    mvhd_data = f.read(read_len)
                    if len(mvhd_data) < header_len + 5:
                        break
                    ver = mvhd_data[header_len]
                    if ver == 0:
                        qt_time = struct.unpack('>I', mvhd_data[header_len + 4:header_len + 8])[0]
                    else:
                        if len(mvhd_data) < header_len + 12:
                            break
                        qt_time = struct.unpack('>Q', mvhd_data[header_len + 4:header_len + 12])[0]
                    # creation_time=0 表示未设置（ExifTool 显示 0000:00:00），
                    # 不能按 1904 纪元解析成 1904-01-01 这个“有效日期”
                    if qt_time <= 0:
                        return None
                    utc_dt = (datetime(1904, 1, 1) + timedelta(seconds=qt_time)).replace(tzinfo=timezone.utc)
                    return utc_dt.astimezone().replace(tzinfo=None)
                search_pos += sub_size
    except (OSError, ValueError, KeyError, struct.error, MemoryError, OverflowError):
        log_exc()
    return None


def _exif_ratio_value(v):
    """将 exifread 的 Ratio/数值安全转换为 float（0 分母/异常返回 None）"""
    try:
        if hasattr(v, 'num'):
            den = float(getattr(v, 'den', 1))
            if den == 0:
                return None
            return float(v.num) / den
        return float(v)
    except (AttributeError, ValueError, TypeError, ZeroDivisionError):
        return None


def _ratio_deg_to_float(values):
    """将度/分/秒三元组安全转换为十进制度数，失败返回 None"""
    try:
        if len(values) != 3:
            return None
        parts = [_exif_ratio_value(v) for v in values]
        if any(p is None for p in parts):
            return None
        return parts[0] + parts[1] / 60 + parts[2] / 3600
    except Exception:
        return None


def _safe_pil_rational(value):
    """把 Pillow 的 IFDRational/数值安全转成 float，失败返回 None。

    Pillow <12 的 IFDRational.__float__ 在分母为 0 时抛 ZeroDivisionError，
    12.x 则返回 nan；两者都视为“不可用分量”，避免整份 GPS 被丢弃或
    每次扫描写一条 ERROR traceback。
    """
    try:
        f = float(value)
    except (ZeroDivisionError, OverflowError, ValueError, TypeError):
        return None
    return f if math.isfinite(f) else None


def _pil_dms_to_degrees(parts):
    """Pillow 的 (度, 分, 秒) 转十进制度数；度缺失/结构非法返回 None。

    分/秒分量为 0/0（EXIF 中常见占位）或不可用时按 0 处理，
    不因单个占位分量丢掉仍然合法的度/分。
    """
    try:
        if len(parts) != 3:
            return None
    except TypeError:
        return None
    deg = _safe_pil_rational(parts[0])
    if deg is None:
        return None
    minutes = _safe_pil_rational(parts[1])
    seconds = _safe_pil_rational(parts[2])
    return deg + (minutes or 0.0) / 60 + (seconds or 0.0) / 3600


def to_degrees(value):
    """将十进制度数转换为 (度, 分, 秒) 格式（带进位处理）

    EXIF 标准使用度/分/秒的分数形式存储 GPS 坐标。
    例如：116.39747° 转换为 ((116,1), (23,1), (50892000,1e6))

    采用整数运算（秒分辨率 1/1e6 ≈ 2.8e-10 度 ≈ 0.003 厘米）：
      - 避免浮点乘除产生长尾小数（如 0.0399999999999992）
      - 与 ExifTool 写入路径（RAW/视频/音频）精度一致，
        保证粘贴的坐标写入不同文件后数值位数不丢失
      - 分母固定 1e6 且 3600 含因子 9：输入为 6 位小数（手机照片
        标准）时组合值整除 9，约分后分母仅含 2/5 因子，Windows
        资源管理器属性栏等十进制回读显示为有限小数，无 0.5887888889
        类长尾
    分子上限 < 60 * DEN = 6e7，低于 EXIF Rational 的 32 位上限
    （4.29e9），可被 piexif 正常序列化。

    Args:
        value: 十进制度数值

    Returns:
        tuple: ((度, 分母), (分, 分母), (秒, 分母))
    """
    DEN = 1_000_000  # 秒的表示精度：1/1e6 秒 ≈ 2.8e-10 度
    total = round(value * 3600 * DEN)  # 总"单位秒"，整数
    d, rem = divmod(total, 3600 * DEN)
    m, s = divmod(rem, 60 * DEN)
    return ((d, 1), (m, 1), (s, DEN))


def _parse_video_time_detailed(time_str):
    """解析视频时间字符串，返回 (datetime 或 None, 是否含时区信息)

    Returns:
        tuple: (datetime 或 None, bool)
            bool 为 True 表示输入带时区信息（Z 后缀/UTC/±HH:MM），
            返回值已是本地时区 naive 时间；False 表示输入为无时区
            裸时间，未经任何转换。
    """
    try:
        if time_str is None:
            return None, False
        # 统一去首尾空白：ExifTool 输出/外部文件可能带尾随空格或换行，
        # 不 strip 会让后续所有 strptime 格式匹配失败
        time_str = str(time_str).strip()
        if not time_str:
            return None, False
        common_formats = [
            "%Y:%m:%d %H:%M:%S",
            "%Y-%m-%d %H:%M:%S",
            "%Y/%m/%d %H:%M:%S",
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%dT%H:%M:%SZ",
            "%Y-%m-%dT%H:%M:%S.%fZ",
            # 仅日期（如 Vorbis:Date "2022-03-04"、ID3:RecordingTime 日期部分）：
            # 取当日 00:00:00；纯年份/年月等不完整日期不猜测，避免伪造月日
            "%Y-%m-%d",
            "%Y/%m/%d",
            "%Y:%m:%d",
        ]
        is_utc = False
        # 小数秒超过 6 位（纳秒时间戳）：%f 只接受 1~6 位，先截断到微秒，
        # 否则高精度记录仪/部分手机导出的时间会被静默丢弃
        time_str = re.sub(r'\.(\d{6})\d+', r'.\1', time_str)
        # 兼容小写 z 与大小写混合的 UTC 后缀（部分非标准生成器输出），统一按 UTC 处理
        if time_str[-1:] in ('Z', 'z') or 'UTC' in time_str.upper():
            is_utc = True
            time_str = re.sub(r'(?i)z$', '', time_str).strip()
            time_str = re.sub(r'(?i)\s*utc\s*$', '', time_str).strip()

        # 显式时区偏移（ExifTool 常输出 ...+08:00 / ...-05:00）：
        # 用带 %z 的格式解析，再转成本地时间，保证与照片/GPX 的
        # 本地 naive 时间在同一时间线上比较。
        offset_formats = [
            "%Y:%m:%d %H:%M:%S%z",
            "%Y-%m-%d %H:%M:%S%z",
            "%Y/%m/%d %H:%M:%S%z",
            "%Y-%m-%dT%H:%M:%S%z",
            "%Y-%m-%dT%H:%M:%S.%f%z",
        ]
        for fmt in offset_formats:
            try:
                aware = datetime.strptime(time_str.strip(), fmt)
                return aware.astimezone().replace(tzinfo=None), True
            except ValueError:
                continue

        for fmt in common_formats:
            try:
                parsed = datetime.strptime(time_str, fmt.replace('Z', ''))
                if is_utc:
                    utc_time = parsed.replace(tzinfo=timezone.utc)
                    return utc_time.astimezone().replace(tzinfo=None), True
                return parsed, False
            except ValueError:
                continue
    except Exception:
        log_exc('时间字符串解析异常')
    return None, False


def parse_video_time(time_str):
    """解析视频文件的时间字符串（自动处理 UTC 到本地时间的转换）

    视频文件通常使用 UTC 时间存储（带 Z 后缀），
    此函数会自动将其转换为本地时区。

    Args:
        time_str: 时间字符串（支持多种格式，可能带 Z 后缀）

    Returns:
        datetime or None: 本地时间
    """
    dt, _ = _parse_video_time_detailed(time_str)
    return dt


def get_exiftool_path():
    """查找 ExifTool 可执行文件的路径

    搜索顺序：
      1. 系统 PATH 环境变量
      2. 配置文件中定义的常见安装路径
      3. 应用程序目录

    Returns:
        str or None: ExifTool 的完整路径，未找到返回 None
    """
    import sys
    system = platform.system()

    if system == "Windows":
        names = ['exiftool.exe', 'exiftool(-k).exe']
        sysdirs = os.environ.get('PATH', '').split(os.pathsep)
        from config import WINDOWS_EXIFTOOL_PATHS
        sysdirs += WINDOWS_EXIFTOOL_PATHS
    else:
        names = ['exiftool']
        sysdirs = os.environ.get('PATH', '').split(os.pathsep)
        from config import UNIX_EXIFTOOL_PATHS
        sysdirs += UNIX_EXIFTOOL_PATHS

    app_dir = get_app_dir()
    if getattr(sys, 'frozen', False):
        # PyInstaller 冻结布局：onefile 的 app_dir 为 _MEIPASS 临时解包目录，
        # 其父目录并非程序目录（Linux 上常为 /tmp 或用户临时目录）——不能把
        # 父目录及其 exiftool 子目录当作内置工具位置搜索，避免误用无关文件。
        sysdirs = [os.path.join(app_dir, 'exiftool'), app_dir] + sysdirs
    else:
        project_root = os.path.dirname(app_dir)
        bundled_dir = os.path.join(app_dir, 'exiftool')
        bundled_dir_root = os.path.join(project_root, 'exiftool')
        sysdirs = [bundled_dir, bundled_dir_root, app_dir, project_root] + sysdirs

    for path in sysdirs:
        for n in names:
            fp = os.path.join(path, n)
            if os.path.isfile(fp):
                if system == "Windows" or os.access(fp, os.X_OK):
                    return fp
    return None


# 内置 Perl 可运行性探测缓存：perl 可执行路径 -> True(可用) / False(已判定失败)
_bundled_perl_state = {}
# 瞬时失败（探测超时/启动期 OSError 等）的冷却截止时间：perl 路径 -> monotonic 秒。
# 冷却期结束且 check_exiftool() 复测成功前，仍回退为直接运行 exiftool，
# 避免一次偶发慢启动把内置 Perl 永久禁用，也避免在未复测时贸然使用。
_bundled_perl_retry_at = {}
# 内置 Perl 瞬时失败后的重试冷却时间（秒）
_BUNDLED_PERL_RETRY_SECONDS = 30.0


def _bundled_perl_candidate(exiftool_path=None):
    """返回内置 Perl 可执行文件路径（不检查失败/冷却状态）；不存在返回 None。"""
    if platform.system() == 'Windows':
        return None
    if exiftool_path is None:
        exiftool_path = get_exiftool_path()
    if not exiftool_path:
        return None
    try:
        base = os.path.dirname(os.path.abspath(os.fspath(exiftool_path)))
    except Exception:
        return None
    cand = os.path.join(base, 'perl', 'bin', 'perl')
    if os.path.isfile(cand) and os.access(cand, os.X_OK):
        return cand
    return None


def get_bundled_perl(exiftool_path=None):
    """查找随 ExifTool 一起分发的内置 Perl 解释器

    分发时可在 exiftool/ 下放置 perl/ 运行时（perl/bin/perl 与 perl/lib/...，
    以 -Duserelocatableinc 构建，@INC 相对可执行文件定位）。存在时以
    [内置 perl, exiftool 脚本] 启动，彻底摆脱对系统 perl 与脚本 shebang 的
    依赖。Windows 的 exiftool.exe 自带 Perl，无需此路径。

    check_exiftool() 已判定某个内置 perl 确定性无法运行时缓存该状态，
    本函数对该 perl 返回 None；曾瞬时失败（超时/OSError）的 perl 在冷却
    期内或复测成功前也返回 None，使 exiftool_command() 回退为直接运行
    exiftool，同时保留 check_exiftool() 冷却后重试第一级的机会。
    """
    cand = _bundled_perl_candidate(exiftool_path)
    if not cand:
        return None
    if _bundled_perl_state.get(cand) is False:
        return None
    if cand in _bundled_perl_retry_at:
        # 瞬时失败过：冷却期结束后仍需 check_exiftool() 复测成功才恢复使用
        return None
    return cand


def _bundled_perl_retry_ready():
    """是否存在冷却已到期、可由 check_exiftool() 重新探测的内置 Perl。"""
    if not _bundled_perl_retry_at:
        return False
    now = time.monotonic()
    for deadline in list(_bundled_perl_retry_at.values()):
        if now >= deadline:
            return True
    return False


def exiftool_command(exiftool_path, args=None):
    """构造 ExifTool 调用命令列表（含可选内置 Perl 解释器前缀）

    有内置 Perl 且探测未失败时返回 ``[perl, exiftool_path, *args]``，否则返回
    ``[exiftool_path, *args]``（依赖 exiftool 脚本 shebang 或系统 exe）。
    """
    perl = get_bundled_perl(exiftool_path)
    cmd = [perl, exiftool_path] if perl else [exiftool_path]
    if args:
        cmd.extend(args)
    return cmd


def _exiftool_path_arg(path):
    """把传给 ExifTool 的文件路径转为不会被选项/argfile 解析误读的安全参数。

    ExifTool 会把以 ``-`` 开头的命令行参数当作标签名/选项解析（例如路径栏输入
    相对目录 ``-backup`` 产生的 ``-backup/a.png``，或外部 .igtscan 里的 ``-foo``）；
    而 ``-stay_open`` 的 stdin 行过滤（``FilterArgfileLine``）会把 ``#`` 开头的行
    当注释丢弃、并剥除前导空白，使 ``'#foo'`` / ``' foo'`` 指向错误或同名文件。
    这三类非空路径统一转为绝对路径（以 ``/`` 或盘符开头，避开上述特殊行首），
    普通相对/绝对路径原样保留以兼容既有参数形式；不使用裸 ``--``（实测在
    stay_open 协议下会卡死超时）。空串保持原样，由池入口回退独立进程处理，
    避免 ``abspath('')`` 把空路径变成当前工作目录导致误扫整个目录。
    """
    s = os.fspath(path)
    if isinstance(s, bytes):
        s = os.fsdecode(s)
    if s and (s.startswith(('-', '#')) or s[0].isspace()):
        return os.path.abspath(s)
    return s


def _run_exiftool_probe(cmd, si):
    """运行一次 ``-ver`` 探测命令（超时 5 秒、UTF-8 输出）。"""
    return subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding='utf-8', timeout=5,
        startupinfo=si, errors='replace', stdin=subprocess.DEVNULL)


def _argfile_line(arg):
    """把单个参数编码为 ExifTool ``-@`` UTF-8 参数文件中的一行

    ExifTool ``FilterArgfileLine`` 对普通行只做前导空白裁剪与行尾 CR/LF 去除，
    不会剥离双引号、也不会处理 ``$``/``@``，因此普通参数直接原样一行最可靠
    （实测尾部空格同样保留）。空参数用 ``#[CSTR]`` 空体表示（产出空串参数）。
    ``#[CSTR]`` 模式会给 ``$``/``@`` 注入无法消除的反斜杠，且有 ``#`` 注释、
    前导空白歧义，这类非普通行参数抛 ValueError 交由调用方回退直接 argv。
    """
    a = os.fspath(arg) if isinstance(arg, os.PathLike) else str(arg)
    if a == '':
        return '#[CSTR]'
    if (not a.startswith('#') and not a[0].isspace()
            and '\n' not in a and '\r' not in a):
        return a
    raise ValueError(f'参数不适合直接写入 argfile: {a!r}')


def _invoke_exiftool_independent(tool_path, args, timeout):
    """独立进程执行 ExifTool（池回退路径共用），返回 ``subprocess.CompletedProcess``

    - 所有独立调用统一 ``stdin=subprocess.DEVNULL``：避免继承父进程控制台/管道
      导致 ``exiftool(-k).exe`` 的 ``-pause``（``-k``）退出分支阻塞等待按键。
    - Windows 下经临时 UTF-8 ``-@`` 参数文件传递参数，并在 ``-@`` 之前加
      ``-charset filename=utf8``：Windows 命令行 argv 经系统代码页转换无法承载
      非 ACP 字符，而 UTF-8 参数文件配合 charset 可无损传输任意 Unicode 文件名
      且杜绝 ACP 字节被 UTF-8 嗅探误判。临时文件在 ``finally`` 中清理；若遇
      极个别不适合参数文件的参数则回退直接 argv（仍关闭 stdin）。
    - 非 Windows 平台保持原有 argv 直传方式。
    """
    run_kw = dict(
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding='utf-8', timeout=timeout,
        startupinfo=get_startupinfo(), errors='replace',
        stdin=subprocess.DEVNULL)
    return _run_exiftool_with_argfile(tool_path, args, run_kw)


def run_exiftool_binary(tool_path, args, timeout):
    """独立进程执行 ExifTool 并返回**原始二进制 stdout**（供 ``-b`` 预览图提取等）。

    与文本版 ``_invoke_exiftool_independent`` 共用 Windows UTF-8 ``-@`` 参数文件 +
    ``-charset filename=utf8`` 通道（避免非 ACP 文件名在 Windows 窄字符 argv 中变 ``?``），
    但不开启 ``text=True``，确保 JPEG/RAW 预览字节流不被 UTF-8 解码破坏。
    """
    run_kw = dict(
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=timeout, startupinfo=get_startupinfo(),
        stdin=subprocess.DEVNULL)
    return _run_exiftool_with_argfile(tool_path, args, run_kw)


def _run_exiftool_with_argfile(tool_path, args, run_kw):
    """按平台选择 UTF-8 参数文件（Windows）或直传 argv（其它平台）执行 ExifTool。"""
    if os.name == 'nt':
        tmp_path = None
        try:
            lines = [_argfile_line(a) for a in args]
            fd, tmp_path = tempfile.mkstemp(prefix='igt_et_', suffix='.args')
            with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as fh:
                fh.write('\n'.join(lines) + '\n')
            cmd = exiftool_command(
                tool_path, ['-charset', 'filename=utf8', '-@', tmp_path])
            return subprocess.run(cmd, **run_kw)
        except (ValueError, UnicodeEncodeError):
            # 极端非 plain 参数或孤立代理字符：安全回退直接 argv
            pass
        finally:
            if tmp_path is not None:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
    return subprocess.run(exiftool_command(tool_path, list(args)), **run_kw)


def _mark_bundled_perl_failed(perl_path, reason, transient=False):
    """缓存内置 Perl 运行失败状态并记录 warning。

    ``transient=True`` 表示瞬时失败（探测超时、启动期 OSError 等）：只写入
    冷却截止时间，冷却结束后 check_exiftool() 会重试第一级；``transient=False``
    （进程返回非 0 等确定性失败）才永久标记为不可用。
    """
    if transient:
        already = perl_path in _bundled_perl_retry_at
        _bundled_perl_retry_at[perl_path] = (
            time.monotonic() + _BUNDLED_PERL_RETRY_SECONDS)
        if not already:
            log_warning(
                f"内置 Perl 暂时无法运行（{reason}），"
                f"{int(_BUNDLED_PERL_RETRY_SECONDS)} 秒后重试；"
                f"期间回退为直接运行 ExifTool: {perl_path}")
        return
    _bundled_perl_retry_at.pop(perl_path, None)
    if _bundled_perl_state.get(perl_path) is False:
        return
    _bundled_perl_state[perl_path] = False
    log_warning(
        f"内置 Perl 无法运行（{reason}），回退为直接运行 ExifTool: "
        f"{perl_path}")


def check_exiftool():
    """检查 ExifTool 是否可用

    按三级顺序探测：
      1. 内置 Perl + exiftool 脚本（若放置了可重定位 Perl）；
      2. 直接运行 exiftool 脚本/app（依赖脚本 shebang 与系统 perl）；
      3. PATH 中的 exiftool 命令。
    第一级确定性失败（返回非 0）时永久缓存失败状态（记一次 warning），
    瞬时失败（TimeoutExpired / OSError）只进入冷却期、到期后再次重试；
    两种情况都立即回退到第二/三级。PATH 中也找不到 exiftool 时静默返回
    不可用，不再记录无意义的 ERROR 堆栈。

    Returns:
        tuple: (是否可用, 工具路径或可执行文件名)
    """
    exiftool_path = get_exiftool_path()
    si = get_startupinfo()
    if exiftool_path:
        cand = _bundled_perl_candidate(exiftool_path)
        # 仅当 perl 未被判定确定性失败，且不处于瞬时失败冷却期内才探测
        can_probe = bool(cand) and _bundled_perl_state.get(cand) is not False
        if can_probe:
            retry_at = _bundled_perl_retry_at.get(cand)
            if retry_at is not None and time.monotonic() < retry_at:
                can_probe = False
        if can_probe:
            try:
                r = _run_exiftool_probe([cand, exiftool_path, '-ver'], si)
            except (subprocess.TimeoutExpired, OSError) as exc:
                _mark_bundled_perl_failed(
                    cand, f'{type(exc).__name__}: {exc}', transient=True)
            except Exception as exc:
                _mark_bundled_perl_failed(
                    cand, f'{type(exc).__name__}: {exc}')
            else:
                if getattr(r, 'returncode', None) == 0:
                    _bundled_perl_state[cand] = True
                    _bundled_perl_retry_at.pop(cand, None)
                    return True, exiftool_path
                err = getattr(r, 'stderr', '') or ''
                _mark_bundled_perl_failed(
                    cand, f'返回码 {getattr(r, "returncode", "?")}: '
                          f'{str(err).strip()[:120]}')
        # 第二级：直接运行 exiftool 脚本/app（shebang + 系统 perl）。
        # 第一级成功时已提前返回，能走到这里说明内置 perl 缺失/失败/冷却中
        try:
            r = _run_exiftool_probe([exiftool_path, '-ver'], si)
        except (FileNotFoundError, subprocess.TimeoutExpired,
                OSError) as exc:
            log_warning(
                '直接运行 ExifTool 不可用（'
                f'{type(exc).__name__}: {exc}）')
        except Exception:
            log_exc()
        else:
            if getattr(r, 'returncode', None) == 0:
                return True, exiftool_path
    # 第三级：PATH 中的 exiftool
    try:
        r = _run_exiftool_probe(['exiftool', '-ver'], si)
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass
    except Exception:
        log_exc()
    else:
        if getattr(r, 'returncode', None) == 0:
            return True, 'exiftool'
    return False, None


def get_exiftool_cached():
    """获取 ExifTool 路径（带缓存，避免每个文件重复探测子进程）

    若上次判定不可用只是因为内置 Perl 处于瞬时失败冷却期，则冷却到期后
    允许重新探测一次，避免一次偶发超时让本会话永久失去 ExifTool。
    """
    with _exiftool_cache_lock:
        if (_exiftool_cache['available'] is None
                or (_exiftool_cache['available'] is False
                    and _bundled_perl_retry_ready())):
            _exiftool_cache['available'], _exiftool_cache['path'] = check_exiftool()
        return _exiftool_cache['available'], _exiftool_cache['path']


def _parse_exiftool_json(text):
    """解析 exiftool -j 输出，返回 dict 列表；非法/空输出返回 None"""
    if not text:
        return None
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, list):
        return None
    return [d for d in data if isinstance(d, dict)]


def _run_exiftool_json(targets, timeout=30):
    """用 exiftool -j -G -n 读取若干文件的元数据（只读）

    优先走常驻进程池（免去每文件启动一次 perl 进程的开销，批量扫描
    视频/RAW 时提速明显），池执行层故障时回退独立进程模式。
    返回解析后的 dict 列表；ExifTool 不可用或输出不可解析时返回 None。
    """
    available, tool_path = get_exiftool_cached()
    if not available:
        return None
    # 库边界归一化：允许调用方传 pathlib.Path，并消歧以 '-' 开头的相对路径
    targets = [_exiftool_path_arg(t) for t in targets]
    args = ['-j', '-G', '-n', *targets]
    pool = None
    try:
        pool = _get_pool(tool_path)
    except Exception:
        log_exc()
    if pool is not None:
        try:
            stdout_text, _stderr_text = pool.run(args, timeout=timeout)
            _arm_pool_idle_close()
            parsed = _parse_exiftool_json(stdout_text)
            if parsed is not None:
                return parsed
            # 池输出不可解析：回退独立进程再试一次（与写入路径策略一致）
        except _PoolExecutionError:
            pass
    try:
        with _exiftool_semaphore:
            r = _invoke_exiftool_independent(tool_path, args, timeout)
        if r.returncode != 0:
            return None
        return _parse_exiftool_json(r.stdout)
    except Exception:
        log_exc()
        return None


def _validate_location(location_info):
    """校验 GPS 写入坐标：必须为有限数值且在合法范围内

    NaN/Inf/越界/非数字值会写入损坏的 EXIF 或产生难以理解的报错，
    统一在写入前拦截，抛出带上下文信息的 ValueError。

    Returns:
        tuple: (纬度, 经度, 高度或 None)
    """
    try:
        lat = float(location_info['latitude'])
        lon = float(location_info['longitude'])
    except (KeyError, TypeError, ValueError):
        raise ValueError(_("无效的 GPS 坐标: ") + repr(location_info))
    if not (math.isfinite(lat) and math.isfinite(lon)):
        raise ValueError(_("GPS 坐标必须为有限数值"))
    if not -90 <= lat <= 90 or not -180 <= lon <= 180:
        raise ValueError(_("GPS 坐标超出有效范围: ") + f"({lat}, {lon})")
    alt = location_info.get('altitude')
    if alt is not None:
        try:
            alt = float(alt)
        except (TypeError, ValueError):
            raise ValueError(_("无效的 GPS 高度: ") + repr(alt))
        if not math.isfinite(alt):
            raise ValueError(_("GPS 高度必须为有限数值"))
    return lat, lon, alt


def _build_gps_exiftool_args(location_info):
    lat, lon, alt = _validate_location(location_info)
    args = [
        f'-GPSLatitude={lat}',
        f'-GPSLongitude={lon}',
        f'-GPSLatitudeRef={"N" if lat >= 0 else "S"}',
        f'-GPSLongitudeRef={"E" if lon >= 0 else "W"}',
    ]
    if alt is not None:
        # # 强制按原始数值写入：EXIF/XMP 的 GPSAltitudeRef 带 PrintConv，
        # 不加 # 时字符串 "1" 会被 ExifTool 逆映射成 0（海平面以上），
        # 负高度往返后变成正值（实测 ExifTool 13.33）
        args += [
            f'-GPSAltitude={abs(alt)}',
            f'-GPSAltitudeRef#={"0" if alt >= 0 else "1"}'
        ]
    else:
        # 高度为空 = 清除文件中原有的 GPS 高度标签，
        # 与 piexif 路径（整块替换 GPS IFD）行为保持一致
        args += ['-GPSAltitude=', '-GPSAltitudeRef=']
    return args


def jpeg_has_xmp(file_path):
    """判断 JPEG 是否包含 XMP APP1 标记段（只扫描标记段，不解码像素）

    piexif 只改写 EXIF 段，不会同步 XMP；仅在文件确实带 XMP 时才需要
    探测/同步 XMP 标签，避免对普通 JPEG 逐文件额外调用 ExifTool。
    """
    xmp_headers = (b'http://ns.adobe.com/xap/1.0/\x00',
                   b'http://ns.adobe.com/xmp/extension/\x00')
    try:
        with open(file_path, 'rb') as f:
            if f.read(2) != b'\xff\xd8':
                return False
            while True:
                b = f.read(1)
                if not b:
                    return False
                if b != b'\xff':
                    continue
                marker = f.read(1)
                while marker == b'\xff':
                    marker = f.read(1)
                if not marker:
                    return False
                code = marker[0]
                # EOI / SOS（压缩数据开始）：之后不会再有 APP 段
                if code in (0xD9, 0xDA):
                    return False
                # 无长度的独立标记（RST0-7 / TEM）
                if code == 0x01 or 0xD0 <= code <= 0xD7:
                    continue
                len_bytes = f.read(2)
                if len(len_bytes) < 2:
                    return False
                seg_len = int.from_bytes(len_bytes, 'big')
                if seg_len < 2:
                    return False
                if code == 0xE1:
                    payload_len = seg_len - 2
                    payload = f.read(min(payload_len, 64))
                    if any(payload.startswith(h) for h in xmp_headers):
                        return True
                    f.seek(payload_len - len(payload), 1)
                else:
                    f.seek(seg_len - 2, 1)
    except (OSError, ValueError):
        return False


def _sync_jpeg_xmp_gps(file_path, lat, lon, alt):
    """piexif 更新 JPEG EXIF GPS 后，同步文件中既有 XMP GPS 标签

    部分文件（视频转存、修图软件/相机直写 XMP）同时带有 XMP GPS；
    piexif 只替换 EXIF GPS IFD，旧 XMP 坐标/高度会残留并遮蔽新值。
    仅在 JPEG 确实含 XMP 段且经 ExifTool 探测到 XMP GPS 标签时同步，
    普通 JPEG 不产生额外 ExifTool 调用。失败只记日志，不回滚已成功的 EXIF 写入。
    """
    if not jpeg_has_xmp(file_path):
        return
    try:
        md_list = _run_exiftool_json([file_path])
        if not md_list:
            log_warning(
                f"无法探测 XMP GPS（ExifTool 不可用或读取失败），可能残留 XMP GPS: {file_path}")
            return
        md = md_list[0]
        if 'Error' in md:
            return
        if not any(k.startswith('XMP') and _has_gps_tag_key(k) for k in md):
            return
        args = [
            f'-XMP:GPSLatitude={lat}',
            f'-XMP:GPSLongitude={lon}',
        ]
        if alt is not None:
            args += [
                f'-XMP:GPSAltitude={abs(alt)}',
                f'-XMP:GPSAltitudeRef#={"0" if alt >= 0 else "1"}',
            ]
        else:
            args += ['-XMP:GPSAltitude=', '-XMP:GPSAltitudeRef=']
        _run_exiftool(args, file_path, strict=True)
    except RestorePendingError:
        raise
    except Exception:
        log_exc()


# 日期更新时需同步的既有 XMP 日期标签（ExifTool 默认组前缀键名）。
# 只同步文件里本来就有的标签，不给无 XMP 的文件新增 XMP 段；
# XMP:DateTime 对应 XMP-tiff:DateTime（-DateTime 在部分容器的映射）。
_XMP_DATE_SYNC_TAGS = (
    'XMP:CreateDate',
    'XMP:ModifyDate',
    'XMP:DateTimeOriginal',
    'XMP:DateTimeDigitized',
    'XMP:DateCreated',
    'XMP:DateTime',
)


def _collect_xmp_date_sync_args(file_path, date_str):
    """探测文件已存在的 XMP 日期标签，返回对应的 -XMP:xxx=... 参数列表。

    普通 JPEG 先用 jpeg_has_xmp 快速判断，无 XMP 时不启动 ExifTool；
    其它格式/含 XMP 的 JPEG 经常驻池只读探测一次（失败返回 [] 不抛出，
    调用方按无 XMP 处理，不阻断已成功的日期写入主流程）。
    """
    try:
        ext = os.path.splitext(os.fspath(file_path))[1].lower()
        if ext in PIE_SUPPORTED_EXTENSIONS and not jpeg_has_xmp(file_path):
            return []
        md_list = _run_exiftool_json([file_path])
        if not md_list:
            return []
        md = md_list[0]
        if not isinstance(md, dict) or 'Error' in md:
            return []
        return [f'-{key}={date_str}'
                for key in _XMP_DATE_SYNC_TAGS if key in md]
    except Exception:
        log_exc()
        return []


def _sync_jpeg_xmp_date(file_path, date_str):
    """piexif 更新 JPEG EXIF 日期后，同步文件中既有 XMP 日期标签

    仅在 JPEG 含 XMP 段且探测到相应 XMP 日期键时更新，避免 XMP 残留旧日期。
    覆盖 XMP:DateTime（XMP-tiff:DateTime）在内的全部候选日期标签。
    """
    args = _collect_xmp_date_sync_args(file_path, date_str)
    if not args:
        return
    try:
        _run_exiftool(args, file_path, strict=True)
    except RestorePendingError:
        raise
    except Exception:
        log_exc()


@_synchronized_file
def update_image_gps(file_path, location_info):
    """将 GPS 信息写入图像文件

    JPEG 优先使用 piexif 库（纯 Python，速度快），
    非 JPEG 图像（PNG/TIFF/WebP/HEIC 等）及 piexif 失败时自动走 ExifTool。
    处理过程中使用临时文件以确保数据安全。

    Args:
        file_path: 图像文件路径
        location_info: 包含 latitude, longitude, altitude 的字典
    """
    lat, lon, alt = _validate_location(location_info)
    orig_atime, orig_mtime, orig_crtime = _get_stat(file_path)
    ext = os.path.splitext(file_path)[1].lower()

    # 非 JPEG 图像（PNG/TIFF/WebP/HEIC/GIF/BMP 等）piexif 无法写入（insert 仅支持
    # JPEG/WebP，且无 EXIF 的 WebP 连 load 都会失败），直接走 ExifTool，
    # 不再「先失败一次打完整 traceback 日志再回退」
    if ext not in PIE_SUPPORTED_EXTENSIONS:
        _write_gps_with_exiftool(file_path, location_info, orig_atime, orig_mtime, orig_crtime)
        return

    # 同目录临时副本 + os.replace 原子替换；同目录不可写时抛错，
    # 由 except 分支回退 ExifTool（其写前备份与恢复路径更安全）。
    # _piexif_temp_path 本身也必须在 try 内：目录只读/配额满/权限限制时
    # mkstemp 会直接抛异常，若不捕获就会跳过 ExifTool 回退直接失败
    temp_path = None
    piexif_ok = False
    try:
        temp_path = _piexif_temp_path(file_path, ext)
        _copy_file(file_path, temp_path)
        exif_dict = piexif.load(temp_path)

        gps_ifd = {
            piexif.GPSIFD.GPSVersionID: (2, 2, 0, 0),
            piexif.GPSIFD.GPSLatitudeRef: b'N' if lat >= 0 else b'S',
            piexif.GPSIFD.GPSLatitude: to_degrees(abs(lat)),
            piexif.GPSIFD.GPSLongitudeRef: b'E' if lon >= 0 else b'W',
            piexif.GPSIFD.GPSLongitude: to_degrees(abs(lon))
        }

        if alt is not None:
            gps_ifd[piexif.GPSIFD.GPSAltitudeRef] = 0 if alt >= 0 else 1
            abs_alt = abs(alt)
            if abs(abs_alt - round(abs_alt)) < 1e-9:
                gps_ifd[piexif.GPSIFD.GPSAltitude] = (round(abs_alt), 1)
            else:
                # 厘米级精度（分母 100 = 0.01 米），避免截断原始数值位数
                numerator = round(abs_alt * 100)
                gps_ifd[piexif.GPSIFD.GPSAltitude] = (numerator, 100)

        exif_dict["GPS"] = gps_ifd
        piexif.insert(piexif.dump(exif_dict), temp_path)
        if os.path.getsize(temp_path) == 0:
            raise Exception(_("写入结果为空文件"))
        try:
            piexif.load(temp_path)
        except Exception:
            raise Exception(_("写入结果EXIF结构无效"))
        os.replace(temp_path, file_path)
        piexif_ok = True
    except Exception:
        log_exc()
        _write_gps_with_exiftool(file_path, location_info, orig_atime, orig_mtime, orig_crtime)
    finally:
        if temp_path and os.path.exists(temp_path):
            _safe_remove(temp_path)
    if piexif_ok:
        _sync_jpeg_xmp_gps(file_path, lat, lon, alt)
        _restore_times(file_path, orig_atime, orig_mtime, orig_crtime)


_SIG_HASH_CHUNK = 64 * 1024


def _file_state_sig(file_path):
    """文件状态签名（大小/时间/inode + 首尾内容摘要），判断写入失败后文件是否被改动

    仅靠 stat 元数据在 Windows 的 -overwrite_original_in_place 与 -P 组合下
    不可靠：ExifTool 就地覆写文件，inode/大小/修改时间可能全部不变
    （FAT/exFAT 时间戳粒度粗），会被误判为"未改动"而跳过恢复。追加首尾各
    64KiB 的 SHA-1 内容摘要兜底；读取失败返回 None，调用方按"文件可能已被
    改动"保守处理。
    """
    try:
        st = os.stat(file_path)
        h = hashlib.sha1()
        with open(file_path, 'rb') as f:
            h.update(f.read(_SIG_HASH_CHUNK))
            tail_offset = st.st_size - _SIG_HASH_CHUNK
            if tail_offset > 0:
                # 只多读末尾一段（小文件已全部读过，不重复读）
                f.seek(tail_offset)
                h.update(f.read(_SIG_HASH_CHUNK))
        digest = h.hexdigest()
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns,
            getattr(st, 'st_ctime_ns', None),
            getattr(st, 'st_ino', None),
            digest)


def _safe_remove(path):
    """删除临时/备份文件；任何异常都不向上抛出，只记一条警告日志。

    删除备份或 _exiftool_tmp 属于写入完成后的收尾动作：某些环境（沙箱、
    安全软件、权限策略）可能拦截删除并抛出非 OSError 的异常。清理失败
    只留下残留文件，不应把已经成功写入的成果判为失败，也不应中断整批
    处理流程，因此这里统一捕获 Exception 并告警，由用户择机手动清理。
    """
    try:
        if cleanup_utils.is_protected_backup_path(path):
            log_warning(f"备份处于延迟恢复保护中，暂不删除: {path}")
            return
    except Exception:
        log_exc()
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except Exception as e:
        # 删除被拒（SMB 卷/安全软件/权限策略）：先把文件截断为 0 字节，
        # 立即归还磁盘空间（避免成千上万个 30MB 备份白占十几 GB），
        # 残留空文件交给目录自动清理/用户择机清理。
        if cleanup_utils.truncate_release(path):
            log_warning(f"临时/备份文件删除失败（已截断释放空间，可稍后清理）: {path} - {e}")
        else:
            log_warning(f"临时/备份文件删除失败（可手动清理）: {path} - {e}")


def _clear_stale_exiftool_tmp(stale_tmp):
    """清理上次异常退出残留的 `<file>_exiftool_tmp`，为本次写入让出目标名。

    ExifTool（-overwrite_original）只要检测到同名 tmp 存在就会直接报
    "Temporary file already exists" 拒绝写入。常规做法是删除，但 SMB 网络
    卷等环境 unlink 可能被拒（Operation not permitted）而 rename 可用，
    此时把残留 tmp 改名到同目录隐藏文件让位，避免整次写入失败；改名后的
    残留不阻塞后续写入，仅占空间，可由用户手动清理。

    Returns:
        bool: 清理成功（原路径已不存在）返回 True；删除/改名都失败、残留
        仍占着目标名时返回 False（调用方应中止写入并给出明确提示）。
    """
    _safe_remove(stale_tmp)
    if not os.path.exists(stale_tmp):
        return True
    stale_dir = os.path.dirname(os.path.abspath(stale_tmp))
    moved = os.path.join(
        stale_dir, f".igt_stale_tmp_{time.time_ns()}_tmp")
    try:
        os.replace(stale_tmp, moved)
        # 若删除失败时未能截断，改名后补一次截断以归还空间
        cleanup_utils.truncate_release(moved)
        log_warning(f"残留临时文件删除失败，已改名让位（可手动清理）: {stale_tmp} -> {moved}")
    except Exception as e:
        log_warning(f"残留临时文件清理失败（可手动清理）: {stale_tmp} - {e}")
    return not os.path.exists(stale_tmp)


def _stale_tmp_blocked_message(stale_tmp):
    """残留 tmp 无法删除/改名让位时的错误文案。

    保留英文关键词 "Temporary file already exists"：便于对照 ExifTool 文档
    与历史日志检索，同时附上本地化说明与需要手动删除的文件路径。
    """
    return (_("无法清理上次残留的临时文件（Temporary file already exists），"
              "已中止写入，请手动删除该文件后重试: ") + str(stale_tmp))


def _restore_from_backup(backup_path, file_path, consume_backup=False):
    """用备份文件原子恢复原文件（替代 shutil.copy2 直接覆盖的截断窗口）

    consume_backup=True（备份归本次调用所有）时：备份与原文件同卷可直接
    os.replace 原子替换（零拷贝），跨卷退回复制到目标同目录临时文件再
    os.replace。consume_backup=False（调用方共享的 external_backup）时备份
    必须保留：先复制到目标同目录临时文件，校验大小后 os.replace，原文件在
    任何时刻都是完整文件，不会被截断成半个。
    """
    backup_path = os.fspath(backup_path)
    file_path = os.fspath(file_path)
    if consume_backup:
        try:
            os.replace(backup_path, file_path)
            return
        except OSError:
            pass  # 跨卷（EXDEV）等：退回复制后原子替换
    base_dir = os.path.dirname(os.path.abspath(file_path))
    ext = os.path.splitext(file_path)[1] or '.bin'
    fd, tmp_path = tempfile.mkstemp(prefix='.igt_restore_', suffix=ext,
                                    dir=base_dir)
    os.close(fd)
    try:
        _copy_file(backup_path, tmp_path)
        if os.path.getsize(tmp_path) != os.path.getsize(backup_path):
            raise IOError(_("恢复文件大小与备份不一致"))
        os.replace(tmp_path, file_path)
    except Exception:
        _safe_remove(tmp_path)
        raise


# ---------------------------------------------------------------------------
# 恢复失败待重试队列
#
# 写入失败且用备份恢复原文件也失败时，原始备份是唯一完整原始副本：
#   1. 立即登记保护（cleanup_utils.protect_backup_path），调用方 finally、
#      清理线程在恢复完成前都不能删除/截断它；
#   2. 尝试再复制一份 <原文件名>.igt_backup_<时间戳> 到程序备份缓存目录
#      （不放在原文件同目录）；即使复制失败，原始备份也保留在登记路径；
#   3. 记入待恢复队列，本批其它文件全部处理完后调用
#      retry_pending_restores() 统一重试恢复；成功即清理备份，失败则继续
#      保留备份与记录，供后续批次再次尝试。
# ---------------------------------------------------------------------------
_PENDING_RESTORE_LOCK = threading.Lock()
_PENDING_RESTORES = {}  # key: realpath(file_path) -> record dict


def _restore_key(file_path):
    try:
        return os.path.realpath(os.path.abspath(os.fspath(file_path)))
    except Exception:
        return os.path.abspath(os.fspath(file_path))


def _register_pending_restore(file_path, backup_path, keep_path='',
                              orig_times=None, orig_size=None):
    """登记待延迟恢复的文件与保留备份，并保护备份不被删除/截断。"""
    key = _restore_key(file_path)
    file_abs = os.path.abspath(os.fspath(file_path))
    backup_abs = os.path.abspath(os.fspath(backup_path)) if backup_path else ''
    keep_abs = os.path.abspath(os.fspath(keep_path)) if keep_path else ''
    record = {
        'file_path': file_abs,
        'backup_path': backup_abs,
        'keep_path': keep_abs,
        'orig_times': orig_times,
        'orig_size': orig_size,
    }
    with _PENDING_RESTORE_LOCK:
        _PENDING_RESTORES[key] = record
    for p in (backup_abs, keep_abs):
        if p:
            try:
                cleanup_utils.protect_backup_path(p)
            except Exception:
                log_exc()
    return record


def _drop_pending_restore(key):
    """移除一条待恢复记录并解除其备份保护（不删除文件）。"""
    with _PENDING_RESTORE_LOCK:
        record = _PENDING_RESTORES.pop(key, None)
    if record:
        for p in (record.get('backup_path'), record.get('keep_path')):
            if p:
                try:
                    cleanup_utils.unprotect_backup_path(p)
                except Exception:
                    log_exc()
    return record


def has_pending_restore(file_path):
    """该文件是否在等待延迟重试恢复（存在则本批不应再对其重复写入）。

    待恢复队列为空时直接返回 False，避免对每个候选路径调用
    os.path.realpath()：SMB 网络盘上 realpath 实测单次要数秒，主线程
    逐文件调用会冻结界面。
    """
    if not file_path:
        return False
    with _PENDING_RESTORE_LOCK:
        if not _PENDING_RESTORES:
            return False
    try:
        key = _restore_key(file_path)
    except Exception:
        return False
    with _PENDING_RESTORE_LOCK:
        return key in _PENDING_RESTORES


def pending_restore_count():
    with _PENDING_RESTORE_LOCK:
        return len(_PENDING_RESTORES)


def clear_pending_restores():
    """清空待恢复队列并解除全部保护（仅用于测试隔离/重置）。"""
    with _PENDING_RESTORE_LOCK:
        records = list(_PENDING_RESTORES.values())
        _PENDING_RESTORES.clear()
    for rec in records:
        for p in (rec.get('backup_path'), rec.get('keep_path')):
            if p:
                try:
                    cleanup_utils.unprotect_backup_path(p)
                except Exception:
                    log_exc()


def _emit_restore_message(log_callback, message):
    if not log_callback:
        return
    try:
        log_callback(message)
    except Exception:
        log_exc()


def retry_pending_restores(log_callback=None):
    """在本批其它文件全部处理完后，再次尝试用保留的备份恢复失败文件。

    每个待恢复文件只尝试一次；成功则恢复文件内容与原始时间戳，并清理
    原始备份与保留副本；失败则继续保留备份与记录（受保护，后续批次可再试）。
    完整路径与异常细节写入 imagegeotagger.log；log_callback 只收到面向
    使用者的精简消息（仅文件名）。

    Returns:
        tuple[int, int]: (本次成功恢复数, 仍待恢复数)
    """
    with _PENDING_RESTORE_LOCK:
        snapshot = [(k, dict(v)) for k, v in _PENDING_RESTORES.items()]
    if not snapshot:
        return 0, 0
    restored = 0
    for key, rec in snapshot:
        file_path = rec['file_path']
        backup_path = rec.get('backup_path') or ''
        keep_path = rec.get('keep_path') or ''
        orig_times = rec.get('orig_times')
        orig_size = rec.get('orig_size')
        base_name = os.path.basename(file_path)

        # 从可用备份里选择完整的一份（优先原始备份，其次保留副本）
        source = None
        seen = set()
        for p in (backup_path, keep_path):
            if not p or p in seen:
                continue
            seen.add(p)
            if not os.path.exists(p):
                continue
            if orig_size is not None:
                try:
                    if os.path.getsize(p) != orig_size:
                        log_warning(
                            f"延迟恢复跳过不完整备份: {file_path} - {p}")
                        continue
                except OSError as e:
                    log_warning(
                        f"延迟恢复读取备份大小失败: {file_path} - {p} - {e}")
                    continue
            source = p
            break
        if not source:
            # 备份文件暂时不在原路径（如外置盘未挂载、网络卷断开或用户暂时移动）
            # 或大小不完整时，绝不能丢弃待恢复记录：保留记录与路径保护，
            # 待后续批次/挂载恢复后继续重试；界面给出不含路径的明确提示。
            has_any_backup = any(p and os.path.exists(p)
                                 for p in (backup_path, keep_path))
            log_warning(
                f"延迟恢复暂未找到完整备份（保留待恢复记录稍后重试）: "
                f"{file_path} - 原始备份: {backup_path or keep_path}")
            if has_any_backup:
                _emit_restore_message(
                    log_callback,
                    _("自动重试恢复原文件仍失败，已保留备份: ") + base_name)
            else:
                _emit_restore_message(
                    log_callback,
                    _("暂未找到完整恢复备份，已保留待恢复记录稍后重试: ") + base_name)
            continue

        try:
            _restore_from_backup(source, file_path, consume_backup=True)
            if orig_size is not None and os.path.exists(file_path) and \
                    os.path.getsize(file_path) != orig_size:
                raise IOError(_("恢复文件大小与备份不一致"))
            if orig_times is not None:
                try:
                    _restore_times(file_path, *orig_times)
                except Exception as e:
                    log_warning(
                        f"延迟恢复成功但时间戳恢复失败: {file_path} - "
                        f"{type(e).__name__}: {e}")
            # 内容已恢复：清理原始备份/保留副本并解除保护
            _drop_pending_restore(key)
            for p in (backup_path, keep_path):
                if p and os.path.exists(p) and \
                        os.path.abspath(p) != os.path.abspath(file_path):
                    _safe_remove(p)
            restored += 1
            log_warning(f"延迟恢复原文件成功: {file_path} <- {source}")
            _emit_restore_message(
                log_callback, _("已从备份恢复原文件: ") + base_name)
        except Exception as e:
            log_warning(
                f"延迟恢复原文件失败（备份继续保留）: {file_path} - "
                f"备份: {source} - {type(e).__name__}: {e}")
            log_exc()
            _emit_restore_message(
                log_callback,
                _("自动重试恢复原文件仍失败，已保留备份: ") + base_name)

    with _PENDING_RESTORE_LOCK:
        remaining = len(_PENDING_RESTORES)
    return restored, remaining


# 正在写入（_run_exiftool 执行中）的文件绝对路径集合：
# 自动清理线程扫描目录时据此跳过，避免删掉写入中的 tmp / 备份
_ACTIVE_WRITES_LOCK = threading.Lock()
_ACTIVE_WRITES = set()


def is_active_write(path):
    """路径是否正在被本进程的 ExifTool 写入流程使用（自动清理跳过）。"""
    try:
        abs_path = os.path.abspath(os.fspath(path))
    except Exception:
        return False
    with _ACTIVE_WRITES_LOCK:
        return abs_path in _ACTIVE_WRITES


def run_if_inactive(base_path, action):
    """在同一把锁内确认 base_path 当前没有写入任务后执行 action()。

    自动清理线程用它原子地完成「检查是否活跃 + 删除/改名」，消除
    「刚检查完没在写、另一线程随即开始写入」的竞态窗口。正在写入时
    跳过并返回 False。
    """
    try:
        abs_path = os.path.abspath(os.fspath(base_path))
    except Exception:
        return False
    with _ACTIVE_WRITES_LOCK:
        if abs_path in _ACTIVE_WRITES:
            return False
        action()
        return True


def _run_exiftool(args, file_path, strict=False, external_backup=None,
                  overwrite_in_place=False):
    """执行 ExifTool 写入（网络盘大文件并发限流 + 活跃写入标记）。

    仅当「文件位于网络盘（SMB/NFS/映射网络驱动器等）且大于
    BIG_WRITE_THRESHOLD_BYTES」时，备份+重写整段受 _big_write_semaphore
    限流（默认最多 3 个并发）：网络盘上同时几十路整文件读写会把带宽打满，
    导致备份失败/写入超时等连锁失败。本地盘文件与小于阈值的小文件不受
    限流影响，保持原有并发。
    """
    try:
        is_big = os.path.getsize(file_path) >= BIG_WRITE_THRESHOLD_BYTES
    except OSError:
        is_big = False
    if is_big and is_network_path(file_path):
        with _big_write_semaphore:
            return _run_exiftool_guarded(
                args, file_path, strict=strict, external_backup=external_backup,
                overwrite_in_place=overwrite_in_place)
    return _run_exiftool_guarded(
        args, file_path, strict=strict, external_backup=external_backup,
        overwrite_in_place=overwrite_in_place)


def _run_exiftool_guarded(args, file_path, strict=False, external_backup=None,
                          overwrite_in_place=False):
    """标记文件为活跃写入后执行 ExifTool 写入（并发清理的互斥保护）。"""
    try:
        abs_path = os.path.abspath(os.fspath(file_path))
    except Exception:
        abs_path = None
    if abs_path is not None:
        with _ACTIVE_WRITES_LOCK:
            _ACTIVE_WRITES.add(abs_path)
    try:
        return _run_exiftool_impl(
            args, file_path, strict=strict, external_backup=external_backup,
            overwrite_in_place=overwrite_in_place)
    finally:
        if abs_path is not None:
            with _ACTIVE_WRITES_LOCK:
                _ACTIVE_WRITES.discard(abs_path)


def _run_exiftool_impl(args, file_path, strict=False, external_backup=None,
                       overwrite_in_place=False):
    """运行 ExifTool 命令行工具

    使用固定的参数组合：
      -overwrite_original: 直接覆盖原文件（不创建备份）
      -P: 保留原始文件时间戳
    overwrite_in_place=True 时改用 -overwrite_original_in_place（复制 tmp
    覆盖），尽可能保留原始文件属性与结构（对 RAW 等敏感格式更安全）。

    执行路径：优先使用常驻进程池（-stay_open，省去每文件 perl 进程启动），
    池执行层故障时自动回退到独立进程模式；两条路径的写入安全性一致。

    写前备份：覆盖写入前先把原文件完整复制到备份缓存目录
    （默认「程序所在目录/backups」，不可写时回退程序数据目录/backups，
    再回退系统临时目录，绝不写入原照片所在目录），写入成功后
    删除备份，任何异常路径（ExifTool 失败/被中断/严格校验不通过）都会自动
    用备份恢复原文件。全部候选目录都不可写时抛出 BackupError，异常消息
    只保留面向使用者的简短原因（如「无法创建写入前备份：没有写入权限」），
    完整目录、临时文件名与 Errno 仅写入日志（exc.detail 供排障日志使用）。
    写入失败且自动恢复也失败时：原始备份登记保护并保留（即使 .igt_backup_*
    保留副本复制失败也不删除原始备份），抛出 RestorePendingError 并登记
    待恢复队列，批量结束时由 retry_pending_restores() 重试恢复。
    多方法串行写入（视频/音频多个容器逐个尝试）时传入
    external_backup 只备份一次，避免每个方法都对大文件重复整文件复制；
    遇 RestorePendingError 立即停止后续方法并保留共享备份。

    Args:
        args: ExifTool 参数列表
        file_path: 要处理的文件路径
        strict: 为 True 时，ExifTool 输出含警告
                （如"标签不支持"）也视为失败，避免误报写入成功
        external_backup: 由调用方创建并拥有的备份路径；传入时本函数
                不再创建/删除备份，失败恢复仍使用该备份（所有权归调用方）

    Raises:
        Exception: ExifTool 不可用或运行失败
    """
    file_path = os.fspath(file_path)
    available, tool_path = get_exiftool_cached()
    if not available:
        raise Exception(_("ExifTool 不可用，无法处理此文件"))

    # 清理上次异常退出残留的 ExifTool 临时文件（<name>_exiftool_tmp）。
    # ExifTool 使用 -overwrite_original 写盘时若检测到同名 tmp 已存在会拒绝写入
    # 并报 "Temporary file already exists"；程序内同一文件写入是串行的，
    # 残留只能来自被强杀/崩溃的旧进程，删除后可继续正常写入。
    # 必须放在 _make_backup 之前：清理不掉时直接中止并给出明确提示，
    # 避免先花几十秒复制整份 RAW 备份、再由 ExifTool 报一句英文错误。
    if os.path.isfile(file_path):
        stale_tmp = f"{file_path}_exiftool_tmp"
        if (os.path.exists(stale_tmp)
                and not _clear_stale_exiftool_tmp(stale_tmp)):
            msg = _stale_tmp_blocked_message(stale_tmp)
            raise _attach_user_message(Exception(msg), msg)

    # ---- 写前备份：保证失败时能恢复原始文件 ----
    owns_backup = external_backup is None
    backup_path = external_backup if not owns_backup else (
        _make_backup(file_path) if os.path.isfile(file_path) else None)

    restore_ok = False
    # 记录原始访问/修改/创建时间：ExifTool -P 只保留修改时间，创建时间在
    # macOS 上会被新 inode 重置；rename 失败走 tmp 内容覆写（copy2）时连
    # 修改时间也会变成当前时间。统一在 finally 里恢复三项时间，任何写入
    # 路径（成功/挽救/备份回滚）都不依赖调用方兜底。
    orig_times = _get_stat(file_path) if os.path.isfile(file_path) else None
    orig_crtime = orig_times[2] if orig_times else None
    # 记录原始大小：恢复前校验备份完整性，避免用截断备份覆盖原文件
    orig_size = os.path.getsize(file_path) if os.path.isfile(file_path) else None
    # 记录写入前文件状态签名：失败后据此判断原文件是否真的被改动，
    # 未改动时跳过整文件回滚（视频/音频多方法依次失败时避免反复整文件复制）
    orig_sig = _file_state_sig(file_path) if os.path.isfile(file_path) else None
    try:
        stdout_text, stderr_text = _execute_exiftool(
            tool_path, args, file_path, overwrite_in_place=overwrite_in_place)
        _validate_exiftool_result(stdout_text, stderr_text, strict, file_path, tool_path, args)
        restore_ok = True  # 写入成功，稍后清理备份
    except Exception as write_err:
        # rename 被拦截的环境（沙箱/安全软件/FSKit 卷）：ExifTool 报
        # "Error renaming temporary file"，此时 <file>_exiftool_tmp 已包含
        # 完整新内容，仅最后一步重命名失败。原文件可能还在（rename 直接
        # 失败）或已被 ExifTool 删除（unlink 成功后第二次 rename 仍失败），
        # 两种情形统一用内容覆写把新数据落盘，完成最后一步。
        # 注意：进入本函数前已删除上次残留的 tmp，此处 tmp 必为本次产物。
        tmp_path = f"{file_path}_exiftool_tmp"
        if 'renaming temporary' in str(write_err) and os.path.isfile(tmp_path):
            try:
                if os.path.getsize(tmp_path) == 0:
                    raise IOError(_("ExifTool 临时文件为空"))
                _copy_file(tmp_path, file_path)
            except Exception:
                log_exc()
            else:
                # 新内容已完整落盘：先标记成功，再清理 tmp。清理失败（unlink
                # 被拒的环境常常同时拦截 rename）绝不能回滚刚写入的新数据，
                # 否则会把已挽救的结果覆盖回旧备份
                restore_ok = True  # 挽救成功，走成功路径清理备份
                try:
                    _clear_stale_exiftool_tmp(tmp_path)
                except Exception:
                    log_exc()
                return
        # 任何失败路径：用备份恢复原文件，然后重新抛出。
        # 若失败后文件状态签名与写入前完全一致，说明 ExifTool 没有改动
        # 原文件（常见于容器不支持该标签 / 只读校验失败），跳过整文件恢复，
        # 避免 1GB 级视频在多个方法依次失败时被反复整文件复制。
        restore_ok = False
        restore_err = None
        backup_valid = False
        file_touched = (orig_sig is None
                        or _file_state_sig(file_path) != orig_sig)
        backup_exists = bool(backup_path and os.path.exists(backup_path))
        if backup_exists:
            if not file_touched:
                # 原文件未被改动，本已完好；标记为已恢复以便清理本次备份
                restore_ok = True
                backup_valid = True
            else:
                try:
                    # 0 字节/截断的备份（如复制被中断）覆盖回去会毁掉当前文件；
                    # 此时 ExifTool 写入通常未生效，原文件多半仍完好，跳过恢复更安全
                    if orig_size is not None and \
                            os.path.getsize(backup_path) != orig_size:
                        raise IOError(_("备份文件不完整，跳过恢复以保护当前文件"))
                    backup_valid = True
                    # 原子恢复（避免 copy2 直接覆盖原文件造成截断窗口）；
                    # 本次独享的备份可直接 rename 消费，共享备份保持原样
                    _restore_from_backup(backup_path, file_path,
                                         consume_backup=owns_backup)
                    _set_creation_time(file_path, orig_crtime)
                    restore_ok = True
                    backup_valid = True
                except Exception as restore_exc:
                    restore_err = restore_exc
                    log_exc()
        # 恢复失败时绝不删除备份：备份是此时唯一的原始副本。
        # 1) 尝试复制一份 <原文件名>.igt_backup_<时间戳> 到程序备份缓存目录
        #    （绝不放原文件同目录）；即使复制失败，也保留原始备份路径；
        # 2) 原始备份登记保护（调用方 finally / 清理线程均不得删除/截断）；
        # 3) 登记待延迟恢复队列，本批其它文件处理完后重试恢复。
        if backup_exists and not restore_ok:
            if not backup_valid:
                # 备份残缺（大小与原始文件不一致/读取失败）：不能用它当作
                # 原始副本恢复，跳过延迟重试，直接抛出原始写入错误
                log_warning(
                    f"原文件恢复失败且备份不完整，跳过覆盖以保护当前文件: "
                    f"{file_path} - 备份: {backup_path} - "
                    f"{type(restore_err).__name__ if restore_err else 'Unknown'}: "
                    f"{restore_err}")
                raise
            keep_name = ''
            keep_ok = False
            stamp = _now_str()
            base_name = os.path.basename(file_path)
            keep_dirs = []
            for kd in (_backup_cache_dir(),
                       os.path.dirname(os.path.abspath(backup_path))):
                if kd and kd not in keep_dirs:
                    keep_dirs.append(kd)
            for kd in keep_dirs:
                cand = os.path.join(kd, f"{base_name}.igt_backup_{stamp}")
                try:
                    _copy_file(backup_path, cand)
                except Exception as keep_exc:
                    log_warning(
                        f"保留恢复副本失败（原始备份继续保留）: {file_path} - "
                        f"{cand} - {type(keep_exc).__name__}: {keep_exc}")
                    continue
                keep_name = cand
                keep_ok = True
                break
            _register_pending_restore(
                file_path=file_path, backup_path=backup_path,
                keep_path=keep_name if keep_ok else '',
                orig_times=orig_times, orig_size=orig_size)
            write_desc = f"{type(write_err).__name__}: {write_err}"
            restore_desc = (f"{type(restore_err).__name__}: {restore_err}"
                            if restore_err is not None else '未知错误')
            log_warning(
                f"写入失败且原文件恢复失败，已保留备份待本批结束后重试恢复: "
                f"{file_path} - 写入错误: {write_desc}；恢复错误: {restore_desc}；"
                f"原始备份: {backup_path}；保留副本: "
                f"{keep_name if keep_ok else '复制失败（继续保留原始备份）'}")
            raise RestorePendingError(
                _("无法恢复原文件，已保留备份，将在其它文件处理完成后自动重试恢复"),
                file_path=file_path, backup_path=backup_path,
                keep_path=keep_name if keep_ok else '',
                detail=f"写入错误: {write_desc}；恢复错误: {restore_desc}",
                write_error=write_err, keep_copy_ok=keep_ok)
        raise
    finally:
        # 内容已成功写入（含 tmp 挽救）或已由备份还原：统一恢复文件时间戳，
        # 避免出现「创建时间还是原值、修改时间变成操作时间」的中间状态。
        if restore_ok and orig_times is not None and os.path.isfile(file_path):
            try:
                _restore_times(file_path, *orig_times)
            except Exception:
                log_exc()
        # 仅在成功或备份已被原样恢复时才删除备份；
        # 恢复失败时备份已复制为 .igt_backup_*，此处不应再删。
        # 外部传入的备份由调用方统一管理，此处不删除。
        if owns_backup and backup_path and os.path.exists(backup_path) and restore_ok:
            _safe_remove(backup_path)


def _backup_cache_dir():
    """写前备份的本地缓存目录（不存在/不可写时返回 None，回退系统临时目录）。"""
    try:
        return cleanup_utils.backup_cache_dir()
    except Exception:
        return None


def _backup_name_parts(file_path):
    """从原文件名生成可读的备份名片段：保留原主文件名（清洗非法字符、
    限制字节长度），保证人工看到备份名就知道对应哪张照片。"""
    base = os.path.basename(os.fspath(file_path))
    root, ext = os.path.splitext(base)
    root = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', root) or 'file'
    raw = root.encode('utf-8', 'replace')
    if len(raw) > 100:
        root = raw[:100].decode('utf-8', 'ignore')
    ext = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', ext)[:16] or '.bin'
    return root, ext


def _make_backup(file_path):
    """写前备份：只写入程序目录/数据目录备份缓存（或环境变量指定目录），
    不可写时回退系统临时目录，绝不写入原照片所在目录。

    默认优先放到程序所在目录/backups（用户可见，便于确认备份位置），
    避免把 .igt_bak_* 隐藏文件写进照片目录；该目录不可写时回退程序数据
    目录/backups（默认 <程序所在目录>/.imagegeotagger/backups，程序目录
    不可写时回退 ~/.imagegeotagger/backups），仍不可用再回退系统临时目录。
    以上位置全部不可写（如权限/沙箱限制、只读卷、磁盘满）时直接抛出
    BackupError 中止写入，绝不把备份落到源文件同目录。

    备份文件名形如
      .igt_bak_<时间戳>_<原文件名>_<随机8位>.<扩展名>
    人工看名字即知对应哪张照片；复制并校验大小成功后，再在
    程序数据目录/backup_ledger.jsonl 记录备份→原文件完整路径
    （用于跨目录同名文件或名字被截断时精确查询）。

    复制完成后校验备份大小与源文件一致——进程被杀/磁盘满/权限拦截
    可能留下 0 字节或截断的备份，用它恢复会毁掉原文件。

    失败时每个候选目录的真实原因（目录路径/异常类型/errno/网络盘错误等）
    逐条写 log_warning（imagegeotagger.log），异常本身只携带精简的
    「无法创建写入前备份：<原因类别>」供结果窗口展示；完整细节放在
    BackupError.detail 中便于排障。
    """
    file_path = os.fspath(file_path)
    root, ext = _backup_name_parts(file_path)
    stamp = time.strftime('%Y%m%d-%H%M%S')
    prefix = f'.igt_bak_{stamp}_{root}_'
    try:
        src_size = os.path.getsize(file_path)
    except OSError as e:
        log_warning(f"写前备份失败：无法读取源文件大小: {file_path} - {e}")
        raise BackupError(
            _("无法创建写入前备份：") + _("源文件不存在或无法读取"),
            detail=f"{type(e).__name__}: {e}")
    # 候选顺序：配置的备份缓存（程序目录/数据目录或环境变量）→ 系统临时目录
    # （None 表示系统临时目录；绝不回退源文件同目录）
    candidates = [_backup_cache_dir(), None]
    attempts = []  # [(label, exc)]
    tried_dirs = set()
    for d in candidates:
        label = d if d else tempfile.gettempdir()
        try:
            key = os.path.realpath(label)
        except Exception:
            key = label
        if key in tried_dirs:
            continue
        tried_dirs.add(key)
        backup_path = None
        try:
            fd, backup_path = tempfile.mkstemp(prefix=prefix, suffix=ext,
                                               dir=d)
            os.close(fd)
            _copy_file(file_path, backup_path)
            if os.path.getsize(backup_path) != src_size:
                raise IOError(_("备份文件大小与源文件不一致"))
            # _copy_file 会把源照片的 mtime 复制给备份：老照片的备份刚创建就“超过 7 天
            # 宽限期”，会被 purge_backup_cache / cleanup_folder 当作陈旧备份
            # 删除（写入失败时失去唯一恢复副本）。统一把备份自身 mtime
            # 设为当前时间，使“新鲜文件宽限期”按备份创建时间生效。
            os.utime(backup_path, None)
            # 仅在备份完整可用后登记台账，复制失败不留下无效条目
            cleanup_utils.record_backup(backup_path, file_path)
            return backup_path
        except Exception as e:
            if backup_path:
                _safe_remove(backup_path)
            attempts.append((label, e))
            log_warning(
                f"写前备份尝试失败（目录: {label}）: {file_path} - "
                f"{type(e).__name__}: {e}")
            continue
    # 备份失败（如权限/磁盘满/网络盘读取失败）时中止写入，避免无备份覆盖原文件。
    # 完整诊断信息（路径/errno/临时文件名）只写日志；异常给用户看精简原因。
    detail = "；".join(
        f"{label}: {type(e).__name__}: {e}" for label, e in attempts)
    log_warning(f"写前备份失败（已尝试全部候选目录）: {file_path} - {detail}")
    short = _join_reasons([_classify_storage_error(e) for _, e in attempts])
    if not short:
        short = _("备份目录或临时目录不可用")
    raise BackupError(_("无法创建写入前备份：") + short, detail=detail)


def preflight_backup_writability(file_paths):
    """批量写入前一次性检查写前备份位置是否可用。

    按实际写入的候选顺序探测：备份缓存（环境变量 或 程序目录/backups、
    数据目录/backups）→ 系统临时目录。不再把源文件所在目录作为兜底
    探测，因为写前备份绝不写入原照片所在目录。
    任一位置可写即返回 (True, '')；全部不可写时返回
    (False, 简明提示文案)，并逐目录把真实异常写入日志，供界面只提示一次，
    避免批量处理逐个文件重试刷屏。

    Args:
        file_paths: 待处理文件路径列表（保留参数以兼容调用方签名，不参与探测）。

    Returns:
        tuple[bool, str]: (是否可用, 全部不可用时的用户提示)
    """
    cache_dirs = cleanup_utils.backup_cache_probe_dirs()
    attempts = []  # [(label, exc)]
    for d in cache_dirs:
        ok, err = cleanup_utils.probe_writable_dir(d)
        if ok:
            return True, ''
        attempts.append((d, err))
    # 系统临时目录（与 _make_backup 的 None 候选一致）
    tmp_dir = tempfile.gettempdir()
    seen = set()
    for d in cache_dirs:
        try:
            seen.add(os.path.realpath(d))
        except Exception:
            seen.add(d)
    try:
        tmp_key = os.path.realpath(tmp_dir)
    except Exception:
        tmp_key = tmp_dir
    if tmp_key not in seen:
        ok, err = cleanup_utils.probe_writable_dir(tmp_dir)
        if ok:
            return True, ''
        attempts.append((tmp_dir, err))
    if not attempts:
        # 没有任何可探测目录（空文件列表且标准目录均不存在等）：保守放行，
        # 由具体写入按原有路径报错
        return True, ''
    # 全部不可写：逐目录详细原因（路径/异常类型/errno）只写日志，
    # 界面只展示精简提示；每次批量处理最多一条，避免逐文件刷屏。
    for label, err in attempts:
        log_warning(f"写前备份预检失败（目录: {label}）: "
                    f"{type(err).__name__}: {err}")
    detail = "；".join(
        f"{label}: {type(e).__name__}: {e}" for label, e in attempts)
    log_warning(f"写前备份预检失败（全部候选目录均不可写）: {detail}")
    short = _join_reasons([_classify_storage_error(e) for _, e in attempts])
    if not short:
        short = _("备份目录或临时目录不可用")
    msg = (_("无法创建写入前备份：") + short
           + _("，已中止处理。请检查系统权限设置或磁盘空间。"))
    return False, msg


def _write_timeout_for(file_path):
    """按文件大小估算 ExifTool 重写超时（秒）

    固定 60s 对数百 MB 以上的视频/RAW 不够：ExifTool 写元数据要整文件
    重写，慢盘上可能超时被误杀（池模式看门狗会杀进程触发备份恢复）。
    按 ~20MB/s 保守估算，256MB 以下保持 60s，封顶 15 分钟。
    """
    try:
        size = os.path.getsize(file_path)
    except OSError:
        return 60
    if size <= 256 * 1024 * 1024:
        return 60
    return min(900, 60 + size // (20 * 1024 * 1024))


def _is_unsupported_write_error(text):
    """ExifTool 输出是否为「该格式不支持写入」类错误

    不同容器/版本措辞不同：not yet supported（BMP/MP3/AIFF 等）、
    Writing of this type of file is not supported（TGA/EXR/HDR 等）、
    Can't currently write ...（WAV 等）。统一识别以便映射为本地化提示。
    """
    low = (text or "").lower()
    return ('not yet supported' in low
            or 'writing of this type of file is not supported' in low
            or "can't currently write" in low)


def _unsupported_write_message(file_path):
    """生成「暂不支持写入 .EXT 文件格式」本地化错误文案"""
    ext = os.path.splitext(os.fspath(file_path))[1].lower()
    return _("暂不支持写入") + f" {ext.upper()} " + _("文件格式")


def _execute_exiftool(tool_path, args, file_path, overwrite_in_place=False):
    """执行 ExifTool 写入命令，返回 (stdout_text, stderr_text)

    优先常驻进程池；池执行层故障（进程崩溃/退出等）时回退到独立进程模式。
    写入超时不回退重跑（慢盘上再耗一个 timeout 且会撞上残留 tmp），直接
    抛出带中文说明的异常，由调用方恢复原文件。
    overwrite_in_place=True 时使用 -overwrite_original_in_place（复制 tmp
    覆盖，保留文件属性与硬链接），对 RAW 等敏感格式更安全。
    """
    file_path = os.fspath(file_path)
    overwrite_flag = '-overwrite_original_in_place' if overwrite_in_place \
        else '-overwrite_original'
    cmd_args = [overwrite_flag, '-P', *args, _exiftool_path_arg(file_path)]
    timeout = _write_timeout_for(file_path)

    def run_independent():
        with _exiftool_semaphore:
            try:
                r = _invoke_exiftool_independent(tool_path, cmd_args, timeout)
            except subprocess.TimeoutExpired as e:
                # 独立进程超时同样给出明确中文提示并交由上层恢复原文件；
                # 保留专用类型，禁止上层换方法或再次重试。
                raise _make_write_timeout_error(timeout, file_path) from e
            # 非 0 返回码视为执行层故障（崩溃/被强杀），由调用方回退/抛错，
            # 避免文本校验把"进程异常退出"误判为写入成功。
            # 注意同时带上 stdout：ExifTool 的 Warn 类错误（如
            # "Error renaming temporary file"）输出在 stdout，只带
            # stderr 会让 _run_exiftool 的 tmp 挽救匹配不到关键字。
            if r.returncode != 0:
                combined = ((r.stderr or "") + (r.stdout or "")).strip()
                # 不支持写入的格式（TGA/WAV/MP3 等）在此路径同样映射为
                # 与常驻池路径一致的本地化提示，避免暴露英文底层错误
                if _is_unsupported_write_error(combined):
                    raise _PoolExecutionError(
                        _unsupported_write_message(file_path))
                try:
                    log_warning(
                        f"ExifTool 执行失败: {file_path} - 退出码 "
                        f"{r.returncode} - {combined[:400]}")
                except Exception:
                    pass
                raise _attach_user_message(_PoolExecutionError(
                    _("ExifTool 执行失败（退出码 ") + str(r.returncode) + "): "
                    + combined[:400]), _("写入失败（详情见日志）"))
            return r.stdout, r.stderr

    pool = None
    try:
        pool = _get_pool(tool_path)
    except Exception:
        log_exc()
    if pool is not None:
        try:
            result = pool.run(cmd_args, timeout=timeout)
            # 每次成功使用后重置空闲计时器，任务结束自动回收进程
            _arm_pool_idle_close()
            return result
        except _PoolTimeoutError as e:
            # 超时不回退独立进程重跑：慢盘上只会再耗一个 timeout，
            # 并留下新的 _exiftool_tmp；直接交给上层恢复原文件并报错
            raise _make_write_timeout_error(timeout, file_path) from e
        except _PoolExecutionError:
            # 池执行层故障（进程崩溃/退出）后回退独立进程模式；若崩溃前
            # 已生成 <file>_exiftool_tmp 残留，先清理让位，否则独立进程
            # 会必然报 "Temporary file already exists"
            if os.path.isfile(file_path):
                stale_tmp = f"{file_path}_exiftool_tmp"
                if (os.path.exists(stale_tmp)
                        and not _clear_stale_exiftool_tmp(stale_tmp)):
                    msg = _stale_tmp_blocked_message(stale_tmp)
                    raise _attach_user_message(Exception(msg), msg)
    return run_independent()


def _validate_exiftool_result(stdout_text, stderr_text, strict, file_path, tool_path, args,
                              retry_command=None):
    """基于输出文本校验 ExifTool 写入结果

    常驻池模式没有进程级返回码，用输出文本等价判断：
    "Error" 出现在 stderr 视同原逻辑的 returncode != 0。
    retry_command 不为 None 时，文件名编码错误重试用该回调执行
    （供 sidecar 等非 -overwrite 写入路径使用，避免误写源文件）。

    Raises:
        Exception: 写入失败（含严格模式下的警告）
    """
    stderr = stderr_text or ""
    stdout = stdout_text or ""
    msg = stderr.strip() or stdout.strip()

    # stay_open 池模式无进程返回码：除 'Error'/'Warning' 外，参数被误解为选项/标签时
    # 的 'Invalid TAG name'、'No file specified' 以及汇总行的 'weren't updated due
    # to errors' 同样代表未成功写入，必须判失败（交由备份恢复保护回滚）。
    if ("Error" in stderr or _is_unsupported_write_error(stderr)
            or 'No file specified' in stderr
            or 'Invalid TAG name' in stderr
            or "weren't updated due to errors" in (stderr + '\n' + stdout)):
        if "Temporary file already exists" in stderr:
            # 兜底：写前清理之后仍出现同名 tmp（外部程序/另一实例并发写入），
            # 不再透传英文原文，给出明确说明与需手动删除的路径
            # （该路径是用户需要手动处理的目标，属有意展示的文案）
            msg = _stale_tmp_blocked_message(
                f"{os.fspath(file_path)}_exiftool_tmp")
            raise _attach_user_message(Exception(msg), msg)
        # 仅老版本 ExifTool（10.x）把文件名编码问题作为 Error 抛出时才重试；
        # ExifTool 13.x 经 Unicode API 传参，对编码只打 Warning（可正常写入），
        # 且部分 charset 名（cp936/GB2312）会被拒绝，此时不应进入重试。
        if "Error: FileName encoding" in stderr:
            # 老版本 ExifTool（10.x）无 Unicode 传参支持，需指定文件名字符集重试。
            # 注意：-charset 只接受 ExifTool 内置字符集名（UTF8/Latin/Cyrillic 等），
            # GB2312/cp936/ShiftJIS/KSC/Big5 在 13.33 实测均报 Invalid Charset 被忽略。
            # 因此对 GBK/日文/韩文等代码页默认使用有效的 UTF8 重试，其余西/东欧语言
            # 映射到其 ExifTool 内置字符集；重试失败时透传原始错误。
            charset_name = {
                874: 'Thai', 1250: 'Latin2', 1251: 'Cyrillic', 1252: 'Latin1',
                1253: 'Greek', 1254: 'Turkish', 1255: 'Hebrew', 1256: 'Arabic',
                1257: 'Baltic', 1258: 'Vietnam', 65001: 'UTF8',
            }.get(_system_codepage(), 'UTF8')
            try:
                if retry_command is not None:
                    out2, err2 = retry_command(charset_name)
                else:
                    out2, err2 = _execute_exiftool(
                        tool_path, ['-charset', 'filename=' + charset_name] + list(args),
                        file_path)
            except WriteTimeoutError:
                raise
            except Exception:
                log_exc()
                raise _classified_exiftool_error(stderr, file_path)
            if "Error" in (err2 or "") or _is_unsupported_write_error(err2):
                # 重试后仍有真实错误（如格式不支持）：透传实际错误信息，
                # 不支持写入的格式统一映射为本地化提示
                if _is_unsupported_write_error(err2):
                    raise Exception(_unsupported_write_message(file_path))
                raise _classified_exiftool_error(err2, file_path)
            if "Error: FileName encoding" in (err2 or ""):
                # 字符集名不被当前版本接受（或仍无法编码）：透传原始错误
                raise _classified_exiftool_error(stderr, file_path)
            return
        if _is_unsupported_write_error(stderr):
            raise Exception(_unsupported_write_message(file_path))
        raise _classified_exiftool_error(msg, file_path)
    if strict and stderr and ('Warning' in stderr or 'Error' in stderr):
        if "FileName encoding must be specified" not in stderr:
            # ExifTool 对不支持的标签仅打 warning 且 exit 0，实际并未写入。
            # 但 "not defined" 类警告（如向 QuickTime 写无组前缀的 GPSAltitude）
            # 只代表该标签不被容器支持，其它标签（lat/lon）已成功写入，
            # 此时不应把整个方法判定失败回滚。
            if "not defined" not in stderr:
                raw = stderr.strip()[:200]
                try:
                    log_warning(f"ExifTool 写入警告: {file_path} - {raw}")
                except Exception:
                    pass
                raise _attach_user_message(
                    Exception(_("ExifTool 未成功写入: ") + raw),
                    _("写入失败（详情见日志）"))


def _write_gps_with_exiftool(file_path, location_info, orig_atime, orig_mtime, orig_crtime):
    """使用 ExifTool 写入 GPS 坐标的内部函数（piexif 失败时的后备方案）"""
    gpscmd = _build_gps_exiftool_args(location_info)
    _run_exiftool(gpscmd, file_path, strict=True)
    _restore_times(file_path, orig_atime, orig_mtime, orig_crtime)


@_synchronized_file
def update_raw_gps(file_path, location_info):
    """将 GPS 信息写入 RAW 文件（默认写 XMP sidecar，避免破坏 RAW 本体）

    RAW 文件（NEF/CR2/ARW 等）经 ExifTool 以 -overwrite_original 整文件
    重写后，TIFF/IFD 偏移布局会被重建，相机固件对 MakerNote/SubIFD 偏移
    有严格假设，读到被改动的文件会报「无法显示此文件」，而电脑端解析器
    更宽容可正常打开。这是 ExifTool 改写 RAW 的已知固有限制（FAQ 8c）。

    写入方式由 set_raw_write_sidecar 控制（默认 True）：
      True  → GPS 写入同名 XMP sidecar（<file>.xmp），RAW 本体原封不动，
              相机必能读回（Adobe/Lightroom 行业标准做法）。
      False → 直接改写 RAW 本体（旧行为），部分相机固件可能读不回，
              建议改写前自行备份。
    """
    lat, lon, alt = _validate_location(location_info)

    # XMP sidecar 写入：RAW 本体不动，GPS 写到 <file>.xmp
    if get_raw_write_sidecar():
        _write_raw_gps_sidecar(file_path, lat, lon, alt)
        return

    # 直接改写 RAW 本体（旧行为）：用 in_place 覆盖以尽量保留文件属性
    orig_atime, orig_mtime, orig_crtime = _get_stat(file_path)
    gpscmd = _build_gps_exiftool_args(location_info)
    _run_exiftool(gpscmd, file_path, strict=True,
                  overwrite_in_place=True)
    _restore_times(file_path, orig_atime, orig_mtime, orig_crtime)


def _sidecar_exists_nonempty(sidecar_path):
    """sidecar 文件是否存在且非空"""
    try:
        return os.path.isfile(sidecar_path) and os.path.getsize(sidecar_path) > 0
    except OSError:
        return False


def _run_exiftool_sidecar(args, src_file_path, sidecar_path):
    """使用 ExifTool 将 XMP 元数据写入 sidecar 文件（不修改源文件本体）

    sidecar 不存在时用 -o 生成新的纯 XMP 文件；sidecar 已存在
    （Lightroom/DxO 生成或此前写过 GPS）时就地更新其中的标签，
    保留已有评级/关键字等元数据。与 _run_exiftool 不同：源 RAW 文件
    只读不写，不涉及整文件重写、备份或时间戳恢复。

    Args:
        args: ExifTool 参数列表（需含 -XMP: 前缀的标签）
        src_file_path: 源 RAW 文件（仅读取，作为 XMP 上下文来源；新 sidecar
            不再以它作为 -o 输入，避免复制无关的结构标签）
        sidecar_path: 输出的 sidecar 文件路径（<src>.xmp）
    """
    src_file_path = os.fspath(src_file_path)
    sidecar_path = os.fspath(sidecar_path)
    available, tool_path = get_exiftool_cached()
    if not available:
        raise Exception(_("ExifTool 不可用，无法处理此文件"))

    # sidecar 已存在：直接就地更新，保留已有元数据。
    # 不能继续用 -o：ExifTool 对已存在的输出文件会报 "already exists" 拒绝写入
    # （此前池路径漏校验导致该失败被静默吞掉，实际未写入任何 GPS）。
    if os.path.isfile(sidecar_path):
        if _sidecar_exists_nonempty(sidecar_path):
            _run_exiftool(args, sidecar_path, strict=True)
            return
        # 0 字节残留 sidecar：-o 同样会因文件已存在拒绝写入，先清掉再重新生成
        _safe_remove(sidecar_path)

    # sidecar 不存在：-o 生成新的纯 XMP sidecar。
    # 不把源 RAW 作为输入文件：-o 会把源文件的 TIFF/EXIF 结构标签一并复制进
    # sidecar（与 GPS 无关且污染 sidecar），清空 GPS 后也无法判断 sidecar
    # 是否已无有效元数据。不传输入文件时 ExifTool 直接按参数创建 XMP。
    cmd_args = ['-o', _exiftool_path_arg(sidecar_path), *args]

    def _sidecar_error(r):
        raw = ((r.stderr or "") + (r.stdout or "")).strip()[:400]
        try:
            log_warning(
                f"ExifTool 写 sidecar 失败: {sidecar_path} - 退出码 "
                f"{r.returncode} - {raw}")
        except Exception:
            pass
        return _attach_user_message(Exception(
            _("ExifTool 写 sidecar 失败（退出码 ")
            + str(r.returncode) + "): " + raw), _("写入失败（详情见日志）"))

    def run_independent():
        with _exiftool_semaphore:
            try:
                r = _invoke_exiftool_independent(tool_path, cmd_args, 60)
            except subprocess.TimeoutExpired as e:
                raise _make_write_timeout_error(60, sidecar_path) from e
        if r.returncode != 0:
            raise _sidecar_error(r)
        return r.stdout, r.stderr

    def retry_with_charset(charset_name):
        with _exiftool_semaphore:
            try:
                r = _invoke_exiftool_independent(
                    tool_path,
                    ['-charset', 'filename=' + charset_name, *cmd_args], 60)
            except subprocess.TimeoutExpired as e:
                raise _make_write_timeout_error(60, sidecar_path) from e
        if r.returncode != 0:
            raise _sidecar_error(r)
        return r.stdout, r.stderr

    def check_written():
        # 兜底：ExifTool 输出无 Error 文本但 sidecar 实际未生成/为空（如输出
        # 目录被并发删除）时同样判为失败，避免界面把文件计为「已更新」
        if not _sidecar_exists_nonempty(sidecar_path):
            raise Exception(
                _("ExifTool 写 sidecar 失败（退出码 ") + "0): "
                + _("未生成 sidecar 文件"))

    pool = None
    try:
        pool = _get_pool(tool_path)
    except Exception:
        log_exc()
    if pool is not None:
        try:
            stdout_text, stderr_text = pool.run(cmd_args, timeout=60)
            _arm_pool_idle_close()
            # 池模式没有进程级返回码，必须与独立进程一样做输出校验，
            # 否则 ExifTool 的业务错误（目录不存在/无权限等）会被静默当成功
            _validate_exiftool_result(stdout_text, stderr_text, True,
                                      sidecar_path, tool_path, args,
                                      retry_command=retry_with_charset)
            check_written()
            return
        except _PoolTimeoutError as e:
            raise _make_write_timeout_error(60, sidecar_path) from e
        except _PoolExecutionError:
            pass
    stdout_text, stderr_text = run_independent()
    _validate_exiftool_result(stdout_text, stderr_text, True,
                              sidecar_path, tool_path, args,
                              retry_command=retry_with_charset)
    check_written()


def _write_raw_gps_sidecar(file_path, lat, lon, alt):
    """将 GPS 坐标写入 RAW 文件同名的 XMP sidecar 文件

    使用 ExifTool 的 XMP 写入能力，产出符合 XMP 规范的 sidecar；
    RAW 本体不做任何改动，避免相机固件无法读回改写后的 RAW。

    XMP 规范中 GPS 坐标用带符号值表示（南纬/西经为负），
    不存在 GPSLatitudeRef/GPSLongitudeRef 标签；高度仍用
    GPSAltitude（正值）+ GPSAltitudeRef（0=海平面以上，1=以下）。
    """
    file_path = os.fspath(file_path)
    # 源 RAW 必须真实存在：sidecar 写入用 -o 生成纯 XMP，不读源文件，
    # ExifTool 对不存在的源路径不会报错；若不预检，对已被移动/删除的 RAW
    # 会静默“成功”并在旁边留下无主 .xmp（界面还会把它计为已更新）。
    if not os.path.isfile(file_path):
        log_warning(f"RAW GPS sidecar 写入中止（源文件不存在）: {file_path}")
        raise FileNotFoundError(_missing_file_reason(file_path))
    sidecar = f"{file_path}.xmp"
    # XMP GPS 采用带符号坐标，南纬/西经直接写负值
    args = [
        f'-XMP:GPSLatitude={lat}',
        f'-XMP:GPSLongitude={lon}',
    ]
    if alt is not None:
        args += [
            f'-XMP:GPSAltitude={abs(alt)}',
            f'-XMP:GPSAltitudeRef#={"0" if alt >= 0 else "1"}',
        ]
    else:
        args += ['-XMP:GPSAltitude=', '-XMP:GPSAltitudeRef=']
    # 写 sidecar：-o 指定输出文件（ExifTool 对不存在的输出文件按 XMP 生成）。
    # 不传原始 RAW 作为输入（见 _run_exiftool_sidecar）：避免把源 RAW 的
    # TIFF/EXIF 结构标签一并复制进 sidecar，只生成 GPS 相关的纯 XMP 内容。
    # sidecar 本身是独立小文件，无需 RAW 本体的整文件重写与备份。
    _run_exiftool_sidecar(args, file_path, sidecar)


@_synchronized_file
def update_video_gps(file_path, location_info):
    """使用 ExifTool 将 GPS 信息写入视频文件

    尝试多种写入方法（Keys、QuickTime、XMP、UserData、标准 GPS 标签），
    因为不同视频格式支持的元数据容器不同。

    Args:
        file_path: 视频文件路径
        location_info: 包含 latitude, longitude, altitude 的字典
    """
    lat, lon, alt = _validate_location(location_info)
    orig_atime, orig_mtime, orig_crtime = _get_stat(file_path)

    # 尝试五种不同的写入方法，支持不同视频格式的元数据容器。
    # 注意：ExifTool 13.33 中 Keys/QuickTime/UserData 组仅 GPSCoordinates
    # 可写，GPSLatitude/GPSLongitude 子标签不可写（会报 Warning 并触发
    # strict 回滚）；且若旧 QuickTime:GPSCoordinates 未覆盖，读取端
    # Composite 会始终返回旧坐标导致更新静默失效。因此各容器方法只写
    # 可写的 GPSCoordinates，容器方法成功后同步更新 XMP 坐标与高度。
    # 高度单独补写（Keys/QuickTime/UserData 组大多不支持 GPSAltitude），
    # alt 为空时清除旧高度标签，避免清空后重新扫描高度「复活」。
    xmp_method = [f'-XMP:GPSLatitude={lat}',
                  f'-XMP:GPSLongitude={lon}']
    methods = [
        [f'-QuickTime:GPSCoordinates={lat},{lon}'],
        [f'-Keys:GPSCoordinates={lat},{lon}'],
        [f'-UserData:GPSCoordinates={lat},{lon}'],
        xmp_method,
        [f'-GPSLatitude={lat}',
         f'-GPSLongitude={lon}',
         f'-GPSLatitudeRef={"N" if lat >= 0 else "S"}',
         f'-GPSLongitudeRef={"E" if lon >= 0 else "W"}']
    ]

    # 多方法共用一份备份：避免每个方法都对大文件整文件复制，
    # 方法失败由 _run_exiftool 用同一备份恢复原文件
    backup_path = _make_backup(file_path)
    try:
        success = False
        last_err = None
        chosen = None
        for method in methods:
            try:
                _run_exiftool(method, file_path, strict=True,
                              external_backup=backup_path)
                success = True
                chosen = method
                break
            except WriteTimeoutError:
                # 超时说明文件/存储过慢，换容器方法只会再次超时并放大等待。
                raise
            except RestorePendingError:
                # 原文件恢复失败且已保留备份：立即停止尝试其它写入方法，
                # 避免在未恢复的文件上继续写入造成二次损坏；共享备份受保护，
                # 外层 finally 的清理不会删除它，批量结束后统一重试恢复
                raise
            except Exception as e:
                # 单个方法失败很常见（容器不支持该标签组）：不逐条打堆栈，
                # 全部方法失败后在下面记一行 warning 摘要
                last_err = e
                continue

        # 成功后的同步/高度补写：不传 external_backup，让 _run_exiftool 自行
        # 备份当前（已含 lat/lon 的）中间态，失败恢复最多回滚到该中间态，
        # 保留容器方法已写入的经纬度（重点是不回滚原始文件）。
        if success:
            try:
                sync_args = []
                if chosen is not xmp_method:
                    # 容器方法成功后同步 XMP，避免旧 XMP 坐标残留与容器不一致
                    sync_args += [f'-XMP:GPSLatitude={lat}',
                                  f'-XMP:GPSLongitude={lon}']
                if alt is not None:
                    sync_args += [
                        f'-XMP:GPSAltitude={abs(alt)}',
                        f'-XMP:GPSAltitudeRef#={"0" if alt >= 0 else "1"}',
                        f'-GPSAltitude={abs(alt)}',
                        f'-GPSAltitudeRef#={"0" if alt >= 0 else "1"}',
                    ]
                else:
                    sync_args += ['-XMP:GPSAltitude=', '-XMP:GPSAltitudeRef=',
                                  '-GPSAltitude=', '-GPSAltitudeRef=']
                if sync_args:
                    _run_exiftool(sync_args, file_path, strict=True)
            except RestorePendingError:
                raise
            except Exception as sync_err:
                log_warning(
                    f"视频 XMP GPS 同步写入失败（保留已写入的位置）: "
                    f"{file_path} - {sync_err}")

        if success:
            _restore_times(file_path, orig_atime, orig_mtime, orig_crtime)
        else:
            log_warning(f"所有GPS写入方法均失败: {file_path} - {last_err}")
            user_msg = (_("所有GPS写入方法均失败，不支持的视频文件格式")
                        + f"（{format_write_error(last_err, file_path)}）")
            raise _attach_user_message(Exception(
                _("所有GPS写入方法均失败，不支持的视频文件格式")
                + f"（{last_err}）"), user_msg)
    finally:
        if backup_path and os.path.exists(backup_path):
            _safe_remove(backup_path)


@_synchronized_file
def update_audio_gps(file_path, location_info):
    """使用 ExifTool 将 GPS 信息写入音频文件（通过 XMP 标签）

    音频文件主要使用 XMP 元数据容器来存储 GPS 信息。

    Args:
        file_path: 音频文件路径
        location_info: 包含 latitude, longitude, altitude 的字典
    """
    lat, lon, alt = _validate_location(location_info)
    orig_atime, orig_mtime, orig_crtime = _get_stat(file_path)
    xmp_method = [f'-XMP:GPSLatitude={lat}',
                  f'-XMP:GPSLongitude={lon}']
    # M4A 等 QuickTime 容器读取端优先 Composite/QuickTime GPS，仅写 XMP
    # 会被旧 QuickTime:GPSCoordinates 遮蔽；优先用可写的 GPSCoordinates
    # 覆盖容器坐标（不可写的 GPSLatitude 子标签不得写入），再同步 XMP。
    methods = [
        [f'-QuickTime:GPSCoordinates={lat},{lon}'],
        [f'-Keys:GPSCoordinates={lat},{lon}'],
        [f'-UserData:GPSCoordinates={lat},{lon}'],
        xmp_method,
        [f'-GPSLatitude={lat}',
         f'-GPSLongitude={lon}',
         f'-GPSLatitudeRef={"N" if lat >= 0 else "S"}',
         f'-GPSLongitudeRef={"E" if lon >= 0 else "W"}']
    ]

    # 多方法共用一份备份（见 update_video_gps 说明）
    backup_path = _make_backup(file_path)
    try:
        success = False
        last_err = None
        chosen = None
        for method in methods:
            try:
                _run_exiftool(method, file_path, strict=True,
                              external_backup=backup_path)
                success = True
                chosen = method
                break
            except WriteTimeoutError:
                # 超时说明文件/存储过慢，换容器方法只会再次超时并放大等待。
                raise
            except RestorePendingError:
                # 原文件恢复失败且已保留备份：立即停止尝试其它写入方法，
                # 避免在未恢复的文件上继续写入造成二次损坏；共享备份受保护，
                # 外层 finally 的清理不会删除它，批量结束后统一重试恢复
                raise
            except Exception as e:
                # 单个方法失败很常见（容器不支持该标签组）：不逐条打堆栈，
                # 全部方法失败后在下面记一行 warning 摘要
                last_err = e
                continue

        # 高度补写与 XMP 同步（音频同视频：XMP 组支持 GPSAltitude；
        # 同 update_video_gps：不传 external_backup，失败恢复只回滚到
        # 已含 lat/lon 的中间态，避免连带回滚经纬度；alt 为空时清除旧高度）
        if success:
            try:
                sync_args = []
                if chosen is not xmp_method:
                    sync_args += [f'-XMP:GPSLatitude={lat}',
                                  f'-XMP:GPSLongitude={lon}']
                if alt is not None:
                    sync_args += [
                        f'-XMP:GPSAltitude={abs(alt)}',
                        f'-XMP:GPSAltitudeRef#={"0" if alt >= 0 else "1"}',
                    ]
                else:
                    sync_args += ['-XMP:GPSAltitude=', '-XMP:GPSAltitudeRef=']
                if sync_args:
                    _run_exiftool(sync_args, file_path, strict=True)
            except RestorePendingError:
                raise
            except Exception as sync_err:
                log_warning(
                    f"音频 XMP GPS 同步写入失败（保留已写入的位置）: "
                    f"{file_path} - {sync_err}")

        if success:
            _restore_times(file_path, orig_atime, orig_mtime, orig_crtime)
        else:
            log_warning(f"所有GPS写入方法均失败: {file_path} - {last_err}")
            user_msg = (_("所有GPS写入方法均失败，不支持的音频文件格式")
                        + f"（{format_write_error(last_err, file_path)}）")
            raise _attach_user_message(Exception(
                _("所有GPS写入方法均失败，不支持的音频文件格式")
                + f"（{last_err}）"), user_msg)
    finally:
        if backup_path and os.path.exists(backup_path):
            _safe_remove(backup_path)



def _has_gps_tag_key(key):
    """标签键名是否属于 GPS 相关标签（跨组判断，如 EXIF:GPSLatitude）"""
    return 'GPS' in key


def _file_has_gps_tags(file_path):
    """判断文件是否含 GPS 标签

    读取失败或 ExifTool 不可用时保守返回 True，让调用方走原写入路径
    （由写入路径给出明确错误），避免静默跳过清理。
    """
    md_list = _run_exiftool_json([file_path])
    if not md_list:
        return True
    md = md_list[0]
    if 'Error' in md:
        return True
    return any(_has_gps_tag_key(k) for k in md)


def _clear_sidecar_gps(sidecar):
    """清除 RAW sidecar 中的 GPS 标签，保留其它元数据

    只清 GPS 标签（-XMP:GPS*=），不再整文件删除 sidecar，避免丢失
    Lightroom/DxO 写入的评级、关键字等元数据；仅当清完 GPS 后 sidecar
    已无任何有效元数据时才删除该文件。
    """
    _run_exiftool(['-XMP:GPS*='], sidecar)
    md_list = _run_exiftool_json([sidecar])
    if not md_list:
        # 无法确认是否还有其它元数据：保留 sidecar 更安全
        return
    for md in md_list:
        for key in md:
            if key.startswith(('SourceFile', 'ExifTool:', 'System:', 'File:',
                               'Composite:', 'XMP:XMPToolkit')):
                continue
            return  # 仍有其它元数据，保留 sidecar
    _safe_remove(sidecar)


@_synchronized_file
def remove_gps_info(file_path):
    """从文件中移除所有 GPS 信息

    根据文件类型选择移除方法：
      - RAW：本体含 GPS 时用 ExifTool 就地清除（overwrite_in_place），
        并清除 <file>.xmp sidecar 中的 GPS 标签（保留其它元数据）
      - 视频/音频：使用 ExifTool 清除所有 GPS 相关标签
      - 图像：JPEG 使用 piexif 清空 GPS IFD 数据，其它图像格式直接用 ExifTool

    Args:
        file_path: 文件路径
    """
    orig_atime, orig_mtime, orig_crtime = _get_stat(file_path)
    ext = os.path.splitext(file_path)[1].lower()

    if ext in RAW_EXTENSIONS:
        # RAW 本体：仅当本体确实含 GPS 标签时才改写（避免无谓重写 RAW）；
        # 用 overwrite_in_place=True（复制覆盖）尽量保留文件结构与属性，
        # 避免 -overwrite_original 整文件重写导致相机读不回
        if _file_has_gps_tags(file_path):
            _run_exiftool(['-GPS*=', '-XMP:GPS*='], file_path,
                          overwrite_in_place=True)
        # RAW 的 GPS 可能写入在 <file>.xmp sidecar（无论当前写入方式，
        # 历史 sidecar 都应一并清除 GPS）：只清 GPS 标签，保留其它元数据
        sidecar = f"{file_path}.xmp"
        if os.path.isfile(sidecar):
            _clear_sidecar_gps(sidecar)
    elif ext in VIDEO_EXTENSIONS or ext in AUDIO_EXTENSIONS:
        _run_exiftool(['-GPS*=', '-XMP:GPS*='], file_path)
    elif ext not in PIE_SUPPORTED_EXTENSIONS:
        # 非 JPEG 图像（PNG/TIFF/WebP/HEIC/GIF/BMP 等）直接走 ExifTool：
        # 一次清除 EXIF GPS 与 XMP GPS，避免 piexif 必然失败产生的 traceback 日志
        _run_exiftool(['-GPS*=', '-XMP:GPS*='], file_path)
    else:
        piexif_ok = False
        try:
            temp_path = _piexif_temp_path(file_path, ext)
        except Exception:
            log_exc()
            _run_exiftool(['-GPS*=', '-XMP:GPS*='], file_path)
            _restore_times(file_path, orig_atime, orig_mtime, orig_crtime)
            return
        try:
            _copy_file(file_path, temp_path)
            exif_dict = piexif.load(temp_path)
            exif_dict["GPS"] = {}
            piexif.insert(piexif.dump(exif_dict), temp_path)
            os.replace(temp_path, file_path)
            piexif_ok = True
        except Exception:
            log_exc()
            _run_exiftool(['-GPS*=', '-XMP:GPS*='], file_path)
        finally:
            if os.path.exists(temp_path):
                _safe_remove(temp_path)
        # piexif 只清 EXIF GPS IFD；部分文件（视频转存、相机直写 XMP）
        # 同时在 XMP 组存有 GPS 坐标。仅在确实存在 XMP GPS 标签时才补一次
        # XMP 清理：普通图像不再做无谓的 ExifTool 整文件重写，
        # ExifTool 不可用或探测失败时仅记一行 warning（不再每文件刷 traceback 日志）
        if piexif_ok:
            try:
                md_list = _run_exiftool_json([file_path])
                if not md_list:
                    # ExifTool 不可用或探测失败：无法确认 XMP 组是否残留 GPS，
                    # 记录一行 warning 便于排查（旧实现尝试清理失败也会留痕），
                    # 同时不影响成功探测且无 XMP GPS 时的零调用零日志
                    log_warning(
                        f"无法探测 XMP GPS（ExifTool 不可用或读取失败），可能残留 XMP GPS: {file_path}")
                elif any(k.startswith('XMP') and _has_gps_tag_key(k)
                         for k in md_list[0]):
                    _run_exiftool(['-XMP:GPS*='], file_path)
            except RestorePendingError:
                raise
            except Exception:
                log_exc()

    _restore_times(file_path, orig_atime, orig_mtime, orig_crtime)


@_synchronized_file
def update_image_date(file_path, new_datetime):
    """将日期信息写入图像文件

    JPEG 优先使用 piexif 库写入三个日期标签（DateTimeOriginal、DateTime、
    DateTimeDigitized），失败时回退到 ExifTool；非 JPEG 图像直接用 ExifTool。

    Args:
        file_path: 图像文件路径
        new_datetime: 新的日期时间值
    """
    orig_atime, orig_mtime, orig_crtime = _get_stat(file_path)
    ext = os.path.splitext(file_path)[1].lower()

    # 非 JPEG 图像（PNG/TIFF/WebP/HEIC/GIF/BMP 等）piexif 无法写回，直接走 ExifTool
    if ext not in PIE_SUPPORTED_EXTENSIONS:
        _write_date_with_exiftool(file_path, new_datetime, orig_atime, orig_mtime, orig_crtime)
        return

    # 同目录临时副本 + os.replace 原子替换（见 update_image_gps 说明）；
    # 临时文件创建纳入 try，失败时同样回退 ExifTool
    temp_path = None
    piexif_ok = False
    try:
        temp_path = _piexif_temp_path(file_path, ext)
        _copy_file(file_path, temp_path)
        exif_dict = piexif.load(temp_path)

        if 'Exif' not in exif_dict:
            exif_dict['Exif'] = {}
        date_str = new_datetime.strftime('%Y:%m:%d %H:%M:%S')
        date_bytes = date_str.encode('utf-8')
        exif_dict['Exif'][piexif.ExifIFD.DateTimeOriginal] = date_bytes
        exif_dict['Exif'][piexif.ExifIFD.DateTimeDigitized] = date_bytes
        exif_dict['0th'][piexif.ImageIFD.DateTime] = date_bytes

        piexif.insert(piexif.dump(exif_dict), temp_path)
        if os.path.getsize(temp_path) == 0:
            raise Exception(_("写入结果为空文件"))
        os.replace(temp_path, file_path)
        piexif_ok = True
    except Exception:
        log_exc()
        _write_date_with_exiftool(file_path, new_datetime, orig_atime, orig_mtime, orig_crtime)
    finally:
        if temp_path and os.path.exists(temp_path):
            _safe_remove(temp_path)
    if piexif_ok:
        _sync_jpeg_xmp_date(file_path, date_str)
        _restore_times(file_path, orig_atime, orig_mtime, orig_crtime)


def _write_date_with_exiftool(file_path, new_datetime, orig_atime, orig_mtime, orig_crtime):
    """使用 ExifTool 写入日期的内部函数（非 JPEG 图像与 piexif 失败回退共用）

    与 JPEG piexif 路径一致：写入前探测文件已有的 XMP 日期标签（如
    XMP:CreateDate/ModifyDate/DateCreated/DateTime），并合并进同一次写入，
    避免主写入完成后旧 XMP 日期残留；无 XMP 的文件不会新增 XMP 段。
    """
    date_str = new_datetime.strftime('%Y:%m:%d %H:%M:%S')
    args = [f'-DateTimeOriginal={date_str}',
            f'-DateTime={date_str}',
            f'-DateTimeDigitized={date_str}']
    args += _collect_xmp_date_sync_args(file_path, date_str)
    _run_exiftool(args, file_path, strict=True)
    _restore_times(file_path, orig_atime, orig_mtime, orig_crtime)


@_synchronized_file
def update_raw_date(file_path, new_datetime):
    """使用 ExifTool 将日期写入 RAW 文件

    仅用于 RAW_EXTENSIONS 中的相机 RAW（EXIF 标签：DateTimeOriginal /
    DateTime / CreateDate）；非 JPEG 普通图像与杂项 RAW 走 update_image_date，
    使所有入口写入的日期标签集一致。
    """
    orig_atime, orig_mtime, orig_crtime = _get_stat(file_path)
    d = new_datetime.strftime("%Y:%m:%d %H:%M:%S")
    args = [f'-DateTimeOriginal={d}', f'-DateTime={d}', f'-CreateDate={d}']
    # 同步 RAW 中原有的 XMP 日期标签（无 XMP 不新增），与图像写入端一致
    args += _collect_xmp_date_sync_args(file_path, d)
    # 与 update_raw_gps / remove_gps_info 一致：RAW 本体用 in_place 覆盖，
    # 避免 -overwrite_original 整文件重写（新 inode）丢文件属性/导致相机读不回
    _run_exiftool(args, file_path, strict=True, overwrite_in_place=True)
    _restore_times(file_path, orig_atime, orig_mtime, orig_crtime)


@_synchronized_file
def update_video_date(file_path, new_datetime):
    """使用 ExifTool 将日期写入视频文件（尝试多种标签路径）

    QuickTime 日期按规范为 UTC 存储，写入必须带 `-api QuickTimeUTC=1`：
    读取端（read_quicktime_datetime / extract_media_datetime_exiftool /
    extract_video_gps_with_exiftool）按 UTC 转本地，写入端若按默认
    “墙上时间原样写入”会造成写→读固定偏移本地时区。
    """
    orig_atime, orig_mtime, orig_crtime = _get_stat(file_path)
    d = new_datetime.strftime("%Y:%m:%d %H:%M:%S")
    qt_api = ['-api', 'QuickTimeUTC=1']

    xmp_method = [f'-XMP:CreateDate={d}', f'-XMP:ModifyDate={d}']
    methods = [
        # QuickTime/Keys 日期：CreateDate/MediaCreateDate 之外同步 CreationDate
        # （MOV 等容器的 Keys:CreationDate，读取端视频优先于 CreateDate，
        # 不更新会持续返回旧拍摄日期）
        [f'-QuickTime:CreateDate={d}', f'-QuickTime:MediaCreateDate={d}',
         f'-QuickTime:CreationDate={d}'],
        xmp_method,
        [f'-UserData:CreateDate={d}', f'-UserData:ModifyDate={d}'],
        [f'-CreateDate={d}', f'-MediaCreateDate={d}'],
    ]

    # 多方法共用一份备份（见 update_video_gps 说明）
    backup_path = _make_backup(file_path)
    # 文件既有的 XMP 日期标签（无 XMP 不新增）：容器方法写完后同步更新
    xmp_sync_args = _collect_xmp_date_sync_args(file_path, d)
    try:
        success = False
        last_err = None
        chosen = None
        for method in methods:
            try:
                _run_exiftool([*qt_api, *method], file_path, strict=True,
                              external_backup=backup_path)
                success = True
                chosen = method
                break
            except WriteTimeoutError:
                # 超时说明文件/存储过慢，换容器方法只会再次超时并放大等待。
                raise
            except RestorePendingError:
                # 原文件恢复失败且已保留备份：立即停止尝试其它写入方法，
                # 避免在未恢复的文件上继续写入造成二次损坏；共享备份受保护，
                # 外层 finally 的清理不会删除它，批量结束后统一重试恢复
                raise
            except Exception as e:
                # 单个方法失败很常见（容器不支持该标签组）：不逐条打堆栈，
                # 全部方法失败后在下面记一行 warning 摘要
                last_err = e
                continue

        if success:
            # 同步既有 XMP 日期（如 QuickTime 方法成功时旧 XMP:CreateDate/
            # ModifyDate 仍残留）。不传 external_backup：失败恢复最多回滚到
            # 已写入容器日期的中间态，保留主写入结果。
            prefixes = ()
            if chosen is xmp_method:
                prefixes = ('-XMP:CreateDate=', '-XMP:ModifyDate=')
            remaining = [a for a in xmp_sync_args
                         if not (prefixes and a.startswith(prefixes))]
            if remaining:
                try:
                    _run_exiftool(remaining, file_path, strict=True)
                except RestorePendingError:
                    raise
                except Exception as sync_err:
                    log_warning(
                        f"视频 XMP 日期同步写入失败（保留容器日期）: "
                        f"{file_path} - {sync_err}")
            _restore_times(file_path, orig_atime, orig_mtime, orig_crtime)
        else:
            log_warning(f"所有日期写入方法均失败: {file_path} - {last_err}")
            user_msg = (_("所有日期写入方法均失败，不支持的视频文件格式")
                        + f"（{format_write_error(last_err, file_path)}）")
            raise _attach_user_message(Exception(
                _("所有日期写入方法均失败，不支持的视频文件格式")
                + f"（{last_err}）"), user_msg)
    finally:
        if backup_path and os.path.exists(backup_path):
            _safe_remove(backup_path)


@_synchronized_file
def update_audio_date(file_path, new_datetime):
    """使用 ExifTool 将日期写入音频文件（通过 XMP 标签）

    M4A 等 QuickTime 容器同时带有 QuickTime 日期标签，且读取端优先级
    QuickTime 高于 XMP；写入 XMP 后需同步写 QuickTime（同样带
    `-api QuickTimeUTC=1`），否则旧 QuickTime 日期会遮蔽新日期。
    """
    orig_atime, orig_mtime, orig_crtime = _get_stat(file_path)
    d = new_datetime.strftime("%Y:%m:%d %H:%M:%S")
    qt_api = ['-api', 'QuickTimeUTC=1']
    ext = os.path.splitext(os.fspath(file_path))[1].lower()

    xmp_method = [f'-XMP:DateCreated={d}', f'-XMP:ModifyDate={d}']
    qt_method = [f'-QuickTime:CreateDate={d}', f'-QuickTime:MediaCreateDate={d}',
                 f'-QuickTime:CreationDate={d}']
    methods = [
        xmp_method,
        qt_method,
        [f'-CreateDate={d}', f'-ModifyDate={d}'],
    ]

    # 多方法共用一份备份（见 update_video_gps 说明）
    backup_path = _make_backup(file_path)
    # 文件既有的 XMP 日期标签（无 XMP 不新增）：主写入后同步更新
    xmp_sync_args = _collect_xmp_date_sync_args(file_path, d)
    try:
        success = False
        last_err = None
        chosen = None
        for method in methods:
            try:
                _run_exiftool([*qt_api, *method], file_path, strict=True,
                              external_backup=backup_path)
                success = True
                chosen = method
                break
            except WriteTimeoutError:
                # 超时说明文件/存储过慢，换容器方法只会再次超时并放大等待。
                raise
            except RestorePendingError:
                # 原文件恢复失败且已保留备份：立即停止尝试其它写入方法，
                # 避免在未恢复的文件上继续写入造成二次损坏；共享备份受保护，
                # 外层 finally 的清理不会删除它，批量结束后统一重试恢复
                raise
            except Exception as e:
                # 单个方法失败很常见（容器不支持该标签组）：不逐条打堆栈，
                # 全部方法失败后在下面记一行 warning 摘要
                last_err = e
                continue

        if success:
            # QuickTime 容器（M4A 等）同步写入 QuickTime 日期：主方法已写
            # XMP 成功时补写，失败仅忽略（保持 XMP 结果，不连带回滚）。
            # 不传 external_backup：失败恢复最多回到已含新 XMP 的中间态。
            if chosen is xmp_method and ext in ('.m4a', '.m4b', '.m4r'):
                try:
                    _run_exiftool([*qt_api, *qt_method], file_path, strict=True)
                except RestorePendingError:
                    raise
                except Exception as sync_err:
                    # 保持 XMP 结果不回滚，但必须留痕：读取端 QuickTime 优先于
                    # XMP，同步失败时重扫仍会读到旧日期，静默吞掉会让问题无法排查
                    log_warning(
                        f"音频 QuickTime 日期同步写入失败（保留 XMP 日期）: "
                        f"{file_path} - {sync_err}")
            # 同步其余既有 XMP 日期标签（如 XMP:CreateDate/DateTimeOriginal），
            # 排除主方法已写入的 DateCreated/ModifyDate；同样不回滚主结果
            prefixes = ()
            if chosen is xmp_method:
                prefixes = ('-XMP:DateCreated=', '-XMP:ModifyDate=')
            remaining = [a for a in xmp_sync_args
                         if not (prefixes and a.startswith(prefixes))]
            if remaining:
                try:
                    _run_exiftool(remaining, file_path, strict=True)
                except RestorePendingError:
                    raise
                except Exception as sync_err:
                    log_warning(
                        f"音频 XMP 日期同步写入失败（保留容器日期）: "
                        f"{file_path} - {sync_err}")
            _restore_times(file_path, orig_atime, orig_mtime, orig_crtime)
        else:
            log_warning(f"所有日期写入方法均失败: {file_path} - {last_err}")
            user_msg = (_("所有日期写入方法均失败，不支持的音频文件格式")
                        + f"（{format_write_error(last_err, file_path)}）")
            raise _attach_user_message(Exception(
                _("所有日期写入方法均失败，不支持的音频文件格式")
                + f"（{last_err}）"), user_msg)
    finally:
        if backup_path and os.path.exists(backup_path):
            _safe_remove(backup_path)


@_synchronized_file
def clear_audio_date(file_path):
    """清除音频文件中的所有日期标签"""
    orig_atime, orig_mtime, orig_crtime = _get_stat(file_path)
    _run_exiftool(['-time:all='], file_path)
    _restore_times(file_path, orig_atime, orig_mtime, orig_crtime)


@_synchronized_file
def blank_exif_dates(file_path):
    """使用 ExifTool 清空 EXIF/XMP 日期标签

    将 ALLDates 设置为 0001:01:01 00:00:00，
    而非删除标签，以保持 EXIF 结构完整；同时删除 XMP 组中
    写入/同步端可能生成的附加日期标签（-AllDates 不覆盖它们）。
    """
    orig_atime, orig_mtime, orig_crtime = _get_stat(file_path)

    # RAW 本体就地覆盖，与 update_raw_date/update_raw_gps 保持一致。
    # -AllDates 只映射 DateTimeOriginal/CreateDate/ModifyDate；
    # update_image_date/_write_date_with_exiftool/_sync_jpeg_xmp_date/
    # update_raw_date 还会写入或同步 XMP:DateTimeDigitized、XMP:DateCreated、
    # XMP:DateTime（-DateTime 在部分容器映射到 XMP-tiff:DateTime），
    # 不清除会让旧拍摄日期残留在文件元数据中（本程序回读虽由 0001 哨兵
    # 遮蔽，但其它软件仍能读到旧日期）。删除不存在的标签是安全空操作，
    # 不会给无 XMP 的文件新增 XMP 段（实测 ExifTool 13.33）。
    ext = os.path.splitext(os.fspath(file_path))[1].lower()
    args = [
        '-AllDates=0001:01:01 00:00:00',
        '-XMP:DateTimeDigitized=',
        '-XMP:DateCreated=',
        '-XMP:DateTime=',
    ]
    _run_exiftool(args, file_path,
                  overwrite_in_place=ext in RAW_EXTENSIONS)

    _restore_times(file_path, orig_atime, orig_mtime, orig_crtime)


@_synchronized_file
def clear_video_date(file_path):
    """清除视频文件中的所有日期标签"""
    orig_atime, orig_mtime, orig_crtime = _get_stat(file_path)
    _run_exiftool(['-time:all='], file_path)
    _restore_times(file_path, orig_atime, orig_mtime, orig_crtime)


def _gps_from_tags(tags):
    """从 exifread 解析出的 tags 中提取 GPS 坐标（度/分/秒转十进制度数）"""
    lat = lon = alt = None
    if 'GPS GPSLatitude' in tags and 'GPS GPSLongitude' in tags:
        lat = _ratio_deg_to_float(tags['GPS GPSLatitude'].values)
        lon = _ratio_deg_to_float(tags['GPS GPSLongitude'].values)
        if lat is not None and 'GPS GPSLatitudeRef' in tags and str(tags['GPS GPSLatitudeRef']) == 'S':
            lat = -lat
        if lon is not None and 'GPS GPSLongitudeRef' in tags and str(tags['GPS GPSLongitudeRef']) == 'W':
            lon = -lon

    if 'GPS GPSAltitude' in tags:
        try:
            vals = tags['GPS GPSAltitude'].values
            v = vals[0] if vals else None
            if v is not None:
                if hasattr(v, "num"):
                    # exifread 的 Ratio 继承 Fraction，0/0 时 num/den 均为 0，
                    # float(v) 会抛 ZeroDivisionError，必须显式防护
                    den = float(getattr(v, 'den', 1))
                    alt = float(v.num) / den if den != 0 else None
                else:
                    alt = float(v)
                if alt is not None and 'GPS GPSAltitudeRef' in tags:
                    refs = tags['GPS GPSAltitudeRef'].values
                    if refs and refs[0] == 1:
                        alt = -alt
        except (AttributeError, IndexError, ValueError, ZeroDivisionError, TypeError):
            alt = None

    if lat is not None or lon is not None:
        lat, lon = _validated_coords(lat, lon)
        if lat is None or lon is None:
            return None, None, None
    # 与 _parse_gps_from_md 一致：无有效经纬度时不保留「仅高度」，
    # 避免仅带 GPSAltitude 的文件被扫描为无位置文件却携带高度
    if lat is None or lon is None:
        return None, None, None
    if alt is not None:
        alt = _finite_float(alt)
    return lat, lon, alt


def extract_exif_gps(file_path):
    """使用 exifread 库从图像文件中提取 GPS 数据

    exifread 库可以处理更广泛的 EXIF 格式。
    坐标从度/分/秒格式转换为十进制度数。

    Args:
        file_path: 文件路径

    Returns:
        tuple: (纬度, 经度, 高度)，失败返回 (None, None, None)
    """
    if not _can_exifread(file_path):
        return None, None, None
    try:
        with open(file_path, 'rb') as f:
            tags = exifread.process_file(f, details=False)
        return _gps_from_tags(tags)
    except Exception:
        # exifread 对畸形文件可能抛非标准异常（见 read_exif_datetime 说明）
        log_exc()
        return None, None, None


def extract_pil_gps(file_path):
    """使用 Pillow (PIL) 库从图像文件中提取 GPS 数据

    作为 exifread 的备选方案。Pillow 的 EXIF 处理相对有限，
    但在某些 exifread 无法解析的文件上可能成功。

    Args:
        file_path: 文件路径

    Returns:
        tuple: (纬度, 经度, 高度)，失败返回 (None, None, None)
    """
    # EXIFREAD/PIL 都不支持的格式（CR3/RAF/X3F/MRW/EXR/HDR 等）直接跳过：
    # 调用 Image.open 必抛 UnidentifiedImageError 并逐文件记 traceback 噪音，
    # 这些格式由上层 ExifTool 路径兜底。
    try:
        ext = os.path.splitext(os.fspath(file_path))[1].lower()
    except TypeError:
        ext = ''
    if ext in PIL_UNSUPPORTED_EXTENSIONS:
        return None, None, None
    try:
        with Image.open(file_path) as img:
            exif_data = img.getexif()
            if not exif_data:
                return None, None, None
            for tag, val in exif_data.items():
                tname = TAGS.get(tag, tag)
                if tname == 'GPSInfo':
                    if isinstance(val, int):
                        # Pillow 10+ 的 getexif() 对 GPSInfo 只返回 IFD 偏移
                        # （int），必须经 get_ifd 展开成实际标签字典，
                        # 否则 val.items() 抛 AttributeError 被跳过、GPS 恒为 None
                        try:
                            val = exif_data.get_ifd(tag)
                        except Exception:
                            log_exc()
                            return None, None, None
                    gps_data = {}
                    try:
                        items = val.items()
                    except AttributeError:
                        # 某些文件的 GPSInfo 值不是可迭代字典（如 int），跳过
                        items = []
                    for gt, gv in items:
                        gps_data[GPSTAGS.get(gt, gt)] = gv
                    lat = lon = alt = None
                    if 'GPSLatitude' in gps_data and 'GPSLongitude' in gps_data:
                        latv, lonv = gps_data['GPSLatitude'], gps_data['GPSLongitude']
                        # 逐分量安全转换：Pillow 11 零分母抛 ZeroDivisionError、
                        # 12 返回 nan，未防护会导致整份坐标丢失并写 ERROR traceback
                        lat = _pil_dms_to_degrees(latv)
                        lon = _pil_dms_to_degrees(lonv)
                        # Pillow 对部分文件返回 bytes（如 b'S'），必须先解码再比较；
                        # 直接 str(b'S') 得到 "b'S'" 永不等于 'S'，会丢失南纬/西经符号
                        lat_ref = gps_data.get('GPSLatitudeRef', 'N')
                        if isinstance(lat_ref, bytes):
                            lat_ref = lat_ref.decode('ascii', errors='ignore')
                        if str(lat_ref).strip().upper() == 'S':
                            lat = -lat
                        lon_ref = gps_data.get('GPSLongitudeRef', 'E')
                        if isinstance(lon_ref, bytes):
                            lon_ref = lon_ref.decode('ascii', errors='ignore')
                        if str(lon_ref).strip().upper() == 'W':
                            lon = -lon
                    if lat is not None or lon is not None:
                        lat, lon = _validated_coords(lat, lon)
                    # 与 _parse_gps_from_md/_gps_from_tags 一致：无有效经纬度时
                    # 不返回「仅高度」，无位置文件不应携带残留高度
                    if lat is None or lon is None:
                        return None, None, None
                    if 'GPSAltitude' in gps_data:
                        v = gps_data['GPSAltitude']
                        if isinstance(v, tuple) and len(v) >= 2:
                            num = _safe_pil_rational(v[0])
                            den = _safe_pil_rational(v[1])
                            alt = num / den if (num is not None and den) else None
                        else:
                            alt = _safe_pil_rational(v)
                        alt_ref = gps_data.get('GPSAltitudeRef', 0)
                        if isinstance(alt_ref, bytes):
                            alt_ref = alt_ref[0] if alt_ref else 0
                        if alt is not None and alt_ref == 1:
                            alt = -alt
                    if alt is not None:
                        alt = _finite_float(alt)
                    return lat, lon, alt
    except Image.UnidentifiedImageError:
        # 未知/非 PIL 可识别格式（含改名文件、新格式扩展名）：属正常情形，
        # 返回空由上层 ExifTool 兜底，不写 ERROR traceback
        return None, None, None
    except (FileNotFoundError, PermissionError):
        # 文件已删除/无权限：由调用方按空值或扫描失败占位处理
        return None, None, None
    except OSError as e:
        # 截断/损坏图像等：记一行 warning（不写完整 traceback），继续由上层兜底
        log_warning(f"PIL 读取图像失败（已跳过 GPS 提取）: {file_path}: {e}")
        return None, None, None
    except Exception:
        log_exc()
    return None, None, None


def _is_tiff_based_file(file_path):
    """判断文件是否为 TIFF 系容器（头两字节 II/MM）

    exifread/PIL 只能解析 TIFF/JPEG/PNG/WebP/HEIC；TIFF 系 RAW（NEF/CR2/
    ARW/DNG/ORF/RW2 等）可被 exifread 解析，非 TIFF 系（CR3/RAF/X3F/MRW/
    R3D 等）无法解析，只能靠 ExifTool 读取本体元数据。
    """
    try:
        with open(file_path, 'rb') as f:
            return f.read(2) in (b'II', b'MM')
    except OSError:
        return False


def extract_raw_gps_with_exiftool(file_path):
    """使用 ExifTool 从 RAW 文件本体或 XMP sidecar 提取 GPS

    RAW 若采用 XMP sidecar 方式写过，GPS 存在 <file>.xmp 中且 RAW 本体
    不变。优先读 sidecar（几 KB，远快于读整个 RAW）；非 TIFF 系 RAW
    （CR3/RAF/X3F 等）exifread 无法解析本体，仍需读本体（直接写入模式
    或相机自带 GPS）。

    性能：TIFF 系 RAW（exifread 已确认本体读不到 GPS）且 sidecar 不存在
    时直接返回 None，避免为每个无 GPS 的 RAW 启动 ExifTool。只读调用走
    常驻进程池，省去每文件启动一次 perl 进程的开销。

    Args:
        file_path: RAW 文件路径

    Returns:
        tuple: (纬度, 经度, 高度)，失败返回 (None, None, None)
    """
    file_path = os.fspath(file_path)
    sidecar = f"{file_path}.xmp"
    has_sidecar = os.path.isfile(sidecar)
    tiff_based = _is_tiff_based_file(file_path)
    # 短路：本体为 TIFF 系（exifread 已确认读不到 GPS）且无 sidecar；
    # 非 TIFF 系 RAW 的 GPS 只能由 ExifTool 读取，不能短路
    if not has_sidecar and tiff_based:
        return None, None, None

    targets = []
    if has_sidecar:
        targets.append(sidecar)
    if not tiff_based:
        targets.append(file_path)
    md_list = _run_exiftool_json(targets)
    if not md_list:
        return None, None, None

    # 遍历所有返回对象（可能含 sidecar 与 RAW 本体两条），取第一个能解析出
    # 合法经纬度（有限且在合法范围内）的对象；畸形/越界坐标跳过并继续兜底
    for md in md_list:
        lat_v = lon_v = None
        if 'Composite:GPSLatitude' in md and 'Composite:GPSLongitude' in md:
            lat_v, lon_v = _validated_coords(
                md.get('Composite:GPSLatitude'), md.get('Composite:GPSLongitude'))
        elif 'XMP:GPSLatitude' in md and 'XMP:GPSLongitude' in md:
            lat_v, lon_v = _validated_coords(
                md.get('XMP:GPSLatitude'), md.get('XMP:GPSLongitude'))
        elif 'EXIF:GPSLatitude' in md and 'EXIF:GPSLongitude' in md:
            lat_v, lon_v = _validated_coords(
                md.get('EXIF:GPSLatitude'), md.get('EXIF:GPSLongitude'))
        if lat_v is None or lon_v is None:
            continue
        alt_v = None
        for alt_key in ('Composite:GPSAltitude', 'XMP:GPSAltitude', 'EXIF:GPSAltitude'):
            if alt_key in md:
                alt_v = _finite_float(md[alt_key])
                break
        return lat_v, lon_v, alt_v
    return None, None, None


_DATE_TAG_KEYS = (
    'EXIF:DateTimeOriginal', 'Composite:DateTimeOriginal',
    # GIF/BMP 等无 EXIF 容器格式：本程序经 ExifTool 写入的日期被映射到
    # XMP-exif / XMP-tiff 组，必须列入才能回读（否则写入成功却扫描不到日期）
    'XMP:DateTimeOriginal',
    'EXIF:CreateDate', 'EXIF:DateTimeDigitized',
    'QuickTime:MediaCreateDate', 'QuickTime:CreateDate',
    'QuickTime:CreationDate', 'Keys:CreationDate',
    # 音频容器日期：ID3（MP3）与 Vorbis（FLAC/OGG）标签，外部工具写入的
    # 拍摄/创建日期需能被扫描与「跳过已有日期」识别（本程序写入 M4A 走
    # QuickTime/XMP，已在上面覆盖）
    'ID3:DateTimeOriginal', 'ID3:RecordingTime', 'Vorbis:Date',
    'XMP:CreateDate', 'XMP:DateCreated',
    'XMP:DateTimeDigitized', 'XMP:DateTime',
)

# 视频元数据日期候选：只取容器内时间标签。File:FileModifyDate /
# System:FileModifyDate 属于文件系统时间而非拍摄日期，若列入会让
# 「只处理有原始日期的文件」对无日期视频失效（总是按 mtime 被处理）
_VIDEO_DATE_TAG_KEYS = (
    'QuickTime:MediaCreateDate', 'QuickTime:MediaModifyDate',
    'QuickTime:CreationDate', 'QuickTime:CreateDate',
    'QuickTime:ModifyDate', 'Keys:CreationDate',
)


def _parse_datetime_from_md(md, keys):
    """从 ExifTool JSON 字典按候选键顺序解析日期（QuickTime 按 UTC 转本地）"""
    try:
        for key in keys:
            if key in md and md[key]:
                parsed, had_tz = _parse_video_time_detailed(str(md[key]))
                if parsed:
                    # QuickTime/Keys 时间始终为 UTC（即使 ExifTool 输出不带 Z 后缀）。
                    # 若原始字符串已带 Z/±HH:MM，解析阶段已转成本地时间，
                    # 再转一次会导致偏移重复
                    if key.startswith(('QuickTime:', 'Keys:')) and not had_tz:
                        utc_dt = parsed.replace(tzinfo=timezone.utc)
                        parsed = utc_dt.astimezone().replace(tzinfo=None)
                    return parsed
    except (ValueError, TypeError, OSError):
        log_exc()
    return None


def _finite_float(value):
    """转换为有限 float；None、非数值、NaN、±Inf 均返回 None"""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _validated_coords(lat, lon):
    """校验经纬度为有限值且在合法范围内，否则返回 (None, None)

    所有元数据读取路径（exifread/PIL/ExifTool JSON/QuickTime）统一复用：
    畸形或损坏的坐标（NaN/Inf/越界）不能被当作有效 GPS 进入扫描结果。
    """
    lat_f, lon_f = _finite_float(lat), _finite_float(lon)
    if lat_f is None or lon_f is None:
        return None, None
    if -90 <= lat_f <= 90 and -180 <= lon_f <= 180:
        return lat_f, lon_f
    return None, None


def _parse_gps_from_md(md):
    """从 ExifTool JSON 字典解析 (纬度, 经度, 高度)

    依次兼容 Composite / QuickTime / XMP / Keys / UserData / EXIF 组；
    所有候选坐标统一经 _validated_coords 校验（有限且范围合法），无效值
    会继续尝试后续候选组；无有效坐标时返回 (None, None, None)。
    """
    lat = lon = alt = None
    try:
        if 'Composite:GPSLatitude' in md and 'Composite:GPSLongitude' in md:
            lat, lon = _validated_coords(
                md.get('Composite:GPSLatitude'), md.get('Composite:GPSLongitude'))
        if lat is None and 'QuickTime:GPSCoordinates' in md:
            lat, lon = _parse_gps_coordinates(md['QuickTime:GPSCoordinates'])
        if lat is None and 'XMP:GPSLatitude' in md and 'XMP:GPSLongitude' in md:
            lat, lon = _validated_coords(
                md.get('XMP:GPSLatitude'), md.get('XMP:GPSLongitude'))
        if lat is None and 'Keys:GPSCoordinates' in md:
            lat, lon = _parse_gps_coordinates(md['Keys:GPSCoordinates'])
        if lat is None and 'UserData:GPSCoordinates' in md:
            lat, lon = _parse_gps_coordinates(md['UserData:GPSCoordinates'])
        if lat is None and 'EXIF:GPSLatitude' in md and 'EXIF:GPSLongitude' in md:
            lat, lon = _validated_coords(
                md.get('EXIF:GPSLatitude'), md.get('EXIF:GPSLongitude'))
            if lat is not None and lon is not None:
                # EXIF GPS 坐标为无符号绝对值，南纬/西经由 Ref 表示
                lat_ref = md.get('EXIF:GPSLatitudeRef')
                lon_ref = md.get('EXIF:GPSLongitudeRef')
                if isinstance(lat_ref, str) and lat_ref.strip().upper().startswith('S'):
                    lat = -abs(lat)
                if isinstance(lon_ref, str) and lon_ref.strip().upper().startswith('W'):
                    lon = -abs(lon)

        if 'Composite:GPSAltitude' in md:
            alt = _finite_float(md['Composite:GPSAltitude'])
        if alt is None and 'XMP:GPSAltitude' in md:
            alt = _finite_float(md['XMP:GPSAltitude'])
            if alt is not None:
                # XMP 高度为无符号值，符号由 GPSAltitudeRef 表示
                ref = md.get('XMP:GPSAltitudeRef')
                if alt is not None and (ref in (1, '1')
                                        or (isinstance(ref, str) and 'below' in ref.lower())):
                    alt = -abs(alt)
        if alt is None and 'QuickTime:GPSAltitude' in md:
            alt = _finite_float(md['QuickTime:GPSAltitude'])
    except Exception:
        log_exc()
    if lat is None or lon is None:
        return None, None, None
    return lat, lon, alt


def extract_media_datetime_exiftool(file_path):
    """使用 ExifTool 读取媒体文件的拍摄日期（RAW/HEIC/WebP/视频/音频等）

    exifread/QuickTime 二进制解析覆盖不了 RAW、HEIC、WebP、MKV/AVI 等
    容器；「跳过已有日期」等需要准确判断文件是否已有拍摄日期的场景
    必须依赖 ExifTool 读取，否则会把已有日期的文件误判为无日期而覆盖。
    只读调用走常驻进程池，避免每文件启动一次 perl 进程。

    Args:
        file_path: 文件路径

    Returns:
        datetime or None: 读取失败或 ExifTool 不可用时返回 None
    """
    file_path = os.fspath(file_path)
    md_list = _run_exiftool_json([file_path])
    if not md_list:
        return None
    md = md_list[0]
    return _parse_datetime_from_md(md, _DATE_TAG_KEYS)


def extract_audio_metadata_with_exiftool(file_path):
    """用 ExifTool 一次读取音频文件的日期与 GPS（XMP/QuickTime 容器）

    音频 GPS 经 update_audio_gps 写入 XMP，日期可能落在 QuickTime 或
    XMP；一次 `-j -G -n` 同时解析两者，避免扫描音频时两次启动/调用。
    无 ExifTool、读取失败或无数据时返回 (None, None, None, None)。

    Args:
        file_path: 音频文件路径

    Returns:
        tuple: (纬度, 经度, 高度, 时间)
    """
    file_path = os.fspath(file_path)
    md_list = _run_exiftool_json([file_path])
    if not md_list:
        return None, None, None, None
    md = md_list[0]
    dt = _parse_datetime_from_md(md, _DATE_TAG_KEYS)
    lat, lon, alt = _parse_gps_from_md(md)
    return lat, lon, alt, dt


def extract_image_gps_with_exiftool(file_path):
    """用 ExifTool 读取图像文件的 GPS 坐标（EXIF / XMP / Composite 兜底）

    无标准 EXIF 容器的图像（GIF 等，见 config.EXIFTOOL_XMP_GPS_EXTENSIONS）
    经本程序写入时 GPS 落在 XMP-exif 组，exifread 与 Pillow 都读不到；
    此处以一次 `-j -G -n` 读取，依次尝试 EXIF: → XMP: → Composite: 键，
    返回 (纬度, 经度, 高度)；无 GPS 或读取失败返回 (None, None, None)。

    Args:
        file_path: 文件路径

    Returns:
        tuple: (纬度, 经度, 高度)
    """
    file_path = os.fspath(file_path)
    md_list = _run_exiftool_json([file_path])
    if not md_list:
        return None, None, None
    md = md_list[0]
    try:
        for prefix in ('EXIF', 'XMP', 'Composite'):
            lat = _finite_float(md.get(f'{prefix}:GPSLatitude'))
            lon = _finite_float(md.get(f'{prefix}:GPSLongitude'))
            if lat is None or lon is None:
                continue
            if prefix == 'EXIF':
                # -n 下 EXIF:GPSLatitude/GPSLongitude 为无符号绝对值，南纬/西经
                # 的符号在 GPSLatitudeRef='S'/GPSLongitudeRef='W'，忽略会把
                # 负坐标读成正坐标（Composite 组已带符号，仅作兜底）
                lat_ref = md.get('EXIF:GPSLatitudeRef')
                lon_ref = md.get('EXIF:GPSLongitudeRef')
                if isinstance(lat_ref, str) and lat_ref.strip().upper().startswith('S'):
                    lat = -abs(lat)
                if isinstance(lon_ref, str) and lon_ref.strip().upper().startswith('W'):
                    lon = -abs(lon)
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                continue
            alt = _finite_float(md.get(f'{prefix}:GPSAltitude'))
            if alt is not None:
                # EXIF/XMP 的 GPSAltitude 为无符号值，负高度由 GPSAltitudeRef
                # 表示（0=海平面以上，1=以下）；-n 下为数值，也兼容文本形式
                ref = md.get(f'{prefix}:GPSAltitudeRef')
                if ref in (1, '1') or (isinstance(ref, str) and 'below' in ref.lower()):
                    alt = -abs(alt)
            return lat, lon, alt
    except Exception:
        log_exc()
    return None, None, None


def _parse_gps_coordinates(value):
    """解析 QuickTime/Keys/UserData 的 GPSCoordinates 值，返回 (lat, lon)

    兼容逗号/空格分隔：ExifTool -n 输出为空格分隔（如 "39.9 116.4"），
    部分容器/旧版本输出为逗号分隔（如 "39.9,116.4"）；第三段为高度，忽略。
    无分隔符的 ISO 6709 紧凑格式（如 "+39.9000+116.4000+050.000/"）也能解析。
    解析失败返回 (None, None)。
    """
    if value is None:
        return None, None
    if isinstance(value, (list, tuple)):
        parts = list(value)
    else:
        text = str(value).strip()
        parts = [p for p in re.split(r'[,\s]+', text) if p]
        if len(parts) < 2:
            iso = re.findall(r'[+-]\d+(?:\.\d+)?', text)
            if len(iso) >= 2:
                parts = iso
    try:
        if len(parts) >= 2:
            lat_v, lon_v = float(parts[0]), float(parts[1])
            return _validated_coords(lat_v, lon_v)
    except (TypeError, ValueError):
        log_exc()
    return None, None


def extract_video_gps_with_exiftool(file_path):
    """使用 ExifTool 从视频文件中提取 GPS 和时间数据

    ExifTool 以 JSON 格式输出所有元数据，从中提取 GPS 坐标和创建时间。
    尝试多种可能的标签路径（QuickTime、XMP、Keys、UserData 等）。
    只读调用走常驻进程池，避免每帧/每文件启动一次 perl 进程。

    Args:
        file_path: 视频文件路径

    Returns:
        tuple: (纬度, 经度, 高度, 时间)，失败返回 (None, None, None, None)
    """
    file_path = os.fspath(file_path)
    md_list = _run_exiftool_json([file_path])
    if not md_list:
        return None, None, None, None

    try:
        md = md_list[0]
        video_time = _parse_datetime_from_md(md, _VIDEO_DATE_TAG_KEYS)
        lat, lon, alt = _parse_gps_from_md(md)
        return lat, lon, alt, video_time
    except Exception:
        log_exc()
        return None, None, None, None
