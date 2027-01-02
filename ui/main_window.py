"""主应用程序窗口（包含标签页导航）"""

import json
import os
import platform
import queue
import time
import tkinter as tk
from tkinter import ttk
import threading

from ui import custom_msgbox as messagebox
from ui.geo_tab import GeoTab
from ui.date_tab import DateTab
from utils.i18n import _, get_language, load_lang, get_supported_languages, set_language
from utils.logging_utils import log_exc, log_warning
from utils.platform_utils import _thread_is_alive
from utils.app_paths import app_data_dir
from ui.macos_menu import localize_application_menu

# 窗口配置写入用户数据目录，避免打包版写入 _MEIPASS 临时目录导致永久失效。
# 路径按需解析，不在导入期固化 app_data_dir()（否则运行时修改
# IMAGE_TAGGER_DATA_DIR 不生效）。
def _window_config_path():
    return os.path.join(app_data_dir(), 'window_config.json')


def _calc_tab_width_for(idx, measure):
    """按标签页内容估算所需窗口宽度（纯计算，measure 为文本宽度测量函数）

    独立为模块级函数便于单元测试（无需创建 Tk 窗口/字体对象）。
    """
    indicator_w = 25

    if idx == 0:
        label1 = measure(_("文件夹路径:"))
        entry1 = 200
        browse1 = measure(_("浏览...")) + 16
        row1 = label1 + 10 + entry1 + 10 + browse1

        label2 = measure(_("时间差阈值(分钟):"))
        entry2 = 55
        label3 = measure(_("(默认30分钟)"))
        chk = measure(_("只处理有原始日期的文件")) + indicator_w
        row2 = label2 + 5 + entry2 + 5 + label3 + 20 + chk

        raw_label = measure(_("RAW GPS 写入方式:"))
        raw_combo = 320
        row2b = raw_label + 5 + raw_combo

        buttons = (measure(_("提取图像信息")) + 16 +
                   measure(_("处理位置信息")) + 16 +
                   measure(_("显示结果")) + 16 +
                   measure(_("导出结果")) + 16 + 30)
        row_widths = [row1, row2, row2b, buttons]
    else:
        label1 = measure(_("文件夹路径:"))
        entry1 = 200
        browse1 = measure(_("浏览...")) + 16
        row1 = label1 + 10 + entry1 + 10 + browse1

        label2 = measure(_("模式:"))
        rb1 = measure(_("更改拍摄日期")) + indicator_w
        rb2 = measure(_("重命名文件")) + indicator_w
        row2 = label2 + 5 + rb1 + 10 + rb2

        label3 = measure(_("前缀:"))
        entry3 = 60
        date_lbl = measure(_("+拍摄日期+")) + 8
        label4 = measure(_("后缀:"))
        entry4 = 60
        chk = measure(_("文件名有日期跳过")) + indicator_w
        row3 = label3 + entry3 + 5 + date_lbl + 5 + label4 + entry4 + 10 + chk

        chk2 = measure(_("试运行模式")) + indicator_w
        row4 = chk2

        buttons = (measure(_("扫描文件")) + 16 +
                   measure(_("开始更改日期")) + 16 +
                   measure(_("清空列表")) + 16 +
                   measure(_("导出结果")) + 16 + 30)
        row_widths = [row1, row2, row3, row4, buttons]

    needed = max(row_widths)
    return needed + 50


