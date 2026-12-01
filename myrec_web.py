"""miyaRec — HTML 화면판.

녹화 엔진(Recorder, 오디오, 단축키, 영역 선택)은 myrec.py 것을 그대로 쓰고,
화면만 ui/index.html (WebView2, pywebview)로 그린다.
영역 선택·녹화 테두리·카운트다운 같은 화면 위 오버레이는 별도 스레드의 Tk가 맡는다.
"""
import base64
import ctypes
import hashlib
import io
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from ctypes import wintypes
from datetime import datetime

import webview
from PIL import Image, ImageDraw

import myrec as M
from myrec import (APP_NAME, FFMPEG, HAS_WGC, THUMB_DIR, Border, HotkeyThread, Recorder, RegionSelector,
                   beep, find_window, fmt_size, fmt_time, list_monitors, list_windows, load_settings,
                   parse_hotkey, probe_dda_outputs, probe_encoders, run_quiet, save_settings, window_rect)

user32 = ctypes.windll.user32
UI_HTML = os.path.join(M.RES_DIR, "ui", "index.html")
TITLE = "miyaRec"
WIDTH = 600

RED, AMBER = "#ff6363", "#ffb547"


def _read_json(path):
    try:
        import json
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _vtuple(v):
    try:
        return tuple(int(x) for x in str(v).split("."))
    except ValueError:
        return (0,)


# 버전과 설치 정보. install.json이 있으면 '설치본'이고, 그 안의 source가 업데이트를 받아 올 작업 폴더다
VERSION = (_read_json(os.path.join(M.RES_DIR, "version.json")) or {}).get("version", "개발판")
INSTALL = _read_json(os.path.join(M.APP_DIR, "install.json")) or {}
ENC_DESC = {"h264_nvenc": "그래픽카드 (NVIDIA)", "h264_amf": "그래픽카드 (AMD)", "h264_qsv": "그래픽카드 (Intel)",
            "libx264": "CPU"}


def _png_uri(im):
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def set_affinity(hwnd, on=True):
    try:
        user32.SetWindowDisplayAffinity(wintypes.HWND(hwnd), 0x11 if on else 0)
    except Exception:
        pass


