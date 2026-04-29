import subprocess
import os
import re
import threading
import uuid
import time
import tempfile
import shutil
from concurrent.futures import ALL_COMPLETED, FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime
from queue import Empty, Queue
import tkinter as tk
import tkinter.simpledialog
from tkinter import ttk, messagebox, filedialog

# ─── 路径配置 ───────────────────────────────────────────────
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def _is_usable_adb(path: str) -> bool:
    if not path or not os.path.isfile(path):
        return False
    if os.name == "nt":
        return True
    return os.access(path, os.X_OK)


def _resolve_adb_path() -> str:
    env_adb = os.environ.get("ADB_PATH")
    if env_adb:
        expanded = os.path.expanduser(env_adb)
        if _is_usable_adb(expanded):
            return expanded

    bundled_candidates = [
        os.path.join(SCRIPT_DIR, "platform-tools", "adb"),
        os.path.join(SCRIPT_DIR, "platform-tools", "adb.exe"),
    ]
    for candidate in bundled_candidates:
        if _is_usable_adb(candidate):
            return candidate

    system_adb = shutil.which("adb")
    if system_adb and _is_usable_adb(system_adb):
        return system_adb

    searched = "\n".join(f"- {path}" for path in bundled_candidates)
    raise FileNotFoundError(
        "未找到可用的 adb。\n"
        "请在 Mac 上先安装 Android platform-tools，并确保 adb 在 PATH 中，"
        "或设置环境变量 ADB_PATH 指向 adb 可执行文件。\n"
        f"已检查位置:\n{searched}"
    )


ADB_PATH = None


def get_adb_path() -> str:
    global ADB_PATH
    if ADB_PATH is None:
        ADB_PATH = _resolve_adb_path()
    return ADB_PATH


