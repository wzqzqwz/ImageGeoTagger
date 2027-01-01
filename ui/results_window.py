"""结果显示窗口（带标签页界面）"""

import tkinter as tk
from tkinter import ttk
from ui import custom_msgbox as messagebox
import os
import platform
import threading
import weakref
from datetime import datetime

from ui.dialogs import (
    EditCoordinatesDialog, BatchDateEditDialog,
    BatchLocationEditDialog, EditShootingDateDialog, GpxPointDetails,
    format_delete_failure_lines,
)
from utils.recycle_bin import send_to_recycle_bin, delete_files_permanently
from utils.platform_utils import open_file_with_system, show_file_in_explorer
from services.export_service import (
    generate_statistics
)
from ui.tk_safe import pulse_progress, safe_after
from ui.slideshow import SlideshowWindow
from utils.i18n import _
from utils.logging_utils import log_exc, log_warning
from utils.exif_utils import has_pending_restore
from utils.cleanup_utils import is_protected_backup_path
from utils.media_utils import format_gps_coord, format_gps_for_clipboard
from utils.datetime_utils import parse_any_datetime

# 已打开的结果窗口（弱引用）：语言切换时由 MainWindow._switch_lang 重译
_OPEN_RESULT_WINDOWS = weakref.WeakSet()


def retranslate_open_result_windows():
    """语言切换时重译所有已打开的结果窗口（已关闭/异常窗口跳过）"""
    for win in list(_OPEN_RESULT_WINDOWS):
        try:
            win.retranslate()
        except Exception:
            log_exc()


def _location_search_text(latitude, longitude):
    """位置搜索匹配文本

    同时覆盖表格「位置」列显示格式 "(lat, lon)" 与紧凑格式 "lat,lon"，
    用户照显示文本复制/粘贴或直接输入紧凑坐标都能命中。
    """
    lat_s = format_gps_coord(latitude)
    lon_s = format_gps_coord(longitude)
    return f"({lat_s}, {lon_s})\n{lat_s},{lon_s}"


