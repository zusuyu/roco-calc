#!/usr/bin/env python3
"""RocoLiveTracker：Windows MSS 实时抓屏（默认 5 FPS）+ 在线逐帧对局识别。

规则：
- 默认每秒抓取 5 帧游戏客户区画面（不含标题栏）；
- 待处理原图队列与识别窗口最多保留近 3 帧，满 3 帧时淘汰并删除最旧未处理原图；
- 每处理完 1 帧立即关闭并删除该帧原图 PNG，磁盘只保留提取出的对局历史 JSON。
"""

import argparse
from collections import deque
from dataclasses import asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import queue
import shutil
import sys
import threading
import time
import uuid

from windows_capture import Area, Hotkeys, WindowsAPI, validate_settings
import stream_battle as sb

VERSION = "1.0.0"


def _default_layout():
    return json.loads(Path(sb.DEFAULT_LAYOUT).read_text(encoding="utf-8-sig"))


def _build_default_engine():
    import cv2
    from rapidocr import RapidOCR
    from download_ocr import prepare_config

    cv2.setNumThreads(2)
    return RapidOCR(
        config_path=str(prepare_config()),
        params={"Global.log_level": "error", "Det.limit_side_len": 960},
    )


def _try_build_avatar_matcher():
    candidates = [
        sb.ROOT / "web" / "assets" / "pets",
        Path(sys.executable).resolve().parent / "web" / "assets" / "pets",
        Path.cwd() / "web" / "assets" / "pets",
    ]
    if not any(p.is_dir() and any(p.glob("*.png")) for p in candidates):
        return None
    try:
        from avatar_match import AvatarMatcher
        return AvatarMatcher()
    except Exception:
        return None


def _atomic_write_json(path, data):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".part")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