# ═══════════════════════════════════════════════════════════════
#  ADB 工具层
# ═══════════════════════════════════════════════════════════════
class ADB:
    """对 adb 命令的简单封装"""

    @staticmethod
    def run(*args: str) -> str:
        """执行 adb 命令并返回 stdout（utf-8 解码）"""
        result = subprocess.run(
            [get_adb_path(), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return result.stdout.strip()

    @staticmethod
    def run_err(*args: str) -> tuple[str, str]:
        """执行 adb 命令，同时返回 (stdout, stderr)"""
        result = subprocess.run(
            [get_adb_path(), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return result.stdout.strip(), result.stderr.strip()

    @classmethod
    def list_dir(cls, remote_path: str) -> list[dict]:
        """
        列出远程目录，返回列表：
        [{"name": ..., "is_dir": bool, "size": str, "date": str, "perms": str}, ...]
        使用 ls -la 获取更多信息。
        """
        out = cls.run("shell", "ls", "-la", remote_path)
        items: list[dict] = []
        for line in out.splitlines():
            # 跳过 total 行和空行
            if not line or line.startswith("total"):
                continue
            parts = line.split()
            if len(parts) < 8:
                continue
            perms = parts[0]
            size = parts[4]
            date = " ".join(parts[5:7])  # 日期 + 时间
            name = " ".join(parts[7:])   # 文件名可能含空格
            if name in (".", ".."):
                continue
            is_dir = perms.startswith("d") or perms.startswith("l")
            items.append({
                "name": name,
                "is_dir": is_dir,
                "size": size,
                "date": date,
                "perms": perms,
            })
        return items

    # Windows 版 adb.exe 内部使用 ANSI 编码处理本地路径，无法正确处理：
    # 1) 非 ASCII 文件名  2) 非 ASCII 目录路径
    # 解决方案：始终先拉取到系统临时目录，再移动到目标位置。
    _SAFE_TMP_DIR = os.path.join(tempfile.gettempdir(), "_adb_staging")

    @classmethod
    def _safe_tmp_path(cls) -> str:
        """返回一个 adb 安全的临时文件路径（纯 ASCII）"""
        os.makedirs(cls._SAFE_TMP_DIR, exist_ok=True)
        return os.path.join(cls._SAFE_TMP_DIR, uuid.uuid4().hex + ".tmp")

    @classmethod
    def _move_to_final(cls, tmp_path: str, remote: str, local_dir: str) -> tuple[bool, str]:
        """将临时文件移动到最终目标位置，使用正确的 Unicode 文件名。"""
        import shutil
        expected_name = remote.rsplit("/", 1)[-1]
        final_path = os.path.join(local_dir, expected_name)
        try:
            os.makedirs(local_dir, exist_ok=True)
            if os.path.exists(final_path):
                os.remove(final_path)
            shutil.move(tmp_path, final_path)
            return True, ""
        except OSError as e:
            # 清理残留
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            return False, str(e)

    @classmethod
    def pull(cls, remote: str, local_dir: str) -> tuple[str, str]:
        """拉取文件到本地目录（自动处理 Unicode 路径和文件名）"""
        tmp_path = cls._safe_tmp_path()
        out, err = cls.run_err("pull", remote, tmp_path)
        if os.path.exists(tmp_path):
            ok, move_err = cls._move_to_final(tmp_path, remote, local_dir)
            if not ok:
                return out, move_err
        return out, err

    @classmethod
    def pull_streaming(cls, remote: str, local_dir: str,
                       on_progress=None, cancel_event=None,
                       file_size: int = 0):
        """
        流式拉取文件，通过监控临时文件大小实时报告进度和速率。
        adb 管道模式不输出百分比，因此改为轮询文件大小来计算进度。
        先拉取到系统 TEMP（纯 ASCII 路径），再移动到目标目录，
        彻底解决 Windows 上 adb 不支持非 ASCII 本地路径的问题。
        on_progress(pct: int, speed_str: str)  —— pct 0~100, speed_str 如 "5.3 MB/s"
        file_size: 远程文件字节数，用于计算传输速率（0 表示未知）
        cancel_event: threading.Event，外部可取消
        返回 (success: bool, message: str)
        """
        tmp_path = cls._safe_tmp_path()

        proc = subprocess.Popen(
            [get_adb_path(), "pull", remote, tmp_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        t_start = time.monotonic()
        POLL_INTERVAL = 0.15  # 秒
        try:
            while proc.poll() is None:
                if cancel_event and cancel_event.is_set():
                    proc.kill()
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                    return False, "已取消"
                time.sleep(POLL_INTERVAL)
                # 读取当前已写入的临时文件大小
                try:
                    current_size = os.path.getsize(tmp_path) if os.path.exists(tmp_path) else 0
                except OSError:
                    current_size = 0
                if on_progress and file_size > 0:
                    elapsed = time.monotonic() - t_start
                    pct = min(int(current_size * 100 / file_size), 99)
                    speed_str = cls._format_speed(current_size / elapsed) if elapsed > 0.2 else ""
                    on_progress(pct, speed_str)
                elif on_progress:
                    # 文件大小未知时用 indeterminate 模式显示已传输量
                    elapsed = time.monotonic() - t_start
                    speed_str = ""
                    try:
                        current_size = os.path.getsize(tmp_path) if os.path.exists(tmp_path) else 0
                        if elapsed > 0.2 and current_size > 0:
                            speed_str = f"{cls._format_speed(current_size / elapsed)}  已传输: {cls._format_size(current_size)}"
                    except OSError:
                        pass
                    on_progress(-1, speed_str)  # -1 表示不确定进度
        except Exception:
            pass

        proc.wait()
        stderr_raw = (proc.stderr.read() or b"").decode("utf-8", errors="replace")
        stdout_raw = (proc.stdout.read() or b"").decode("utf-8", errors="replace")
        ok = proc.returncode == 0
        msg = stderr_raw.strip() or stdout_raw.strip()

        # 移动到最终位置
        if ok and os.path.exists(tmp_path):
            move_ok, move_err = cls._move_to_final(tmp_path, remote, local_dir)
            if not move_ok:
                ok = False
                msg = move_err
        elif os.path.exists(tmp_path):
            os.remove(tmp_path)

        if ok and on_progress:
            # 最终速率
            elapsed = time.monotonic() - t_start
            final_speed = cls._format_speed(file_size / elapsed) if file_size > 0 and elapsed > 0 else ""
            on_progress(100, final_speed)
        return ok, msg

    @classmethod
    def push(cls, local: str, remote: str) -> tuple[str, str]:
        """推送本地文件到设备"""
        return cls.run_err("push", local, remote)

    @classmethod
    def delete(cls, remote: str) -> tuple[str, str]:
        """删除远程文件"""
        return cls.run_err("shell", "rm", "-rf", remote)

    @classmethod
    def mkdir(cls, remote: str) -> tuple[str, str]:
        """在设备上创建目录"""
        return cls.run_err("shell", "mkdir", "-p", remote)

    @classmethod
    def device_info(cls) -> str:
        """获取已连接设备信息"""
        return cls.run("devices")

    @staticmethod
    def _format_speed(bps: float) -> str:
        """将字节/秒格式化为人类可读的速率字符串"""
        if bps <= 0:
            return ""
        if bps >= 1024 * 1024 * 1024:
            return f"{bps / (1024**3):.1f} GB/s"
        if bps >= 1024 * 1024:
            return f"{bps / (1024**2):.1f} MB/s"
        if bps >= 1024:
            return f"{bps / 1024:.1f} KB/s"
        return f"{bps:.0f} B/s"

    @staticmethod
    def _format_size(size: int) -> str:
        """将字节数格式化为人类可读的大小字符串"""
        if size < 0:
            return ""
        if size >= 1024 * 1024 * 1024:
            return f"{size / (1024**3):.2f} GB"
        if size >= 1024 * 1024:
            return f"{size / (1024**2):.1f} MB"
        if size >= 1024:
            return f"{size / 1024:.1f} KB"
        return f"{size} B"

    @classmethod
    def find_files(cls, remote_path: str) -> list[tuple[str, int]]:
        """递归列出远程路径下所有文件的完整路径和大小。
        返回 [(路径, 字节数), ...]
        """
        return list(cls.find_files_streaming(remote_path))

    @classmethod
    def find_files_streaming(cls, remote_path: str, cancel_event=None):
        """流式递归列出远程路径下所有文件，逐行 yield (路径, 字节数)。
        适用于大目录，调用方可边读边处理。
        使用 find + 逐个 stat 的方式，避免批量执行时单个失败导致整批丢失。
        同时包含符号链接（-type l）以避免遗漏。
        """
        # 用 \; 逐个执行 stat，避免 + 批量模式下一个失败整批丢失
        # 同时搜索普通文件和符号链接
        cmd = (
            f"find '{remote_path}' \\( -type f -o -type l \\)"
            f" -exec stat -c '%s %n' {{}} \\; 2>/dev/null"
        )
        proc = subprocess.Popen(
            [get_adb_path(), "shell", cmd],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        try:
            for raw_line in proc.stdout:
                if cancel_event and cancel_event.is_set():
                    proc.kill()
                    return
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                parts = line.split(" ", 1)
                if len(parts) == 2 and parts[0].isdigit():
                    yield (parts[1], int(parts[0]))
                else:
                    yield (line, 0)
        except Exception:
            pass
        finally:
            proc.wait()


DEFAULT_UI_FONT = "TkDefaultFont"
DEFAULT_MONO_FONT = "TkFixedFont"


# ═══════════════════════════════════════════════════════════════
#  Tkinter GUI
# ═══════════════════════════════════════════════════════════════
# ═══════════════════════════════════════════════════════════════
#  拉取进度弹窗
# ═══════════════════════════════════════════════════════════════
class PullProgressDialog(tk.Toplevel):
    """
    显示拉取文件的实时进度：
    - 嵌套文件列表（文件夹自动展开显示内部文件）
    - 扫描与拉取并行进行
    - 小文件边扫描边并发拉取
    - 大文件在扫描完成后串行拉取
    - 取消按钮
    """

    def __init__(self, parent, selected_items: list[dict], remote_base: str,
                 local_dir: str, max_workers: int = 4,
                 large_file_threshold: int = 8 * 1024 * 1024):
        super().__init__(parent)
        self.ui_font = getattr(parent, "ui_font", DEFAULT_UI_FONT)
        self.mono_font = getattr(parent, "mono_font", DEFAULT_MONO_FONT)
        self.title("拉取文件")
        self.geometry("560x500")
        self.resizable(True, True)
        self.minsize(450, 380)
        self.transient(parent)
        self.grab_set()
        self.protocol("WM_DELETE_WINDOW", self._on_cancel)

        self.selected_items = selected_items
        self.remote_base = remote_base
        self.local_dir = local_dir
        self.max_workers = max(1, max_workers)
        self.large_file_threshold = max(1, large_file_threshold)
        self.max_pending_small = max(self.max_workers * 16, 64)
        self.discovery_batch_size = 128

        self.cancel_event = threading.Event()
        self._stats_lock = threading.Lock()
        self._discovery_ui_lock = threading.Lock()
        self.ok_count = 0
        self.fail_count = 0
        self.completed_files = 0
        self.finished = False
        self.scan_finished = False
        self.total_files = 0
        self.total_bytes = 0
        self.total_transferred_bytes = 0
        self.entries: list[dict] = []
        self.large_entries: list[tuple[int, dict]] = []
        self.errors: list[str] = []  # 失败详情
        self.transferred_bytes: dict[int, int] = {}
        self.active_items: set[int] = set()
        self.entry_ready_events: dict[int, threading.Event] = {}
        self.small_file_queue: Queue = Queue()
        self._pending_ui_entries: list[tuple[dict, threading.Event]] = []
        self._discovery_flush_scheduled = False
        self.scan_error: str | None = None

        self._build_ui()
        threading.Thread(target=self._scan_and_pull, daemon=True).start()

    def _build_ui(self):
        pad = dict(padx=12, pady=4)

        # --- 文件列表 ---
        ttk.Label(self, text="文件列表：", font=(self.ui_font, 10, "bold")).pack(anchor=tk.W, **pad)
        list_frame = ttk.Frame(self)
        list_frame.pack(fill=tk.BOTH, expand=True, padx=12)
        self.file_listbox = tk.Listbox(
            list_frame, height=12, font=(self.mono_font, 9),
            activestyle="none", selectbackground="#d0e8ff",
        )
        sb = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self.file_listbox.yview)
        self.file_listbox.configure(yscrollcommand=sb.set)
        self.file_listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        sb.pack(side=tk.RIGHT, fill=tk.Y)
        self.file_listbox.insert(tk.END, "  ⏳ 正在扫描文件列表…")

        # --- 当前文件 ---
        ttk.Separator(self, orient=tk.HORIZONTAL).pack(fill=tk.X, padx=12, pady=6)
        self.cur_label_var = tk.StringVar(value="正在扫描…")
        ttk.Label(self, textvariable=self.cur_label_var, font=(self.ui_font, 9)).pack(anchor=tk.W, **pad)
        self.cur_pbar = ttk.Progressbar(self, mode="determinate", maximum=100)
        self.cur_pbar.pack(fill=tk.X, **pad)

        # --- 总进度 ---
        self.total_label_var = tk.StringVar(value="总进度：扫描中…")
        ttk.Label(self, textvariable=self.total_label_var, font=(self.ui_font, 9)).pack(anchor=tk.W, **pad)
        self.total_pbar = ttk.Progressbar(self, mode="determinate", maximum=100)
        self.total_pbar.pack(fill=tk.X, **pad)

        # --- 错误详情 ---
        self.err_frame = ttk.LabelFrame(self, text="错误详情", padding=4)
        self.err_text = tk.Text(self.err_frame, height=4, font=(self.mono_font, 9),
                                wrap=tk.WORD, state=tk.DISABLED, bg="#fff0f0")
        self.err_text.pack(fill=tk.BOTH, expand=True)
        # 错误详情默认隐藏，只在有错误时显示

        # --- 按钮 ---
        self.btn_cancel = ttk.Button(self, text="取消", command=self._on_cancel, width=10)
        self.btn_cancel.pack(pady=8)

    # ── 渲染辅助 ───────────────────────────────────────────
    @staticmethod
    def _render_entry(entry: dict, status: str = "pending") -> str:
        indent = "  " * entry["indent"]
        if not entry["is_pullable"]:
            return f"{indent}📁 {entry['name']}"
        icons = {
            "pending": "⏳",
            "active": "▶",
            "done": "✅",
            "fail": "❌",
            "cancel": "⏹",
        }
        size_str = ""
        fsize = entry.get("file_size", 0)
        if fsize > 0:
            size_str = f"  ({ADB._format_size(fsize)})"
        return f"{indent}{icons.get(status, '⏳')} {entry['name']}{size_str}"

    def _describe_strategy(self) -> str:
        return (
            f"并发 {self.max_workers}"
            f"  | 大文件串行阈值 {ADB._format_size(self.large_file_threshold)}"
        )

    def _is_large_file(self, entry: dict) -> bool:
        return entry.get("file_size", 0) >= self.large_file_threshold

    def _refresh_transfer_overview(self):
        active_count = len(self.active_items)
        transferred = self.total_transferred_bytes
        strategy = self._describe_strategy()
        scan_state = "扫描完成" if self.scan_finished else "扫描中"

        if self.total_bytes > 0:
            if self.cur_pbar["mode"] != "determinate":
                self.cur_pbar.stop()
                self.cur_pbar.configure(mode="determinate")
            self.cur_pbar["maximum"] = max(self.total_bytes, 1)
            self.cur_pbar["value"] = min(transferred, self.total_bytes)
            total_text = ADB._format_size(self.total_bytes)
            if not self.scan_finished:
                total_text = f"已发现 {total_text}"
            self.cur_label_var.set(
                f"传输进度：{ADB._format_size(transferred)} / {total_text}"
                f"  | {scan_state} | 活跃任务 {active_count} | {strategy}"
            )
            return

        if active_count > 0:
            if self.cur_pbar["mode"] != "indeterminate":
                self.cur_pbar.configure(mode="indeterminate")
                self.cur_pbar.start(15)
            self.cur_label_var.set(f"正在拉取… {scan_state} | 活跃任务 {active_count} | {strategy}")
        else:
            if self.cur_pbar["mode"] != "determinate":
                self.cur_pbar.stop()
                self.cur_pbar.configure(mode="determinate")
            self.cur_pbar["maximum"] = 1
            self.cur_pbar["value"] = 0
            if self.scan_finished:
                self.cur_label_var.set(f"准备拉取… | {strategy}")
            else:
                self.cur_label_var.set(f"正在扫描文件列表… | {strategy}")

    def _refresh_discovery_ui(self):
        self._update_total(self.completed_files, self.total_files)
        self._refresh_transfer_overview()

    def _add_entry(self, entry: dict) -> int:
        self.entries.append(entry)
        list_idx = len(self.entries) - 1
        ready_event = threading.Event()
        self.entry_ready_events[list_idx] = ready_event
        if entry["is_pullable"]:
            self.total_files += 1
            self.total_bytes += max(entry.get("file_size", 0), 0)
        should_schedule = False
        with self._discovery_ui_lock:
            self._pending_ui_entries.append((entry, ready_event))
            if not self._discovery_flush_scheduled:
                self._discovery_flush_scheduled = True
                should_schedule = True
        if should_schedule:
            self.after(0, self._flush_discovery_entries_ui)
        return list_idx

    def _queue_small_file(self, list_idx: int, entry: dict):
        if self.cancel_event.is_set():
            return
        self.small_file_queue.put((list_idx, entry))

    def _flush_discovery_entries_ui(self):
        with self._discovery_ui_lock:
            batch = self._pending_ui_entries[: self.discovery_batch_size]
            del self._pending_ui_entries[: self.discovery_batch_size]
            has_more = bool(self._pending_ui_entries)
            if not has_more:
                self._discovery_flush_scheduled = False

        for entry, ready_event in batch:
            self.file_listbox.insert(tk.END, self._render_entry(entry))
            ready_event.set()

        if batch:
            self._refresh_discovery_ui()

        if has_more:
            self.after(0, self._flush_discovery_entries_ui)

    def _replace_listbox_row(self, list_idx: int, text: str, *, auto_follow: bool = False):
        current_view = self.file_listbox.yview()
        was_at_bottom = current_view[1] >= 0.999 if current_view else True
        self.file_listbox.delete(list_idx)
        self.file_listbox.insert(list_idx, text)
        if auto_follow and was_at_bottom:
            self.file_listbox.see(list_idx)
        elif current_view:
            self.file_listbox.yview_moveto(current_view[0])

    def _set_transferred_bytes(self, list_idx: int, value: int):
        prev = self.transferred_bytes.get(list_idx, 0)
        value = max(0, value)
        self.transferred_bytes[list_idx] = value
        self.total_transferred_bytes = max(0, self.total_transferred_bytes + value - prev)

    def _mark_active(self, list_idx: int):
        entry = self.entries[list_idx]
        self.active_items.add(list_idx)
        self._set_transferred_bytes(list_idx, self.transferred_bytes.get(list_idx, 0))
        self._replace_listbox_row(list_idx, self._render_entry(entry, "active"), auto_follow=True)
        self._refresh_transfer_overview()

    def _finish_entry_ui(self, list_idx: int, success: bool, cancelled: bool,
                         done: int, err_detail: str, file_size: int):
        entry = self.entries[list_idx]
        status = "done" if success else "cancel" if cancelled else "fail"
        self._replace_listbox_row(list_idx, self._render_entry(entry, status))
        self.active_items.discard(list_idx)
        self._set_transferred_bytes(list_idx, file_size if success and file_size > 0 else 0)
        self._refresh_transfer_overview()
        self._update_total(done, self.total_files)
        if err_detail:
            self._append_error(err_detail)

    def _update_entry_progress(self, list_idx: int, pct: int, file_size: int):
        if pct < 0 or file_size <= 0:
            return
        self._set_transferred_bytes(list_idx, min(file_size, int(file_size * pct / 100)))
        self._refresh_transfer_overview()

    def _pull_one(self, list_idx: int, entry: dict):
        if self.cancel_event.is_set():
            return

        ready_event = self.entry_ready_events.get(list_idx)
        if ready_event:
            ready_event.wait()

        local_parent = os.path.join(self.local_dir, os.path.dirname(entry["local_rel"]))
        os.makedirs(local_parent, exist_ok=True)
        file_size = entry.get("file_size", 0)
        self.after(0, self._mark_active, list_idx)

        def _on_pct(pct, _speed_str, _li=list_idx, _fsize=file_size):
            self.after(0, self._update_entry_progress, _li, pct, _fsize)

        ok = False
        msg = ""
        try:
            ok, msg = ADB.pull_streaming(
                entry["remote"], local_parent,
                on_progress=_on_pct, cancel_event=self.cancel_event,
                file_size=file_size,
            )
        except Exception as e:
            msg = str(e)

        cancelled = (not ok) and self.cancel_event.is_set() and msg == "已取消"
        err_detail = ""
        with self._stats_lock:
            self.completed_files += 1
            if ok:
                self.ok_count += 1
            elif not cancelled:
                self.fail_count += 1
                err_detail = (
                    f"[{entry['name']}]\n"
                    f"  远程: {entry['remote']}\n"
                    f"  本地: {local_parent}\n"
                    f"  错误: {msg}"
                )
                self.errors.append(err_detail)
            done = self.completed_files

        self.after(0, self._finish_entry_ui, list_idx, ok, cancelled, done, err_detail, file_size)

    def _wait_pending(self, pending: set, wait_all: bool = False):
        if not pending:
            return
        return_when = ALL_COMPLETED if wait_all else FIRST_COMPLETED
        done, not_done = wait(pending, return_when=return_when)
        pending.clear()
        pending.update(not_done)
        for future in done:
            try:
                future.result()
            except Exception as e:
                self.after(0, self._append_error, f"⚠ 后台拉取线程异常: {e}")

    def _scan_entries(self):
        try:
            for item in self.selected_items:
                if self.cancel_event.is_set():
                    break
                name = item["name"]
                remote = self.remote_base.rstrip("/") + "/" + name

                if item["is_dir"]:
                    entry = {
                        "indent": 0, "name": name,
                        "is_pullable": False, "remote": None, "local_rel": None,
                    }
                    self._add_entry(entry)

                    seen_dirs: set[str] = set()
                    for fpath, fsize in ADB.find_files_streaming(remote, self.cancel_event):
                        if self.cancel_event.is_set():
                            break
                        prefix = remote + "/"
                        rel = fpath[len(prefix):] if fpath.startswith(prefix) else fpath[len(remote):]
                        if not rel:
                            continue
                        parts = rel.split("/")
                        for depth_i in range(len(parts) - 1):
                            dir_key = "/".join(parts[: depth_i + 1])
                            if dir_key not in seen_dirs:
                                seen_dirs.add(dir_key)
                                dir_entry = {
                                    "indent": depth_i + 1, "name": parts[depth_i],
                                    "is_pullable": False, "remote": None, "local_rel": None,
                                }
                                self._add_entry(dir_entry)

                        file_depth = len(parts) - 1
                        file_entry = {
                            "indent": file_depth + 1, "name": parts[-1],
                            "is_pullable": True, "remote": fpath,
                            "local_rel": name + "/" + rel,
                            "file_size": fsize,
                        }
                        list_idx = self._add_entry(file_entry)
                        if self._is_large_file(file_entry):
                            self.large_entries.append((list_idx, file_entry))
                        else:
                            self._queue_small_file(list_idx, file_entry)
                else:
                    raw_size = item.get("size", "0")
                    try:
                        fsize = int(raw_size)
                    except (ValueError, TypeError):
                        fsize = 0
                    file_entry = {
                        "indent": 0, "name": name,
                        "is_pullable": True, "remote": remote, "local_rel": name,
                        "file_size": fsize,
                    }
                    list_idx = self._add_entry(file_entry)
                    if self._is_large_file(file_entry):
                        self.large_entries.append((list_idx, file_entry))
                    else:
                        self._queue_small_file(list_idx, file_entry)
        except Exception as e:
            self.scan_error = str(e)
            self.after(0, self._append_error, f"⚠ 扫描线程异常: {e}")
        finally:
            self.scan_finished = True
            self.small_file_queue.put(None)
            self.after(0, self._finalize_scan_ui)

    def _dispatch_small_files(self, executor: ThreadPoolExecutor):
        pending: set = set()
        scan_done = False

        while True:
            if self.cancel_event.is_set():
                self._wait_pending(pending, wait_all=True)
                return

            while len(pending) < self.max_pending_small and not scan_done:
                try:
                    task = self.small_file_queue.get(timeout=0.1) if not pending else self.small_file_queue.get_nowait()
                except Empty:
                    break

                if task is None:
                    scan_done = True
                    break

                list_idx, entry = task
                pending.add(executor.submit(self._pull_one, list_idx, entry))

            if scan_done:
                self._wait_pending(pending, wait_all=True)
                return

            if pending:
                self._wait_pending(pending, wait_all=False)

    # ── 扫描 + 拉取 ───────────────────────────────────────
    def _scan_and_pull(self):
        ui_ready = threading.Event()
        self.after(0, self._begin_scan_ui, ui_ready)
        ui_ready.wait()
        executor = ThreadPoolExecutor(max_workers=self.max_workers)
        scan_thread = threading.Thread(target=self._scan_entries, daemon=True)
        scan_thread.start()

        try:
            self._dispatch_small_files(executor)
            scan_thread.join()

            if self.cancel_event.is_set() or self.total_files == 0:
                self.finished = True
                self.after(0, self._on_finished)
                return

            for list_idx, entry in self.large_entries:
                if self.cancel_event.is_set():
                    break
                self._pull_one(list_idx, entry)
        finally:
            if scan_thread.is_alive():
                scan_thread.join()
            try:
                executor.shutdown(wait=True, cancel_futures=True)
            except TypeError:
                executor.shutdown(wait=True)

        self.finished = True
        self.after(0, self._on_finished)

    # ── UI 回调 ────────────────────────────────────────────
    def _begin_scan_ui(self, ready_event=None):
        """Phase 1 开始：清空占位文本，总进度显示扫描中"""
        self.file_listbox.delete(0, tk.END)
        self.total_label_var.set("总进度：扫描中…")
        self.cur_label_var.set("正在扫描文件列表…")
        self.scan_finished = False
        self.scan_error = None
        self.total_files = 0
        self.total_bytes = 0
        self.total_transferred_bytes = 0
        self.large_entries.clear()
        self.transferred_bytes.clear()
        self.active_items.clear()
        self.entry_ready_events.clear()
        with self._discovery_ui_lock:
            self._pending_ui_entries.clear()
            self._discovery_flush_scheduled = False
        if ready_event:
            ready_event.set()

    def _finalize_scan_ui(self):
        """扫描完成，切换到拉取模式"""
        self._update_total(self.completed_files, self.total_files)
        self._refresh_transfer_overview()

    def _update_total(self, done: int, total: int):
        self.total_pbar["value"] = done
        self.total_pbar["maximum"] = max(total, 1)
        if self.scan_finished:
            self.total_label_var.set(f"总进度：{done} / {total}")
        else:
            self.total_label_var.set(f"总进度：已完成 {done} / 已发现 {total}")

    def _append_error(self, detail: str):
        """UI 线程回调：向错误详情区域追加一条错误"""
        if not self.err_frame.winfo_ismapped():
            self.err_frame.pack(fill=tk.BOTH, expand=False, padx=12, pady=(0, 4))
            self.geometry("560x620")  # 稍微加高
        self.err_text.configure(state=tk.NORMAL)
        self.err_text.insert(tk.END, detail + "\n\n")
        self.err_text.see(tk.END)
        self.err_text.configure(state=tk.DISABLED)

    def _on_finished(self):
        ok, fail = self.ok_count, self.fail_count
        if self.cancel_event.is_set():
            self.cur_label_var.set(f"已取消 —— 已完成 {self.completed_files} / {self.total_files}")
        elif not self.entries or not any(e["is_pullable"] for e in self.entries):
            self.cur_label_var.set("没有可拉取的文件")
        else:
            self.cur_label_var.set(f"全部完成 —— 成功 {ok}，失败 {fail}")
        # 如果有失败，保存日志到本地
        if self.errors:
            self._save_error_log()
        self.btn_cancel.configure(text="关闭", command=self.destroy)

    def _save_error_log(self):
        """将失败详情保存到本地日志文件"""
        log_dir = os.path.join(SCRIPT_DIR, "logs")
        os.makedirs(log_dir, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        log_file = os.path.join(log_dir, f"pull_errors_{timestamp}.log")
        try:
            with open(log_file, "w", encoding="utf-8") as f:
                f.write(f"拉取错误日志 - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
                f.write(f"远程基础路径: {self.remote_base}\n")
                f.write(f"本地保存目录: {self.local_dir}\n")
                f.write(f"总文件数: {self.ok_count + self.fail_count}\n")
                f.write(f"成功: {self.ok_count}  失败: {self.fail_count}\n")
                f.write("=" * 60 + "\n\n")
                for i, err in enumerate(self.errors, 1):
                    f.write(f"--- 失败 #{i} ---\n")
                    f.write(err + "\n\n")
            self.cur_label_var.set(
                f"全部完成 —— 成功 {self.ok_count}，失败 {self.fail_count}（日志已保存）"
            )
            # 在错误详情区域追加日志路径
            self._append_error(f"⚠ 日志已保存到:\n  {log_file}")
        except Exception as e:
            self._append_error(f"⚠ 日志保存失败: {e}")

    def _on_cancel(self):
        if self.finished:
            self.destroy()
        else:
            self.cancel_event.set()
            self.cur_label_var.set("正在取消…")


class FileManagerApp(tk.Tk):
    ICON_FOLDER = "\U0001F4C1"   # 📁
    ICON_FILE   = "\U0001F4C4"   # 📄
    ICON_LINK   = "\U0001F517"   # 🔗
    WINDOW_TITLE = "手机文件管理器"
    UI_FONT = DEFAULT_UI_FONT
    MONO_FONT = DEFAULT_MONO_FONT

    def __init__(self):
        super().__init__()
        self.ui_font = self.UI_FONT
        self.mono_font = self.MONO_FONT
        self.title(self.WINDOW_TITLE)
        self.geometry("900x600")
        self.minsize(700, 400)

        self.current_path = "/storage/emulated/0"
        self.history: list[str] = []
        self.items: list[dict] = []
        self.pull_workers_var = tk.IntVar(value=4)
        self.large_file_mb_var = tk.IntVar(value=8)

        self._build_ui()
        self.after(100, self._navigate_to, self.current_path)

    # ── 界面搭建 ────────────────────────────────────────────
    def _build_ui(self):
        # --- 顶部工具栏 ---
        toolbar = ttk.Frame(self, padding=4)
        toolbar.pack(side=tk.TOP, fill=tk.X)

        self.btn_back = ttk.Button(toolbar, text="⬅ 返回", command=self._go_back, width=8)
        self.btn_back.pack(side=tk.LEFT, padx=2)

        ttk.Button(toolbar, text="⬆ 上级", command=self._go_up, width=8).pack(side=tk.LEFT, padx=2)
        ttk.Button(toolbar, text="🔄 刷新", command=self._refresh, width=8).pack(side=tk.LEFT, padx=2)

        self.path_var = tk.StringVar(value=self.current_path)
        path_entry = ttk.Entry(toolbar, textvariable=self.path_var, font=(self.mono_font, 11))
        path_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=6)
        path_entry.bind("<Return>", lambda e: self._navigate_to(self.path_var.get().strip()))

        ttk.Button(toolbar, text="前往", command=lambda: self._navigate_to(self.path_var.get().strip()), width=6).pack(side=tk.LEFT, padx=2)

        # --- 右侧操作按钮 ---
        action_bar = ttk.Frame(self, padding=4)
        action_bar.pack(side=tk.TOP, fill=tk.X)

        ttk.Button(action_bar, text="📥 拉取到本地", command=self._pull_selected).pack(side=tk.LEFT, padx=4)
        ttk.Label(action_bar, text="并发数").pack(side=tk.LEFT, padx=(10, 2))
        ttk.Spinbox(action_bar, from_=1, to=8, width=4,
                textvariable=self.pull_workers_var).pack(side=tk.LEFT)
        ttk.Label(action_bar, text="串行阈值(MB)").pack(side=tk.LEFT, padx=(10, 2))
        ttk.Spinbox(action_bar, from_=1, to=1024, width=6,
                textvariable=self.large_file_mb_var).pack(side=tk.LEFT)
        ttk.Button(action_bar, text="📤 推送到设备", command=self._push_file).pack(side=tk.LEFT, padx=4)
        ttk.Button(action_bar, text="📁 新建文件夹", command=self._mkdir).pack(side=tk.LEFT, padx=4)
        ttk.Button(action_bar, text="🗑 删除", command=self._delete_selected).pack(side=tk.LEFT, padx=4)

        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(action_bar, textvariable=self.status_var, foreground="gray").pack(side=tk.RIGHT, padx=8)

        # --- 文件列表（Treeview）---
        columns = ("type", "name", "size", "date", "perms")
        self.tree = ttk.Treeview(self, columns=columns, show="headings", selectmode="extended")
        self.tree.heading("type",  text="", anchor=tk.CENTER)
        self.tree.heading("name",  text="名称")
        self.tree.heading("size",  text="大小")
        self.tree.heading("date",  text="日期")
        self.tree.heading("perms", text="权限")

        self.tree.column("type",  width=30,  stretch=False, anchor=tk.CENTER)
        self.tree.column("name",  width=360, stretch=True)
        self.tree.column("size",  width=100, stretch=False, anchor=tk.E)
        self.tree.column("date",  width=160, stretch=False)
        self.tree.column("perms", width=110, stretch=False)

        scrollbar = ttk.Scrollbar(self, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)

        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        self.tree.bind("<Double-1>", self._on_double_click)

        # --- 样式 ---
        style = ttk.Style(self)
        style.configure("Treeview", rowheight=26, font=(self.ui_font, 10))
        style.configure("Treeview.Heading", font=(self.ui_font, 10, "bold"))

    # ── 导航 ────────────────────────────────────────────────
    def _navigate_to(self, path: str):
        """在后台线程中加载目录，避免界面卡顿"""
        self._set_status(f"正在加载 {path} …")
        threading.Thread(target=self._load_dir, args=(path,), daemon=True).start()

    def _load_dir(self, path: str):
        try:
            items = ADB.list_dir(path)
        except Exception as e:
            self.after(0, lambda: messagebox.showerror("错误", str(e)))
            self.after(0, lambda: self._set_status("加载失败"))
            return

        # 排序：文件夹在前，再按名称
        items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))

        def _update():
            if path != self.current_path:
                self.history.append(self.current_path)
            self.current_path = path
            self.path_var.set(path)
            self.items = items
            self._populate_tree()
            self._set_status(f"共 {len(items)} 项")

        self.after(0, _update)

    def _populate_tree(self):
        self.tree.delete(*self.tree.get_children())
        for item in self.items:
            if item["perms"].startswith("l"):
                icon = self.ICON_LINK
            elif item["is_dir"]:
                icon = self.ICON_FOLDER
            else:
                icon = self.ICON_FILE
            self.tree.insert(
                "", tk.END,
                values=(icon, item["name"], item["size"], item["date"], item["perms"]),
            )

    def _go_back(self):
        if self.history:
            self._navigate_to(self.history.pop())

    def _go_up(self):
        parent = os.path.dirname(self.current_path.rstrip("/"))
        if not parent:
            parent = "/"
        self._navigate_to(parent)

    def _refresh(self):
        self._navigate_to(self.current_path)

    def _on_double_click(self, _event):
        sel = self.tree.selection()
        if not sel:
            return
        values = self.tree.item(sel[0], "values")
        name = values[1]
        # 查找对应 item
        item = next((i for i in self.items if i["name"] == name), None)
        if item and item["is_dir"]:
            new_path = self.current_path.rstrip("/") + "/" + name
            self._navigate_to(new_path)

    # ── 文件操作 ────────────────────────────────────────────
    def _get_selected_names(self) -> list[str]:
        return [self.tree.item(s, "values")[1] for s in self.tree.selection()]

    def _get_selected_items(self) -> list[dict]:
        """获取选中项的完整信息（包含 is_dir 等字段）"""
        names = set(self._get_selected_names())
        return [item for item in self.items if item["name"] in names]

    def _pull_selected(self):
        selected = self._get_selected_items()
        if not selected:
            messagebox.showinfo("提示", "请先选择要拉取的文件或文件夹")
            return
        try:
            max_workers = max(1, int(self.pull_workers_var.get()))
            large_file_mb = max(1, int(self.large_file_mb_var.get()))
        except (tk.TclError, ValueError):
            messagebox.showerror("配置错误", "并发数和串行阈值必须是整数")
            return

        local_dir = filedialog.askdirectory(title="选择保存到本地的目录")
        if not local_dir:
            return
        # 打开进度弹窗，后台自动扫描 + 拉取
        PullProgressDialog(
            self, selected, self.current_path, local_dir,
            max_workers=max_workers,
            large_file_threshold=large_file_mb * 1024 * 1024,
        )

    def _push_file(self):
        local_files = filedialog.askopenfilenames(title="选择要推送的文件")
        if not local_files:
            return
        self._set_status(f"正在推送 {len(local_files)} 个文件 …")

        def _do():
            ok, fail = 0, 0
            for f in local_files:
                _, err = ADB.push(f, self.current_path.rstrip("/") + "/")
                if err and "error" in err.lower():
                    fail += 1
                else:
                    ok += 1
            msg = f"推送完成：成功 {ok}，失败 {fail}"
            self.after(0, lambda: self._set_status(msg))
            self.after(0, self._refresh)
            if fail:
                self.after(0, lambda: messagebox.showwarning("部分失败", msg))
            else:
                self.after(0, lambda: messagebox.showinfo("完成", msg))

        threading.Thread(target=_do, daemon=True).start()

    def _mkdir(self):
        name = tk.simpledialog.askstring("新建文件夹", "请输入文件夹名称：", parent=self)
        if not name:
            return
        remote = self.current_path.rstrip("/") + "/" + name
        _, err = ADB.mkdir(remote)
        if err:
            messagebox.showerror("失败", err)
        else:
            self._refresh()

    def _delete_selected(self):
        names = self._get_selected_names()
        if not names:
            messagebox.showinfo("提示", "请先选择要删除的项目")
            return
        if not messagebox.askyesno("确认删除", f"确定要删除以下 {len(names)} 项？\n\n" + "\n".join(names)):
            return
        self._set_status(f"正在删除 {len(names)} 项 …")

        def _do():
            ok, fail = 0, 0
            for n in names:
                remote = self.current_path.rstrip("/") + "/" + n
                _, err = ADB.delete(remote)
                if err:
                    fail += 1
                else:
                    ok += 1
            msg = f"删除完成：成功 {ok}，失败 {fail}"
            self.after(0, lambda: self._set_status(msg))
            self.after(0, self._refresh)

        threading.Thread(target=_do, daemon=True).start()

    # ── 辅助 ────────────────────────────────────────────────
    def _set_status(self, text: str):
        self.status_var.set(text)

