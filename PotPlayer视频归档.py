# -*- coding: utf-8 -*-
"""
PotPlayer 视频归档悬浮按钮
- 桌面上可拖动、可缩放、可置顶的小窗体按钮
- 一键把 PotPlayer 正在播放的视频移动到自定义目录
- 播放列表上一个 / 下一个视频按钮（PotPlayer 默认 PageUp / PageDown）
"""

import ctypes
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

try:
    import psutil
except ImportError:
    try:
        ctypes.windll.user32.MessageBoxW(
            0, "缺少 psutil 模块，请先运行：python -m pip install psutil", "依赖缺失", 0x10
        )
    except Exception:
        pass
    sys.exit(1)

import tkinter as tk
from tkinter import filedialog, messagebox

if getattr(sys, "frozen", False):
    # 打包成 EXE 后，配置与日志放在 EXE 所在目录，而不是临时解压目录
    APP_DIR = Path(sys.executable).resolve().parent
else:
    APP_DIR = Path(__file__).resolve().parent
CONFIG_FILE = APP_DIR / "config.json"
LOG_FILE = APP_DIR / "move_log.txt"
HISTORY_FILE = APP_DIR / "move_history.json"

VIDEO_EXTENSIONS = (
    ".mp4", ".mkv", ".avi", ".mov", ".wmv", ".flv", ".webm", ".m4v",
    ".mpg", ".mpeg", ".3gp", ".ts", ".m2ts", ".mts", ".vob", ".rmvb",
    ".rm", ".asf", ".divx", ".f4v", ".ogv", ".mk3d", ".mxf", ".wtv",
)

DEFAULT_CONFIG = {
    "target_dir": str(APP_DIR / "已归档视频"),
    "window_x": 120,
    "window_y": 120,
    "window_w": 264,
    "window_h": 215,
    "topmost": True,
    # 默认关闭：按目录打开视频会用 /current 重建播放列表，会清空原有列表
    "folder_fallback": False,
}

MIN_W, MIN_H = 250, 210
FONT = "Microsoft YaHei UI"

# 精确匹配 PotPlayer 主程序，避免把本工具的窗口/进程误认为播放器
POTPLAYER_EXES = {"potplayermini64.exe", "potplayermini.exe", "potplayer.exe"}
SELF_WINDOW_TITLE = "PotPlayer 视频归档"


def is_potplayer_process(name):
    return (name or "").lower() in POTPLAYER_EXES


# ---------------------------------------------------------------- 配置 / 日志

def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update(data)
        except Exception:
            pass
    return cfg


def save_config(cfg):
    try:
        CONFIG_FILE.write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception as exc:
        append_log("CONFIG_ERROR\t" + str(exc))


def append_log(text):
    try:
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(datetime.now().strftime("%Y-%m-%d %H:%M:%S") + "\t" + text + "\n")
    except Exception:
        pass


# ------------------------------------------------------- 识别 PotPlayer 视频

def _enum_windows():
    """返回 [(hwnd, pid, title), ...]"""
    windows = []
    user32 = ctypes.windll.user32
    proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def callback(hwnd, _lparam):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        length = user32.GetWindowTextLengthW(hwnd)
        if length:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            if buf.value:
                windows.append((hwnd, pid.value, buf.value))
        return True

    cb = proc_type(callback)
    user32.EnumWindows(cb, 0)
    return windows


def _enum_window_titles():
    """返回 {pid: [窗口标题, ...]}"""
    result = {}
    for _hwnd, pid, title in _enum_windows():
        result.setdefault(pid, []).append(title)
    return result


def _short_title(title):
    return re.sub(r"\s+-\s+PotPlayer.*$", "", title, flags=re.I) or title


def find_potplayer_window():
    """找到 PotPlayer 主播放窗口，返回 (hwnd, 标题)。"""
    try:
        pids = {
            p.info["pid"] for p in psutil.process_iter(["pid", "name"])
            if is_potplayer_process(p.info["name"])
        }
    except Exception:
        pids = set()
    candidates = [
        (hwnd, title) for hwnd, pid, title in _enum_windows()
        if pid in pids and title and title != SELF_WINDOW_TITLE
    ]
    # 只认真正的播放器主窗口（标题形如 “xxx.mp4 - PotPlayer”），
    # 排除 ActiveMovie Window / 播放列表 / 控制面板 等子窗口
    for hwnd, title in candidates:
        if re.search(r"-\s*PotPlayer(?:\s|$)", title, re.I):
            return hwnd, title
    return None, None


