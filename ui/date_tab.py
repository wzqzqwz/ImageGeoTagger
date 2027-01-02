"""日期处理标签页"""

import tkinter as tk
from tkinter import ttk
from ui import custom_msgbox as messagebox
import os
import platform
import re
import threading
import time
import functools
from datetime import datetime
from pathlib import Path
from concurrent.futures import as_completed

from services.date_processor import (
    MediaDateRenamer, update_file_shooting_date
)
from utils.media_utils import (
    parse_datetime_from_filename, get_existing_datetime,
    get_file_creation_datetime
)
from utils.exif_utils import (
    extract_media_datetime_exiftool, jpeg_has_xmp,
    retry_pending_restores, has_pending_restore, format_write_error,
)
from config import (
    ALL_MEDIA_EXTENSIONS, PIE_SUPPORTED_EXTENSIONS, SCAN_RESULT_EXTENSION,
)
from utils.io_pool import io_pool, IoPoolShutdownError
from ui.dialogs import (
    EditShootingDateDialog, CompletionDialog, format_delete_failure_lines
)
from ui.slideshow import SlideshowWindow
from utils.platform_utils import (
    open_file_with_system, show_file_in_explorer, parse_dropped_paths
)
from utils.recycle_bin import send_to_recycle_bin, delete_files_permanently
from ui.tk_safe import safe_after, register_drop_target
from utils.i18n import _, get_language
from utils.logging_utils import log_exc, log_warning
from utils.cleanup_utils import schedule_folder_cleanup, is_protected_backup_path
from services.export_service import csv_safe
from services.scan_result_service import (
    export_date_scan_result, load_date_scan_result,
    detect_scan_result_kind, SCAN_KIND_GEO,
    relocate_scan_result_paths, format_relocation_notice,
    infer_date_scan_options,
)
from models.media_file import FileStatus, status_text, status_sort_key
try:
    from tkinterdnd2 import DND_FILES
except ImportError:
    DND_FILES = None


def _punct(zh_form, other_form):
    """按界面语言选择拼接标点：中文用全角，其它语言用半角"""
    return zh_form if get_language() == "zh" else other_form


# 已知不支持硬链接（os.link 返回 ENOTSUP/EPERM/EXDEV 等）的目标目录：
# 记住失败结果，后续同目录改名直接走「预检 + rename」，不再每次白跑
# 一次必然失败的 os.link（SMB 网络盘上单次往返可达数百毫秒）
_LINK_UNSUPPORTED_DIRS = set()


def _is_same_file(path_a, path_b):
    """两个路径是否指向同一文件（大小写不敏感文件系统上仅大小写不同即为同一文件）。"""
    try:
        return os.path.samefile(path_a, path_b)
    except OSError:
        return False


def _is_case_only_rename(src, dst):
    """src → dst 是否「同目录且仅大小写不同」的改名。

    大小写不敏感文件系统（Windows / macOS 默认 APFS/HFS+）上这类改名的目标
    就是源文件本身，不应按「目标已存在」拒绝；文件系统区分大小写时还需配合
    _is_same_file 判断，避免误覆盖仅大小写不同的另一个文件。
    """
    try:
        src_abs = os.path.abspath(src)
        dst_abs = os.path.abspath(dst)
        return (os.path.normcase(os.path.dirname(src_abs))
                == os.path.normcase(os.path.dirname(dst_abs))
                and os.path.basename(src_abs) != os.path.basename(dst_abs)
                and os.path.basename(src_abs).lower()
                == os.path.basename(dst_abs).lower())
    except Exception:
        return False


def _no_clobber_rename(src, dst):
    """原子重命名且不覆盖已存在目标（跨平台）

    Windows 的 os.rename 目标存在时抛 FileExistsError；
    macOS/Linux 的 os.rename 会静默覆盖目标，因此优先用
    os.link（目标已存在时抛 FileExistsError，POSIX 原子）+ os.unlink。
    文件系统不支持硬链接（FAT32/exFAT/网络挂载/EPERM 等）时，
    回退为"预检目标不存在 + os.rename"（存在极窄 TOCTOU 窗口，
    与 Windows 主路径语义一致，可接受）。
    跨分区时 os.link 抛 OSError(EXDEV)，按文件系统不支持硬链接同样回退。

    仅大小写不同的改名（大小写不敏感文件系统上目标即源文件本身）：
    直接 os.rename 完成改名，不视为「目标已存在」。

    源文件不存在时抛 FileNotFoundError（不再静默返回成功）；
    目标已存在时抛 FileExistsError。
    """
    if os.name == 'nt':
        os.rename(src, dst)
        return
    dst_dir = os.path.dirname(dst)
    if dst_dir not in _LINK_UNSUPPORTED_DIRS:
        try:
            os.link(src, dst)
        except FileExistsError:
            # 大小写不敏感文件系统（macOS 默认 APFS/HFS+）上仅改大小写时，
            # 目标与源是同一文件，os.link 也会报 FileExistsError：改为直接
            # os.rename 完成改名（不覆盖其它文件）。此处不做 exists 预检：
            # 批量重命名路径要求不逐文件调用 os.path.exists。
            if _is_case_only_rename(src, dst) and _is_same_file(src, dst):
                os.rename(src, dst)
                return
            raise
        except OSError as e:
            if isinstance(e, FileNotFoundError):
                # 源文件/目标目录不存在：与 os.rename 失败语义一致
                raise
            # 跨分区/文件系统不支持硬链接等：os.unlink 从未执行，源仍在，
            # 回退为预检 + rename；记住该目录不再尝试 os.link
            _LINK_UNSUPPORTED_DIRS.add(dst_dir)
        else:
            # 硬链接已建立；源删除失败时若不清理目标，
            # 源与目标会同时存在（磁盘双份文件），且调用方
            # 会误以为"目标已存在"继续换编号名重试
            try:
                os.unlink(src)
            except OSError:
                try:
                    os.remove(dst)
                except OSError:
                    pass
                raise
            return
    # 用 lexists 而非 exists：目标若是悬空符号链接，exists 返回 False 会被
    # os.rename 静默覆盖（丢失该链接）；lexists 与硬链接分支语义一致，
    # 已存在的任何目录项（含悬空链接）都按「目标已存在」拒绝
    if os.path.lexists(dst):
        raise FileExistsError(f"Destination exists: {dst}")
    os.rename(src, dst)


def _move_raw_sidecar_after_rename(src, dst):
    """本体重命名成功后联动移动程序管理的 ``<src>.xmp`` sidecar 到 ``<dst>.xmp``。

    返回 None 表示成功或无需移动；返回字符串表示 sidecar 未成功跟随（非致命，
    本体已完成改名），异常完整路径写入日志，返回文案为不含路径的可读原因。
    绝不覆盖目标位置已存在的 sidecar。
    """
    src_xmp = f"{src}.xmp"
    dst_xmp = f"{dst}.xmp"
    try:
        if not os.path.isfile(src_xmp):
            return None
        _no_clobber_rename(src_xmp, dst_xmp)
        return None
    except Exception as e:
        log_warning(
            f"sidecar 随本体重命名移动失败: {src_xmp} -> {dst_xmp} - "
            f"{type(e).__name__}: {e}")
        return format_write_error(e, src_xmp)


def _validate_new_filename(name, system=None):
    """按当前平台规则校验新文件名：合法返回 ''，否则返回提示文案

    单文件手动重命名与批量按日期重命名共用同一套规则：
      - 任意平台：不能包含路径分隔符（Windows 同时含 '/' 与 '\\'）
      - Windows：不能含 <>:"|?* 等非法字符，不能以空格/点结尾，不能使用
        CON/PRN/AUX/NUL/COM1-9/LPT1-9 保留设备名（含带扩展名形式如 CON.jpg）
      - macOS：不能包含 ':'
      - Linux/其它：仅不能包含 '/'
    """
    if not name:
        return _("文件名包含非法字符")
    if system is None:
        system = platform.system()
    # 分隔符按目标平台语义判断，而不是宿主 os.path.basename：Windows 宿主上
    # ntpath.basename('a:b.jpg') 会把 ':' 当盘符分隔符剥掉，导致按 Linux 规则
    # 校验时误报路径分隔符；POSIX 宿主上 'a\b.jpg' 在 Windows 规则下也按
    # 分隔符处理，两种宿主结论一致。
    if system == 'Windows':
        if '/' in name or '\\' in name:
            return _("文件名不能包含路径分隔符")
    elif '/' in name:
        return _("文件名不能包含路径分隔符")
    if system == 'Windows':
        # Windows 同时禁止 ASCII 控制字符 \x00-\x1f 与 <>:"/\|?*
        if not re.match(r'^[^<>:"/\\|?*\x00-\x1f]+$', name):
            return _("文件名包含非法字符")
        # Windows 同时保留 COM¹²³ / LPT¹²³（上标 ¹²³）与 CONIN$/CONOUT$ 设备名，一并拦截
        if name.endswith((' ', '.')) or re.match(
                r'^(CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]|CONIN\$|CONOUT\$)(\..*)?$',
                name, re.IGNORECASE):
            return _("文件名包含非法字符")
    elif system == 'Darwin':
        if ':' in name or '/' in name:
            return _("文件名包含非法字符")
    else:
        if '/' in name:
            return _("文件名包含非法字符")
    return ''


# 内部 Treeview 列标识符（作为列 ID 使用，用户可见表头经 _() 翻译）
# 「类型」列展示文件后缀名（_file_type_text 计算），「文件大小」展示人类可读
# 大小（_file_size_text 计算），均追加在末尾避免改动既有列序
_DATE_COL_IDS = ('序号', '文件名', '文件拍摄日期', '文件名日期', '新文件名',
                 '状态', '类型', '文件大小')

# 树行 values 末尾隐藏存放文件完整路径：values 长度 = 可见列数 + 1。
# 读取路径统一经 _row_path()，不再在业务代码里硬编码 6/7。
_ROW_PATH_INDEX = len(_DATE_COL_IDS)
_ROW_VALUE_COUNT = _ROW_PATH_INDEX + 1


def _file_type_text(filename):
    """预览「类型」列文本：文件后缀名（含点、保留原大小写），无后缀用占位文案。"""
    ext = os.path.splitext(str(filename or ''))[1]
    return ext if ext else _('无扩展名')


def _safe_file_size(path):
    """读取文件字节数；读取失败返回 None（不抛异常）。"""
    try:
        return os.path.getsize(path)
    except OSError:
        return None


def _file_size_text(size):
    """预览「文件大小」列文本：人类可读单位（B/KB/MB/GB/TB）。

    None / 非法值 / 负数显示语言无关占位符「—」。单位不做本地化。
    """
    if isinstance(size, bool) or not isinstance(size, (int, float)):
        return '—'
    try:
        size = int(size)
    except (TypeError, ValueError, OverflowError):
        return '—'
    if size < 0:
        return '—'
    if size < 1024:
        return f"{size} B"
    if size < 1024 ** 2:
        return f"{size / 1024:.1f} KB"
    if size < 1024 ** 3:
        return f"{size / 1024 ** 2:.2f} MB"
    if size < 1024 ** 4:
        return f"{size / 1024 ** 3:.2f} GB"
    return f"{size / 1024 ** 4:.2f} TB"


def _file_size_sort_key(size):
    """「文件大小」列排序键：数值排序，缺失/非法值按 -1 处理。"""
    if isinstance(size, bool) or not isinstance(size, (int, float)):
        return -1
    return size if size >= 0 else -1


def _row_path(values):
    """从树行 values 取隐藏的文件路径；行值不完整（缺路径项）返回 None。"""
    if values and len(values) > _ROW_PATH_INDEX:
        return values[_ROW_PATH_INDEX]
    return None


def _classify_change_date(existing, has_parsed_date, skip_existing):
    """判定「更改拍摄日期」模式下文件的初始/初筛状态

    skip_existing=True 时已有拍摄日期的文件无需处理（NO_DATE_NEEDED）；
    取消勾选后这些文件也应纳入处理队列（有待写入日期则 PENDING，否则
    无法完成更改）：旧实现无视 skip_existing，导致取消勾选后已有日期
    的文件仍被排除在处理之外。
    """
    if existing is not None and existing != datetime.min:
        if skip_existing:
            return FileStatus.NO_DATE_NEEDED
        return (FileStatus.PENDING_DATE_CHANGE if has_parsed_date
                else FileStatus.PARSE_FAILED)
    return (FileStatus.PENDING_DATE_CHANGE if has_parsed_date
            else FileStatus.PARSE_FAILED)


@functools.lru_cache(maxsize=4096)
def _parse_original_date_dt(original_date):
    """解析 original_date 字符串为 datetime（失败/空返回 None）

    以字符串为键做有界缓存，替代原先写回 fi 字典的 '_original_dt_cache'：
    日期字符串变化后自然失效，同时不向共享字典写入任何键。
    """
    if not original_date:
        return None
    try:
        return datetime.strptime(original_date, '%Y-%m-%d %H:%M:%S')
    except (ValueError, TypeError):
        return None


def _new_date_sort_text(fi):
    """「文件名日期」列排序键：与预览显示文本一致（小写比较）"""
    if fi.get('scan_error'):
        return '—'
    val = fi.get('new_date')
    return (val if val else _('无法解析')).lower()


def _snapshot_date_rows(rows):
    """导出用值快照：每条记录复制为独立字典

    调用方在全局锁下调用；导出线程只读副本，后台处理线程回填/替换原字典
    不会让导出结果出现半更新的中间态。
    """
    return [dict(fi) for fi in rows]


def _dir_entries_key(dir_path):
    """名称存在性缓存中「目录 -> 文件名集合」条目的键（与完整路径键区分）"""
    return ('__dir_entries__', dir_path)


def _make_dir_entries(names):
    """把目录文件名列表整理为 (精确名集合, 小写名集合)。

    额外保留小写集合供大小写不敏感卷（Windows、默认 macOS、SMB 等）判重使用；
    大小写敏感卷（如 Linux ext4/btrfs、大小写敏感 APFS）由
    ``_dir_entries_case_insensitive`` 判定后只查精确集合，避免与 ``os.path.exists`` 分歧。
    """
    exact = set(names)
    return exact, {name.lower() for name in exact}


