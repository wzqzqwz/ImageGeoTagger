"""残留临时/备份文件自动回收

写盘过程会产生两类辅助文件，正常应在写入结束或恢复后删除：
  * ``<文件名>_exiftool_tmp`` —— ExifTool 重写文件时的临时副本（原文件同目录）
  * ``.igt_bak_<时间戳>_<原文件名>_<随机8位>.<扩展名>`` —— 写前安全备份
    （默认放「程序所在目录/backups」，不可写时回退程序数据目录/backups，
    仍不可用再回退系统临时目录）

在 SMB/网络卷、安全软件拦截等 unlink 失败的环境里，删除失败会让它们
残留在照片目录或缓存中（单个 30MB 左右，成百上千个就是十几 GB）。本模块负责：

  1. ``truncate_release()``：删除失败时把普通文件截断为 0 字节归还磁盘空间
     （拒绝符号链接/非普通文件，绝不跟随链接碰到原片）；仍无法删除且位于
     原路径的临时文件由 exif_utils 改名让位为 ``.igt_stale_tmp_*``。
  2. ``cleanup_folder()``：扫描指定目录，自动清除已无用途的残留：
       - ``*_exiftool_tmp``：原文件仍在（或原文件本身是程序备份）、或超过
         宽限期时清理；原文件不存在且未超宽限期的保守保留并告警。
       - ``.igt_stale_tmp_*``：改名让位产物，超过 5 分钟后清除。
       - ``.igt_bak_*``：0 字节空备份超过 30 分钟清（旧版本可能残留在照片
         目录）；非空备份超过宽限期（默认 7 天）后清理。
       - ``.igt_backup_*``：恢复失败时特意保留的唯一原始副本，绝不自动
         删除，只在结果里列出并告警，提示用户人工确认。
  3. ``purge_backup_cache()``：清理备份缓存目录（程序所在目录/backups 及
     旧版默认位置 程序数据目录/backups）中超过宽限期的陈旧备份
     （0 字节超 30 分钟，非空超 7 天）。
  4. ``schedule_folder_cleanup()``：后台线程执行，不阻塞界面；同一目录
     同时只跑一个清理任务。
  5. 命名与台账：写前备份名保留原文件名便于人工识别；
     ``record_backup`` / ``lookup_backup_source`` / ``compact_backup_ledger``
     通过程序数据目录（默认 程序所在目录/.imagegeotagger）的
     backup_ledger.jsonl 记录备份与原片完整路径对应。
"""

import contextlib
import json
import os
import stat
import tempfile
import threading
import time

from utils.app_paths import app_data_dir as _base_data_dir, program_dir
from utils.logging_utils import log_exc, log_warning
from utils.io_pool import io_pool
from utils.io_pool import IoPoolShutdownError, is_io_pool_shutting_down

# ExifTool 在目标文件名后追加的临时后缀
TMP_SUFFIX = '_exiftool_tmp'
# 删除失败时改名让位产生的隐藏文件前缀
STALE_TMP_PREFIX = '.igt_stale_tmp_'
# 写前备份前缀（tempfile.mkstemp(prefix='.igt_bak_')）
BAK_PREFIX = '.igt_bak_'
# 恢复失败时特意保留的备份标记（<原文件名>.igt_backup_<时间戳>，存于备份缓存目录）
KEEP_BACKUP_MARK = '.igt_backup_'

# 非空历史备份的自动清理宽限期：崩溃时它可能是唯一的原始副本，留足人工找回时间
DEFAULT_BACKUP_GRACE_SECONDS = 7 * 24 * 3600
# 让位产生的 0 字节残留至少保留这么久，避开正在进行的写入流程
STALE_TMP_GRACE_SECONDS = 300
# 新鲜文件宽限期：新建/修改不足此秒数的 tmp、0 字节备份一律不自动清，
# 避免误伤其它程序实例、外部 ExifTool 或用户脚本正在进行的写入
FRESH_FILE_GRACE_SECONDS = 1800
# 台账压缩临时文件（backup_ledger.jsonl.<随机>.tmp）超过该秒数视为崩溃残留可清理
LEDGER_TEMP_GRACE_SECONDS = 3600

