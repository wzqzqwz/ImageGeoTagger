"""地理位置处理标签页"""

import tkinter as tk
from tkinter import ttk
from ui import custom_msgbox as messagebox
import copy
import os
import threading
import urllib.parse
import json
from datetime import datetime

from config import DEFAULT_TIME_THRESHOLD_MINUTES, RAW_XMP_SIDECAR, SCAN_RESULT_EXTENSION
from services.media_scanner import scan_folder
from services.geo_processor import process_location_info
from services.scan_result_service import (
    export_scan_result, load_scan_result,
    detect_scan_result_kind, SCAN_KIND_DATE,
    relocate_scan_result_paths, format_relocation_notice,
)
from services.export_service import (
    export_to_txt, export_to_csv, export_to_json, export_to_gpx,
    generate_statistics,
)
from utils.i18n import _
from utils.logging_utils import log_exc
from utils.cleanup_utils import schedule_folder_cleanup
from utils.platform_utils import _thread_is_alive, parse_dropped_paths
from utils.exif_utils import set_raw_write_sidecar, format_write_error
from utils.app_paths import app_data_dir
from ui.tk_safe import register_drop_target
try:
    from tkinterdnd2 import DND_FILES
except ImportError:
    DND_FILES = None

# RAW GPS 写入方式偏好持久化文件（与语言/窗口配置同目录）。
# 路径按需解析，不在导入期固化 app_data_dir()。
def _raw_mode_config_path():
    return os.path.join(app_data_dir(), 'raw_write_mode.json')


class _LogBatcher:
    """线程安全的日志批量合并器（按批大小合并后交给 emit(batch_text)）

    地理页写盘阶段 log_callback 会被多个 worker 线程并发调用：无锁的
    「append + 判断长度 + 清空」会让两个线程同时触发 flush，把同一批日志
    重复投递两次。append/flush 内部以同一把锁保护。
    """

    def __init__(self, emit, batch_size=20):
        self._emit = emit
        self._batch_size = batch_size
        self._batch = []
        self._lock = threading.Lock()

    def append(self, msg):
        with self._lock:
            self._batch.append(msg)
            should_flush = len(self._batch) >= self._batch_size
        if should_flush:
            self.flush()

    def flush(self):
        with self._lock:
            if not self._batch:
                return
            batch = "\n".join(self._batch)
            del self._batch[:]
        self._emit(batch)


def _snapshot_export_data(app):
    """在全局锁下把地理页导出数据转为独立值副本

    返回 (a_snap, b_snap, gps_list, init_a, init_b, updated_count)：
      - a/b 中每个 MediaFileInfo 用 copy.copy 复制属性快照，导出线程只读副本；
      - 轨迹点立刻转 dict，避免导出线程读取过程中对象被改写。
    """
    with app.lock:
        a_snap = [copy.copy(f) for f in app.a]
        b_snap = [copy.copy(f) for f in app.b]
        gps_list = []
        for p in app.gps_data:
            if hasattr(p, 'to_dict'):
                gps_list.append(p.to_dict())
            elif isinstance(p, dict):
                gps_list.append(dict(p))
            else:
                gps_list.append(p)
        return (a_snap, b_snap, gps_list, app.initial_a_count,
                app.initial_b_count, app.updated_count)


def _load_raw_write_mode():
    """读取保存的 RAW 写入方式偏好；无偏好/损坏时返回 config 默认值"""
    try:
        with open(_raw_mode_config_path(), 'r', encoding='utf-8') as f:
            data = json.load(f)
            val = data.get('sidecar')
            if isinstance(val, bool):
                return val
    except Exception:
        pass
    return RAW_XMP_SIDECAR


def _save_raw_write_mode(sidecar):
    """持久化 RAW 写入方式偏好"""
    try:
        path = _raw_mode_config_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8') as f:
            json.dump({'sidecar': bool(sidecar)}, f)
    except Exception:
        pass


def _location_map_label(file_info):
    """地图标注文字：优先使用具体文件名，取不到时回退到通用名称"""
    def _pick(key):
        if isinstance(file_info, dict):
            return file_info.get(key)
        return getattr(file_info, key, None)

    name = _pick('filename') or _pick('name') or _pick('source_file')
    if not name:
        path = _pick('path')
        if path:
            name = os.path.basename(path)
    return str(name) if name else _("图像拍摄位置")