class ResultsWindow:
    """处理结果展示窗口"""

    def __init__(self, geo_tab):
        self.geo_tab = geo_tab
        self.app = geo_tab.app
        self.window = tk.Toplevel(geo_tab.app.root)
        self.window.transient(geo_tab.app.root)
        self.window.title(_("处理结果详情"))
        ww, wh = 650, 600
        pw, ph = geo_tab.app.root.winfo_width(), geo_tab.app.root.winfo_height()
        px, py = geo_tab.app.root.winfo_rootx(), geo_tab.app.root.winfo_rooty()
        x = px + (pw - ww) // 2
        y = py + (ph - wh) // 2
        self.window.geometry(f"{ww}x{wh}+{x}+{y}")

        style = ttk.Style(self.window)
        from tkinter import font as _tkfont
        _default_font = _tkfont.nametofont("TkDefaultFont")
        style.configure("Treeview", rowheight=_default_font.metrics("linespace") + 4)

        self.notebook = ttk.Notebook(self.window)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=8, pady=(8, 2))

        self._progress_tab_types = ('with_location', 'without_location')

        progress_frame = ttk.Frame(self.window)
        progress_frame.pack(fill=tk.X, padx=8, pady=(0, 8))

        self._idle_progress_text = _("就绪")
        self.progress_label = ttk.Label(progress_frame, text=self._idle_progress_text)
        self.progress_label.pack(side=tk.LEFT, padx=(0, 5))

        self.progress_bar = ttk.Progressbar(
            progress_frame, orient=tk.HORIZONTAL, length=400,
            mode='determinate')
        self.progress_bar.pack(side=tk.RIGHT)

        def _resize_bar(event):
            if event.widget is self.window:
                bw = int(self.window.winfo_width() * 0.6)
                self.progress_bar.configure(length=max(bw, 100))
        self.window.bind('<Configure>', _resize_bar, add='+')

        self._tab_trees = {}
        self._tab_frames = {}
        self._tab_indices = {}
        # 语言切换重译：[(widget, 翻译键)] 与树控件上的 _retranslate 回调
        self._static_texts = []
        self._gpx_empty_label = None

        self._tab_indices['with_location'] = len(self.notebook.tabs())
        self._setup_tab(self.notebook, _("有位置信息"), self.app.a, 'with_location')
        self._tab_indices['without_location'] = len(self.notebook.tabs())
        self._setup_tab(self.notebook, _("无位置信息"), self.app.b, 'without_location')
        self._tab_indices['gpx'] = len(self.notebook.tabs())
        self._setup_gpx_tab(self.notebook)
        self._tab_indices['stats'] = len(self.notebook.tabs())
        self._setup_stats_tab(self.notebook)

        self.notebook.bind('<<NotebookTabChanged>>', self._on_tab_changed)
        self._update_progress_visibility()

        def on_close():
            _OPEN_RESULT_WINDOWS.discard(self)
            self.geo_tab.result_window = None
            try:
                self.window.destroy()
            except Exception:
                log_exc()
        self.window.protocol("WM_DELETE_WINDOW", on_close)

        self.window.update_idletasks()
        max_req = 0
        for tab_frame in self._tab_frames.values():
            try:
                max_req = max(max_req, tab_frame.winfo_reqwidth())
            except Exception:
                pass
        new_w = min(max(max_req + 40, 650), 1200)
        pw, ph = geo_tab.app.root.winfo_width(), geo_tab.app.root.winfo_height()
        px, py = geo_tab.app.root.winfo_rootx(), geo_tab.app.root.winfo_rooty()
        x = px + (pw - new_w) // 2
        y = py + (ph - wh) // 2
        self.window.geometry(f"{new_w}x{wh}+{x}+{y}")
        _OPEN_RESULT_WINDOWS.add(self)

    def _get_gpx_data_list(self):
        return [p.to_dict() if hasattr(p, 'to_dict') else p
                for p in self.app.gps_data]

    def _on_tab_changed(self, event=None):
        self._update_progress_visibility()
        # 切换到统计页时刷新统计（数据在编辑/删除后可能已变化）
        sel = self.notebook.select()
        if sel:
            try:
                frame = self.notebook.nametowidget(sel)
                refresh = getattr(frame, '_refresh_stats', None)
                if refresh:
                    refresh()
            except Exception:
                log_exc()

    def _update_progress_visibility(self):
        sel = self.notebook.select()
        if not sel:
            return
        frame = self.notebook.nametowidget(sel)
        tab_type = getattr(frame, '_tab_type', None)
        show = tab_type in self._progress_tab_types
        self.progress_label.master.pack_forget()
        if show:
            self.progress_label.master.pack(fill=tk.X, padx=8, pady=(0, 8))

    def retranslate(self):
        """语言切换后重译已打开的结果窗口（标题/列头/标签页/控件与行内容）"""
        if not self._window_alive():
            return
        try:
            self.window.title(_("处理结果详情"))
        except Exception:
            log_exc()
        # 仅当进度标签仍显示初始「就绪」时同步译文；保留操作结果等动态文案
        try:
            current = self.progress_label.cget('text')
        except Exception:
            current = None
        if (current is not None
                and current == getattr(self, '_idle_progress_text', None)):
            try:
                self._idle_progress_text = _("就绪")
                self.progress_label.config(text=self._idle_progress_text)
            except Exception:
                log_exc()
        static_texts = getattr(self, '_static_texts', None)
        if isinstance(static_texts, list):
            for widget, key in list(static_texts):
                try:
                    widget.config(text=_(key))
                except Exception:
                    pass
        tabs = getattr(self, '_tab_trees', None)
        if isinstance(tabs, dict):
            for tree in list(tabs.values()):
                cb = getattr(tree, '_retranslate', None)
                if callable(cb):
                    try:
                        cb()
                    except Exception:
                        log_exc()
        empty_label = getattr(self, '_gpx_empty_label', None)
        if empty_label is not None:
            try:
                empty_label.config(
                    text=_("没有GPX轨迹数据\n\n请确保所选文件夹中包含.gpx格式的轨迹文件"))
            except Exception:
                pass
        idx_stats = getattr(self, '_tab_indices', {}).get('stats')
        if idx_stats is not None and idx_stats < len(self.notebook.tabs()):
            try:
                self.notebook.tab(idx_stats, text=_("统计信息"))
            except Exception:
                log_exc()
        # 刷新两个列表标签页（标题计数/行内本地化文本）、GPX 与统计内容
        self.refresh()

    def _setup_tab(self, notebook, title, data_list, tab_type):
        frame = ttk.Frame(notebook)
        frame._tab_type = tab_type
        notebook.add(frame, text="{} ({})".format(title, len(data_list)))

        search_frame = ttk.Frame(frame)
        search_frame.pack(fill=tk.X, padx=5, pady=(0, 3))

        lbl_search = ttk.Label(search_frame, text=_("搜索:"))
        lbl_search.pack(side=tk.LEFT)
        self._static_texts.append((lbl_search, "搜索:"))
        search_var = tk.StringVar()
        ttk.Entry(search_frame, textvariable=search_var,
                  width=30).pack(side=tk.LEFT, padx=(5, 10))

        opts_frame = ttk.Frame(search_frame)
        opts_frame.pack(side=tk.LEFT)
        search_fn = tk.BooleanVar(value=True)
        search_tm = tk.BooleanVar(value=True)
        search_loc = tk.BooleanVar(value=True)
        chk_fn = ttk.Checkbutton(opts_frame, text=_("文件名"),
                                 variable=search_fn)
        chk_fn.pack(side=tk.LEFT, padx=(0, 5))
        chk_tm = ttk.Checkbutton(opts_frame, text=_("时间"),
                                 variable=search_tm)
        chk_tm.pack(side=tk.LEFT, padx=(0, 5))
        chk_loc = ttk.Checkbutton(opts_frame, text=_("位置"),
                                  variable=search_loc)
        chk_loc.pack(side=tk.LEFT, padx=(0, 5))
        self._static_texts.extend([
            (chk_fn, "文件名"), (chk_tm, "时间"), (chk_loc, "位置")])

        sort_column = None
        sort_reverse = False

        columns = ('seq', 'filename', 'time', 'loc', 'size')
        tree = ttk.Treeview(frame, columns=columns, show='headings', height=14,
                            selectmode='extended')

        header_keys = {'seq': '序号', 'filename': '文件名', 'time': '拍摄时间',
                       'loc': 'GPS坐标', 'size': '文件大小'}
        headers = {col: _(key) for col, key in header_keys.items()}
        col_widths = {'seq': 45, 'filename': 130, 'time': 140, 'loc': 180, 'size': 65}

        def _get_sort_key(item, col):
            if col == 'seq':
                return 0
            if col == 'filename':
                return item.filename.lower() if item.filename else ''
            if col == 'time':
                return parse_any_datetime(item.dt) or datetime.min
            if col == 'loc':
                if item.latitude is not None:
                    return (item.latitude, item.longitude)
                return (999, 999)
            if col == 'size':
                return item.file_size if item.file_size else 0
            return ''

        def update_sort_indicators():
            for col in columns:
                txt = headers[col]
                if col == sort_column:
                    ind = " ↓" if sort_reverse else " ↑"
                    tree.heading(col, text=txt + ind)
                else:
                    tree.heading(col, text=txt)

        def retranslate_headers():
            for col, key in header_keys.items():
                headers[col] = _(key)
            update_sort_indicators()

        tree._retranslate = retranslate_headers

        def apply_current_sort():
            if sort_column:
                filtered_data.sort(key=lambda x: _get_sort_key(x, sort_column),
                                   reverse=sort_reverse)
            update_display()

        def on_sort_column(col):
            nonlocal sort_column, sort_reverse
            # 序号列没有稳定排序键（_get_sort_key 恒为 0），
            # 点击只会抖动行序，直接忽略
            if col == 'seq':
                return
            # 排序前按对象记住选中（此路径不经过 do_search）
            remember_selection()
            if sort_column == col:
                sort_reverse = not sort_reverse
            else:
                sort_column = col
                sort_reverse = False
            apply_current_sort()
            update_sort_indicators()

        for col in columns:
            tree.heading(col, text=headers[col],
                         command=lambda c=col: on_sort_column(c))
            tree.column(col, width=col_widths[col],
                        anchor=tk.CENTER if col in ('seq', 'time', 'size') else tk.W,
                        stretch=(col in ('filename', 'loc')))

        scrollbar = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)

        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(5, 0), pady=(0, 3))
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y, pady=(0, 3))

        original_data = sorted(data_list.copy(),
                               key=lambda x: parse_any_datetime(x.dt) or datetime.min)
        filtered_data = original_data.copy()

        def _format_row(i, item):
            dt = parse_any_datetime(item.dt)
            time_str = dt.strftime('%Y-%m-%d %H:%M:%S') if dt and dt != datetime.min else _('未知时间')
            loc_str = _("无位置信息")
            if item.latitude is not None and item.longitude is not None:
                loc_str = f"({format_gps_coord(item.latitude)}, {format_gps_coord(item.longitude)})"
                if item.altitude is not None:
                    loc_str += f", {format_gps_coord(item.altitude)}m"
            size_str = f"{item.file_size / 1024 / 1024:.2f} MB" if item.file_size else _("未知")
            return (i + 1, item.filename, time_str, loc_str, size_str)

        saved_selection = []

        def remember_selection():
            # 在 filtered_data 被替换/重排之前，把当前选中按文件对象记录下来
            # （Treeview 选中按 iid 记录，重排后 iid 会指向别的行，
            # 必须在旧数据仍可解析时捕获，供 update_display 按对象恢复）
            nonlocal saved_selection
            saved_selection = []
            try:
                for iid in tree.selection():
                    try:
                        idx = tree.index(iid)
                    except tk.TclError:
                        continue
                    if 0 <= idx < len(filtered_data):
                        saved_selection.append(filtered_data[idx])
            except Exception:
                saved_selection = []

        def update_display():
            # 行级增量更新：仅更新值/新增/删除尾部行，避免大列表时整树重建
            children = tree.get_children()
            n_old = len(children)
            n_new = len(filtered_data)
            common = min(n_old, n_new)
            for i in range(common):
                tree.item(children[i], values=_format_row(i, filtered_data[i]))
            for i in range(common, n_new):
                tree.insert('', 'end', values=_format_row(i, filtered_data[i]))
            for i in range(common, n_old):
                tree.delete(children[i])
            # 记录与树行顺序一致的文件对象：编辑对话框保存时按对象重定位
            # 当前行，避免刷新/重排后使用创建菜单时的旧 iid 误删/误改他行
            try:
                tree._row_objects = list(filtered_data)
            except Exception:
                log_exc()
            # 按对象恢复选中：仍在列表中的保留选中，已移出/被删的取消选中
            if saved_selection:
                wanted = set(id(o) for o in saved_selection)
                new_sel = [tree.get_children()[i]
                           for i, item in enumerate(filtered_data)
                           if id(item) in wanted]
                tree.selection_set(*new_sel)
                saved_selection.clear()

        search_job = [None]

        def do_search():
            search_job[0] = None
            # 防抖期间窗口可能已被关闭：先确认 tree 存活，
            # 避免在已销毁的 Treeview 上执行 Tcl 调用抛 TclError
            try:
                if not tree.winfo_exists():
                    return
            except Exception:
                return
            text = search_var.get().lower().strip()
            # 旧 filtered_data 即将被替换：先按对象记住选中
            remember_selection()
            filtered_data.clear()
            if not text:
                filtered_data.extend(original_data)
            else:
                for item in original_data:
                    match = False
                    if search_fn.get() and text in item.filename.lower():
                        match = True
                    if search_tm.get():
                        dt = parse_any_datetime(item.dt)
                        if dt and text in dt.strftime('%Y-%m-%d %H:%M:%S').lower():
                            match = True
                    if search_loc.get() and item.latitude is not None:
                        if text in _location_search_text(
                                item.latitude, item.longitude):
                            match = True
                    if match:
                        filtered_data.append(item)
            apply_current_sort()

        def perform_search(*args):
            # 防抖：连续输入时延迟 150ms 再执行过滤，避免大列表每次按键全量扫描
            if search_job[0] is not None:
                try:
                    tree.after_cancel(search_job[0])
                except Exception:
                    pass
            # safe_after：结果窗口已关闭时静默跳过注册与触发；
            # 不复用同步回退路径（窗口销毁时同步执行同样会抛 TclError）
            search_job[0] = safe_after(tree, 150, do_search)

        search_var.trace_add('write', perform_search)
        search_fn.trace_add('write', perform_search)
        search_tm.trace_add('write', perform_search)
        search_loc.trace_add('write', perform_search)
        update_display()

        def on_double_click(event):
            item_id = tree.selection()[0] if tree.selection() else None
            if not item_id:
                return
            try:
                idx = tree.index(item_id)
            except tk.TclError:
                # 行已随刷新失效：跳过，避免双击时崩溃
                return
            if 0 <= idx < len(filtered_data):
                EditCoordinatesDialog(
                    self.app, filtered_data[idx], tree, item_id,
                    self.window, self)

        tree.bind('<Double-1>', on_double_click)

        def show_context_menu(event):
            item_id = tree.identify_row(event.y)
            if not item_id:
                return
            sel = tree.selection()
            if item_id not in sel:
                tree.selection_set(item_id)
                sel = [item_id]

            menu = tk.Menu(tree, tearoff=0)

            if len(sel) == 1:
                try:
                    idx = tree.index(sel[0])
                except tk.TclError:
                    # 行已随刷新失效：菜单无可用目标，直接返回
                    return
                if 0 <= idx < len(filtered_data):
                    fi = filtered_data[idx]
                    # 菜单创建时解析为文件对象：点击菜单时若列表已刷新，
                    # 旧 iid 可能指向另一个文件，删除/编辑会误伤
                    sel_objs = [fi]
                    menu.add_command(label=_("打开"),
                                     command=lambda p=fi.path: self._open_file_with_system(p))
                    menu.add_command(
                        label=_("按顺序播放"),
                        command=lambda fi=fi: self._play_in_order(
                            filtered_data, fi))
                    if fi.latitude is not None and fi.longitude is not None:
                        menu.add_command(
                            label=_("在地图中显示位置"),
                            command=lambda: self.geo_tab.show_location_in_map(fi))
                    else:
                        menu.add_command(
                            label=_("在地图上选择位置"),
                            command=lambda fi=fi: self._open_edit_with_map(
                                fi, tree, sel[0]))
                    menu.add_separator()
                    menu.add_command(
                        label=_("显示文件位置"),
                        command=lambda p=fi.path: self._show_file_in_explorer(p))
                    menu.add_command(
                        label=_("编辑位置信息"),
                        command=lambda fi=fi: EditCoordinatesDialog(
                            self.app, fi, tree, sel[0], self.window, self))
                    menu.add_command(
                        label=_("编辑拍摄日期"),
                        command=lambda: EditShootingDateDialog(
                            self.app, fi, tree, sel[0], self.window, self))
                    menu.add_separator()
                    menu.add_command(
                        label=_("从序列中删除"),
                        command=lambda objs=sel_objs: self._remove_items(tree, objs, filtered_data))
                    menu.add_command(
                        label=_("从磁盘中删除"),
                        command=lambda objs=sel_objs: self._delete_items(tree, objs, filtered_data))
            else:
                # 菜单创建时一次性解析文件对象：sel 里的 iid 可能在后续
                # 增删/刷新后失效（tree.index 抛 TclError），延迟到点击时
                # 再解析会导致对象列表为空或错位
                sel_objs = self._resolve_items(tree, sel, filtered_data)
                if not sel_objs:
                    return
                menu.add_command(
                    label=_("按顺序播放"),
                    command=lambda objs=sel_objs: self._play_selected_in_order(
                        filtered_data, objs))
                menu.add_separator()
                menu.add_command(label=_("从序列中删除"),
                                 command=lambda objs=sel_objs: self._remove_items(tree, objs, filtered_data))
                menu.add_command(label=_("从磁盘中删除"),
                                 command=lambda objs=sel_objs: self._delete_items(tree, objs, filtered_data))
                menu.add_separator()
                menu.add_command(
                    label=_("批量修改拍摄日期"),
                    command=lambda objs=sel_objs: BatchDateEditDialog(
                        self.app, objs, tree))
                menu.add_command(
                    label=_("批量修改位置信息"),
                    command=lambda objs=sel_objs: BatchLocationEditDialog(
                        self.app, objs, tree))

            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                menu.grab_release()

        if platform.system() == "Darwin":
            tree.bind("<Button-2>", show_context_menu)
            tree.bind("<Control-Button-1>", show_context_menu)
            tree.bind("<Button-3>", show_context_menu)
        else:
            tree.bind("<Button-3>", show_context_menu)

        def sync_search(data_snapshot=None):
            nonlocal original_data
            if data_snapshot is not None:
                original_data = sorted(data_snapshot,
                                       key=lambda x: parse_any_datetime(x.dt) or datetime.min)
            elif tab_type == 'with_location':
                with self.app.lock:
                    original_data = sorted(list(self.app.a),
                                           key=lambda x: parse_any_datetime(x.dt) or datetime.min)
            else:
                with self.app.lock:
                    original_data = sorted(list(self.app.b),
                                           key=lambda x: parse_any_datetime(x.dt) or datetime.min)
            perform_search()

        tree.sync_search = sync_search
        self._tab_trees[tab_type] = tree

    def _resolve_items(self, tree, selected_items, filtered_data):
        items = []
        for item_id in selected_items:
            try:
                idx = tree.index(item_id)
            except tk.TclError:
                # 行已随上次刷新失效：跳过，不再让整个操作静默失败
                continue
            if 0 <= idx < len(filtered_data):
                items.append(filtered_data[idx])
        return items

    def _remove_items(self, tree, selected_items, filtered_data):
        # selected_items 已由右键菜单在创建时解析为文件对象
        # （菜单点击时 iid 可能已随刷新失效，不能再按 iid 解析）
        items = selected_items

        if not items:
            return

        if not messagebox.askyesno(_("确认删除"),
                                    _("确定要从序列中删除 ") + str(len(items)) + _(" 个文件吗？"),
                                    parent=self.window):
            return

        with self.app.lock:
            for item in items:
                if item in self.app.a:
                    self.app.a.remove(item)
                if item in self.app.b:
                    self.app.b.remove(item)

        self.refresh()
        self.progress_label.config(text="")
        self.progress_bar['value'] = 25
        pulse_progress(self.window, self.progress_bar, self.progress_label,
                       _("已从序列中删除 ") + str(len(items)) + _(" 个文件"))

    def _delete_items(self, tree, selected_items, filtered_data):
        # selected_items 已由右键菜单在创建时解析为文件对象，
        # 不再按 iid 二次解析（菜单点击时 iid 可能已失效）
        items = list(selected_items or [])

        if not items:
            return

        # 延迟恢复保护中的备份 / 原文件尚待自动恢复的文件不能移入回收站：
        # 否则自动恢复会在原路径把已「删除」的文件还原（与日期页口径一致）
        if any(is_protected_backup_path(getattr(i, 'path', '') or '')
               for i in items):
            items = [i for i in items
                     if not is_protected_backup_path(getattr(i, 'path', '') or '')]
            messagebox.showwarning(
                _("警告"), _("备份正处于延迟恢复保护中，已跳过"),
                parent=self.window)
        if any(has_pending_restore(getattr(i, 'path', None)) for i in items):
            items = [i for i in items
                     if not has_pending_restore(getattr(i, 'path', None))]
            messagebox.showwarning(
                _("警告"), _("部分文件上次写入失败、原文件尚待自动恢复，已跳过"),
                parent=self.window)
        if not items:
            return

        count = len(items)
        if count > 1:
            msg = _("确定要将这 ") + str(count) + _(" 个文件移至回收站吗？")
        else:
            msg = _("确定要将这个文件移至回收站吗？")
        if not messagebox.askyesno(_("确认移至回收站"), msg, parent=self.window):
            return

        # 全局互斥：防止与后台 GEO/日期处理正写盘时移动文件导致数据损坏
        if not self.app.acquire_processing():
            messagebox.showwarning(_("警告"), _("其他任务正在处理中，请等待完成"), parent=self.window)
            return
        # 去重：同一路径被选中多次时只删除一次，避免重复删除误报失败。
        # 去重也在保护 try 内完成：若迭代 items 抛异常必须释放全局互斥锁
        try:
            seen = set()
            paths = []
            for i in items:
                p = i.path if hasattr(i, 'path') else None
                if p is not None and p not in seen:
                    seen.add(p)
                    paths.append(p)
        except Exception:
            self.app.release_processing()
            raise

        def worker():
            skipped_protected = []
            skipped_pending = []
            # 顶层兜底：回收站调用异常时线程不能静默死亡，
            # 否则 release_processing 永不执行、全局互斥锁被永久占用
            try:
                # 二次保护检查：确认弹窗/等待互斥锁期间新进入延迟恢复保护
                # 的备份或待恢复文件不移走，也不从结果列表移除
                skipped_protected = [p for p in paths
                                     if is_protected_backup_path(p)]
                skipped_pending = [p for p in paths
                                   if has_pending_restore(p)]
                skip_set = set(skipped_protected) | set(skipped_pending)
                run_paths = [p for p in paths if p not in skip_set]
                if run_paths:
                    # RAW 的 GPS 可能存于 <file>.xmp sidecar：一并移入回收站，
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
                else:
                    failed = []
                    success = 0
                paths_cb = run_paths
            except Exception as e:
                log_exc()
                # 兜底必须保存全路径：_apply_delete_results 用全路径
                # 与列表项匹配，存 basename 会导致"文件未删但列表全移除"
                success, failed = 0, [(p, str(e)) for p in paths]
                paths_cb = paths
            self.app.post_to_ui(
                lambda s=success, f=failed, p=paths_cb: self._apply_delete_results(
                    items, s, f, p))
            if skipped_protected:
                log_warning(
                    f"移至回收站跳过受保护备份: {len(skipped_protected)} 个")
                self.app.post_to_ui(lambda: messagebox.showwarning(
                    _("警告"), _("备份正处于延迟恢复保护中，已跳过"),
                    parent=self.window))
            if skipped_pending:
                log_warning(
                    f"移至回收站跳过待恢复文件: {len(skipped_pending)} 个")
                self.app.post_to_ui(lambda: messagebox.showwarning(
                    _("警告"), _("部分文件上次写入失败、原文件尚待自动恢复，已跳过"),
                    parent=self.window))

        try:
            thread = threading.Thread(target=worker, daemon=True)
            self.app.register_thread(thread)
            thread.start()
        except Exception:
            # 启动失败时 worker 未运行、_apply_delete_results 不会执行，须在此放锁
            self.app.release_processing()
            raise

    def _window_alive(self):
        """结果窗口是否仍存在（删除 worker 回调期间用户可能已关闭窗口）

        无 window 属性（单元测试替身等极端构造路径）按存活处理。
        """
        win = getattr(self, 'window', None)
        if win is None:
            return True
        try:
            return bool(win.winfo_exists())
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

    def _apply_delete_results(self, items, success, failed, attempted_paths=None):
        failed_list = list(failed or ())
        try:
            failed_paths = set(p for p, _ in failed) if failed else set()
            if attempted_paths is None:
                attempted_paths = [getattr(item, 'path', None) for item in items]
            # 只有实际尝试移入回收站且未失败的文件才从列表中移除；
            # 失败或被 worker 二次过滤（待恢复/受保护备份）的项保留以便重试
            removed_paths = set(attempted_paths) - failed_paths

            with self.app.lock:
                for item in items:
                    # 只有删除成功的文件才从列表中移除，失败的文件保留以便重试
                    if getattr(item, 'path', None) not in removed_paths:
                        continue
                    if item in self.app.a:
                        self.app.a.remove(item)
                    if item in self.app.b:
                        self.app.b.remove(item)

            # 删除 worker 运行期间用户可能已关闭结果窗口：窗口不存在时
            # 跳过全部控件操作与弹窗（避免对已销毁控件 TclError 刷 ERROR 日志），
            # 数据列表已在上面更新，互斥锁仍由 finally 释放
            alive = self._window_alive()
            if alive:
                self.refresh()
                self.progress_label.config(text="")
                self.progress_bar['value'] = 25
                pulse_progress(self.window, self.progress_bar, self.progress_label,
                               _("已将 ") + str(success) + _(" 个文件移至回收站"))
            # 失败日志先落盘；询问弹窗等 finally 释放本轮互斥锁后再弹
            if failed_list:
                try:
                    for p, err in failed_list:
                        log_warning(f"移至回收站失败: {p} - {err}")
                except Exception:
                    log_exc()
        finally:
            self.app.release_processing()

        if failed_list and self._window_alive():
            self._handle_trash_failures_after_release(failed_list, success)

    def _handle_trash_failures_after_release(self, failed, success):
        """锁释放后分类处理回收站失败：文件不存在只问移出序列，其它才问直接删除"""
        missing_failed = [(p, e) for p, e in failed if self._is_missing_trash_failure(e)]
        other_failed = [(p, e) for p, e in failed if not self._is_missing_trash_failure(e)]
        if missing_failed and self._window_alive():
            try:
                confirmed = messagebox.askyesno_labels(
                    _("从序列中删除"),
                    self._failure_summary_body(success, missing_failed)
                    + "\n\n" + _("是否从序列中删除？"),
                    _("是"), _("否"),
                    parent=self.window, dialog_type='question', default_yes=False)
            except Exception:
                log_exc()
                confirmed = False
            if confirmed:
                self._remove_missing_from_sequence([p for p, _ in missing_failed])
        if other_failed and self._window_alive():
            self._ask_direct_delete_failed(
                [p for p, _ in other_failed],
                self._failure_summary_body(success, other_failed))

    def _remove_missing_from_sequence(self, missing_paths):
        """仅从结果序列移除已不存在的文件记录，绝不触碰磁盘"""
        paths_set = {p for p in missing_paths if p}
        if not paths_set:
            return
        with self.app.lock:
            before = len(self.app.a) + len(self.app.b)
            self.app.a[:] = [i for i in self.app.a
                             if getattr(i, 'path', None) not in paths_set]
            self.app.b[:] = [i for i in self.app.b
                             if getattr(i, 'path', None) not in paths_set]
            after = len(self.app.a) + len(self.app.b)
        removed_count = max(before - after, 0)
        if removed_count > 0 and self._window_alive():
            try:
                self.refresh()
                self.progress_label.config(text="")
                self.progress_bar['value'] = 25
                pulse_progress(
                    self.window, self.progress_bar, self.progress_label,
                    _("已从序列中删除 ") + str(removed_count) + _(" 个文件"))
            except Exception:
                log_exc()

    def _ask_direct_delete_failed(self, failed_paths, failure_body):
        """询问用户是否对回收站失败的文件永久删除（不可恢复，左「是」右「否」）"""
        try:
            confirmed = messagebox.askyesno_labels(
                _("永久删除（不可恢复）"),
                failure_body + "\n\n" + _("是否永久删除？删除后无法从回收站恢复。"),
                _("是"), _("否"),
                parent=self.window, dialog_type='question', default_yes=False)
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
            if self._window_alive():
                messagebox.showwarning(
                    _("警告"), _("其他任务正在处理中，请等待完成"), parent=self.window)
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

    def _apply_direct_delete_results(self, success, failed, attempted_paths,
                                     skipped_protected=(), skipped_pending=()):
        try:
            failed_paths = {p for p, _ in failed} if failed else set()
            removed_paths = set(attempted_paths or ()) - failed_paths
            with self.app.lock:
                self.app.a[:] = [i for i in self.app.a
                                 if getattr(i, 'path', None) not in removed_paths]
                self.app.b[:] = [i for i in self.app.b
                                 if getattr(i, 'path', None) not in removed_paths]
            if self._window_alive():
                self.refresh()
                self.progress_label.config(text="")
                self.progress_bar['value'] = 100
                pulse_progress(
                    self.window, self.progress_bar, self.progress_label,
                    _("已永久删除 ") + str(success) + _(" 个文件"))
                if failed:
                    body = (_("已永久删除 ") + str(success) + _(" 个文件") + "\n\n"
                            + _("失败: ") + "\n".join(self._failure_detail_lines(failed)))
                    messagebox.showwarning(_("警告"), body, parent=self.window)
                if skipped_protected:
                    messagebox.showwarning(
                        _("警告"), _("备份正处于延迟恢复保护中，已跳过"),
                        parent=self.window)
                if skipped_pending:
                    messagebox.showwarning(
                        _("警告"), _("部分文件上次写入失败、原文件尚待自动恢复，已跳过"),
                        parent=self.window)
        except Exception:
            log_exc()
        finally:
            self.app.release_processing()

    def _on_slideshow_change(self, _index, path):
        """按顺序播放切换文件时，在结果列表对应行同步选中并滚动可见。"""
        path = str(path or '')
        if not path:
            return
        trees = getattr(self, '_tab_trees', None)
        if not isinstance(trees, dict):
            return
        for tab_type in ('with_location', 'without_location'):
            tree = trees.get(tab_type)
            if tree is None:
                continue
            exists = getattr(tree, 'winfo_exists', None)
            if callable(exists):
                try:
                    if not exists():
                        continue
                except Exception:
                    continue
            row_objects = getattr(tree, '_row_objects', None) or ()
            try:
                children = tree.get_children()
            except Exception:
                continue
            target = None
            for i, obj in enumerate(row_objects):
                if str(getattr(obj, 'path', '')) == path:
                    if i < len(children):
                        target = children[i]
                    break
            if target is None:
                continue
            try:
                tree.selection_set(target)
                tree.see(target)
                tree.focus(target)
            except Exception:
                log_exc()
            return

    def _play_in_order(self, items, current=None):
        """从右键选中的文件开始，按结果列表当前显示顺序打开播放窗口。"""
        entries = []
        for item in items or ():
            path = getattr(item, 'path', None)
            if path:
                entries.append((str(path), item is current))
        if not entries:
            return
        start = 0
        for i, (_path, is_current) in enumerate(entries):
            if is_current:
                start = i
                break
        SlideshowWindow(self.window, [p for p, _c in entries], start,
                        app=self.app, on_change=self._on_slideshow_change)

    def _play_selected_in_order(self, items, selected):
        """多选播放：按列表当前显示顺序排列选中的文件（多选顺序可能与点击顺序无关）。"""
        selected_ids = {id(obj) for obj in (selected or ())}
        ordered = [obj for obj in (items or ()) if id(obj) in selected_ids]
        if not ordered:
            ordered = list(selected or ())
        if ordered:
            self._play_in_order(ordered)

    def _open_edit_with_map(self, fi, tree, item_id):
        edit = EditCoordinatesDialog(self.app, fi, tree, item_id, self.window, self)
        edit._map_selector()

    def _prompt_remove_missing_file(self, file_path):
        """弹「文件不存在，是否从序列中删除」（蓝色 ? 图标、左「是」右「否」）"""
        try:
            log_warning(f"文件不存在: 跳过打开/定位 {file_path}")
            if not self._window_alive():
                return
            if messagebox.askyesno(
                    _("文件不存在"), _("文件不存在，是否从序列中删除"),
                    parent=self.window):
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
                _("警告"), _("打开文件超时"), parent=self.window)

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
            messagebox.showerror(_("错误"), str(e), parent=self.window)

    def refresh(self):
        if not self._window_alive():
            # 窗口已关闭（删除/处理 worker 回调晚到）：静默返回，不操作已销毁控件
            return
        try:
            with self.app.lock:
                a_list = list(self.app.a)
                b_list = list(self.app.b)
                gps_data = list(self.app.gps_data) if hasattr(self.app, 'gps_data') else []

            idx_a = self._tab_indices.get('with_location', 0)
            idx_b = self._tab_indices.get('without_location', 1)
            idx_gpx = self._tab_indices.get('gpx', 2)
            if idx_a < len(self.notebook.tabs()):
                self.notebook.tab(idx_a, text=_("有位置信息 (") + str(len(a_list)) + _(")"))
            if idx_b < len(self.notebook.tabs()):
                self.notebook.tab(idx_b, text=_("无位置信息 (") + str(len(b_list)) + _(")"))
            if idx_gpx < len(self.notebook.tabs()):
                self.notebook.tab(idx_gpx, text=_("GPX轨迹数据 (") + str(len(gps_data)) + _(")"))

            for tab_type in ('with_location', 'without_location'):
                tree = self._tab_trees.get(tab_type)
                if tree and hasattr(tree, 'sync_search'):
                    try:
                        snapshot = a_list if tab_type == 'with_location' else b_list
                        tree.sync_search(data_snapshot=snapshot)
                    except Exception:
                        log_exc()

            # 结果窗口打开时 GPX 为空（未建树）而后续扫描得到轨迹点：
            # 重建 GPX 页，使空态提示切换为轨迹点列表
            if self._tab_trees.get('gpx') is None and gps_data:
                try:
                    self._rebuild_gpx_tab()
                except Exception:
                    log_exc()
            gpx_tree = self._tab_trees.get('gpx')
            if gpx_tree:
                try:
                    for item in gpx_tree.get_children():
                        gpx_tree.delete(item)
                    gpx_data_list = [p.to_dict() if hasattr(p, 'to_dict') else p
                                    for p in gps_data]
                    state = getattr(gpx_tree, '_gpx_state', None)
                    if state is not None:
                        # data/indices 均从同一 gps_data 快照重建，保持平行
                        state['data'] = gpx_data_list
                        state['indices'] = list(range(len(gps_data)))
                    for i, point in enumerate(gpx_data_list):
                        point_dt = parse_any_datetime(point.get('datetime'))
                        time_str = point_dt.strftime('%Y-%m-%d %H:%M:%S') if point_dt else _('未知')
                        lat_str = format_gps_coord(point['latitude']) if point.get('latitude') is not None else _('未知')
                        lon_str = format_gps_coord(point['longitude']) if point.get('longitude') is not None else _('未知')
                        alt_str = format_gps_coord(point['altitude']) if point.get('altitude') is not None else _('未知')
                        src = point.get('source_file', _('未知'))
                        gpx_tree.insert('', 'end', values=(i + 1, src, time_str, lat_str, lon_str, alt_str))
                except Exception:
                    log_exc()
                # 工具栏「共 N 个轨迹点」随数据同步（此前只在删除轨迹点时更新，
                # 重新扫描/编辑/清空后标签停留在旧值）
                count_label = getattr(self, '_gpx_count_label', None)
                if count_label is not None:
                    try:
                        count_label.config(
                            text=_("共 ") + str(len(gps_data)) + _(" 个轨迹点"))
                    except Exception:
                        log_exc()

            stats_text = self._tab_trees.get('stats')
            if stats_text:
                try:
                    stats_text.config(state=tk.NORMAL)
                    stats_text.delete(1.0, tk.END)
                    gpx_data_list = [p.to_dict() if hasattr(p, 'to_dict') else p
                                    for p in gps_data]
                    stats = generate_statistics(
                        a_list, b_list, gpx_data_list,
                        initial_a_count=self.app.initial_a_count,
                        initial_b_count=self.app.initial_b_count,
                        updated_count=self.app.updated_count)
                    stats_text.insert(tk.END, stats)
                    stats_text.config(state=tk.DISABLED)
                except Exception:
                    log_exc()
        except Exception:
            log_exc()
            # 刷新失败时保留窗口，避免丢失用户当前视图；
            # 不销毁窗口也不清空 result_window，后续刷新或用户操作仍可继续

    def _rebuild_gpx_tab(self):
        """空态 GPX 页在后续有轨迹数据时原地重建（替换空态提示为轨迹表格）"""
        idx = self._tab_indices.get('gpx')
        if idx is None or idx >= len(self.notebook.tabs()):
            return
        old_frame = self.notebook.nametowidget(self.notebook.tabs()[idx])
        self.notebook.forget(idx)
        try:
            self._setup_gpx_tab(self.notebook, index=idx)
        finally:
            try:
                old_frame.destroy()
            except Exception:
                log_exc()

    def _setup_gpx_tab(self, notebook, index=None):
        frame = ttk.Frame(notebook)
        frame._tab_type = 'gpx'
        gpx_tab_title = _("GPX轨迹数据 (") + str(len(self.app.gps_data)) + _(")")
        if index is None:
            notebook.add(frame, text=gpx_tab_title)
        else:
            notebook.insert(index, frame, text=gpx_tab_title)
        self._tab_frames['gpx'] = frame
        self._gpx_empty_label = None

        if not self.app.gps_data:
            if getattr(self, '_gpx_count_label', None) is not None:
                self._gpx_count_label = None
            self._gpx_empty_label = ttk.Label(
                frame,
                text=_("没有GPX轨迹数据\n\n请确保所选文件夹中包含.gpx格式的轨迹文件"),
                font=('', 12), justify=tk.CENTER)
            self._gpx_empty_label.pack(expand=True)
            return

        toolbar = ttk.Frame(frame)
        toolbar.pack(fill=tk.X, padx=5, pady=(3, 2))
        self._gpx_count_label = ttk.Label(toolbar, text=_("共 ") + str(len(self.app.gps_data)) + _(" 个轨迹点"))
        self._gpx_count_label.pack(side=tk.LEFT)

        # 用可变容器保存当前轨迹点快照，refresh() 重建列表后更新它，
        # 使右键菜单/双击等闭包始终引用最新数据。
        # indices 与 data 平行，记录 data[i] 对应 self.app.gps_data 的下标，
        # 删除时按行号精确定位，避免同时间同坐标的多个点按键值匹配误删
        gpx_state = {'data': self._get_gpx_data_list(),
                     'indices': list(range(len(self.app.gps_data)))}

        columns = ('seq', 'gpx_file', 'time', 'lat', 'lon', 'alt')
        tree = ttk.Treeview(frame, columns=columns, show='headings', height=14,
                            selectmode='extended')
        gpx_header_keys = {
            'seq': '序号', 'gpx_file': '来源文件', 'time': '记录时间',
            'lat': '纬度', 'lon': '经度', 'alt': '高度(米)',
        }

        def retranslate_gpx_headers():
            for col, key in gpx_header_keys.items():
                tree.heading(col, text=_(key))

        tree._retranslate = retranslate_gpx_headers
        tree.heading('seq', text=_('序号'))
        tree.column('seq', width=55, anchor=tk.CENTER, stretch=False)
        tree.heading('gpx_file', text=_('来源文件'))
        tree.column('gpx_file', width=120)
        tree.heading('time', text=_('记录时间'))
        tree.column('time', width=130, anchor=tk.CENTER, stretch=False)
        tree.heading('lat', text=_('纬度'))
        tree.column('lat', width=90, anchor=tk.CENTER, stretch=False)
        tree.heading('lon', text=_('经度'))
        tree.column('lon', width=90, anchor=tk.CENTER, stretch=False)
        tree.heading('alt', text=_('高度(米)'))
        tree.column('alt', width=70, anchor=tk.CENTER, stretch=False)

        scrollbar = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(5, 0), pady=(0, 3))
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y, pady=(0, 3))

        for i, point in enumerate(gpx_state['data']):
            point_dt = parse_any_datetime(point.get('datetime'))
            time_str = point_dt.strftime('%Y-%m-%d %H:%M:%S') if point_dt else _('未知')
            lat_str = format_gps_coord(point['latitude']) if point.get('latitude') is not None else _('未知')
            lon_str = format_gps_coord(point['longitude']) if point.get('longitude') is not None else _('未知')
            alt_str = format_gps_coord(point['altitude']) if point.get('altitude') is not None else _('未知')
            src = point.get('source_file', _('未知'))
            tree.insert('', 'end', values=(i + 1, src, time_str, lat_str, lon_str, alt_str))

        self._tab_trees['gpx'] = tree
        self._tab_frames['gpx'] = frame
        tree._gpx_state = gpx_state

        def _capture_live_targets(selected_items):
            """把当前选中的树行解析为底层 GpsPoint 对象引用

            菜单弹出期间 refresh() 可能重建 GPX 树行并原地替换
            gpx_state['data']/['indices']，旧树 iid 会失效或指向其他行；
            捕获对象引用后按对象身份在最新 self.app.gps_data 中定位删除。
            """
            targets = []
            indices = gpx_state.get('indices') or []
            data = gpx_state.get('data') or []
            for s in selected_items:
                try:
                    idx = tree.index(s)
                except tk.TclError:
                    continue
                if not (0 <= idx < len(data)):
                    continue
                live = indices[idx] if idx < len(indices) else None
                try:
                    if live is not None and 0 <= live < len(self.app.gps_data):
                        targets.append(self.app.gps_data[live])
                    else:
                        targets.append(data[idx])
                except Exception:
                    log_exc()
                    targets.append(data[idx])
            return targets

        def show_gpx_context_menu(event):
            item_id = tree.identify_row(event.y)
            if not item_id:
                return
            sel = tree.selection()
            if item_id not in sel:
                tree.selection_set(item_id)
                sel = [item_id]

            gpx_data_list = gpx_state['data']
            menu = tk.Menu(tree, tearoff=0)

            if len(sel) == 1:
                try:
                    idx = tree.index(sel[0])
                except tk.TclError:
                    # 行已随刷新失效：菜单无可用目标，直接返回
                    return
                if 0 <= idx < len(gpx_data_list):
                    point = gpx_data_list[idx]
                    live_targets = _capture_live_targets(sel)
                    menu.add_command(label=_("查看详情"),
                                     command=lambda: GpxPointDetails(self.app, point, self.geo_tab))
                    if point.get('latitude') is not None and point.get('longitude') is not None:
                        menu.add_command(label=_("在地图中显示"),
                                         command=lambda: self.geo_tab.show_location_in_map(
                                             type('obj', (object,), {
                                                 'latitude': point['latitude'],
                                                 'longitude': point['longitude'],
                                                 'altitude': point.get('altitude'),
                                                 'filename': point.get('source_file'),
                                             })()))
                        menu.add_separator()
                        menu.add_command(label=_("复制坐标"),
                                         command=lambda: self._copy_gpx_coords(point))
                    menu.add_separator()
                    menu.add_command(label=_("导出此点"),
                                     command=lambda: self._export_gpx_point(point))
                    menu.add_command(label=_("删除此点"),
                                     command=lambda t=live_targets: self._remove_gpx_points(
                                         tree, sel, gpx_state, target_live=t))
            else:
                selected_points = []
                for s in sel:
                    try:
                        idx = tree.index(s)
                    except tk.TclError:
                        continue
                    if 0 <= idx < len(gpx_data_list):
                        selected_points.append(gpx_data_list[idx])
                live_targets = _capture_live_targets(sel)
                menu.add_command(
                    label=_("轨迹点统计"),
                    command=lambda pts=selected_points: self._show_gpx_stats(pts))
                menu.add_command(
                    label=_("导出轨迹点"),
                    command=lambda pts=selected_points: self._export_gpx_point(pts))
                menu.add_separator()
                menu.add_command(
                    label=_("删除轨迹点"),
                    command=lambda t=live_targets: self._remove_gpx_points(
                        tree, sel, gpx_state, target_live=t))

            try:
                menu.tk_popup(event.x_root, event.y_root)
            finally:
                menu.grab_release()

        def on_gpx_double_click(event):
            item_id = tree.identify_row(event.y)
            if not item_id:
                return
            try:
                idx = tree.index(item_id)
            except tk.TclError:
                # 双击与刷新竞态：行已不存在
                return
            gpx_data_list = gpx_state['data']
            if 0 <= idx < len(gpx_data_list):
                GpxPointDetails(self.app, gpx_data_list[idx], self.geo_tab)

        tree.bind('<Double-1>', on_gpx_double_click)

        if platform.system() == "Darwin":
            tree.bind("<Button-2>", show_gpx_context_menu)
            tree.bind("<Control-Button-1>", show_gpx_context_menu)
            tree.bind("<Button-3>", show_gpx_context_menu)
        else:
            tree.bind("<Button-3>", show_gpx_context_menu)

    def _copy_gpx_coords(self, point):
        lat, lon = point.get('latitude'), point.get('longitude')
        alt = point.get('altitude')
        # 带 lat/lon 标签输出，避免经度 ≤ 90 时无标签「经度, 纬度」被解析器
        # 按「纬度, 经度」解读造成经纬互换
        text = format_gps_for_clipboard(lat, lon, alt)
        try:
            self.app.root.clipboard_clear()
            self.app.root.clipboard_append(text)
        except tk.TclError:
            # 窗口销毁竞态 / 无可用剪贴板（如 Linux 无 X 会话）：
            # 不把异常打穿 Tk 回调（打包版 stderr=None 会静默丢失）
            log_exc()
            messagebox.showerror(_("错误"), _("复制到剪贴板失败"),
                                 parent=self.window)
            return
        messagebox.showinfo(_("已复制"), _("坐标已复制到剪贴板:\n") + text,
                            parent=self.window)

    def _export_gpx_point(self, point):
        from ui.native_dialog import asksavefilename
        fp = asksavefilename(
            title=_("导出轨迹点为GPX航点"),
            defaultextension=".gpx",
            filetypes=[(_("GPX文件"), "*.gpx"), (_("所有文件"), "*.*")],
            parent=self.window)
        if not fp:
            return
        try:
            from utils.gpx_utils import create_gpx_element, prettify_xml
            pts = [point] if not isinstance(point, list) else point
            # 轨迹点字典的来源文件键为 source_file，GPX 航点命名取 filename，
            # 不映射会导致导出的 wpt 名称全部退化为 "Point"
            pts = [dict(p, filename=p.get('filename') or p.get('source_file') or '')
                   for p in pts if isinstance(p, dict)]
            root = create_gpx_element(pts, _("图像位置信息导出"))
            with open(fp, 'w', encoding='utf-8', newline='') as f:
                f.write('<?xml version="1.0" encoding="UTF-8"?>\n')
                f.write(prettify_xml(root))
            messagebox.showinfo(_("导出成功"), _("已导出到:\n") + fp,
                                parent=self.window)
        except Exception:
            log_exc()
            messagebox.showerror(_("导出失败"), _("导出过程中发生错误，请检查文件路径和权限。"),
                                 parent=self.window)

    def _show_gpx_stats(self, points):
        count = len(points)
        # 归一化后再 min/max：避免混合 aware/naive 时间或字符串时间比较抛异常
        times = []
        for p in points:
            t = parse_any_datetime(p.get('datetime'))
            if t is not None:
                times.append(t)
        lats = [p['latitude'] for p in points if p.get('latitude') is not None]
        lons = [p['longitude'] for p in points if p.get('longitude') is not None]
        alts = [p['altitude'] for p in points if p.get('altitude') is not None]

        lines = [_("选中轨迹点: ") + str(count)]
        if times:
            lines.append(_("时间范围: ") + min(times).strftime('%Y-%m-%d %H:%M:%S') + _(" 到 ") + max(times).strftime('%Y-%m-%d %H:%M:%S'))
        if lats and lons:
            lines.append(_("纬度范围: ") + f"{min(lats):.8f}" + _(" 到 ") + f"{max(lats):.8f}")
            lines.append(_("经度范围: ") + f"{min(lons):.8f}" + _(" 到 ") + f"{max(lons):.8f}")
        if alts:
            lines.append(_("高度范围: ") + f"{min(alts):.2f}" + _(" 到 ") + f"{max(alts):.2f}" + _(" 米"))
        messagebox.showinfo(_("轨迹点统计"), "\n".join(lines), parent=self.window)

    def _remove_gpx_points(self, tree, selected_items, gpx_state, target_live=None):
        gpx_data_list = gpx_state['data']
        indices = gpx_state['indices']
        if target_live is not None:
            targets = [t for t in target_live if t is not None]
            count = len(targets)
        else:
            targets = None
            count = len(selected_items)
        if not count:
            return
        if not messagebox.askyesno(_("确认删除"), _("确定要从列表中删除这 ") + str(count) + _(" 个轨迹点吗？\n（不会删除原始 GPX 文件）"),
                                   parent=self.window):
            return
        if targets is not None:
            # 菜单命令使用创建时捕获的 GpsPoint 引用：按对象身份在当前
            # self.app.gps_data 定位删除，完全不受 refresh 重建树行影响。
            # 目标在等待确认期间已被重扫替换（按身份找不到）时不误删其他点。
            with self.app.lock:
                live_idxs = [i for i, p in enumerate(self.app.gps_data)
                             if any(p is t for t in targets)]
                for idx in sorted(set(live_idxs), reverse=True):
                    if 0 <= idx < len(self.app.gps_data):
                        del self.app.gps_data[idx]
            self.refresh()
            return
        # 兼容旧调用：按行号定位选中项（树项存在即行号有效，行号对应
        # gpx_state 中的 data/indices）。同时间同坐标的多个点按键值匹配会
        # 删掉第一个而非用户选中的那一行，行号定位无此歧义。
        selected_idx = []
        for s in selected_items:
            if not tree.exists(s):
                continue
            try:
                idx = tree.index(s)
            except tk.TclError:
                continue
            if 0 <= idx < len(gpx_data_list):
                selected_idx.append(idx)

        # 降序删除：先删大下标，避免删除后下标前移错位
        with self.app.lock:
            for idx in sorted(set(selected_idx), reverse=True):
                if idx < len(indices):
                    live = indices[idx]
                    del gpx_data_list[idx]
                    del indices[idx]
                    if 0 <= live < len(self.app.gps_data):
                        del self.app.gps_data[live]
        for item in selected_items:
            try:
                tree.delete(item)
            except Exception:
                log_exc()
        for i, item in enumerate(tree.get_children()):
            vals = list(tree.item(item, 'values'))
            if vals:
                vals[0] = i + 1
                tree.item(item, values=tuple(vals))
        if getattr(self, '_gpx_count_label', None) is not None:
            self._gpx_count_label.config(text=_("共 ") + str(len(gpx_data_list)) + _(" 个轨迹点"))
        tab_text = _("GPX轨迹数据 (") + str(len(gpx_data_list)) + _(")")
        gpx_idx = self._tab_indices.get('gpx', 2)
        if gpx_idx < len(self.notebook.tabs()):
            self.notebook.tab(gpx_idx, text=tab_text)

    def _setup_stats_tab(self, notebook):
        from tkinter import scrolledtext
        frame = ttk.Frame(notebook)
        frame._tab_type = 'stats'
        notebook.add(frame, text=_("统计信息"))

        text = scrolledtext.ScrolledText(frame, wrap=tk.WORD, width=70, height=24)
        text.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)
        self._tab_trees['stats'] = text

        def refresh_stats():
            # 与 refresh() 一致，在锁内快照列表，避免处理期间列表被修改
            with self.app.lock:
                a_list = list(self.app.a)
                b_list = list(self.app.b)
                gps_snapshot = list(self.app.gps_data)
            gpx_data_list = [p.to_dict() if hasattr(p, 'to_dict') else p
                             for p in gps_snapshot]
            stats = generate_statistics(a_list, b_list, gpx_data_list,
                                        initial_a_count=self.app.initial_a_count,
                                        initial_b_count=self.app.initial_b_count,
                                        updated_count=self.app.updated_count)
            text.config(state=tk.NORMAL)
            text.delete(1.0, tk.END)
            text.insert(tk.END, stats)
            text.config(state=tk.DISABLED)

        # 供 _on_tab_changed 在切换到统计页时刷新（该绑定不被 80 行覆盖）
        frame._refresh_stats = refresh_stats
        refresh_stats()
