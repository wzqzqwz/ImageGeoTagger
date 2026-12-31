"""程序数据目录与程序所在目录统一解析

程序数据目录默认 ``<程序所在目录>/.imagegeotagger``（与写前备份缓存同样放在
程序所在目录下，用户可直接查看日志/窗口配置/语言偏好/备份台账等运行数据），
程序目录不可写（如安装到 /Applications 只读目录、只读挂载卷）时自动回退
``~/.imagegeotagger``；可用环境变量 ``IMAGE_TAGGER_DATA_DIR`` 覆盖（测试隔离
或多实例并行时使用）。日志、备份台账、窗口/语言/RAW 写入方式偏好等共用同一
目录。

写前备份缓存目录默认放在「程序所在目录/backups」：打包运行
ImageGeoTagger.app 时就是 .app 所在目录，用户能直接看到；该目录不可写时
由 ``cleanup_utils.backup_cache_dir`` 回退到程序数据目录下的 backups。
"""

import os
import platform
import sys
import tempfile

DATA_DIR_ENV = 'IMAGE_TAGGER_DATA_DIR'

# macOS <sys/mount.h>：MNT_LOCAL 标志（statfs f_flags 位）与结构体字段偏移
_DARWIN_MNT_LOCAL = 0x00001000
_DARWIN_STATFS_FLAGS_OFFSET = 64
# Linux 常见网络文件系统类型（/proc/self/mountinfo 的 fstype）
_NETWORK_FSTYPES = {
    'smbfs', 'cifs', 'smb3', 'nfs', 'nfs4', 'afpfs', 'webdav', 'davfs',
    'ftp', 'sshfs', 'fuse.sshfs', '9p', 'ceph', 'glusterfs', 'afs',
}


def _home_data_dir():
    return os.path.join(os.path.expanduser('~'), '.imagegeotagger')


def _dir_writable(d):
    """目录（或其父目录可创建该目录）是否可写：真实写探针。

    不能用 os.access(d, os.W_OK) 判断：Windows 上该调用只检查只读属性、
    不校验 ACL/UAC，对目录几乎恒返回 True（如 Program Files 下的安装目录
    普通用户不可写却判为可写），导致程序数据目录不回退 ~/.imagegeotagger。
    这里实际在目标目录（不存在时在其父目录）创建并删除一个探针文件，
    不留下任何文件，也不提前创建目标目录本身。
    """
    try:
        if os.path.isdir(d):
            probe_dir = d
        else:
            if os.path.exists(d):
                # 同名普通文件/损坏的符号链接：无法作为目录使用
                return False
            probe_dir = os.path.dirname(d)
            if not probe_dir or not os.path.isdir(probe_dir):
                return False
        fd, probe = tempfile.mkstemp(prefix='.igt_probe_', dir=probe_dir)
        os.close(fd)
        os.remove(probe)
        return True
    except OSError:
        return False


def _default_data_dir():
    """默认数据目录：优先程序所在目录/.imagegeotagger，程序目录不可写时
    回退 ~/.imagegeotagger（保持只读安装场景下日志/偏好仍可用）。"""
    fallback = _home_data_dir()
    try:
        prog = program_dir()
    except Exception:
        return fallback
    if not prog:
        return fallback
    candidate = os.path.join(prog, '.imagegeotagger')
    try:
        if _dir_writable(candidate):
            return candidate
    except Exception:
        return fallback
    return fallback


def app_data_dir(create=False):
    """返回程序数据目录；create=True 时尽量创建（创建失败不抛出）。"""
    d = os.environ.get(DATA_DIR_ENV) or _default_data_dir()
    if create:
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            pass
    return d


def program_dir():
    """返回程序所在目录（写前备份缓存等放在这里，便于用户直接查看）。

    - 打包成 macOS ``Foo.app``：返回 ``Foo.app`` 所在的父目录（不是包内的
      ``Contents/MacOS`` 或 ``Contents/Frameworks``：写入包内会破坏代码签名，
      只读挂载/隔离运行时也写不进去）；
    - 独立可执行文件（Windows exe 等）：返回可执行文件所在目录；
    - 源码运行：返回项目根目录。
    """
    if getattr(sys, 'frozen', False):
        exe = os.path.abspath(sys.executable)
        exe_dir = os.path.dirname(exe)
        # .../Foo.app/Contents/MacOS/Foo → Foo.app 的父目录
        if os.path.basename(exe_dir) == 'MacOS':
            contents = os.path.dirname(exe_dir)
            bundle = os.path.dirname(contents)
            if (os.path.basename(contents) == 'Contents'
                    and bundle.lower().endswith('.app')):
                return os.path.dirname(bundle)
        return exe_dir
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _darwin_statfs_flags(path):
    """返回 macOS statfs(path) 的 f_flags；调用失败返回 None。

    statfs 结构体字节偏移（64 位 macOS <sys/mount.h>）：
      f_flags 在偏移 64（uint32）。只读 f_flags 用于判断 MNT_LOCAL。
    """
    try:
        import ctypes
        import ctypes.util
        libc = ctypes.CDLL(
            ctypes.util.find_library('c') or '/usr/lib/libSystem.B.dylib',
            use_errno=True)
        buf = ctypes.create_string_buffer(4096)
        if libc.statfs(os.fsencode(path), buf) != 0:
            return None
        return ctypes.c_uint32.from_buffer(
            buf, _DARWIN_STATFS_FLAGS_OFFSET).value
    except Exception:
        return None


def _windows_is_network_path(path):
    """UNC 路径（\\\\server\\share）或映射的网络驱动器（GetDriveType=DRIVE_REMOTE）。"""
    if path.startswith('\\\\') or path.startswith('//'):
        return True
    try:
        import ctypes
        drive = os.path.splitdrive(path)[0]
        if not drive:
            return False
        DRIVE_REMOTE = 4
        return ctypes.windll.kernel32.GetDriveTypeW(drive + '\\') == DRIVE_REMOTE
    except Exception:
        return False


def _linux_is_network_path(path):
    """按 /proc/self/mountinfo 找最长前缀挂载点，判断是否网络文件系统。"""
    try:
        real = os.path.realpath(path)
        best_len = -1
        best_type = ''
        with open('/proc/self/mountinfo', encoding='utf-8', errors='replace') as fh:
            for line in fh:
                left, sep, right = line.partition(' - ')
                if not sep:
                    continue
                lf = left.split()
                if len(lf) < 5:
                    continue
                mnt = lf[4].replace('\\040', ' ').replace('\\011', '\t')
                rf = right.split()
                fstype = rf[0] if rf else ''
                if mnt == '/' or real == mnt or real.startswith(mnt.rstrip('/') + '/'):
                    if len(mnt) > best_len:
                        best_len = len(mnt)
                        best_type = fstype
        return best_type in _NETWORK_FSTYPES
    except Exception:
        return False


def is_network_path(file_path):
    """路径是否位于网络盘（SMB/NFS/AFP/映射网络驱动器或 UNC 路径）。

    仅用于「网络盘限流」判断：识别不了或调用失败时保守返回 False，
    按本地盘处理（不限流），避免误把本地写入串行化。
    """
    try:
        path = os.path.abspath(os.fspath(file_path))
    except Exception:
        return False
    system = platform.system()
    if system == 'Darwin':
        flags = _darwin_statfs_flags(path)
        if flags is None:
            return False
        return (flags & _DARWIN_MNT_LOCAL) == 0
    if system == 'Windows':
        return _windows_is_network_path(path)
    return _linux_is_network_path(path)