class LiveRecognitionSession:
    """生产者（MSS 5 FPS 抓屏）+ 消费者（在线识别，最多暂存近 3 帧，做完即删原图）。"""

    def __init__(
        self,
        api,
        hwnd,
        output,
        duration=600,
        fps=5,
        max_buffer_frames=3,
        events=None,
        require_foreground=True,
        layout=None,
        engine=None,
        avatar_matcher=None,
        engine_factory=None,
        matcher_factory=None,
    ):
        validate_settings(duration, fps, 0, max_buffer_frames)
        if not 1 <= max_buffer_frames <= 3:
            raise ValueError("最多暂存帧数须为 1～3")
        self.api, self.hwnd, self.output = api, hwnd, Path(output)
        self.duration, self.fps = duration, fps
        self.max_buffer_frames = max_buffer_frames
        self.events = events if events is not None else queue.SimpleQueue()
        self.require_foreground = require_foreground
        self.layout = layout
        self.engine = engine
        self.avatar_matcher = avatar_matcher
        self.engine_factory = engine_factory or _build_default_engine
        self.matcher_factory = matcher_factory or _try_build_avatar_matcher

        self.stop = threading.Event()
        self.capture_done = threading.Event()
        self.cond = threading.Condition()
        self.buffer = deque()  # 最多保存 max_buffer_frames (<=3) 条 (png_path, meta)
        self.lock = threading.Lock()
        self.stats = {
            "captured": 0,
            "processed": 0,
            "dropped_oldest": 0,
            "deleted_raw_files": 0,
            "paused_checks": 0,
            "capture_total_ms": 0.0,
            "process_total_ms": 0.0,
            "peak_pending_files": 0,
            "turns_inferred": 0,
            "avatar_enabled": False,
            "failure": None,
        }
        self.folder = None
        self.tracker = None
        self.thread = threading.Thread(target=self.run, daemon=True)

    def snapshot(self):
        with self.lock:
            return dict(self.stats)

    def fail(self, error):
        with self.lock:
            if self.stats["failure"] is None:
                self.stats["failure"] = str(error)
        self.stop.set()
        with self.cond:
            self.cond.notify_all()

    def _delete_png(self, path):
        try:
            if path and Path(path).exists():
                Path(path).unlink()
                with self.lock:
                    self.stats["deleted_raw_files"] += 1
        except OSError:
            pass

    def _enqueue_frame(self, png_path, meta):
        evicted = None
        with self.cond:
            while len(self.buffer) >= self.max_buffer_frames:
                evicted_path, _ = self.buffer.popleft()
                evicted = evicted_path
                with self.lock:
                    self.stats["dropped_oldest"] += 1
            self.buffer.append((png_path, meta))
            pending_count = len(self.buffer)
            with self.lock:
                self.stats["peak_pending_files"] = max(self.stats["peak_pending_files"], pending_count)
            self.cond.notify()
        if evicted is not None:
            self._delete_png(evicted)

    def _write_outputs(self, elapsed_s):
        if self.tracker is None or self.folder is None:
            return
        report = self.tracker.build_report(str(self.folder), elapsed_s)
        report["live_capture"] = self.snapshot()
        _atomic_write_json(self.folder / "battle_inferred.json", report)
        summary = {
            "source": report["source"],
            "window_rule": report["window_rule"],
            "stats": report["stats"],
            "rosters": report["rosters"],
            "observed_our_skills": report["observed_our_skills"],
            "seen_skills": report["seen_skills"],
            "turns": [
                {
                    "turn": t["turn"],
                    "time_s": [t["start_time_s"], t["end_time_s"]],
                    "before": t["before"],
                    "after": t["after"],
                    "summary": t["summary"],
                }
                for t in report["turns"]
            ],
        }
        _atomic_write_json(self.folder / "summary.json", summary)
        _atomic_write_json(self.folder / "timeline.json", self.tracker.timeline)

    def _worker(self, started):
        from PIL import Image

        try:
            layout = self.layout or _default_layout()
            engine = self.engine if self.engine is not None else self.engine_factory()
            matcher = self.avatar_matcher if self.avatar_matcher is not None else self.matcher_factory()
            with self.lock:
                self.stats["avatar_enabled"] = matcher is not None
            self.tracker = sb.OnlineBattleTracker(
                layout=layout,
                engine=engine,
                avatar_matcher=matcher,
                max_window=self.max_buffer_frames,
                delete_processed=True,
            )
            last_turn_count = 0

            while True:
                with self.cond:
                    while not self.buffer and not self.capture_done.is_set():
                        self.cond.wait(timeout=0.1)
                    if not self.buffer:
                        if self.capture_done.is_set():
                            break
                        continue
                    png_path, meta = self.buffer.popleft()

                t0 = time.perf_counter()
                try:
                    with Image.open(png_path) as opened:
                        image = opened.convert("RGB")
                    meta["_source_path"] = str(png_path)
                    self.tracker.feed(meta, image)
                finally:
                    # 兜底确保单帧处理完后原图必删（正常由 tracker.feed 删除）
                    if Path(png_path).exists():
                        self._delete_png(png_path)
                    else:
                        with self.lock:
                            self.stats["deleted_raw_files"] = max(
                                self.stats["deleted_raw_files"],
                                self.tracker.deleted_source_files,
                            )

                dt_ms = (time.perf_counter() - t0) * 1000.0
                with self.lock:
                    self.stats["processed"] += 1
                    self.stats["process_total_ms"] += dt_ms
                    self.stats["turns_inferred"] = len(self.tracker.turns)

                if len(self.tracker.turns) > last_turn_count:
                    for turn in self.tracker.turns[last_turn_count:]:
                        self.events.put(("turn", turn))
                    last_turn_count = len(self.tracker.turns)
                    self._write_outputs(time.perf_counter() - started)

            self.tracker.finish()
            if len(self.tracker.turns) > last_turn_count:
                for turn in self.tracker.turns[last_turn_count:]:
                    self.events.put(("turn", turn))
            with self.lock:
                self.stats["turns_inferred"] = len(self.tracker.turns)
            self._write_outputs(time.perf_counter() - started)
        except Exception as exc:
            self.fail(exc)

    def run(self):
        started = time.perf_counter()
        worker = None
        source = None
        try:
            from mss import MSS
            from mss.tools import to_png

            self.output.mkdir(parents=True, exist_ok=True)
            ident = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
            self.folder = self.output / ("live_" + ident)
            self.folder.mkdir(parents=True)
            source = {
                "version": VERSION,
                "mode": "windows_live_capture_and_recognition",
                "window_title": self.api.title(self.hwnd),
                "window_handle": self.hwnd,
                "started_at": datetime.now(timezone.utc).isoformat(),
                "target_capture_fps": self.fps,
                "max_buffer_frames": self.max_buffer_frames,
                "delete_raw_after_frame": True,
                "dpi_awareness": self.api.dpi_mode,
            }
            self.events.put(("folder", str(self.folder)))
            worker = threading.Thread(target=self._worker, args=(started,), daemon=True)
            worker.start()

            with MSS() as sct:
                desktop = dict(sct.monitors[0])
                next_tick = started
                last_update = 0.0
                while not self.stop.is_set():
                    now = time.perf_counter()
                    if now - started >= self.duration:
                        break
                    if not self.api.user.IsWindow(self.hwnd):
                        raise ValueError("所选游戏窗口已关闭，监控结束")
                    if self.require_foreground and (
                        not self.api.foreground(self.hwnd) or self.api.user.IsIconic(self.hwnd)
                    ):
                        with self.lock:
                            self.stats["paused_checks"] += 1
                        self.events.put(("paused", "游戏未在前台，已暂停抓图；切回游戏后继续"))
                        self.stop.wait(0.5)
                        next_tick = time.perf_counter()
                        continue

                    area = self.api.area(self.hwnd)
                    if not area.fits(desktop):
                        raise ValueError("游戏内容超出屏幕范围，请把窗口完整移回屏幕后重新开始")
                    if shutil.disk_usage(self.folder).free < 256 * 1024 * 1024:
                        raise OSError("剩余磁盘空间不足256MB，已停止")

                    before = time.perf_counter()
                    shot = sct.grab(asdict(area))
                    captured_at = time.perf_counter()

                    with self.lock:
                        self.stats["captured"] += 1
                        seq = self.stats["captured"]
                        self.stats["capture_total_ms"] += (captured_at - before) * 1000.0

                    elapsed = captured_at - started
                    filename = f"frame_{seq:07d}_{elapsed:010.3f}s.png"
                    target = self.folder / filename
                    tmp = target.with_suffix(".png.part")
                    try:
                        to_png(shot.rgb, shot.size, level=1, output=str(tmp))
                        tmp.replace(target)
                    finally:
                        if tmp.exists():
                            tmp.unlink(missing_ok=True)

                    meta = {
                        "file": filename,
                        "capture_sequence": seq,
                        "elapsed_s": round(elapsed, 6),
                        "captured_at": datetime.now(timezone.utc).isoformat(),
                        "client_rect": asdict(area),
                        "window_dpi": self.api.dpi(self.hwnd),
                    }
                    self._enqueue_frame(target, meta)

                    if captured_at - last_update >= 0.5:
                        self.events.put((
                            "progress",
                            {
                                **self.snapshot(),
                                "elapsed_s": round(elapsed, 1),
                                "width": area.width,
                                "height": area.height,
                            },
                        ))
                        last_update = captured_at

                    next_tick = max(next_tick + 1.0 / self.fps, captured_at)
                    self.stop.wait(max(0.0, next_tick - time.perf_counter()))
        except Exception as exc:
            self.fail(exc)
        finally:
            self.capture_done.set()
            with self.cond:
                self.cond.notify_all()
            if worker:
                worker.join()
            # 清理可能残留的临时原图，确保结束后磁盘不留原图
            if self.folder:
                for leftover in self.folder.glob("*.png*"):
                    self._delete_png(leftover)
            elapsed = time.perf_counter() - started
            snap = self.snapshot()
            result = {
                **(source or {}),
                **snap,
                "elapsed_s": round(elapsed, 6),
                "stopped_at": datetime.now(timezone.utc).isoformat(),
                "average_grab_ms": round(snap["capture_total_ms"] / max(1, snap["captured"]), 3),
                "average_process_ms": round(snap["process_total_ms"] / max(1, snap["processed"]), 3),
                "remaining_png_files": len(list(self.folder.glob("*.png"))) if self.folder else 0,
            }
            if self.folder:
                try:
                    _atomic_write_json(self.folder / "session.json", result)
                except OSError as exc:
                    self.fail(exc)
                    result["failure"] = self.snapshot()["failure"]
            self.events.put(("finished", result))