_running_lock = threading.Lock()
_running_dirs = set()
_ledger_lock = threading.Lock()
# 清理任务的 Future 登记：关窗时可等待这些执行文件删除/截断的任务完成
_cleanup_futures_lock = threading.Lock()
_cleanup_futures = set()
# 等待延迟重试恢复的备份路径：恢复失败时原始备份可能是唯一原始副本，
# 调用方 finally / 自动清理线程在其完成恢复前都不允许删除或截断它
_protected_backup_lock = threading.Lock()
_protected_backup_paths = set()


def _backup_path_key(path):
    try:
        return os.path.realpath(os.path.abspath(os.fspath(path)))
    except Exception:
        try:
            return os.path.abspath(os.fspath(path))
        except Exception:
            return str(path)


def protect_backup_path(path):
    """登记需要保护的备份路径（延迟重试恢复期间禁止删除/截断）。"""
    if not path:
        return
    key = _backup_path_key(path)
    with _protected_backup_lock:
        _protected_backup_paths.add(key)


def unprotect_backup_path(path):
    """解除备份路径保护（恢复成功或确认无需保留后调用）。"""
    if not path:
        return
    key = _backup_path_key(path)
    with _protected_backup_lock:
        _protected_backup_paths.discard(key)


def is_protected_backup_path(path):
    """该路径是否处于延迟恢复保护中。

    保护表为空时直接返回 False，不对路径调用 os.path.realpath()：
    SMB 网络盘上 realpath 需逐级 lstat，实测单次要数秒，主线程对每个
    候选文件调用会把界面冻结。
    """
    if not path:
        return False
    with _protected_backup_lock:
        if not _protected_backup_paths:
            return False
    key = _backup_path_key(path)
    with _protected_backup_lock:
        return key in _protected_backup_paths

def app_data_dir():
    """返回程序数据目录（默认 程序所在目录/.imagegeotagger，程序目录不可写时
    回退 ~/.imagegeotagger，或 IMAGE_TAGGER_DATA_DIR 覆盖），不存在时创建。"""
    d = _base_data_dir()
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        pass
    return d


def probe_writable_dir(d):
    """探测目录是否可写，返回 (ok, error)。

    成功返回 (True, None)；失败不抛出，返回 (False, 异常对象) 供调用方
    写日志/分类提示。先 makedirs 再实际写一个探针文件：已存在的目录
    （如 /Applications 下 root 所有、只读挂载/隔离运行）makedirs 会直接
    成功，仅靠权限位判断会误判为可写。
    """
    try:
        os.makedirs(d, exist_ok=True)
        if not os.path.isdir(d):
            return False, NotADirectoryError(f'not a directory: {d}')
        fd, probe = tempfile.mkstemp(prefix='.igt_probe_', dir=d)
        os.close(fd)
        os.remove(probe)
        return True, None
    except OSError as e:
        return False, e


def _ensure_writable_dir(d):
    """确保目录存在且当前用户可写；成功返回 True，失败返回 False（不抛出）。"""
    return probe_writable_dir(d)[0]


def _backup_cache_candidates():
    """写前备份缓存的候选目录（按优先级去重）：
    1. 程序所在目录/backups —— 用户可见；打包运行 .app 时即 .app 所在目录
    2. 程序数据目录/backups —— 程序目录只读/无权限时的回退（旧版默认位置）
    """
    cands = []
    seen = set()
    for d in (os.path.join(program_dir(), 'backups'),
              os.path.join(app_data_dir(), 'backups')):
        try:
            key = os.path.realpath(d)
        except OSError:
            key = d
        if key in seen:
            continue
        seen.add(key)
        cands.append(d)
    return cands


def backup_cache_probe_dirs():
    """按 backup_cache_dir 的实际优先级返回需要探测的缓存目录。

    IMAGE_TAGGER_BACKUP_DIR 环境变量存在时只探测该目录（与
    backup_cache_dir 的行为保持一致，失败后直接回退系统临时目录，
    绝不回退原照片所在目录）；否则返回程序目录/backups 与数据目录/backups。
    供批量处理前的可写性预检复用，以拿到每个目录失败的具体异常写日志。
    """
    env_dir = os.environ.get('IMAGE_TAGGER_BACKUP_DIR')
    if env_dir:
        return [env_dir]
    return _backup_cache_candidates()