class MainWindow:
    """主应用程序窗口（带标签页界面）"""

    def __init__(self, root):
        self.root = root
        load_lang()
        self.root.title(_("图像地理位置信息处理工具"))
        self.root.minsize(480, 550)
        self.root.geometry(f"{max(self._calc_tab_width(0), 520)}x600")

        style = ttk.Style(self.root)
        import tkinter.font as _tkfont
        _tab_font_family = _tkfont.nametofont("TkDefaultFont").actual()["family"]
        style.configure("TNotebook.Tab",
                        font=(_tab_font_family, 10, 'bold'), padding=(10, 6))
        style.map("TNotebook.Tab",
                  font=[('selected', (_tab_font_family, 10, 'bold'))])

        self.a = []
        self.b = []
        self.gps_data = []
        self.initial_a_count = 0
        self.initial_b_count = 0
        self.processed_count = 0
        self.updated_count = 0

        self.is_processing = False
        self.current_thread = None
        self.lock = threading.Lock()
        self.edit_windows = []
        # 退出标志：强制退出/正常关闭时置位，后台线程据此提前收敛，
        # 避免继续向已关闭的 io_pool 提交任务产生 ERROR 日志
        self._closing = False

        # 后台线程注册表：用于关窗时检测是否有未完成任务
        self.background_threads = []
        # 线程安全的主线程回调队列：worker 线程统一经 post_to_ui 投递
        self._ui_queue = queue.Queue()

        self.location_clipboard = {
            'latitude': None, 'longitude': None, 'altitude': None,
            'source_file': None, 'timestamp': None,
        }

        self.create_widgets()
        self._create_menu()
        self.root.protocol("WM_DELETE_WINDOW", self._on_window_close)
        self._restore_or_center_window()
        self.root.after(50, self._drain_ui_queue)

    # ---------- 全局处理互斥 ----------
    def acquire_processing(self):
        """尝试获取全局处理权（两个标签页共用，防止同时写同一批文件）。

        Returns:
            bool: True 表示获取成功
        """
        with self.lock:
            if self.is_processing:
                return False
            self.is_processing = True
            return True

    def release_processing(self):
        with self.lock:
            self.is_processing = False

    def register_thread(self, t):
        with self.lock:
            # 先清理已结束的线程，避免长时间会话中死线程无限堆积
            self.background_threads = [
                old for old in self.background_threads
                if _thread_is_alive(old)]
            self.background_threads.append(t)

    # ---------- 线程安全 UI 回调 ----------
    def post_to_ui(self, callback):
        """把回调投递到主线程执行（worker 线程专用，替代 root.after）"""
        self._ui_queue.put(callback)

    def _drain_ui_queue(self):
        try:
            while True:
                fn = self._ui_queue.get_nowait()
                try:
                    fn()
                except Exception:
                    log_exc()
        except queue.Empty:
            pass
        try:
            self.root.after(50, self._drain_ui_queue)
        except Exception:
            pass

    def _load_window_geometry(self):
        try:
            with open(_window_config_path(), 'r', encoding='utf-8') as f:
                cfg = json.load(f)
                return cfg.get('geometry')
        except Exception:
            return None

    def _save_window_geometry(self):
        try:
            path = _window_config_path()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w', encoding='utf-8') as f:
                json.dump({'geometry': self.root.geometry()}, f)
        except Exception:
            pass

    def _center_window(self):
        w = max(self._calc_tab_width(0), 520)
        h = 600
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        if platform.system() == "Windows":
            try:
                import ctypes
                SM_CYCAPTION = 4
                SM_CXFRAME = 32
                SM_CYFRAME = 33
                user32 = ctypes.windll.user32
                title_h = user32.GetSystemMetrics(SM_CYCAPTION)
                border_w = user32.GetSystemMetrics(SM_CXFRAME)
                border_h = user32.GetSystemMetrics(SM_CYFRAME)
            except Exception:
                title_h, border_w, border_h = 31, 8, 8
        else:
            # 非 Windows 无 windll：直接使用默认标题栏/边框估值，
            # 避免依赖 AttributeError 走异常分支
            title_h, border_w, border_h = 31, 8, 8
        total_w = w + 2 * border_w
        total_h = h + title_h + border_h
        x = max(0, (sw - total_w) // 2)
        y = max(0, (sh - total_h) // 2)
        self.root.geometry(f"+{x}+{y}")
        self.root.deiconify()

    def _restore_or_center_window(self):
        geo = self._load_window_geometry()
        if geo:
            try:
                self.root.geometry(geo)
                self.root.deiconify()
                return
            except Exception:
                pass
        self._center_window()

    def _create_menu(self):
        menubar = tk.Menu(self.root)
        self.root.config(menu=menubar)

        # macOS（Aqua）会把菜单栏第一个菜单强制当作「应用菜单」，其标题
        # 被系统替换为应用程序名。若唯一的 Language 菜单成为应用菜单，
        # 用户将看不到「Language」标题、语言选项看似消失。因此 macOS 下
        # 先添加一个应用菜单占位，Language 作为后续菜单即可正常显示。
        if platform.system() == 'Darwin':
            app_menu = tk.Menu(menubar, tearoff=0, name='apple')
            menubar.add_cascade(label="ImageGeoTagger", menu=app_menu)

        lang_menu = tk.Menu(menubar, tearoff=0)
        langs = get_supported_languages()
        self._lang_vars = {}
        current_lang = get_language()
        for code, name in sorted(langs.items()):
            self._lang_vars[code] = tk.BooleanVar(value=(code == current_lang))
            lang_menu.add_checkbutton(label=name, variable=self._lang_vars[code],
                                      command=lambda c=code: self._switch_lang(c))
        self._menubar = menubar
        menubar.add_cascade(label=_("Language"), menu=lang_menu)
        self._lang_menu_idx = menubar.index('end')
        if platform.system() == 'Darwin':
            # Tk/Aqua 的 About/Services/Hide/Quit 由 AppKit 自动生成，
            # 待本次 UI 初始化完成后直接翻译原生菜单项。
            self.root.after_idle(self._localize_macos_app_menu)
            # Tk 还可能在首轮 idle 后补入「退出并保留窗口」等条目，
            # 再做一次延迟同步；回调始终读取当时的当前语言，幂等且不增删菜单。
            self.root.after(200, self._localize_macos_app_menu)

    def _localize_macos_app_menu(self):
        """翻译 Tk/Aqua 自动创建的原生应用菜单，不触碰系统语言设置。"""
        if platform.system() != 'Darwin':
            return False
        try:
            # 必须在 Tk 根窗口创建后获取，避免抢先创建普通 NSApplication，
            # 干扰 Tk 的 TKApplication 初始化。
            from AppKit import NSApplication
            return localize_application_menu(
                NSApplication.sharedApplication(), 'ImageGeoTagger', _)
        except Exception:
            log_exc()
            return False

    def _switch_lang(self, code):
        # 处理中切换语言会触发两个标签页 rebuild_ui：重建控件并清空
        # 结果视图，后台 worker 的队列回调会打到已重建/禁用的控件上
        # （TclError）并丢失处理结果视图，故处理期间禁止切换
        with self.lock:
            busy = self.is_processing
        if busy:
            messagebox.showwarning(
                _("警告"), _("任务正在处理中，请等待完成后再切换语言"),
                parent=self.root)
            for c, v in self._lang_vars.items():
                v.set(c == get_language())
            return
        set_language(code)
        # 语言包缺失/损坏时 load_lang 会保留原语言与现有译文（避免界面文案错位）。
        # 单选勾选必须按实际生效语言回填，否则会出现「菜单勾选了新语言、界面仍
        # 是旧语言」的状态漂移（再次点击同一项也不会自愈）。
        actual = get_language()
        if actual != code:
            log_warning(
                f"切换语言未生效: 请求 {code}，实际 {actual}"
                "（语言包加载失败，保持原语言）")
        for c, v in self._lang_vars.items():
            v.set(c == actual)
        self.root.title(_("图像地理位置信息处理工具"))
        self.notebook.tab(0, text=_("地理位置处理"))
        self.notebook.tab(1, text=_("日期处理"))
        self._menubar.entryconfig(self._lang_menu_idx, label=_("Language"))
        self._localize_macos_app_menu()
        self.geo_tab.rebuild_ui()
        self.date_tab.rebuild_ui()
        # 已打开的结果窗口/幻灯片窗口独立于主窗口，需同步重译，避免新旧语言混排
        try:
            from ui.results_window import retranslate_open_result_windows
            retranslate_open_result_windows()
        except Exception:
            log_exc()
        try:
            from ui.slideshow import retranslate_open_slideshow_windows
            retranslate_open_slideshow_windows()
        except Exception:
            log_exc()
        idx = self.notebook.index(self.notebook.select())
        cur_h = self.root.winfo_height()
        new_width = max(self._calc_tab_width(idx), 520 if idx == 0 else 750)
        self.root.geometry(f"{new_width}x{cur_h}+{self.root.winfo_x()}+{self.root.winfo_y()}")

    def _destroy_edit_windows(self):
        """销毁所有编辑对话框（正常退出与强制退出分支共用）"""
        for win in list(self.edit_windows):
            try:
                if win.winfo_exists():
                    win.destroy()
            except Exception:
                pass

    def _on_window_close(self):
        try:
            self._save_window_geometry()

            # v3.1.33 起目录/备份缓存清理任务改在全局 io_pool 中执行（删除/截断文件），
            # 不登记 background_threads：关窗前短暂等待其完成，避免界面已退出而
            # 清理仍在后台进行（超时不再等待，执行器线程会在进程退出时 join 完成）
            try:
                from utils.cleanup_utils import wait_pending_cleanup_tasks
                wait_pending_cleanup_tasks(timeout=2.0)
            except Exception:
                log_exc()

            # 等待后台任务完成，避免 daemon 线程被强杀导致 ExifTool 写入截断损坏文件
            with self.lock:
                alive = [t for t in self.background_threads if _thread_is_alive(t)]
            if alive:
                # 任务卡死（如 ExifTool 子进程挂起）时用户无法退出，
                # 提供明确风险提示的强制退出途径，默认不强制。
                # 纯读取的扫描结果导入不写文件，不提示「写入中断造成数据损坏」
                dt_tab = getattr(self, 'date_tab', None)
                gt_tab = getattr(self, 'geo_tab', None)
                pure_import_only = (
                    (bool(getattr(dt_tab, '_importing', False))
                     or bool(getattr(gt_tab, '_importing', False)))
                    and not getattr(dt_tab, '_processing', False)
                    and not getattr(gt_tab, '_geo_process_active', False))
                close_prompt = (
                    _("当前正在导入扫描结果（仅读取文件，不会修改文件）。\n确定要退出吗？")
                    if pure_import_only else
                    _("仍有任务正在处理中。\n强制退出可能中断文件写入并造成数据损坏。\n确定要强制退出吗？"))
                force = messagebox.askyesno(
                    _("警告"), close_prompt, parent=self.root)
                if not force:
                    return
                self._closing = True
                # 先通知各标签页协作式停止（置位停止事件），再短暂等待
                # 后台线程收敛，避免退出阶段继续向已关闭的线程池提交任务
                for _tab in (getattr(self, 'geo_tab', None),
                             getattr(self, 'date_tab', None)):
                    ev = getattr(_tab, '_stop_event', None)
                    if ev is not None:
                        try:
                            ev.set()
                        except Exception:
                            pass
                deadline = time.monotonic() + 1.0
                for t in alive:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        t.join(timeout=remaining)
                    except Exception:
                        break
                # 关闭 ExifTool 常驻进程池，避免强制退出后残留孤儿 perl 进程
                try:
                    from utils.exif_utils import close_exiftool_pool
                    close_exiftool_pool()
                except Exception:
                    log_exc()
                # 与正常退出分支一致：先销毁仍打开的编辑对话框再销毁主窗口
                self._destroy_edit_windows()
                self.root.destroy()
                return

            self._destroy_edit_windows()
            self._closing = True
            self.root.destroy()
        except Exception:
            log_exc()
            try:
                self._closing = True
                self.root.destroy()
            except Exception:
                pass

    def create_widgets(self):
        main = ttk.Frame(self.root, padding="00")
        main.pack(fill=tk.BOTH, expand=True)

        self.notebook = ttk.Notebook(main)
        self.notebook.pack(fill=tk.BOTH, expand=True)

        self.geo_tab = GeoTab(self.notebook, self)
        self.notebook.add(self.geo_tab.frame, text=_("地理位置处理"))

        self.date_tab = DateTab(self.notebook, self)
        self.notebook.add(self.date_tab.frame, text=_("日期处理"))

        self.notebook.bind('<<NotebookTabChanged>>', self._on_tab_changed)

    def _calc_tab_width(self, idx):
        import tkinter.font as _tkfont
        font = _tkfont.nametofont("TkDefaultFont")
        return _calc_tab_width_for(idx, font.measure)

    def _on_tab_changed(self, event=None):
        try:
            sel = self.notebook.select()
            if not sel:
                return
            idx = self.notebook.index(sel)
            cur_h = self.root.winfo_height()

            new_width = max(self._calc_tab_width(idx), 520 if idx == 0 else 750)
            self.root.geometry(f"{new_width}x{cur_h}+{self.root.winfo_x()}+{self.root.winfo_y()}")
        except Exception:
            log_exc()
