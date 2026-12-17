"""编辑对话框集合"""

import os
import threading
import traceback
import webbrowser
from datetime import datetime

import tkinter as tk
from tkinter import ttk
from ui import custom_msgbox as messagebox
from utils.i18n import _

MAP_SELECTOR_URL = "https://maps.apple.com"
MAP_SELECTOR_URL_BACKUP = "https://guihuayun.com/maps/getxy.php?area"


def _is_url_reachable(url):
    try:
        from urllib.parse import urlparse
        import socket
        host = urlparse(url).hostname
        if not host:
            return False
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(5)
        try:
            sock.connect((host, 443))
            return True
        finally:
            sock.close()
    except Exception:
        return False

from utils.exif_utils import (
    remove_gps_info, update_file_gps,
)
from models.media_file import FileStatus, get_val, status_text
from utils.datetime_utils import is_valid_datetime
from services.date_processor import (
    update_file_shooting_date, clear_file_shooting_date
)
from services.geo_processor import (
    find_files_with_same_location
)


def _paste_date_to_entries(window, date_entry, time_entry):
    import re
    try:
        content = window.clipboard_get()
        m = re.search(r'(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}(?::\d{2})?)', content)
        if m:
            date_entry.delete(0, tk.END)
            date_entry.insert(0, m.group(1))
            time_entry.delete(0, tk.END)
            time_entry.insert(0, m.group(2))
            return True
        m = re.search(r'(\d{4}-\d{2}-\d{2})', content)
        if m:
            date_entry.delete(0, tk.END)
            date_entry.insert(0, m.group(1))
            return True
        try:
            messagebox.showwarning(_("粘贴失败"), _("剪贴板内容不包含有效日期格式"),
                                   parent=window)
        except Exception:
            traceback.print_exc()
    except Exception:
        try:
            messagebox.showwarning(_("粘贴失败"), _("无法读取剪贴板"), parent=window)
        except Exception:
            traceback.print_exc()
    return False


def _format_number(token):
    try:
        return str(float(token))
    except (TypeError, ValueError):
        return token


def _parse_coordinates(content):
    """解析坐标文本，返回 (纬度字符串, 经度字符串, 高度字符串或 None)

    统一约定为 "纬度, 经度[, 高度]"（与复制功能输出一致），并兼容：
      - 地图 URL 中的 ll=lat,lon（含 %2C 编码）
      - 带 N/S/E/W 方位标记的写法（如 "39.9N 116.4E"）
      - 经度在前的写法（首个数值超出纬度范围时自动交换）
    """
    if not content:
        return None
    import re

    m = re.search(r'[?&#]ll=(-?\d+\.?\d*)(?:%2C|,)(-?\d+\.?\d*)', content)
    if m:
        return (m.group(1), m.group(2), None)

    m = re.search(r'maps\.apple\.com\.cn.*?(-?\d+\.\d+).*?(-?\d+\.\d+)', content)
    if m:
        a, b = float(m.group(1)), float(m.group(2))
        if -90 <= a <= 90 and -180 <= b <= 180:
            return (m.group(1), m.group(2), None)
        if -90 <= b <= 90 and -180 <= a <= 180:
            return (m.group(2), m.group(1), None)

    # 带方位标记的格式
    ns_val = ns_dir = ew_val = ew_dir = None
    ns = re.search(r'([+-]?\d+(?:\.\d+)?)\s*°?\s*([NS])(?![A-Za-z0-9.])', content, re.I)
    if ns:
        ns_val, ns_dir = ns.group(1), ns.group(2)
    else:
        ns = re.search(r'(?<![A-Za-z0-9.])([NS])\s*([+-]?\d+(?:\.\d+)?)', content, re.I)
        if ns:
            ns_dir, ns_val = ns.group(1), ns.group(2)
    ew = re.search(r'([+-]?\d+(?:\.\d+)?)\s*°?\s*([EW])(?![A-Za-z0-9.])', content, re.I)
    if ew:
        ew_val, ew_dir = ew.group(1), ew.group(2)
    else:
        ew = re.search(r'(?<![A-Za-z0-9.])([EW])\s*([+-]?\d+(?:\.\d+)?)', content, re.I)
        if ew:
            ew_dir, ew_val = ew.group(1), ew.group(2)
    if ns_val is not None and ew_val is not None:
        try:
            lat_v = abs(float(ns_val)) * (-1 if ns_dir.upper() == 'S' else 1)
            lon_v = abs(float(ew_val)) * (-1 if ew_dir.upper() == 'W' else 1)
            if -90 <= lat_v <= 90 and -180 <= lon_v <= 180:
                return (_format_number(lat_v), _format_number(lon_v), None)
        except ValueError:
            pass

    nums = re.findall(r'-?\d+(?:\.\d+)?', content)
    if len(nums) >= 2:
        try:
            vals = [float(x) for x in nums]
        except ValueError:
            return None
        a, b = vals[0], vals[1]
        lat_tok, lon_tok = nums[0], nums[1]
        # 默认按 "纬度, 经度" 解析；若首个数值超出纬度范围则按 "经度, 纬度" 交换
        if not (-90 <= a <= 90) and (-90 <= b <= 90) and (-180 <= a <= 180):
            lat_tok, lon_tok = nums[1], nums[0]
            lat_val, lon_val = b, a
        else:
            lat_val, lon_val = a, b
        if not (-90 <= lat_val <= 90) or not (-180 <= lon_val <= 180):
            return None
        alt_str = _format_number(nums[2]) if len(nums) >= 3 else None
        return (_format_number(lat_tok), _format_number(lon_tok), alt_str)
    return None


def _open_map_selector_async(root):
    """在后台线程检测地图网站可达性后打开浏览器，避免阻塞 UI 线程"""
    def worker():
        try:
            url = MAP_SELECTOR_URL if _is_url_reachable(MAP_SELECTOR_URL) else MAP_SELECTOR_URL_BACKUP
        except Exception:
            url = MAP_SELECTOR_URL_BACKUP

        def open_url():
            try:
                webbrowser.open(url)
            except Exception:
                traceback.print_exc()
        try:
            root.after(0, open_url)
        except Exception:
            open_url()

    threading.Thread(target=worker, daemon=True).start()