def backup_cache_dir():
    """写前备份的缓存目录。

    优先级：IMAGE_TAGGER_BACKUP_DIR 环境变量（测试隔离/手动指定）→
    程序所在目录/backups（打包运行 .app 时即 .app 所在的父目录）→
    程序数据目录/backups（程序目录不可写时回退，如只读卷/隔离运行）→ None
    （返回 None 时调用方回退系统临时目录；绝不回退原照片所在目录）。

    备份写完即删，仅在写入异常中断时短暂保留；删除失败也只占缓存目录
    空间，可由 purge_backup_cache 回收。
    """
    for d in backup_cache_probe_dirs():
        if _ensure_writable_dir(d):
            return d
    return None


def ledger_path():
    """备份台账路径（JSON Lines）：记录每个写前备份对应的原始文件完整路径。"""
    return os.path.join(app_data_dir(), 'backup_ledger.jsonl')


@contextlib.contextmanager
def _ledger_process_lock(path=None):
    """备份台账的跨进程互斥锁（尽力而为，失败降级为不加锁执行）。

    使用同目录 ``<台账>.lock`` 文件 + POSIX flock / Windows msvcrt 文件锁，
    覆盖多实例同时启动压缩台账或并发追加条目的场景；锁文件本身保持存在
    （删除会破坏其它进程的锁语义）。
    """
    lock_path = (os.fspath(path) if path else ledger_path()) + '.lock'
    fh = None
    lock_kind = None
    try:
        d = os.path.dirname(lock_path)
        if d:
            os.makedirs(d, exist_ok=True)
        fh = open(lock_path, 'a+', encoding='utf-8')
    except Exception:
        fh = None
    if fh is not None:
        try:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            lock_kind = 'flock'
        except Exception:
            try:
                import msvcrt
                fh.seek(0, os.SEEK_END)
                if fh.tell() == 0:
                    fh.write('\0')
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                lock_kind = 'msvcrt'
            except Exception:
                lock_kind = None
    try:
        yield
    finally:
        if fh is not None:
            try:
                if lock_kind == 'flock':
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                elif lock_kind == 'msvcrt':
                    import msvcrt
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            except Exception:
                pass
            try:
                fh.close()
            except Exception:
                pass


def record_backup(backup_path, source_path):
    """写一条备份台账：backup_path（本地缓存里的备份）← source_path（原片）。

    台账失败只记日志，绝不影响写入主流程；人工也可直接按备份文件名里的
    原文件名找到线索，台账补充完整的原路径（同名文件跨目录时唯一确定）。
    """
    try:
        entry = {
            'backup': os.path.abspath(os.fspath(backup_path)),
            'source': os.path.abspath(os.fspath(source_path)),
            'created': time.time(),
        }
        line = json.dumps(entry, ensure_ascii=False)
        with _ledger_lock, _ledger_process_lock():
            with open(ledger_path(), 'a', encoding='utf-8') as fh:
                fh.write(line + '\n')
    except Exception:
        log_exc()


def lookup_backup_source(backup_path):
    """按备份文件查它对应的原片完整路径（查不到返回 None）。

    读取时持有进程内 _ledger_lock：与 compact_backup_ledger 的 os.replace
    互斥，避免 Windows 上读取句柄未关闭导致台账压缩的原子替换失败
    （Windows 的 open() 默认不共享删除，POSIX 无此限制）。
    """
    target = os.path.abspath(os.fspath(backup_path))
    base = os.path.basename(target)
    found = None
    try:
        path = ledger_path()
        with _ledger_lock:
            if not os.path.isfile(path):
                return None
            with open(path, encoding='utf-8') as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(entry, dict):
                        continue
                    b = entry.get('backup', '')
                    s = entry.get('source', '')
                    if not b or not s:
                        continue
                    if b == target or os.path.basename(b) == base:
                        found = s
    except Exception:
        return None
    return found


def _cleanup_stale_ledger_temps(path):
    """清理台账压缩崩溃残留的 ``<台账名>.<随机>.tmp``（只清超过宽限期的）。"""
    try:
        d = os.path.dirname(path) or '.'
        base = os.path.basename(path)
        if not os.path.isdir(d):
            return
        now = time.time()
        for name in os.listdir(d):
            if not (name.startswith(base + '.') and name.endswith('.tmp')):
                continue
            tmp = os.path.join(d, name)
            try:
                st = os.lstat(tmp)
                if stat.S_ISREG(st.st_mode) and now - st.st_mtime >= LEDGER_TEMP_GRACE_SECONDS:
                    os.remove(tmp)
            except OSError:
                continue
    except Exception:
        log_exc()