def run_self_test(api, output):
    import tkinter as tk

    root = tk.Tk()
    root.title("RocoLiveTracker native self-test")
    root.geometry("640x360+100+100")
    root.attributes("-topmost", True)
    canvas = tk.Canvas(root, background="#204060", highlightthickness=0)
    canvas.pack(fill="both", expand=True)
    canvas.create_text(30, 30, text="RocoLiveTracker 5 FPS self-test", fill="white", anchor="nw")
    root.update()
    root.lift()
    api.user.SetForegroundWindow(root.winfo_id())
    root.update()
    time.sleep(0.2)
    root.update()
    try:
        windows = [w for w in api.windows() if w["title"] == root.title()]
        if len(windows) != 1:
            raise RuntimeError("无法定位自测窗口")
        session = LiveRecognitionSession(
            api,
            windows[0]["hwnd"],
            output,
            duration=2.0,
            fps=5,
            max_buffer_frames=3,
            require_foreground=False,
        )
        session.thread.start()
        deadline = time.monotonic() + 45
        while session.thread.is_alive() and time.monotonic() < deadline:
            root.update()
            time.sleep(0.02)
        if session.thread.is_alive():
            session.stop.set()
            raise TimeoutError("实时识别自测超时")
        stats = session.snapshot()
        if stats["failure"] or stats["captured"] < 4 or stats["processed"] < 1:
            raise RuntimeError(f"实时识别自测失败：{stats}")
        remaining_pngs = list(session.folder.glob("*.png"))
        if remaining_pngs:
            raise RuntimeError(f"处理结束后仍残留原图：{remaining_pngs}")
        for required in ("battle_inferred.json", "summary.json", "session.json"):
            if not (session.folder / required).is_file():
                raise RuntimeError(f"缺少输出文件：{required}")
        output.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(
            output / "self-test.json",
            {"ok": True, "session": str(session.folder), "stats": stats},
        )
    finally:
        root.destroy()