class EditCoordinatesDialog:
    """编辑 GPS 坐标对话框"""

    def __init__(self, app, file_info, tree, item_id, parent_window,
                 results_window=None):
        self.app = app
        self.file_info = file_info
        self.tree = tree
        self.item_id = item_id
        self.parent_window = parent_window
        self.results_window = results_window

        ww, wh = 420, 400
        x = max(0, parent_window.winfo_rootx() + parent_window.winfo_width() // 2 - ww // 2)
        y = max(0, parent_window.winfo_rooty() + parent_window.winfo_height() // 2 - wh // 2)

        self.window = tk.Toplevel(parent_window)
        self.window.transient(parent_window)
        self.window.grab_set()

        self.window.title(_("编辑位置信息"))
        self.window.geometry(f"{ww}x{wh}+{x}+{y}")
        self.window.resizable(True, True)
        app.edit_windows.append(self.window)

        def on_close():
            self._close_window()
        self.window.protocol("WM_DELETE_WINDOW", on_close)

        self._build_ui()

    def _close_window(self):
        try:
            if hasattr(self, '_timer'):
                self.window.after_cancel(self._timer)
        except Exception:
            traceback.print_exc()
        try:
            if self.window in self.app.edit_windows:
                self.app.edit_windows.remove(self.window)
        except Exception:
            traceback.print_exc()
        try:
            self.window.destroy()
        except Exception:
            traceback.print_exc()

    def _build_ui(self):
        vcmd = (self.window.register(self._validate_float), '%P')

        ttk.Label(self.window,
                  text=_("编辑文件: ") + self.file_info.filename,
                  font=('', 10, 'bold')).pack(pady=8)

        form = ttk.Frame(self.window)
        form.pack(padx=12, pady=5, fill=tk.X)

        self.lat_var = tk.StringVar(
            value=str(self.file_info.latitude) if self.file_info.latitude is not None else "")
        self.lon_var = tk.StringVar(
            value=str(self.file_info.longitude) if self.file_info.longitude is not None else "")
        self.alt_var = tk.StringVar(
            value=str(self.file_info.altitude) if self.file_info.altitude is not None else "")

        ttk.Label(form, text=_("纬度 (Latitude):")).grid(row=0, column=0, sticky=tk.E, pady=4, padx=(0, 10))
        ttk.Entry(form, textvariable=self.lat_var, validate='key',
                  validatecommand=vcmd, width=20).grid(row=0, column=1, sticky=tk.W, pady=4)

        ttk.Label(form, text=_("经度 (Longitude):")).grid(row=1, column=0, sticky=tk.E, pady=4, padx=(0, 10))
        ttk.Entry(form, textvariable=self.lon_var, validate='key',
                  validatecommand=vcmd, width=20).grid(row=1, column=1, sticky=tk.W, pady=4)

        ttk.Label(form, text=_("高度 (Altitude):")).grid(row=2, column=0, sticky=tk.E, pady=4, padx=(0, 10))
        ttk.Entry(form, textvariable=self.alt_var, validate='key',
                  validatecommand=vcmd, width=20).grid(row=2, column=1, sticky=tk.W, pady=4)

        form.columnconfigure(0, weight=1)
        form.columnconfigure(1, weight=1)

        cp_frame = ttk.Frame(self.window)
        cp_frame.pack(pady=8)
        ttk.Button(cp_frame, text=_("复制位置信息"),
                   command=self._copy_location).pack(side=tk.LEFT, padx=(0, 10))
        ttk.Button(cp_frame, text=_("粘贴位置信息"),
                   command=self._paste_location).pack(side=tk.LEFT)

        self.clip_status_var = tk.StringVar()
        self.clip_status_label = ttk.Label(self.window, textvariable=self.clip_status_var,
                                           foreground="#666", font=('', 9))
        self.clip_status_label.pack()
        self._update_clip_status()

        info = ttk.Label(self.window,
                         text=_("提示:\n• 纬度范围: -90 到 90\n• 经度范围: -180 到 180\n• 高度单位: 米\n• 留空表示删除该信息\n• 使用复制/粘贴功能可快速应用相同位置"),
                         justify=tk.LEFT, foreground="gray", font=('', 9))
        info.pack(pady=(5, 8))

        btn_frame = ttk.Frame(self.window)
        btn_frame.pack(pady=(12, 0))

        ttk.Button(btn_frame, text=_("保存修改"),
                   command=self._save).pack(side=tk.LEFT, padx=5)
        ttk.Button(btn_frame, text=_("清空GPS"),
                   command=self._clear_gps).pack(side=tk.LEFT, padx=5)
        ttk.Button(btn_frame, text=_("地图选择"),
                   command=self._map_selector).pack(side=tk.LEFT, padx=5)
        ttk.Button(btn_frame, text=_("取消"),
                   command=self._close_window).pack(side=tk.LEFT, padx=5)

        self.status_label = ttk.Label(self.window, text="", font=('', 14, 'bold'))
        self.status_label.pack(pady=(0, 0))

        ttk.Label(self.window,
                  text=_("地图选择提示:\nhttps://maps.apple.com 地图上，左键点按选定的地址，显示已标记位置时，复制浏览器地址栏的内容，程序会自动分析GPS数据。"),
                  foreground="gray", font=('', 8), wraplength=360).pack(pady=(0, 3))

        self.window.bind('<Return>', lambda e: self._save())
        self.window.bind('<Escape>', lambda e: self._close_window())
        self.window.bind('<Control-s>', lambda e: self._save())
        self.window.bind('<Command-s>', lambda e: self._save())
        self.window.bind('<Command-w>', lambda e: self._close_window())
        self.window.bind('<Control-v>', lambda e: self._paste_location())
        self.window.bind('<FocusIn>', lambda e: self._update_clip_status())

    def _validate_float(self, value):
        if value == "" or value == "-":
            return True
        try:
            float(value)
            return True
        except ValueError:
            return False

    def _copy_location(self):
        lat = self.file_info.latitude
        lon = self.file_info.longitude
        alt = self.file_info.altitude
        if lat is not None and lon is not None:
            # 与 _parse_coordinates 约定一致：纬度在前，经度在后
            text = f"{lat}, {lon}"
            if alt is not None:
                text += f", {alt}"
            try:
                self.window.clipboard_clear()
                self.window.clipboard_append(text)
            except Exception:
                try:
                    self.app.root.clipboard_clear()
                    self.app.root.clipboard_append(text)
                except Exception:
                    traceback.print_exc()

            self.app.location_clipboard.update({
                'latitude': lat, 'longitude': lon, 'altitude': alt,
                'source_file': self.file_info.filename,
                'timestamp': datetime.now(),
            })
            self._update_clip_status()

            messagebox.showinfo(_("已复制"),
                                _("纬度: ") + str(lat) + "\n" + _("经度: ") + str(lon) + "\n" + _("高度: ") + (str(alt) if alt is not None else _('无')) + "\n\n" + _("(已写入系统剪贴板)"),
                                parent=self.window)

    def _parse_coordinates(self, content):
        return _parse_coordinates(content)

    def _paste_location(self):
        lat_str = lon_str = alt_str = None
        try:
            content = self.window.clipboard_get()
            result = self._parse_coordinates(content)
            if result:
                lat_str, lon_str, alt_str = result
        except Exception:
            traceback.print_exc()

        if lat_str is not None and lon_str is not None:
            self.lat_var.set(lat_str)
            self.lon_var.set(lon_str)
            self.alt_var.set(alt_str if alt_str is not None else "")
            return

        clip = self.app.location_clipboard
        if clip['latitude'] is None and clip['longitude'] is None:
            messagebox.showwarning(_("粘贴失败"), _("系统剪贴板和位置信息剪贴板均为空\n请先复制位置信息"), parent=self.window)
            return

        ts = clip.get('timestamp')
        if ts:
            age = (datetime.now() - ts).total_seconds()
            if age > 86400:
                if not messagebox.askyesno(_("剪贴板已过期"),
                    _("内部剪贴板中的位置信息已超过24小时（") + str(int(age/3600)) + _("小时前复制），\n")
                    + _("来源: ") + clip.get('source_file', _('未知')) + "\n"
                    + _("复制时间: ") + ts.strftime('%Y-%m-%d %H:%M:%S') + "\n\n"
                    + _("是否仍要粘贴？"), parent=self.window):
                    return

        self.lat_var.set(str(clip['latitude']) if clip['latitude'] is not None else "")
        self.lon_var.set(str(clip['longitude']) if clip['longitude'] is not None else "")
        self.alt_var.set(str(clip['altitude']) if clip['altitude'] is not None else "")

    def _update_clip_status(self):
        try:
            content = self.window.clipboard_get()
            result = self._parse_coordinates(content)
            if result:
                lat_str, lon_str, alt_str = result
                lat, lon = float(lat_str), float(lon_str)
                alt = float(alt_str) if alt_str else None
                ic = self.app.location_clipboard
                if (ic['latitude'] is not None
                        and abs(ic['latitude'] - lat) < 1e-6
                        and abs(ic['longitude'] - lon) < 1e-6):
                    text = (_("剪贴板: ") + f"({lat_str}, {lon_str})"
                            + _(" | 来源: ") + ic.get('source_file', _('未知')))
                    if ic.get('timestamp'):
                        age = (datetime.now() - ic['timestamp']).total_seconds()
                        text += _(" | ") + f"{age/3600:.1f}h" + _("前")
                    self.clip_status_var.set(text)
                else:
                    self.clip_status_var.set(
                        _("剪贴板: ") + f"({lat_str}, {lon_str})" + _(" | 来源: 系统剪贴板"))
                return
        except Exception:
            traceback.print_exc()

        ic = self.app.location_clipboard
        if ic['latitude'] is not None:
            text = (_("剪贴板: ") + f"({ic['latitude']}, {ic['longitude']})"
                    + _(" | 来源: ") + ic.get('source_file', _('未知')))
            if ic.get('timestamp'):
                age = (datetime.now() - ic['timestamp']).total_seconds()
                text += _(" | ") + f"{age/3600:.1f}h" + _("前")
            self.clip_status_var.set(text)
            return

        self.clip_status_var.set("")

    def _save(self):
        try:
            new_lat = self.lat_var.get().strip()
            new_lon = self.lon_var.get().strip()
            new_alt = self.alt_var.get().strip()

            lat_val = float(new_lat) if new_lat else None
            lon_val = float(new_lon) if new_lon else None
            alt_val = float(new_alt) if new_alt else None

            if (lat_val is None) != (lon_val is None):
                messagebox.showerror(_("错误"), _("纬度和经度必须同时填写或同时留空"), parent=self.window)
                return
            if lat_val is not None and not -90 <= lat_val <= 90:
                messagebox.showerror(_("错误"), _("纬度必须在-90到90之间"), parent=self.window)
                return
            if lon_val is not None and not -180 <= lon_val <= 180:
                messagebox.showerror(_("错误"), _("经度必须在-180到180之间"), parent=self.window)
                return

            old_lat, old_lon = self.file_info.latitude, self.file_info.longitude

            needs_batch = False
            same_loc_files = []
            if old_lat is not None and old_lon is not None and lat_val is not None and lon_val is not None:
                if abs(old_lat - lat_val) > 1e-6 or abs(old_lon - lon_val) > 1e-6:
                    same_loc_files = find_files_with_same_location(
                        self.app, old_lat, old_lon,
                        self.file_info.altitude, tolerance=1e-6)
                    same_loc_files = [f for f in same_loc_files
                                      if f is not self.file_info]
                    if same_loc_files:
                        msg = (_("发现 ") + str(len(same_loc_files))
                               + _(" 个文件与 '") + self.file_info.filename + "'\n"
                               + _("具有相同的位置 (") + f"{old_lat:.6f}, {old_lon:.6f}" + _(")。\n\n")
                               + _("是否要将这些文件的位置也一并更新？"))
                        dlg = tk.Toplevel(self.window)
                        dlg.title(_("确认批量修改"))
                        dlg.transient(self.window)
                        dlg.grab_set()
                        ttk.Label(dlg, text=msg, wraplength=380, justify=tk.LEFT,
                                 padding=12).pack(fill=tk.BOTH, expand=True)
                        bf = ttk.Frame(dlg)
                        bf.pack(pady=6)
                        dlg.update_idletasks()
                        x = self.window.winfo_rootx() + self.window.winfo_width() // 2 - dlg.winfo_reqwidth() // 2
                        y = self.window.winfo_rooty() + self.window.winfo_height() // 2 - dlg.winfo_reqheight() // 2
                        dlg.geometry(f"+{max(0,x)}+{max(0,y)}")
                        dlg.resizable(False, False)
                        result = [0]
                        def set_result(v):
                            result[0] = v
                            dlg.destroy()
                        ttk.Button(bf, text=_("修改当前"),
                                  command=lambda: set_result(1)).pack(side=tk.LEFT, padx=5)
                        ttk.Button(bf, text=_("全部修改"),
                                  command=lambda: set_result(2)).pack(side=tk.LEFT, padx=5)
                        ttk.Button(bf, text=_("取消"),
                                  command=lambda: set_result(0)).pack(side=tk.LEFT, padx=5)
                        dlg.protocol("WM_DELETE_WINDOW", lambda: set_result(0))
                        self.window.wait_window(dlg)
                        if result[0] == 0:
                            return
                        needs_batch = (result[0] == 2)

            if lat_val is None and lon_val is None:
                remove_gps_info(self.file_info.path)
            else:
                loc_info = {'latitude': lat_val, 'longitude': lon_val, 'altitude': alt_val}
                update_file_gps(self.file_info.path, loc_info)

            self.file_info.latitude = lat_val
            self.file_info.longitude = lon_val
            self.file_info.altitude = alt_val

            if needs_batch and same_loc_files:
                from concurrent.futures import ThreadPoolExecutor, as_completed
                total = len(same_loc_files)
                rw = self.results_window
                if rw:
                    rw.progress_bar['value'] = 0
                    rw.progress_bar['maximum'] = total
                    rw.progress_label.config(text=_("批量更新中... 0/") + str(total))

                def process_one(f):
                    try:
                        loc = {'latitude': lat_val, 'longitude': lon_val, 'altitude': alt_val}
                        update_file_gps(f.path, loc)
                        f.latitude = lat_val
                        f.longitude = lon_val
                        f.altitude = alt_val
                        return True
                    except Exception:
                        return False

                done = 0
                batch_failures = 0
                _lock = threading.Lock()
                with ThreadPoolExecutor(max_workers=min(32, (os.cpu_count() or 4) * 2)) as pool:
                    futs = {pool.submit(process_one, f): f for f in same_loc_files}
                    for fut in as_completed(futs):
                        if not fut.result():
                            with _lock:
                                batch_failures += 1
                        with _lock:
                            done += 1
                        if rw:
                            rw.progress_bar['value'] = done
                            rw.progress_label.config(text=_("批量更新中... ") + str(done) + "/" + str(total))
                            rw.window.update_idletasks()

                if rw:
                    rw.progress_bar['maximum'] = 100
                if batch_failures > 0:
                    if rw:
                        rw.progress_label.config(text=_("部分失败: ") + str(batch_failures) + _(" 个失败"))
                    else:
                        messagebox.showwarning(_("部分失败"),
                            _("有 ") + str(batch_failures) + _(" 个相同位置的文件更新失败"),
                            parent=self.window)

            with self.app.lock:
                if (old_lat is None or old_lon is None) and (lat_val is not None and lon_val is not None):
                    if self.file_info in self.app.b:
                        self.app.b.remove(self.file_info)
                        self.app.a.append(self.file_info)
                elif (old_lat is not None and old_lon is not None) and (lat_val is None or lon_val is None):
                    if self.file_info in self.app.a:
                        self.app.a.remove(self.file_info)
                        self.app.b.append(self.file_info)

            try:
                self.tree.delete(self.item_id)
            except Exception:
                traceback.print_exc()

            if self.results_window:
                self.results_window.refresh()

            try:
                rw = self.results_window
                if rw:
                    rw.progress_label.config(text="")
                    rw.progress_bar['value'] = 25
                    rw.window.after(50, lambda: rw.progress_bar.config(value=50))
                    rw.window.after(100, lambda: rw.progress_bar.config(value=75))
                    rw.window.after(150, lambda: (rw.progress_bar.config(value=100),
                                                   rw.progress_label.config(text=_("位置信息已更新"))))
            except Exception:
                traceback.print_exc()
            self._close_window()

        except ValueError:
            try:
                messagebox.showerror(_("错误"), _("请输入有效的数值"), parent=self.window)
            except Exception:
                traceback.print_exc()
        except Exception:
            traceback.print_exc()
            try:
                messagebox.showerror(_("错误"), _("操作失败"), parent=self.window)
            except Exception:
                traceback.print_exc()

    def _clear_gps(self):
        if messagebox.askyesno(_("确认清空"),
                                _("确定要清空 '") + self.file_info.filename + _(" 的GPS信息吗？"),
                                parent=self.window):
            try:
                remove_gps_info(self.file_info.path)
                self.file_info.latitude = None
                self.file_info.longitude = None
                self.file_info.altitude = None

                with self.app.lock:
                    if self.file_info in self.app.a:
                        self.app.a.remove(self.file_info)
                        self.app.b.append(self.file_info)

                try:
                    self.tree.delete(self.item_id)
                except Exception:
                    traceback.print_exc()

                if self.results_window:
                    try:
                        self.results_window.refresh()
                    except Exception:
                        traceback.print_exc()

                try:
                    messagebox.showinfo(_("成功"), _("GPS信息已清空"), parent=self.window)
                except Exception:
                    try:
                        messagebox.showinfo(_("成功"), _("GPS信息已清空"))
                    except Exception:
                        traceback.print_exc()
                self._close_window()
            except Exception:
                traceback.print_exc()
                try:
                    messagebox.showerror(_("错误"), _("操作失败"), parent=self.window)
                except Exception:
                    traceback.print_exc()

    def _map_selector(self):
        _open_map_selector_async(self.app.root)


class EditShootingDateDialog:
    """编辑拍摄日期对话框"""

    def __init__(self, app, file_info, tree=None, item_id=None,
                 parent_window=None, results_window=None, is_date_tab=False):
        self.app = app
        self.file_info = file_info
        self.tree = tree
        self.item_id = item_id
        self.parent_window = parent_window or app.root
        self.results_window = results_window
        self.is_date_tab = is_date_tab

        file_path = get_val(file_info, 'path', '')
        self.file_path = str(file_path) if file_path else ''
        self.file_ext = os.path.splitext(self.file_path)[1].lower() if self.file_path else ''

        orig_date = get_val(file_info, 'original_date', None)
        dt = get_val(file_info, 'dt', None)
        self.current_date = None
        if orig_date not in (None, '', _('无'), _('无（已清除）')):
            try:
                self.current_date = datetime.strptime(str(orig_date), '%Y-%m-%d %H:%M:%S')
            except (ValueError, TypeError):
                self.current_date = None
        if self.current_date is None and is_valid_datetime(dt):
            self.current_date = dt

        self._create_window()

    def _get_info(self, key, default=''):
        return get_val(self.file_info, key, default)

    def _create_window(self):
        ww, wh = 360, 270
        target = self.parent_window
        try:
            x = target.winfo_rootx() + target.winfo_width() // 2 - ww // 2
            y = target.winfo_rooty() + target.winfo_height() // 2 - wh // 2
        except Exception:
            x, y = 100, 100

        self.window = tk.Toplevel(target)
        self.window.transient(target)
        self.window.grab_set()

        self.window.title(_("编辑拍摄日期 - ") + self._get_info('filename', ''))
        self.window.geometry(f"{ww}x{wh}+{max(0,x)}+{max(0,y)}")
        self.window.resizable(False, False)

        main = ttk.Frame(self.window, padding=10)
        main.pack(fill=tk.BOTH, expand=True)

        info_frame = ttk.LabelFrame(main, text=_("文件信息"), padding=6)
        info_frame.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(info_frame,
                 text=_("文件名: ") + self._get_info('filename', ''),
                 font=('', 10)).pack(anchor=tk.W)
        current_date_str = self.current_date.strftime('%Y-%m-%d %H:%M:%S') if self.current_date else _('无')
        ttk.Label(info_frame,
                 text=_("当前拍摄日期: ") + current_date_str,
                 font=('', 10)).pack(anchor=tk.W)

        input_frame = ttk.LabelFrame(main, text=_("新的拍摄日期"), padding=8)
        input_frame.pack(fill=tk.X, pady=(0, 6))

        dt_f = ttk.Frame(input_frame)
        dt_f.pack(expand=True)
        ttk.Label(dt_f, text=_("日期:"), font=('', 11)).pack(side=tk.LEFT, padx=(0, 6))
        self.date_entry = ttk.Entry(dt_f, width=11, font=('', 11))
        self.date_entry.pack(side=tk.LEFT, padx=(0, 15))
        self.date_entry.insert(0, self.current_date.strftime('%Y-%m-%d') if self.current_date else '')
        ttk.Label(dt_f, text=_("时间:"), font=('', 11)).pack(side=tk.LEFT, padx=(0, 6))
        self.time_entry = ttk.Entry(dt_f, width=9, font=('', 11))
        self.time_entry.pack(side=tk.LEFT)
        self.time_entry.insert(0, self.current_date.strftime('%H:%M:%S') if self.current_date else '')

        if self.is_date_tab:
            ttk.Label(input_frame, text=_("留空日期和时间可清除拍摄日期"),
                     font=('', 9), foreground='gray').pack(pady=(4, 0))

        cp_frame = ttk.Frame(main)
        cp_frame.pack(pady=(0, 6))
        ttk.Button(cp_frame, text=_("复制日期"),
                   command=self._copy_date, width=10).pack(side=tk.LEFT, padx=5)
        ttk.Button(cp_frame, text=_("粘贴日期"),
                   command=self._paste_date, width=10).pack(side=tk.LEFT, padx=5)

        btn_frame = ttk.Frame(main)
        btn_frame.pack()
        ttk.Button(btn_frame, text=_("保存"),
                   command=self._save, width=10).pack(side=tk.LEFT, padx=6)
        ttk.Button(btn_frame, text=_("取消"),
                   command=self.window.destroy, width=10).pack(side=tk.LEFT, padx=6)

        self.window.bind('<Return>', lambda e: self._save())
        self.window.bind('<Escape>', lambda e: self.window.destroy())
        self.window.bind('<Control-s>', lambda e: self._save())
        self.window.bind('<Command-s>', lambda e: self._save())
        self.window.bind('<Control-c>', lambda e: self._copy_date())
        self.window.bind('<Command-c>', lambda e: self._copy_date())
        self.window.bind('<Control-v>', lambda e: self._paste_date())
        self.window.bind('<Command-v>', lambda e: self._paste_date())

    def _copy_date(self):
        try:
            text = f"{self.date_entry.get().strip()} {self.time_entry.get().strip()}"
            if text.strip():
                self.window.clipboard_clear()
                self.window.clipboard_append(text)
                try:
                    messagebox.showinfo(_("已复制"), _("日期已复制到剪贴板:\n") + text,
                                       parent=self.window)
                except Exception:
                    traceback.print_exc()
        except Exception:
            traceback.print_exc()

    def _paste_date(self):
        _paste_date_to_entries(self.window, self.date_entry, self.time_entry)

    def _save(self):
        try:
            date_str = self.date_entry.get().strip()
            time_str = self.time_entry.get().strip()

            if date_str and time_str:
                try:
                    new_dt = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    messagebox.showerror(_("错误"), _("日期时间格式不正确"), parent=self.window)
                    return
            elif date_str or time_str:
                messagebox.showerror(_("错误"), _("请同时填写日期和时间，或都留空"), parent=self.window)
                return
            else:
                new_dt = None

            if new_dt is not None:
                update_file_shooting_date(self.file_path, new_dt, self.file_ext)
            else:
                clear_file_shooting_date(self.file_path, self.file_ext)

            new_status = FileStatus.MANUALLY_EDITED
            if isinstance(self.file_info, dict):
                self.file_info['original_date'] = (
                    new_dt.strftime('%Y-%m-%d %H:%M:%S') if new_dt is not None else None)
                self.file_info['manual_edit_date'] = True
                self.file_info['status'] = new_status
                self.file_info['status_detail'] = ''
            else:
                self.file_info.dt = new_dt
                self.file_info.manual_edit_date = True
                try:
                    self.file_info.status = new_status
                except Exception:
                    pass

            if self.tree:
                if self.is_date_tab:
                    try:
                        values = list(self.tree.item(self.item_id, 'values'))
                        if len(values) >= 5:
                            values[2] = self._get_info('original_date', None) or _('无')
                            if len(values) >= 6:
                                values[5] = status_text(new_status, '')
                            if (hasattr(self.results_window, 'operation_mode')
                                    and self.results_window.operation_mode.get() == "rename_file"
                                    and len(values) >= 6):
                                fp = self.file_path
                                new_fn = _('无拍摄日期')
                                if fp and new_dt:
                                    try:
                                        new_fn = self.results_window._gen_new_name(
                                            fp, new_dt, self.file_info)
                                    except ValueError:
                                        new_fn = _('文件名包含非法字符')
                                    if new_fn is None:
                                        if self.file_info.get('manual_rename'):
                                            new_fn = _('已手动重命名')
                                        else:
                                            new_fn = _('与原文件名相同')
                                values[4] = new_fn
                                self.file_info['_new_filename_display'] = new_fn
                            self.tree.item(self.item_id, values=values)
                    except Exception:
                        traceback.print_exc()
                if hasattr(self.tree, 'sync_search'):
                    try:
                        self.tree.sync_search()
                    except Exception:
                        traceback.print_exc()

            if self.results_window and hasattr(self.results_window, 'refresh'):
                try:
                    self.results_window.refresh()
                except Exception:
                    traceback.print_exc()

            try:
                log_date = new_dt.strftime('%Y-%m-%d %H:%M:%S') if new_dt else _('无（已清除）')
                log_msg = _("编辑拍摄日期: ") + os.path.basename(self.file_path) + " → " + log_date + "\n"
                if hasattr(self.results_window, '_append_log'):
                    try:
                        self.results_window._append_log(log_msg)
                    except Exception:
                        traceback.print_exc()
            except Exception:
                traceback.print_exc()
            try:
                if self.results_window and hasattr(self.results_window, '_pulse_progress'):
                    self.results_window._pulse_progress()
                elif self.results_window and hasattr(self.results_window, 'progress_bar'):
                    rw = self.results_window
                    rw.progress_label.config(text="")
                    rw.progress_bar['value'] = 25
                    rw.window.after(50, lambda: rw.progress_bar.config(value=50))
                    rw.window.after(100, lambda: rw.progress_bar.config(value=75))
                    rw.window.after(150, lambda: (rw.progress_bar.config(value=100),
                                                   rw.progress_label.config(text=_("拍摄日期已更新"))))
            except Exception:
                traceback.print_exc()
            try:
                self.window.destroy()
            except Exception:
                traceback.print_exc()
        except Exception:
            traceback.print_exc()
            try:
                messagebox.showerror(_("错误"), _("操作失败"), parent=self.window)
            except Exception:
                traceback.print_exc()


class BatchDateEditDialog:
    """批量编辑拍摄日期对话框"""

    def __init__(self, app, selected_files, tree, is_date_tab=False,
                 refresh_callback=None):
        self.app = app
        self.selected_files = selected_files
        self.tree = tree
        self.is_date_tab = is_date_tab
        self.refresh_callback = refresh_callback

        parent = tree.winfo_toplevel() if tree else app.root

        ww, wh = 360, 250
        try:
            x = parent.winfo_x() + parent.winfo_width() // 2 - ww // 2
            y = parent.winfo_y() + parent.winfo_height() // 2 - wh // 2
            geom = f"{ww}x{wh}+{x}+{y}"
        except Exception:
            geom = f"{ww}x{wh}+100+100"

        self.window = tk.Toplevel(parent)
        self.window.transient(parent)
        self.window.grab_set()

        self.window.title(_("批量编辑拍摄日期"))
        self.window.geometry(geom)
        self.window.resizable(False, False)

        self._build_ui()

    def _build_ui(self):
        main = ttk.Frame(self.window, padding=10)
        main.pack(fill=tk.BOTH, expand=True)

        info = ttk.LabelFrame(main, text=_("选中文件"), padding=6)
        info.pack(fill=tk.X, pady=(0, 6))
        ttk.Label(info, text=_("已选择 ") + str(len(self.selected_files)) + _(" 个文件"),
                 font=('', 10)).pack()

        input_f = ttk.LabelFrame(main, text=_("新的拍摄日期"), padding=8)
        input_f.pack(fill=tk.X, pady=(0, 6))

        dt_f = ttk.Frame(input_f)
        dt_f.pack(expand=True)
        ttk.Label(dt_f, text=_("日期:"), font=('', 11)).pack(side=tk.LEFT, padx=(0, 6))
        self.date_entry = ttk.Entry(dt_f, width=11, font=('', 11))
        self.date_entry.pack(side=tk.LEFT, padx=(0, 15))
        self.date_entry.insert(0, datetime.now().strftime('%Y-%m-%d'))
        ttk.Label(dt_f, text=_("时间:"), font=('', 11)).pack(side=tk.LEFT, padx=(0, 6))
        self.time_entry = ttk.Entry(dt_f, width=9, font=('', 11))
        self.time_entry.pack(side=tk.LEFT)
        self.time_entry.insert(0, datetime.now().strftime('%H:%M:%S'))

        cp_frame = ttk.Frame(main)
        cp_frame.pack(pady=(0, 6))
        ttk.Button(cp_frame, text=_("复制日期"),
                   command=self._copy_date, width=10).pack(side=tk.LEFT, padx=5)
        ttk.Button(cp_frame, text=_("粘贴日期"),
                   command=self._paste_date, width=10).pack(side=tk.LEFT, padx=5)

        btn_f = ttk.Frame(main)
        btn_f.pack()
        self.status_lbl = tk.Label(btn_f, text="", font=('', 10, 'bold'))
        self.status_lbl.pack(pady=(0, 6))
        bc = ttk.Frame(btn_f)
        bc.pack()
        self.apply_btn = ttk.Button(bc, text=_("应用"), command=self._apply, width=10)
        self.apply_btn.pack(side=tk.LEFT, padx=6)
        ttk.Button(bc, text=_("取消"), command=self.window.destroy, width=10).pack(side=tk.LEFT, padx=6)

        self.window.bind('<Return>', lambda e: self._apply())
        self.window.bind('<Escape>', lambda e: self.window.destroy())
        self.window.bind('<Control-c>', lambda e: self._copy_date())
        self.window.bind('<Command-c>', lambda e: self._copy_date())
        self.window.bind('<Control-v>', lambda e: self._paste_date())
        self.window.bind('<Command-v>', lambda e: self._paste_date())

    def _copy_date(self):
        try:
            text = f"{self.date_entry.get().strip()} {self.time_entry.get().strip()}"
            if text.strip():
                self.window.clipboard_clear()
                self.window.clipboard_append(text)
                try:
                    messagebox.showinfo(_("已复制"), _("日期已复制到剪贴板:\n") + text,
                                       parent=self.window)
                except Exception:
                    traceback.print_exc()
        except Exception:
            traceback.print_exc()

    def _paste_date(self):
        _paste_date_to_entries(self.window, self.date_entry, self.time_entry)

    def _apply(self):
        try:
            date_str = self.date_entry.get().strip()
            time_str = self.time_entry.get().strip()
            if not date_str or not time_str:
                messagebox.showwarning(_("输入错误"), _("请输入完整的日期和时间"), parent=self.window)
                return
            new_dt = datetime.strptime(f"{date_str} {time_str}", "%Y-%m-%d %H:%M:%S")

            self.window.destroy()

            if self.refresh_callback:
                try:
                    self.refresh_callback(new_dt, self.selected_files)
                except Exception:
                    traceback.print_exc()
                return

            from concurrent.futures import ThreadPoolExecutor, as_completed
            from services.date_processor import update_file_shooting_date

            def process_one(fi):
                try:
                    fp = get_val(fi, 'path', '')
                    ext = os.path.splitext(str(fp))[1].lower()
                    update_file_shooting_date(str(fp), new_dt, ext)
                    if isinstance(fi, dict):
                        fi['original_date'] = new_dt.strftime('%Y-%m-%d %H:%M:%S')
                        fi['manual_edit_date'] = True
                        fi['status'] = FileStatus.DATE_CHANGED
                        fi['status_detail'] = ''
                    else:
                        fi.dt = new_dt
                        fi.manual_edit_date = True
                    return True, None
                except Exception as e:
                    return False, str(e)

            prog_total = len(self.selected_files)
            prog_done = [0]
            prog_success = [0]
            prog_failed = [0]
            prog_lock = threading.Lock()

            def process():
                try:
                    with ThreadPoolExecutor(max_workers=min(8, (os.cpu_count() or 4) * 2)) as pool:
                        futs = {pool.submit(process_one, fi): fi for fi in self.selected_files}
                        for fut in as_completed(futs):
                            ok, _ = fut.result()
                            with prog_lock:
                                if ok:
                                    prog_success[0] += 1
                                else:
                                    prog_failed[0] += 1
                                prog_done[0] += 1
                except Exception:
                    traceback.print_exc()

            prog_thread = threading.Thread(target=process, daemon=True)
            self._update_results_progress(0, _("处理中..."))

            def poll():
                alive = prog_thread.is_alive()
                with prog_lock:
                    d = prog_done[0]
                    s = prog_success[0]
                    f = prog_failed[0]
                if not alive:
                    self._finish_up(s, f)
                    return
                if prog_total > 0:
                    pct = d / prog_total * 100
                    txt = _("处理中...") if d == 0 else (_("进度: ") + str(d) + "/" + str(prog_total))
                    rw = self.app.geo_tab.result_window
                    if rw and hasattr(rw, 'progress_bar'):
                        rw.progress_bar['value'] = pct
                        rw.progress_label.config(text=txt)
                        rw.window.update_idletasks()
                self.app.root.after(200, poll)

            prog_thread.start()
            poll()
        except ValueError:
            try:
                messagebox.showerror(_("格式错误"), _("日期时间格式不正确"), parent=self.window)
            except Exception:
                traceback.print_exc()
        except Exception:
            traceback.print_exc()
            try:
                messagebox.showerror(_("错误"), _("操作失败"), parent=self.window)
            except Exception:
                traceback.print_exc()

    def _update_results_progress(self, value, text=""):
        try:
            rw = self.app.geo_tab.result_window
            if rw and hasattr(rw, 'progress_bar'):
                rw.progress_bar['value'] = value
                rw.progress_label.config(text=text)
                rw.window.update()
        except Exception:
            traceback.print_exc()

    def _finish_up(self, success, failed):
        try:
            rw = self.app.geo_tab.result_window
            if rw and hasattr(rw, 'progress_bar'):
                rw.progress_bar['value'] = 100
                rw.progress_label.config(text=_("完成: ") + str(success) + _("成功/") + str(failed) + _("失败"))
                rw.window.update()
        except Exception:
            traceback.print_exc()
        if self.tree:
            try:
                self.tree.sync_search()
            except Exception:
                traceback.print_exc()
class BatchLocationEditDialog:
    """批量编辑位置信息对话框"""

    def __init__(self, app, selected_files, tree):
        self.app = app
        self.selected_files = selected_files
        self.tree = tree
        parent = tree.winfo_toplevel() if tree else app.root

        ww, wh = 400, 340
        try:
            x = parent.winfo_x() + parent.winfo_width() // 2 - ww // 2
            y = parent.winfo_y() + parent.winfo_height() // 2 - wh // 2
            geom = f"{ww}x{wh}+{x}+{y}"
        except Exception:
            geom = f"{ww}x{wh}+100+100"

        self.window = tk.Toplevel(parent)
        self.window.transient(parent)
        self.window.grab_set()

        self.window.title(_("批量编辑位置信息"))
        self.window.geometry(geom)
        self.window.resizable(False, False)

        self._build_ui()

    def _build_ui(self):
        main = ttk.Frame(self.window, padding=8)
        main.pack(fill=tk.BOTH, expand=True)

        info = ttk.LabelFrame(main, text=_("选中文件"), padding=6)
        info.pack(fill=tk.X, pady=(0, 4))
        ttk.Label(info, text=_("已选择 ") + str(len(self.selected_files)) + _(" 个文件"),
                 font=('', 11)).pack()

        input_f = ttk.LabelFrame(main, text=_("新的位置信息"), padding=8)
        input_f.pack(fill=tk.X, pady=(0, 4))

        for label, var_name in [(_("纬度:"), "lat"), (_("经度:"), "lon"), (_("高度(米):"), "alt")]:
            f = ttk.Frame(input_f)
            f.pack(expand=True, pady=(0, 4))
            ttk.Label(f, text=label, font=('', 11)).pack(side=tk.LEFT, padx=(0, 8))
            entry = ttk.Entry(f, width=18, font=('', 11))
            entry.pack(side=tk.LEFT)
            setattr(self, f"{var_name}_entry", entry)

        paste_f = ttk.Frame(main)
        paste_f.pack(pady=(0, 1))
        ttk.Button(paste_f, text=_("地图选择"),
                   command=lambda: self._open_map_selector()).pack(side=tk.LEFT, padx=4)
        ttk.Button(paste_f, text=_("粘贴位置信息"),
                   command=self._paste_location).pack(side=tk.LEFT, padx=4)

        btn_f = ttk.Frame(main)
        btn_f.pack(pady=(0, 0))
        self.status_lbl = tk.Label(btn_f, text="", font=('', 11, 'bold'))
        self.status_lbl.pack(pady=(0, 1))
        bc = ttk.Frame(btn_f)
        bc.pack()
        self.apply_btn = ttk.Button(bc, text=_("应用"), command=self._apply, width=12)
        self.apply_btn.pack(side=tk.LEFT, padx=6)
        ttk.Button(bc, text=_("取消"), command=self.window.destroy, width=12).pack(side=tk.LEFT, padx=6)

        ttk.Label(self.window,
                  text=_("地图选择提示:\nhttps://maps.apple.com 地图上，左键点按选定的地址，显示已标记位置时，复制浏览器地址栏的内容，程序会自动分析GPS数据。"),
                  foreground="gray", font=('', 8), wraplength=360).pack(pady=(0, 2))

        self.window.bind('<Return>', lambda e: self._apply())
        self.window.bind('<Escape>', lambda e: self.window.destroy())
        self.window.bind('<Control-v>', lambda e: self._paste_location())

    def _update_results_progress(self, value, text=""):
        try:
            rw = self.app.geo_tab.result_window
            if rw and hasattr(rw, 'progress_bar'):
                rw.progress_bar['value'] = value
                rw.progress_label.config(text=text)
                rw.window.update_idletasks()
        except Exception:
            traceback.print_exc()

    def _parse_coordinates(self, content):
        return _parse_coordinates(content)

    def _open_map_selector(self):
        _open_map_selector_async(self.app.root)

    def _paste_location(self):
        try:
            content = self.window.clipboard_get()
            if content:
                result = self._parse_coordinates(content)
                if result:
                    lat_str, lon_str, alt_str = result
                    self.lat_entry.delete(0, tk.END)
                    self.lat_entry.insert(0, lat_str)
                    self.lon_entry.delete(0, tk.END)
                    self.lon_entry.insert(0, lon_str)
                    self.alt_entry.delete(0, tk.END)
                    if alt_str:
                        self.alt_entry.insert(0, alt_str)
                    return
        except Exception:
            traceback.print_exc()

        # 系统剪贴板为空或无法解析时回退到内部位置信息剪贴板
        clip = self.app.location_clipboard
        if clip['latitude'] is not None and clip['longitude'] is not None:
            self.lat_entry.delete(0, tk.END)
            self.lat_entry.insert(0, str(clip['latitude']))
            self.lon_entry.delete(0, tk.END)
            self.lon_entry.insert(0, str(clip['longitude']))
            self.alt_entry.delete(0, tk.END)
            if clip['altitude'] is not None:
                self.alt_entry.insert(0, str(clip['altitude']))
            return

        try:
            messagebox.showwarning(_("粘贴失败"), _("系统剪贴板和位置信息剪贴板均为空"), parent=self.window)
        except Exception:
            traceback.print_exc()

    def _apply(self):
        try:
            lat_str = self.lat_entry.get().strip()
            lon_str = self.lon_entry.get().strip()
            alt_str = self.alt_entry.get().strip()

            lat = float(lat_str) if lat_str else None
            lon = float(lon_str) if lon_str else None
            alt = float(alt_str) if alt_str else None
        except ValueError:
            messagebox.showerror(_("格式错误"), _("请输入有效的数值"), parent=self.window)
            return

        if (lat is not None and lon is None) or (lat is None and lon is not None):
            messagebox.showwarning(_("输入错误"), _("纬度和经度必须同时提供或同时留空"), parent=self.window)
            return

        if lat is not None and (lat < -90 or lat > 90):
            messagebox.showerror(_("输入错误"), _("纬度必须在 -90 到 90 之间"), parent=self.window)
            return
        if lon is not None and (lon < -180 or lon > 180):
            messagebox.showerror(_("输入错误"), _("经度必须在 -180 到 180 之间"), parent=self.window)
            return

        if lat is None and lon is None:
            if not messagebox.askyesno(
                    _("确认清空"),
                    _("纬度和经度均为空，将清除这 ") + str(len(self.selected_files))
                    + _(" 个文件的GPS信息，是否继续？"),
                    parent=self.window):
                return

        self.window.destroy()

        import threading
        from concurrent.futures import ThreadPoolExecutor, as_completed

        def process_one(fi):
            try:
                move_info = None
                if lat is not None and lon is not None:
                    loc = {'latitude': lat, 'longitude': lon, 'altitude': alt}
                    update_file_gps(fi.path, loc)
                    old_has_gps = fi.latitude is not None
                    fi.latitude = lat
                    fi.longitude = lon
                    fi.altitude = alt
                    if not old_has_gps:
                        move_info = ('to_a', fi)
                else:
                    remove_gps_info(fi.path)
                    old_has_gps = fi.latitude is not None
                    fi.latitude = None
                    fi.longitude = None
                    fi.altitude = None
                    if old_has_gps:
                        move_info = ('to_b', fi)
                return True, move_info
            except Exception as e:
                return False, str(e)

        def process():
            total = len(self.selected_files)
            success = 0
            failed = 0
            moves = []
            _lock = threading.Lock()
            self.app.root.after(0, lambda: self._update_results_progress(0, _("处理中...")))
            with ThreadPoolExecutor(max_workers=min(8, (os.cpu_count() or 4) * 2)) as pool:
                futs = {pool.submit(process_one, fi): fi for fi in self.selected_files}
                done = 0
                for fut in as_completed(futs):
                    ok, move_info = fut.result()
                    if ok:
                        with _lock:
                            success += 1
                        if move_info:
                            moves.append(move_info)
                    else:
                        with _lock:
                            failed += 1
                    with _lock:
                        done += 1
                    self.app.root.after(0, lambda d=done, t=total: (
                        self._update_results_progress(d / t * 100,
                                                      _("进度: ") + str(d) + "/" + str(total))
                    ))
            self.app.root.after(0, lambda s=success, f=failed, mv=moves:
                                self._on_loc_batch_done(s, f, mv))

        t = threading.Thread(target=process, daemon=True)
        t.start()

    def _on_loc_batch_done(self, success, failed, moves=None):
        self._update_results_progress(100, _("完成: ") + str(success) + _("成功/") + str(failed) + _("失败"))
        if moves:
            with self.app.lock:
                for action, fi in moves:
                    try:
                        if action == 'to_a' and fi in self.app.b:
                            self.app.b.remove(fi)
                            self.app.a.append(fi)
                        elif action == 'to_b' and fi in self.app.a:
                            self.app.a.remove(fi)
                            self.app.b.append(fi)
                    except Exception:
                        traceback.print_exc()
        try:
            self.app.geo_tab.show_results()
        except Exception:
            traceback.print_exc()
        try:
            rw = self.app.geo_tab.result_window
            if rw:
                rw.progress_label.config(text=_("完成: ") + str(success) + _("成功/") + str(failed) + _("失败"))
        except Exception:
            traceback.print_exc()


def _gpx_get(point, key, default=None):
    if isinstance(point, dict):
        return point.get(key, default)
    return getattr(point, key, default)


def _gpx_datetime(point):
    dt = _gpx_get(point, 'datetime')
    if dt is None:
        dt = _gpx_get(point, 'timestamp')
    return dt


class GpxPointDetails:
    """GPX 轨迹点详情对话框"""

    def __init__(self, app, gpx_point, geo_tab=None):
        self.app = app
        self.gpx_point = gpx_point

        ww, wh = 380, 320

        try:
            x = app.root.winfo_rootx() + app.root.winfo_width() // 2 - ww // 2
            y = app.root.winfo_rooty() + app.root.winfo_height() // 2 - wh // 2
        except Exception:
            x, y = 100, 100

        self.window = tk.Toplevel(app.root)
        self.window.transient(app.root)

        self.window.title(_("GPX轨迹点详情"))
        self.window.geometry(f"{ww}x{wh}+{max(0,x)}+{max(0,y)}")
        self.window.resizable(False, False)

        ttk.Label(self.window, text=_("GPX轨迹点详细信息"),
                 font=('', 12, 'bold')).pack(pady=12)

        src_file = _gpx_get(gpx_point, 'source_file') or _('未知')
        dt_val = _gpx_datetime(gpx_point)
        lat_val = _gpx_get(gpx_point, 'latitude')
        lon_val = _gpx_get(gpx_point, 'longitude')
        alt_val = _gpx_get(gpx_point, 'altitude')
        source_val = _gpx_get(gpx_point, 'source', 'GPX') or 'GPX'
        data = [
            (_("来源文件"), src_file),
            (_("记录时间"), dt_val.strftime('%Y-%m-%d %H:%M:%S') if dt_val else _('未知')),
            (_("纬度"), f"{lat_val:.8f}°" if lat_val is not None else _('未知')),
            (_("经度"), f"{lon_val:.8f}°" if lon_val is not None else _('未知')),
            (_("高度"), f"{alt_val:.2f}" + _(" 米") if alt_val is not None else _('未知')),
            (_("数据来源"), source_val),
        ]

        frame = ttk.Frame(self.window, padding="15")
        frame.pack(fill=tk.BOTH, expand=True)
        for i, (label, value) in enumerate(data):
            ttk.Label(frame, text=label + ":", font=('', 10, 'bold')).grid(
                row=i, column=0, sticky=tk.W, pady=6, padx=(0, 10))
            ttk.Label(frame, text=str(value), font=('', 10)).grid(
                row=i, column=1, sticky=tk.W, pady=6)

        btn_frame = ttk.Frame(self.window)
        btn_frame.pack(pady=15)

        def copy_coords():
            lat, lon = _gpx_get(gpx_point, 'latitude'), _gpx_get(gpx_point, 'longitude')
            if lat is not None and lon is not None:
                # 与 _parse_coordinates 约定一致：纬度在前，经度在后
                coord_text = f"{lat}, {lon}"
                alt = _gpx_get(gpx_point, 'altitude')
                if alt is not None:
                    coord_text += f", {alt}"
                try:
                    self.window.clipboard_clear()
                    self.window.clipboard_append(coord_text)
                except Exception:
                    try:
                        self.app.root.clipboard_clear()
                        self.app.root.clipboard_append(coord_text)
                    except Exception:
                        traceback.print_exc()
                try:
                    messagebox.showinfo(_("已复制"), _("坐标已复制到剪贴板:\n") + coord_text,
                                       parent=self.window)
                except Exception:
                    traceback.print_exc()

        geo_tab_ref = geo_tab or getattr(self.app, 'geo_tab', None)

        def show_in_map():
            if geo_tab_ref and hasattr(geo_tab_ref, 'show_location_in_map'):
                obj = type('obj', (object,), {
                    'latitude': _gpx_get(gpx_point, 'latitude'),
                    'longitude': _gpx_get(gpx_point, 'longitude'),
                    'altitude': _gpx_get(gpx_point, 'altitude'),
                })()
                geo_tab_ref.show_location_in_map(obj)

        ttk.Button(btn_frame, text=_("复制坐标"), command=copy_coords).pack(side=tk.LEFT, padx=5)
        if geo_tab_ref:
            ttk.Button(btn_frame, text=_("在地图中显示"), command=show_in_map).pack(side=tk.LEFT, padx=5)
        ttk.Button(btn_frame, text=_("关闭"),
                   command=self.window.destroy).pack(side=tk.LEFT, padx=5)


class CompletionDialog:
    """处理完成摘要对话框"""

    def __init__(self, parent, success, skipped, failed):
        self.parent = parent
        try:
            x = parent.winfo_rootx() + parent.winfo_width() // 2 - 140
            y = parent.winfo_rooty() + parent.winfo_height() // 2 - 60
        except Exception:
            x, y = 100, 100

        self.window = tk.Toplevel(parent)
        self.window.title(_("处理完成"))
        self.window.resizable(False, False)
        self.window.transient(parent)
        self.window.grab_set()

        main = ttk.Frame(self.window, padding=20)
        main.pack(fill=tk.BOTH, expand=True)

        ttk.Label(main, text=_("处理完成"), font=('', 12, 'bold')).pack(pady=(0, 12))

        grid = ttk.Frame(main)
        grid.pack()

        def add_row(label, value, color):
            row = ttk.Frame(grid)
            row.pack(fill=tk.X, pady=2)
            ttk.Label(row, text=label, font=('', 10), width=8, anchor=tk.E).pack(side=tk.LEFT, padx=(0, 10))
            ttk.Label(row, text=str(value), font=('', 10, 'bold'),
                      foreground=color).pack(side=tk.LEFT)

        add_row(_("成功:"), success, '#2E7D32')
        add_row(_("跳过:"), skipped, '#666666')
        add_row(_("失败:"), failed, '#C62828')

        btn_frame = ttk.Frame(main)
        btn_frame.pack(pady=(12, 0))
        ttk.Button(btn_frame, text=_("确定"), width=10,
                   command=self.window.destroy).pack()

        self.window.update_idletasks()
        w = max(260, self.window.winfo_reqwidth())
        h = self.window.winfo_reqheight()
        self.window.geometry(f"{w}x{h}+{max(0,x)}+{max(0,y)}")