class _ImportedDirEntries(dict):
    """导入时传给主线程的目录索引容器，附带 provisional 目录集合。

    保持 _apply_import_results 五参数签名兼容既有调用/测试桩；provisional
    集合随同一对象原子传递，不通过 worker 直接写 self 属性。
    """
    __slots__ = ('provisional_dirs',)

    def __init__(self, *args, provisional_dirs=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.provisional_dirs = set(provisional_dirs)


def _dir_entries_case_insensitive(dir_path, sample_names, cache):
    """返回按小写集合判重是否与 ``os.path.exists`` 一致（纯平台规则，零磁盘调用）。

    - Windows / 默认 macOS：文件名查找大小写不敏感，返回 True 启用小写集合判重；
    - Linux 等 POSIX：本地 ext4/btrfs/xfs 等卷大小写敏感，返回 False 只用精确集合，
      与 worker 实时 ``os.path.exists`` 一致（Linux 挂载的大小写不敏感 SMB 盘等少数
      场景由写入阶段 worker 实时 ``os.path.exists`` 与无覆盖重命名兜底，不为预览
      增加任何 ``stat``/``exists`` 探测，保持预览纯内存查表性能）。
    """
    return bool(os.name == 'nt' or platform.system() in ('Windows', 'Darwin'))


class DateTab:
    """日期处理标签页"""

    def __init__(self, notebook, app):
        self.app = app
        self.frame = ttk.Frame(notebook, padding="10")

        self.date_renamer = MediaDateRenamer(dry_run=True)
        self.selected_directory = tk.StringVar()
        self.operation_mode = tk.StringVar(value="change_date")
        # 上次真正生效的模式：_on_mode_change 被扫描/处理守卫拦截时
        # 变量已被 tkinter 改写，需还原到该值（见 _on_mode_change 说明）
        self._applied_mode = "change_date"
        self._exporting = False
        self.dry_run = tk.BooleanVar(value=True)
        self.recursive = tk.BooleanVar(value=True)
        self.skip_existing = tk.BooleanVar(value=True)
        self.rename_prefix = tk.StringVar(value="")
        self.rename_suffix = tk.StringVar(value="")
        self.rename_prefix.trace_add('write', self._on_rename_params_change_delayed)
        self.rename_suffix.trace_add('write', self._on_rename_params_change_delayed)
        self.skip_files_with_date = tk.BooleanVar(value=True)
        self.files_to_process = []
        # 导入 .igtscan 时由记录文件名在内存中构造的目录索引不是真实目录
        # listdir 结果（不含 .xmp/非媒体/子目录，可能落后于导出后的磁盘变化）：
        # 这些目录登记在此集合中，批量重命名侧车预判不得据此认为「无 .xmp」
        self._provisional_dir_entries = set()
        # 预览/刷新重命名目标名时的存在性缓存（每次预览重建，worker 处理期间为 None）
        self._name_exists_cache = None

        self.date_sort_column = None
        self.date_sort_reverse = False
        self._stop_event = threading.Event()
        self._main_task_running = False

        self.create_interface()

    def rebuild_ui(self):
        # 语言切换等场景只刷新界面文案：保留已有预览列表/日志/状态，
        # 不能重置为「就绪」或重新判定已处理文件的 status
        if not self.files_to_process:
            self.status_var.set(_("就绪"))
        if getattr(self, '_main_task_running', False):
            self.process_btn.config(text=_("停止"), command=self.stop_processing)
        else:
            self.process_btn.config(text=self._original_process_btn_text(),
                                    command=self.start_processing)
        self.scan_btn.config(text=_("扫描文件"))
        self._lbl_folder.config(text=_("文件夹路径:"))
        self._btn_browse.config(text=_("浏览..."))
        self._lbl_mode.config(text=_("模式:"))
        self._rb_change_date.config(text=_("更改拍摄日期"))
        self._rb_rename.config(text=_("重命名文件"))
        self._lbl_prefix.config(text=_("前缀:"))
        self._lbl_date_label.config(text=_("+拍摄日期+"))
        self._lbl_suffix.config(text=_("后缀:"))
        self._chk_skip_date.config(text=_("文件名有日期跳过"))
        self.dry_run_check.config(text=_("试运行模式"))
        self._chk_skip_existing.config(text=_("跳过已有拍摄日期的文件"))
        self._btn_clear.config(text=_("清空列表"))
        self._btn_export.config(text=_("导出结果"))
        self._preview_frame.config(text=_("文件预览"))
        self._log_frame.config(text=_("处理日志"))
        for cid in _DATE_COL_IDS:
            self.date_tree.heading(cid, text=_(cid))
        self._apply_mode_ui()
        if getattr(self, '_main_task_running', False):
            self._set_ui_processing_state(True)
        self._refresh_usage_if_unchanged()

    def _refresh_usage_if_unchanged(self):
        """语言切换等重建界面时：仅当日志区仍是旧的使用说明才重写文案，
        保留已有的处理日志，避免切换语言把处理结果日志清空。"""
        try:
            current = self.log_text.get("1.0", "end-1c")
        except Exception:
            return
        prev = getattr(self, '_usage_text', None)
        if current == '' or (prev is not None and current == prev):
            self._show_usage_instructions(refresh_mode=False)

    def create_interface(self):
        self.frame.columnconfigure(0, weight=1)
        self.frame.rowconfigure(3, weight=1)

        folder_frame = ttk.LabelFrame(
            self.frame, text="", padding="2")
        folder_frame.grid(row=0, column=0, columnspan=3,
                          sticky=(tk.W, tk.E), pady=(1, 2))
        folder_frame.columnconfigure(1, weight=1)

        self._lbl_folder = ttk.Label(folder_frame, text=_("文件夹路径:"))
        self._lbl_folder.grid(
            row=0, column=0, sticky=tk.W, padx=(0, 10))
        entry_frame = ttk.Frame(folder_frame)
        entry_frame.grid(row=0, column=1, sticky=(tk.W, tk.E), padx=(0, 10))
        entry_frame.columnconfigure(0, weight=1)
        self.folder_entry = tk.Entry(entry_frame, textvariable=self.selected_directory,
                  width=40, font=('', 10))
        self.folder_entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        register_drop_target(entry_frame, DND_FILES, self._on_folder_drop)
        register_drop_target(self.folder_entry, DND_FILES,
                             self._on_folder_drop)
        self._btn_browse = ttk.Button(entry_frame, text=_("浏览..."),
                   command=self.browse_folder)
        self._btn_browse.pack(side=tk.RIGHT, padx=(5, 0))

        options_frame = ttk.Frame(self.frame)
        options_frame.grid(row=1, column=0, columnspan=3,
                           sticky=(tk.W, tk.E), pady=(0, 2))

        mode_frame = ttk.Frame(options_frame)
        mode_frame.grid(row=0, column=0, columnspan=2,
                        sticky=(tk.W, tk.E), pady=(0, 5))
        self._lbl_mode = ttk.Label(mode_frame, text=_("模式:"))
        self._lbl_mode.pack(side=tk.LEFT, padx=(0, 5))
        self._rb_change_date = ttk.Radiobutton(mode_frame, text=_("更改拍摄日期"),
                        variable=self.operation_mode, value="change_date",
                        command=self._on_mode_change)
        self._rb_change_date.pack(side=tk.LEFT, padx=(0, 10))
        self._rb_rename = ttk.Radiobutton(mode_frame, text=_("重命名文件"),
                        variable=self.operation_mode, value="rename_file",
                        command=self._on_mode_change)
        self._rb_rename.pack(side=tk.LEFT)

        self.rename_frame = ttk.Frame(mode_frame)
        self.rename_frame.pack(side=tk.LEFT, padx=(20, 0))
        self._lbl_prefix = ttk.Label(self.rename_frame, text=_("前缀:"))
        self._lbl_prefix.pack(side=tk.LEFT)
        self._prefix_entry = ttk.Entry(self.rename_frame, textvariable=self.rename_prefix,
                  width=8)
        self._prefix_entry.pack(side=tk.LEFT, padx=(0, 5))
        self._lbl_date_label = ttk.Label(self.rename_frame, text=_("+拍摄日期+"),
                               relief='solid', borderwidth=1)
        self._lbl_date_label.pack(side=tk.LEFT, padx=(0, 5))
        self._lbl_suffix = ttk.Label(self.rename_frame, text=_("后缀:"))
        self._lbl_suffix.pack(side=tk.LEFT)
        self._suffix_entry = ttk.Entry(self.rename_frame, textvariable=self.rename_suffix,
                  width=8)
        self._suffix_entry.pack(side=tk.LEFT, padx=(0, 5))
        self._chk_skip_date = ttk.Checkbutton(self.rename_frame, text=_("文件名有日期跳过"),
                        variable=self.skip_files_with_date,
                        command=self._on_skip_option_change)
        self._chk_skip_date.pack(side=tk.LEFT, padx=(10, 0))

        opts2_frame = ttk.Frame(options_frame)
        opts2_frame.grid(row=1, column=0, columnspan=2,
                         sticky=(tk.W, tk.E), pady=(0, 5))
        self.dry_run_check = ttk.Checkbutton(opts2_frame, text=_("试运行模式"),
                                              variable=self.dry_run)
        self.dry_run_check.pack(side=tk.LEFT, padx=(0, 10))
        self._chk_skip_existing = ttk.Checkbutton(
            opts2_frame, text=_("跳过已有拍摄日期的文件"),
            variable=self.skip_existing,
            command=self._on_skip_option_change)
        self._chk_skip_existing.pack(side=tk.LEFT)

        btn_frame = ttk.Frame(self.frame)
        btn_frame.grid(row=2, column=0, columnspan=3, pady=(0, 2))

        self.scan_btn = ttk.Button(btn_frame, text=_("扫描文件"),
                                   command=self.scan_files)
        self.scan_btn.pack(side=tk.LEFT, padx=(0, 10))

        self.process_btn = ttk.Button(btn_frame, text=_("开始更改日期"),
                                      command=self.start_processing)
        self.process_btn.pack(side=tk.LEFT, padx=(0, 10))

        self._btn_clear = ttk.Button(btn_frame, text=_("清空列表"),
                   command=self.clear_list)
        self._btn_clear.pack(side=tk.LEFT, padx=(0, 10))
        self._btn_export = ttk.Button(btn_frame, text=_("导出结果"),
                   command=self.export_results)
        self._btn_export.pack(side=tk.LEFT)

        paned = ttk.PanedWindow(self.frame, orient=tk.VERTICAL)
        paned.grid(row=3, column=0, columnspan=3, rowspan=2,
                   sticky=(tk.W, tk.E, tk.N, tk.S), pady=(0, 1))

        self._preview_frame = ttk.LabelFrame(paned, text=_("文件预览"), padding="2")
        self._preview_frame.columnconfigure(0, weight=1)
        self._preview_frame.rowconfigure(0, weight=1)

        columns = _DATE_COL_IDS
        self.date_tree = ttk.Treeview(self._preview_frame, columns=columns,
                                       show='headings', height=8,
                                       selectmode='extended')
        # 预览树 path→iid 索引：按顺序播放切换时 O(1) 定位行，避免每次
        # 对整棵 Treeview 逐行读取 values 做全表扫描（大列表时明显卡顿）
        self._date_row_index = {}

        for cid in _DATE_COL_IDS:
            self.date_tree.heading(cid, text=_(cid),
                                   command=lambda c=cid: self._sort_tree(c))

        self.date_tree.column('序号', width=45, stretch=False, anchor=tk.CENTER)
        self.date_tree.column('文件名', width=130, stretch=True)
        self.date_tree.column('文件拍摄日期', width=140, stretch=False, anchor=tk.CENTER)
        self.date_tree.column('文件名日期', width=130, stretch=False, anchor=tk.CENTER)
        self.date_tree.column('新文件名', width=130, stretch=True)
        self.date_tree.column('状态', width=70, stretch=False, anchor=tk.CENTER)
        self.date_tree.column('类型', width=64, stretch=False, anchor=tk.CENTER)
        self.date_tree.column('文件大小', width=88, stretch=False, anchor=tk.E)

        scrollbar = ttk.Scrollbar(self._preview_frame, orient=tk.VERTICAL,
                                  command=self.date_tree.yview)
        self.date_tree.configure(yscrollcommand=scrollbar.set)
        self.date_tree.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))
        scrollbar.grid(row=0, column=1, sticky=(tk.N, tk.S))

        self._bind_tree_events()

        self._log_frame = ttk.LabelFrame(paned, text=_("处理日志"), padding="2")
        self._log_frame.columnconfigure(0, weight=1)
        self._log_frame.rowconfigure(0, weight=1)

        self.log_text = tk.Text(self._log_frame, wrap=tk.WORD, height=6)
        log_scrollbar = ttk.Scrollbar(self._log_frame, orient=tk.VERTICAL,
                                       command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_scrollbar.set)
        self.log_text.grid(row=0, column=0, sticky=(tk.W, tk.E, tk.N, tk.S))
        log_scrollbar.grid(row=0, column=1, sticky=(tk.N, tk.S))
        self._show_usage_instructions()

        paned.add(self._preview_frame, weight=2)
        paned.add(self._log_frame, weight=1)

        status_frame = ttk.Frame(self.frame)
        status_frame.grid(row=5, column=0, columnspan=3,
                          sticky=(tk.W, tk.E), pady=(0, 1))
        self.status_var = tk.StringVar(value=_("就绪"))
        ttk.Label(status_frame, textvariable=self.status_var).pack(side=tk.LEFT)
        self.progress_var = tk.DoubleVar()
        self.progress = ttk.Progressbar(status_frame, orient=tk.HORIZONTAL,
                                         length=200, mode='determinate',
                                         variable=self.progress_var)
        self.progress.pack(side=tk.RIGHT)

    def _show_usage_instructions(self, refresh_mode=True):
        self.log_text.config(state='normal')
        self.log_text.delete(1.0, tk.END)
        self.log_text.insert(tk.END, _("请先选择文件夹并扫描文件...") + "\n\n")
        self.log_text.insert(tk.END, _("=== 日期处理功能使用说明 ===") + "\n")
        self.log_text.insert(tk.END, _("1. 更改拍摄日期模式：") + "\n")
        self.log_text.insert(tk.END, _("   • 根据文件名中的日期信息重写文件的拍摄日期") + "\n")
        self.log_text.insert(tk.END, _("   • 支持格式：") + "\n")
        self.log_text.insert(tk.END, _("     - YYYY-MM-DD_HH-MM-SS 或 YYYY-MM-DD HH-MM-SS") + "\n")
        self.log_text.insert(tk.END, _("     - YYYYMMDD_HHMMSS 或 YYYYMMDD HHMMSS") + "\n")
        self.log_text.insert(tk.END, _("     - HH-MM-SS_YYYY-MM-DD 或 HH-MM-SS YYYY-MM-DD") + "\n")
        self.log_text.insert(tk.END, _("     - HHMMSS_YYYYMMDD 或 HHMMSS YYYYMMDD") + "\n")
        self.log_text.insert(tk.END, _("     - YYYY-MM-DD 或 YYYYMMDD（仅日期）") + "\n")
        self.log_text.insert(tk.END, _("     - YYYY-MM-DD HH-MM-SS") + "\n")
        self.log_text.insert(tk.END, _("     - YYYYMMDD_HHMMSS、Screenshot_YYYYMMDD_HHMMSS") + "\n")
        self.log_text.insert(tk.END, _("     - YYYYMMDDHHMMSS") + "\n")
        self.log_text.insert(tk.END, _("     - 可有非数字前后缀") + "\n")
        self.log_text.insert(tk.END, _("   • 已手动编辑过拍摄日期的文件会被跳过（显示'已手动编辑'状态）") + "\n\n")
        self.log_text.insert(tk.END, _("2. 重命名文件模式：") + "\n")
        self.log_text.insert(tk.END, _("   • 根据文件现有的拍摄日期重命名文件") + "\n")
        self.log_text.insert(tk.END, _("   • 格式默认：YYYY-MM-DD_HH-MM-SS.扩展名") + "\n")
        self.log_text.insert(tk.END, _("   • 已手动重命名过的文件会被跳过（显示'已手动重命名'状态）") + "\n\n")
        self.log_text.insert(tk.END, _("3. 手动操作功能：") + "\n")
        self.log_text.insert(tk.END, _("   • 右键点击文件可进行：重命名文件、编辑拍摄日期、从序列中删除") + "\n")
        self.log_text.insert(tk.END, _("   • 手动操作后的文件会被标记，不再自动处理") + "\n")
        self.log_text.insert(tk.END, _("   • 所有操作都会在处理日志中记录") + "\n\n")
        self.log_text.insert(tk.END, _("4. 选项说明：") + "\n")
        self.log_text.insert(tk.END, _("   • 文件名有日期跳过：重命名时跳过文件名已包含日期的文件") + "\n")
        self.log_text.insert(tk.END, _("   • 试运行模式：只预览操作结果，不实际修改文件") + "\n\n")
        self.log_text.insert(tk.END, _("5. 支持的文件格式：") + "\n")
        self.log_text.insert(tk.END, _("   • 图像：JPG、JPEG、PNG、TIFF、RAW（NEF、CR2、ARW等）") + "\n")
        self.log_text.insert(tk.END, _("   • 视频：MP4、MOV、AVI、MKV等") + "\n")
        self.log_text.insert(tk.END, _("   • 音频：MP3、WAV、M4A等") + "\n\n")
        self.log_text.insert(tk.END, _("6. 注意事项：") + "\n")
        self.log_text.insert(tk.END, _("   • 建议先使用试运行模式测试操作结果") + "\n")
        self.log_text.insert(tk.END, _("   • 重要文件请提前备份") + "\n\n")
        self.log_text.insert(tk.END, _("   • 选择\"扫描结果\"文件类型保存日期扫描结果，之后可在扫描文件时导入以节省时间") + "\n")
        self.log_text.insert(tk.END, _("   • 将之前导出的扫描结果文件（.igtscan）路径填入文件夹路径（或直接拖入该文件），点击\"扫描文件\"即可直接导入，跳过重复扫描") + "\n\n")
        self.log_text.insert(tk.END, _("========================================") + "\n\n")
        self.log_text.config(state='disabled')
        try:
            self._usage_text = self.log_text.get("1.0", "end-1c")
        except Exception:
            self._usage_text = None

        if refresh_mode:
            self._on_mode_change()

    def browse_folder(self):
        from ui.native_dialog import ask_path
        current = self.selected_directory.get()
        # 路径栏填的是扫描结果文件时，以其所在目录作为起始目录
        if current and not os.path.isdir(current):
            current = os.path.dirname(current)
        folder = ask_path(parent=self.app.root,
                          initialdir=current or None,
                          title=_("选择文件夹或扫描结果文件"),
                          file_extensions=[SCAN_RESULT_EXTENSION])
        if folder:
            self.selected_directory.set(folder)

    def _on_folder_drop(self, event):
        for p in parse_dropped_paths(getattr(event, 'data', '')):
            if os.path.isdir(p):
                self.selected_directory.set(p)
                return
            if (os.path.isfile(p)
                    and p.lower().endswith(SCAN_RESULT_EXTENSION)):
                self.selected_directory.set(p)
                return

    def _on_mode_change(self):
        # Radiobutton 的 command 回调触发时，变量已被 tkinter 先改写为新值，
        # 无法从变量本身取回旧值：_applied_mode 记录上次真正生效的模式，
        # 被守卫拦截时还原到它，避免 UI 与变量错位、后续处理按错误模式执行
        if getattr(self, '_processing', False):
            # 处理中不允许切换模式，避免主线程改写 fi['status'] 与 worker 并发
            messagebox.showwarning(_("警告"), _("正在处理中，请等待当前任务完成"))
            self.operation_mode.set(self._applied_mode)
            return
        if getattr(self, '_scanning', False):
            # 扫描中同样禁止切换，避免扫描结果状态与当前 UI 模式不一致
            messagebox.showwarning(_("警告"), self._scan_busy_message())
            self.operation_mode.set(self._applied_mode)
            return
        self._applied_mode = self.operation_mode.get()
        self._apply_mode_ui()
        self._refilter_files_for_mode()

    def _apply_mode_ui(self):
        """仅刷新与当前模式相关的按钮文案/布局/列可见性（不判定文件状态）。

        与 _on_mode_change 拆分：语言切换重建界面时只更新文案，
        不能顺带重新判定已完成文件的 status（会把已修改/已重命名/失败状态覆盖掉）。
        """
        mode = self.operation_mode.get()
        self._reset_hidden_sort_state(mode)
        busy = (getattr(self, '_processing', False)
                or getattr(self, '_main_task_running', False))
        if mode == "change_date":
            if not busy:
                self.process_btn.config(text=_("开始更改日期"))
            self.rename_frame.pack_forget()
            # 「跳过已有拍摄日期的文件」只在更改拍摄日期模式生效（按文件名
            # 覆盖已有 EXIF 日期前先跳过已有日期的文件）；重命名模式由
            # rename_frame 里的「文件名有日期跳过」控制，此项无作用，隐藏
            # 以免显示为可操作控件却对流程无影响
            self._chk_skip_existing.pack(side=tk.LEFT)
            self.date_tree.heading('文件名日期', text=_('文件名日期'))
            self.date_tree.heading('新文件名', text=' ')
        else:
            if not busy:
                self.process_btn.config(text=_("开始重命名"))
            self._chk_skip_existing.pack_forget()
            self.rename_frame.pack(side=tk.LEFT, padx=(20, 0))
            self.date_tree.heading('文件名日期', text=' ')
            self.date_tree.heading('新文件名', text=_('新文件名'))
        self._apply_column_visibility()
        self._update_sort_indicators()

    def _cached_original_dt(self, fi):
        """解析 original_date 为 datetime（按原始字符串缓存，不修改 fi）

        缓存键为 original_date 原始字符串：日期被处理/手动编辑更新后
        字符串变化即自动失效，无需显式失效逻辑。结果保存在模块级
        lru_cache 中而非写回 fi 字典，保证 worker 线程只读 fi、不产生
        写共享字典的竞态。
        """
        return _parse_original_date_dt(fi.get('original_date'))

    def _on_skip_option_change(self):
        """跳过选项变化时即时刷新预览状态（处理/扫描期间由禁用控件拦截）"""
        if getattr(self, '_processing', False) or getattr(self, '_scanning', False):
            return
        if not self.files_to_process:
            return
        self._refilter_files_for_mode(preserve_processed=True)

    def _refilter_files_for_mode(self, preserve_processed=False):
        mode = self.operation_mode.get()
        skip_existing = self.skip_existing.get()
        # 已实际处理完成/失败的文件在选项切换时保持原状态，
        # 避免仅切换跳过选项就把"日期更改成功"等结果打回待处理。
        # 试运行状态（DRY_RUN / DRY_RUN_DATE_CHANGED）不保留：它们只是预览，
        # 选项变化后需按新选项重新判定（否则取消/勾选跳过已有日期后，
        # 预览仍显示旧结果）。
        preserve_statuses = (
            FileStatus.DATE_CHANGED, FileStatus.RENAMED, FileStatus.FAILED)
        for fi in self.files_to_process:
            if not isinstance(fi, dict):
                continue
            # 扫描阶段读取失败的占位记录不含日期信息，不能按模式重新判定状态
            # （否则会被误降级为 SKIPPED / PARSE_FAILED），始终保持 FAILED
            if fi.get('scan_error'):
                continue
            # 手动重命名/手动编辑过的文件保持原状态：
            # 重置会丢失 MANUALLY_RENAMED 标记，之后被当成普通待处理文件
            # 反复包含进处理流程，并可能在批量重命名中误改名
            if fi.get('manual_rename') or fi.get('manual_edit_date') or \
                    fi.get('status') in (FileStatus.MANUALLY_RENAMED, FileStatus.MANUALLY_EDITED):
                continue
            if preserve_processed and fi.get('status') in preserve_statuses:
                continue
            path = fi.get('path', '')
            if not path:
                continue
            # 复用扫描时缓存的 original_date，避免主线程逐文件重读 EXIF 卡顿
            cached = fi.get('original_date')
            existing = self._cached_original_dt(fi) if cached else None
            if mode == "change_date":
                fi['status'] = _classify_change_date(
                    existing, bool(fi.get('new_date')), skip_existing)
            else:
                if self.skip_files_with_date.get() and parse_datetime_from_filename(str(path)):
                    fi['status'] = FileStatus.SKIPPED
                elif existing is None or existing == datetime.min:
                    fi['status'] = FileStatus.SKIPPED
                else:
                    fi['status'] = FileStatus.PENDING_RENAME
        self._update_preview()

    def _on_rename_params_change(self, *args):
        self._refresh_new_filenames()

    def _on_rename_params_change_delayed(self, *args):
        if hasattr(self, '_rename_after_id'):
            try:
                self.app.root.after_cancel(self._rename_after_id)
            except Exception:
                log_exc()
        # safe_after：主窗口已销毁时静默跳过，避免回调在销毁的 Treeview
        # 上执行抛 TclError（_refresh_new_filenames 内部无 winfo_exists 兜底）
        self._rename_after_id = safe_after(
            self.app.root, 500, self._on_rename_params_change)

    def _reset_hidden_sort_state(self, mode=None):
        """若当前排序列在新模式中被隐藏，则清除排序状态。

        「新文件名」/「文件名日期」两列按模式互斥显示：隐藏列既无表头
        箭头，_sort_tree 对其也只会按空显示值稳定保持原序。若保留旧
        排序状态，切换模式后 _update_preview 会继续按隐藏列（或回退到
        忽略方向的默认分支）重排，导致列表顺序与可见排序指示不一致。
        """
        if mode is None:
            mode_var = getattr(self, 'operation_mode', None)
            mode = (mode_var.get()
                    if mode_var is not None and hasattr(mode_var, 'get')
                    else None)
        if mode == 'change_date':
            hidden_col = '新文件名'
        elif mode == 'rename_file':
            hidden_col = '文件名日期'
        else:
            hidden_col = None
        if hidden_col and getattr(self, 'date_sort_column', None) == hidden_col:
            self.date_sort_column = None
            self.date_sort_reverse = False

    def _apply_column_visibility(self):
        mode = self.operation_mode.get()
        if mode == "change_date":
            self.date_tree.column('文件名日期', width=130, minwidth=100)
            self.date_tree.column('新文件名', width=0, minwidth=0)
        else:
            self.date_tree.column('新文件名', width=200, minwidth=100)
            self.date_tree.column('文件名日期', width=0, minwidth=0)

    def _bind_tree_events(self):
        def on_double_click(event):
            sel = self.date_tree.selection()
            if not sel:
                return
            values = self.date_tree.item(sel[0], 'values')
            file_path = _row_path(values)
            if not file_path:
                return
            file_info = None
            for f in self.files_to_process:
                fp = str(f.get('path', ''))
                if fp == file_path:
                    file_info = f
                    break
            if not file_info:
                return
            if self.operation_mode.get() == "change_date":
                EditShootingDateDialog(
                    self.app, file_info, self.date_tree, sel[0],
                    self.app.root, self, is_date_tab=True)
            else:
                self._rename_single(file_info, sel[0])

        self.date_tree.bind('<Double-1>', on_double_click)

        if platform.system() == "Darwin":
            self.date_tree.bind("<Button-2>", self._show_context_menu)
            self.date_tree.bind("<Control-Button-1>", self._show_context_menu)
            self.date_tree.bind("<Button-3>", self._show_context_menu)
        else:
            self.date_tree.bind("<Button-3>", self._show_context_menu)

    def _show_context_menu(self, event):
        item_id = self.date_tree.identify_row(event.y)
        if not item_id:
            return

        sel = self.date_tree.selection()
        if item_id not in sel:
            self.date_tree.selection_set(item_id)
            sel = [item_id]

        # 在菜单创建时快照选中行对应的文件路径/对象：菜单弹出期间列表
        # 可能被刷新/重排（_update_preview 重建树行），点击时再按旧 iid
        # 读取树行会取到其他文件或抛 TclError。命令一律基于此快照执行。
        # 预构建 path -> fi 字典（O(N)），避免对每个选中行线性扫描
        # files_to_process（全选大列表时 O(sel×N)）以及用 dict 深比较去重。
        path_to_file = {}
        for f in self.files_to_process:
            p = str(f.get('path', ''))
            if p not in path_to_file:
                path_to_file[p] = f
        selected_paths = []
        selected_fis = []
        seen_paths = set()
        seen_fi_ids = set()
        for s in sel:
            try:
                vals = self.date_tree.item(s, 'values')
            except Exception:
                continue
            fp = _row_path(vals)
            if not fp:
                continue
            if fp not in seen_paths:
                seen_paths.add(fp)
                selected_paths.append(fp)
            fi = path_to_file.get(fp)
            if fi is not None and id(fi) not in seen_fi_ids:
                seen_fi_ids.add(id(fi))
                selected_fis.append(fi)

        menu = tk.Menu(self.date_tree, tearoff=0)

        if len(sel) == 1:
            file_path = selected_paths[0] if selected_paths else None
            file_info = selected_fis[0] if selected_fis else None
            if file_path:
                menu.add_command(label=_("打开"),
                                 command=lambda p=file_path: self._open_file_with_system(p))
                menu.add_command(
                    label=_("按顺序播放"),
                    command=lambda p=file_path: self._play_in_order(p))
                if file_info is not None:
                    menu.add_command(
                        label=_("重命名文件"),
                        command=lambda fi=file_info: self._rename_single(fi, None))
                    menu.add_command(
                        label=_("编辑拍摄日期"),
                        command=lambda fi=file_info: EditShootingDateDialog(
                            self.app, fi, self.date_tree, None,
                            self.app.root, self, is_date_tab=True))
                menu.add_command(
                    label=_("显示文件位置"),
                    command=lambda p=file_path: self._show_file_in_explorer(p))
                menu.add_separator()
                menu.add_command(
                    label=_("从序列中删除"),
                    command=lambda p=selected_paths: self._remove_items(
                        sel, selected_paths=p))
                menu.add_command(
                    label=_("从磁盘中删除"),
                    command=lambda p=selected_paths: self._delete_items(
                        sel, selected_paths=p))
        else:
            menu.add_command(
                label=_("按顺序播放"),
                command=lambda p=selected_paths: self._play_in_order(
                    selected_paths=p))
            menu.add_separator()
            menu.add_command(label=_("从序列中删除"),
                             command=lambda p=selected_paths: self._remove_items(
                                 sel, selected_paths=p))
            menu.add_command(label=_("从磁盘中删除"),
                             command=lambda p=selected_paths: self._delete_items(
                                 sel, selected_paths=p))
            menu.add_separator()
            menu.add_command(
                label=_("批量重命名文件"),
                command=lambda sel=sel, ptf=path_to_file, fs=selected_fis: self._batch_rename_items(
                    sel, ptf, files=fs))
            menu.add_command(
                label=_("批量修改拍摄日期"),
                command=lambda sel=sel, ptf=path_to_file, fs=selected_fis: self._batch_set_dates_from_filename(
                    sel, ptf, files=fs))

        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _remove_items(self, selected_items, selected_paths=None):
        if getattr(self, '_processing', False):
            messagebox.showwarning(_("警告"), _("正在处理中，请等待当前任务完成"))
            return
        if getattr(self, '_scanning', False):
            messagebox.showwarning(_("警告"), self._scan_busy_message())
            return
        if selected_paths is not None:
            items_to_remove = [str(p) for p in selected_paths]
        else:
            items_to_remove = []
            for item_id in selected_items:
                try:
                    values = self.date_tree.item(item_id, 'values')
                except Exception:
                    continue
                p = _row_path(values)
                if p:
                    items_to_remove.append(p)
        count = len(items_to_remove)
        if not count:
            return
        if not messagebox.askyesno(_("确认删除"),
                                    _("确定要从处理序列中删除这 ") + str(count) + _(" 个文件吗？")):
            return

        # 路径映射查找，避免对每个选中行线性扫描 files_to_process（O(sel×n)）
        remove_paths = set(items_to_remove)
        self.files_to_process[:] = [
            f for f in self.files_to_process if str(f.get('path', '')) not in remove_paths]

        # 不在点击时按旧 iid 删行：_update_preview 会整表重建，避免旧 id 失效
        self._update_preview()
        self.status_var.set(_("就绪 - 共 ") + str(len(self.files_to_process)) + _(" 个文件"))
        self._append_log(_("已从序列中删除 ") + str(count) + _(" 个文件\n"))
        self._pulse_progress()

    def _locate_date_row(self, tree, path):
        """返回预览树中隐藏路径列等于 ``path`` 的行 iid（未找到返回 None）。

        优先查 ``_date_row_index``（path→iid，按命中行校验后直接返回）；
        索引缺失/过期（iid 不存在或行内路径已变化，如测试替身直接改树）时
        回退一次整表扫描并修复索引。
        """
        index = getattr(self, '_date_row_index', None)
        if not isinstance(index, dict):
            index = {}
            try:
                self._date_row_index = index
            except Exception:
                pass
        iid = index.get(path)
        if iid is not None:
            try:
                if tree.exists(iid) and str(_row_path(tree.item(iid, 'values')) or '') == path:
                    return iid
            except Exception:
                pass
            index.pop(path, None)
        try:
            children = tree.get_children()
        except Exception:
            return None
        for child in children:
            try:
                values = tree.item(child, 'values')
            except Exception:
                continue
            if str(_row_path(values) or '') == path:
                index[path] = child
                return child
        return None

    def _on_slideshow_change(self, _index, path):
        """按顺序播放切换文件时，在「文件预览」树中选中对应行并滚动可见。"""
        path = str(path or '')
        if not path:
            return
        tree = getattr(self, 'date_tree', None)
        if tree is None:
            return
        exists = getattr(tree, 'winfo_exists', None)
        if callable(exists):
            try:
                if not exists():
                    return
            except Exception:
                return
        target = self._locate_date_row(tree, path)
        if target is None:
            return
        try:
            tree.selection_set(target)
            tree.see(target)
            tree.focus(target)
        except Exception:
            log_exc()

    def _play_in_order(self, current_path=None, selected_paths=None):
        """从右键选中的文件开始，按「文件预览」当前显示顺序打开播放窗口。

        selected_paths 不为 None 时（多选右键）：只播放选中的文件，
        顺序仍按预览树当前显示顺序，从第一个选中文件开始。
        """
        paths = []
        try:
            children = self.date_tree.get_children()
        except Exception:
            children = ()
        for iid in children:
            try:
                values = self.date_tree.item(iid, 'values')
            except Exception:
                continue
            path = _row_path(values)
            if path:
                paths.append(str(path))
        if selected_paths is not None:
            chosen = set(str(p) for p in selected_paths if p)
            paths = [p for p in paths if p in chosen]
        if not paths:
            return
        if selected_paths is None and current_path in paths:
            start = paths.index(current_path)
        else:
            start = 0
        SlideshowWindow(self.app.root, paths, start, app=self.app,
                        on_change=self._on_slideshow_change)

    def _prompt_remove_missing_file(self, file_path):
        """弹「文件不存在，是否从序列中删除」（蓝色 ? 图标、左「是」右「否」）"""
        try:
            log_warning(f"文件不存在: 跳过打开/定位 {file_path}")
            if not self._ui_alive_for_dialog():
                return
            if messagebox.askyesno(
                    _("文件不存在"), _("文件不存在，是否从序列中删除"),
                    parent=self.app.root):
                self._remove_missing_from_sequence([file_path])
        except Exception:
            log_exc()

    def _handle_missing_file_action(self, file_path):
        """打开/显示位置前置检查：文件不存在则询问移出序列并返回 True"""
        if file_path and not os.path.exists(file_path):
            self._prompt_remove_missing_file(file_path)
            return True
        return False

    def _show_file_in_explorer(self, file_path):
        """右键「显示文件位置」：文件不存在询问移出序列；慢速卷超时时给出提示"""
        if self._handle_missing_file_action(file_path):
            return
        if show_file_in_explorer(file_path) == 'timeout':
            messagebox.showwarning(
                _("警告"), _("打开文件超时"), parent=self.app.root)

    def _open_file_with_system(self, file_path):
        """右键「打开」：文件不存在询问移出序列；其它打开失败给本地化提示

        open_file_with_system 失败会抛异常；Tk 回调异常默认只打到 stderr，
        打包版 console=False 下 stderr 为 None 会被静默吞掉，用户点了没反应。
        """
        if self._handle_missing_file_action(file_path):
            return
        try:
            open_file_with_system(file_path)
        except Exception as e:
            log_exc()
            if isinstance(e, FileNotFoundError):
                self._prompt_remove_missing_file(file_path)
                return
            messagebox.showerror(_("错误"), str(e), parent=self.app.root)

    def _delete_items(self, selected_items, selected_paths=None):
        if getattr(self, '_processing', False):
            messagebox.showwarning(_("警告"), _("正在处理中，请等待当前任务完成"))
            return
        if getattr(self, '_scanning', False):
            messagebox.showwarning(_("警告"), self._scan_busy_message())
            return
        # 主线程解析路径（Tk 调用不能在 worker 线程执行）；
        # 去重：同一路径被选中多次时只删除一次，避免重复删除误报失败。
        # 菜单命令传入创建菜单时的路径快照，不依赖可能已失效的旧 iid。
        if selected_paths is None:
            raw_paths = []
            for item_id in selected_items:
                try:
                    values = self.date_tree.item(item_id, 'values')
                except Exception:
                    continue
                p = _row_path(values)
                if p:
                    raw_paths.append(p)
        else:
            raw_paths = list(selected_paths)
        seen = set()
        paths = []
        for p in raw_paths:
            if p not in seen:
                seen.add(p)
                paths.append(p)
        if any(is_protected_backup_path(p) for p in paths):
            paths = [p for p in paths if not is_protected_backup_path(p)]
            messagebox.showwarning(
                _("警告"), _("备份正处于延迟恢复保护中，已跳过"),
                parent=self.app.root)
        if any(has_pending_restore(p) for p in paths):
            paths = [p for p in paths if not has_pending_restore(p)]
            messagebox.showwarning(
                _("警告"), _("部分文件上次写入失败、原文件尚待自动恢复，已跳过"),
                parent=self.app.root)
        count = len(paths)
        if not count:
            return
        if count > 1:
            msg = _("确定要将这 ") + str(count) + _(" 个文件移至回收站吗？")
        else:
            msg = _("确定要将这个文件移至回收站吗？")
        if not messagebox.askyesno(_("确认移至回收站"), msg):
            return

        # 全局互斥：防止与后台 GEO 写盘/处理并发时移动文件，避免写入截断损坏
        if not self.app.acquire_processing():
            messagebox.showwarning(_("警告"), _("其他任务正在处理中，请等待完成"), parent=self.app.root)
            return

        def worker():
            # 顶层兜底：回收站调用异常时线程不能静默死亡，
            # 否则 release_processing 永不执行、全局互斥锁被永久占用
            try:
                # 二次保护检查：确认弹窗期间新进入延迟恢复保护的备份/文件不移走
                run_paths = [p for p in paths
                             if not is_protected_backup_path(p)
                             and not has_pending_restore(p)]
                newly_protected = [p for p in paths if is_protected_backup_path(p)]
                newly_pending = [p for p in paths if has_pending_restore(p)]
                # RAW 的 GPS 等元数据可能存于 <file>.xmp sidecar：一并移入回收站，
                # 避免本体移走后遗留孤儿 sidecar；计数仍只按媒体文件统计
                sidecars = [p + '.xmp' for p in run_paths
                            if os.path.isfile(p + '.xmp')]
                _raw_ok, raw_failed = send_to_recycle_bin(run_paths + sidecars)
                run_set = set(run_paths)
                failed = [(p, e) for p, e in raw_failed if p in run_set]
                for p, e in raw_failed:
                    if p not in run_set:
                        log_warning(f"sidecar 移至回收站失败: {p} - {e}")
                success = len(run_paths) - len(failed)
                paths_cb = run_paths
                if newly_protected:
                    self.app.post_to_ui(
                        lambda n=len(newly_protected): self._append_log(
                            _("备份正处于延迟恢复保护中，已跳过") + ": " + str(n) + "\n"))
                if newly_pending:
                    self.app.post_to_ui(
                        lambda n=len(newly_pending): self._append_log(
                            _("原文件尚待自动恢复，已跳过") + ": " + str(n) + "\n"))
            except Exception as e:
                log_exc()
                # 兜底必须保存全路径：_apply_delete_results 用全路径
                # 与列表项匹配，存 basename 会导致"文件未删但列表全移除"
                success, failed = 0, [(p, str(e)) for p in paths]
                paths_cb = paths
            self.app.post_to_ui(
                lambda s=success, f=failed, p=paths_cb: self._apply_delete_results(s, f, p))

        try:
            thread = threading.Thread(target=worker, daemon=True)
            self.app.register_thread(thread)
            thread.start()
        except Exception:
            # 启动阶段失败（线程耗尽/控件销毁等）必须释放全局互斥锁，避免永久卡死
            self.app.release_processing()
            raise

    def _remove_paths_from_list_and_tree(self, removed_paths):
        if not removed_paths:
            return
        # O(n) 重建列表：避免对每个选中行线性扫描 files_to_process（O(sel×n)）
        self.files_to_process[:] = [
            f for f in self.files_to_process
            if str(f.get('path', '')) not in removed_paths]

        for item_id in list(self.date_tree.get_children()):
            values = self.date_tree.item(item_id, 'values')
            removed_path = _row_path(values)
            if removed_path in removed_paths:
                try:
                    self.date_tree.delete(item_id)
                except Exception:
                    log_exc()
                row_index = getattr(self, '_date_row_index', None)
                if isinstance(row_index, dict):
                    row_index.pop(str(removed_path), None)

    def _ui_alive_for_dialog(self):
        """日期页是否仍可弹模态框（关窗中或主根窗口已销毁时不弹）"""
        if getattr(self.app, '_closing', False):
            return False
        root = getattr(self.app, 'root', None)
        winfo_exists = getattr(root, 'winfo_exists', None)
        if not callable(winfo_exists):
            return True
        try:
            return bool(winfo_exists())
        except Exception:
            return False

    @staticmethod
    def _failure_detail_lines(failed):
        # 多选大批文件失败时按原因归并压缩弹窗行数，避免弹窗过长；完整
        # 明细仍逐条写入日志
        return format_delete_failure_lines(failed)

    @staticmethod
    def _is_missing_trash_failure(err):
        """回收站失败是否因磁盘上文件已不存在（此时只能问是否移出序列）"""
        return str(err or '').strip() == _('文件不存在')

    def _failure_summary_body(self, success, failed):
        items = list(failed or ())
        header = _("已将 ") + str(success) + _(" 个文件移至回收站")
        detail = "\n".join(self._failure_detail_lines(items))
        if len(items) > 3:
            # 失败过多时只提示总数与压缩后的示例原因，避免撑大确认弹窗
            return (header + "\n\n" + _("失败: ") + str(len(items))
                    + _(" 个文件") + "\n" + detail)
        return header + "\n\n" + _("失败: ") + detail

    def _apply_delete_results(self, success, failed, paths):
        failed_list = list(failed or ())
        try:
            failed_paths = {p for p, _ in failed_list}
            removed_paths = set(paths) - failed_paths
            self._remove_paths_from_list_and_tree(removed_paths)

            self._update_preview()
            self.status_var.set(_("已将 ") + str(success) + _(" 个文件移至回收站"))
            self._append_log(_("已将 ") + str(success) + _(" 个文件移至回收站\n"))
            if failed_list:
                for name, err in failed_list:
                    log_warning(f"移至回收站失败: {name} - {err}")
                    self._append_log(
                        _("失败: ") + os.path.basename(str(name)) + " - "
                        + format_write_error(Exception(str(err)), str(name)) + "\n")
            self._pulse_progress()
        except Exception:
            log_exc()
        finally:
            self.app.release_processing()

        # 先释放回收站批次互斥锁再弹模态询问，避免持锁弹窗或直删二次拿锁自锁
        if failed_list and self._ui_alive_for_dialog():
            self._handle_trash_failures_after_release(failed_list, success)

    def _handle_trash_failures_after_release(self, failed, success):
        """锁释放后分类处理回收站失败：文件不存在只问移出序列，其它才问直接删除"""
        missing_failed = [(p, e) for p, e in failed if self._is_missing_trash_failure(e)]
        other_failed = [(p, e) for p, e in failed if not self._is_missing_trash_failure(e)]
        if missing_failed and self._ui_alive_for_dialog():
            try:
                confirmed = messagebox.askyesno_labels(
                    _("从序列中删除"),
                    self._failure_summary_body(success, missing_failed)
                    + "\n\n" + _("是否从序列中删除？"),
                    _("是"), _("否"),
                    parent=self.app.root, dialog_type='question', default_yes=False)
            except Exception:
                log_exc()
                confirmed = False
            if confirmed:
                self._remove_missing_from_sequence([p for p, _ in missing_failed])
        if other_failed and self._ui_alive_for_dialog():
            self._ask_direct_delete_failed(
                [p for p, _ in other_failed],
                self._failure_summary_body(success, other_failed))

    def _remove_missing_from_sequence(self, missing_paths):
        """仅从日期页列表与预览树移除已不存在的文件记录，绝不触碰磁盘"""
        paths_set = {p for p in missing_paths if p}
        if not paths_set:
            return
        try:
            before = len(self.files_to_process)
            self._remove_paths_from_list_and_tree(paths_set)
            removed_count = max(before - len(self.files_to_process), 0)
            self._update_preview()
            if removed_count > 0:
                self.status_var.set(
                    _("已从序列中删除 ") + str(removed_count) + _(" 个文件"))
                self._append_log(
                    _("已从序列中删除 ") + str(removed_count) + _(" 个文件\n"))
            self._pulse_progress()
        except Exception:
            log_exc()

    def _ask_direct_delete_failed(self, failed_paths, failure_body):
        """询问用户是否对回收站失败的文件永久删除（不可恢复，左「是」右「否」）"""
        try:
            confirmed = messagebox.askyesno_labels(
                _("永久删除（不可恢复）"),
                failure_body + "\n\n" + _("是否永久删除？删除后无法从回收站恢复。"),
                _("是"), _("否"),
                parent=self.app.root, dialog_type='question', default_yes=False)
        except Exception:
            log_exc()
            return
        if confirmed:
            self._start_direct_delete_failed(failed_paths)

    def _start_direct_delete_failed(self, failed_paths):
        """后台线程永久删除回收站失败的文件（不经过回收站，不可恢复）"""
        paths = []
        seen = set()
        for p in failed_paths or []:
            if p and p not in seen:
                seen.add(p)
                paths.append(p)
        if not paths:
            return
        if not self.app.acquire_processing():
            if self._ui_alive_for_dialog():
                messagebox.showwarning(
                    _("警告"), _("其他任务正在处理中，请等待完成"), parent=self.app.root)
            return
        if getattr(self.app, '_closing', False):
            self.app.release_processing()
            return

        def worker():
            posted = False
            try:
                skipped_protected = [p for p in paths if is_protected_backup_path(p)]
                skipped_pending = [p for p in paths if has_pending_restore(p)]
                skip_set = set(skipped_protected) | set(skipped_pending)
                run_paths = [p for p in paths if p not in skip_set]
                media_failed = []
                success_count = 0
                if run_paths:
                    sidecars = [p + '.xmp' for p in run_paths
                                if os.path.isfile(p + '.xmp')]
                    _raw_ok, raw_failed = delete_files_permanently(run_paths + sidecars)
                    run_set = set(run_paths)
                    media_failed = [(p, e) for p, e in raw_failed if p in run_set]
                    for p, e in raw_failed:
                        if p not in run_set:
                            log_warning(f"sidecar 永久删除失败: {p} - {e}")
                    success_count = len(run_paths) - len(media_failed)
                for p, err in media_failed:
                    log_warning(f"直接永久删除失败: {p} - {err}")
                payload = (success_count, media_failed, run_paths,
                           skipped_protected, skipped_pending)
                posted = True
                self.app.post_to_ui(
                    lambda: self._apply_direct_delete_results(*payload))
            except Exception:
                log_exc()
                if not posted:
                    self.app.release_processing()

        try:
            thread = threading.Thread(target=worker, daemon=True)
            self.app.register_thread(thread)
            thread.start()
        except Exception:
            self.app.release_processing()
            raise

    def _apply_direct_delete_results(self, success, failed, paths,
                                     skipped_protected=(), skipped_pending=()):
        try:
            failed_paths = {p for p, _ in failed} if failed else set()
            removed_paths = set(paths or ()) - failed_paths
            self._remove_paths_from_list_and_tree(removed_paths)

            self._update_preview()
            self.status_var.set(_("已永久删除 ") + str(success) + _(" 个文件"))
            self._append_log(_("已永久删除 ") + str(success) + _(" 个文件\n"))
            if failed:
                for name, err in failed:
                    self._append_log(
                        _("失败: ") + os.path.basename(str(name)) + " - "
                        + format_write_error(Exception(str(err)), str(name)) + "\n")
            self._pulse_progress()

            if self._ui_alive_for_dialog():
                if failed:
                    body = (_("已永久删除 ") + str(success) + _(" 个文件") + "\n\n"
                            + _("失败: ") + "\n".join(self._failure_detail_lines(failed)))
                    messagebox.showwarning(_("警告"), body, parent=self.app.root)
                if skipped_protected:
                    messagebox.showwarning(
                        _("警告"), _("备份正处于延迟恢复保护中，已跳过"),
                        parent=self.app.root)
                if skipped_pending:
                    messagebox.showwarning(
                        _("警告"), _("部分文件上次写入失败、原文件尚待自动恢复，已跳过"),
                        parent=self.app.root)
        except Exception:
            log_exc()
        finally:
            self.app.release_processing()

    def _rename_single(self, file_info, item_id):
        if getattr(self, '_processing', False):
            messagebox.showwarning(_("警告"), _("正在处理中，请等待当前任务完成"))
            return
        if getattr(self, '_scanning', False):
            # 扫描中列表即将被替换：对旧快照改名会白做并让用户误以为成功
            messagebox.showwarning(_("警告"), self._scan_busy_message())
            return
        if not file_info:
            return
        # 全局互斥：防止与地理页后台 GPS 写盘等并发写同一文件导致损坏
        if not self.app.acquire_processing():
            messagebox.showwarning(_("警告"), _("其他任务正在处理中，请等待完成"))
            return
        try:
            self._rename_single_locked(file_info, item_id)
        finally:
            self.app.release_processing()

    def _rename_single_locked(self, file_info, item_id):
        current = file_info.get('filename', '')
        file_path = file_info.get('path', '')
        if is_protected_backup_path(file_path):
            messagebox.showwarning(
                _("警告"), _("备份正处于延迟恢复保护中，已跳过"),
                parent=self.app.root)
            return
        if has_pending_restore(file_path):
            # 该文件上次写入失败、原文件待延迟恢复：此时改名/移动会让
            # 后续自动恢复把旧备份写回原路径，留下改名后的文件与恢复出的原文件两份
            messagebox.showwarning(
                _("警告"), _("该文件上次写入失败，原文件尚待自动恢复，请等待恢复完成后再操作"),
                parent=self.app.root)
            return
        new_name = messagebox.askstring(_("重命名文件"),
                                         _("请输入新的文件名（当前：") + current + _("）:"),
                                         initialvalue=current,
                                         parent=self.app.root)
        if not new_name or new_name == current:
            return

        name_err = _validate_new_filename(new_name)
        if name_err:
            messagebox.showerror(_("错误"), name_err)
            return

        new_path = os.path.join(os.path.dirname(str(file_path)), new_name)

        # 目标文件存在性检查：跨平台防止 os.rename 静默覆盖已有文件；
        # 大小写不敏感文件系统（Windows/macOS 默认）上「仅大小写不同」的改名
        # 目标是源文件本身，不视为冲突
        if os.path.exists(new_path) and not (
                _is_case_only_rename(str(file_path), new_path)
                and _is_same_file(str(file_path), new_path)):
            messagebox.showerror(_("错误"), _("目标文件已存在: ") + new_name)
            return

        if is_protected_backup_path(file_path):
            messagebox.showwarning(
                _("警告"), _("备份正处于延迟恢复保护中，已跳过"),
                parent=self.app.root)
            return
        try:
            _no_clobber_rename(str(file_path), new_path)
        except FileExistsError:
            messagebox.showerror(_("错误"), _("目标文件已存在: ") + new_name)
            return
        except OSError as e:
            # 只显示可读原因；完整 OS 错误（含路径/Errno）写入日志
            log_warning(f"重命名失败: {file_path} -> {new_path} - {e}")
            messagebox.showerror(
                _("错误"), _("重命名失败: ") + format_write_error(e, file_path))
            return
        sidecar_err = _move_raw_sidecar_after_rename(str(file_path), new_path)
        if sidecar_err:
            self._append_log(_("警告") + ": " + sidecar_err + "\n")
        self._update_dir_index_after_rename(str(file_path), new_path)
        file_info['path'] = new_path
        file_info['filename'] = new_name
        file_info['status'] = FileStatus.MANUALLY_RENAMED
        file_info['manual_rename'] = True
        self._append_log(_("已重命名") + ": " + os.path.basename(file_path) + " → " + new_name + "\n")
        self._update_preview()

    def _batch_rename_items(self, selected_items, path_to_file, files=None):
        if getattr(self, '_processing', False):
            messagebox.showwarning(_("警告"), _("正在处理中，请等待当前任务完成"))
            return
        if getattr(self, '_scanning', False):
            messagebox.showwarning(_("警告"), self._scan_busy_message())
            return
        candidates = []
        if files is not None:
            seen = set()
            for fi in files:
                if not fi:
                    continue
                fp = str(fi.get('path', ''))
                if not fp or fp in seen:
                    continue
                seen.add(fp)
                candidates.append((fi, fp))
        else:
            seen = set()
            for item_id in selected_items:
                try:
                    vals = self.date_tree.item(item_id, 'values')
                except Exception:
                    continue
                file_path = _row_path(vals)
                if not file_path:
                    continue
                if file_path in seen or file_path not in path_to_file:
                    continue
                seen.add(file_path)
                fi = path_to_file.get(file_path)
                if fi is None:
                    continue
                candidates.append((fi, file_path))
        to_rename = []
        pending_skipped = []
        # 预判哪些文件的同名 .xmp sidecar 确定不存在（来自目录索引）：worker
        # 无需再对每个文件做一次 isfile 网络查询（SMB 负向查询实测 0.4~2 秒）
        sidecar_absent = {}
        # 复用扫描阶段已收集（或前次预览补建）的目录索引副本：避免主线程
        # 逐目录重新 os.listdir（SMB 网络盘单次枚举实测 1~6 秒，跨目录
        # 选择时界面会冻结数十秒到数分钟）
        batch_exists_cache = self._new_name_cache()
        for fi, file_path in candidates:
            if fi.get('status') != FileStatus.PENDING_RENAME:
                continue
            if is_protected_backup_path(file_path):
                continue
            if has_pending_restore(file_path):
                pending_skipped.append(file_path)
                continue
            # 不能用树列显示文本当目标名：_gen_new_name 返回 None 时
            # 该列显示的是本地化占位符（"已手动重命名"/"与原文件名相同"），
            # 直接使用会把文件改成垃圾名。这里重新计算真实目标名。
            existing = None
            cached = fi.get('original_date')
            if cached:
                try:
                    existing = datetime.strptime(cached, '%Y-%m-%d %H:%M:%S')
                except (ValueError, TypeError):
                    existing = None
            if existing is None:
                # 无可用拍摄日期无法生成目标名（_gen_new_name 需要 datetime），
                # 跳过而不是在 Tk 回调中抛 AttributeError
                continue
            new_fn = self._gen_new_name(file_path, existing, fi,
                                        exists_cache=batch_exists_cache)
            if not new_fn:
                continue
            _dir_key = _dir_entries_key(os.path.dirname(file_path))
            _entry = batch_exists_cache.get(_dir_key)
            _base_dir = os.path.dirname(file_path)
            # 仅真实 listdir/扫描得到的完整目录索引才能证明 .xmp 不存在；
            # 导入时由记录文件名构造的 provisional 索引不含 .xmp，必须让
            # worker 对侧车做实时检查，避免漏迁 sidecar
            _provisional = getattr(self, '_provisional_dir_entries', None)
            if (_entry is not None
                    and not (_provisional and _base_dir in _provisional)):
                _xmp_name = os.path.basename(file_path) + '.xmp'
                _ci = _dir_entries_case_insensitive(
                    _base_dir, _entry[0], batch_exists_cache)
                if _xmp_name not in _entry[0] and not (
                        _ci and _xmp_name.lower() in _entry[1]):
                    sidecar_absent[file_path] = True
            to_rename.append((fi, file_path, new_fn))
        if not to_rename:
            if pending_skipped:
                messagebox.showwarning(
                    _("警告"),
                    _("选中的文件中有 ") + str(len(pending_skipped))
                    + _(" 个上次写入失败、原文件尚待自动恢复，已跳过"),
                    parent=self.app.root)
            else:
                messagebox.showinfo(_("批量重命名"), _("选中的文件中没有需要重命名的项"), parent=self.app.root)
            return
        count = len(to_rename)
        if not messagebox.askyesno(
                _("确认批量重命名"),
                _("确定要对 ") + str(count) + _(" 个文件执行重命名操作吗？"),
                parent=self.app.root):
            return
        # 全局互斥：防止与地理页处理等其它任务同时写文件
        if not self.app.acquire_processing():
            messagebox.showwarning(_("警告"), _("其他任务正在处理中，请等待完成"))
            return
        try:
            self._processing = True
            self._set_ui_processing_state(True)
        except Exception:
            self._processing = False
            self.app.release_processing()
            raise

        def worker():
            try:
                # worker 二次过滤：确认对话框到后台执行之间新进入保护的备份/待恢复文件跳过
                skipped_prot = sum(
                    1 for (_, fp, _) in to_rename if is_protected_backup_path(fp))
                skipped_pend = sum(
                    1 for (_, fp, _) in to_rename if has_pending_restore(fp))
                active = [(fi, fp, n) for (fi, fp, n) in to_rename
                          if not is_protected_backup_path(fp)
                          and not has_pending_restore(fp)]
                if skipped_prot:
                    self.app.post_to_ui(
                        lambda n=skipped_prot: self._append_log(
                            _("备份正处于延迟恢复保护中，已跳过") + ": " + str(n) + "\n"))
                if pending_skipped or skipped_pend:
                    self.app.post_to_ui(
                        lambda n=len(pending_skipped) + skipped_pend: self._append_log(
                            _("原文件尚待自动恢复，已跳过") + ": " + str(n) + "\n"))
                if not active:
                    self.app.post_to_ui(
                        lambda: self.status_var.set(
                            _("备份正处于延迟恢复保护中，已跳过")))
                    return
                total_rename = len(active)
                state_lock = threading.Lock()
                claimed_targets = set()  # 已被本批任务占用（含重试中）的目标路径
                renamed_items = []  # (fi, target, actual_new_fn)，收尾在主线程写回
                state = {'renamed': 0, 'done': 0}

                def _rename_one(item):
                    """单个文件的重命名流程（在 io_pool 工作线程执行）。

                    初始目标名由主线程基于目录索引批内去重生成，正常情况下
                    直接尝试即可；只有磁盘上确有同名文件时（索引过期/外部新建）
                    才按 _001、_002... 递增重试，不再为每个文件预先做一次
                    exists(os.path.exists) 网络查询。
                    """
                    fi, fp, new_fn = item
                    base_dir = os.path.dirname(fp)
                    orig_stem, ext = os.path.splitext(new_fn)
                    candidate = new_fn
                    counter = 1
                    target = None
                    while True:
                        cand_path = os.path.join(base_dir, candidate)
                        with state_lock:
                            conflict = cand_path in claimed_targets
                            if not conflict:
                                claimed_targets.add(cand_path)
                        if not conflict:
                            try:
                                _no_clobber_rename(fp, cand_path)
                            except FileExistsError:
                                with state_lock:
                                    claimed_targets.discard(cand_path)
                            except Exception as e:
                                with state_lock:
                                    claimed_targets.discard(cand_path)
                                # 完整错误写日志；界面只显示可读原因（不含绝对路径）
                                log_warning(f"批量重命名失败: {fp} -> {cand_path} - {e}")
                                reason = format_write_error(e, fp)
                                self.app.post_to_ui(
                                    lambda n=os.path.basename(fp), e=reason: self._append_log(
                                        _("重命名失败") + ": " + n + " → " + e + "\n"))
                                return
                            else:
                                target = cand_path
                                break
                        if counter >= 10000:
                            self.app.post_to_ui(
                                lambda n=os.path.basename(fp), nf=new_fn: self._append_log(
                                    _("重命名失败（无法生成唯一文件名）") + ": " + n + " → " + nf + "\n"))
                            return
                        candidate = f"{orig_stem}_{counter:03d}{ext}"
                        counter += 1
                    actual_new_fn = os.path.basename(target)
                    if sidecar_absent.get(fp):
                        sidecar_err = None
                    else:
                        sidecar_err = _move_raw_sidecar_after_rename(fp, target)
                    if sidecar_err:
                        self.app.post_to_ui(
                            lambda e=sidecar_err: self._append_log(
                                _("警告") + ": " + e + "\n"))
                    self.app.post_to_ui(lambda n=os.path.basename(fp), an=actual_new_fn: self._append_log(
                        _("已重命名") + ": " + n + " → " + an + "\n"))
                    # worker 只写磁盘、不改写 fi 字典（Tk 主线程可能正在读
                    # 同一字典刷新预览）：成功项收集后由收尾的主线程回调
                    # _apply_rename_results 一次性写回 path/filename/status
                    with state_lock:
                        renamed_items.append((fi, target, actual_new_fn))
                        state['renamed'] += 1
                    if actual_new_fn != new_fn:
                        self.app.post_to_ui(lambda an=actual_new_fn, o=new_fn: self._append_log(
                            _punct("  （", "  (") + _("原目标") + " " + o + " " + _("已存在，自动使用") + " " + an + _punct("）\n", ")\n")))

                def _run_one(item):
                    try:
                        _rename_one(item)
                    except Exception:
                        log_exc()
                    finally:
                        with state_lock:
                            state['done'] += 1
                            done = state['done']
                        self.app.post_to_ui(lambda d=done: (
                            self.progress_var.set(d / total_rename * 100),
                            self.status_var.set(
                                _("正在重命名... ") + str(d) + "/" + str(total_rename))))

                self.app.post_to_ui(lambda: self.progress_var.set(0))
                self.app.post_to_ui(lambda t=total_rename: self.status_var.set(_("正在重命名... 0/") + str(t)))
                # 并发提交到全局读写线程池（上限 6）：SMB 网络盘上单次
                # rename/预检往返可达数百毫秒至数秒，串行处理 141 个文件
                # 需数分钟；并发后多个请求可被 NAS 并行处理，耗时降至秒级
                try:
                    pool_cm = io_pool()
                except IoPoolShutdownError:
                    # 退出阶段共享线程池已关闭：静默结束本批，不写 ERROR、
                    # 不弹虚假完成提示（finally 仍会解除处理状态）
                    return
                with pool_cm as pool:
                    try:
                        for item in active:
                            pool.submit(_run_one, item)
                    except IoPoolShutdownError:
                        # 退出阶段共享线程池在构造成功后、提交前被关闭：
                        # 静默结束本批（with 退出时仍等待已提交任务，finally 释放互斥锁）
                        return
                with state_lock:
                    renamed = state['renamed']
                    renamed_snapshot = list(renamed_items)
                failed = total_rename - renamed
                self.app.post_to_ui(
                    lambda items=renamed_snapshot: self._apply_rename_results(items))
                self.app.post_to_ui(lambda r=renamed: self.status_var.set(
                    _("批量重命名完成，共重命名 ") + str(r) + _(" 个文件")))
                if renamed:
                    msg = _("批量重命名完成\n成功: ") + str(renamed)
                    if failed:
                        msg += _("\n失败: ") + str(failed)
                    self.app.post_to_ui(lambda m=msg: messagebox.showinfo(
                        _("批量重命名"), m, parent=self.app.root))
            finally:
                # 先投递解除处理锁的回调，再安排目录清理：schedule_folder_cleanup
                # 会对目录做 isdir/realpath（SMB 上可能耗时数秒），放在后面
                # 不会拖住界面解锁
                self.app.post_to_ui(lambda: setattr(self, '_processing', False))
                self.app.post_to_ui(lambda: self._set_ui_processing_state(False))
                self.app.post_to_ui(self.app.release_processing)
                schedule_folder_cleanup(
                    getattr(self, '_last_scan_folder', '') or '',
                    keep_backup_files=True)

        try:
            thread = threading.Thread(target=worker, daemon=True)
            self.app.register_thread(thread)
            thread.start()
        except Exception:
            self._processing = False
            try:
                self._set_ui_processing_state(False)
            except Exception:
                log_exc()
            self.app.release_processing()
            raise

    def _apply_rename_results(self, items):
        """主线程统一写回批量重命名成功项并刷新预览（worker 不直接改写 fi）"""
        for fi, target, actual_new_fn in items:
            old_path = fi.get('path')
            fi['path'] = target
            fi['filename'] = actual_new_fn
            fi['status'] = FileStatus.MANUALLY_RENAMED
            fi['manual_rename'] = True
            if old_path and old_path != target:
                _update_index = getattr(self, '_update_dir_index_after_rename', None)
                if _update_index is not None:
                    _update_index(old_path, target)
        self._update_preview()

    def scan_files(self):
        folder = self.selected_directory.get()
        if not folder:
            messagebox.showwarning(_("警告"), _("请先选择文件夹"))
            return
        # 文件夹路径填的是扫描结果文件时，直接按导入处理（跳过逐文件日期扫描）
        if (os.path.isfile(folder)
                and folder.lower().endswith(SCAN_RESULT_EXTENSION)):
            self.start_scan_import(folder)
            return
        if not os.path.isdir(folder):
            # 目录不存在/不可访问时直接拦截，避免 os.walk 空结果把列表清空
            messagebox.showwarning(_("警告"), _("文件不存在: ") + folder)
            return
        if getattr(self, '_scanning', False):
            return
        if getattr(self, '_processing', False):
            messagebox.showwarning(_("警告"), _("正在处理中，请等待当前任务完成"))
            return
        # 全局互斥：地理页等其它任务进行中时禁止启动
        if not self.app.acquire_processing():
            messagebox.showwarning(_("警告"), _("其他任务正在处理中，请等待完成"))
            return

        try:
            self._scanning = True
            # 扫描期间禁用模式单选/处理/扫描等控件：扫描线程已快照模式值，
            # 用户此时改模式会被 _on_mode_change 拦截（变量还原由该函数兜底），
            # 直接禁用从根源上避免 UI 与扫描数据模式错位
            self._set_ui_processing_state(True)
            scan_mode = self.operation_mode.get()
            scan_skip_with_date = self.skip_files_with_date.get()
            scan_skip_existing = self.skip_existing.get()
            thread = threading.Thread(
                target=self._scan_thread,
                args=(folder, scan_mode, scan_skip_with_date, scan_skip_existing))
            thread.daemon = True
            self.app.register_thread(thread)
            thread.start()
        except Exception:
            # 拿锁后任一初始化/线程启动失败都必须回滚标志并释放全局锁
            self._scanning = False
            try:
                self._set_ui_processing_state(False)
            except Exception:
                log_exc()
            self.app.release_processing()
            raise

    def start_scan_import(self, filepath):
        """启动后台线程导入日期扫描结果文件（.igtscan）

        返回 True 表示日期页本地或路由目标页真正启动了导入线程；返回 False
        表示未启动（扫描/处理/锁占用已提示、或目标正忙已提示、或已回退提示）。
        """
        if getattr(self, '_scanning', False):
            messagebox.showwarning(_("警告"), self._scan_busy_message())
            return False
        if getattr(self, '_processing', False):
            messagebox.showwarning(_("警告"), _("正在处理中，请等待当前任务完成"))
            return False
        if not filepath or not os.path.isfile(filepath):
            messagebox.showwarning(_("警告"), _("文件不存在: ") + str(filepath))
            return False
        # 若传入的是地理位置页的扫描结果：自动切换到「地理位置处理」标签页
        # 并直接导入使用该文件；切换不可用时回退提示文件适用位置与用法
        if detect_scan_result_kind(filepath) == SCAN_KIND_GEO:
            route_state = self._route_scan_result_to_geo(filepath)
            if route_state in ('started', 'handled'):
                return route_state == 'started'
            msg = _("此文件是「{0}」的扫描结果，请在「{0}」标签页导入").format(
                _("地理位置处理"))
            if getattr(self, 'status_var', None) is not None:
                self.status_var.set(msg)
            messagebox.showinfo(_("提示"), msg, parent=self.app.root)
            return False
        if not self.app.acquire_processing():
            messagebox.showwarning(_("警告"), _("其他任务正在处理中，请等待完成"))
            return False

        try:
            # 守卫与全局锁全部通过后再同步路径栏（失败分支不覆盖原路径）
            self.selected_directory.set(filepath)
            self._scanning = True
            self._importing = True
            scan_mode = self.operation_mode.get()
            scan_skip_with_date = self.skip_files_with_date.get()
            scan_skip_existing = self.skip_existing.get()
            # 立即清空旧预览：导入可能耗时数十秒，期间继续显示上一次列表会
            # 被误认为本次导入的数据；files_to_process 保留供失败时恢复预览
            self._clear_preview_for_import()
            self.status_var.set(_("正在导入扫描结果..."))
            self.progress_var.set(0)
            self._set_ui_processing_state(True)
            self._append_log(_("正在导入扫描结果...") + "\n")
            thread = threading.Thread(
                target=self._import_scan_result_thread,
                args=(filepath, scan_mode, scan_skip_with_date,
                      scan_skip_existing, True),
                daemon=True)
            self.app.register_thread(thread)
            thread.start()
        except Exception:
            self._scanning = False
            self._importing = False
            self.app.release_processing()
            try:
                self._restore_preview_after_failed_import()
            except Exception:
                log_exc()
            self._set_ui_processing_state(False)
            raise
        return True

    def _route_scan_result_to_geo(self, filepath):
        """把地理位置页 .igtscan 自动转发到地理页并启动导入（主线程执行）。

        返回三态：'started'（目标已启动导入）、'handled'（目标正忙/拒绝，已给出
        明确提示，无需再弹适用说明）、'fallback'（目标页缺失或切换异常，由调用方
        回退展示「该文件适用于哪个标签页」说明）。绝不因转发失败覆盖目标路径栏。
        """
        target_tab = getattr(self.app, 'geo_tab', None)
        if target_tab is None:
            return 'fallback'

        def _warn(title, text):
            # 忙提示弹窗自身异常不改变 busy/'handled' 语义，避免误报格式归属
            try:
                messagebox.showwarning(title, text)
            except Exception:
                log_exc()

        is_running = getattr(target_tab, 'is_thread_running', None)
        if callable(is_running) and is_running():
            _warn(_("处理中"), _("请等待当前任务完成"))
            return 'handled'
        # 全局锁可能被导出 worker 等不设 current_thread 的任务持有：
        # 在切标签页前先检查，避免切过去后才被目标 acquire_processing 拒绝
        app_lock = getattr(self.app, 'lock', None)
        if app_lock is not None:
            with app_lock:
                lock_busy = bool(getattr(self.app, 'is_processing', False))
        else:
            lock_busy = bool(getattr(self.app, 'is_processing', False))
        if lock_busy:
            _warn(_("警告"), _("其他任务正在处理中，请等待完成"))
            return 'handled'
        notebook = None
        try:
            notebook = getattr(self.app, 'notebook', None)
            if notebook is not None:
                notebook.select(target_tab.frame)
            started = target_tab.start_scan_import(filepath)
            if started is False:
                # 目标内部守卫/全局锁拒绝并已给出具体原因：保持目标路径栏不变，
                # 并恢复源标签页选择
                self._restore_route_source_tab(notebook)
                return 'handled'
            # 幂等路径回写仅兼容 Mock 替身；目标已启动后此处失败不回滚路由结果
            try:
                target_tab.geo_selected_directory.set(filepath)
            except Exception:
                log_exc()
            return 'started'
        except Exception:
            log_exc()
            self._restore_route_source_tab(notebook)
            return 'fallback'

    def _restore_route_source_tab(self, notebook):
        """跨页转发未成功启动时恢复源标签页选择，避免留在目标页却提示去目标页"""
        src_frame = getattr(self, 'frame', None)
        if notebook is None or src_frame is None:
            return
        try:
            notebook.select(src_frame)
        except Exception:
            log_exc()

    def _scan_busy_message(self):
        """_scanning 期间按钮拦截提示：导入中显示导入文案而非「正在扫描中」"""
        if getattr(self, '_importing', False):
            return _("正在导入扫描结果...")
        return _("正在扫描中，请等待扫描完成")

    def _update_import_progress(self, done_dirs, total_dirs):
        """主线程更新导入目录索引构建进度（后台慢速 listdir 循环节流投递）"""
        pct = (done_dirs / total_dirs * 100) if total_dirs else 100.0
        self.progress_var.set(pct)
        self.status_var.set(
            _("正在导入扫描结果...") + f" {done_dirs}/{total_dirs}")

    def _clear_preview_for_import(self):
        """导入开始即清空预览树显示，避免长耗时导入期间继续展示旧列表。

        仅清空树及行索引，不改动 files_to_process / 目录索引 / 来源目录；
        导入失败时由 _restore_preview_after_failed_import 重建原预览。
        """
        self._import_preview_cleared = False
        tree = getattr(self, 'date_tree', None)
        if tree is None:
            return
        try:
            children = tree.get_children()
            if children:
                tree.delete(*children)
                self._import_preview_cleared = True
                self._date_row_index = {}
        except Exception:
            log_exc()

    def _restore_preview_after_failed_import(self):
        """导入未应用结果时恢复被 _clear_preview_for_import 清空的预览"""
        if not getattr(self, '_import_preview_cleared', False):
            return
        self._import_preview_cleared = False
        try:
            if getattr(self, 'files_to_process', None):
                self._update_preview()
            else:
                self._date_row_index = {}
        except Exception:
            log_exc()

    def _sync_imported_scan_options(self, mode=None, skip_with_date=None,
                                    skip_existing=None, rename_prefix=None,
                                    rename_suffix=None):
        """主线程：把界面模式/跳过选项/重命名前后缀恢复为 .igtscan 记录的原值。

        旧版 .igtscan 未保存这些字段时传 None，对应项保持当前界面设置不变。
        仅在模式真正变化时刷新模式相关布局/列可见性；预览由随后的
        _apply_import_results 一次性重建。
        """
        mode_changed = False
        op_var = getattr(self, 'operation_mode', None)
        if (mode in ('change_date', 'rename_file') and op_var is not None
                and hasattr(op_var, 'get') and hasattr(op_var, 'set')):
            try:
                if op_var.get() != mode:
                    op_var.set(mode)
                    mode_changed = True
            except Exception:
                log_exc()
            if mode_changed or getattr(self, '_applied_mode', None) != mode:
                self._applied_mode = mode
        for attr, val in (('skip_files_with_date', skip_with_date),
                          ('skip_existing', skip_existing)):
            if not isinstance(val, bool):
                continue
            var = getattr(self, attr, None)
            if var is not None and hasattr(var, 'set'):
                try:
                    var.set(val)
                except Exception:
                    log_exc()
        params_changed = False
        for attr, val in (('rename_prefix', rename_prefix),
                          ('rename_suffix', rename_suffix)):
            if not isinstance(val, str):
                continue
            var = getattr(self, attr, None)
            if var is not None and hasattr(var, 'get') and hasattr(var, 'set'):
                try:
                    if var.get() != val:
                        var.set(val)
                        params_changed = True
                except Exception:
                    log_exc()
        if params_changed:
            # 变量 trace 会延迟调度 _refresh_new_filenames；导入结果即将由
            # _apply_import_results 一次性重建预览，取消该延迟刷新避免重复遍历
            after_id = getattr(self, '_rename_after_id', None)
            root = getattr(self.app, 'root', None)
            if after_id is not None and root is not None:
                try:
                    root.after_cancel(after_id)
                except Exception:
                    pass
            try:
                self._rename_after_id = None
            except Exception:
                pass
        if mode_changed:
            apply_ui = getattr(self, '_apply_mode_ui', None)
            if callable(apply_ui):
                try:
                    apply_ui()
                except Exception:
                    log_exc()

    def _apply_import_results(self, rows, dir_entries, source_folder,
                              status_msg, summary):
        """主线程单次回调原子应用导入结果（列表、目录索引、来源目录、预览）"""
        self._import_preview_cleared = False
        self.files_to_process = rows
        self._dir_entries_cache = dir_entries
        provisional = getattr(dir_entries, 'provisional_dirs', None)
        self._provisional_dir_entries = (
            set(provisional) if provisional else set())
        self._pending_preview_dir_entries = None
        self._last_scan_folder = source_folder
        self._update_preview()
        self.status_var.set(status_msg)
        self.progress_var.set(100)
        self._append_log(summary)

    def _fail_import_scan(self, reason):
        """主线程统一提示导入失败（保留原列表与目录索引并恢复原预览）"""
        self._restore_preview_after_failed_import()
        self.status_var.set(_("失败: ") + reason)
        messagebox.showerror(
            _("错误"), _("导入扫描结果时出错: ") + reason)

    def _finish_scan_import_ui(self):
        """主线程收尾：先复位忙碌标志再恢复控件，后续回调释放全局互斥锁"""
        self._scanning = False
        self._importing = False
        self._set_ui_processing_state(False)

    def _import_scan_result_thread(self, filepath, scan_mode,
                                   scan_skip_with_date, scan_skip_existing,
                                   infer_legacy=False):
        """后台读取 .igtscan 并在内存构表，主线程单次回调原子替换并刷新预览。

        不逐媒体文件 stat、读 EXIF，也不枚举原扫描目录（仅当原目录已不存在、
        做路径重定位匹配时读取候选新目录）：仅解析 JSON 并在内存
        中按记录文件名构造目录索引（导入耗时与文件是否位于慢速 SMB 网络盘
        无关，与地理页导入一致）。目录索引条目仅来自扫描记录，不含 .xmp/非
        媒体文件/子目录，且可能是导出后磁盘变化的旧快照：这些目录登记在
        _provisional_dir_entries 中，只用于预览名称去重（O(1) 内存查表），
        实际重命名仍由 worker 实时防冲突并重试 _001，侧车移动也不会因缺
        索引被误跳过。若本会话已有真实 listdir 得到的持久索引则直接复用。
        若 .igtscan 保存了导出时的操作模式/跳过选项/重命名前后缀，则按导出时
        设置重算状态并在应用前先同步界面控件，使导入显示与导出结果一致。
        worker 线程不直接改写 self 的列表/索引/UI 标志，失败时保留原数据。
        """
        try:
            if getattr(self.app, '_closing', False):
                return
            records, meta = load_date_scan_result(filepath)
            source_folder = meta.get('source_folder') or ''
            # 恢复导出时记录的模式/选项（旧文件缺省为 None，沿用当前界面值）
            saved_mode = meta.get('operation_mode')
            saved_swd = meta.get('skip_files_with_date')
            saved_sse = meta.get('skip_existing')
            saved_prefix = meta.get('rename_prefix')
            saved_suffix = meta.get('rename_suffix')
            has_saved_opts = (
                saved_mode is not None or isinstance(saved_swd, bool)
                or isinstance(saved_sse, bool)
                or isinstance(saved_prefix, str)
                or isinstance(saved_suffix, str))
            if not has_saved_opts and infer_legacy:
                # 旧版 .igtscan 无设置字段：由逐文件 status/日期推断导出时的
                # 模式与跳过选项，避免默认「更改拍摄日期」模式下导入重命名
                # 扫描结果时全部误显示为「无需更改日期」
                inferred = infer_date_scan_options(records)
                saved_mode = inferred.get('operation_mode')
                saved_swd = inferred.get('skip_files_with_date')
                saved_sse = inferred.get('skip_existing')
                has_saved_opts = (
                    saved_mode is not None or isinstance(saved_swd, bool)
                    or isinstance(saved_sse, bool))
            eff_mode = (saved_mode if saved_mode in ('change_date', 'rename_file')
                        else scan_mode)
            eff_swd = (saved_swd if isinstance(saved_swd, bool)
                       else scan_skip_with_date)
            eff_sse = (saved_sse if isinstance(saved_sse, bool)
                       else scan_skip_existing)
            resolved_paths, loc_info = relocate_scan_result_paths(
                [r['path'] for r in records], source_folder, filepath)
            parent_dirs = set()
            # 仅用记录里的文件名在内存中构造临时目录索引，完全不访问磁盘：
            # 导入快慢不再受目录数量/网络盘 listdir 延迟影响
            provisional_entries = {}
            rows = []
            for rec_idx, rec in enumerate(records):
                path = resolved_paths[rec_idx]
                filename = rec['filename']
                original_date = rec['original_date']
                new_date = rec['new_date']
                parent_dir = os.path.dirname(path)
                if parent_dir:
                    parent_dirs.add(parent_dir)
                    entry = provisional_entries.get(parent_dir)
                    if entry is None:
                        entry = (set(), set())
                        provisional_entries[parent_dir] = entry
                    if filename:
                        entry[0].add(filename)
                        entry[1].add(str(filename).lower())

                manual_edit = bool(rec.get('manual_edit_date'))
                manual_ren = bool(rec.get('manual_rename'))
                saved_status = rec.get('status')
                if saved_status in (FileStatus.MANUALLY_RENAMED,
                                    FileStatus.MANUALLY_EDITED):
                    # 兼容状态枚举在但布尔标志缺失的旧数据
                    manual_ren = manual_ren or saved_status == FileStatus.MANUALLY_RENAMED
                    manual_edit = manual_edit or saved_status == FileStatus.MANUALLY_EDITED

                if rec.get('scan_error'):
                    # 扫描阶段读取失败的占位记录保持 FAILED，不按模式降级
                    status = FileStatus.FAILED
                elif manual_ren:
                    status = (saved_status if isinstance(saved_status, FileStatus)
                              else FileStatus.MANUALLY_RENAMED)
                elif manual_edit:
                    status = (saved_status if isinstance(saved_status, FileStatus)
                              else FileStatus.MANUALLY_EDITED)
                else:
                    existing = _parse_original_date_dt(original_date)
                    if eff_mode == "change_date":
                        status = _classify_change_date(
                            existing, bool(new_date), eff_sse)
                    else:
                        if (eff_swd
                                and parse_datetime_from_filename(filename)):
                            status = FileStatus.SKIPPED
                        elif existing is None or existing == datetime.min:
                            status = FileStatus.SKIPPED
                        else:
                            status = FileStatus.PENDING_RENAME

                fi = {
                    'path': path,
                    'filename': filename,
                    'original_date': original_date,
                    'new_date': new_date,
                    'status': status,
                    'file_size': rec.get('file_size'),
                }
                if manual_edit:
                    fi['manual_edit_date'] = True
                if manual_ren:
                    fi['manual_rename'] = True
                if rec.get('scan_error'):
                    fi['scan_error'] = True
                    fi['status_detail'] = rec.get('status_detail', '')
                rows.append(fi)

            # 目录索引：优先复用本会话已由真实 listdir/扫描遍历得到的持久
            # 索引（条目完整）；没有的目录以记录文件名临时索引兜底并登记为
            # provisional（不向磁盘 listdir，保证导入与地理页一样快）。
            dir_entries = {}
            provisional_dirs = set()
            existing_cache = getattr(self, '_dir_entries_cache', None) or {}
            old_provisional = getattr(self, '_provisional_dir_entries', None)
            old_provisional = set(old_provisional) if old_provisional else set()
            for _d in sorted(parent_dirs):
                cached = existing_cache.get(_d)
                if cached is not None and _d not in old_provisional:
                    try:
                        _exact, _lower = cached
                        dir_entries[_d] = (set(_exact), set(_lower))
                        continue
                    except (TypeError, ValueError):
                        pass
                prov = provisional_entries.get(_d)
                if prov is None:
                    prov = (set(), set())
                dir_entries[_d] = (set(prov[0]), set(prov[1]))
                provisional_dirs.add(_d)
            dir_entries = _ImportedDirEntries(
                dir_entries, provisional_dirs=provisional_dirs)

            effective_source = (loc_info.get('new_root')
                                if loc_info.get('rebased_count') else source_folder)
            total = len(rows)
            status_msg = (
                _("导入完成: ") + str(total) + _(" 个文件"))
            summary = _("===== 扫描结果导入摘要 =====") + "\n"
            summary += _("来源文件") + ": " + os.path.basename(filepath) + "\n"
            if source_folder:
                summary += _("原扫描文件夹") + ": " + source_folder + "\n"
            if saved_mode is not None:
                mode_label = (_("更改拍摄日期") if eff_mode == "change_date"
                              else _("重命名文件"))
                summary += _("操作模式") + ": " + mode_label + "\n"
            summary += _("导入完成: ") + str(total) + _(" 个文件") + "\n\n"
            summary += format_relocation_notice(loc_info)

            if getattr(self.app, '_closing', False):
                return
            if has_saved_opts:
                # 先于结果应用投递：队列 FIFO 保证主线程先同步模式/选项再刷新预览
                self.app.post_to_ui(
                    lambda m=eff_mode, swd=eff_swd, sse=eff_sse,
                    rp=saved_prefix, rs=saved_suffix:
                    self._sync_imported_scan_options(m, swd, sse, rp, rs))
            self.app.post_to_ui(
                lambda r=rows, de=dir_entries, sf=effective_source, sm=status_msg,
                s=summary: self._apply_import_results(r, de, sf, sm, s))
        except Exception as e:
            log_exc()
            reason = format_write_error(e, filepath, action='read')
            if not getattr(self.app, '_closing', False):
                self.app.post_to_ui(lambda r=reason: self._fail_import_scan(r))
        finally:
            if not getattr(self.app, '_closing', False):
                # 先投递解锁回调（复位 _scanning/_importing 并恢复控件），
                # 与 _scan_thread 一致在队列末尾释放全局处理互斥锁
                self.app.post_to_ui(self._finish_scan_import_ui)
                self.app.post_to_ui(self.app.release_processing)

    def _scan_thread(self, folder, scan_mode, scan_skip_with_date,
                     scan_skip_existing=True):
        self._last_scan_folder = folder
        # 强制退出时不再启动/继续扫描，避免向已关闭的线程池提交任务
        if getattr(self.app, '_closing', False):
            return
        try:
            self.app.post_to_ui(lambda: self.status_var.set(_("正在扫描文件...")))
            self.app.post_to_ui(lambda: self.progress_var.set(0))

            # 第一阶段：先完整收集文件列表，确定总文件数，
            # 避免边遍历边处理时总数未定导致进度条来回跳动
            all_files = []
            # 重命名模式预览需要知道目标文件名是否已存在：在 os.walk 阶段
            # 顺手记录含媒体文件目录的完整文件名清单，主线程用集合 O(1)
            # 查询，避免对每个候选目标名做一次网络盘 stat 导致界面冻结
            dir_entries = {}
            # onerror 跳过无法访问的目录，避免一个无权限子目录中断整个扫描；
            # 累计无法访问的目录数并在扫描结束时汇总告警（不再静默吞掉）
            walk_errors = [0]

            def _on_walk_error(exc):
                walk_errors[0] += 1

            for r, dirs, fs in os.walk(folder, onerror=_on_walk_error):
                if getattr(self.app, '_closing', False):
                    return
                # 跳过隐藏子目录（.Trashes/.Spotlight-V100 等系统目录）：
                # 其中普通命名的照片不应被纳入扫描与后续写入
                child_dirs = list(dirs)
                dirs[:] = [d for d in dirs if not d.startswith('.')]
                has_media = False
                for f in fs:
                    # 日期处理入口按需求纳入残留的 .igt_bak_* 写前备份（便于通过
                    # 改日期/重命名找回并恢复为正常可见文件）；其它隐藏文件
                    # （._ AppleDouble、.DS_Store、.igt_tmp_* 等）仍跳过。
                    # 隐藏子目录仍不进入；地理页「提取图像信息」保持排除全部备份。
                    if f.startswith('.') and not f.startswith('.igt_bak_'):
                        continue
                    ext = os.path.splitext(f)[1].lower()
                    if ext not in ALL_MEDIA_EXTENSIONS:
                        continue
                    fp = os.path.join(r, f)
                    # 仍处于延迟恢复保护中的备份是还原原照片的唯一原始副本，
                    # 不纳入日期扫描列表，避免被改写或改名导致无法恢复
                    if is_protected_backup_path(fp):
                        continue
                    all_files.append(fp)
                    has_media = True
                if has_media:
                    # 含该目录下全部条目（文件 + 子目录）：目标名与任意
                    # 已有文件或同名目录冲突都要规避
                    dir_entries[r] = _make_dir_entries(
                        list(fs) + child_dirs)
            total = len(all_files)

            results = []
            error_count = 0
            try:
                pool_cm = io_pool()
            except IoPoolShutdownError:
                # 退出阶段共享线程池已关闭：静默结束扫描，不写 ERROR traceback
                return
            with pool_cm as pool:
                # 分块提交任务，避免一次性持有全部路径/任务对象导致内存峰值
                pending = {}
                count = 0

                def _process_batch():
                    nonlocal count, error_count
                    for fut in as_completed(pending):
                        fp = pending.pop(fut, '')
                        try:
                            results.append(fut.result())
                        except Exception as e:
                            # 单文件提取失败不能静默丢弃：追加 FAILED 占位记录
                            # （状态列显示「失败: 原因」），并计入失败数在
                            # 状态栏/日志汇总，避免预览列表与目录不一致
                            log_exc()
                            error_count += 1
                            results.append({
                                'path': str(fp),
                                'filename': os.path.basename(str(fp)),
                                'original_date': None,
                                'new_date': None,
                                'status': FileStatus.FAILED,
                                'status_detail': format_write_error(e, str(fp)),
                                # 标记为扫描阶段失败的占位记录：不含日期信息，
                                # 后续模式切换/处理阶段不得将其降级或重新纳入处理
                                'scan_error': True,
                                'file_size': _safe_file_size(str(fp)),
                            })
                        count += 1
                        if count % 10 == 0 or count == total:
                            pct = count / total * 100 if total else 100
                            self.app.post_to_ui(lambda p=pct: self.progress_var.set(p))
                            self.app.post_to_ui(
                                lambda c=count, t=total: self.status_var.set(
                                    _("正在扫描文件... ") + str(c) + "/" + str(t)))

                def process_one(fp, mode=scan_mode, skip_with_date=scan_skip_with_date,
                                skip_existing=scan_skip_existing):
                    p = Path(fp)
                    parsed = parse_datetime_from_filename(p.name)
                    # 先只取 EXIF/QuickTime 元数据日期（不带文件系统兜底），
                    # 避免文件系统创建/修改时间把无 EXIF 日期的文件误标为已有日期
                    existing = get_existing_datetime(p, fallback_to_fs=False)
                    if existing is None and (
                            p.suffix.lower() not in PIE_SUPPORTED_EXTENSIONS
                            or jpeg_has_xmp(str(p))):
                        # 与处理阶段（date_processor.process_file）判定保持一致：
                        # RAW(CR3/RAF 等非 TIFF 系)/MKV/AVI 等 exifread/QuickTime
                        # 读不到日期的格式用 ExifTool 补读；含 XMP 的 JPEG 也补读
                        # （仅含 XMP 日期的 JPEG 不再漏读），普通 JPEG 不额外调用
                        # exif_utils 公开接口按 str 路径处理：传 str 避免
                        # Path 在常驻 ExifTool 池参数检查时抛 TypeError
                        existing = extract_media_datetime_exiftool(str(p))
                    if mode == "change_date":
                        status = _classify_change_date(
                            existing, parsed is not None, skip_existing)
                    else:
                        if existing is None or existing == datetime.min:
                            # 重命名模式：无元数据日期时回退文件系统创建/修改时间。
                            # 清空日期后的图像以 0001 哨兵回读（datetime.min），
                            # 清空后的视频/音频标签被删除回读 None，两者都属
                            # 「无有效拍摄日期」，统一回退，避免图像跳过而
                            # 视频/音频按文件系统日期被改名的行为不一致
                            existing = get_file_creation_datetime(p)
                            if existing is None:
                                try:
                                    existing = datetime.fromtimestamp(p.stat().st_mtime)
                                except (OSError, ValueError, OverflowError):
                                    existing = None
                        if not existing or existing == datetime.min:
                            status = FileStatus.SKIPPED
                        elif skip_with_date and parsed:
                            status = FileStatus.SKIPPED
                        else:
                            status = FileStatus.PENDING_RENAME

                    return {
                        'path': str(p),
                        'filename': p.name,
                        'original_date': existing.strftime('%Y-%m-%d %H:%M:%S') if existing and existing != datetime.min else None,
                        'new_date': parsed.strftime('%Y-%m-%d %H:%M:%S') if parsed else None,
                        'status': status,
                        'file_size': _safe_file_size(str(p)),
                    }

                for fp in all_files:
                    if getattr(self.app, '_closing', False):
                        return
                    try:
                        pending[pool.submit(process_one, fp)] = fp
                    except IoPoolShutdownError:
                        # 退出阶段线程池已关闭：静默结束扫描，不写 ERROR traceback
                        return
                    if len(pending) >= 500:
                        _process_batch()
                if pending:
                    _process_batch()

            # 预览阶段名称存在性索引：重命名模式下直接复用后台遍历时
            # 收集的目录文件名清单，避免主线程逐文件 stat（SMB 网络盘上
            # 每文件一次往返会把界面卡死数分钟）
            #
            # 同时写入持久目录索引：即使本次不是重命名模式扫描，或后续
            # 预览被反复重建（处理完成/切换模式/改前缀后缀/批量重命名），
            # 都无需再向网络盘同步 listdir。集合做副本隔离，索引只由本类
            # 改名结果/重扫更新。
            try:
                self._dir_entries_cache = {
                    _d: (set(_entry[0]), set(_entry[1]))
                    for _d, _entry in dir_entries.items()
                }
            except Exception:
                self._dir_entries_cache = {}
            # 真实遍历得到的完整索引：清除导入时由记录构造的 provisional 标记
            self._provisional_dir_entries = set()
            self._pending_preview_dir_entries = (
                dir_entries if scan_mode == "rename_file" else None)
            self.app.post_to_ui(lambda r=results: setattr(self, 'files_to_process', r))
            self.app.post_to_ui(self._update_preview)
            if error_count:
                # 分隔符跟随界面语言：中文用全角逗号，其它语言用半角逗号+空格，
                # 避免英文/法文等界面混入中文标点
                sep = _punct("，", ", ")
                self.app.post_to_ui(
                    lambda r=results, n=error_count, sep=sep: self.status_var.set(
                        _("扫描完成，找到 ") + str(len(r)) + _(" 个文件")
                        + sep + str(n) + _(" 个文件读取失败，详见日志")))
            else:
                self.app.post_to_ui(
                    lambda r=results: self.status_var.set(
                        _("扫描完成，找到 ") + str(len(r)) + _(" 个文件")))
            self.app.post_to_ui(lambda: self.progress_var.set(100))
            if error_count:
                self.app.post_to_ui(
                    lambda r=results, n=error_count: self._append_log(
                        _("扫描完成，共找到 ") + str(len(r)) + _(" 个文件\n")
                        + str(n) + _(" 个文件读取失败，详见日志") + "\n"))
            else:
                self.app.post_to_ui(lambda r=results: self._append_log(
                    _("扫描完成，共找到 ") + str(len(r)) + _(" 个文件\n")))
            if walk_errors[0]:
                # 无法访问的目录被跳过时给出可见告警（文件日志 + 界面日志）
                warn_msg = _("扫描时无法访问 {0} 个目录，已跳过").format(
                    walk_errors[0])
                log_warning(warn_msg)
                self.app.post_to_ui(
                    lambda m=warn_msg: self._append_log(m + "\n"))
        except Exception:
            log_exc()
            self.app.post_to_ui(
                lambda: self.status_var.set(_("扫描失败")))
            self.app.post_to_ui(
                lambda: self._append_log(_("扫描失败\n")))
        finally:
            # 强制退出阶段跳过 UI 回调与目录清理调度（线程池可能已关闭）
            if not getattr(self.app, '_closing', False):
                # 先投递解锁回调再安排目录清理：cleanup 调度会对目录做
                # isdir/realpath（SMB 上可能耗时数秒），不能拖住界面解锁
                self.app.post_to_ui(lambda: setattr(self, '_scanning', False))
                self.app.post_to_ui(lambda: self._set_ui_processing_state(False))
                self.app.post_to_ui(self.app.release_processing)
                # 日期页把非保护 .igt_bak_* 纳入恢复候选：清理残留临时文件，
                # 但绝不自动删除刚列出给用户恢复的备份文件
                schedule_folder_cleanup(folder, keep_backup_files=True)

    def _compute_new_filename_display(self, fi):
        """计算重命名模式预览「新文件名」列显示文本（含同名预留）

        与 _update_preview 的显示逻辑一致，供「新文件名」排序预计算与
        预览刷新共用，避免排序键与显示文本不一致。
        """
        if fi.get('scan_error'):
            # 扫描阶段读取失败：文件没有可用日期，不能显示「无拍摄日期」
            # （会与真正无拍摄日期的文件混淆），使用语言无关占位符
            return '—'
        # 复用扫描时缓存的 original_date，避免主线程逐文件重读 EXIF 卡顿
        cached = fi.get('original_date')
        existing = self._cached_original_dt(fi) if cached else None
        if fi.get('status') == FileStatus.SKIPPED:
            if not existing or existing == datetime.min:
                return _('无拍摄日期')
            return _('原文件名有日期')
        if fi.get('status') == FileStatus.RENAMED and fi.get('filename'):
            # 已实际落盘的重命名：直接展示真实新文件名（fi['path']/filename
            # 已是改名后的值），避免按新路径重新 _gen_new_name 得到
            # 「与原文件名相同」或与磁盘不一致的候选编号名
            return fi['filename']
        if existing and existing != datetime.min:
            new_name = self._gen_new_name(fi.get('path', ''), existing, fi,
                                          exists_cache=self._name_exists_cache)
            if new_name is None:
                if fi.get('manual_rename'):
                    return _('已手动重命名')
                return _('与原文件名相同')
            return new_name
        return _('无拍摄日期')

    def _update_preview(self):
        # 批量删除所有行，避免每个 item 一次 Tcl 往返
        children = self.date_tree.get_children()
        if children:
            self.date_tree.delete(*children)

        # 本预览周期内复用候选目标名的存在性判断，避免主线程逐行重复 stat。
        # 以扫描阶段收集的持久目录索引为底（复制集合，本轮登记的预留名
        # 不污染持久索引），每次预览重建都不再需要向网络盘 listdir。
        rename_mode = self.operation_mode.get() == "rename_file"
        # 扫描阶段后台线程顺手收集的目录文件名清单（一次性消费）：
        # 重命名模式直接并入持久目录索引，主线程零 stat；后续刷新
        # （处理完成/切换模式/改前缀后缀）直接复用持久索引
        pending_entries = getattr(self, '_pending_preview_dir_entries', None)
        if pending_entries is not None:
            self._pending_preview_dir_entries = None
            if rename_mode:
                store = getattr(self, '_dir_entries_cache', None)
                if store is None:
                    store = {}
                    self._dir_entries_cache = store
                for _d, _entry in pending_entries.items():
                    if _d not in store:
                        store[_d] = _entry
        self._name_exists_cache = self._new_name_cache()
        no_date = '9999-12-31 23:59:59'
        sort_col = getattr(self, 'date_sort_column', None)
        # 当前模式下隐藏的列不参与排序（与 _sort_tree 对隐藏列保持原序的
        # 语义一致）：防止残留的隐藏列排序状态继续重排预览
        if sort_col == '新文件名' and not rename_mode:
            sort_col = None
        elif sort_col == '文件名日期' and rename_mode:
            sort_col = None
        # 「新文件名」排序需先按预览原顺序预计算显示名（含同名预留），
        # 排序后插入时直接复用；否则 key 函数与插入循环各调用一次
        # _gen_new_name 会把同名预留登记两次，导致 _001 后缀错位
        new_filename_map = None
        if rename_mode and sort_col == '新文件名':
            new_filename_map = {id(fi): self._compute_new_filename_display(fi)
                                for fi in self.files_to_process}
        if sort_col == '文件名':
            sorted_files = sorted(
                self.files_to_process,
                key=lambda x: str(x.get('filename', '')).lower(),
                reverse=self.date_sort_reverse)
        elif sort_col == '状态':
            sorted_files = sorted(
                self.files_to_process,
                key=lambda x: status_sort_key(x.get('status')),
                reverse=self.date_sort_reverse)
        elif sort_col == '类型':
            sorted_files = sorted(
                self.files_to_process,
                key=lambda x: _file_type_text(x.get('filename', '')).lower(),
                reverse=self.date_sort_reverse)
        elif sort_col == '文件大小':
            sorted_files = sorted(
                self.files_to_process,
                key=lambda x: _file_size_sort_key(x.get('file_size')),
                reverse=self.date_sort_reverse)
        elif sort_col == '文件名日期':
            sorted_files = sorted(
                self.files_to_process,
                key=_new_date_sort_text,
                reverse=self.date_sort_reverse)
        elif sort_col == '新文件名' and rename_mode:
            sorted_files = sorted(
                self.files_to_process,
                key=lambda x: str(new_filename_map.get(id(x), '')).lower(),
                reverse=self.date_sort_reverse)
        else:
            # 默认按拍摄日期升序；用户点了表头排序后保持其列与方向，
            # 不再被预览刷新无条件打回日期序
            key = (lambda x: x.get('original_date') if x.get('original_date') is not None else no_date)
            if sort_col == '文件拍摄日期':
                sorted_files = sorted(self.files_to_process, key=key,
                                      reverse=self.date_sort_reverse)
            else:
                sorted_files = sorted(self.files_to_process, key=key)

        row_index = {}
        for i, fi in enumerate(sorted_files, start=1):
            filename = fi.get('filename', '')
            orig_date = fi.get('original_date') or _('无')
            new_date = fi.get('new_date') if fi.get('new_date') else _('无法解析')
            if fi.get('scan_error'):
                # 扫描阶段读取失败：没有可用日期，列内显示占位符而不是
                # 「无法解析」（那是文件名日期解析失败的正常文案，会混淆）
                new_date = '—'
            st = fi.get('status')
            new_filename = ''

            if rename_mode:
                if new_filename_map is not None:
                    new_filename = new_filename_map.get(id(fi), '')
                else:
                    new_filename = self._compute_new_filename_display(fi)

            display_status = status_text(st, fi.get('status_detail', ''))
            file_type = _file_type_text(filename)
            file_size = _file_size_text(fi.get('file_size'))
            if rename_mode:
                item_id = self.date_tree.insert('', tk.END, values=(
                    str(i), filename, orig_date, '', new_filename, display_status,
                    file_type, file_size, str(fi.get('path', ''))))
            else:
                item_id = self.date_tree.insert('', tk.END, values=(
                    str(i), filename, orig_date, new_date, '', display_status,
                    file_type, file_size, str(fi.get('path', ''))))
            fi['_tree_id'] = item_id
            row_index[str(fi.get('path', ''))] = item_id
        self._date_row_index = row_index

    def _update_preview_row(self, fi):
        item_id = fi.get('_tree_id')
        if not item_id or not self.date_tree.exists(item_id):
            return
        filename = fi.get('filename', '')
        orig_date = fi.get('original_date') or _('无')
        new_date = fi.get('new_date') if fi.get('new_date') else _('无法解析')
        st = fi.get('status')
        file_path = str(fi.get('path', ''))
        display_status = status_text(st, fi.get('status_detail', ''))
        file_type = _file_type_text(filename)
        file_size = _file_size_text(fi.get('file_size'))
        if self.operation_mode.get() == "rename_file":
            new_fn = fi.get('_new_filename_display', '')
            self.date_tree.item(item_id, values=(
                '', filename, orig_date, '', new_fn, display_status, file_type,
                file_size, file_path))
        else:
            self.date_tree.item(item_id, values=(
                '', filename, orig_date, new_date, '', display_status, file_type,
                file_size, file_path))
        seq = self.date_tree.index(item_id) + 1
        values = list(self.date_tree.item(item_id, 'values'))
        values[0] = seq
        self.date_tree.item(item_id, values=tuple(values))
        # 行内容（含隐藏路径列）已刷新：同步索引，路径变化时旧键在查找校验时淘汰
        row_index = getattr(self, '_date_row_index', None)
        if isinstance(row_index, dict):
            row_index[file_path] = item_id

    def _refresh_new_filenames(self):
        if self.operation_mode.get() != "rename_file":
            return
        # 处理期间 worker 对磁盘进行重命名，此时重算预览既卡主线程又与 worker 快照不一致
        if getattr(self, '_processing', False):
            return
        # 扫描进行中 files_to_process 尚未就绪，跳过避免重复工作
        if getattr(self, '_scanning', False) or not self.files_to_process:
            return
        # 本刷新周期内复用候选目标名的存在性判断（优先复用持久目录索引）
        self._name_exists_cache = self._new_name_cache()
        for fi in self.files_to_process:
            item_id = fi.get('_tree_id')
            if not item_id or not self.date_tree.exists(item_id):
                continue
            st = fi.get('status')
            no_date = fi.get('original_date') is None
            if st == FileStatus.SKIPPED:
                new_fn = _('原文件名有日期') if not no_date else _('无拍摄日期')
            elif fi.get('scan_error'):
                # 与 _update_preview 一致：扫描失败记录不显示「无拍摄日期」
                new_fn = '—'
            elif no_date:
                new_fn = _('无拍摄日期')
            else:
                dt = self._cached_original_dt(fi)
                if dt is None:
                    new_fn = _('无拍摄日期')
                else:
                    fp = fi.get('path', '')
                    new_name = self._gen_new_name(fp, dt, fi,
                                                  exists_cache=self._name_exists_cache)
                    if new_name is None:
                        new_fn = _('已手动重命名') if fi.get('manual_rename') else _('与原文件名相同')
                    else:
                        new_fn = new_name
            values = list(self.date_tree.item(item_id, 'values'))
            if len(values) >= 6:
                values[4] = new_fn
                self.date_tree.item(item_id, values=tuple(values))

    def _gen_new_name(self, original_path, date_to_use, file_info=None,
                       prefix=None, suffix=None, exists_cache=None):
        if file_info and file_info.get('manual_rename'):
            return None
        ext = os.path.splitext(original_path)[1]
        orig_name = os.path.basename(original_path)
        base_dir = os.path.dirname(original_path)

        date_str = date_to_use.strftime('%Y-%m-%d_%H-%M-%S')
        if prefix is None:
            prefix = self.rename_prefix.get()
        if suffix is None:
            suffix = self.rename_suffix.get()
        base_new_name = f"{prefix}{date_str}{suffix}{ext}"
        # 与单文件手动重命名共用同一套平台命名校验：Windows 非法字符 /
        # 结尾空格点 / 保留设备名等直接判为不可用，不再等到 rename 失败
        # 才报通用系统错误
        if _validate_new_filename(base_new_name):
            return None

        if base_new_name == orig_name:
            return None

        if not self._path_exists(os.path.join(base_dir, base_new_name), exists_cache):
            self._reserve_target_name(
                os.path.join(base_dir, base_new_name), exists_cache)
            return base_new_name

        counter = 1
        while counter < 10000:
            candidate = f"{prefix}{date_str}{suffix}_{counter:03d}{ext}"
            if candidate == orig_name:
                return None
            if not self._path_exists(os.path.join(base_dir, candidate), exists_cache):
                self._reserve_target_name(
                    os.path.join(base_dir, candidate), exists_cache)
                return candidate
            counter += 1
        return None

    def _new_name_cache(self):
        """构建一轮预览/批量操作用的工作存在性缓存。

        以持久目录索引 ``_dir_entries_cache``（扫描阶段收集、本程序改名
        后同步更新）为底，逐目录复制文件名集合：调用方 ``_reserve_target_name``
        会修改集合，不能污染持久索引。返回的键为 ``_dir_entries_key(dir)``，
        与 ``_path_exists``/``_reserve_target_name`` 约定一致。
        """
        cache = {}
        store = getattr(self, '_dir_entries_cache', None)
        if not store:
            return cache
        for _d, _entry in list(store.items()):
            try:
                _exact, _lower = _entry
            except (TypeError, ValueError):
                continue
            cache[_dir_entries_key(_d)] = (set(_exact), set(_lower))
        return cache

    def _update_dir_index_after_rename(self, old_path, new_path):
        """改名成功后同步持久目录索引：移除旧名、登记新名。

        索引与磁盘保持一致后，下一次预览/批量预检无需再对目录 listdir。
        """
        store = getattr(self, '_dir_entries_cache', None)
        if not store:
            return
        try:
            old_dir, old_name = os.path.split(old_path)
            new_dir, new_name = os.path.split(new_path)
        except (TypeError, ValueError):
            return
        old_entry = store.get(old_dir)
        if old_entry is not None:
            try:
                old_entry[0].discard(old_name)
                old_entry[1].discard(old_name.lower())
            except Exception:
                pass
        new_entry = store.get(new_dir)
        if new_entry is not None:
            try:
                new_entry[0].add(new_name)
                new_entry[1].add(new_name.lower())
            except Exception:
                pass

    def _path_exists(self, path, cache):
        """带目录索引缓存的路径存在性判断（预览阶段零 listdir 契约）。

        - cache 为 None（worker 实时判断）：直接用 os.path.exists 实时查磁盘。
        - 主线程预览经 _new_name_cache() 预填 cache：目录键已存在于 cache 时
          （含导入产生的 provisional 预填索引）只做 O(1) 内存集合查询，绝不
          listdir/stat 网络盘；对快照外磁盘文件可能返回 False（预览名可能与
          最终落盘名差一个 _001 后缀），实际重命名由 worker 实时 no-clobber
          与 _001 重试兜底，provisional 标记也不会因此清除（避免漏迁 .xmp）。
        - 仅当调用方传入未含该目录键的 cache 时，才做一次 os.listdir 填充
          持久索引并清除该目录的 provisional 标记。
        """
        if cache is None:
            return os.path.exists(path)
        if path in cache:
            return bool(cache[path])
        parent, name = os.path.split(path)
        dir_key = _dir_entries_key(parent)
        entry = cache.get(dir_key)
        if entry is None:
            try:
                entry = _make_dir_entries(os.listdir(parent))
            except OSError:
                # 目录无法列举（权限/网络异常）：退回单次 stat 保持旧语义
                exists = os.path.exists(path)
                cache[path] = exists
                return exists
            cache[dir_key] = entry
            # 同步写入持久目录索引（独立副本，避免被本轮预留名污染），
            # 让后续预览/批量重命名/模式切换不必再次 listdir 网络盘
            store = getattr(self, '_dir_entries_cache', None)
            if store is None:
                store = {}
                self._dir_entries_cache = store
            store[parent] = (set(entry[0]), set(entry[1]))
            # 真实 listdir 结果已覆盖该目录：不再视为 provisional 残缺索引
            prov = getattr(self, '_provisional_dir_entries', None)
            if prov:
                prov.discard(parent)
        exact, lower = entry
        ci = _dir_entries_case_insensitive(parent, exact, cache)
        exists = name in exact or (ci and name.lower() in lower)
        cache[path] = exists
        return exists

    def _reserve_target_name(self, path, cache):
        """预览阶段把即将生成的目标名登记进缓存。

        同一目录多个文件生成同一目标名时（例如同秒拍摄），后者应显示
        _001 后缀而不是与前者重名；仅影响预览，实际写入仍由 worker
        在磁盘上实时判重。
        """
        if cache is None:
            return
        cache[path] = True
        parent, name = os.path.split(path)
        entry = cache.get(_dir_entries_key(parent))
        if entry is None:
            return
        exact, lower = entry
        exact.add(name)
        lower.add(name.lower())

    def _sort_tree(self, column):
        if column == '序号':
            return
        items = list(self.date_tree.get_children(''))
        if not items:
            return
        if self.date_sort_column == column:
            self.date_sort_reverse = not self.date_sort_reverse
        else:
            self.date_sort_reverse = False
            self.date_sort_column = column

        col_idx = _DATE_COL_IDS.index(column)

        # 预构建 _tree_id -> fi 映射（避免状态列对每个树行线性遍历 files_to_process O(n²)）
        tid_map = {fi.get('_tree_id'): fi for fi in self.files_to_process if fi.get('_tree_id')}

        # 每行排序键与显示值一次性预计算，避免 sort_key 中反复调用 tree.item()/strptime。
        # 'YYYY-MM-DD HH:MM:SS' 字符串可按字典序直接比较，无需解析为 datetime。
        no_date = '9999-12-31 23:59:59'
        key_map = {}
        values_map = {}
        selected = set(self.date_tree.selection())
        selected_paths = set()
        for item in items:
            values = self.date_tree.item(item, 'values')
            values_map[item] = values
            if item in selected:
                selected_path = _row_path(values)
                if selected_path:
                    selected_paths.add(selected_path)
            if column == '状态':
                fi = tid_map.get(item)
                key_map[item] = status_sort_key(fi.get('status')) if fi is not None else 999
            elif column == '文件拍摄日期':
                fi = tid_map.get(item)
                raw = fi.get('original_date') if fi is not None else None
                key_map[item] = raw if raw else no_date
            elif column == '文件大小':
                fi = tid_map.get(item)
                key_map[item] = _file_size_sort_key(
                    fi.get('file_size') if fi is not None else None)
            else:
                val = values[col_idx] if values and len(values) > col_idx else ""
                key_map[item] = val.lower() if isinstance(val, str) else str(val)

        items.sort(key=lambda it: key_map[it], reverse=self.date_sort_reverse)

        # 重建树而不是逐行 move：move 对每行一次 Tcl 往返，大列表时极慢。
        # 一次性删除全部行，再按排序结果顺序重建（序号在插入时直接写入，
        # 省掉原来第二遍读值改序号的遍历）。重建后 item id 全部变化，
        # 需同步更新各 fi['_tree_id']，保证双击/右键/增量刷新仍能定位。
        try:
            yview_frac = self.date_tree.yview()[0]
        except Exception:
            yview_frac = 0.0
        self.date_tree.delete(*items)
        new_ids = {}
        new_row_index = {}
        for i, item in enumerate(items):
            values = list(values_map.get(item) or [])
            if len(values) < _ROW_VALUE_COUNT:
                values = [str(i + 1)] + [''] * (_ROW_VALUE_COUNT - 1)
            else:
                values[0] = i + 1
            new_id = self.date_tree.insert('', tk.END, values=tuple(values))
            new_ids[item] = new_id
            new_row_index[str(values[_ROW_PATH_INDEX])] = new_id
            if values[_ROW_PATH_INDEX] in selected_paths:
                self.date_tree.selection_add(new_id)
        self._date_row_index = new_row_index
        for old_id, new_id in new_ids.items():
            fi = tid_map.get(old_id)
            if fi is not None:
                fi['_tree_id'] = new_id
        try:
            self.date_tree.yview_moveto(yview_frac)
        except Exception:
            pass
        self._update_sort_indicators()

    def _update_sort_indicators(self):
        """刷新表头排序指示；当前模式隐藏的列保持空白表头。

        隐藏列（width=0）由 _apply_mode_ui 设为 ' '，不能在此被覆盖为
        列名（否则隐藏列会显示文字并丢失空白占位）。
        """
        mode_var = getattr(self, 'operation_mode', None)
        mode = mode_var.get() if mode_var is not None and hasattr(mode_var, 'get') else None
        if mode == 'change_date':
            hidden_col = '新文件名'
        elif mode == 'rename_file':
            hidden_col = '文件名日期'
        else:
            hidden_col = None
        sort_col = getattr(self, 'date_sort_column', None)
        reverse = bool(getattr(self, 'date_sort_reverse', False))
        for cid in _DATE_COL_IDS:
            if cid == hidden_col:
                self.date_tree.heading(cid, text=' ')
                continue
            display = _(cid)
            if cid == sort_col:
                ind = " ↓" if reverse else " ↑"
                self.date_tree.heading(cid, text=display + ind)
            else:
                self.date_tree.heading(cid, text=display)

    def start_processing(self):
        if getattr(self, '_processing', False):
            messagebox.showwarning(_("警告"), _("正在处理中，请等待当前任务完成"))
            return
        if getattr(self, '_scanning', False):
            messagebox.showwarning(_("警告"), self._scan_busy_message())
            return
        if not self.files_to_process:
            messagebox.showwarning(_("警告"), _("请先扫描文件"))
            return
        # 全局互斥：地理页等其它任务进行中时禁止启动
        if not self.app.acquire_processing():
            messagebox.showwarning(_("警告"), _("其他任务正在处理中，请等待完成"))
            return
        try:
            self._processing = True
            self._stop_event = threading.Event()
            self._main_task_running = True
            dry_run = self.dry_run.get()
            operation_mode = self.operation_mode.get()
            skip_existing = self.skip_existing.get()
            rename_prefix_val = self.rename_prefix.get()
            rename_suffix_val = self.rename_suffix.get()
            self.date_renamer.dry_run = dry_run
            self._set_ui_processing_state(True)
            thread = threading.Thread(
                target=self._process_thread,
                args=(dry_run, operation_mode, skip_existing,
                      rename_prefix_val, rename_suffix_val, self._stop_event))
            thread.daemon = True
            self.app.register_thread(thread)
            thread.start()
        except Exception:
            self._processing = False
            self._main_task_running = False
            try:
                self._set_ui_processing_state(False)
            except Exception:
                log_exc()
            self.app.release_processing()
            raise

    def _original_process_btn_text(self):
        mode_var = getattr(self, 'operation_mode', None)
        mode = mode_var.get() if mode_var is not None and hasattr(mode_var, 'get') else 'change_date'
        return _("开始更改日期") if mode == "change_date" else _("开始重命名")

    def stop_processing(self):
        """点击「停止」：置位协作式停止标志并把按钮恢复原按钮文字（收尾后恢复可点击）"""
        ev = getattr(self, '_stop_event', None)
        if ev is not None:
            ev.set()

        def _revert_btn():
            self.process_btn.config(text=self._original_process_btn_text(),
                                    state="disabled", command=self.start_processing)
            try:
                self.status_var.set(_("操作被取消"))
            except Exception:
                pass
        self.app.post_to_ui(_revert_btn)

    def _set_ui_processing_state(self, disabled):
        state = "disabled" if disabled else "normal"
        if disabled and getattr(self, '_main_task_running', False):
            self.app.post_to_ui(lambda: self.process_btn.config(
                text=_("停止"), state="normal", command=self.stop_processing))
        else:
            self.app.post_to_ui(lambda: self.process_btn.config(
                text=self._original_process_btn_text(), state=state,
                command=self.start_processing))
        self.app.post_to_ui(lambda: self.scan_btn.config(state=state))
        self.app.post_to_ui(lambda: self.dry_run_check.config(state=state))
        self.app.post_to_ui(lambda: self._chk_skip_existing.config(state=state))
        self.app.post_to_ui(lambda: self._chk_skip_date.config(state=state))
        # 处理期间禁用模式单选按钮，防止 _refilter_files_for_mode 与 worker 并发改写状态
        self.app.post_to_ui(lambda: self._rb_change_date.config(state=state))
        self.app.post_to_ui(lambda: self._rb_rename.config(state=state))
        # 处理期间禁用重命名前缀/后缀输入框：worker 已快照其值，
        # 改动会导致预览与实际结果不一致，并在主线程触发全表重算
        for _entry in (getattr(self, '_prefix_entry', None),
                       getattr(self, '_suffix_entry', None)):
            if _entry is not None:
                self.app.post_to_ui(lambda e=_entry: e.config(state=state))

    def _get_eligible_files(self, operation_mode, dry_run):
        files_copy = list(self.files_to_process)
        to_process = []
        for fi in files_copy:
            st = fi.get('status')
            if st in (FileStatus.NO_DATE_NEEDED, FileStatus.NO_RENAME_NEEDED,
                      FileStatus.SKIPPED, FileStatus.RENAMED, FileStatus.DATE_CHANGED):
                continue
            # 扫描阶段读取失败的文件没有日期信息，处理阶段无法修复，
            # 不纳入待处理列表（保持 FAILED，计入失败统计）
            if fi.get('scan_error'):
                continue
            # 扫描后新进入延迟恢复保护的备份文件不在处理阶段改写/改名
            if is_protected_backup_path(fi.get('path', '')):
                continue
            # 手动重命名/手动编辑过的文件不再自动处理（与 _refilter_files_for_mode 一致）：
            # 否则重命名模式会按手动编辑后的日期再次改名、
            # 更改日期模式会重写手动重命名后文件的 EXIF 日期
            if fi.get('manual_rename') or fi.get('manual_edit_date') or \
                    st in (FileStatus.MANUALLY_RENAMED, FileStatus.MANUALLY_EDITED):
                continue
            # 试运行状态仅表示预览结果：再次试运行（如修改前缀/后缀后）
            # 必须重新执行才能刷新预览，正式处理也须落地修改，
            # 因此 DRY_RUN 文件一律重新纳入待处理列表
            if operation_mode == "change_date":
                if fi.get('manual_edit_date'):
                    continue
                if fi.get('new_date') is None:
                    continue
            to_process.append(fi)
        return files_copy, to_process

    def _handle_no_files_to_process(self, total):
        # 没有需要处理的文件时仍可能存在扫描阶段读取失败的占位记录（FAILED），
        # 这部分应计入失败而非跳过
        failed = sum(1 for fi in self.files_to_process
                     if isinstance(fi, dict) and fi.get('status') == FileStatus.FAILED)
        skipped = total - failed
        self.app.post_to_ui(lambda: self.status_var.set(_("处理完成（没有需要处理的文件）")))
        self.app.post_to_ui(lambda: self._append_log(
            "\n" + _("处理完成") + _punct("！\n", "!\n") + _("成功: ") + "0\n" + _("跳过: ") + str(skipped) + "\n" + _("失败: ") + str(failed) + "\n"))
        self.app.post_to_ui(lambda f=failed, s=skipped: CompletionDialog(self.app.root, 0, s, f))

    def _process_single_file_change_date(self, fi, dry_run, skip_existing):
        """按文件名修改日期：返回需写回 fi 的字段字典

        worker 线程只写磁盘，不直接改写 fi（Tk 主线程可能正读取同一字典）；
        字段统一由 _execute_retry_loop 的消费线程以单次 dict.update 原子回填。
        """
        if fi.get('scan_error'):
            # 扫描阶段读取失败：没有日期可用，保持 FAILED 与失败原因
            return {'status': FileStatus.FAILED}
        if is_protected_backup_path(fi.get('path', '')):
            return {'status': FileStatus.SKIPPED}
        if not dry_run:
            if has_pending_restore(fi.get('path')):
                # 文件写入失败且原文件待延迟恢复：本批不再重复写入，
                # 待其它文件处理完后统一重试恢复（恢复的是原始内容，修改仍未生效）
                return {'status': FileStatus.FAILED,
                        'status_detail': _(
                            "无法恢复原文件，已保留备份，将在其它文件处理完成后自动重试恢复")}
            ok, msg, skipped, error = self.date_renamer.process_file_detailed(
                fi['path'], skip_existing=skip_existing)
            if ok:
                if skipped:
                    # 跳过不等于成功：不标 DATE_CHANGED、不覆盖 original_date
                    return {'status': FileStatus.NO_DATE_NEEDED}
                return {'status': FileStatus.DATE_CHANGED,
                        'original_date': fi.get('new_date', None)}
            updates = {'status': FileStatus.FAILED, 'status_detail': msg}
            if bool(getattr(error, 'is_timeout', False)):
                updates['_timed_out'] = True
            return updates
        # 试运行与实际执行保持一致：勾选"跳过已有拍摄日期"且文件已有日期时，
        # 实际执行会被跳过（NO_DATE_NEEDED），试运行也不应显示为"将修改"
        if skip_existing and fi.get('original_date'):
            return {'status': FileStatus.NO_DATE_NEEDED}
        return {'status': FileStatus.DRY_RUN_DATE_CHANGED}

    def _process_single_file_rename(self, fi, dry_run, prefix_val, suffix_val):
        """按拍摄日期重命名：返回需写回 fi 的字段字典（不直接改写 fi）"""
        if fi.get('scan_error'):
            # 扫描阶段读取失败：无日期可用，不能降级为"无拍摄日期"，保持 FAILED
            return {'status': FileStatus.FAILED}
        if is_protected_backup_path(fi.get('path', '')):
            return {'status': FileStatus.SKIPPED}
        fp = fi['path']
        if not dry_run and has_pending_restore(fp):
            # 文件写入失败且原文件待延迟恢复：本批不再改名，
            # 待其它文件处理完后统一重试恢复（恢复的是原始内容与原始文件名）
            return {'status': FileStatus.FAILED,
                    'status_detail': _(
                        "无法恢复原文件，已保留备份，将在其它文件处理完成后自动重试恢复")}
        # 复用扫描时缓存的 original_date（扫描已按 fallback_to_fs 解析过），
        # 避免重命名模式对每个文件重复读盘解析 EXIF
        cached = fi.get('original_date')
        existing = self._cached_original_dt(fi) if cached else None
        if existing and existing != datetime.min:
            new_name = self._gen_new_name(fp, existing, fi, prefix=prefix_val, suffix=suffix_val)
            if new_name is None:
                if fi.get('manual_rename'):
                    return {'_new_filename_display': _('已手动重命名')}
                # 前缀/后缀拼出的目标名不符合当前平台命名规则（如 Windows
                # 非法字符/保留设备名）：明确报错，不再误报为「与原文件名相同」
                p = prefix_val if prefix_val is not None else self.rename_prefix.get()
                s = suffix_val if suffix_val is not None else self.rename_suffix.get()
                gen_name = (f"{p}{existing.strftime('%Y-%m-%d_%H-%M-%S')}"
                            f"{s}{os.path.splitext(fp)[1]}")
                name_err = _validate_new_filename(gen_name)
                if name_err:
                    return {'status': FileStatus.FAILED,
                            'status_detail': name_err,
                            '_new_filename_display': name_err}
                return {'status': FileStatus.NO_RENAME_NEEDED,
                        '_new_filename_display': _('与原文件名相同')}
            elif new_name:
                if dry_run:
                    return {'status': FileStatus.DRY_RUN, 'status_detail': new_name,
                            '_new_filename_display': new_name}
                new_path = os.path.join(os.path.dirname(fp), new_name)
                # 目标存在性不在此预检：直接进入下方编号重试循环，
                # 与预览/批量路径的"存在则自动编号"行为保持一致
                base_dir = os.path.dirname(fp)
                orig_stem, ext = os.path.splitext(new_name)
                target = new_path
                counter = 1
                renamed_to = None
                while True:
                    try:
                        _no_clobber_rename(fp, target)
                        sidecar_err = _move_raw_sidecar_after_rename(fp, target)
                        if sidecar_err:
                            log_warning(f"重命名后 sidecar 未同步: {fp} - {sidecar_err}")
                        renamed_to = os.path.basename(target)
                        break
                    except FileExistsError:
                        # 编号名穷尽（10000 个候选全被占用）视为目标已存在
                        if counter >= 10000:
                            break
                        target = os.path.join(base_dir, f"{orig_stem}_{counter:03d}{ext}")
                        counter += 1
                    except OSError as e:
                        # 真实系统错误（权限/磁盘/跨分区等）：报出实际原因，
                        # 不再误报为"目标文件已存在"；必须置 FAILED 才能计入
                        # 失败并进入重试轮次（否则被归为跳过且状态仍待重命名）
                        log_warning(f"重命名失败: {fp} -> {target} - {e}")
                        return {'status': FileStatus.FAILED,
                                'status_detail': _("重命名失败: ") + format_write_error(e, fp),
                                '_new_filename_display': new_name}
                if renamed_to is None:
                    return {'status': FileStatus.FAILED,
                            'status_detail': _("目标文件已存在: ") + new_name,
                            '_new_filename_display': new_name}
                return {'status': FileStatus.RENAMED, 'filename': renamed_to,
                        'path': target, '_new_filename_display': renamed_to}
        return {'status': FileStatus.NO_DATE_TAKEN,
                '_new_filename_display': _('无拍摄日期')}

    def _process_single_file(self, fi, operation_mode, dry_run, skip_existing,
                             rename_prefix_val, rename_suffix_val, stop_event=None):
        """处理单个文件，返回 (结果分类, 需回填 fi 的字段字典)"""
        ev = stop_event if stop_event is not None else getattr(self, '_stop_event', None)
        if ev is not None and ev.is_set():
            # 用户点击停止后尚未开始的文件：保持原待处理状态（updates=None），
            # 下次点击开始可直接继续剩余文件
            return 'skipped', None
        if is_protected_backup_path(fi.get('path', '')):
            return 'skipped', {'status': FileStatus.SKIPPED}
        if fi.get('scan_error'):
            # 扫描阶段读取失败的占位记录：保持 FAILED，纳入失败统计与重试列表
            return 'failed', {'status': FileStatus.FAILED}
        try:
            if operation_mode == "change_date":
                updates = self._process_single_file_change_date(
                    fi, dry_run, skip_existing)
            else:
                updates = self._process_single_file_rename(
                    fi, dry_run, rename_prefix_val, rename_suffix_val)
        except Exception as e:
            # 编程错误/意外异常也写入日志，避免静默变成"失败: xxx"且无法排障
            log_exc()
            return 'failed', {'status': FileStatus.FAILED,
                              'status_detail': format_write_error(
                                  e, fi.get('path', ''))}

        st = updates.get('status', fi.get('status'))
        if st in (FileStatus.DATE_CHANGED, FileStatus.RENAMED, FileStatus.DRY_RUN, FileStatus.DRY_RUN_DATE_CHANGED):
            return 'success', updates
        elif st == FileStatus.FAILED:
            return 'failed', updates
        else:
            return 'skipped', updates

    def _execute_retry_loop(self, to_process, operation_mode, dry_run, skip_existing,
                            rename_prefix_val, rename_suffix_val, stop_event=None):
        lock = threading.Lock()
        ev = stop_event if stop_event is not None else getattr(self, '_stop_event', None)

        def _is_stopped():
            return ev is not None and ev.is_set()

        prev_failed_ids = None
        for retry_round in range(5):
            if _is_stopped():
                break
            done = 0
            total_to_process = len(to_process)
            if not to_process:
                break
            if retry_round > 0:
                # 退避等待可被停止信号立即唤醒，不再空等数秒
                if ev is not None:
                    if ev.wait(0.5 * retry_round ** 2):
                        break
                else:
                    time.sleep(0.5 * retry_round ** 2)
                if not _is_stopped():
                    self.app.post_to_ui(lambda r=retry_round, c=len(to_process): (
                        self.status_var.set(_("重试第 ") + str(r) + _(" 轮, 剩余 ") + str(c) + _(" 个文件..."))))

            try:
                pool_cm = io_pool()
            except IoPoolShutdownError:
                # 退出阶段共享线程池已关闭：静默结束本轮及后续重试
                break
            with pool_cm as pool:
                futs = {}
                for fi in to_process:
                    if getattr(self.app, '_closing', False):
                        break
                    try:
                        futs[pool.submit(self._process_single_file, fi, operation_mode,
                                         dry_run, skip_existing, rename_prefix_val,
                                         rename_suffix_val, ev)] = fi
                    except IoPoolShutdownError:
                        break
                for fut in as_completed(futs):
                    fi = futs[fut]
                    try:
                        _outcome, updates = fut.result()
                    except Exception as e:
                        # 防御：_process_single_file 已兜底，避免单文件异常中断整批
                        log_exc()
                        updates = {'status': FileStatus.FAILED,
                                   'status_detail': format_write_error(e)}
                    if updates:
                        # 单次 dict.update 在 GIL 下整体生效：Tk 主线程读取 fi 时
                        # 只会看到更新前/更新后的完整状态，不会读到半更新的中间态
                        # （worker 只写磁盘并返回数据，内存回填统一由本消费线程完成）
                        old_path = fi.get('path')
                        fi.update(updates)
                        new_path = updates.get('path')
                        if new_path and old_path and new_path != old_path:
                            # 重命名已落盘：同步持久目录索引，收尾后的预览
                            # 刷新无需重新 listdir 网络盘目录
                            self._update_dir_index_after_rename(old_path, new_path)
                    with lock:
                        done += 1
                    # 节流：每 5 个文件刷新一行，避免万级文件排队大量 Tk 回调
                    if done % 5 == 0 or done == total_to_process:
                        self.app.post_to_ui(lambda f=fi: self._update_preview_row(f))
                    if (done % 5 == 0 or done == total_to_process) and not _is_stopped():
                        pct = done / total_to_process * 100
                        self.app.post_to_ui(lambda p=pct, d=done, t=total_to_process: (
                            self.progress_var.set(p),
                            self.status_var.set(_("进度: ") + str(d) + "/" + str(t))))

            if retry_round < 4:
                to_process = [
                    fi for fi in to_process
                    if fi.get('status') == FileStatus.FAILED
                    and not fi.get('_timed_out')
                    and not has_pending_restore(fi.get('path'))]
                new_ids = {id(fi) for fi in to_process}
                # 连续两轮失败文件集合完全相同说明失败是永久性的（权限/目录只读/格式不支持等），
                # 继续重试只会空耗时间，提前结束
                if prev_failed_ids is not None and new_ids == prev_failed_ids:
                    break
                prev_failed_ids = new_ids
        return to_process

    def _retry_pending_restores_logged(self):
        """本批其它文件全部处理完后，重试恢复写入失败且保留备份的文件。

        空批次（没有需要处理的文件）同样要执行：上一批若遗留待恢复记录，
        不能因为本次无文件可处理就一直保持未恢复状态。恢复只操作待恢复队列，
        不会改写其它文件，天然幂等。
        """
        try:
            retry_pending_restores(
                log_callback=lambda m: self.app.post_to_ui(
                    lambda msg=m: self._append_log(msg + "\n")))
        except Exception:
            log_exc()

    def _process_thread(self, dry_run, operation_mode, skip_existing,
                        rename_prefix_val='', rename_suffix_val='', stop_event=None):
        self._main_task_running = True
        ev = stop_event if stop_event is not None else getattr(self, '_stop_event', None)
        try:
            self.app.post_to_ui(lambda: self.status_var.set(_("处理中...")))
            self._set_ui_processing_state(True)

            files_copy, to_process = self._get_eligible_files(operation_mode, dry_run)
            total = len(files_copy)

            if not to_process:
                # 没有需要处理的文件时仍重试上一批遗留的待恢复文件
                self._retry_pending_restores_logged()
                self._handle_no_files_to_process(total)
                return

            self.app.post_to_ui(lambda: self.progress_var.set(0))
            self._execute_retry_loop(to_process, operation_mode, dry_run,
                                     skip_existing, rename_prefix_val, rename_suffix_val,
                                     stop_event=ev)

            # 本批其它文件全部处理完后，重试恢复写入失败且保留备份的文件
            self._retry_pending_restores_logged()

            stopped = bool(ev is not None and ev.is_set())
            if stopped:
                self.app.post_to_ui(lambda: self.status_var.set(_("操作被取消")))
            else:
                self.app.post_to_ui(lambda: self.progress_var.set(100))
                self.app.post_to_ui(lambda: self.status_var.set(_("处理完成")))
            # 兜底刷新预览，保证节流跳过的行最终一致
            self.app.post_to_ui(self._update_preview)

            final_success = sum(1 for fi in self.files_to_process
                                if fi.get('status') in (FileStatus.DATE_CHANGED, FileStatus.RENAMED,
                                                         FileStatus.DRY_RUN, FileStatus.DRY_RUN_DATE_CHANGED))
            final_failed = sum(1 for fi in self.files_to_process if fi.get('status') == FileStatus.FAILED)
            final_skipped = total - final_success - final_failed
            if stopped:
                self.app.post_to_ui(
                    lambda s=final_success, k=final_skipped, f=final_failed:
                        self._append_log("\n" + _("操作被取消") + " - " +
                                         _("成功: ") + str(s) + _("\n跳过: ") + str(k) +
                                         _("\n失败: ") + str(f) + "\n"))
            else:
                self.app.post_to_ui(
                    lambda: self._append_log(
                        "\n" + _("处理完成") + _punct("！\n", "!\n") + _("成功: ") + str(final_success) +
                        _("\n跳过: ") + str(final_skipped) + _("\n失败: ") + str(final_failed) + "\n"))
                self.app.post_to_ui(
                    lambda s=final_success, k=final_skipped, f=final_failed:
                        CompletionDialog(self.app.root, s, k, f))
        except Exception:
            log_exc()
            self.app.post_to_ui(lambda: self.status_var.set(_("处理失败")))
        finally:
            self._main_task_running = False
            # 先解锁界面/释放全局互斥，再安排目录清理：cleanup 调度对目录
            # 做 isdir/realpath（SMB 上可能耗时数秒），不应拖住界面解锁
            self._set_ui_processing_state(False)
            self.app.post_to_ui(lambda: setattr(self, '_processing', False))
            self.app.post_to_ui(self.app.release_processing)
            schedule_folder_cleanup(
                getattr(self, '_last_scan_folder', '') or '',
                keep_backup_files=True)

    def _pulse_progress(self):
        self.progress.config(mode='determinate')
        self.progress_var.set(20)
        for i in range(40, 101, 20):
            safe_after(self.app.root, int((i - 20) / 80 * 150), lambda v=i: self.progress_var.set(v))



    def _append_log(self, text):
        self.log_text.config(state='normal')
        self.log_text.insert(tk.END, text)
        self.log_text.see(tk.END)
        self.log_text.config(state='disabled')

    def clear_list(self):
        if getattr(self, '_processing', False):
            messagebox.showwarning(_("警告"), _("正在处理中，请等待当前任务完成"))
            return
        if getattr(self, '_scanning', False):
            messagebox.showwarning(_("警告"), self._scan_busy_message())
            return
        self.files_to_process = []
        self._update_preview()
        self.log_text.config(state='normal')
        self.log_text.delete(1.0, tk.END)
        self.log_text.insert(tk.END, _("列表已清空\n"))
        self.log_text.config(state='disabled')

    def _batch_set_dates_from_filename(self, selected_items, path_to_file, files=None):
        if getattr(self, '_processing', False):
            messagebox.showwarning(_("警告"), _("正在处理中，请等待当前任务完成"))
            return
        if getattr(self, '_scanning', False):
            messagebox.showwarning(_("警告"), self._scan_busy_message())
            return
        files_to_process = []
        skipped_no_date = []
        skipped_not_ready = []
        skipped_already = []
        selected_count = len(files) if files is not None else len(selected_items)

        candidates = []
        if files is not None:
            seen = set()
            for fi in files:
                if not fi:
                    continue
                fp = str(fi.get('path', ''))
                if fp in seen:
                    continue
                seen.add(fp)
                candidates.append((fi, fp))
        else:
            for item_id in selected_items:
                try:
                    values = self.date_tree.item(item_id, 'values')
                except Exception:
                    continue
                file_path = _row_path(values)
                if not file_path:
                    continue
                fi = path_to_file.get(file_path)
                if not fi:
                    continue
                candidates.append((fi, file_path))

        for fi, file_path in candidates:
            if is_protected_backup_path(file_path):
                skipped_not_ready.append(fi)
                continue
            st = fi.get('status')
            new_date_str = fi.get('new_date', '')

            if st != FileStatus.PENDING_DATE_CHANGE:
                if st == FileStatus.NO_DATE_NEEDED:
                    skipped_already.append(fi)
                elif st == FileStatus.PARSE_FAILED:
                    skipped_no_date.append(fi)
                else:
                    skipped_not_ready.append(fi)
                continue

            if new_date_str is None or not new_date_str:
                skipped_no_date.append(fi)
                continue

            files_to_process.append(fi)

        if not files_to_process:
            msg = _("没有符合条件的文件可处理。\n")
            if skipped_already:
                msg += _("· ") + str(len(skipped_already)) + _(" 个文件已有拍摄日期（无需更改日期）") + "\n"
            if skipped_no_date:
                msg += _("· ") + str(len(skipped_no_date)) + _(" 个文件无法从文件名解析日期") + "\n"
            if skipped_not_ready:
                msg += _("· ") + str(len(skipped_not_ready)) + _(" 个文件状态不符合") + "\n"
            messagebox.showinfo(_("批量修改拍摄日期"), msg, parent=self.app.root)
            return

        summary = _("确定要将以下 ") + str(len(files_to_process)) + _(" 个文件的拍摄日期修改为文件名中的日期？")
        detail_parts = [summary]
        if skipped_already:
            detail_parts.append(_("· ") + str(len(skipped_already)) + _(" 个文件已有拍摄日期，将跳过"))
        if skipped_no_date:
            detail_parts.append(_("· ") + str(len(skipped_no_date)) + _(" 个文件无法解析日期，将跳过"))
        if skipped_not_ready:
            detail_parts.append(_("· ") + str(len(skipped_not_ready)) + _(" 个文件状态不符，将跳过"))
        detail = "\n".join(detail_parts)

        if not messagebox.askyesno(_("确认批量修改"), detail, parent=self.app.root):
            return
        # 全局互斥：防止与地理页处理同时写文件
        if not self.app.acquire_processing():
            messagebox.showwarning(_("警告"), _("其他任务正在处理中，请等待完成"))
            return
        # 与 _batch_rename_items 一致：置位 _processing 并禁用 UI，
        # 防止 worker 写 fi 状态与主线程模式切换/右键操作互相覆盖
        try:
            self._processing = True
            self._set_ui_processing_state(True)
        except Exception:
            self._processing = False
            self.app.release_processing()
            raise

        def process_one(fi):
            fp = fi.get('path', '')
            try:
                if has_pending_restore(fi.get('path')):
                    return False, _("无法恢复原文件，已保留备份，将在其它文件处理完成后自动重试恢复"), fi, None
                new_date_str = fi['new_date']
                new_dt = datetime.strptime(new_date_str, '%Y-%m-%d %H:%M:%S')
                ext = os.path.splitext(str(fp))[1].lower()
                update_file_shooting_date(str(fp), new_dt, ext)
                # 工作线程只写磁盘；fi 内存状态（original_date/status 等）
                # 由主线程 _apply_batch_date_moves 加锁统一回填，
                # 避免处理中主线程 UI 回调读到中间态
                return True, None, fi, new_dt
            except Exception as e:
                # 完整错误写日志；界面/日志区只显示可读原因（不含绝对路径）
                log_warning(f"批量修改拍摄日期失败: {fp} - {type(e).__name__}: {e}")
                return False, format_write_error(e, fp), fi, None

        def process():
            try:
                self.app.post_to_ui(lambda: self.log_text.config(state='normal'))
                self.app.post_to_ui(lambda: self.log_text.insert(tk.END,
                    _("批量修改拍摄日期") + _punct("：", ": ") + _("共选择 ") + str(selected_count) + _(" 个文件，")
                    + _("符合条件 ") + str(len(files_to_process)) + _(" 个\n")))
                if skipped_already:
                    self.app.post_to_ui(lambda: self.log_text.insert(tk.END,
                        _("跳过已有拍摄日期的文件") + _punct("：", ": ") + str(len(skipped_already)) + _(" 个\n")))
                if skipped_no_date:
                    self.app.post_to_ui(lambda: self.log_text.insert(tk.END,
                        _("跳过无法解析日期的文件") + _punct("：", ": ") + str(len(skipped_no_date)) + _(" 个\n")))
                if skipped_not_ready:
                    self.app.post_to_ui(lambda: self.log_text.insert(tk.END,
                        _("跳过状态不符的文件") + _punct("：", ": ") + str(len(skipped_not_ready)) + _(" 个\n")))
                self.app.post_to_ui(lambda: self.log_text.see(tk.END))
                self.app.post_to_ui(lambda: self.progress_var.set(0))
                self.app.post_to_ui(lambda: self.status_var.set(
                    _("进度: 0/") + str(len(files_to_process))))

                total = len(files_to_process)
                success = 0
                failed = 0
                errors = []
                done = 0
                moves = []

                try:
                    pool_cm = io_pool()
                except IoPoolShutdownError:
                    # 退出阶段共享线程池已关闭：静默中止本批，不写 ERROR、
                    # 不显示虚假「处理失败」（finally 仍会解除处理状态）
                    return
                with pool_cm as pool:
                    try:
                        futs = {pool.submit(process_one, fi): fi for fi in files_to_process}
                    except IoPoolShutdownError:
                        # 退出阶段共享线程池在构造成功后、提交前被关闭：
                        # 静默结束本批（finally 恢复日志区只读并释放互斥锁）
                        return
                    for fut in as_completed(futs):
                        fi = futs[fut]
                        try:
                            ok, err, fi, new_dt = fut.result()
                        except Exception as e:
                            log_warning(
                                f"批量修改拍摄日期任务异常: {fi.get('path', '')} - "
                                f"{type(e).__name__}: {e}")
                            ok, err, new_dt = (
                                False, format_write_error(e, fi.get('path', '')), None)
                        if ok:
                            success += 1
                            # 循环在 process 后台线程内单线程执行，收集无需加锁
                            moves.append((fi, new_dt))
                        else:
                            failed += 1
                            if err:
                                errors.append(err)
                        done += 1
                        if done % 5 == 0 or done == total:
                            self.app.post_to_ui(lambda d=done, t=total: (
                                self.progress_var.set(d / t * 100),
                                self.status_var.set(_("进度: ") + str(d) + "/" + str(t))
                            ))
                # 本批其它文件全部处理完后，重试恢复写入失败且保留备份的文件
                self._retry_pending_restores_logged()

                self.app.post_to_ui(lambda m=moves: self._apply_batch_date_moves(m))
                self.app.post_to_ui(self._update_preview)
                self.app.post_to_ui(lambda: (
                    self.log_text.config(state='normal'),
                    self.log_text.insert(tk.END,
                        _("批量编辑完成！\n成功: ") + str(success) + _(" 个, 失败: ") + str(failed) + _(" 个\n")
                        + (_("错误: ") + errors[0]
                           + (_("（其余失败详见日志）") if len(errors) > 1 else "")
                           if errors else "") + "\n"),
                    self.log_text.see(tk.END),
                    self.log_text.config(state='disabled'),
                    self.progress_var.set(100),
                    self.status_var.set(_("进度: ") + str(total) + "/" + str(total))
                ))
                self.app.post_to_ui(lambda s=success, f=failed, sk=len(skipped_already) + len(skipped_no_date) + len(skipped_not_ready): (
                    self.status_var.set(_("进度: ") + str(s + f) + "/" + str(s + f) + _(" 成功: ") + str(s) + _(" 失败: ") + str(f) + _(" 跳过: ") + str(sk))
                ))
            except Exception as e:
                log_exc()
                reason = format_write_error(e)
                self._retry_pending_restores_logged()
                self.app.post_to_ui(lambda reason=reason: (
                    self.log_text.config(state='normal'),
                    self.log_text.insert(tk.END, _("处理失败") + ": " + reason + "\n"),
                    self.log_text.see(tk.END),
                    self.log_text.config(state='disabled')))
            finally:
                # 统一恢复日志区只读：正常结束/异常/退出阶段早退（io_pool 关闭）
                # 所有路径都必须把开工时置为 normal 的 log_text 恢复为 disabled
                self.app.post_to_ui(lambda: self.log_text.config(state='disabled'))
                self.app.post_to_ui(lambda: setattr(self, '_processing', False))
                self.app.post_to_ui(lambda: self._set_ui_processing_state(False))
                self.app.post_to_ui(self.app.release_processing)

        try:
            t = threading.Thread(target=process, daemon=True)
            self.app.register_thread(t)
            t.start()
        except Exception:
            self._processing = False
            try:
                self._set_ui_processing_state(False)
            except Exception:
                log_exc()
            self.app.release_processing()
            raise

    def _apply_batch_date_moves(self, moves):
        """主线程加锁回填批量改日期结果（worker 线程只写磁盘）"""
        if not moves:
            return
        with self.app.lock:
            for fi, new_dt in moves:
                try:
                    fi['original_date'] = new_dt.strftime('%Y-%m-%d %H:%M:%S')
                    fi['manual_edit_date'] = True
                    fi['status'] = FileStatus.DATE_CHANGED
                except Exception:
                    log_exc()

    def export_results(self):
        if getattr(self, '_processing', False):
            messagebox.showwarning(_("警告"), _("正在处理中，请等待当前任务完成"))
            return
        if getattr(self, '_scanning', False):
            messagebox.showwarning(_("警告"), self._scan_busy_message())
            return
        if getattr(self, '_exporting', False):
            messagebox.showwarning(_("警告"), _("正在导出，请稍候"))
            return
        if not self.files_to_process:
            messagebox.showwarning(_("警告"), _("没有可导出的数据"))
            return

        import csv
        from ui.native_dialog import asksavefilename
        filename = asksavefilename(
            title=_("导出结果"),
            defaultextension=".csv",
            filetypes=[(_("CSV文件"), "*.csv"), (_("文本文件"), "*.txt"),
                       (_("扫描结果"), "*" + SCAN_RESULT_EXTENSION),
                       (_("所有文件"), "*.*")],
            initialdir=(getattr(self, '_last_scan_folder', '') or None),
            parent=self.app.root)
        if not filename:
            return

        # 写盘移入 worker 线程，避免万级文件时逐行写盘冻结 UI。导出纳入
        # 全局处理互斥，并在锁下把每条记录复制为独立字典（值快照）：导出
        # 线程只读快照，不会读到被并发改写/替换的字典中间态
        if not self.app.acquire_processing():
            messagebox.showwarning(_("警告"), _("其他任务正在处理中，请等待完成"))
            return
        try:
            with self.app.lock:
                snapshot = _snapshot_date_rows(self.files_to_process)
            ext = os.path.splitext(filename)[1].lower()
            mode = self.operation_mode.get()

            def _var_val(name, default=None):
                var = getattr(self, name, None)
                if var is None or not hasattr(var, 'get'):
                    return default
                try:
                    return var.get()
                except Exception:
                    return default

            skip_with_date_val = _var_val('skip_files_with_date')
            skip_existing_val = _var_val('skip_existing')
            prefix_val = _var_val('rename_prefix', '')
            suffix_val = _var_val('rename_suffix', '')
        except Exception:
            self.app.release_processing()
            raise

        def worker():
            try:
                if ext == SCAN_RESULT_EXTENSION:
                    export_date_scan_result(
                        filename, snapshot,
                        source_folder=getattr(self, '_last_scan_folder', '') or '',
                        operation_mode=mode,
                        skip_files_with_date=skip_with_date_val,
                        skip_existing=skip_existing_val,
                        rename_prefix=prefix_val,
                        rename_suffix=suffix_val)
                elif ext == '.txt':
                    with open(filename, 'w', encoding='utf-8', newline='') as f:
                        f.write(_("媒体文件处理结果报告") + "\n")
                        f.write("=" * 60 + "\n\n")
                        for i, fi in enumerate(snapshot, 1):
                            f.write(f"{i}. {fi.get('filename', '')}\n")
                            f.write(_("   拍摄日期: ") + (fi.get('original_date') or '') + "\n")
                            f.write(_("   文件名日期: ") + (fi.get('new_date') or '') + "\n")
                            f.write(_("   状态: ") + status_text(fi.get('status'), fi.get('status_detail', '')) + "\n")
                            f.write("-" * 40 + "\n")
                else:
                    with open(filename, 'w', newline='', encoding='utf-8-sig') as f:
                        w = csv.writer(f)
                        w.writerow([_('文件名'), _('文件路径'), _('拍摄时间'), _('文件名日期'), _('状态'), _('操作模式')])
                        for fi in snapshot:
                            w.writerow([
                                csv_safe(fi.get('filename', '')),
                                csv_safe(str(fi.get('path', ''))),
                                fi.get('original_date') or '',
                                fi.get('new_date') or '',
                                csv_safe(status_text(fi.get('status'), fi.get('status_detail', ''))),
                                # 导出开始时的模式：与快照数据一致，
                                # 避免导出期间切换模式导致模式与数据错位
                                mode,
                            ])
                self.app.post_to_ui(lambda: messagebox.showinfo(
                    _("成功"), _("文件已保存到:\n") + filename))
            except Exception as e:
                log_exc()
                reason = format_write_error(e, filename)
                self.app.post_to_ui(lambda reason=reason: messagebox.showerror(
                    _("错误"), _("导出失败:\n") + reason))
            finally:
                self.app.post_to_ui(lambda: setattr(self, '_exporting', False))
                self.app.post_to_ui(lambda: self._btn_export.config(
                    state="disabled" if getattr(self, '_processing', False)
                    or getattr(self, '_scanning', False) else "normal"))
                self.app.post_to_ui(self.app.release_processing)

        try:
            self._exporting = True
            self._btn_export.config(state="disabled")
            t = threading.Thread(target=worker, daemon=True)
            self.app.register_thread(t)
            t.start()
        except Exception:
            self._exporting = False
            self.app.release_processing()
            raise