class LiveApp:
    def __init__(self, root, api):
        import tkinter as tk
        from tkinter import filedialog, messagebox, scrolledtext, ttk

        self.tk, self.ttk, self.dialog, self.messagebox = tk, ttk, filedialog, messagebox
        self.root, self.api = root, api
        self.events = queue.SimpleQueue()
        self.session = None
        self.closing = False
        self.windows = []
        self.last_folder = None

        root.title("RocoLiveTracker · 5FPS抓屏 + 在线对局识别")
        root.geometry("720x560")
        root.minsize(660, 480)
        self.output = tk.StringVar(value=str(Path.home() / "Pictures" / "RocoLiveBattles"))
        self.duration = tk.StringVar(value="10")
        self.fps = tk.StringVar(value="5")
        self.max_buffer = tk.StringVar(value="3")
        self.status = tk.StringVar(value="选择 1920×1080 游戏窗口，按 F9 开始/停止；最多暂存近3帧，每帧做完即删原图。")

        panel = ttk.Frame(root, padding=14)
        panel.pack(fill="both", expand=True)
        panel.columnconfigure(0, weight=1)
        panel.rowconfigure(8, weight=1)

        ttk.Label(panel, text="1. 选择游戏窗口（推荐 1920×1080 客户区，不含标题栏）").grid(row=0, column=0, sticky="w")
        row = ttk.Frame(panel)
        row.grid(row=1, column=0, sticky="ew", pady=(4, 10))
        row.columnconfigure(0, weight=1)
        self.combo = ttk.Combobox(row, state="readonly")
        self.combo.grid(row=0, column=0, sticky="ew")
        ttk.Button(row, text="刷新窗口", command=self.refresh).grid(row=0, column=1, padx=(8, 0))

        ttk.Label(panel, text="2. 对局结果保存目录（仅保留 JSON 历史，不保留原图）").grid(row=2, column=0, sticky="w")
        row = ttk.Frame(panel)
        row.grid(row=3, column=0, sticky="ew", pady=(4, 10))
        row.columnconfigure(0, weight=1)
        ttk.Entry(row, textvariable=self.output).grid(row=0, column=0, sticky="ew")
        ttk.Button(row, text="选择目录", command=self.choose).grid(row=0, column=1, padx=(8, 0))

        row = ttk.Frame(panel)
        row.grid(row=4, column=0, sticky="ew", pady=(0, 10))
        for i, (label, var, a, b) in enumerate([
            ("时长(分钟)", self.duration, 1, 120),
            ("抓屏FPS", self.fps, 1, 15),
            ("最多暂存(帧)", self.max_buffer, 1, 3),
        ]):
            ttk.Label(row, text=label).grid(row=0, column=i, sticky="w", padx=(0, 18))
            ttk.Spinbox(row, from_=a, to=b, textvariable=var, width=12).grid(row=1, column=i, padx=(0, 18))

        row = ttk.Frame(panel)
        row.grid(row=5, column=0, sticky="ew", pady=(0, 8))
        self.start_button = ttk.Button(row, text="开始监控并识别 F9", command=self.toggle)
        self.start_button.pack(side="left")
        ttk.Button(row, text="打开结果目录", command=self.open_folder).pack(side="left", padx=8)

        ttk.Label(panel, textvariable=self.status, wraplength=680).grid(row=6, column=0, sticky="w", pady=(0, 8))
        ttk.Label(panel, text="实时推测对局记录：").grid(row=7, column=0, sticky="w")
        self.log = scrolledtext.ScrolledText(panel, height=12, state="disabled")
        self.log.grid(row=8, column=0, sticky="nsew", pady=(4, 0))

        self.hotkeys = Hotkeys(api, self.events)
        self.hotkeys.start()
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.refresh()
        root.after(80, self.poll)

    def _append_log(self, line):
        self.log.configure(state="normal")
        self.log.insert("end", line + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def refresh(self):
        try:
            self.windows = self.api.windows(exclude_pid=os.getpid())
            self.combo["values"] = [f"{w['title']}  [{w['area'].width}×{w['area'].height}]" for w in self.windows]
            if self.windows:
                self.combo.current(0)
        except Exception as exc:
            self.status.set(str(exc))

    def choose(self):
        folder = self.dialog.askdirectory(initialdir=self.output.get(), title="选择对局结果保存目录")
        if folder:
            self.output.set(folder)

    def busy(self):
        return self.session is not None and (self.session.thread.is_alive() or not self.session.capture_done.is_set())

    def toggle(self):
        if self.busy():
            self.session.stop.set()
            self.status.set("正在停止并处理最后几帧、写入对局 JSON……")
        else:
            self.start()

    def start(self):
        try:
            i = self.combo.current()
            if not 0 <= i < len(self.windows):
                raise ValueError("请先选择一个游戏窗口")
            hwnd = self.windows[i]["hwnd"]
            self.api.area(hwnd)
            duration = float(self.duration.get()) * 60
            fps = float(self.fps.get())
            max_buf = int(self.max_buffer.get())
            folder = Path(self.output.get()).expanduser()
            self.session = LiveRecognitionSession(
                self.api,
                hwnd,
                folder,
                duration=duration,
                fps=fps,
                max_buffer_frames=max_buf,
                events=self.events,
            )
            self.start_button.configure(text="停止监控 F9")
            self.status.set("正在加载 OCR 模型并切换到游戏……")
            self.log.configure(state="normal")
            self.log.delete("1.0", "end")
            self.log.configure(state="disabled")
            self.root.iconify()
            self.api.user.SetForegroundWindow(hwnd)
            self.root.after(350, self.session.thread.start)
        except Exception as exc:
            self.root.deiconify()
            self.messagebox.showerror("未能启动实时识别", str(exc))

    def open_folder(self):
        try:
            folder = self.last_folder or Path(self.output.get()).expanduser()
            Path(folder).mkdir(parents=True, exist_ok=True)
            os.startfile(str(folder))
        except OSError as exc:
            self.messagebox.showerror("无法打开结果目录", str(exc))

    def close(self):
        self.closing = True
        if self.session:
            self.session.stop.set()
        self.hotkeys.close()

    def poll(self):
        try:
            while True:
                name, data = self.events.get_nowait()
                if name == "hotkey" and data == 9:
                    self.toggle()
                elif name == "folder":
                    self.last_folder = Path(data)
                elif name == "turn":
                    self._append_log(f"T{data['turn']} ({data['start_time_s']:.1f}s-{data['end_time_s']:.1f}s): {data['summary']}")
                elif name == "progress":
                    self.status.set(
                        f"运行 {data['elapsed_s']}s｜{data['width']}×{data['height']}｜"
                        f"抓取{data['captured']}｜已识别{data['processed']}｜淘汰旧帧{data['dropped_oldest']}｜"
                        f"已删原图{data['deleted_raw_files']}｜回合{data['turns_inferred']}"
                    )
                elif name in ("paused", "hotkey_warning"):
                    self.status.set(data)
                elif name == "finished":
                    self.start_button.configure(text="开始监控并识别 F9")
                    self.status.set(
                        f"已结束：抓取{data['captured']}帧，识别{data['processed']}帧，"
                        f"已删原图{data['deleted_raw_files']}张，残留PNG {data['remaining_png_files']}张，"
                        f"推测{data['turns_inferred']}回合。目录：{self.last_folder}"
                    )
                    if data["failure"] and not self.closing:
                        self.root.deiconify()
                        self.messagebox.showerror("实时识别已停止", data["failure"])
        except queue.Empty:
            pass
        if self.closing and not self.busy():
            self.root.destroy()
        else:
            self.root.after(80, self.poll)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true", help="Windows构建时验证5FPS抓屏+在线识别+原图即删")
    parser.add_argument("--output", type=Path, default=Path(".cache/live_self_test"))
    args = parser.parse_args()
    try:
        api = WindowsAPI()
        if args.self_test:
            run_self_test(api, args.output)
            return
        import tkinter as tk
        root = tk.Tk()
        LiveApp(root, api)
        root.mainloop()
    except Exception as exc:
        if args.self_test:
            args.output.mkdir(parents=True, exist_ok=True)
            (args.output / "self-test-error.txt").write_text(str(exc), encoding="utf-8")
        elif sys.platform == "win32":
            from tkinter import messagebox
            messagebox.showerror("RocoLiveTracker", str(exc))
        elif sys.stderr:
            print(str(exc), file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