class GeoTab:
    """地理位置处理标签页"""

    def __init__(self, notebook, app):
        self.app = app
        self.frame = ttk.Frame(notebook, padding="10")

        self.time_threshold = tk.IntVar(value=DEFAULT_TIME_THRESHOLD_MINUTES)
        self.only_process_with_date = tk.BooleanVar(value=True)

        # RAW GPS 写入方式：True=写 XMP sidecar（相机可读），False=直接改写本体
        _saved_sidecar = _load_raw_write_mode()
        set_raw_write_sidecar(_saved_sidecar)
        self.raw_write_sidecar = tk.BooleanVar(value=_saved_sidecar)

        self.exiftool_available = None
        self.exiftool_path = None
        self.result_window = None
        # 上次有效的时间差阈值缓存（首次非法输入时用于还原）
        self._threshold_min_cache = DEFAULT_TIME_THRESHOLD_MINUTES
        # 导出进行中标志：防止重复点击并发写同一文件
        self._exporting = False
        self._stop_event = threading.Event()
        self._geo_process_active = False
        self._importing = False

        self.create_interface()

    def rebuild_ui(self):
        self.extract_btn.config(text=_("提取图像信息"))
        if getattr(self, '_geo_process_active', False):
            self.process_btn.config(text=_("停止"), command=self.stop_processing)
        else:
            self.process_btn.config(text=_("处理位置信息"), command=self.start_process_thread)
        # 有已提取/处理结果或任务进行中时保留状态栏文案，避免切换语言后
        # 结果摘要仍在而状态栏被重置为「就绪：请选择文件夹」
        has_data = bool(
            (getattr(self.app, 'a', None) or [])
            or (getattr(self.app, 'b', None) or [])
            or (getattr(self.app, 'gps_data', None) or [])
            or getattr(self.app, 'processed_count', 0))
        if not has_data and not getattr(self, '_geo_process_active', False):
            self.status_var.set(_("就绪：请选择文件夹"))
        self._lbl_folder.config(text=_("文件夹路径:"))
        self._btn_browse.config(text=_("浏览..."))
        self._lbl_threshold.config(text=_("时间差阈值(分钟):"))
        self._lbl_default.config(text=_("(默认30分钟)"))
        self._chk_only_date.config(text=_("只处理有原始日期的文件"))
        self._btn_show.config(text=_("显示结果"))
        self._btn_export.config(text=_("导出结果"))
        self._lbl_result.config(text=_("处理结果:"))
        # RAW 写入方式下拉框文案随语言更新，并保持当前选择
        self._lbl_raw_write.config(text=_("RAW GPS 写入方式:"))
        self._raw_write_combo['values'] = (
            _("XMP sidecar（推荐，不改 RAW 本体，相机可读）"),
            _("直接写入 RAW 本体（旧方式，部分相机可能读不了）"),
        )
        self._raw_write_combo.current(0 if self.raw_write_sidecar.get() else 1)
        if getattr(self, '_geo_process_active', False):
            self.update_ui_state(True)
        self._refresh_usage_if_unchanged()

    def _refresh_usage_if_unchanged(self):
        """语言切换等重建界面时：仅当结果区仍是旧的使用说明才重写文案。

        保留用户已提取的结果摘要/处理输出，避免切换语言时把已有内容清空。
        """
        try:
            current = self.result_text.get("1.0", "end-1c")
        except Exception:
            return
        prev = getattr(self, '_usage_text', None)
        if current == '' or (prev is not None and current == prev):
            self.show_usage_instructions()

    def create_interface(self):
        folder_frame = ttk.LabelFrame(
            self.frame,
            text="",
            padding="5"
        )
        folder_frame.pack(fill=tk.X)
        folder_frame.columnconfigure(1, weight=1)

        self._lbl_folder = ttk.Label(folder_frame, text=_("文件夹路径:"))
        self._lbl_folder.grid(row=0, column=0, sticky=tk.W, padx=(0, 10))
        self.geo_selected_directory = tk.StringVar()
        self.geo_folder_entry = tk.Entry(folder_frame, textvariable=self.geo_selected_directory)
        self.geo_folder_entry.grid(row=0, column=1, sticky=(tk.W, tk.E), padx=(0, 10))
        register_drop_target(self.geo_folder_entry, DND_FILES,
                             self._on_folder_drop)
        self._btn_browse = ttk.Button(folder_frame, text=_("浏览..."),
                   command=self.browse_folder)
        self._btn_browse.grid(row=0, column=2)

        tfrm = ttk.Frame(self.frame)
        tfrm.pack(fill=tk.X, pady=(0, 2))
        self._lbl_threshold = ttk.Label(tfrm, text=_("时间差阈值(分钟):"))
        self._lbl_threshold.pack(side=tk.LEFT)
        ttk.Entry(tfrm, textvariable=self.time_threshold,
                  width=5).pack(side=tk.LEFT, padx=(5, 5))
        self._lbl_default = ttk.Label(tfrm, text=_("(默认30分钟)"))
        self._lbl_default.pack(side=tk.LEFT)
        self._chk_only_date = ttk.Checkbutton(tfrm, text=_("只处理有原始日期的文件"),
                        variable=self.only_process_with_date)
        self._chk_only_date.pack(side=tk.LEFT, padx=(20, 0))

        # RAW GPS 写入方式选择（仅影响 .nef/.cr2/.arw 等 RAW 文件）
        rwfrm = ttk.Frame(self.frame)
        rwfrm.pack(fill=tk.X, pady=(0, 2))
        self._lbl_raw_write = ttk.Label(rwfrm, text=_("RAW GPS 写入方式:"))
        self._lbl_raw_write.pack(side=tk.LEFT)
        self._raw_write_mode = tk.StringVar()
        self._raw_write_combo = ttk.Combobox(
            rwfrm, textvariable=self._raw_write_mode, state='readonly',
            width=40)
        self._raw_write_combo['values'] = (
            _("XMP sidecar（推荐，不改 RAW 本体，相机可读）"),
            _("直接写入 RAW 本体（旧方式，部分相机可能读不了）"),
        )
        self._raw_write_combo.current(0 if self.raw_write_sidecar.get() else 1)
        self._raw_write_combo.pack(side=tk.LEFT, padx=(5, 0))
        self._raw_write_combo.bind(
            '<<ComboboxSelected>>', self._on_raw_write_mode_changed)

        bfrm = ttk.Frame(self.frame)
        bfrm.pack(fill=tk.X, pady=(5, 2))
        button_container = ttk.Frame(bfrm)
        button_container.pack(expand=True)

        self.extract_btn = ttk.Button(
            button_container, text=_("提取图像信息"),
            command=self.start_extract_thread)
        self.extract_btn.pack(side=tk.LEFT, padx=(0, 5))

        self.process_btn = ttk.Button(
            button_container, text=_("处理位置信息"),
            command=self.start_process_thread)
        self.process_btn.pack(side=tk.LEFT, padx=5)

        self._btn_show = ttk.Button(button_container, text=_("显示结果"),
                   command=self.show_results)
        self._btn_show.pack(side=tk.LEFT, padx=5)
        self._btn_export = ttk.Button(button_container, text=_("导出结果"),
                   command=self.export_results)
        self._btn_export.pack(side=tk.LEFT, padx=5)

        self._lbl_result = ttk.Label(self.frame, text=_("处理结果:"))
        self._lbl_result.pack(anchor=tk.W, pady=(2, 2))
        text_frame = ttk.Frame(self.frame)
        text_frame.pack(fill=tk.BOTH, expand=True)

        self.result_text = tk.Text(text_frame, wrap=tk.WORD, width=45, height=10)
        scrollbar = ttk.Scrollbar(
            text_frame, orient=tk.VERTICAL, command=self.result_text.yview)
        self.result_text.configure(yscrollcommand=scrollbar.set)
        self.result_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        pfrm = ttk.Frame(self.frame)
        pfrm.pack(fill=tk.X, pady=(5, 2))
        pfrm.columnconfigure(0, weight=1)
        pfrm.columnconfigure(1, weight=2)
        self.progress_var = tk.DoubleVar()
        self.status_var = tk.StringVar(value=_("就绪：请选择文件夹"))
        self.status_label = ttk.Label(pfrm, textvariable=self.status_var)
        self.status_label.grid(row=0, column=0, sticky=tk.W, padx=(0, 5))
        self.progress = ttk.Progressbar(
            pfrm, orient=tk.HORIZONTAL,
            mode='determinate', variable=self.progress_var)
        self.progress.grid(row=0, column=1, sticky=tk.EW)
        self.geo_selected_directory.trace_add('write', self._on_folder_path_changed)

        self.show_usage_instructions()

    def _on_raw_write_mode_changed(self, *_args):
        """切换 RAW GPS 写入方式并持久化"""
        idx = self._raw_write_combo.current()
        sidecar = (idx == 0)
        self.raw_write_sidecar.set(sidecar)
        set_raw_write_sidecar(sidecar)
        _save_raw_write_mode(sidecar)

    def show_usage_instructions(self):
        lines = [
            _("=== 图像地理位置信息处理工具使用说明 ==="),
            "",
            _("第一步：选择文件夹"),
            _("   • 点击\"浏览...\"按钮选择包含图像文件的文件夹或之前导出的扫描结果文件（.igtscan）"),
            _("   • 程序支持多层及子文件夹，会自动递归扫描所有子目录"),
            _("   • 支持 .jpg, .jpeg, .png, .tiff, .nef, .cr2, .arw 等图像文件（不处理音频、视频文件）"),
            _("   • 可以同时包含 .gpx 轨迹文件用于位置匹配"),
            _("   • 支持复杂的文件夹结构，无需手动整理文件"),
            "",
            _("第二步：设置时间差阈值"),
            _("   • 默认30分钟，用于匹配图像拍摄时间与GPS轨迹点时间"),
            _("   • 可根据需要调整，范围建议10-60分钟"),
            "",
            _("第三步：提取图像信息"),
            _("   • 点击\"提取图像信息\"按钮开始分析文件"),
            _("   • 程序会扫描所有图像文件，提取EXIF信息"),
            _("   • 包括拍摄时间、GPS坐标、文件大小等信息"),
            _("   • 将之前导出的扫描结果文件（.igtscan）路径填入文件夹路径（或直接拖入该文件），点击\"提取图像信息\"即可直接导入，跳过重复扫描"),
            "",
            _("第四步：处理位置信息"),
            _("   • 点击\"处理位置信息\"，为没有GPS数据的文件智能匹配GPS坐标"),
            _("   • 基于时间匹配算法，自动找到最接近的GPS轨迹点"),
            "",
            _("第五步：查看结果"),
            _("   • 点击\"显示结果\"按钮查看详细处理结果"),
            _("   • 支持搜索、编辑位置信息、编辑拍摄日期等功能"),
            _("   • 手动编辑位置信息后可回到第四步操作，提高效率。"),
            "",
            _("第六步：导出结果"),
            _("   • 点击\"导出结果\"按钮保存处理结果"),
            _("   • 可以导出为CSV格式，包含所有文件信息"),
            _("   • 选择\"扫描结果\"文件类型保存提取/处理结果，之后可在提取图像信息时导入以节省时间"),
            "",
            _("注意事项："),
            _("   • 处理前请备份重要文件"),
            _("   • 确保有足够的磁盘空间"),
            _("   • 处理大量文件时请耐心等待"),
            _("   • 建议先在小批量文件上测试"),
        ]
        instructions = "\n".join(lines)
        self._usage_text = instructions
        self.result_text.config(state='normal')
        self.result_text.delete(1.0, tk.END)
        self.result_text.insert(1.0, instructions)
        self.result_text.config(state='disabled')

    def browse_folder(self):
        from ui.native_dialog import ask_path
        current = self.geo_selected_directory.get()
        # 路径栏填的是扫描结果文件时，以其所在目录作为起始目录
        if current and not os.path.isdir(current):
            current = os.path.dirname(current)
        folder = ask_path(parent=self.app.root,
                          initialdir=current or None,
                          title=_("选择文件夹或扫描结果文件"),
                          file_extensions=[SCAN_RESULT_EXTENSION])
        if folder:
            self.geo_selected_directory.set(folder)

    def _on_folder_drop(self, event):
        for p in parse_dropped_paths(getattr(event, 'data', '')):
            if os.path.isdir(p):
                self.geo_selected_directory.set(p)
                return
            if (os.path.isfile(p)
                    and p.lower().endswith(SCAN_RESULT_EXTENSION)):
                self.geo_selected_directory.set(p)
                return

    def _on_folder_path_changed(self, *_args):
        if self.geo_selected_directory.get():
            self.status_var.set(_("提取图像信息"))
        else:
            self.status_var.set(_("就绪：请选择文件夹"))

    def update_ui_state(self, processing, thread=None):
        # 先复位内部标志并在锁内清理「自己」的全局互斥状态，再操作控件：
        # 旧实现先做 6 处控件 .config() 才清 is_processing，任一控件在重建/
        # 销毁期抛 TclError 被 _drain_ui_queue 吞掉后，锁与 current_thread
        # 永不清理，后续所有任务都会被「其他任务正在处理中」永久拒绝。
        # 只清除"自己"的线程状态，避免旧线程的结束回调误清新线程状态。
        # 迟到回调（thread 非 None 且不等于当前线程）一律不清理：
        # 此时锁可能属于日期页/编辑对话框任务（它们不注册 current_thread），
        # 误清 is_processing 会让两个任务并发写同一批文件导致损坏。
        cleared = False
        if not processing:
            self._geo_process_active = False
            self._importing = False
            with self.app.lock:
                if thread is None:
                    if self.app.current_thread is None:
                        self.app.is_processing = False
                        cleared = True
                elif self.app.current_thread is thread:
                    self.app.current_thread = None
                    self.app.is_processing = False
                    cleared = True

        state = "disabled" if processing else "normal"
        stoppable = bool(processing and getattr(self, '_geo_process_active', False))
        if not processing and not cleared:
            # 锁仍被其它任务持有（本回调未清理任何状态）：
            # 按钮保持禁用，避免 UI 显示可用而实际被互斥拒绝
            state = "disabled"

        # 每个控件独立 try/except：任一控件已销毁抛 TclError 也不影响
        # 其余按钮恢复正常状态（锁已在上方安全处理完毕）
        def _cfg(widget, **kw):
            try:
                widget.config(**kw)
            except Exception:
                log_exc()

        _cfg(self.extract_btn, state=state)
        if stoppable:
            _cfg(self.process_btn, text=_("停止"), state="normal",
                 command=self.stop_processing)
        else:
            _cfg(self.process_btn, text=_("处理位置信息"), state=state,
                 command=self.start_process_thread)
        _cfg(self._btn_show, state=state)
        _cfg(self._btn_export, state=state)
        # 处理期间禁用 RAW 写入方式下拉框：切换会让同一批次混用
        # sidecar/直接写入两种策略，导致部分 RAW 写入方式与预期不符
        _cfg(self._raw_write_combo, state="disabled" if processing else "readonly")

    def is_thread_running(self):
        with self.app.lock:
            return (self.app.current_thread is not None and
                    _thread_is_alive(self.app.current_thread) and
                    self.app.is_processing)

    def stop_processing(self):
        """点击「停止」：置位停止标志并把按钮恢复原按钮形式（收尾完成后恢复可点击）"""
        ev = getattr(self, '_stop_event', None)
        if ev is not None:
            ev.set()
        self._geo_process_active = False

        def _revert_btn():
            self.process_btn.config(text=_("处理位置信息"), state="disabled",
                                    command=self.start_process_thread)
            try:
                self.status_var.set(_("操作被取消"))
            except Exception:
                pass
        self.root_after(_revert_btn)

    def start_extract_thread(self):
        if self.is_thread_running():
            messagebox.showwarning(_("处理中"), _("请等待当前任务完成"))
            return
        folder = self.geo_selected_directory.get()
        if not folder:
            messagebox.showwarning(_("提示"), _("请先选择一个文件夹"))
            return
        # 文件夹路径填的是扫描结果文件时，直接按导入处理（跳过扫描）
        if (os.path.isfile(folder)
                and folder.lower().endswith(SCAN_RESULT_EXTENSION)):
            self.start_scan_import(folder)
            return
        if not os.path.isdir(folder):
            # 目录不存在/不可访问时直接拦截：避免扫描返回空结果后
            # 在 extract_image_info 里把已提取的旧数据静默清空
            messagebox.showwarning(_("提示"), _("文件不存在: ") + folder)
            return
        # 全局互斥：日期页等其它任务进行中时禁止启动
        if not self.app.acquire_processing():
            messagebox.showwarning(_("处理中"), _("其他任务正在处理中，请等待完成"))
            return
        t = None
        try:
            self._only_wpd_cache = self.only_process_with_date.get()

            self.progress_var.set(0)
            self.status_var.set(_("提取进度: 0/0"))
            self._geo_process_active = False
            self._stop_event = threading.Event()
            self.update_ui_state(True)
            self.result_text.config(state='normal')
            self.result_text.delete(1.0, tk.END)
            self.result_text.insert(tk.END, _("正在提取图像信息...") + "\n")
            self.result_text.see(tk.END)
            self.result_text.config(state='disabled')

            # 扫描前不清空 app.a/app.b/gps_data：扫描失败或目录为空时
            # 旧结果仍保留，避免用户已有数据被无提示清空。
            # 新结果由 extract_image_info 在扫描成功后加锁整体替换。
            with self.app.lock:
                t = threading.Thread(target=self._extract_wrapper, args=(folder,), daemon=True)
                self.app.current_thread = t
            self.app.register_thread(t)
            t.start()
        except Exception:
            self._geo_process_active = False
            try:
                self.update_ui_state(False, t)
            except Exception:
                log_exc()
            self.app.release_processing()
            raise

    def start_scan_import(self, filepath):
        """启动后台线程导入扫描结果文件

        返回 True 表示地理页本地或路由目标页真正启动了导入线程；返回 False
        表示未启动（忙碌/锁占用已提示、目标正忙已提示、或已回退适用提示）。
        """
        if self.is_thread_running():
            messagebox.showwarning(_("处理中"), _("请等待当前任务完成"))
            return False
        if not filepath or not os.path.isfile(filepath):
            messagebox.showwarning(_("提示"), _("文件不存在: ") + str(filepath))
            return False
        # 若传入的是日期处理页的扫描结果：自动切换到「日期处理」标签页并直接
        # 导入使用该文件；切换不可用时回退提示文件适用位置与用法
        if detect_scan_result_kind(filepath) == SCAN_KIND_DATE:
            route_state = self._route_scan_result_to_date(filepath)
            if route_state in ('started', 'handled'):
                return route_state == 'started'
            msg = _("此文件是「{0}」的扫描结果，请在「{0}」标签页导入").format(
                _("日期处理"))
            if getattr(self, 'status_var', None) is not None:
                self.status_var.set(msg)
            messagebox.showinfo(_("提示"), msg, parent=self.app.root)
            return False
        if not self.app.acquire_processing():
            messagebox.showwarning(_("处理中"), _("其他任务正在处理中，请等待完成"))
            return False
        t = None
        try:
            # 拿锁后的全部路径栏/状态栏初始化与控件操作统一放在 try 内，
            # 任意一步抛异常（如控件已销毁 TclError）都必须回滚释放全局锁
            self.geo_selected_directory.set(filepath)
            self.progress_var.set(0)
            self.status_var.set(_("正在导入扫描结果..."))
            self._geo_process_active = False
            self._stop_event = threading.Event()
            self._importing = True
            self.update_ui_state(True)
            self.result_text.config(state='normal')
            self.result_text.delete(1.0, tk.END)
            self.result_text.insert(tk.END, _("正在导入扫描结果...") + "\n")
            self.result_text.see(tk.END)
            self.result_text.config(state='disabled')
            with self.app.lock:
                t = threading.Thread(target=self._import_wrapper, args=(filepath,), daemon=True)
                self.app.current_thread = t
            self.app.register_thread(t)
            t.start()
        except Exception:
            # 启动阶段失败必须回滚导入标志并释放全局锁，避免卡死后续任务；
            # 即使 UI 复位本身抛异常也要确保 release_processing 被执行
            self._importing = False
            try:
                self.update_ui_state(False, t)
            except Exception:
                log_exc()
            self.app.release_processing()
            raise
        return True

    def _restore_route_source_tab(self, notebook):
        """跨页转发未成功启动时恢复源标签页选择，避免留在目标页却提示去目标页"""
        src_frame = getattr(self, 'frame', None)
        if notebook is None or src_frame is None:
            return
        try:
            notebook.select(src_frame)
        except Exception:
            log_exc()

    def _route_scan_result_to_date(self, filepath):
        """把日期处理页 .igtscan 自动转发到日期页并启动导入（主线程执行）。

        返回三态：'started'（目标已启动导入）、'handled'（目标扫描/处理/锁忙，
        已给出明确提示且未覆盖目标路径栏，无需再弹适用说明）、'fallback'（目标页
        缺失或切换异常，由调用方回退展示「该文件适用于哪个标签页」说明）。
        """
        target_tab = getattr(self.app, 'date_tab', None)
        if target_tab is None:
            return 'fallback'

        def _warn(title, text):
            # 忙提示弹窗自身异常不改变 busy/'handled' 语义，与 date_tab 路由对称
            try:
                messagebox.showwarning(title, text)
            except Exception:
                log_exc()

        # 目标正在扫描/处理时先在当前页明确提示，不切标签、不覆盖目标路径栏
        if getattr(target_tab, '_scanning', False):
            busy_msg_fn = getattr(target_tab, '_scan_busy_message', None)
            busy_text = (busy_msg_fn() if callable(busy_msg_fn)
                         else _("正在扫描中，请等待扫描完成"))
            _warn(_("警告"), busy_text)
            return 'handled'
        if getattr(target_tab, '_processing', False):
            _warn(_("警告"), _("正在处理中，请等待当前任务完成"))
            return 'handled'
        # 预检全局互斥锁（导出 worker 等不置 _scanning/_processing 的任务也可能持锁）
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
                # 目标内部锁竞争/文件失效守卫已给出提示：不覆盖目标原路径栏，
                # 并恢复源标签页选择（不留在目标页）
                self._restore_route_source_tab(notebook)
                return 'handled'
            # 幂等路径回写仅兼容 Mock 替身；目标已启动后此处失败不回滚路由结果
            try:
                target_tab.selected_directory.set(filepath)
            except Exception:
                log_exc()
            return 'started'
        except Exception:
            log_exc()
            self._restore_route_source_tab(notebook)
            return 'fallback'

    def _import_wrapper(self, filepath):
        try:
            a_list, b_list, gps_data, meta = load_scan_result(filepath)
            orig_source = meta.get('source_folder') or ''
            combined = a_list + b_list
            new_paths, loc_info = relocate_scan_result_paths(
                [info.path for info in combined], orig_source, filepath)
            for info, np in zip(combined, new_paths):
                info.path = np
            effective_source = (loc_info.get('new_root')
                                if loc_info.get('rebased_count') else orig_source)
            with self.app.lock:
                self.app.a.clear()
                self.app.a.extend(a_list)
                self.app.b.clear()
                self.app.b.extend(b_list)
                self.app.gps_data.clear()
                self.app.gps_data.extend(gps_data)
                self.app.initial_a_count = len(a_list)
                self.app.initial_b_count = len(b_list)
                self.app.processed_count = len(a_list) + len(b_list)
            self._scan_source_folder = effective_source
            if effective_source:
                self._last_scan_folder = effective_source
            wpd_meta = meta.get('only_process_with_date')
            if wpd_meta is not None:
                # 导入时同步恢复导出时的「只处理有原始日期的文件」选项，
                # 保证再次导出 .igtscan 时元数据不丢失；Tk 变量只在主线程写
                wpd_val = bool(wpd_meta)
                self._only_wpd_cache = wpd_val
                cb_var = getattr(self, 'only_process_with_date', None)
                if cb_var is not None:
                    self.root_after(
                        lambda v=wpd_val, var=cb_var: var.set(v))
            total = len(a_list) + len(b_list)
            summary = self._build_import_summary(
                filepath, a_list, b_list, gps_data, meta, loc_info=loc_info)
            self.root_after(lambda: self.progress_var.set(100))
            self.root_after(lambda: self.status_var.set(
                _("导入完成: ") + str(total) + _(" 个文件")))
            self.root_after(lambda: self.result_text.config(state='normal'))
            self.root_after(lambda s=summary: self.result_text.insert(
                tk.END, "\n\n" + s))
            self.root_after(lambda: self.result_text.see(tk.END))
            self.root_after(lambda: self.result_text.config(state='disabled'))
        except Exception as e:
            log_exc()
            reason = format_write_error(e, filepath, action='read')
            # 同步更新底部状态栏，避免弹窗关闭后仍一直显示「正在导入扫描结果...」
            self.root_after(lambda r=reason: self.status_var.set(
                _("失败: ") + r))
            self.root_after(lambda reason=reason: messagebox.showerror(
                _("错误"), _("导入扫描结果时出错: ") + reason))
        finally:
            self.root_after(
                lambda t=threading.current_thread(): self.update_ui_state(False, t))

    def _build_import_summary(self, filepath, a_list, b_list, gps_data, meta,
                              loc_info=None):
        summary = _("===== 扫描结果导入摘要 =====") + "\n"
        summary += _("来源文件") + ": " + os.path.basename(filepath) + "\n"
        if meta.get('source_folder'):
            summary += _("原扫描文件夹") + ": " + meta['source_folder'] + "\n"
        summary += format_relocation_notice(loc_info)
        summary += _("处理的图像总数: ") + str(len(a_list) + len(b_list)) + "\n"
        summary += _("有位置信息的图像: ") + str(len(a_list)) + "\n"
        summary += _("没有位置信息的图像: ") + str(len(b_list)) + "\n"
        if gps_data:
            summary += _("GPX轨迹点数: ") + str(len(gps_data)) + "\n"
        summary += "\n" + _("提示: 点击\"处理位置信息\"按钮为没有GPS坐标的图像分配位置信息。\n")
        summary += _("      点击\"显示结果\"按钮可查看或手动修改日期及GPS数据。\n")
        return summary

    def start_process_thread(self):
        if self.is_thread_running():
            messagebox.showwarning(_("处理中"), _("请等待当前任务完成"))
            return
        if not self.app.acquire_processing():
            messagebox.showwarning(_("处理中"), _("其他任务正在处理中，请等待完成"))
            return
        t = None
        try:
            # 用户可能输入非数字：非法输入时提示并还原为上次有效值，避免静默使用默认值。
            # 提示/回写控件自身异常也不能跳过放锁
            try:
                threshold = int(self.time_threshold.get())
            except Exception:
                try:
                    messagebox.showwarning(
                        _("输入错误"),
                        _("时间差阈值必须是整数，已还原为上次有效值: ") + str(self._threshold_min_cache),
                        parent=self.app.root)
                    self.time_threshold.set(self._threshold_min_cache)
                except Exception:
                    log_exc()
                self.app.release_processing()
                return
            if threshold < 0 or threshold == 0:
                # 0 分钟在匹配阶段会被静默替换为默认值，为避免用户
                # 期望"仅精确匹配"却实际按 30 分钟匹配，与负数一样直接拒绝
                try:
                    messagebox.showwarning(
                        _("输入错误"),
                        _("时间差阈值必须大于 0，已还原为上次有效值: ") + str(self._threshold_min_cache),
                        parent=self.app.root)
                    self.time_threshold.set(self._threshold_min_cache)
                except Exception:
                    log_exc()
                self.app.release_processing()
                return
            self._threshold_min_cache = threshold
            with self.app.lock:
                t = threading.Thread(
                    target=self._process_wrapper,
                    args=(), daemon=True)
                self.app.current_thread = t
            self._geo_process_active = True
            self._stop_event = threading.Event()
            self.update_ui_state(True)
            self.app.register_thread(t)
            t.start()
        except Exception:
            self._geo_process_active = False
            try:
                self.update_ui_state(False, t)
            except Exception:
                log_exc()
            self.app.release_processing()
            raise

    def _extract_wrapper(self, folder):
        try:
            self.extract_image_info(folder, only_wpd=getattr(self, '_only_wpd_cache', False))
        except Exception as e:
            log_exc()
            reason = format_write_error(e, folder)
            self.root_after(lambda reason=reason: messagebox.showerror(
                _("错误"), _("提取图像信息时出错: ") + reason))
        finally:
            schedule_folder_cleanup(folder)
            self.root_after(lambda t=threading.current_thread(): self.update_ui_state(False, t))

    def _process_wrapper(self):
        try:
            self.process_location_info()
        except Exception as e:
            log_exc()
            reason = format_write_error(e)
            self.root_after(lambda reason=reason: messagebox.showerror(
                _("错误"), _("处理位置信息时出错: ") + reason))
        finally:
            schedule_folder_cleanup(getattr(self, '_last_scan_folder', '') or '')
            self.root_after(lambda t=threading.current_thread(): self.update_ui_state(False, t))

    def root_after(self, callback):
        try:
            self.app.post_to_ui(callback)
        except Exception:
            log_exc()

    def show_messagebox(self, msg_type, title, message, parent=None):
        if parent is None:
            parent = self.app.root
        funcs = {
            'info': messagebox.showinfo,
            'warning': messagebox.showwarning,
            'error': messagebox.showerror,
            'askyesno': messagebox.askyesno,
        }
        return funcs.get(msg_type, messagebox.showinfo)(title, message, parent=parent)

    def extract_image_info(self, folder, only_wpd=False):
        if not os.path.isdir(folder):
            self.root_after(lambda f=folder: self.show_messagebox(
                "warning", _("警告"),
                _("文件不存在: ") + os.path.basename(str(f).rstrip(os.sep))))
            return
        # 记录当前扫描目录：处理线程收尾时据此自动清理写入残留
        self._last_scan_folder = folder
        self._scan_source_folder = folder
        self.root_after(lambda: self.result_text.config(state='normal'))
        self.root_after(lambda: self.result_text.insert(tk.END, "\n" + _("提取信息中...") + "\n"))
        self.root_after(lambda: self.result_text.see(tk.END))
        self.root_after(lambda: self.result_text.config(state='disabled'))

        # 节流：进度条按 1% 粒度更新，避免每个文件都排队 Tk 回调导致 UI 卡顿
        _last_pct = [None]
        _last_log_pct = [-1]

        def progress_callback(pct):
            p = int(pct)
            if _last_pct[0] != p or p >= 100:
                _last_pct[0] = p
                self.root_after(lambda: self.progress_var.set(p))

        def log_callback(done, total):
            # 日志按百分比节流（每 5% 或最后一次），万级文件时避免
            # 每个文件都往 UI 队列塞一条 lambda 造成主线程 Tcl 往返积压
            pct = int(done / total * 100)
            if pct > _last_log_pct[0] or done >= total:
                _last_log_pct[0] = pct
                self.root_after(lambda d=done, t=total: self.status_var.set(
                    _("提取进度: ") + str(d) + "/" + str(t)))

        a_list, b_list, gps_data, total_scanned, skipped_count = scan_folder(
            folder, progress_callback,
            only_process_with_date=only_wpd,
            log_callback=log_callback)

        # 目录中没有任何支持的图像（total_scanned == 0）：保留上次提取的
        # 图像结果与计数，避免用户已有数据被无提示清空（与 start_extract_thread
        # 的约定一致）。仅当本次解析出 GPX 轨迹点时更新 gps_data。
        if total_scanned == 0 and not a_list and not b_list:
            if gps_data:
                with self.app.lock:
                    self.app.gps_data.clear()
                    self.app.gps_data.extend(gps_data)
                self.root_after(lambda: (
                    self.status_var.set(_("提取完成: 仅解析到 GPX 轨迹点（已保留上次图像结果）")),
                    self.result_text.config(state='normal'),
                    self.result_text.insert(
                        tk.END, "\n" + _("未找到支持的图像文件，已更新 GPX 轨迹点（共 ")
                        + str(len(gps_data)) + _(" 个），已保留上次提取的图像结果。") + "\n"),
                    self.result_text.see(tk.END),
                    self.result_text.config(state='disabled'),
                ))
            else:
                self.root_after(lambda: (
                    self.status_var.set(_("提取完成: 未找到支持的图像或 GPX 文件（已保留上次提取结果）")),
                    self.result_text.config(state='normal'),
                    self.result_text.insert(
                        tk.END, "\n" + _("未找到支持的图像或 GPX 文件，已保留上次提取结果。") + "\n"),
                    self.result_text.see(tk.END),
                    self.result_text.config(state='disabled'),
                ))
            return

        with self.app.lock:
            self.app.a.clear()
            self.app.a.extend(a_list)
            self.app.b.clear()
            self.app.b.extend(b_list)
            self.app.gps_data.clear()
            self.app.gps_data.extend(gps_data)
            self.app.initial_a_count = len(a_list)
            self.app.initial_b_count = len(b_list)
            self.app.processed_count = total_scanned

        self.root_after(lambda: self.progress_var.set(100))

        if gps_data:
            self.root_after(lambda: (
                self.result_text.config(state='normal'),
                self.result_text.insert(
                    tk.END, _("从GPX文件中解析出 ") + str(len(gps_data)) + _(" 个GPS轨迹点。") + "\n\n"),
                self.result_text.config(state='disabled'),
            ))

        total_parts = []
        if a_list:
            total_parts.append(_("有位置信息的图像示例:"))
            fi = a_list[0]
            time_str = fi.dt.strftime('%Y-%m-%d %H:%M:%S') if fi.dt and fi.dt != datetime.min else _('未知')
            lat_str = f"{fi.latitude:.8f}" if fi.latitude is not None else _('未知')
            lon_str = f"{fi.longitude:.8f}" if fi.longitude is not None else _('未知')
            alt_str = f"{fi.altitude:.2f}m" if fi.altitude is not None else _('未知')
            total_parts.append(f"  {fi.filename}: " + _("时间") + f"={time_str}, " + _("位置") + f"=({lat_str}, {lon_str}), " + _("高度") + f"={alt_str}")
            if len(a_list) > 1:
                total_parts.append("  ... " + _("还有") + str(len(a_list) - 1) + _(" 个文件"))
        if b_list:
            total_parts.append(_("没有位置信息的图像示例:"))
            fi = b_list[0]
            time_str = fi.dt.strftime('%Y-%m-%d %H:%M:%S') if fi.dt and fi.dt != datetime.min else _('未知')
            size_str = f"{fi.file_size / 1024 / 1024:.2f}MB" if fi.file_size else _('未知')
            total_parts.append(f"  {fi.filename}: " + _("时间") + f"={time_str}, " + _("大小") + f"={size_str}")
            if len(b_list) > 1:
                total_parts.append("  ... " + _("还有") + str(len(b_list) - 1) + _(" 个文件"))
        summary = _("===== 提取结果摘要 =====") + "\n"
        if only_wpd:
            summary += _("扫描的图像总数: ") + str(total_scanned) + "\n"
            summary += _("有原始日期的文件: ") + str(total_scanned - skipped_count) + "\n"
            summary += _("跳过的文件(无原始日期): ") + str(skipped_count) + "\n"
        else:
            summary += _("处理的图像总数: ") + str(total_scanned) + "\n"
        summary += _("有位置信息的图像: ") + str(len(a_list)) + "\n"
        summary += _("没有位置信息的图像: ") + str(len(b_list)) + "\n"
        if gps_data:
            summary += _("GPX轨迹点数: ") + str(len(gps_data)) + "\n"
        summary += "\n"
        summary += "\n".join(total_parts)
        if total_parts:
            summary += "\n"
        summary += "\n" + _("提示: 点击\"处理位置信息\"按钮为没有GPS坐标的图像分配位置信息。\n")
        summary += _("      点击\"显示结果\"按钮可查看或手动修改日期及GPS数据。\n")
        self.root_after(lambda: self.result_text.config(state='normal'))
        self.root_after(lambda: self.result_text.insert(tk.END, "\n\n" + summary))
        self.root_after(lambda: self.result_text.see(tk.END))
        self.root_after(lambda: self.result_text.config(state='disabled'))
        self.root_after(lambda: self.progress_var.set(100))
        self.root_after(lambda: self.status_var.set(_("提取进度: ") + str(total_scanned) + "/" + str(total_scanned)))

    def process_location_info(self):
        # 互斥与按钮状态已由 start_process_thread 在启动时设置
        with self.app.lock:
            has_b = bool(self.app.b)
            has_a = bool(self.app.a)
            has_gps = bool(self.app.gps_data)
        if not has_b and not has_gps:
            self.root_after(lambda: self.show_messagebox("info", _("提示"), _("没有需要处理位置信息的图像和GPS数据")))
            return
        if not has_a and not has_gps:
            self.root_after(lambda: self.show_messagebox("info", _("提示"), _("没有可用于参考的位置信息")))
            return

        threshold = getattr(self, '_threshold_min_cache', DEFAULT_TIME_THRESHOLD_MINUTES)
        if threshold <= 0:
            threshold = DEFAULT_TIME_THRESHOLD_MINUTES

        self.root_after(lambda: self.result_text.config(state='normal'))
        self.root_after(lambda: self.result_text.delete(1.0, tk.END))
        self.root_after(
            lambda: self.result_text.insert(
                tk.END,
                _("正在处理位置信息...") + "\n\n"))
        self.root_after(lambda: self.result_text.see(tk.END))

        # 节流：进度按 1% 粒度、日志每 20 个文件更新一次
        _last_pct = [None]
        _log_count = [0]
        _stop_ev = getattr(self, '_stop_event', None)

        def _cancelled():
            return _stop_ev is not None and _stop_ev.is_set()

        def progress_callback(pct, processed=0, total=0, label=None):
            if _cancelled():
                # 停止置位后不再回写进度/状态，避免覆盖「操作被取消」
                return
            p = int(pct)
            if _last_pct[0] != p or p >= 100:
                _last_pct[0] = p
                self.root_after(lambda: self.progress_var.set(p))
            if total > 0:
                _log_count[0] += 1
                if _log_count[0] % 20 == 0 or processed >= total:
                    text = (label or _('比对进度')) + _(": ") + str(processed) + "/" + str(total)
                    self.root_after(
                        lambda t=text: self.status_var.set(t))

        def iteration_callback(iteration, max_iter):
            if _cancelled():
                return
            self.root_after(
                lambda i=iteration, m=max_iter: self.status_var.set(
                    _("迭代 ") + str(i) + "/" + str(m)))
            self.root_after(
                lambda: self.result_text.insert(
                    tk.END, _("===== 迭代 ") + str(iteration) + "/" + str(max_iter) + _(" =====\n")))
            self.root_after(lambda: self.result_text.see(tk.END))

        # 处理阶段日志按 20 条合并成一批投递：写盘阶段对每个文件都会
        # 回调一次（万级文件会产生数万条 Tk 回调），逐条插入+see 会
        # 阻塞主线程且 Text 无限增长。合并后 Tk 往返减少 20 倍。
        # _LogBatcher 内部加锁：log_callback 由多个写盘线程并发调用，
        # 无锁的 append/清空会把同一批日志重复投递或读到半清空列表
        _log_batcher = _LogBatcher(
            lambda b: self.root_after(lambda: (
                self.result_text.insert(tk.END, b + "\n"),
                self.result_text.see(tk.END))))
        log_callback = _log_batcher.append

        updated, a_list, b_list = process_location_info(
            self.app.a, self.app.b, self.app.gps_data,
            threshold_minutes=threshold,
            progress_callback=progress_callback,
            iteration_callback=iteration_callback,
            log_callback=log_callback,
            lock=self.app.lock,
            should_stop=(_stop_ev.is_set if _stop_ev is not None else None),
        )

        with self.app.lock:
            if a_list is not self.app.a:
                self.app.a.clear()
                self.app.a.extend(a_list)
            if b_list is not self.app.b:
                self.app.b.clear()
                self.app.b.extend(b_list)
            self.app.updated_count = updated

        # 收尾：把不足一满批的剩余日志一次性刷入界面
        _log_batcher.flush()

        stopped = _cancelled()
        title = ("===== " + _("操作被取消") + " =====") if stopped else _("===== 处理完成 =====")
        summary = "\n" + title + "\n"
        summary += _("更新文件总数: ") + str(updated) + "\n"
        summary += _("剩余没有位置信息的文件: ") + str(len(b_list)) + "\n"
        self.root_after(lambda: self.result_text.insert(tk.END, summary))
        self.root_after(lambda: self.result_text.see(tk.END))
        self.root_after(lambda: self.result_text.config(state='disabled'))
        if stopped:
            self.root_after(lambda: self.status_var.set(_("操作被取消")))
        else:
            self.root_after(lambda: self.progress_var.set(100))

    def show_location_in_map(self, file_info):
        if file_info.latitude is None or file_info.longitude is None:
            return
        import webbrowser
        from config import AMAP_URL, BMAP_URL, TMAP_URL, APPLE_MAPS_URL
        from utils.coord_utils import wgs84_to_gcj02, wgs84_to_bd09
        lat, lon = file_info.latitude, file_info.longitude
        # 照片 EXIF 坐标为 WGS84；高德/腾讯/Apple 地图（中国大陆）使用 GCJ-02，
        # 百度地图使用 BD-09。海外及港澳台坐标转换函数会原样返回。
        gcj_lat, gcj_lon = wgs84_to_gcj02(lat, lon)
        bd_lat, bd_lon = wgs84_to_bd09(lat, lon)
        map_label = urllib.parse.quote(_location_map_label(file_info))

        # 以原程序 Windows 下的网站与顺序为准，Windows / macOS 保持完全一致：
        # Apple 地图 → 高德地图 → 百度地图 → 腾讯地图 → OpenStreetMap
        # （照片 EXIF 坐标为 WGS84；Apple / 高德 / 腾讯按 GCJ-02 传参，
        # 百度按 BD-09 传参，OSM 使用原始 WGS84；标注文字均使用文件名）
        apple_url = APPLE_MAPS_URL.format(lat=gcj_lat, lon=gcj_lon, name=map_label)
        amap_url = AMAP_URL.format(lon=gcj_lon, lat=gcj_lat, name=map_label)
        bmap_url = BMAP_URL.format(lat=bd_lat, lon=bd_lon, name=map_label)
        urls = [
            apple_url,
            amap_url,
            bmap_url,
            TMAP_URL.format(lat=gcj_lat, lon=gcj_lon, name=map_label),
        ]
        # OpenStreetMap 使用原始 WGS84 坐标，无需转换
        urls.append(f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=15/{lat}/{lon}")

        for url in urls:
            try:
                # webbrowser.open 失败时返回 False 而非抛异常：
                # 必须检查返回值，否则首条 URL 打不开时后续备选永远不会尝试
                if webbrowser.open(url):
                    return
            except Exception:
                log_exc()
                continue
        messagebox.showwarning(_("警告"), _("无法打开地图链接，请检查默认浏览器设置"),
                               parent=self.app.root)

    def show_results(self):
        if self.is_thread_running():
            messagebox.showwarning(_("处理中"), _("请等待当前任务完成"))
            return
        with self.app.lock:
            has_data = bool(self.app.a) or bool(self.app.b)
        if not has_data:
            self.show_messagebox("info", _("提示"), _("请先提取图像信息"))
            return

        if self.result_window:
            try:
                if self.result_window.window.winfo_exists():
                    self.result_window.refresh()
                    self.result_window.window.lift()
                    return
            except Exception:
                log_exc()

        from ui.results_window import ResultsWindow
        self.result_window = ResultsWindow(self)

    def export_results(self):
        if self.is_thread_running():
            messagebox.showwarning(_("处理中"), _("请等待当前任务完成"))
            return
        if getattr(self, '_exporting', False):
            messagebox.showwarning(_("处理中"), _("正在导出，请稍候"))
            return
        with self.app.lock:
            has_data = bool(self.app.a) or bool(self.app.b)
        if not has_data:
            self.show_messagebox("info", _("提示"), _("没有可导出的数据，请先提取图像信息"))
            return

        from ui.native_dialog import asksavefilename
        export_file = asksavefilename(
            title=_("导出结果"),
            defaultextension=".gpx",
            filetypes=[
                (_("GPX文件"), "*.gpx"),
                (_("文本文件"), "*.txt"), (_("CSV文件"), "*.csv"),
                (_("JSON文件"), "*.json"),
                (_("扫描结果"), "*" + SCAN_RESULT_EXTENSION),
                (_("所有文件"), "*.*"),
            ],
            parent=self.app.root
        )
        if not export_file:
            return

        # 主线程只弹保存对话框；写盘移入 worker 线程，避免万级文件时
        # 逐条写盘冻结 UI。导出纳入全局处理互斥（防止导出期间后台任务回填
        # 对象属性），并在锁下为每个结果对象创建独立值副本（copy.copy）：
        # 导出线程只读副本，不会读到被并发改写的中间态（对象引用浅拷贝时
        # 同一份 CSV/JSON 可能出现前几行旧值、后几行新值的撕裂）
        if not self.app.acquire_processing():
            messagebox.showwarning(_("处理中"), _("其他任务正在处理中，请等待完成"))
            return
        try:
            (a_snap, b_snap, gps_data_list,
             init_a, init_b, upd) = _snapshot_export_data(self.app)
            ext = os.path.splitext(export_file)[1].lower()
        except Exception:
            self.app.release_processing()
            raise

        def worker():
            try:
                if ext == SCAN_RESULT_EXTENSION:
                    export_scan_result(
                        export_file, a_snap, b_snap, gps_data_list,
                        source_folder=(getattr(self, '_scan_source_folder', None)
                                       or getattr(self, '_last_scan_folder', None)),
                        only_process_with_date=getattr(self, '_only_wpd_cache', None))
                elif ext == '.csv':
                    export_to_csv(export_file, a_snap, b_snap)
                elif ext == '.json':
                    export_to_json(export_file, a_snap, b_snap, gps_data_list)
                elif ext == '.gpx':
                    export_to_gpx(export_file, a_snap)
                else:
                    stats = generate_statistics(
                        a_snap, b_snap, gps_data_list,
                        initial_a_count=init_a,
                        initial_b_count=init_b,
                        updated_count=upd)
                    export_to_txt(export_file, a_snap, b_snap,
                                gps_data_list, stats)
                self.app.post_to_ui(lambda: self.show_messagebox(
                    "info", _("导出成功"),
                    _("结果已成功导出到:\n") + export_file))
            except Exception as e:
                log_exc()
                reason = format_write_error(e, export_file)
                self.app.post_to_ui(lambda reason=reason: self.show_messagebox(
                    "error", _("导出失败"),
                    _("导出时发生错误:\n") + reason))
            finally:
                # 导出结束恢复按钮；期间若有后台任务启动，
                # 按钮状态由 update_ui_state 统一管理，不覆盖
                self.app.post_to_ui(lambda: self._btn_export.config(
                    state="disabled" if self.is_thread_running() else "normal"))
                self.app.post_to_ui(lambda: setattr(self, '_exporting', False))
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