# ------------------------------------------------------------- Tk 오버레이 스레드
class TkHost(threading.Thread):
    """영역 선택, 녹화 테두리, 카운트다운을 그리는 보이지 않는 Tk. 모든 Tk 호출은 이 스레드에서 한다."""

    def __init__(self):
        super().__init__(daemon=True)
        self.q = queue.Queue()
        self.ready = threading.Event()
        self.root = None

    def run(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title("miyaRec overlay")

        def pump():
            try:
                while True:
                    fn, ev, box = self.q.get_nowait()
                    try:
                        box.append(fn())
                    except Exception as e:  # 오버레이 실패는 녹화에 영향을 주지 않게 한다
                        box.append(None)
                        print("overlay error:", e, file=sys.stderr)
                    if ev:
                        ev.set()
            except queue.Empty:
                pass
            self.root.after(20, pump)

        pump()
        self.ready.set()
        self.root.mainloop()

    def call(self, fn, wait=False, timeout=5):
        ev = threading.Event() if wait else None
        box = []
        self.q.put((fn, ev, box))
        if wait:
            ev.wait(timeout)
            return box[0] if box else None
        return None


# ------------------------------------------------------------------ 백엔드
class Backend:
    def __init__(self):
        self.cfg = load_settings()
        for k in ("sys_gain", "mic_gain"):
            self.cfg[k] = max(0, min(100, int(self.cfg.get(k, 100) or 0)))
        self.monitors = list_monitors()
        self.dda_map = {}
        self.encoders = ["libx264"]
        self.probed = False
        self.rec = Recorder(self)
        self.events = queue.Queue()
        self.window = None
        self.hwnd = None
        self.border = None
        self.counting = False
        self.starting = False
        self.limit_stopped = False
        self.notice = None          # {"text", "kind"} 경고·오류만 (하단 상태줄)
        self.notice_until = 0
        self.highlight_path = None
        self.highlight_until = 0
        self.recent_ver = 0
        self.thumb_jobs = set()
        self.previews = {}          # 대상별 실시간 미리보기 (data URI)
        self.preview_ver = 0
        self.update = None          # {"version", "notes", "date"} 새 버전이 있으면
        self.lock = threading.RLock()
        self.act_lock = threading.Lock()   # 시작·일시정지·재개·정지는 하나씩 차례로 (버튼 연타·단축키 겹침 방지)
        os.makedirs(THUMB_DIR, exist_ok=True)

        self.tk = TkHost()
        self.tk.start()
        self.tk.ready.wait(5)
        self.hotkeys = HotkeyThread(lambda name: self.events.put(("hotkey", name)))
        self.hotkeys.set_keys(self._hk_map())
        self.hotkeys.start()
        threading.Thread(target=self._probe, daemon=True).start()
        threading.Thread(target=self._loop, daemon=True).start()
        threading.Thread(target=self._preview_loop, daemon=True).start()
        if INSTALL.get("source"):
            threading.Thread(target=self._update_loop, daemon=True).start()

    # 엔진이 부르는 것
    def log(self, text):
        pass

    def _hk_map(self):
        return {"record": self.cfg["hk_record"], "pause": self.cfg["hk_pause"], "shot": self.cfg["hk_shot"]}

    def _probe(self):
        enc = probe_encoders()
        dims = probe_dda_outputs(len(self.monitors))
        mon_dims = [(w, h) for (_, _, w, h) in self.monitors]
        dda = {i: i for i, d in enumerate(dims) if d is not None and i < len(mon_dims) and d == mon_dims[i]}
        self.encoders, self.dda_map, self.probed = enc, dda, True

    def _notice(self, text, kind="warn", secs=6):
        self.notice = {"text": text, "kind": kind} if text else None
        self.notice_until = time.time() + secs if secs else 0

    # ------------------------------------------------------------ 주기 작업
    def _loop(self):
        while True:
            try:
                while True:
                    kind, data = self.events.get_nowait()
                    if kind == "hotkey":
                        {"record": self.toggle_record, "pause": self.pause, "shot": self.screenshot}[data]()
                    elif kind == "saved":
                        ok, msg = data
                        if ok:
                            self._mark_new(msg)
                            if self.cfg["open_after"]:
                                self.open_path(msg)
                        else:
                            self._notice("저장하지 못했어요 · " + str(msg)[:120], "error", 12)
                    elif kind == "shot":
                        if data:
                            self._mark_new(data)
                        else:
                            self._notice("캡처하지 못했어요", "error")
            except queue.Empty:
                pass
            st = self.rec.state
            # 일시정지·재개 중에는 ffmpeg가 잠깐 끝나므로, 다른 동작이 진행 중이 아닐 때만 '멈춤'으로 본다
            if st == "recording" and self.rec.proc and self.rec.proc.poll() is not None \
                    and self.act_lock.acquire(blocking=False):
                try:
                    if self.rec.state == "recording" and self.rec.proc and self.rec.proc.poll() is not None:
                        self._notice("ffmpeg가 멈춰서 지금까지 녹화한 부분을 저장해요", "warn", 10)
                        self._stop()
                finally:
                    self.act_lock.release()
            limit = int(self.cfg["time_limit_min"] or 0)
            if limit and st == "recording" and self.rec.elapsed() >= limit * 60 and not self.limit_stopped:
                self.limit_stopped = True
                self.stop()
            if self.notice and self.notice_until and time.time() > self.notice_until:
                self.notice = None
            time.sleep(0.15)

    # ------------------------------------------------------------ 업데이트
    def check_update(self):
        """작업 폴더(원본)의 version.json이 지금 버전보다 높으면 업데이트가 있는 것."""
        src = INSTALL.get("source")
        info = _read_json(os.path.join(src, "version.json")) if src else None
        new = info if info and _vtuple(info.get("version")) > _vtuple(VERSION) else None
        if new and (not self.update or self.update.get("version") != new.get("version")):
            self._flash_taskbar()
        self.update = new
        return new

    def _update_loop(self):
        time.sleep(3)
        while True:
            try:
                self.check_update()
            except Exception:
                pass
            time.sleep(300)  # 5분마다

    def _flash_taskbar(self):
        """창이 뒤에 있으면 작업표시줄 아이콘을 깜빡여 알린다."""
        if not self.hwnd or user32.GetForegroundWindow() == self.hwnd:
            return

        class FLASHWINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("hwnd", wintypes.HWND), ("dwFlags", wintypes.DWORD),
                        ("uCount", wintypes.UINT), ("dwTimeout", wintypes.DWORD)]
        fi = FLASHWINFO(ctypes.sizeof(FLASHWINFO), self.hwnd, 0x2 | 0xC, 0, 0)  # 작업표시줄, 앞으로 올 때까지
        user32.FlashWindowEx(ctypes.byref(fi))

    def _preview_loop(self):
        """세 대상(모니터/영역/창)의 지금 화면을 작은 그림으로 1.5초마다 갱신한다.
        대기 중에는 '무엇이 녹화될지'를, 녹화 중에는 '지금 녹화되는 화면'을 보여 준다."""
        from PIL import ImageGrab
        while True:
            # 녹화 중에는 화면을 찍지 않는다 (게임 등에서 순간 끊김을 만들 수 있음). 마지막 미리보기를 그대로 둔다
            if self.rec.state != "idle":
                time.sleep(0.5)
                continue
            out = {}
            try:
                mx, my, mw, mh = self.monitors[self.mon_idx()]
                rects = {"monitor": (mx, my, mw, mh)}
                if self.cfg.get("region"):
                    rects["region"] = tuple(self.cfg["region"])
                win = self.cfg.get("window")
                if win:
                    hwnd = self.rec.hwnd if self.rec.state != "idle" and self.mode() == "window" else find_window(win)
                    if hwnd:
                        r = window_rect(hwnd)
                        if r[2] > 0 and r[3] > 0 and not user32.IsIconic(wintypes.HWND(hwnd)):
                            rects["window"] = r
                for k, (x, y, w, h) in rects.items():
                    im = ImageGrab.grab(bbox=(x, y, x + w, y + h), all_screens=True).convert("RGB")
                    im.thumbnail((352, 198))
                    buf = io.BytesIO()
                    im.save(buf, "JPEG", quality=72)
                    out[k] = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
            except Exception:
                pass
            self.previews = out
            self.preview_ver += 1
            time.sleep(1.5 if self.rec.state == "idle" else 2.5)

    def _mark_new(self, path):
        self.highlight_path = path
        self.highlight_until = time.time() + 4
        self.recent_ver += 1

    # ------------------------------------------------------------ 대상
    def mode(self):
        t = self.cfg["target"]
        return "window" if t == "window" else "region" if t == "region" else "monitor"

    def mon_idx(self):
        t = self.cfg["target"]
        idx = int(t.split(":")[1]) if t.startswith("monitor:") else int(self.cfg.get("last_monitor", 0) or 0)
        return min(max(idx, 0), len(self.monitors) - 1)

    def _normalize_target(self):
        t = self.cfg["target"]
        if not (t.startswith("monitor:") or t in ("region", "window")) or \
                (t == "region" and not self.cfg.get("region")) or (t == "window" and not self.cfg.get("window")):
            self.cfg["target"] = f"monitor:{self.cfg.get('last_monitor', 0) or 0}"

    def headline(self):
        m = self.mode()
        if m == "monitor":
            return "전체 화면" + (f" · 모니터 {self.mon_idx() + 1}" if len(self.monitors) > 1 else "")
        if m == "region":
            return "영역 · {}×{}".format(*self.cfg["region"][2:])
        return "창 · " + self.cfg["window"]["title"]

    def flash(self, rect, color="#b0b3b8", ms=700):
        def show():
            b = Border(self.tk.root, rect, color)
            self.tk.root.after(ms, b.destroy)
        self.tk.call(show)

    # ------------------------------------------------------------ 녹화 동작
    def toggle_record(self):
        if self.rec.state == "idle":
            self.start_record()
        elif self.rec.state in ("recording", "paused"):
            self.stop()

    def start_record(self):
        with self.lock:
            if self.rec.state != "idle" or self.counting or self.starting:
                return
            n = int(self.cfg["countdown"] or 0)
            if n > 0:
                self.counting = True
                self.tk.call(lambda: self._countdown(n))
            else:
                threading.Thread(target=self._do_start, daemon=True).start()

    def _countdown(self, n):
        """Tk 스레드에서 실행. 화면 가운데 숫자를 1초마다 바꾼다."""
        root = self.tk.root
        if not getattr(self, "_cd", None):
            rect = self.rec.resolve_target() or self.monitors[0]
            w = tk.Toplevel(root)
            w.overrideredirect(True)
            w.attributes("-topmost", True)
            w.attributes("-transparentcolor", "#010203")
            size = 200
            cv = tk.Canvas(w, width=size, height=size, bg="#010203", highlightthickness=0)
            cv.pack()
            cv.create_oval(4, 4, size - 4, size - 4, fill="#161619", outline="#3a3a40", width=2)
            txt = cv.create_text(size // 2, size // 2 - 6, fill="#ffffff", font=(M.UI_FONT, 72, "bold"))
            cv.create_text(size // 2, size - 46, fill="#a0a3a8", text="녹화 준비", font=(M.UI_FONT, 12))
            w.update_idletasks()
            set_affinity(int(w.wm_frame(), 16))
            x, y, rw, rh = rect
            w.geometry(f"+{x + rw // 2 - size // 2}+{y + rh // 2 - size // 2}")
            self._cd = (w, cv, txt)
        w, cv, txt = self._cd
        if n <= 0:
            w.destroy()
            self._cd = None
            self.counting = False
            threading.Thread(target=self._do_start, daemon=True).start()
            return
        cv.itemconfigure(txt, text=str(n))
        root.after(1000, lambda: self._countdown(n - 1))

    def _do_start(self):
        self._notice(None)
        self.starting = True
        try:
            # 장치 확인(GPU 캡처·인코더)이 끝나기 전에 누르면 느린 방식으로 떨어지므로 잠깐 기다린다
            t_end = time.time() + 8
            while not self.probed and time.time() < t_end:
                time.sleep(0.05)
            with self.act_lock:
                err = self.rec.start()
        finally:
            self.starting = False
        if err:
            lines = [l.strip() for l in str(err).splitlines() if l.strip() and "시작하지 못했" not in l]
            cause = lines[-1][:110] if lines else ""
            self._notice("녹화를 시작하지 못했어요" + (f" · {cause}" if cause else "") + " · 설정 › 비디오에서 캡처 방식을 바꿔 보세요",
                         "error", 10)
            return
        if self.cfg["beep"]:
            threading.Thread(target=beep, args=("start",), daemon=True).start()
        if self.cfg["target"] == "region":
            self.border = self.tk.call(lambda: Border(self.tk.root, self.rec.rect, RED), wait=True)
        self.limit_stopped = False

    def pause(self):
        with self.act_lock:
            self._pause()

    def _pause(self):
        if self.rec.state not in ("recording", "paused"):
            return
        err = self.rec.pause()
        if err:
            self._notice(str(err)[:140], "error")
        if self.border:
            b, color = self.border, AMBER if self.rec.state == "paused" else RED
            self.tk.call(lambda: b.set_color(color))

    def stop(self):
        with self.act_lock:
            self._stop()

    def _stop(self):
        if self.rec.state not in ("recording", "paused"):
            return
        if self.border:
            b, self.border = self.border, None
            self.tk.call(b.destroy)
        if self.cfg["beep"]:
            threading.Thread(target=beep, args=("stop",), daemon=True).start()
        self.rec.stop(lambda ok, msg: self.events.put(("saved", (ok, msg))))

    def screenshot(self):
        os.makedirs(self.cfg["out_dir"], exist_ok=True)
        path = os.path.join(self.cfg["out_dir"], f"miyaRec {datetime.now():%Y-%m-%d %H-%M-%S-%f}"[:-3] + ".png")
        mouse = "1" if self.cfg["cursor"] else "0"
        hwnd = None
        if self.cfg["target"] == "window":
            hwnd = self.rec.hwnd if self.rec.state != "idle" else find_window(self.cfg.get("window"))
            if not hwnd:
                self._notice("캡처하지 못했어요 · 창을 찾을 수 없어요", "error")
                return
        if hwnd and HAS_WGC:
            args = [FFMPEG, "-hide_banner", "-y", "-f", "lavfi", "-i",
                    f"gfxcapture=hwnd={hwnd}:capture_cursor={mouse}:display_border=0",
                    "-vf", "hwdownload,format=bgra", "-frames:v", "1", path]
        elif hwnd:
            args = [FFMPEG, "-hide_banner", "-y", "-f", "gdigrab", "-draw_mouse", mouse,
                    "-i", f"hwnd={hwnd}", "-frames:v", "1", path]
        else:
            rect = (self.rec.rect if self.rec.state != "idle" and self.rec.rect else None) \
                or self.rec.resolve_target()
            x, y, w, h = rect
            args = [FFMPEG, "-hide_banner", "-y", "-f", "gdigrab", "-draw_mouse", mouse,
                    "-offset_x", str(x), "-offset_y", str(y), "-video_size", f"{w}x{h}",
                    "-i", "desktop", "-frames:v", "1", path]

        def work():
            p = run_quiet(args)
            self.events.put(("shot", path if p.returncode == 0 else None))

        threading.Thread(target=work, daemon=True).start()
        if self.cfg["beep"]:
            threading.Thread(target=beep, args=("start",), daemon=True).start()

    def levels(self):
        mixer = self.rec.mixer
        if not mixer or self.rec.state != "recording":
            return {}
        srcs, out, i = mixer.sources, {}, 0
        if self.cfg["sys_audio"] and i < len(srcs):
            out["sys_audio"] = round(min(1.0, srcs[i].level * 4), 3)
            i += 1
        if self.cfg["mic_audio"] and i < len(srcs):
            out["mic_audio"] = round(min(1.0, srcs[i].level * 4), 3)
        return out

    # ------------------------------------------------------------ 파일
    def open_path(self, p):
        try:
            if not os.path.splitext(p)[1]:
                os.makedirs(p, exist_ok=True)
            os.startfile(p)
        except Exception as e:
            self._notice(f"열지 못했어요 · {e}", "error")

    def reveal(self, p):
        try:
            subprocess.Popen(["explorer", "/select,", os.path.normpath(p)])
        except Exception:
            self.open_path(os.path.dirname(p))

    def thumb(self, path):
        """64×36 썸네일(2배 해상도) data URI. 없으면 백그라운드로 만들고 None."""
        try:
            key = hashlib.md5(f"{path}|{os.path.getmtime(path)}".encode()).hexdigest()
        except OSError:
            return None, None
        tp = os.path.join(THUMB_DIR, key + "_w.png")
        dp = os.path.join(THUMB_DIR, key + ".dur")
        if os.path.exists(tp):
            dur = None
            try:
                dur = float(open(dp).read()) if os.path.exists(dp) else None
            except Exception:
                pass
            with open(tp, "rb") as f:
                return "data:image/png;base64," + base64.b64encode(f.read()).decode(), dur
        if key not in self.thumb_jobs:
            self.thumb_jobs.add(key)

            def work():
                try:
                    W, H = 144, 80
                    if path.lower().endswith(".png"):
                        src = Image.open(path).convert("RGB")
                    else:
                        raw = os.path.join(THUMB_DIR, key + "_raw.png")
                        p = run_quiet([FFMPEG, "-hide_banner", "-y", "-ss", "0.5", "-i", path, "-frames:v", "1",
                                       "-vf", "scale=320:-2", raw], 30)
                        src = Image.open(raw).convert("RGB")
                        os.remove(raw)
                        m = re.search(r"Duration: (\d+):(\d+):(\d+\.\d+)", p.stderr or "")
                        if m:
                            sec = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
                            open(dp, "w").write(str(sec))
                    src.thumbnail((W, H))
                    im = Image.new("RGB", (W, H), (30, 30, 34))
                    im.paste(src, ((W - src.width) // 2, (H - src.height) // 2))
                    im.save(tp)
                except Exception:
                    pass
                self.recent_ver += 1

            threading.Thread(target=work, daemon=True).start()
        return None, None


# ------------------------------------------------------------------ JS API
class Api:
    """index.html에서 window.pywebview.api.* 로 부르는 함수들. 반환값은 JSON으로 간다."""

    def __init__(self, b):
        self._b = b

    # 상태 ---------------------------------------------------------
    def poll(self):
        b = self._b
        b._normalize_target()
        st = b.rec.state
        rect = b.rec.rect if st != "idle" and b.rec.rect else b.rec.resolve_target()
        cfg = b.cfg
        win = cfg.get("window") or None
        return {
            "state": st, "counting": b.counting, "starting": b.starting,
            "elapsed": fmt_time(b.rec.elapsed()) if st != "idle" else "00:00:00",
            "size": fmt_size(b.rec.current_size()) if st in ("recording", "paused") and b.rec.current_size() else "",
            "mode": b.mode(), "headline": b.headline(),
            "monitors": len(b.monitors), "mon_idx": b.mon_idx(),
            "mon_res": [f"{m[2]}×{m[3]}" for m in b.monitors],
            "region": cfg.get("region"), "window": {"title": win["title"], "exe": win["exe"]} if win else None,
            "window_missing": b.mode() == "window" and rect is None,
            "res": f"{rect[2]}×{rect[3]}" if rect else "",
            "fps": cfg["fps"], "quality": cfg["quality"],
            "cfg": {k: cfg[k] for k in ("sys_audio", "mic_audio", "cursor", "hk_record", "hk_pause", "hk_shot",
                                        "fps", "quality", "encoder", "capture", "countdown", "time_limit_min",
                                        "exclude_self", "beep", "open_after", "sys_gain", "mic_gain", "out_dir")},
            "levels": b.levels(),
            "probed": b.probed,
            "enc_desc": ("지금: " + ENC_DESC.get(b.rec.pick_encoder(), "CPU")) if b.probed else "장치를 확인하는 중…",
            "hk_failed": b.hotkeys.failed,
            "notice": b.notice,
            "recent_ver": b.recent_ver,
            "has_wgc": HAS_WGC,
            "preview_ver": b.preview_ver,
            "version": VERSION, "installed": bool(INSTALL.get("source")), "update": b.update,
            "frozen": bool(M.FROZEN),
            "rec_file": os.path.basename(b.rec.final_path) if st != "idle" and b.rec.final_path else "",
            "free": self._free(),
        }

    def _free(self):
        try:
            import shutil
            return fmt_size(shutil.disk_usage(self._b.cfg["out_dir"]).free)
        except Exception:
            return ""

    def previews(self):
        return self._b.previews

    def check_update(self):
        return self._b.check_update()

    def apply_update(self):
        """업데이트 도우미를 띄우고 앱을 닫는다. 도우미가 파일을 바꾼 뒤 앱을 다시 켠다."""
        b = self._b
        if b.rec.state != "idle":
            return "busy"
        if not (INSTALL.get("source") and b.update):
            return "none"
        import updater
        save_settings(b.cfg)
        subprocess.Popen([updater.pythonw(), os.path.join(M.APP_DIR, "updater.py"), INSTALL["source"], M.APP_DIR,
                          str(os.getpid())], cwd=M.APP_DIR, creationflags=0x00000008)
        threading.Timer(0.4, b.window.destroy).start()
        return "ok"

    def recent(self):
        b = self._b
        try:
            d = b.cfg["out_dir"]
            items = [os.path.join(d, f) for f in os.listdir(d) if f.lower().endswith((".mp4", ".png"))]
            items.sort(key=os.path.getmtime, reverse=True)
        except Exception:
            items = []
        now = datetime.now()
        out = []
        for p in items[:3]:
            mt = datetime.fromtimestamp(os.path.getmtime(p))
            h12 = mt.hour % 12 or 12
            when = f"{'오전' if mt.hour < 12 else '오후'} {h12}:{mt.minute:02d}"
            if mt.date() != now.date():
                when = f"{mt.month}/{mt.day} " + when
            uri, dur = b.thumb(p)
            out.append({
                "path": p, "kind": "shot" if p.lower().endswith(".png") else "video",
                "title": ("스크린샷" if p.lower().endswith(".png") else "녹화") + " · " + when,
                "dur": f"{int(dur // 60)}:{int(dur % 60):02d}" if dur else "",
                "size": fmt_size(os.path.getsize(p)), "thumb": uri,
                "new": p == b.highlight_path and time.time() < b.highlight_until,
            })
        return {"items": out, "total": len(items)}

    # 설정 ---------------------------------------------------------
    def set_cfg(self, key, value):
        b = self._b
        allowed = {"sys_audio", "mic_audio", "cursor", "fps", "quality", "encoder", "capture", "countdown",
                   "time_limit_min", "exclude_self", "beep", "open_after", "sys_gain", "mic_gain", "mic_id"}
        if key not in allowed:
            return False
        if b.rec.state != "idle" and key in ("sys_audio", "mic_audio", "cursor"):
            return False
        if key in ("fps", "countdown", "time_limit_min", "sys_gain", "mic_gain"):
            value = int(value)
        if key in ("sys_gain", "mic_gain"):
            value = max(0, min(100, value))
        b.cfg[key] = value
        save_settings(b.cfg)
        if key == "exclude_self" and b.hwnd:
            set_affinity(b.hwnd, bool(value))
        return True

    def set_hotkey(self, key, value):
        b = self._b
        if key not in ("hk_record", "hk_pause", "hk_shot"):
            return {"ok": False}
        if value and parse_hotkey(value) is None:
            return {"ok": False}
        b.cfg[key] = value
        save_settings(b.cfg)
        b.hotkeys.set_keys(b._hk_map())
        time.sleep(0.3)
        if not b.hotkeys.failed and b.notice and "단축키" in b.notice["text"]:
            b._notice(None)
        return {"ok": True, "failed": b.hotkeys.failed}

    def suspend_hotkeys(self, on):
        """단축키 입력 칸이 키를 받는 동안 전역 단축키를 잠시 끈다 (F9를 눌러도 녹화가 시작되지 않게)."""
        b = self._b
        b.hotkeys.set_keys({} if on else b._hk_map())

    def mics(self):
        names = [{"name": "기본 장치", "id": ""}]
        try:
            import soundcard as sc
            names += [{"name": m.name, "id": m.id} for m in sc.all_microphones()]
        except Exception:
            pass
        return {"items": names, "current": self._b.cfg.get("mic_id", "")}

    def browse_dir(self):
        b = self._b
        kind = webview.FileDialog.FOLDER if hasattr(webview, "FileDialog") else webview.FOLDER_DIALOG
        r = b.window.create_file_dialog(kind, directory=b.cfg["out_dir"])
        if r:
            b.cfg["out_dir"] = os.path.normpath(r[0] if isinstance(r, (list, tuple)) else r)
            save_settings(b.cfg)
            b.recent_ver += 1
        return b.cfg["out_dir"]

    # 대상 ---------------------------------------------------------
    def pick_monitor(self, i):
        b = self._b
        if b.rec.state != "idle":
            return
        i = int(i)
        b.cfg["target"] = f"monitor:{i}"
        b.cfg["last_monitor"] = i
        save_settings(b.cfg)
        b.flash(b.monitors[i])

    def set_mode(self, mode):
        """대상 탭을 눌렀을 때. 영역/창은 처음이면 고르는 화면을 연다 (JS가 반환값을 보고 처리)."""
        b = self._b
        if b.rec.state != "idle":
            return "busy"
        if mode == "monitor":
            b.cfg["target"] = f"monitor:{b.mon_idx()}"
        elif mode == "region":
            if not b.cfg.get("region"):
                return "pick"
            b.cfg["target"] = "region"
        elif mode == "window":
            if not (b.cfg.get("window") and find_window(b.cfg["window"])):
                return "pick"
            b.cfg["target"] = "window"
        save_settings(b.cfg)
        return "ok"

    def select_region(self):
        b = self._b
        if b.rec.state != "idle":
            return
        b.window.hide()

        def done(rect):
            if rect:
                b.cfg["region"] = list(rect)
                b.cfg["target"] = "region"
                save_settings(b.cfg)
            b.window.show()
            if rect:
                b.flash(rect)

        time.sleep(0.15)
        b.tk.call(lambda: RegionSelector(b.tk.root, done))

    def windows(self):
        b = self._b
        out, by_exe, raw = [], {}, []
        for w in list_windows():
            if w["title"] == TITLE or (w["title"].startswith(("miyaRec", "MyRec")) and "python" in w["exe"].lower()):
                continue
            _, _, ww, wh = window_rect(w["hwnd"])
            if ww >= 200 and wh >= 150:
                img = M.exe_icon(w["hwnd"], 20)
                pil = getattr(img, "_light_image", None) if img else None
                uri = _png_uri(pil.resize((40, 40), Image.LANCZOS)) if pil else None
                if uri:
                    by_exe.setdefault(w["exe"], uri)
                raw.append((w, ww, wh, uri))
        for w, ww, wh, uri in raw:
            title, base = w["title"], w["exe"].lower().replace(".exe", "")
            if " - " in title:
                head, tail = title.rsplit(" - ", 1)
                t2 = tail.lower().replace(" ", "")
                if head and (t2.startswith(base[:5]) or base.startswith(t2[:5])):
                    title = head
            exe = w["exe"].replace(".exe", "")
            out.append({"hwnd": w["hwnd"], "title": title, "full": w["title"], "exe": exe[:1].upper() + exe[1:],
                        "size": f"{ww}×{wh}", "icon": uri or by_exe.get(w["exe"])})
        cur = (b.cfg.get("window") or {}).get("hwnd")
        return {"items": out, "current": cur, "has_wgc": HAS_WGC}

    def choose_window(self, hwnd):
        b = self._b
        for w in list_windows():
            if w["hwnd"] == int(hwnd):
                b.cfg["window"] = {"title": w["title"], "exe": w["exe"], "hwnd": w["hwnd"]}
                b.cfg["target"] = "window"
                save_settings(b.cfg)
                rect = window_rect(w["hwnd"])
                if rect[2] > 0 and rect[3] > 0:
                    b.flash(rect)
                return True
        return False

    # 동작 ---------------------------------------------------------
    def toggle_record(self):
        self._b.toggle_record()

    def pause(self):
        self._b.pause()

    def screenshot(self):
        self._b.screenshot()

    def open_path(self, p):
        self._b.open_path(p)

    def reveal(self, p):
        self._b.reveal(p)

    def open_folder(self):
        self._b.open_path(self._b.cfg["out_dir"])

    def fit(self, h):
        """화면 내용 높이에 창 높이를 맞춘다 (빈 공간 없음)."""
        b = self._b
        try:
            h = int(h)
            if b.window and abs(h - getattr(b, "_last_h", 0)) > 1:
                b._last_h = h
                b.window.resize(WIDTH, h + 39)  # 제목 표시줄
        except Exception:
            pass

    def close_dialog_ok(self):
        return True


# ------------------------------------------------------------------ 창 꾸미기
def style_native(b):
    """WebView2 창: 제목 표시줄 색을 본문과 맞추고, 아이콘을 넣고, 녹화 영상에서 숨긴다."""
    for _ in range(50):
        hwnd = user32.FindWindowW(None, TITLE)
        if hwnd:
            break
        time.sleep(0.1)
    if not hwnd:
        return
    b.hwnd = hwnd
    try:
        dark = ctypes.c_int(1)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(wintypes.HWND(hwnd), 20, ctypes.byref(dark), 4)
        for attr, color in ((35, "#0f0f11"), (36, "#b0b3b8"), (34, "#0f0f11")):
            h = color.lstrip("#")
            ref = ctypes.c_int(int(h[4:6] + h[2:4] + h[0:2], 16))
            ctypes.windll.dwmapi.DwmSetWindowAttribute(wintypes.HWND(hwnd), attr, ctypes.byref(ref), 4)
        ico = M.make_app_ico()
        # 작업표시줄·Alt+Tab(큰 아이콘)과 제목 표시줄(작은 아이콘). 화면 배율에 맞는 크기를 고른다
        dpi = user32.GetDpiForWindow(wintypes.HWND(hwnd)) or 96
        big, small = max(32, round(32 * dpi / 96)), max(16, round(16 * dpi / 96))
        user32.LoadImageW.restype = wintypes.HANDLE
        for size, which in ((big, 1), (small, 0)):
            hicon = user32.LoadImageW(None, ico, 1, size, size, 0x10)
            if hicon:
                user32.SendMessageW(wintypes.HWND(hwnd), 0x80, which, wintypes.HANDLE(hicon))
                # 창 클래스 아이콘도 바꿔야 작업표시줄이 기본(python) 아이콘으로 되돌아가지 않는다
                user32.SetClassLongPtrW(wintypes.HWND(hwnd), -14 if which else -34, wintypes.HANDLE(hicon))
    except Exception:
        pass
    set_affinity(hwnd, bool(b.cfg["exclude_self"]))


def main(debug=False, on_ready=None, backend=None):
    try:  # 작업표시줄에서 python이 아니라 miyaRec(고양이 아이콘)으로 보이게 한다. 창을 만들기 전에 해야 함
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(M.APP_ID)
    except Exception:
        pass
    b = backend or Backend()
    api = Api(b)
    b.window = webview.create_window(TITLE, UI_HTML, js_api=api, width=WIDTH, height=720, resizable=False,
                                     background_color="#0f0f11", min_size=(WIDTH, 400))

    def closing():
        # 카운트다운·시작 중에 닫으면 시작이 끝나기를 기다렸다가 정지한다 (안 그러면 임시 파일만 남고 녹화를 잃는다)
        t_end = time.time() + 20
        while (b.counting or b.starting) and time.time() < t_end:
            time.sleep(0.05)
        with b.act_lock:
            if b.rec.state in ("recording", "paused"):
                done = threading.Event()
                if b.border:
                    brd, b.border = b.border, None
                    b.tk.call(brd.destroy)
                b.rec.stop(lambda ok, msg: done.set())
                done.wait(120)
            elif b.rec.state == "saving":
                while b.rec.state == "saving" and time.time() < t_end + 120:
                    time.sleep(0.1)
        save_settings(b.cfg)

    b.window.events.closing += closing
    def ready():
        style_native(b)
        if on_ready:
            on_ready(b)

    webview.start(ready, debug=debug, private_mode=True)


if __name__ == "__main__":
    main("--debug" in sys.argv)