def compact_backup_ledger(min_bytes=128 * 1024):
    """压缩台账：只保留备份文件仍存在的条目（防日志无限增长）。

    临时文件使用唯一名（mkstemp），写入失败清理现场保持原台账不变；
    进程内锁 + 跨进程文件锁避免多实例同时压缩/追加时互相截断或覆盖新条目。
    """
    try:
        path = ledger_path()
        _cleanup_stale_ledger_temps(path)
        if not os.path.isfile(path) or os.path.getsize(path) < min_bytes:
            return
        with _ledger_lock, _ledger_process_lock(path):
            # 持锁后重新检查大小：等待锁期间其它实例可能已完成压缩
            if not os.path.isfile(path) or os.path.getsize(path) < min_bytes:
                return
            latest = {}
            with open(path, encoding='utf-8') as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except Exception:
                        continue
                    if isinstance(entry, dict) and entry.get('backup'):
                        latest[entry['backup']] = entry
            keep = [e for b, e in latest.items() if os.path.exists(b)]
            fd, tmp = tempfile.mkstemp(
                prefix=os.path.basename(path) + '.', suffix='.tmp',
                dir=os.path.dirname(path) or '.')
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as fh:
                    for e in keep:
                        fh.write(json.dumps(e, ensure_ascii=False) + '\n')
                # Windows 上目标台账若正被其它实例/线程读取（open 默认不共享
                # 删除），os.replace 会短暂抛 PermissionError：重试几次再放弃
                for attempt in range(3):
                    try:
                        os.replace(tmp, path)
                        break
                    except PermissionError:
                        if attempt == 2:
                            raise
                        time.sleep(0.05)
            except Exception:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                raise
    except Exception:
        log_exc()


def truncate_release(path):
    """把删除失败的文件截断为 0 字节，先归还磁盘空间。

    拒绝符号链接/非普通文件：避免截断到链接指向的真实文件（可能是原片）。
    使用 O_NOFOLLOW + fstat 校验，避免 lstat 后路径被替换成符号链接的竞态。

    Returns:
        bool: 确实截断了（或文件已不存在/无需处理）返回 True。
    """
    # 先 lstat 拒绝符号链接，避免对链接本身做无意义检查或跟随
    try:
        lst = os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        return False
    if lst.st_size == 0:
        return True
    fd = None
    try:
        flags = os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open(path, flags)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            return False
        os.ftruncate(fd, 0)
        return True
    except Exception:
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def _clear_immutable(path):
    """清除 macOS/SMB 文件上的 uchg（用户不可变）标记；清不动返回 False。

    实测部分历史 .igt_bak_* 带 uchg（SMB 只读属性映射），导致 unlink/
    rename/truncate 全部 EPERM/EACCES。仅对命中残留规则的自家普通文件
    调用：符号链接一律拒绝（实测 os.chflags 会跟随链接改动指向的原片
    不可变标记），绝不触碰链接目标。
    """
    try:
        if not hasattr(os, 'chflags') or not hasattr(stat, 'UF_IMMUTABLE'):
            return False
        if os.path.islink(path):
            return False
        lst = os.lstat(path)
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
            return False
        flags = getattr(lst, 'st_flags', 0)
        if not (flags & stat.UF_IMMUTABLE):
            return False
        try:
            os.chflags(path, flags & ~stat.UF_IMMUTABLE, follow_symlinks=False)
        except TypeError:
            # 个别平台不支持 follow_symlinks 参数；上面已确认是普通文件
            os.chflags(path, flags & ~stat.UF_IMMUTABLE)
        return True
    except Exception:
        return False


def _safe_stat(path):
    """lstat（不跟随符号链接）：清理判断只看残留文件自身的类型/大小/时间。"""
    try:
        return os.lstat(path)
    except OSError:
        return None


def _is_active_write(path):
    """当前进程是否正在写这个文件（避免误删正在使用的 tmp）。"""
    try:
        from utils import exif_utils
        return exif_utils.is_active_write(path)
    except Exception:
        return False