def natural_key(text):
    """按 Windows 资源管理器风格排序，数字按数值比较"""
    return [int(part) if part.isdigit() else part.lower()
            for part in re.split(r"(\d+)", text)]


def folder_step(direction):
    """兜底方案：按当前视频所在目录的文件名顺序切换。"""
    current, error = get_playing_video()
    if error:
        return False, error

    folder = os.path.dirname(current)
    try:
        names = [
            name for name in os.listdir(folder)
            if name.lower().endswith(VIDEO_EXTENSIONS)
        ]
    except OSError as exc:
        return False, "读取视频目录失败：" + str(exc)
    names.sort(key=natural_key)

    current_name = os.path.basename(current)
    try:
        index = names.index(current_name)
    except ValueError:
        lowered = [n.lower() for n in names]
        if current_name.lower() not in lowered:
            return False, "无法在目录中找到当前视频"
        index = lowered.index(current_name.lower())

    target_index = index - 1 if direction == "prev" else index + 1
    if not 0 <= target_index < len(names):
        return False, "已经是第一个视频" if direction == "prev" else "已经是最后一个视频"

    target = os.path.join(folder, names[target_index])
    exe = None
    for proc in psutil.process_iter(["pid", "name", "exe"]):
        if (proc.info["name"] or "").lower() in (
            "potplayermini64.exe", "potplayermini.exe", "potplayer.exe"
        ) and proc.info["exe"]:
            exe = proc.info["exe"]
            break
    if not exe:
        return False, "未找到 PotPlayer 主程序"

    # /current 表示在已运行的 PotPlayer 窗口中播放
    subprocess.Popen([exe, "/current", target], creationflags=0x08000000)
    deadline = time.time() + 3.0
    while time.time() < deadline:
        time.sleep(0.2)
        _hwnd, title = find_potplayer_window()
        if title and os.path.basename(target).lower() in title.lower():
            return True, "已切换到：" + os.path.basename(target)
    return True, "已发送打开命令：" + os.path.basename(target)