def _reclaim(path, stats, category):
    """回收单个残留文件：删除失败时截断为 0 并告警。"""
    if is_protected_backup_path(path):
        return False
    st = _safe_stat(path)
    size = st.st_size if st else 0
    try:
        os.remove(path)
        stats['removed'].append((category, path, size))
        stats['freed_bytes'] += size
        return True
    except FileNotFoundError:
        return True
    except Exception as exc:  # noqa: BLE001 - 清理失败只告警
        # 先尝试清除不可变标记后再删除
        if _clear_immutable(path):
            try:
                os.remove(path)
                stats['removed'].append((category, path, size))
                stats['freed_bytes'] += size
                return True
            except Exception:
                pass
        truncated = truncate_release(path)
        stats['failed'].append((category, path, str(exc)))
        if truncated:
            stats['freed_bytes'] += size
        log_warning(
            "残留文件删除失败"
            + ("（已截断释放空间）" if truncated else "（未能释放空间）")
            + f": {path} - {exc}")
        return False


def _remove_if_inactive(base_path, action):
    """在同一把锁内确认 base_path 未被写入后执行清理动作；活跃则跳过。

    返回 (ran, skipped_active)。与 exif_utils._run_exiftool 的活跃标记
    共享锁，消除「检查后另一线程立刻开始写入」的竞态。action 抛出的
    异常记录日志后返回 (False, False)，不伪装成「活跃跳过」。
    """
    try:
        from utils import exif_utils
    except Exception:
        # 拿不到活跃登记模块时不冒险删除，按活跃处理跳过
        log_exc()
        return False, True

    def _guarded():
        action()

    try:
        ran = exif_utils.run_if_inactive(base_path, _guarded)
    except Exception:
        log_exc()
        return False, False
    if not ran:
        return False, True
    return True, False


def is_leftover_name(name):
    """文件名是否属于本程序的临时/备份残留。"""
    return (name.endswith(TMP_SUFFIX)
            or name.startswith(STALE_TMP_PREFIX)
            or name.startswith(BAK_PREFIX)
            or KEEP_BACKUP_MARK in name)


def cleanup_folder(folder, *, backup_grace_seconds=DEFAULT_BACKUP_GRACE_SECONDS,
                   recursive=True, dry_run=False, active_check=None,
                   keep_backup_files=False):
    """扫描并自动清理一个目录下本程序产生的残留临时/备份文件。

    Args:
        folder: 要清理的目录（只认本程序命名的文件，不会碰用户媒体文件）。
        backup_grace_seconds: 非空 .igt_bak_* 的宽限期，超过才自动清理。
        recursive: 是否递归子目录。
        dry_run: True 时只统计不删除。
        active_check: 可选 callable(path)->bool，判断文件是否正在被写入。
        keep_backup_files: True 时跳过所有 .igt_bak_* 备份清理（日期页等把
            备份文件纳入用户恢复列表的入口必须传 True，避免刚列出的备份
            被收尾自动清理物理删除）。

    Returns:
        dict: removed / freed_bytes / failed / protected / kept_recent /
              kept_orphan_tmp / skipped_active 等统计与路径列表。
    """
    stats = {
        'removed': [], 'failed': [], 'protected': [], 'kept_recent': [],
        'kept_orphan_tmp': [], 'skipped_active': [], 'freed_bytes': 0,
    }
    if not folder or not os.path.isdir(folder):
        return stats
    now = time.time()
    is_active = active_check or _is_active_write
    try:
        walker = os.walk(folder)
    except Exception:
        return stats
    for r, dirs, files in walker:
        # 跳过隐藏子目录（.Trashes、._* 系统目录等）：对所有层级统一生效
        # （含根目录；根目录自身是用户显式选择的清理目标，不受影响）
        dirs[:] = [d for d in dirs if not d.startswith('.')]
        if not recursive:
            dirs[:] = []
        for name in files:
            if not is_leftover_name(name):
                continue
            path = os.path.join(r, name)
            st = _safe_stat(path)
            if st is None:
                continue
            age = now - st.st_mtime
            size = st.st_size
            try:
                if name.endswith(TMP_SUFFIX):
                    base_path = path[:-len(TMP_SUFFIX)]
                    if is_active(base_path):
                        stats['skipped_active'].append(path)
                        continue
                    base_name = os.path.basename(base_path)
                    # 新鲜 tmp 不自动清：可能是其它实例/外部工具正在写入
                    if age < FRESH_FILE_GRACE_SECONDS:
                        stats['kept_recent'].append(path)
                        continue
                    # 原文件仍在（tmp 只是中断写入的副本）或原文件本身是程序备份
                    # （旧版在备份文件上跑过 ExifTool），或超过宽限期，都可安全清理
                    safe = (os.path.exists(base_path)
                            or base_name.startswith(BAK_PREFIX)
                            or base_name.startswith(STALE_TMP_PREFIX)
                            or age >= backup_grace_seconds)
                    if safe:
                        if dry_run:
                            stats['removed'].append(('exiftool_tmp', path, size))
                        else:
                            ran, active = _remove_if_inactive(
                                base_path, lambda pth=path: _reclaim(pth, stats, 'exiftool_tmp'))
                            if active:
                                stats['skipped_active'].append(path)
                    else:
                        # 原文件不在且不是备份：可能是原文件已被删除、tmp 是唯一
                        # 新内容副本，保守保留并提示人工确认
                        stats['kept_orphan_tmp'].append(path)
                    continue

                if name.startswith(STALE_TMP_PREFIX):
                    if age >= STALE_TMP_GRACE_SECONDS:
                        if dry_run:
                            stats['removed'].append(('stale_tmp', path, size))
                        else:
                            ran, active = _remove_if_inactive(
                                path, lambda pth=path: _reclaim(pth, stats, 'stale_tmp'))
                            if active:
                                stats['skipped_active'].append(path)
                    continue

                if KEEP_BACKUP_MARK in name:
                    # 写入失败且恢复失败时特意保留的唯一原始副本，绝不自动删
                    stats['protected'].append(path)
                    continue

                if name.startswith(BAK_PREFIX):
                    if keep_backup_files:
                        stats['kept_recent'].append(path)
                        continue
                    if is_protected_backup_path(path):
                        # 等待延迟重试恢复的原始备份，绝不自动删除
                        stats['protected'].append(path)
                        continue
                    # 0 字节也要过新鲜宽限期：可能是另一实例刚 mkstemp 还没写完；
                    # 非空备份超过宽限期才清
                    removable = ((size == 0 and age >= FRESH_FILE_GRACE_SECONDS)
                                 or age >= backup_grace_seconds)
                    if removable:
                        if dry_run:
                            stats['removed'].append(('igt_bak', path, size))
                        else:
                            orig_base = path  # 备份本身无对应写入目标，按自身路径判断活跃
                            ran, active = _remove_if_inactive(
                                orig_base, lambda pth=path: _reclaim(pth, stats, 'igt_bak'))
                            if active:
                                stats['skipped_active'].append(path)
                    else:
                        stats['kept_recent'].append(path)
            except Exception:
                log_exc()
    return stats


def schedule_folder_cleanup(folder, **kwargs):
    """在全局共享读写线程池中清理目录残留，不阻塞调用方；同一目录去重。

    清理会删除/截断文件，必须占用全程序统一的读写线程池配额（最多
    MAX_THREAD_WORKERS 条），不再额外创建脱离上限的独立线程。

    Returns:
        concurrent.futures.Future | None: 提交到全局池的 Future；
            目录无效或同一目录已在清理时返回 None
    """
    try:
        if not folder or not os.path.isdir(folder):
            return None
        if is_io_pool_shutting_down():
            return None
        key = os.path.realpath(folder)
    except Exception:
        return None
    with _running_lock:
        if key in _running_dirs:
            return None
        _running_dirs.add(key)

    def _worker():
        try:
            stats = cleanup_folder(folder, **kwargs)
            removed = len(stats.get('removed', []))
            freed = stats.get('freed_bytes', 0)
            if removed:
                log_warning(
                    f"已自动清理残留临时/备份文件 {removed} 个，释放 {freed / (1024 ** 3):.2f} GB"
                    f"（目录: {folder}）")
            if stats.get('protected'):
                log_warning(
                    f"发现 {len(stats['protected'])} 个恢复失败保留的备份（未自动删除，请人工确认）: "
                    + str(stats['protected'][:3]))
            if stats.get('kept_orphan_tmp'):
                log_warning(
                    f"发现 {len(stats['kept_orphan_tmp'])} 个无对应原文件的临时文件（保守保留）: "
                    + str(stats['kept_orphan_tmp'][:3]))
        except Exception:
            log_exc()
        finally:
            with _running_lock:
                _running_dirs.discard(key)

    try:
        return _track_cleanup_future(io_pool().submit(_worker))
    except IoPoolShutdownError:
        # 程序退出阶段线程池已关闭：静默跳过清理任务，不写 ERROR traceback
        with _running_lock:
            _running_dirs.discard(key)
        return None
    except Exception:
        with _running_lock:
            _running_dirs.discard(key)
        log_exc()
        return None