def _wait_title_change(before, timeout=3.0):
    """等待 PotPlayer 标题变化，给视频加载留足时间。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(0.15)
        _hwnd, title = find_potplayer_window()
        if title and title != before:
            return title
    return None


def playlist_step(direction):
    """切换播放列表上一个/下一个；绝不主动重建播放列表。"""
    hwnd, before = find_potplayer_window()
    if not hwnd:
        return False, "未找到 PotPlayer 播放窗口"

    user32 = ctypes.windll.user32
    vk = 0x21 if direction == "prev" else 0x22  # VK_PRIOR / VK_NEXT
    scan = user32.MapVirtualKeyW(vk, 0)
    down_param = 1 | (scan << 16)
    up_param = down_param | (1 << 30) | (1 << 31)
    label = "上一个" if direction == "prev" else "下一个"

    # 方式一：直接给 PotPlayer 窗口发按键消息，不抢焦点
    user32.PostMessageW(hwnd, 0x0100, vk, down_param)  # WM_KEYDOWN
    user32.PostMessageW(hwnd, 0x0101, vk, up_param)    # WM_KEYUP
    after = _wait_title_change(before, 3.0)
    if after:
        append_log("PLAYLIST_STEP\t" + direction + "\t" + before + "\t" + after)
        return True, "已切换到：" + _short_title(after)

    # 方式二：激活 PotPlayer 后模拟真实按键
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.2)
    user32.keybd_event(vk, scan, 0, 0)
    user32.keybd_event(vk, scan, 2, 0)  # KEYEVENTF_KEYUP
    after = _wait_title_change(before, 3.0)
    if after:
        append_log("PLAYLIST_STEP\t" + direction + "\t" + before + "\t" + after)
        return True, "已切换到：" + _short_title(after)

    # 兜底方案会清空播放列表，默认关闭，只有手动开启配置才使用
    if load_config().get("folder_fallback", False):
        append_log("PLAYLIST_FOLDER_FALLBACK\t" + direction + "\t" + before)
        return folder_step(direction)

    append_log("PLAYLIST_STEP_FAIL\t" + direction + "\t" + before)
    return False, "播放列表中没有" + label + "视频（播放列表未被改动）"


def get_playing_video():
    """返回 (视频绝对路径, 错误信息)；成功时错误信息为 None。"""
    titles_by_pid = _enum_window_titles()
    candidates = []
    seen = set()

    for proc in psutil.process_iter(["pid", "name"]):
        if not is_potplayer_process(proc.info["name"]):
            continue
        try:
            opened = proc.open_files()
        except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
            continue
        for item in opened:
            path = item.path
            if not path.lower().endswith(VIDEO_EXTENSIONS):
                continue
            try:
                if not os.path.isfile(path):
                    continue
            except OSError:
                continue
            key = os.path.normcase(path)
            if key in seen:
                continue
            seen.add(key)
            candidates.append((proc.info["pid"], path))

    if not candidates:
        return None, "未检测到 PotPlayer 正在播放的本地视频"

    # 优先用 PotPlayer 主窗口标题（如 “xxx.mp4 - PotPlayer”）匹配当前文件
    titles = []
    for pid, _ in candidates:
        titles.extend(t.lower() for t in titles_by_pid.get(pid, []))
    matched = [
        path for _, path in candidates
        if any(os.path.basename(path).lower() in title for title in titles)
    ]
    if matched:
        return matched[0], None

    # 标题匹配不到时，退而求其次：取最近修改的那个视频
    def mtime(item):
        try:
            return os.path.getmtime(item[1])
        except OSError:
            return 0

    return max(candidates, key=mtime)[1], None


def unique_destination(target_dir, filename):
    dest = Path(target_dir) / filename
    if not dest.exists():
        return dest
    stem, ext = os.path.splitext(filename)
    index = 1
    while True:
        candidate = Path(target_dir) / f"{stem} ({index}){ext}"
        if not candidate.exists():
            return candidate
        index += 1


def perform_move():
    cfg = load_config()
    target = cfg.get("target_dir", "")
    if not target or not os.path.isdir(target):
        return False, "目标目录无效，请先点“设置目录”选择目录"

    source, error = get_playing_video()
    if error:
        return False, error

    source_dir = os.path.normcase(os.path.abspath(os.path.dirname(source)))
    if source_dir == os.path.normcase(os.path.abspath(target)):
        return False, "这个视频已经在目标目录中了"

    destination = unique_destination(target, os.path.basename(source))
    try:
        shutil.move(source, str(destination))
    except PermissionError:
        return False, "文件被占用，移动失败。请暂停播放后重试一次。"
    except Exception as exc:
        append_log("MOVE_ERROR\t" + source + "\t" + repr(exc))
        return False, "移动失败：" + str(exc)

    append_log("OK\t" + source + "\t" + str(destination))

    history = load_history()
    history.append({
        "source": source,
        "destination": str(destination),
        "time": datetime.now().isoformat(timespec="seconds"),
    })
    save_history(history[-100:])

    return True, "已移动：" + os.path.basename(str(destination))


# ------------------------------------------------------------------ 撤销移动

def load_history():
    if not HISTORY_FILE.exists():
        return []
    try:
        data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_history(history):
    try:
        HISTORY_FILE.write_text(
            json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception as exc:
        append_log("HISTORY_ERROR\t" + str(exc))


def undo_last_move():
    """把最近一次（或仍可找到文件的最近一次）移动撤销回原位置。"""
    history = load_history()
    if not history:
        return False, "没有可撤销的移动记录"

    index = -1
    for i in range(len(history) - 1, -1, -1):
        record = history[i]
        if record.get("destination") and os.path.isfile(record["destination"]):
            index = i
            break
    if index < 0:
        return False, "撤销记录里的文件都已不存在"

    # 丢弃更新但已无法撤销的记录
    history = history[:index + 1]
    record = history.pop()
    source = record.get("source", "")
    destination = record["destination"]

    if not source or not os.path.isabs(source):
        save_history(history)
        return False, "撤销记录中的原始路径无效"

    source_dir = os.path.dirname(source)
    try:
        os.makedirs(source_dir, exist_ok=True)
    except Exception as exc:
        history.append(record)
        save_history(history)
        return False, "无法恢复原目录：" + str(exc)

    restore_to = unique_destination(source_dir, os.path.basename(source))
    try:
        shutil.move(destination, str(restore_to))
    except Exception as exc:
        history.append(record)
        save_history(history)
        append_log("UNDO_ERROR\t" + destination + "\t" + repr(exc))
        return False, "撤销失败：" + str(exc)

    save_history(history)
    append_log("UNDO\t" + destination + "\t" + str(restore_to))
    message = "已撤销：" + os.path.basename(str(restore_to))
    if str(restore_to) != source:
        message += "（原位置已有同名文件）"
    return True, message


# --------------------------------------------------------------------- 界面

class ArchiverApp:
    def __init__(self):
        self.cfg = load_config()
        self.root = tk.Tk()
        self.root.title("PotPlayer 视频归档")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", bool(self.cfg.get("topmost", True)))
        self.root.configure(bg="#cbd5e1")
        self.busy = False

        x = int(self.cfg.get("window_x", 120))
        y = int(self.cfg.get("window_y", 120))
        w = max(MIN_W, int(self.cfg.get("window_w", 264)))
        h = max(MIN_H, int(self.cfg.get("window_h", 180)))
        self.root.geometry(f"{w}x{h}+{x}+{y}")

        self._build_ui()

    def _build_ui(self):
        self.main = tk.Frame(self.root, bg="#ffffff",
                             highlightbackground="#cbd5e1", highlightthickness=1)
        self.main.pack(fill="both", expand=True)

        # 顶部拖动条
        self.topbar = tk.Frame(self.main, bg="#eef3f9", height=28)
        self.topbar.pack(fill="x")
        self.topbar.pack_propagate(False)
        self.title_label = tk.Label(
            self.topbar, text="PotPlayer 视频归档", bg="#eef3f9",
            fg="#334155", font=(FONT, 9), anchor="w"
        )
        self.title_label.pack(side="left", padx=9)
        self.close_btn = tk.Label(
            self.topbar, text="×", bg="#eef3f9", fg="#64748b",
            font=(FONT, 13), cursor="hand2", width=2
        )
        self.close_btn.pack(side="right", padx=5)
        self.close_btn.bind("<Button-1>", lambda e: self.close())

        # 状态文字
        self.status = tk.Label(
            self.main, text=self._default_status(), bg="#ffffff", fg="#64748b",
            font=(FONT, 9), wraplength=240, justify="left", anchor="w", height=2
        )
        self.status.pack(fill="x", padx=11, pady=(8, 4))

        # 主按钮
        self.move_btn = tk.Button(
            self.main, text="移动当前视频", command=self.do_move,
            bg="#2563eb", fg="#ffffff", activebackground="#1d4ed8",
            activeforeground="#ffffff", relief="flat", bd=0,
            font=(FONT, 11, "bold"), cursor="hand2", height=2
        )
        self.move_btn.pack(fill="x", padx=11, pady=(0, 6))

        # 撤销按钮
        self.undo_btn = tk.Button(
            self.main, text="↶ 撤销上次移动", command=self.do_undo,
            bg="#f8fafc", fg="#475569", activebackground="#e2e8f0",
            relief="flat", bd=0, font=(FONT, 9), cursor="hand2"
        )
        self.undo_btn.pack(fill="x", padx=11, pady=(0, 5))

        # 播放列表切换按钮
        nav = tk.Frame(self.main, bg="#ffffff")
        nav.pack(fill="x", padx=11, pady=(0, 5))
        self.prev_btn = tk.Button(
            nav, text="◀ 上一个", command=lambda: self.step_playlist("prev"),
            bg="#eff6ff", fg="#1d4ed8", activebackground="#dbeafe",
            relief="flat", bd=0, font=(FONT, 9, "bold"), cursor="hand2"
        )
        self.prev_btn.pack(side="left", fill="x", expand=True, padx=(0, 3))
        self.next_btn = tk.Button(
            nav, text="下一个 ▶", command=lambda: self.step_playlist("next"),
            bg="#eff6ff", fg="#1d4ed8", activebackground="#dbeafe",
            relief="flat", bd=0, font=(FONT, 9, "bold"), cursor="hand2"
        )
        self.next_btn.pack(side="right", fill="x", expand=True, padx=(3, 0))

        # 底部小按钮
        bottom = tk.Frame(self.main, bg="#ffffff")
        bottom.pack(fill="x", padx=11, pady=(0, 12))
        tk.Button(
            bottom, text="设置目录", command=self.open_settings,
            bg="#ffffff", fg="#2563eb", activebackground="#eff6ff",
            relief="flat", bd=0, font=(FONT, 9), cursor="hand2"
        ).pack(side="left")
        tk.Button(
            bottom, text="打开目录", command=self.open_target,
            bg="#ffffff", fg="#2563eb", activebackground="#eff6ff",
            relief="flat", bd=0, font=(FONT, 9), cursor="hand2"
        ).pack(side="left", padx=14)
        tk.Button(
            bottom, text="查看日志", command=self.open_log,
            bg="#ffffff", fg="#2563eb", activebackground="#eff6ff",
            relief="flat", bd=0, font=(FONT, 9), cursor="hand2"
        ).pack(side="left")

        # 缩放区域（place 覆盖在 pack 布局之上，不影响按钮排布）
        self.edge_right = tk.Frame(self.main, bg="#cbd5e1", cursor="sb_h_double_arrow")
        self.edge_right.place(relx=1.0, y=0, width=4, relheight=1.0)
        self.edge_bottom = tk.Frame(self.main, bg="#cbd5e1", cursor="sb_v_double_arrow")
        self.edge_bottom.place(x=0, rely=1.0, relwidth=1.0, height=4)
        self.grip = tk.Label(
            self.main, text="◢", bg="#cbd5e1", fg="#94a3b8",
            font=(FONT, 9), cursor="sizing"
        )
        self.grip.place(relx=1.0, rely=1.0, width=16, height=16, anchor="se")

        # 右键菜单
        self.menu = tk.Menu(self.root, tearoff=0, font=(FONT, 9))
        self.menu.add_command(label="立即归档", command=self.do_move)
        self.menu.add_command(label="撤销上次移动", command=self.do_undo)
        self.menu.add_command(label="上一个视频 (PageUp)",
                              command=lambda: self.step_playlist("prev"))
        self.menu.add_command(label="下一个视频 (PageDown)",
                              command=lambda: self.step_playlist("next"))
        self.menu.add_separator()
        self.menu.add_command(label="设置目标目录…", command=self.open_settings)
        self.menu.add_command(label="打开目标目录", command=self.open_target)
        self.menu.add_separator()
        self.topmost_var = tk.BooleanVar(value=bool(self.cfg.get("topmost", True)))
        self.menu.add_checkbutton(label="窗口始终置顶", variable=self.topmost_var,
                                  command=self.toggle_topmost)
        self.menu.add_separator()
        self.menu.add_command(label="退出", command=self.close)
        self.root.bind("<Button-3>", lambda e: self.menu.tk_popup(e.x_root, e.y_root))

        # 拖拽（事件不会自动冒泡，逐个绑定）
        for widget in (self.main, self.topbar, self.title_label, self.status):
            widget.bind("<ButtonPress-1>", self.start_drag)
            widget.bind("<B1-Motion>", self.do_drag)
            widget.bind("<ButtonRelease-1>", self.end_drag)

        # 缩放
        self.edge_right.bind("<ButtonPress-1>", lambda e: self.start_resize(e, "x"))
        self.edge_bottom.bind("<ButtonPress-1>", lambda e: self.start_resize(e, "y"))
        self.grip.bind("<ButtonPress-1>", lambda e: self.start_resize(e, "xy"))
        for widget in (self.edge_right, self.edge_bottom, self.grip):
            widget.bind("<B1-Motion>", self.do_resize)
            widget.bind("<ButtonRelease-1>", self.end_resize)

        self.root.bind("<Configure>", self.on_configure)

    def _default_status(self):
        target = self.cfg.get("target_dir", "")
        if target and os.path.isdir(target):
            return "目标目录：" + target
        return "请先点“设置目录”选择保存位置"

    def set_status(self, text):
        self.status.config(text=text)

    def on_configure(self, event):
        if event.widget is self.root:
            self.status.config(wraplength=max(180, self.root.winfo_width() - 24))

    # -------------------------------------------------------- 拖拽 / 缩放 / 开关

    def _geometry(self):
        match = re.match(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", self.root.geometry())
        return tuple(map(int, match.groups())) if match else None

    def save_geometry(self):
        geometry = self._geometry()
        if not geometry:
            return
        w, h, x, y = geometry
        cfg = load_config()
        cfg.update(window_w=w, window_h=h, window_x=x, window_y=y)
        save_config(cfg)
        self.cfg = cfg

    def start_drag(self, event):
        self.drag_x, self.drag_y = event.x_root, event.y_root
        self.drag_geometry = self.root.geometry()

    def do_drag(self, event):
        match = re.match(r"\d+x\d+\+(-?\d+)\+(-?\d+)", self.drag_geometry)
        if not match:
            return
        dx = event.x_root - self.drag_x
        dy = event.y_root - self.drag_y
        x, y = int(match.group(1)) + dx, int(match.group(2)) + dy
        self.root.geometry(f"+{x}+{y}")

    def end_drag(self, _event):
        self.save_geometry()

    def start_resize(self, event, mode):
        geometry = self._geometry()
        if not geometry:
            return
        self.resize_w, self.resize_h, self.resize_rx, self.resize_ry = geometry
        self.resize_x, self.resize_y = event.x_root, event.y_root
        self.resize_mode = mode

    def do_resize(self, event):
        if not hasattr(self, "resize_mode"):
            return
        dw = event.x_root - self.resize_x if self.resize_mode in ("x", "xy") else 0
        dh = event.y_root - self.resize_y if self.resize_mode in ("y", "xy") else 0
        w = max(MIN_W, self.resize_w + dw)
        h = max(MIN_H, self.resize_h + dh)
        self.root.geometry(f"{w}x{h}+{self.resize_rx}+{self.resize_ry}")
        self.status.config(wraplength=max(180, w - 24))

    def end_resize(self, _event):
        self.save_geometry()

    def toggle_topmost(self):
        cfg = load_config()
        cfg["topmost"] = self.topmost_var.get()
        self.root.attributes("-topmost", cfg["topmost"])
        save_config(cfg)
        self.cfg = cfg

    # ------------------------------------------------------------ 业务动作

    def do_move(self):
        if self.busy:
            return
        self.busy = True
        self.move_btn.config(state="disabled", text="正在处理…")
        self.set_status("正在识别 PotPlayer 当前视频…")
        threading.Thread(target=self._worker, daemon=True).start()

    def _worker(self):
        try:
            ok, message = perform_move()
        except Exception as exc:
            ok, message = False, "发生异常：" + str(exc)
            append_log("EXCEPTION\t" + traceback.format_exc().replace("\n", " | "))
        self.root.after(0, self._finished, ok, message)

    def _finished(self, ok, message):
        self.busy = False
        self.move_btn.config(state="normal", text="移动当前视频")
        self.set_status(message)
        if not ok:
            self.root.bell()

    def do_undo(self):
        if self.busy:
            return
        self.busy = True
        self.undo_btn.config(state="disabled", text="正在撤销…")
        self.set_status("正在撤销上一次移动…")
        threading.Thread(target=self._undo_worker, daemon=True).start()

    def _undo_worker(self):
        try:
            ok, message = undo_last_move()
        except Exception as exc:
            ok, message = False, "发生异常：" + str(exc)
            append_log("EXCEPTION\t" + traceback.format_exc().replace("\n", " | "))
        self.root.after(0, self._undo_finished, ok, message)

    def _undo_finished(self, ok, message):
        self.busy = False
        self.undo_btn.config(state="normal", text="↶ 撤销上次移动")
        self.set_status(message)
        if not ok:
            self.root.bell()

    def step_playlist(self, direction):
        if self.busy:
            return
        self.busy = True
        self.prev_btn.config(state="disabled")
        self.next_btn.config(state="disabled")
        self.set_status("正在切换播放列表…")
        threading.Thread(target=self._step_worker, args=(direction,), daemon=True).start()

    def _step_worker(self, direction):
        try:
            ok, message = playlist_step(direction)
        except Exception as exc:
            ok, message = False, "发生异常：" + str(exc)
            append_log("EXCEPTION\t" + traceback.format_exc().replace("\n", " | "))
        self.root.after(0, self._step_finished, ok, message)

    def _step_finished(self, ok, message):
        self.busy = False
        self.prev_btn.config(state="normal")
        self.next_btn.config(state="normal")
        self.set_status(message)
        if not ok:
            self.root.bell()

    def open_settings(self):
        cfg = load_config()
        dialog = tk.Toplevel(self.root)
        dialog.title("设置目标目录")
        dialog.resizable(False, False)
        dialog.attributes("-topmost", True)
        dialog.transient(self.root)
        dialog.configure(bg="#ffffff")

        tk.Label(dialog, text="视频移动后保存到此目录：", bg="#ffffff",
                 fg="#334155", font=(FONT, 9)).pack(anchor="w", padx=12, pady=(12, 5))
        var = tk.StringVar(value=cfg.get("target_dir", ""))
        entry = tk.Entry(dialog, textvariable=var, width=44, font=(FONT, 9),
                         relief="solid", bd=1)
        entry.pack(padx=12)

        def browse():
            initial = var.get() if os.path.isdir(var.get()) else str(APP_DIR)
            chosen = filedialog.askdirectory(initialdir=initial, title="选择视频归档目录")
            if chosen:
                var.set(os.path.normpath(chosen))

        def apply():
            raw = var.get().strip()
            target = os.path.normpath(raw) if raw else ""
            if target:
                try:
                    os.makedirs(target, exist_ok=True)
                except Exception as exc:
                    messagebox.showerror("无法创建目录", str(exc), parent=dialog)
                    return
            cfg["target_dir"] = target
            save_config(cfg)
            dialog.destroy()
            self.cfg = cfg
            self.set_status(self._default_status())

        row = tk.Frame(dialog, bg="#ffffff")
        row.pack(fill="x", padx=12, pady=10)
        tk.Button(row, text="浏览…", command=browse, font=(FONT, 9),
                  bg="#ffffff", relief="solid", bd=1, cursor="hand2").pack(side="left")
        tk.Button(row, text="保存", command=apply, font=(FONT, 9, "bold"),
                  bg="#2563eb", fg="#ffffff", activebackground="#1d4ed8",
                  relief="flat", bd=0, cursor="hand2").pack(side="right", padx=8)
        tk.Button(row, text="取消", command=dialog.destroy, font=(FONT, 9),
                  bg="#ffffff", relief="flat", bd=0, cursor="hand2").pack(side="right")

        entry.focus_set()
        dialog.update_idletasks()
        dialog.geometry(f"+{self.root.winfo_x() + 16}+{self.root.winfo_y() + 50}")

    def open_target(self):
        target = load_config().get("target_dir", "")
        if target and os.path.isdir(target):
            os.startfile(target)
        else:
            self.set_status("目标目录不存在，请先设置目录")

    def open_log(self):
        if LOG_FILE.exists():
            os.startfile(str(LOG_FILE))
        else:
            self.set_status("暂无移动记录")

    def close(self):
        self.save_geometry()
        self.root.destroy()


def main():
    cfg = load_config()
    if not CONFIG_FILE.exists():
        try:
            os.makedirs(cfg["target_dir"], exist_ok=True)
        except Exception:
            pass
        save_config(cfg)
    app = ArchiverApp()
    app.root.mainloop()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        detail = traceback.format_exc()
        append_log("STARTUP_ERROR\t" + detail.replace("\n", " | "))
        try:
            ctypes.windll.user32.MessageBoxW(0, detail, "启动失败", 0x10)
        except Exception:
            pass