def _track_cleanup_future(fut):
    """登记清理任务 Future，供关窗等待/状态查询；完成后自动移除。"""
    if fut is None:
        return None
    with _cleanup_futures_lock:
        _cleanup_futures.add(fut)

    def _done(_f):
        with _cleanup_futures_lock:
            _cleanup_futures.discard(_f)

    try:
        fut.add_done_callback(_done)
    except Exception:
        log_exc()
    return fut


def has_pending_cleanup_tasks():
    """是否有尚未完成的目录/备份缓存清理任务（含删除/截断文件）。"""
    with _cleanup_futures_lock:
        pending = list(_cleanup_futures)
    return any(not f.done() for f in pending)


def wait_pending_cleanup_tasks(timeout=None):
    """等待已提交的清理任务完成；全部完成返回 True，超时仍有未完成返回 False。"""
    try:
        from concurrent.futures import wait as _wait
        with _cleanup_futures_lock:
            pending = [f for f in _cleanup_futures if not f.done()]
        if not pending:
            return True
        _wait(pending, timeout=timeout)
        return all(f.done() for f in pending)
    except Exception:
        log_exc()
        return False


def _purge_backup_dir(cache, max_age_seconds):
    """清理单个备份缓存目录中陈旧/空备份，返回 (删除数, 释放字节数)。"""
    stats = {'removed': [], 'failed': [], 'protected': [], 'kept_recent': [],
             'kept_orphan_tmp': [], 'skipped_active': [], 'freed_bytes': 0}
    now = time.time()
    try:
        names = os.listdir(cache)
    except OSError:
        return 0, 0
    for name in names:
        if not name.startswith(BAK_PREFIX):
            continue
        path = os.path.join(cache, name)
        if is_protected_backup_path(path):
            continue
        st = _safe_stat(path)
        if st is None:
            continue
        age = now - st.st_mtime
        # 新鲜文件一律跳过（可能正被本进程或另一实例复制写入）
        if age < FRESH_FILE_GRACE_SECONDS:
            continue
        if st.st_size == 0 or age >= max_age_seconds:
            _reclaim(path, stats, 'cache_bak')
    return len(stats['removed']), stats['freed_bytes']


def purge_backup_cache(max_age_seconds=DEFAULT_BACKUP_GRACE_SECONDS):
    """清理备份缓存目录中的陈旧备份，返回 (删除数, 释放字节数)。

    同时清理当前缓存目录（程序所在目录/backups 或环境变量指定目录）与
    旧版默认位置（程序数据目录/backups）：升级后旧位置可能残留崩溃或
    删除失败留下的备份，不能成为无人回收的孤儿文件。
    """
    dirs = []
    seen = set()
    for d in (backup_cache_dir(), os.path.join(app_data_dir(), 'backups')):
        if not d or not os.path.isdir(d):
            continue
        try:
            key = os.path.realpath(d)
        except OSError:
            key = d
        if key in seen:
            continue
        seen.add(key)
        dirs.append(d)
    removed = 0
    freed = 0
    for cache in dirs:
        r, f = _purge_backup_dir(cache, max_age_seconds)
        removed += r
        freed += f
    return removed, freed


def purge_backup_cache_async(max_age_seconds=DEFAULT_BACKUP_GRACE_SECONDS):
    """启动时在全局共享读写线程池中后台清理陈旧备份缓存。

    Returns:
        concurrent.futures.Future: 提交到全局池的 Future（便于测试等待完成）
    """
    if is_io_pool_shutting_down():
        return None

    def _worker():
        try:
            removed, freed = purge_backup_cache(max_age_seconds)
            compact_backup_ledger()
            if removed:
                log_warning(
                    f"已清理陈旧写前备份 {removed} 个，释放 {freed / (1024 ** 3):.2f} GB")
        except Exception:
            log_exc()
    try:
        return _track_cleanup_future(io_pool().submit(_worker))
    except IoPoolShutdownError:
        return None
