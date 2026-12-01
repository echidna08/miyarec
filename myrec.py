# -*- coding: utf-8 -*-
"""miyaRec - 개인용 화면 녹화 프로그램 (Windows)

- 화면 캡처: Desktop Duplication(ddagrab, GPU) → 실패 시 GDI(gdigrab)
- 인코딩: NVENC / AMF / QSV 하드웨어 H.264 → 없으면 libx264
- 오디오: 시스템 소리(WASAPI 루프백) + 마이크, 실시간 믹싱 후 ffmpeg로 전달
- 전체 화면(모니터별) / 드래그 영역 녹화, 일시정지, 이미지 캡처, 전역 단축키
"""
import ctypes
import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from collections import deque
from ctypes import wintypes
from datetime import datetime
from tkinter import filedialog, messagebox, ttk

# DPI 인식은 Tk 생성 전에 설정해야 좌표가 실제 픽셀과 일치한다
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

import numpy as np
import warnings

warnings.filterwarnings("ignore", message="data discontinuity")

APP_NAME = "miyaRec"
APP_ID = "miyaRec.ScreenRecorder"  # 작업표시줄이 python 아이콘이 아니라 miyaRec 아이콘으로 묶이게 하는 ID
FROZEN = getattr(sys, "frozen", False)  # setup.exe로 설치한 실행 파일판(PyInstaller)
# 설정·로그·ffmpeg.exe가 있는 곳 (실행 파일판은 miyaRec.exe 옆)
APP_DIR = os.path.dirname(sys.executable) if FROZEN else os.path.dirname(os.path.abspath(__file__))
# 화면(ui)·버전 파일이 들어 있는 곳 (실행 파일판은 묶음 안의 _internal)
RES_DIR = getattr(sys, "_MEIPASS", APP_DIR)
SETTINGS_PATH = os.path.join(APP_DIR, "settings.json")
LOG_DIR = os.path.join(APP_DIR, "logs")
os.makedirs(LOG_DIR, exist_ok=True)
NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW
SR = 48000  # 오디오 샘플레이트
UI_FONT = "Segoe UI"  # App 시작 시 설치된 글꼴로 바뀜 (Pretendard 우선)

user32 = ctypes.windll.user32
user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]


# ----------------------------------------------------------------- ffmpeg 찾기
def _ffmpeg_candidates():
    import glob
    from shutil import which
    cands = [os.path.join(APP_DIR, "ffmpeg.exe")]
    winget = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Microsoft", "WinGet", "Packages")
    cands += sorted(glob.glob(os.path.join(winget, "*FFmpeg*", "*", "bin", "ffmpeg.exe")), reverse=True)
    cands.append(which("ffmpeg"))
    try:
        import imageio_ffmpeg
        cands.append(imageio_ffmpeg.get_ffmpeg_exe())
    except Exception:
        pass
    seen, out = set(), []
    for c in cands:
        if c and os.path.exists(c) and os.path.normcase(c) not in seen:
            seen.add(os.path.normcase(c))
            out.append(c)
    return out


def find_ffmpeg():
    """창 녹화(gfxcapture 필터, ffmpeg 8 이상)를 지원하는 ffmpeg를 우선 고른다."""
    cands = _ffmpeg_candidates()
    for c in cands:
        try:
            p = subprocess.run([c, "-hide_banner", "-filters"], capture_output=True, text=True,
                               errors="replace", timeout=10, creationflags=0x08000000)
            if "gfxcapture" in p.stdout:
                return c, True
        except Exception:
            pass
    return (cands[0] if cands else None), False


FFMPEG, HAS_WGC = find_ffmpeg()


def _ffmpeg_major():
    try:
        p = subprocess.run([FFMPEG, "-version"], capture_output=True, text=True, errors="replace",
                           timeout=10, creationflags=0x08000000)
        import re
        m = re.search(r"ffmpeg version n?(\d+)\.", p.stdout)
        return int(m.group(1)) if m else 7
    except Exception:
        return 7


FF_MAJOR = _ffmpeg_major() if FFMPEG else 7


def TQ(n):
    """입력 큐 크기 옵션. ffmpeg 8부터는 입력 옵션이 아니라서 넣으면 오류가 난다."""
    return ["-thread_queue_size", n] if FF_MAJOR < 8 else []


def run_quiet(args, timeout=20):
    return subprocess.run(args, capture_output=True, text=True, errors="replace",
                          timeout=timeout, creationflags=NO_WINDOW)


# --------------------------------------------------------------------- 설정
DEFAULTS = {
    "out_dir": os.path.join(os.path.expanduser("~"), "Videos", "miyaRec"),
    "fps": 60,
    "quality": "보통",          # 높음 / 보통 / 낮음
    "encoder": "자동",          # 자동 / NVIDIA / AMD / Intel / CPU
    "capture": "자동",          # 자동 / GPU(ddagrab) / GDI
    "cursor": True,
    "sys_audio": True,
    "mic_audio": False,
    "mic_id": "",
    "sys_gain": 100,
    "mic_gain": 100,
    "countdown": 0,
    "time_limit_min": 0,
    "exclude_self": True,
    "beep": True,
    "open_after": False,
    "hk_record": "F9",
    "hk_pause": "Shift+F9",
    "hk_shot": "F10",
    "target": "monitor:0",
    "region": None,
    "window": None,
}


def load_settings():
    s = dict(DEFAULTS)
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            s.update(json.load(f))
    except Exception:
        pass
    return s


def save_settings(s):
    try:
        with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


# ------------------------------------------------------------------ 모니터
def list_monitors():
    mons = []
    proc = ctypes.WINFUNCTYPE(ctypes.c_int, wintypes.HMONITOR, wintypes.HDC,
                              ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)

    def cb(h, hdc, rc, lp):
        r = rc.contents
        mons.append((r.left, r.top, r.right - r.left, r.bottom - r.top))
        return 1

    user32.EnumDisplayMonitors(0, 0, proc(cb), 0)
    return mons


# ------------------------------------------------------------------ 창 목록
def _exe_of_pid(pid):
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(1024)
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
        return ""
    finally:
        k32.CloseHandle(h)


def _is_cloaked(hwnd):
    val = ctypes.c_int(0)
    try:
        ctypes.windll.dwmapi.DwmGetWindowAttribute(wintypes.HWND(hwnd), 14, ctypes.byref(val), 4)
    except Exception:
        return False
    return val.value != 0


def window_rect(hwnd):
    r = wintypes.RECT()
    # 그림자를 뺀 실제 창 영역 (DWMWA_EXTENDED_FRAME_BOUNDS = 9)
    if ctypes.windll.dwmapi.DwmGetWindowAttribute(wintypes.HWND(hwnd), 9, ctypes.byref(r), ctypes.sizeof(r)) != 0:
        user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(r))
    return r.left, r.top, r.right - r.left, r.bottom - r.top


def list_windows():
    """녹화할 수 있는 최상위 창 목록: [{hwnd, title, exe}]"""
    me = os.getpid()
    wins = []
    proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, lp):
        if not user32.IsWindowVisible(hwnd) or _is_cloaked(hwnd):
            return True
        if user32.GetWindowLongW(hwnd, -20) & 0x80:  # WS_EX_TOOLWINDOW
            return True
        if user32.GetWindow(hwnd, 4):  # GW_OWNER: 소유된 팝업 제외
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if n == 0:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == me:
            return True
        x, y, w, h = window_rect(hwnd)
        if w < 50 or h < 50:
            return True
        wins.append({"hwnd": int(hwnd), "title": buf.value, "exe": _exe_of_pid(pid.value)})
        return True

    user32.EnumWindows(proc(cb), 0)
    return wins


def find_window(info):
    """저장된 {title, exe}로 지금 떠 있는 창을 찾는다. 제목이 바뀌었으면 같은 exe의 창으로."""
    if not info:
        return None
    hwnd = info.get("hwnd")
    if hwnd and user32.IsWindow(wintypes.HWND(hwnd)) and user32.IsWindowVisible(wintypes.HWND(hwnd)):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        if _exe_of_pid(pid.value) == info.get("exe"):
            return hwnd
    wins = list_windows()
    for w in wins:
        if w["exe"] == info.get("exe") and w["title"] == info.get("title"):
            return w["hwnd"]
    for w in wins:
        if w["exe"] and w["exe"] == info.get("exe"):
            return w["hwnd"]
    return None


def virtual_screen():
    return (user32.GetSystemMetrics(76), user32.GetSystemMetrics(77),
            user32.GetSystemMetrics(78), user32.GetSystemMetrics(79))


def probe_dda_outputs(count):
    """ddagrab output_idx별 해상도를 조사한다. 실패한 인덱스는 None."""
    res = []
    for i in range(count):
        try:
            p = run_quiet([FFMPEG, "-hide_banner", "-v", "verbose", "-f", "lavfi", "-i",
                           f"ddagrab=output_idx={i}", "-frames:v", "1", "-f", "null", "-"], 15)
            dim = None
            for line in p.stderr.splitlines():
                if "Opened dxgi output" in line and "dimensions" in line:
                    w, h = line.rsplit(" ", 1)[1].split("x")
                    dim = (int(w), int(h))
            res.append(dim)
        except Exception:
            res.append(None)
    return res


def probe_encoders():
    ok = []
    for name in ("h264_nvenc", "h264_amf", "h264_qsv"):
        try:
            p = run_quiet([FFMPEG, "-hide_banner", "-f", "lavfi", "-i", "color=black:s=320x240:r=30",
                           "-frames:v", "5", "-pix_fmt", "nv12", "-c:v", name, "-f", "null", "-"], 15)
            if p.returncode == 0:
                ok.append(name)
        except Exception:
            pass
    ok.append("libx264")
    return ok


# --------------------------------------------------------------- 오디오 믹서
class AudioSource:
    """장치 하나를 별도 스레드로 녹음해 버퍼에 쌓는다."""

    def __init__(self, mic, gain, keep_alive_speaker=None):
        self.mic = mic
        self.gain = gain
        self.speaker = keep_alive_speaker
        self.buf = deque()
        self.count = 0
        self.lock = threading.Lock()
        self.running = False
        self.error = None
        self.level = 0.0

    def start(self):
        self.running = True
        threading.Thread(target=self._rec, daemon=True).start()
        if self.speaker is not None:
            threading.Thread(target=self._silence, daemon=True).start()

    def stop(self):
        self.running = False

    def _rec(self):
        ctypes.windll.ole32.CoInitializeEx(None, 0)
        try:
            with self.mic.recorder(samplerate=SR, blocksize=480) as r:
                while self.running:
                    d = r.record(numframes=480)
                    if d.ndim == 1:
                        d = d[:, None]
                    if d.shape[1] == 1:
                        d = np.repeat(d, 2, axis=1)
                    elif d.shape[1] > 2:
                        d = d[:, :2]
                    d = d.astype(np.float32) * self.gain
                    self.level = float(np.abs(d).max()) if len(d) else 0.0
                    with self.lock:
                        self.buf.append(d)
                        self.count += len(d)
                        # 클럭 드리프트 보정: 0.6초 이상 밀리면 오래된 데이터 버림 (믹서의 지연 완충 250ms보다 넉넉하게)
                        while self.count > int(SR * 0.6) and len(self.buf) > 1:
                            self.count -= len(self.buf.popleft())
        except Exception as e:
            self.error = str(e)

    def _silence(self):
        # 루프백은 아무 소리도 재생되지 않으면 데이터를 주지 않으므로 무음을 계속 재생한다
        ctypes.windll.ole32.CoInitializeEx(None, 0)
        try:
            z = np.zeros((4800, 2), dtype=np.float32)
            with self.speaker.player(samplerate=SR, channels=2) as p:
                while self.running:
                    p.play(z)
        except Exception:
            pass

    def pull(self, n):
        out = np.zeros((n, 2), dtype=np.float32)
        got = 0
        with self.lock:
            while got < n and self.buf:
                blk = self.buf[0]
                take = min(n - got, len(blk))
                out[got:got + take] = blk[:take]
                got += take
                if take == len(blk):
                    self.buf.popleft()
                else:
                    self.buf[0] = blk[take:]
                self.count -= take
        return out


class AudioMixer:
    """벽시계 기준으로 정확히 48kHz PCM을 만들어 sink(bytes)로 보낸다."""

    def __init__(self, sources, sink, pad_sec=0.0):
        self.sources = sources
        self.sink = sink
        self.pad = int(pad_sec * SR)
        self.running = False
        self.thread = None

    def start(self):
        for s in self.sources:
            s.start()
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        try:
            if self.pad:
                self.sink(b"\0" * (self.pad * 4))
        except Exception:
            return
        t0 = time.perf_counter()
        written = 0
        # 지연 완충: 장치 스레드가 잠깐 밀려도(GIL·화면 캡처 등) 버퍼가 비지 않도록 250ms 늦게 따라간다.
        # 샘플 수는 벽시계와 똑같이 유지되므로 영상과의 싱크는 바뀌지 않는다 (끝의 250ms만 apad로 채워짐).
        lag = int(SR * 0.25)
        while self.running:
            time.sleep(0.01)
            target = int((time.perf_counter() - t0) * SR) - lag
            n = target - written
            if n <= 0:
                continue
            mix = np.zeros((n, 2), dtype=np.float32)
            for s in self.sources:
                mix += s.pull(n)
            pcm = (np.clip(mix, -1.0, 1.0) * 32767).astype("<i2").tobytes()
            try:
                self.sink(pcm)
            except Exception:
                break
            written = target

    def stop(self):
        self.running = False
        if self.thread:
            self.thread.join(timeout=2)
        for s in self.sources:
            s.stop()


def build_audio_sources(cfg):
    import soundcard as sc
    srcs = []
    if cfg["sys_audio"]:
        spk = sc.default_speaker()
        loop = sc.get_microphone(id=str(spk.name), include_loopback=True)
        srcs.append(AudioSource(loop, cfg["sys_gain"] / 100.0, keep_alive_speaker=spk))
    if cfg["mic_audio"]:
        mic = None
        if cfg["mic_id"]:
            try:
                mic = sc.get_microphone(id=cfg["mic_id"])
            except Exception:
                mic = None
        mic = mic or sc.default_microphone()
        srcs.append(AudioSource(mic, cfg["mic_gain"] / 100.0))
    return srcs


def free_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def connect_retry(port, proc, timeout=6.0):
    import socket
    end = time.time() + timeout
    while time.time() < end and proc.poll() is None:
        try:
            s = socket.create_connection(("127.0.0.1", port), timeout=0.5)
            s.settimeout(3)
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            return s
        except OSError:
            time.sleep(0.03)
    return None


# ------------------------------------------------------------------ 녹화기
QUALITY = {
    "h264_nvenc": {"높음": 20, "보통": 25, "낮음": 30},
    "h264_amf": {"높음": 20, "보통": 25, "낮음": 30},
    "h264_qsv": {"높음": 20, "보통": 25, "낮음": 30},
    "libx264": {"높음": 19, "보통": 23, "낮음": 28},
}
ENCODER_NAMES = {"NVIDIA": "h264_nvenc", "AMD": "h264_amf", "Intel": "h264_qsv", "CPU": "libx264"}


class Recorder:
    def __init__(self, app):
        self.app = app
        self.state = "idle"       # idle / recording / paused / saving
        self.segments = []
        self.proc = None
        self.mixer = None
        self.stderr_tail = deque(maxlen=60)
        self.elapsed_before = 0.0
        self.seg_start = 0.0
        self.final_path = None
        self.tmp_dir = None
        self.rect = None
        self.monitor_idx = None
        self.hwnd = None
        self.video_open_t = None
        self.sock = None
        self.lock = threading.Lock()

    # 녹화 대상(사각형)과 ddagrab 인덱스 결정
    def resolve_target(self):
        cfg = self.app.cfg
        mons = self.app.monitors
        if cfg["target"] == "window":
            hwnd = find_window(cfg.get("window"))
            if not hwnd:
                return None
            x, y, w, h = window_rect(hwnd)
        elif cfg["target"] == "region" and cfg["region"]:
            x, y, w, h = cfg["region"]
        else:
            idx = int(cfg["target"].split(":")[1]) if cfg["target"].startswith("monitor:") else 0
            idx = min(idx, len(mons) - 1)
            x, y, w, h = mons[idx]
        w -= w % 2
        h -= h % 2
        return x, y, w, h

    def dda_for_rect(self, rect):
        """사각형이 하나의 모니터 안에 들어가고 ddagrab 출력과 매칭되면 (idx, ox, oy)."""
        x, y, w, h = rect
        dda = self.app.dda_map
        for i, (mx, my, mw, mh) in enumerate(self.app.monitors):
            if mx <= x and my <= y and x + w <= mx + mw and y + h <= my + mh:
                if dda.get(i) is not None:
                    cropped = (x, y, w, h) != (mx, my, mw, mh)
                    return dda[i], x - mx, y - my, cropped
        return None

    def pick_encoder(self):
        pref = self.app.cfg["encoder"]
        avail = self.app.encoders
        if pref in ENCODER_NAMES and ENCODER_NAMES[pref] in avail:
            return ENCODER_NAMES[pref]
        return avail[0] if avail else "libx264"

    def build_cmd(self, out_path, audio_port, method):
        use_audio = audio_port is not None
        cfg = self.app.cfg
        fps = int(cfg["fps"])
        mouse = 1 if cfg["cursor"] else 0
        x, y, w, h = self.rect
        enc = self.pick_encoder()
        q = str(QUALITY[enc][cfg["quality"]])
        cmd = [FFMPEG, "-hide_banner", "-loglevel", "info", "-nostats", "-y"]
        vf = []
        if method == "wgc":
            # Windows Graphics Capture: 창이 가려지거나 움직여도 그 창만 캡처, 노란 테두리 없음
            src = (f"gfxcapture=hwnd={self.hwnd}:max_framerate={fps}:capture_cursor={mouse}"
                   f":display_border=0:resize_mode=scale_aspect:width=-2:height=-2")
            cmd += TQ("64") + ["-f", "lavfi", "-i", src]
            # 창이 정지 화면이면 프레임이 덜 오므로 고정 FPS로 맞춘다
            vf.append(f"fps={fps}")
            if enc != "h264_nvenc":
                vf.insert(0, "hwdownload,format=bgra")
        elif method == "gdiwin":
            cmd += TQ("64") + ["-f", "gdigrab", "-framerate", str(fps),
                    "-draw_mouse", str(mouse), "-i", f"hwnd={self.hwnd}"]
            vf.append("crop=trunc(iw/2)*2:trunc(ih/2)*2")
        elif method == "dda_full":
            # 모니터 전체를 GPU로 받아 영역만 잘라낸다. GDI보다 훨씬 가볍고 게임 화면도 끊기지 않는다
            idx, ox, oy, _ = self.dda
            cmd += TQ("64") + ["-f", "lavfi", "-i", f"ddagrab=output_idx={idx}:framerate={fps}:draw_mouse={mouse}"]
            vf += ["hwdownload,format=bgra", f"crop={w}:{h}:{ox}:{oy}", f"fps={fps}"]
        elif method == "dda":
            idx, ox, oy, cropped = self.dda
            src = f"ddagrab=output_idx={idx}:framerate={fps}:draw_mouse={mouse}"
            if cropped:
                src += f":offset_x={ox}:offset_y={oy}:video_size={w}x{h}"
            cmd += TQ("64") + ["-f", "lavfi", "-i", src]
            if enc != "h264_nvenc":
                vf.append("hwdownload,format=bgra")
            # 화면 변화가 적으면 ddagrab이 설정 FPS보다 적게 주므로(실측 120 설정→65fps) 고정 FPS로 맞춘다
            vf.append(f"fps={fps}")
        else:
            cmd += TQ("64") + ["-f", "gdigrab", "-framerate", str(fps),
                    "-draw_mouse", str(mouse), "-offset_x", str(x), "-offset_y", str(y),
                    "-video_size", f"{w}x{h}", "-i", "desktop"]
        if use_audio:
            # 오디오는 로컬 TCP로 받는다 (stdin은 'q' 종료 명령용; -shortest는 ffmpeg 7에서 영상을 막음)
            cmd += TQ("1024") + ["-probesize", "32", "-analyzeduration", "0",
                    "-f", "s16le", "-ar", str(SR), "-ac", "2",
                    "-i", f"tcp://127.0.0.1:{audio_port}?listen=1&listen_timeout=5000"]
        if vf:
            cmd += ["-vf", ",".join(vf)]
        cmd += ["-map", "0:v"]
        if use_audio:
            cmd += ["-map", "1:a"]
        if enc == "h264_nvenc":
            cmd += ["-c:v", enc, "-preset", "p4", "-tune", "hq", "-rc", "vbr", "-cq", q, "-b:v", "0"]
            if method not in ("dda", "wgc"):
                cmd += ["-pix_fmt", "yuv420p"]
        elif enc == "h264_amf":
            cmd += ["-c:v", enc, "-quality", "balanced", "-rc", "cqp", "-qp_i", q, "-qp_p", q,
                    "-pix_fmt", "nv12"]
        elif enc == "h264_qsv":
            cmd += ["-c:v", enc, "-preset", "faster", "-global_quality", q, "-pix_fmt", "nv12"]
        else:
            cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", q, "-pix_fmt", "yuv420p"]
        cmd += ["-g", str(fps * 2)]
        if use_audio:
            cmd += ["-c:a", "aac", "-b:a", "192k"]
        cmd += [out_path]
        return cmd, enc

    # -------- 제어
    def start(self):
        cfg = self.app.cfg
        os.makedirs(cfg["out_dir"], exist_ok=True)
        stamp = datetime.now().strftime("%Y-%m-%d %H-%M-%S")
        self.final_path = os.path.join(cfg["out_dir"], f"miyaRec {stamp}.mp4")
        self.tmp_dir = os.path.join(cfg["out_dir"], f".myrec_tmp_{stamp.replace(' ', '_')}")
        os.makedirs(self.tmp_dir, exist_ok=True)
        self.hwnd = None
        if cfg["target"] == "window":
            self.hwnd = find_window(cfg.get("window"))
            if not self.hwnd:
                self._cleanup_tmp()
                return "녹화할 창을 찾을 수 없습니다. 창이 닫혔다면 '창 선택…'에서 다시 골라주세요."
            if user32.IsIconic(wintypes.HWND(self.hwnd)):
                user32.ShowWindow(wintypes.HWND(self.hwnd), 9)  # SW_RESTORE: 최소화된 창은 캡처되지 않음
                time.sleep(0.3)
        self.rect = self.resolve_target()
        self.dda = self.dda_for_rect(self.rect) if not self.hwnd else None
        self.segments = []
        self.elapsed_before = 0.0
        err = self._start_segment()
        if err:
            self._cleanup_tmp()
            return err
        self.state = "recording"
        return None

    def _start_segment(self):
        cfg = self.app.cfg
        use_audio = cfg["sys_audio"] or cfg["mic_audio"]
        seg = os.path.join(self.tmp_dir, f"seg{len(self.segments):03d}.mkv")
        methods = []
        if self.hwnd:
            if HAS_WGC and cfg["capture"] in ("자동", "GPU"):
                methods.append("wgc")
            if cfg["capture"] in ("자동", "GDI") or not methods:
                methods.append("gdiwin")
        else:
            if cfg["capture"] in ("자동", "GPU") and self.dda:
                methods.append("dda")
                if self.dda[3]:  # 영역(잘라내기)일 때만
                    methods.append("dda_full")
            if cfg["capture"] in ("자동", "GDI") or not methods:
                methods.append("gdi")
        last_err = "알 수 없는 오류"
        for method in methods:
            srcs = []
            if use_audio:
                try:
                    srcs = build_audio_sources(cfg)
                except Exception as e:
                    return f"오디오 장치를 열 수 없습니다: {e}"
            port = free_port() if use_audio else None
            cmd, enc = self.build_cmd(seg, port, method)
            self.stderr_tail.clear()
            self.video_open_t = None
            with open(os.path.join(LOG_DIR, "last_command.txt"), "w", encoding="utf-8") as f:
                f.write(subprocess.list2cmdline(cmd))
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.PIPE, creationflags=NO_WINDOW)
            seg_start = time.perf_counter()
            threading.Thread(target=self._drain, args=(proc,), daemon=True).start()
            if method == "wgc":
                threading.Thread(target=self._nudge_window, daemon=True).start()
            mixer = None
            sock = None
            if use_audio:
                sock = connect_retry(port, proc)
                if sock is None:
                    proc.kill()
                    last_err = "ffmpeg 오디오 입력 연결 실패\n" + "\n".join(list(self.stderr_tail)[-6:])
                    continue
                # 영상의 0초는 ffmpeg가 영상 입력을 열며 첫 프레임을 잡은 순간이고(모든 캡처 방식 공통),
                # 오디오의 0초는 TCP 연결 뒤 첫 샘플이다. 그 차이만큼 오디오 앞에 무음을 넣어 싱크를 맞춘다.
                # (실측: 보정 전 오디오가 80~190ms 빨랐음)
                pad = 0.0
                t_wait = time.time() + 0.3
                while self.video_open_t is None and time.time() < t_wait:
                    time.sleep(0.01)
                if self.video_open_t is not None:
                    pad = max(0.0, min(2.0, time.perf_counter() - self.video_open_t))
                mixer = AudioMixer(srcs, sock.sendall, pad)
                mixer.start()
            # 1.2초 안에 죽으면 다음 방식으로 재시도
            t_end = time.time() + 1.2
            while time.time() < t_end and proc.poll() is None:
                time.sleep(0.05)
            if proc.poll() is None:
                self.proc, self.mixer, self.sock, self.cur_seg = proc, mixer, sock, seg
                self.method, self.enc = method, enc
                self.seg_start = seg_start
                names = {"dda": "GPU(ddagrab)", "dda_full": "GPU(전체 후 잘라내기)", "wgc": "창 캡처(WGC)",
                         "gdiwin": "창 캡처(GDI)", "gdi": "GDI"}
                self.app.log(f"녹화 시작: {names[method]} / {enc}")
                return None
            if mixer:
                mixer.stop()
            if sock:
                sock.close()
            last_err = "\n".join(list(self.stderr_tail)[-8:]) or f"ffmpeg 종료 코드 {proc.returncode}"
            self.app.log(f"{method} 방식 실패, 다음 방식 시도")
            try:  # 어떤 방식이 왜 실패했는지 남긴다 (오류 문구 없이 끝나는 경우가 있어 종료 코드도 기록)
                with open(os.path.join(LOG_DIR, "ffmpeg.log"), "a", encoding="utf-8") as lf:
                    lf.write(f"\n[MyRec] {method} 방식 실패 (종료 코드 {proc.returncode}) → 다음 방식 시도\n")
            except OSError:
                pass
            if os.path.exists(seg):
                try:
                    os.remove(seg)
                except OSError:
                    pass
        return "녹화를 시작하지 못했습니다.\n\n" + last_err

    def _nudge_window(self):
        """WGC는 화면이 바뀔 때만 프레임을 보내므로, 캡처가 시작되면 대상 창을 앞으로 가져와 다시 그리게 한다."""
        t_end = time.time() + 2.0
        while self.video_open_t is None and time.time() < t_end:
            time.sleep(0.02)
        hwnd = wintypes.HWND(self.hwnd)
        try:
            user32.keybd_event(0x12, 0, 0, 0)  # Alt를 살짝 눌러야 다른 창을 앞으로 가져올 수 있다
            user32.keybd_event(0x12, 0, 2, 0)
            user32.SetForegroundWindow(hwnd)
        except Exception:
            pass
        for _ in range(4):
            # RDW_INVALIDATE | RDW_ERASE | RDW_FRAME | RDW_ALLCHILDREN | RDW_UPDATENOW
            user32.RedrawWindow(hwnd, None, None, 0x1 | 0x4 | 0x400 | 0x80 | 0x100)
            time.sleep(0.25)

    def _drain(self, proc):
        with open(os.path.join(LOG_DIR, "ffmpeg.log"), "ab") as log:
            for line in iter(proc.stderr.readline, b""):
                if self.video_open_t is None and line.startswith(b"Input #0"):
                    self.video_open_t = time.perf_counter()
                log.write(line)
                self.stderr_tail.append(line.decode("utf-8", "replace").strip())

    def _stop_segment(self):
        proc = self.proc
        if not proc:
            return
        try:
            proc.stdin.write(b"q")
            proc.stdin.flush()
            proc.stdin.close()
        except Exception:
            pass
        # q를 처리하는 동안 잠깐 오디오를 계속 보낸 뒤, 소켓을 닫아 ffmpeg의 TCP 읽기를 EOF로 풀어준다
        try:
            proc.wait(timeout=0.4)
        except subprocess.TimeoutExpired:
            pass
        if self.mixer:
            self.mixer.stop()
        if self.sock:
            import socket
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
        self.elapsed_before += time.perf_counter() - self.seg_start
        if os.path.exists(self.cur_seg) and os.path.getsize(self.cur_seg) > 0:
            self.segments.append(self.cur_seg)
        self.proc = None
        self.mixer = None

    def pause(self):
        if self.state == "recording":
            self._stop_segment()
            self.state = "paused"
        elif self.state == "paused":
            err = self._start_segment()
            if err:
                return err
            self.state = "recording"
        return None

    def stop(self, on_done):
        if self.state not in ("recording", "paused"):
            return
        if self.state == "recording":
            self._stop_segment()
        self.state = "saving"

        def finish():
            ok, msg = self._finalize()
            self.state = "idle"
            on_done(ok, msg)

        threading.Thread(target=finish, daemon=True).start()

    def _finalize(self):
        if not self.segments:
            self._cleanup_tmp()
            return False, "녹화된 내용이 없습니다.\n\n" + "\n".join(list(self.stderr_tail)[-6:])
        segs = self.segments
        if self.app.cfg["sys_audio"] or self.app.cfg["mic_audio"]:
            # 정지 순간 TCP로 아직 도착하지 않은 오디오(약 0.1~0.2초)가 빠져 구간마다 오디오가 영상보다 짧다.
            # 그대로 이어 붙이면 다음 구간 소리가 그만큼 당겨지므로, 오디오 끝을 무음으로 채워 영상 길이에 맞춘다.
            fixed = []
            for s in segs:
                out = s[:-4] + "_av.mkv"
                p = run_quiet([FFMPEG, "-hide_banner", "-y", "-i", s, "-map", "0", "-c:v", "copy",
                               "-af", "apad", "-c:a", "aac", "-b:a", "192k", "-shortest", out], timeout=3600)
                fixed.append(out if p.returncode == 0 and os.path.exists(out) else s)
            segs = fixed
        if len(segs) == 1:
            args = [FFMPEG, "-hide_banner", "-y", "-i", segs[0]]
        else:
            lst = os.path.join(self.tmp_dir, "list.txt")
            with open(lst, "w", encoding="utf-8") as f:
                for s in segs:
                    f.write("file '" + s.replace("\\", "/").replace("'", "'\\''") + "'\n")
            args = [FFMPEG, "-hide_banner", "-y", "-f", "concat", "-safe", "0", "-i", lst]
        args += ["-c", "copy", "-movflags", "+faststart", self.final_path]
        p = run_quiet(args, timeout=3600)
        if p.returncode != 0 or not os.path.exists(self.final_path):
            return False, f"파일 저장 실패. 임시 파일이 남아있습니다:\n{self.tmp_dir}\n\n{p.stderr[-800:]}"
        self._cleanup_tmp()
        return True, self.final_path

    def _cleanup_tmp(self):
        try:
            for f in os.listdir(self.tmp_dir):
                os.remove(os.path.join(self.tmp_dir, f))
            os.rmdir(self.tmp_dir)
        except Exception:
            pass

    def elapsed(self):
        if self.state == "recording":
            return self.elapsed_before + time.perf_counter() - self.seg_start
        return self.elapsed_before

    def current_size(self):
        total = 0
        for s in self.segments + ([self.cur_seg] if self.proc else []):
            try:
                total += os.path.getsize(s)
            except OSError:
                pass
        return total


# ------------------------------------------------------------------ 단축키
MOD = {"Alt": 0x1, "Ctrl": 0x2, "Shift": 0x4, "Win": 0x8}
MOD_NOREPEAT = 0x4000
SPECIAL_VK = {"Pause": 0x13, "Scroll_Lock": 0x91, "Insert": 0x2D, "Delete": 0x2E, "Home": 0x24,
              "End": 0x23, "Prior": 0x21, "Next": 0x22, "space": 0x20, "Print": 0x2C}


def parse_hotkey(text):
    if not text:
        return None
    parts = text.split("+")
    key = parts[-1]
    mods = 0
    for m in parts[:-1]:
        mods |= MOD.get(m, 0)
    if key.startswith("F") and key[1:].isdigit():
        vk = 0x6F + int(key[1:])
    elif len(key) == 1 and key.isalnum():
        vk = ord(key.upper())
    elif key in SPECIAL_VK:
        vk = SPECIAL_VK[key]
    else:
        return None
    return mods, vk


class HotkeyThread(threading.Thread):
    WM_HOTKEY = 0x0312
    WM_APP_RELOAD = 0x8001

    def __init__(self, callback):
        super().__init__(daemon=True)
        self.callback = callback
        self.keys = {}
        self.tid = None
        self.failed = []

    def set_keys(self, mapping):
        self.keys = mapping
        if self.tid:
            user32.PostThreadMessageW(self.tid, self.WM_APP_RELOAD, 0, 0)

    def _register(self):
        for i in range(1, 10):
            user32.UnregisterHotKey(None, i)
        self.failed = []
        self.ids = {}
        for i, (name, text) in enumerate(self.keys.items(), start=1):
            hk = parse_hotkey(text)
            if not hk:
                continue
            if user32.RegisterHotKey(None, i, hk[0] | MOD_NOREPEAT, hk[1]):
                self.ids[i] = name
            else:
                self.failed.append(text)

    def run(self):
        self.tid = ctypes.windll.kernel32.GetCurrentThreadId()
        self._register()
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == self.WM_HOTKEY and msg.wParam in self.ids:
                self.callback(self.ids[msg.wParam])
            elif msg.message == self.WM_APP_RELOAD:
                self._register()


def event_to_hotkey(e):
    ks = e.keysym
    if ks in ("Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R", "Win_L", "Win_R"):
        return None
    mods = []
    if e.state & 0x4:
        mods.append("Ctrl")
    if e.state & 0x20000:
        mods.append("Alt")
    if e.state & 0x1:
        mods.append("Shift")
    key = ks.upper() if len(ks) == 1 else ks
    if parse_hotkey(key) is None:
        return None
    return "+".join(mods + [key])


# ------------------------------------------------------------- 영역 선택 창
class RegionSelector:
    def __init__(self, root, on_done):
        self.on_done = on_done
        vx, vy, vw, vh = virtual_screen()
        self.vx, self.vy = vx, vy
        t = self.top = tk.Toplevel(root)
        t.overrideredirect(True)
        t.attributes("-topmost", True)
        t.attributes("-alpha", 0.35)
        t.geometry(f"{vw}x{vh}+{vx}+{vy}")
        c = self.canvas = tk.Canvas(t, bg="black", highlightthickness=0, cursor="crosshair")
        c.pack(fill="both", expand=True)
        for (mx, my, mw, mh) in list_monitors():
            c.create_text(mx - vx + mw // 2, my - vy + 60, fill="white", font=(UI_FONT, 22, "bold"),
                          text="드래그해서 녹화 영역 선택  ·  Esc 취소")
        self.rect = None
        self.label = None
        self.start = None
        c.bind("<ButtonPress-1>", self.press)
        c.bind("<B1-Motion>", self.drag)
        c.bind("<ButtonRelease-1>", self.release)
        t.bind("<Escape>", lambda e: self.close(None))
        t.focus_force()

    def press(self, e):
        self.start = (e.x, e.y)

    def drag(self, e):
        if not self.start:
            return
        x0, y0 = self.start
        if self.rect:
            self.canvas.delete(self.rect)
            self.canvas.delete(self.label)
        self.rect = self.canvas.create_rectangle(x0, y0, e.x, e.y, outline="#ff3b3b", width=3, fill="white")
        self.label = self.canvas.create_text(min(x0, e.x) + 6, min(y0, e.y) - 16, anchor="w", fill="white",
                                             font=("Consolas", 14, "bold"),
                                             text=f"{abs(e.x - x0)} x {abs(e.y - y0)}")

    def release(self, e):
        if not self.start:
            return
        x0, y0 = self.start
        x, y = min(x0, e.x), min(y0, e.y)
        w, h = abs(e.x - x0), abs(e.y - y0)
        if w < 32 or h < 32:
            self.close(None)
            return
        self.close((x + self.vx, y + self.vy, w, h))

    def close(self, result):
        self.top.destroy()
        self.on_done(result)


# 녹화 중 영역 테두리 (캡처에서 제외됨)
class Border:
    def __init__(self, root, rect, color="#ff3b4e"):
        x, y, w, h = rect
        t = 3
        self.wins = []
        for gx, gy, gw, gh in ((x - t, y - t, w + 2 * t, t), (x - t, y + h, w + 2 * t, t),
                               (x - t, y, t, h), (x + w, y, t, h)):
            win = tk.Toplevel(root)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            win.configure(bg=color)
            win.geometry(f"{gw}x{gh}+{gx}+{gy}")
            win.update_idletasks()
            exclude_from_capture(win)
            self.wins.append(win)

    def set_color(self, color):
        for w in self.wins:
            w.configure(bg=color)

    def destroy(self):
        for w in self.wins:
            w.destroy()


def hwnd_of(win):
    try:
        return int(win.wm_frame(), 16)
    except Exception:
        return win.winfo_id()


def exclude_from_capture(win, on=True):
    try:
        user32.SetWindowDisplayAffinity(hwnd_of(win), 0x11 if on else 0)
    except Exception:
        pass


def fmt_time(sec):
    sec = int(sec)
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def fmt_size(b):
    """768 KB / 2.7 MB / 1.25 GB 처럼 단위별로 필요한 자릿수만 쓴다."""
    if b < 1024:
        return f"{b:.0f} B"
    if b < 1024 ** 2:
        return f"{b / 1024:.0f} KB"
    if b < 1024 ** 3:
        return f"{b / 1024 ** 2:.1f} MB"
    return f"{b / 1024 ** 3:.2f} GB"


def beep(kind):
    try:
        import winsound
        winsound.Beep(1200 if kind == "start" else 700, 120)
    except Exception:
        pass


# --------------------------------------------------------------------- 앱
# ===================================================================== UI
# 디자인: Raycast 레시피 (Modern Tool) — 차콜 바탕, 가는 테두리, 녹화에만 쓰는 단일 강조색, 키캡 칩
# 색 예산: 중립 회색 단계 + 빨강(녹화) + 주황(일시정지 전용). 그 밖의 강조색은 쓰지 않는다.
try:
    import customtkinter as ctk
    from PIL import Image, ImageDraw
except ImportError:
    ctk = None
import hashlib
import re
import math
import tkinter.font as tkfont


class C:
    BG = "#0f0f11"
    S1 = "#161619"        # 카드
    S2 = "#1e1e22"        # 카드 안 요소 / hover
    S3 = "#2a2a30"        # 선택 / 켜짐
    LINE = "#2a2a30"      # 테두리
    LINE_HI = "#5a5a63"   # 선택 / 켜짐 테두리
    TEXT = "#f4f4f5"
    SUB = "#c2c5ca"
    MUTED = "#a0a3a8"     # 3단계 글자 (배경 대비 7:1 이상)
    DIM = "#4a4c52"       # 잠긴 요소 / 대기 중 타이머
    RED = "#ff6363"
    RED_H = "#ff7a7a"
    RED_DIM = "#3a1f22"
    AMBER = "#ffb547"
    AMBER_DIM = "#33291a"


SP = {"xs": 4, "s": 8, "m": 12, "l": 16, "xl": 24}
ENC_LABEL = {"h264_nvenc": "NVENC", "h264_amf": "AMD AMF", "h264_qsv": "Intel QSV", "libx264": "CPU x264"}
COUNTDOWN_OPTS = {"끔": 0, "3초": 3, "5초": 5, "10초": 10}
LIMIT_OPTS = {"끔": 0, "10분": 10, "30분": 30, "1시간": 60, "2시간": 120}
THUMB_DIR = os.path.join(LOG_DIR, "thumbs")
CHIP_ON_BG, CHIP_ON_LINE, CHIP_ON_HOVER = "#2c2c31", "#48484f", "#36363c"   # 켜짐: 중립 강조
CHIP_OFF, CHIP_OFF_LINE = "#9a9da3", "#2a2a30"
TIMER_IDLE = "#3a3a3f"
LEVEL = "#4ade80"   # 소리가 들어오는 중 (녹화의 빨강과 구분)


def _rgba(hex_color, a=255):
    h = hex_color.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), a


def make_icon(kind, d, bg=None, fg=C.TEXT, ring=None, off=False):
    """4배로 그린 뒤 줄여서 매끄러운 아이콘(CTkImage)을 만든다."""
    S = 4
    n = d * S
    im = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    dr = ImageDraw.Draw(im)
    pad = 0
    if ring:
        dr.ellipse([0, 0, n - 1, n - 1], fill=_rgba(ring))
        pad = int(n * 0.07)
    if bg:
        dr.ellipse([pad, pad, n - 1 - pad, n - 1 - pad], fill=_rgba(bg))
    c = n / 2
    f = _rgba(fg)
    clear = (0, 0, 0, 0)
    lw = max(2, int(n * 0.075))
    if kind == "dot":
        dr.ellipse([0, 0, n - 1, n - 1], fill=f)
    elif kind == "rec":
        r = n * 0.16
        dr.ellipse([c - r, c - r, c + r, c + r], fill=f)
    elif kind == "stop":
        r = n * 0.13
        dr.rounded_rectangle([c - r, c - r, c + r, c + r], radius=n * 0.035, fill=f)
    elif kind == "pause":
        w, h, g = n * 0.065, n * 0.15, n * 0.045
        dr.rounded_rectangle([c - g - w, c - h, c - g, c + h], radius=w * 0.4, fill=f)
        dr.rounded_rectangle([c + g, c - h, c + g + w, c + h], radius=w * 0.4, fill=f)
    elif kind == "play":
        s = n * 0.15
        dr.polygon([(c - s * 0.7, c - s), (c - s * 0.7, c + s), (c + s * 1.1, c)], fill=f)
    elif kind == "camera":
        dr.rounded_rectangle([c - n * 0.2, c - n * 0.11, c + n * 0.2, c + n * 0.16], radius=n * 0.05, fill=f)
        dr.rounded_rectangle([c - n * 0.08, c - n * 0.17, c + n * 0.06, c - n * 0.08], radius=n * 0.02, fill=f)
        r = n * 0.085
        dr.ellipse([c - r, c + n * 0.025 - r, c + r, c + n * 0.025 + r], fill=_rgba(bg) if bg else clear)
        r = n * 0.045
        dr.ellipse([c - r, c + n * 0.025 - r, c + r, c + n * 0.025 + r], fill=f)
    elif kind == "monitor":
        dr.rounded_rectangle([n * 0.08, n * 0.14, n * 0.92, n * 0.7], radius=n * 0.08, outline=f, width=lw)
        dr.rounded_rectangle([n * 0.32, n * 0.8, n * 0.68, n * 0.87], radius=n * 0.03, fill=f)
        dr.rectangle([n * 0.46, n * 0.7, n * 0.54, n * 0.8], fill=f)
    elif kind == "region":
        a, b, L = n * 0.1, n * 0.9, n * 0.26
        for (x, y, dx, dy) in ((a, a, 1, 1), (b, a, -1, 1), (a, b, 1, -1), (b, b, -1, -1)):
            dr.line([(x, y), (x + dx * L, y)], fill=f, width=lw)
            dr.line([(x, y), (x, y + dy * L)], fill=f, width=lw)
        r = n * 0.07
        dr.ellipse([c - r, c - r, c + r, c + r], fill=f)
    elif kind == "window":
        dr.rounded_rectangle([n * 0.08, n * 0.14, n * 0.92, n * 0.86], radius=n * 0.08, outline=f, width=lw)
        dr.rectangle([n * 0.08, n * 0.14, n * 0.92, n * 0.32], fill=f)
    elif kind == "gear":
        for k in range(8):
            a = k * math.pi / 4
            x1, y1 = c + math.cos(a) * n * 0.22, c + math.sin(a) * n * 0.22
            x2, y2 = c + math.cos(a) * n * 0.42, c + math.sin(a) * n * 0.42
            dr.line([(x1, y1), (x2, y2)], fill=f, width=int(n * 0.14))
        r = n * 0.3
        dr.ellipse([c - r, c - r, c + r, c + r], fill=f)
        r = n * 0.12
        dr.ellipse([c - r, c - r, c + r, c + r], fill=clear)
    elif kind == "folder":
        dr.rounded_rectangle([n * 0.08, n * 0.2, n * 0.45, n * 0.38], radius=n * 0.05, fill=f)
        dr.rounded_rectangle([n * 0.08, n * 0.3, n * 0.92, n * 0.82], radius=n * 0.08, fill=f)
    elif kind == "speaker":
        dr.polygon([(n * 0.12, n * 0.38), (n * 0.3, n * 0.38), (n * 0.5, n * 0.2), (n * 0.5, n * 0.8),
                    (n * 0.3, n * 0.62), (n * 0.12, n * 0.62)], fill=f)
        if not off:
            dr.arc([n * 0.42, n * 0.3, n * 0.72, n * 0.7], -55, 55, fill=f, width=lw)
            dr.arc([n * 0.42, n * 0.14, n * 0.92, n * 0.86], -55, 55, fill=f, width=lw)
    elif kind == "mic":
        dr.rounded_rectangle([n * 0.36, n * 0.08, n * 0.64, n * 0.6], radius=n * 0.14, fill=f)
        dr.arc([n * 0.22, n * 0.28, n * 0.78, n * 0.74], 0, 180, fill=f, width=lw)
        dr.line([(c, n * 0.74), (c, n * 0.9)], fill=f, width=lw)
        dr.line([(n * 0.34, n * 0.9), (n * 0.66, n * 0.9)], fill=f, width=lw)
    elif kind == "cursor":
        dr.polygon([(n * 0.24, n * 0.1), (n * 0.24, n * 0.82), (n * 0.42, n * 0.64), (n * 0.56, n * 0.92),
                    (n * 0.68, n * 0.86), (n * 0.54, n * 0.58), (n * 0.78, n * 0.58)], fill=f)
    elif kind == "play_s":
        dr.polygon([(n * 0.28, n * 0.18), (n * 0.28, n * 0.82), (n * 0.82, n * 0.5)], fill=f)
    elif kind == "chevron":
        dr.line([(n * 0.38, n * 0.2), (n * 0.66, n * 0.5), (n * 0.38, n * 0.8)], fill=f, width=lw, joint="curve")
    elif kind == "search":
        dr.ellipse([n * 0.12, n * 0.12, n * 0.66, n * 0.66], outline=f, width=lw)
        dr.line([(n * 0.58, n * 0.58), (n * 0.88, n * 0.88)], fill=f, width=lw)
    if off and kind in ("speaker", "mic", "cursor"):
        dr.line([(n * 0.1, n * 0.1), (n * 0.9, n * 0.9)], fill=_rgba(C.BG), width=lw * 3)
        dr.line([(n * 0.1, n * 0.1), (n * 0.9, n * 0.9)], fill=f, width=lw)
    return ctk.CTkImage(light_image=im, dark_image=im, size=(d, d))


def exe_icon(hwnd, size=20):
    """창을 띄운 프로그램(exe)의 실제 아이콘을 PIL 이미지로 가져온다. 실패하면 None."""
    try:
        k32, sh, g = ctypes.windll.kernel32, ctypes.windll.shell32, ctypes.windll.gdi32
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
        h = k32.OpenProcess(0x1000, False, pid.value)
        large, owned = None, True
        if h:
            buf = ctypes.create_unicode_buffer(1024)
            n = wintypes.DWORD(1024)
            ok = k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n))
            k32.CloseHandle(h)
            if ok:
                ico = wintypes.HICON()
                if sh.ExtractIconExW(buf.value, 0, ctypes.byref(ico), None, 1) >= 1 and ico:
                    large = ico
                else:
                    class SHFILEINFOW(ctypes.Structure):
                        _fields_ = [("hIcon", wintypes.HICON), ("iIcon", ctypes.c_int),
                                    ("dwAttributes", wintypes.DWORD), ("szDisplayName", wintypes.WCHAR * 260),
                                    ("szTypeName", wintypes.WCHAR * 80)]
                    info = SHFILEINFOW()
                    if sh.SHGetFileInfoW(buf.value, 0, ctypes.byref(info), ctypes.sizeof(info), 0x100) and info.hIcon:
                        large = wintypes.HICON(info.hIcon)
        if not large:
            # exe 아이콘을 못 읽는 프로그램(권한·패키지 앱): 창이 가진 아이콘을 빌려 온다 (해제하면 안 됨)
            res = ctypes.c_size_t()
            for typ in (1, 2, 0):  # ICON_BIG, ICON_SMALL2, ICON_SMALL
                if user32.SendMessageTimeoutW(wintypes.HWND(hwnd), 0x7F, typ, 0, 0x2, 200, ctypes.byref(res)) \
                        and res.value:
                    break
            hic = res.value
            if not hic:
                user32.GetClassLongPtrW.restype = ctypes.c_size_t
                hic = user32.GetClassLongPtrW(wintypes.HWND(hwnd), -14) or user32.GetClassLongPtrW(
                    wintypes.HWND(hwnd), -34)
            if not hic:
                return None
            large, owned = wintypes.HICON(hic), False
        S = 32

        class BMIH(ctypes.Structure):
            _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                        ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD),
                        ("biCompression", wintypes.DWORD), ("biSizeImage", wintypes.DWORD),
                        ("biXPelsPerMeter", ctypes.c_long), ("biYPelsPerMeter", ctypes.c_long),
                        ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]

        bmi = BMIH(ctypes.sizeof(BMIH), S, -S, 1, 32, 0, 0, 0, 0, 0, 0)
        bits = ctypes.c_void_p()
        hdc = user32.GetDC(None)
        mdc = g.CreateCompatibleDC(hdc)
        g.CreateDIBSection.restype = wintypes.HBITMAP
        bmp = g.CreateDIBSection(mdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        old = g.SelectObject(mdc, bmp)
        user32.DrawIconEx(mdc, 0, 0, large, S, S, 0, None, 3)
        raw = ctypes.string_at(bits, S * S * 4)
        g.SelectObject(mdc, old)
        g.DeleteObject(bmp)
        g.DeleteDC(mdc)
        user32.ReleaseDC(None, hdc)
        if owned:
            user32.DestroyIcon(large)
        img = Image.frombuffer("RGBA", (S, S), raw, "raw", "BGRA", 0, 1).copy()
        if img.getchannel("A").getextrema()[1] == 0:  # 알파 없는 옛 아이콘
            img.putalpha(255)
        return ctk.CTkImage(light_image=img, dark_image=img, size=(size, size))
    except Exception:
        return None


def monogram(text, size=20):
    """아이콘을 못 가져온 프로그램: 이름 첫 글자를 둥근 사각형에 넣는다."""
    from PIL import ImageFont
    n = size * 4
    im = Image.new("RGBA", (n, n), (0, 0, 0, 0))
    dr = ImageDraw.Draw(im)
    dr.rounded_rectangle([0, 0, n - 1, n - 1], radius=n * 0.24, fill=_rgba(C.S3))
    ch = (text.strip() or "?")[0].upper()
    font = None
    for f in ("segoeuib.ttf", "malgunbd.ttf", "arialbd.ttf"):
        try:
            font = ImageFont.truetype(os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", f), int(n * 0.55))
            break
        except Exception:
            pass
    font = font or ImageFont.load_default()
    dr.text((n / 2, n / 2), ch, fill=_rgba(C.SUB), font=font, anchor="mm")
    return ctk.CTkImage(light_image=im, dark_image=im, size=(size, size))


def round_corners(im, r):
    mask = Image.new("L", im.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, im.size[0] - 1, im.size[1] - 1], radius=r, fill=255)
    out = im.convert("RGBA")
    out.putalpha(mask)
    return out


def draw_cat(n=256):
    """miyaRec 고양이 얼굴 아이콘. 4배로 크게 그린 뒤 줄여서 가장자리를 매끄럽게 한다."""
    S = 4
    N = n * S
    im = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    dr = ImageDraw.Draw(im)
    u = N / 64  # 64칸 격자 기준 좌표
    coral, inner, dark = (255, 99, 99, 255), (255, 170, 170, 255), (24, 24, 28, 255)
    # 귀 (바깥 → 안쪽)
    dr.polygon([(7 * u, 33 * u), (9 * u, 4 * u), (28 * u, 17 * u)], fill=coral)
    dr.polygon([(57 * u, 33 * u), (55 * u, 4 * u), (36 * u, 17 * u)], fill=coral)
    dr.polygon([(12 * u, 25 * u), (12.5 * u, 11 * u), (22 * u, 18 * u)], fill=inner)
    dr.polygon([(52 * u, 25 * u), (51.5 * u, 11 * u), (42 * u, 18 * u)], fill=inner)
    # 머리
    dr.ellipse([4 * u, 12 * u, 60 * u, 60 * u], fill=coral)
    # 눈 + 반짝임
    for cx in (21.5, 42.5):
        dr.ellipse([(cx - 4.2) * u, 30 * u, (cx + 4.2) * u, 41 * u], fill=dark)
        dr.ellipse([(cx - 1.6) * u, 31.6 * u, (cx + 0.8) * u, 34.2 * u], fill=(255, 255, 255, 255))
    # 코와 입
    dr.polygon([(29.5 * u, 44 * u), (34.5 * u, 44 * u), (32 * u, 47 * u)], fill=dark)
    w = max(1, int(1.3 * u))
    dr.arc([26.5 * u, 44.5 * u, 32 * u, 50.5 * u], 20, 160, fill=dark, width=w)
    dr.arc([32 * u, 44.5 * u, 37.5 * u, 50.5 * u], 20, 160, fill=dark, width=w)
    return im.resize((n, n), Image.LANCZOS)


def make_app_ico():
    """창·작업표시줄 아이콘(고양이)을 .ico로 만든다. 크기마다 따로 줄여 작은 크기에서도 또렷하게."""
    path = os.path.join(LOG_DIR, "miyarec.ico")
    if not os.path.exists(path):
        big = draw_cat(256)
        sizes = [16, 20, 24, 32, 40, 48, 64, 128, 256]
        imgs = [big if sz == 256 else draw_cat(sz) for sz in sizes]
        big.save(path, format="ICO", sizes=[(sz, sz) for sz in sizes], append_images=imgs)
    return path


def style_titlebar(win):
    """제목 표시줄을 본문 배경색과 같게 칠하고 앱 아이콘을 넣는다 (Windows 11)."""
    def apply():
        try:
            if not win.winfo_exists():
                return
            hwnd = hwnd_of(win)
            for attr, color in ((35, C.BG), (36, C.SUB), (34, C.BG)):  # 캡션색, 글자색, 테두리색
                h = color.lstrip("#")
                ref = ctypes.c_int(int(h[4:6] + h[2:4] + h[0:2], 16))
                ctypes.windll.dwmapi.DwmSetWindowAttribute(wintypes.HWND(hwnd), attr, ctypes.byref(ref), 4)
            win.iconbitmap(make_app_ico())
        except Exception:
            pass
    win.after(300, apply)


class IconButton(ctk.CTkLabel if ctk else object):
    """그림으로 그린 원형 버튼 + 툴팁 (CTkButton은 글자 때문에 원이 타원으로 늘어나서 직접 만든다)."""

    def __init__(self, master, images, command, tip=None):
        super().__init__(master, text="", image=images["normal"], cursor="hand2")
        self.images = images
        self.command = command
        self.state = "normal"
        self.hover = False
        self.tip = tip
        self._tipwin = None
        self._tip_job = None
        self.bind("<Enter>", lambda e: self._set_hover(True))
        self.bind("<Leave>", lambda e: self._set_hover(False))
        self.bind("<Button-1>", lambda e: (self._hide_tip(), self.command() if self.state == "normal" else None))

    def _set_hover(self, on):
        self.hover = on
        self._redraw()
        if on and self.tip:
            self._tip_job = self.after(450, self._show_tip)
        else:
            self._hide_tip()

    def _show_tip(self):
        text = self.tip() if callable(self.tip) else self.tip
        if not text or not self.winfo_exists():
            return
        t = self._tipwin = tk.Toplevel(self)
        t.overrideredirect(True)
        t.attributes("-topmost", True)
        tk.Label(t, text=text, bg=C.S3, fg=C.TEXT, font=(UI_FONT, 9), padx=8, pady=4).pack()
        t.update_idletasks()
        x = self.winfo_rootx() + self.winfo_width() // 2 - t.winfo_width() // 2
        y = self.winfo_rooty() - t.winfo_height() - 6
        t.geometry(f"+{x}+{y}")
        exclude_from_capture(t)

    def _hide_tip(self):
        if self._tip_job:
            self.after_cancel(self._tip_job)
            self._tip_job = None
        if self._tipwin:
            self._tipwin.destroy()
            self._tipwin = None

    def _redraw(self):
        if self.state == "disabled":
            img = self.images.get("disabled", self.images["normal"])
        else:
            img = self.images["hover"] if self.hover and "hover" in self.images else self.images["normal"]
        self.configure(image=img, cursor="hand2" if self.state == "normal" else "arrow")

    def set(self, images=None, state=None):
        if images is not None:
            self.images = images
        if state is not None:
            self.state = state
        self._redraw()


class Timer(ctk.CTkFrame if ctk else object):
    """00:00:00 타이머. 본문 글꼴을 쓰되 글자마다 같은 폭 칸에 넣어 숫자가 바뀌어도 흔들리지 않게 한다."""

    def __init__(self, master, font, root):
        super().__init__(master, fg_color="transparent")
        scale = ctk.ScalingTracker.get_widget_scaling(root)
        dw = math.ceil(max(font.measure(d) for d in "0123456789") / scale) + 1
        cw = math.ceil(font.measure(":") / scale) + 4
        self.cells = []
        for i, ch in enumerate("00:00:00"):
            lb = ctk.CTkLabel(self, text=ch, font=font, width=cw if ch == ":" else dw, height=54, text_color=C.TEXT)
            lb.pack(side="left")
            self.cells.append(lb)

    def configure(self, text=None, text_color=None, **kw):
        if text is not None:
            for lb, ch in zip(self.cells, text):
                if lb.cget("text") != ch:
                    lb.configure(text=ch)
        if text_color is not None:
            for lb in self.cells:
                lb.configure(text_color=text_color)
        if kw:
            super().configure(**kw)


def bind_all(widgets, seq, fn):
    for w in widgets:
        w.bind(seq, fn)


def hk_label(text):
    return text or ""


def fit_text(text, font, max_px, root):
    """글꼴로 실제 폭을 재서 max_px(논리 픽셀)에 들어가도록 뒤를 말줄임한다."""
    scale = ctk.ScalingTracker.get_widget_scaling(root)
    limit = max_px * scale
    if font.measure(text) <= limit:
        return text
    while text and font.measure(text + "…") > limit:
        text = text[:-1]
    return text.rstrip() + "…"


def short_path(p, limit=38):
    """가운데를 줄여 드라이브와 마지막 폴더가 보이게 한다: C:\\…\\Videos\\MyRec"""
    if len(p) <= limit:
        return p
    parts = p.split(os.sep)
    head, tail = parts[0], parts[-1]
    if len(parts) > 2 and len(head) + len(parts[-2]) + len(tail) + 6 <= limit:
        return os.sep.join([head, "…", parts[-2], tail])
    return os.sep.join([head, "…", tail])


class App:
    # ------------------------------------------------------------ 초기화
    def __init__(self):
        global UI_FONT
        if ctk is None:
            tk.Tk().withdraw()
            messagebox.showerror(APP_NAME, "customtkinter와 pillow가 필요합니다.\n\npip install customtkinter pillow")
            sys.exit(1)
        self.cfg = load_settings()
        ctk.set_appearance_mode("dark")
        self.root = ctk.CTk(fg_color=C.BG)
        self.root.title(APP_NAME)
        self.root.resizable(False, False)
        style_titlebar(self.root)
        fams = set(tkfont.families())
        UI_FONT = next((f for f in ("Pretendard", "Pretendard Variable", "맑은 고딕", "Malgun Gothic", "Segoe UI")
                        if f in fams), "TkDefaultFont")
        self.mono = next((f for f in ("Cascadia Mono", "Consolas") if f in fams), "TkFixedFont")

        for k in ("sys_gain", "mic_gain"):
            self.cfg[k] = max(0, min(100, int(self.cfg.get(k, 100) or 0)))
        self.events = queue.Queue()
        self.monitors = list_monitors()
        self.dda_map = {}
        self.encoders = ["libx264"]
        self.probed = False
        self.rec = Recorder(self)
        self.border = None
        self.limit_stopped = False
        self.blink = False
        self.vars = {}
        self.settings_win = None
        self.enc_desc_text = "장치를 확인하는 중…"
        self.thumbs = {}
        self.thumb_jobs = set()
        os.makedirs(THUMB_DIR, exist_ok=True)

        if not FFMPEG:
            messagebox.showerror(APP_NAME, "ffmpeg를 찾을 수 없습니다.\n\nwinget install Gyan.FFmpeg 또는\n"
                                           "pip install imageio-ffmpeg 를 실행해주세요.")
            sys.exit(1)

        self._make_icons()
        self._build_ui()
        self.hotkeys = HotkeyThread(lambda name: self.events.put(("hotkey", name)))
        self.hotkeys.set_keys(self._hk_map())
        self.hotkeys.start()
        threading.Thread(target=self._probe, daemon=True).start()
        self.root.after(100, self._tick)
        self.root.after(300, self._apply_exclude)
        self.root.after(800, self._check_hotkeys)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def _make_icons(self):
        def ctl(kind, d=48):
            return {"normal": make_icon(kind, d, C.S2, C.TEXT, ring=C.LINE),
                    "hover": make_icon(kind, d, C.S3, "#ffffff", ring=C.LINE_HI),
                    "disabled": make_icon(kind, d, C.S1, "#3a3b40", ring="#222226")}

        def big(kind):
            return {"normal": make_icon(kind, 76, C.RED, "#ffffff", ring=C.RED_DIM),
                    "hover": make_icon(kind, 76, C.RED_H, "#ffffff", ring="#4a2428"),
                    "disabled": make_icon(kind, 76, "#6b3236", "#d9b0b5", ring=C.RED_DIM)}

        def tool(kind, d=18):
            return {"normal": make_icon(kind, d, fg=C.SUB), "hover": make_icon(kind, d, fg=C.TEXT)}

        self.ic = {
            "shot": ctl("camera"), "pause": ctl("pause"), "play": ctl("play"),
            "rec": big("rec"), "stop": big("stop"),
            "gear": tool("gear"), "folder": tool("folder"), "play_s": tool("play_s", 14),
            "folder_s": tool("folder", 14), "chevron": make_icon("chevron", 12, fg=C.MUTED),
            "search": make_icon("search", 14, fg=C.MUTED), "red_dot": make_icon("dot", 8, fg=C.RED),
            "amber_dot": make_icon("dot", 8, fg=C.AMBER), "win_generic": make_icon("window", 20, fg=C.SUB),
            "logo_idle": make_icon("rec", 22, "#34343b", C.SUB), "logo_rec": make_icon("rec", 22, C.RED, "#ffffff"),
            "logo_pause": make_icon("rec", 22, C.AMBER, "#ffffff"),
            "pill_rec": make_icon("dot", 8, fg=C.RED), "pill_rec2": make_icon("dot", 8, fg=C.RED_DIM),
            "pill_pause": make_icon("dot", 8, fg=C.AMBER), "pill_idle": make_icon("dot", 8, fg="#8e8e93"),
            "kind_shot": make_icon("camera", 14, fg=C.MUTED), "kind_vid": make_icon("play_s", 14, fg=C.MUTED),
            "enter": None,
        }
        for k in ("monitor", "region", "window"):
            self.ic[k] = {"on": make_icon(k, 22, fg=C.TEXT), "off": make_icon(k, 22, fg=C.MUTED),
                          "dim": make_icon(k, 22, fg=C.DIM)}
        for k in ("speaker", "mic", "cursor"):
            self.ic[k] = {True: make_icon(k, 16, fg=C.TEXT), False: make_icon(k, 16, fg=CHIP_OFF, off=True),
                          "lit": make_icon(k, 16, fg=LEVEL), "lock_on": make_icon(k, 16, fg="#a0a3a8"),
                          "lock_off": make_icon(k, 16, fg="#55585e", off=True)}

    # ------------------------------------------------------------ 공용 위젯
    def font(self, size, weight="normal", mono=False):
        return ctk.CTkFont(family=self.mono if mono else UI_FONT, size=size, weight=weight)

    def _label(self, parent, text="", size=13, weight="normal", color=C.TEXT, **kw):
        return ctk.CTkLabel(parent, text=text, font=self.font(size, weight), text_color=color, **kw)

    def _card(self, parent, **kw):
        return ctk.CTkFrame(parent, fg_color=C.S1, corner_radius=16, border_width=1, border_color=C.LINE, **kw)

    def _section(self, parent, title, top=32):
        row = ctk.CTkFrame(parent, fg_color="transparent", height=32)
        row.pack(fill="x", pady=(top, SP["m"] - 4))
        row.pack_propagate(False)
        self._label(row, title, 13, "bold", C.SUB).pack(side="left")
        return row

    def _ghost(self, parent, text, command, width=72):
        return ctk.CTkButton(parent, text=text, command=command, width=width, height=28, corner_radius=8,
                             fg_color=C.S2, hover_color=C.S3, border_width=1, border_color=C.LINE,
                             text_color=C.TEXT, text_color_disabled=C.DIM, font=self.font(13))

    def _tool_btn(self, parent, key, command, size=32):
        b = ctk.CTkButton(parent, text="", image=self.ic[key]["normal"], width=size, height=size, corner_radius=8,
                          fg_color="transparent", hover_color=C.S2, command=command)
        b.bind("<Enter>", lambda e: b.configure(image=self.ic[key]["hover"]))
        b.bind("<Leave>", lambda e: b.configure(image=self.ic[key]["normal"]))
        return b

    def _keycap(self, parent, text):
        cap = ctk.CTkFrame(parent, fg_color=C.S2, corner_radius=6, border_width=1, border_color=C.LINE)
        ctk.CTkLabel(cap, text=text, font=self.font(11, "bold", mono=True), text_color=C.SUB, height=20).pack(
            padx=6, pady=1)
        return cap

    def _var(self, key, kind=tk.StringVar):
        """설정 값과 연결된 변수. 같은 키는 같은 변수를 공유해 메인 화면과 설정 창이 항상 일치한다."""
        if key in self.vars:
            return self.vars[key]
        v = kind(value=self.cfg[key])

        def changed(*_):
            try:
                self.cfg[key] = v.get()
            except tk.TclError:
                return
            save_settings(self.cfg)
            if key == "exclude_self":
                self._apply_exclude()
            self._update_meta()
            self._update_toggles()
            self._update_audio_page()
            self._restyle_switches()

        v.trace_add("write", changed)
        self.vars[key] = v
        return v

    def _set_cfg(self, key, value):
        self.cfg[key] = value
        save_settings(self.cfg)
        self._update_meta()

    # ------------------------------------------------------------ 메인 화면
    def _build_ui(self):
        wrap = ctk.CTkFrame(self.root, fg_color="transparent")
        wrap.pack(fill="both", expand=True, padx=SP["xl"], pady=(SP["l"], SP["l"]))

        # 1) 무엇을 녹화할까 — 섹션 줄 오른쪽에 상태 배지 · 폴더 · 설정
        hdr = self._section(wrap, "녹화 대상", top=0)
        self._tool_btn(hdr, "gear", self.open_settings).pack(side="right")
        self._tool_btn(hdr, "folder", lambda: self.open_path(self.cfg["out_dir"])).pack(side="right", padx=(0, 2))
        tiles = ctk.CTkFrame(wrap, fg_color="transparent")
        tiles.pack(fill="x")
        tiles.grid_columnconfigure((0, 1, 2), weight=1, uniform="t")
        self.tiles = {}
        for col, (key, title) in enumerate((("monitor", "전체 화면"), ("region", "영역"), ("window", "창"))):
            self.tiles[key] = self._make_tile(tiles, key, title)
            self.tiles[key]["frame"].grid(row=0, column=col, sticky="nsew",
                                          padx=(0 if col == 0 else SP["xs"], 0 if col == 2 else SP["xs"]))
        self.monitor_bar = ctk.CTkFrame(wrap, fg_color="transparent", height=32)
        self.monitor_bar.pack(fill="x", pady=(SP["m"], 0))
        self.monitor_bar.pack_propagate(False)

        # 2) 녹화 패널
        panel = self._card(wrap)
        panel.pack(fill="x", pady=(32, 0))
        top = ctk.CTkFrame(panel, fg_color="transparent")
        top.pack(fill="x", padx=SP["xl"], pady=(SP["xl"], 0))
        left = ctk.CTkFrame(top, fg_color="transparent")
        left.pack(side="left", anchor="w")
        self.pill = ctk.CTkLabel(left, text="", height=24, corner_radius=12, font=self.font(12, "bold"),
                                 fg_color="transparent", padx=10)
        self.pill.pack(anchor="w", pady=(0, SP["s"]))
        stage = ctk.CTkFrame(left, fg_color="transparent", width=330, height=56)
        stage.pack(anchor="w")
        stage.pack_propagate(False)
        self.time_lbl = Timer(stage, self.font(46, "bold"), self.root)
        self.idle_font = self.font(26, "bold")
        self.idle_lbl = ctk.CTkLabel(stage, text="", font=self.idle_font, text_color=C.TEXT, anchor="w")
        # 누르면 비디오 설정이 열리는 사양 줄 (› 표시와 hover 배경으로 눌러진다는 것을 알린다)
        spec = ctk.CTkFrame(left, fg_color="transparent")
        spec.pack(anchor="w", pady=(0, 0))
        self.meta = ctk.CTkFrame(spec, fg_color="transparent", corner_radius=8, border_width=1,
                                 border_color=C.LINE, cursor="hand2")
        self.meta.pack(side="left")
        # 녹화 중 파일 크기는 사양 줄 바로 옆에 (같은 정보 묶음)
        self.size_lbl = self._label(spec, "", 14, color=C.MUTED, height=26)
        self.size_lbl.pack(side="left")
        self.meta_lbl = self._label(self.meta, "장치 확인 중…", 14, color=C.SUB, anchor="w", height=26)
        self.meta_lbl.pack(side="left", padx=(SP["s"], 2), pady=1)
        self.meta_chev = ctk.CTkLabel(self.meta, text="", image=self.ic["chevron"], height=24)
        self.meta_chev.pack(side="left", padx=(0, SP["s"]))
        ws = (self.meta, self.meta_lbl, self.meta_chev)
        bind_all(ws, "<Button-1>", lambda e: self.rec.state == "idle" and self.open_settings("비디오"))
        bind_all(ws, "<Enter>", lambda e: self.rec.state == "idle" and self.meta.configure(fg_color=C.S2))
        bind_all(ws, "<Leave>", lambda e: self.meta.configure(fg_color="transparent"))

        right = ctk.CTkFrame(top, fg_color="transparent")
        right.pack(side="right")
        self.shot_btn = IconButton(right, self.ic["shot"], self.screenshot,
                                   tip=lambda: "화면 캡처" + (f"  {self.cfg['hk_shot']}" if self.cfg["hk_shot"] else ""))
        self.pause_btn = IconButton(right, self.ic["pause"], self.pause,
                                    tip=lambda: "녹화 중에 쓸 수 있어요" if self.rec.state == "idle" else
                                    ("이어서 녹화" if self.rec.state == "paused" else "일시정지")
                                    + (f"  {self.cfg['hk_pause']}" if self.cfg["hk_pause"] else ""))
        self.rec_btn = IconButton(right, self.ic["rec"], self.toggle_record,
                                  tip=lambda: ("녹화 정지" if self.rec.state != "idle" else "녹화 시작")
                                  + (f"  {self.cfg['hk_record']}" if self.cfg["hk_record"] else ""))
        self.shot_btn.grid(row=0, column=0, padx=(0, SP["s"]))
        self.pause_btn.grid(row=0, column=1, padx=(0, SP["m"]))
        self.rec_btn.grid(row=0, column=2)

        tog = ctk.CTkFrame(panel, fg_color="transparent")
        tog.pack(fill="x", padx=SP["xl"], pady=(SP["xl"], SP["xl"]))
        self.toggles = {}
        for key, label in (("sys_audio", "시스템 소리"), ("mic_audio", "마이크"), ("cursor", "커서")):
            self.toggles[key] = self._make_toggle(tog, key, label)

        # 3) 최근 녹화
        self._section(wrap, "최근 녹화")
        self.recent = ctk.CTkFrame(wrap, fg_color="transparent", height=52)
        self.recent.pack(fill="x")
        self.recent.pack_propagate(False)
        self.highlight_until = 0

        # 하단: 상태 + 단축키
        ctk.CTkFrame(wrap, fg_color=C.LINE, height=1).pack(fill="x", pady=(SP["xl"], SP["m"]))
        foot = ctk.CTkFrame(wrap, fg_color="transparent")
        foot.pack(fill="x")
        self.status = self._label(foot, "", 12, color=C.MUTED, anchor="w")
        self.status.pack(side="left")
        self.keys_bar = ctk.CTkFrame(foot, fg_color="transparent")
        self.keys_bar.pack(side="right")

        self._render_target()
        self._update_hk_hint()
        self._update_toggles()
        self.refresh_files()
        self._update_buttons()

    def _update_stage(self):
        """대기 중에는 '무엇을 녹화할지'를, 녹화 중에는 타이머를 같은 자리에 보여 준다."""
        if not hasattr(self, "idle_lbl"):
            return
        if self.rec.state != "idle":
            self.idle_lbl.place_forget()
            self.time_lbl.place(x=0, rely=0.5, anchor="w")
            return
        mode = self._mode_of_target()
        if mode == "monitor":
            txt = "전체 화면" + (f" · 모니터 {self._mon_idx() + 1}" if len(self.monitors) > 1 else "")
        elif mode == "region":
            txt = "영역 · {}×{}".format(*self.cfg["region"][2:])
        else:
            txt = "창 · " + self.cfg["window"]["title"]
        self.idle_lbl.configure(text=fit_text(txt, self.idle_font, 320, self.root))
        self.time_lbl.place_forget()
        self.idle_lbl.place(x=0, rely=0.5, anchor="w")

    def _make_tile(self, parent, key, title):
        fr = ctk.CTkFrame(parent, fg_color=C.S1, corner_radius=12, border_width=1, border_color=C.LINE, height=64,
                          cursor="hand2")
        fr.pack_propagate(False)
        icon = ctk.CTkLabel(fr, text="", image=self.ic[key]["off"], width=22)
        icon.pack(side="left", padx=(SP["l"], SP["m"]))
        txt = ctk.CTkFrame(fr, fg_color="transparent")
        txt.pack(side="left", fill="x", expand=True)
        t = self._label(txt, title, 13, "bold", anchor="w", height=20)
        t.pack(anchor="w")
        sub = self._label(txt, "", 12, color=C.MUTED, anchor="w", height=18)
        sub.pack(anchor="w")
        badge = ctk.CTkLabel(fr, text="", image=self.ic["red_dot"], width=8, height=8)
        tile = {"frame": fr, "icon": icon, "title": t, "sub": sub, "badge": badge, "hover": False}
        ws = (fr, icon, txt, t, sub)
        bind_all(ws, "<Button-1>", lambda e, k=key: self.on_tile(k))
        bind_all(ws, "<Enter>", lambda e, k=key: self._tile_hover(k, True))
        bind_all(ws, "<Leave>", lambda e, k=key: self._tile_hover(k, False))
        return tile

    def _tile_hover(self, key, on):
        self.tiles[key]["hover"] = on
        self._paint_tiles()

    def _paint_tiles(self):
        """대기: 선택=밝게 / 나머지=보통.  녹화 중: 선택 타일에 빨간 점, 나머지는 잠긴 것처럼 흐리게."""
        cur = self._mode_of_target()
        st = self.rec.state
        busy = st != "idle"
        for key, t in self.tiles.items():
            sel = key == cur
            hover = t["hover"] and not busy
            if busy and not sel:
                t["frame"].configure(fg_color=C.BG, border_color=C.S2, cursor="arrow")
                t["icon"].configure(image=self.ic[key]["dim"])
                t["title"].configure(text_color=C.DIM)
                t["sub"].configure(text_color=C.DIM)
            else:
                t["frame"].configure(fg_color=C.S3 if sel else (C.S2 if hover else C.S1),
                                     border_color=C.LINE_HI if sel else C.LINE,
                                     cursor="arrow" if busy else "hand2")
                t["icon"].configure(image=self.ic[key]["on" if sel else "off"])
                t["title"].configure(text_color=C.TEXT)
                t["sub"].configure(text_color=C.SUB if sel else C.MUTED)
            t["badge"].place_forget()

    def _make_toggle(self, parent, key, label):
        v = self._var(key, tk.BooleanVar)
        b = ctk.CTkButton(parent, text=label, compound="left", width=0, height=28, corner_radius=14,
                          border_width=1, font=self.font(13), command=lambda: v.set(not v.get()))
        b.pack(side="left", padx=(0, SP["s"]))
        return b

    def _update_toggles(self, levels=None):
        """켜짐 = 채운 칩 + 흰 글자, 꺼짐 = 빈 칩 + 회색 글자(아이콘에 사선), 녹화 중 = 잠김(어둡게)."""
        if not hasattr(self, "toggles"):
            return
        busy = self.rec.state != "idle"
        for key, b in self.toggles.items():
            on = bool(self.cfg[key])
            ik = {"sys_audio": "speaker", "mic_audio": "mic", "cursor": "cursor"}[key]
            lit = bool(levels and levels.get(key, 0) > 0.02)
            # 켜짐 = 채운 칩 + 흰 글자, 꺼짐 = 테두리 칩 + 회색 글자 + 사선 아이콘. 모양은 녹화 중에도 그대로.
            # 녹화 중에는 누를 수 없고(화살표 커서), 소리가 들어오는 동안 아이콘이 빨갛게 켜진다 (레벨 표시).
            if busy:
                col = "#a0a3a8" if on else "#55585e"
                img = self.ic[ik]["lit"] if (on and lit) else self.ic[ik]["lock_on" if on else "lock_off"]
                fg, border = ("#222226" if on else "transparent"), ("#2c2c31" if on else "#222226")
            else:
                col = C.TEXT if on else CHIP_OFF
                img = self.ic[ik][on]
                fg, border = (CHIP_ON_BG if on else "transparent"), (CHIP_ON_LINE if on else CHIP_OFF_LINE)
            b.configure(image=img, fg_color=fg, hover_color=CHIP_ON_HOVER if on else C.S2, border_color=border,
                        text_color=col, text_color_disabled=col, state="disabled" if busy else "normal",
                        cursor="arrow" if busy else "hand2")

    # ------------------------------------------------------------ 녹화 대상
    def _mode_of_target(self):
        t = self.cfg["target"]
        return "window" if t == "window" else "region" if t == "region" else "monitor"

    def _render_target(self):
        t = self.cfg["target"]
        if not (t.startswith("monitor:") or t in ("region", "window")) or \
                (t == "region" and not self.cfg.get("region")) or (t == "window" and not self.cfg.get("window")):
            self.cfg["target"] = f"monitor:{self.cfg.get('last_monitor', 0)}"
        idx = self._mon_idx()
        _, _, mw, mh = self.monitors[idx]
        self.tiles["monitor"]["sub"].configure(
            text=f"모니터 {len(self.monitors)}대" if len(self.monitors) > 1 else "주 모니터")
        if self.cfg.get("region"):
            _, _, w, h = self.cfg["region"]
            self.tiles["region"]["sub"].configure(text=f"{w}×{h}")
        else:
            self.tiles["region"]["sub"].configure(text="직접 그리기")
        wi = self.cfg.get("window")
        if wi:
            name = wi["title"]
            self.tiles["window"]["sub"].configure(text=name if len(name) <= 12 else name[:11] + "…")
        else:
            self.tiles["window"]["sub"].configure(text="창 하나만")
        self._paint_tiles()
        self._render_monitor_bar()
        self._update_meta()
        self._update_stage()

    def _mon_idx(self):
        t = self.cfg["target"]
        idx = int(t.split(":")[1]) if t.startswith("monitor:") else int(self.cfg.get("last_monitor", 0))
        return min(max(idx, 0), len(self.monitors) - 1)

    def _render_monitor_bar(self):
        """선택된 대상의 보조 동작: 모니터 번호 / 영역 다시 선택 / 창 바꾸기. 녹화 중에는 안내 문구만."""
        for w in self.monitor_bar.winfo_children():
            w.destroy()
        mode = self._mode_of_target()
        busy = self.rec.state != "idle"
        if busy:
            what = {"monitor": f"모니터 {self._mon_idx() + 1}", "region": "지정한 영역", "window": "선택한 창"}[mode]
            self._label(self.monitor_bar, f"{what} 녹화 중 · 대상과 소리는 멈춘 뒤 바꿀 수 있어요", 12,
                        color=C.MUTED, height=28).pack(side="left")
            return
        if mode == "monitor":
            if len(self.monitors) > 1:
                self._label(self.monitor_bar, "모니터", 12, color=C.MUTED, height=28).pack(side="left",
                                                                                        padx=(0, SP["s"]))
                cur = self._mon_idx()
                for i in range(len(self.monitors)):
                    sel = i == cur
                    ctk.CTkButton(self.monitor_bar, text=str(i + 1), width=32, height=30, corner_radius=8,
                                  fg_color=C.S3 if sel else "transparent", hover_color=C.S2, border_width=1,
                                  border_color=C.LINE_HI if sel else C.LINE,
                                  text_color=C.TEXT if sel else C.SUB, font=self.font(12, "bold"),
                                  command=lambda i=i: self._pick_monitor(i)).pack(side="left", padx=(0, SP["xs"]))
        elif mode == "region":
            x, y, w, h = self.cfg["region"]
            self._label(self.monitor_bar, f"{w}×{h} · 위치 {x}, {y}", 12, color=C.MUTED, height=28).pack(
                side="left")
            self._ghost(self.monitor_bar, "다시 선택", self.select_region).pack(side="right")
        else:
            wi = self.cfg["window"]
            name = wi["title"] if len(wi["title"]) <= 40 else wi["title"][:39] + "…"
            self._label(self.monitor_bar, f"{name}  ·  {wi['exe']}", 12, color=C.MUTED, height=28).pack(side="left")
            self._ghost(self.monitor_bar, "창 바꾸기", self.select_window).pack(side="right")

    def _pick_monitor(self, idx):
        self.cfg["target"] = f"monitor:{idx}"
        self.cfg["last_monitor"] = idx
        save_settings(self.cfg)
        self._render_target()
        self._flash_region(self.monitors[idx])

    def on_tile(self, key):
        if self.rec.state != "idle":
            return
        if key == "monitor":
            self.cfg["target"] = f"monitor:{self._mon_idx()}"
        elif key == "region":
            if self.cfg.get("region") and self.cfg["target"] != "region":
                self.cfg["target"] = "region"
            else:
                self.select_region()
                return
        else:
            if self.cfg.get("window") and self.cfg["target"] != "window" and find_window(self.cfg["window"]):
                self.cfg["target"] = "window"
            else:
                self.select_window()
                return
        save_settings(self.cfg)
        self._render_target()

    def _refresh_targets(self):
        self._render_target()

    def select_region(self):
        if self.rec.state != "idle":
            return

        def done(rect):
            self.root.deiconify()
            if rect:
                self.cfg["region"] = list(rect)
                self.cfg["target"] = "region"
                save_settings(self.cfg)
                self._flash_region(rect)
            self._render_target()

        self.root.withdraw()
        self.root.after(150, lambda: RegionSelector(self.root, done))

    def select_window(self):
        if self.rec.state != "idle":
            return
        wins = []
        for w in list_windows():
            _, _, ww, wh = window_rect(w["hwnd"])
            if ww >= 200 and wh >= 150:  # 너무 작은 창(툴바, 알림 등)은 녹화 대상으로 의미가 없다
                w["size"] = (ww, wh)
                wins.append(w)
        if not wins:
            messagebox.showinfo(APP_NAME, "녹화할 수 있는 창이 없어요.")
            return
        d = ctk.CTkToplevel(self.root, fg_color=C.BG)
        d.title("창 선택")
        d.resizable(False, False)
        d.transient(self.root)
        style_titlebar(d)
        body = ctk.CTkFrame(d, fg_color="transparent", width=520)
        body.pack(fill="both", expand=True, padx=SP["xl"], pady=SP["l"])
        self._label(body, "어떤 창을 녹화할까요?", 15, "bold", anchor="w").pack(anchor="w")
        self._label(body, "고른 창만 녹화돼요. 다른 창에 가려지거나 창을 옮겨도 괜찮아요.", 12, color=C.MUTED,
                    anchor="w").pack(anchor="w", pady=(SP["xs"], SP["m"]))
        if not HAS_WGC:
            self._label(body, "ffmpeg 8 이상이 없어 GDI 방식으로 녹화해요 (게임·브라우저는 검게 나올 수 있음)",
                        11, color=C.AMBER, anchor="w").pack(anchor="w", pady=(0, SP["s"]))
        sbox = ctk.CTkFrame(body, fg_color=C.S1, corner_radius=8, border_width=1, border_color=C.LINE, height=36)
        sbox.pack(fill="x", pady=(0, SP["s"]))
        sbox.pack_propagate(False)
        ctk.CTkLabel(sbox, text="", image=self.ic["search"]).pack(side="left", padx=(SP["m"], 0))
        q = tk.StringVar()
        entry = ctk.CTkEntry(sbox, textvariable=q, height=30, border_width=0, fg_color=C.S1, text_color=C.TEXT,
                             font=self.font(13))
        entry.pack(side="left", fill="x", expand=True, padx=SP["xs"])
        hint = self._label(sbox, "창 이름이나 프로그램으로 찾기", 13, color=C.MUTED, fg_color=C.S1)
        hint.place(x=36, rely=0.5, anchor="w")
        hint.bind("<Button-1>", lambda e: entry.focus_set())
        entry.bind("<FocusIn>", lambda e: sbox.configure(border_color="#6a6a74"))
        entry.bind("<FocusOut>", lambda e: sbox.configure(border_color=C.LINE))
        # 목록은 검색창과 같은 좌우 끝을 쓰도록 바깥 여백이 없는 프레임에 넣는다
        lst = ctk.CTkScrollableFrame(body, width=500, height=340, fg_color="transparent", corner_radius=0,
                                     border_width=0,
                                     scrollbar_button_color=C.S2, scrollbar_button_hover_color=C.S3)
        lst.pack(fill="both", expand=True)
        try:
            lst._parent_canvas.grid_configure(padx=0)
        except Exception:
            pass
        cur_hwnd = (self.cfg.get("window") or {}).get("hwnd")
        icons, by_exe = {}, {}
        for w in wins:
            icons[w["hwnd"]] = exe_icon(w["hwnd"])
            if icons[w["hwnd"]]:
                by_exe.setdefault(w["exe"], icons[w["hwnd"]])
        for w in wins:
            icons[w["hwnd"]] = icons[w["hwnd"]] or by_exe.get(w["exe"]) or monogram(w["exe"] or w["title"])

        def choose(w):
            self.cfg["window"] = {"title": w["title"], "exe": w["exe"], "hwnd": w["hwnd"]}
            self.cfg["target"] = "window"
            save_settings(self.cfg)
            d.destroy()
            self._render_target()
            rect = window_rect(w["hwnd"])
            if rect[2] > 0 and rect[3] > 0:
                self._flash_region(rect)

        def render(*_):
            if q.get():
                hint.place_forget()
            else:
                hint.place(x=36, rely=0.5, anchor="w")
            for c in lst.winfo_children():
                c.destroy()
            needle = q.get().strip().lower()
            shown = [w for w in wins if needle in w["title"].lower() or needle in w["exe"].lower()]
            if not shown:
                self._label(lst, "찾는 창이 없어요", 13, color=C.MUTED).pack(pady=SP["xl"])
            title_font = self.font(13)
            for idx_row, w in enumerate(shown):
                sel = w["hwnd"] == cur_hwnd
                first = idx_row == 0
                base = C.S3 if sel else (C.S2 if first else C.BG)
                row = ctk.CTkFrame(lst, fg_color=base, corner_radius=8, height=44, cursor="hand2")
                row.pack(fill="x", pady=(0, 2))
                row.pack_propagate(False)
                if w["hwnd"] not in icons:
                    got = exe_icon(w["hwnd"])
                    if got:
                        icons[w["exe"]] = got
                    icons[w["hwnd"]] = got or icons.get(w["exe"]) or monogram(w["exe"] or w["title"])
                ic = ctk.CTkLabel(row, text="", image=icons[w["hwnd"]], width=24)
                ic.pack(side="left", padx=(SP["m"], SP["m"]))
                enter_cap = self._keycap(row, "↵") if first else ctk.CTkFrame(row, fg_color="transparent", width=22)
                enter_cap.pack(side="right", padx=(0, SP["m"]))
                size = self._label(row, f"{w['size'][0]}×{w['size'][1]}", 12, color="#6b6e74", width=80, anchor="e")
                size.pack(side="right", padx=(SP["s"], SP["s"]))
                exe_name = w["exe"].replace(".exe", "")
                exe_name = exe_name[:1].upper() + exe_name[1:]
                exe_name = exe_name if len(exe_name) <= 15 else exe_name[:14] + "…"
                exe = self._label(row, exe_name, 12, color=C.MUTED, width=110, anchor="e")
                exe.pack(side="right")
                raw_title = w["title"]
                base = w["exe"].lower().replace(".exe", "")
                if " - " in raw_title:
                    head, tail = raw_title.rsplit(" - ", 1)
                    if head and (tail.lower().replace(" ", "").startswith(base[:5]) or
                                 base.startswith(tail.lower().replace(" ", "")[:5])):
                        raw_title = head
                title = fit_text(raw_title, title_font, 212, self.root)
                t1 = self._label(row, title, 13, "bold" if sel else "normal", anchor="w")
                t1.pack(side="left", fill="x", expand=True)
                ws = (row, ic, size, exe, t1)
                bind_all(ws, "<Button-1>", lambda e, w=w: choose(w))
                if not sel and not first:
                    bind_all(ws, "<Enter>", lambda e, r=row: r.configure(fg_color=C.S2))
                    bind_all(ws, "<Leave>", lambda e, r=row: r.configure(fg_color=C.BG))
            d.bind("<Return>", lambda e: shown and choose(shown[0]))

        q.trace_add("write", render)
        render()
        foot = ctk.CTkFrame(body, fg_color="transparent")
        foot.pack(fill="x", pady=(SP["m"], 0))
        self._label(foot, f"창 {len(wins)}개", 12, color=C.MUTED).pack(side="left")
        self._keycap(foot, "↵").pack(side="left", padx=(SP["m"], SP["xs"]))
        self._label(foot, "선택", 12, color=C.MUTED).pack(side="left")
        self._ghost(foot, "취소  Esc", d.destroy, 88).pack(side="right")
        d.bind("<Escape>", lambda e: d.destroy())
        d.after(10, lambda: d.winfo_exists() and (d.lift(), d.focus_force()))
        d.after(250, lambda: d.winfo_exists() and (d.grab_set(), entry.focus_set(),
                                                   exclude_from_capture(d, bool(self.cfg["exclude_self"]))))

    def _flash_region(self, rect):
        b = Border(self.root, rect, C.SUB)
        self.root.after(700, b.destroy)

    # ------------------------------------------------------------ 설정 창
    def open_settings(self, page="일반"):
        if self.settings_win and self.settings_win.winfo_exists():
            self.settings_win.lift()
            self.settings_win.focus_force()
            self._show_page(page)
            return
        d = self.settings_win = ctk.CTkToplevel(self.root, fg_color=C.BG)
        d.title("설정")
        d.resizable(False, False)
        d.transient(self.root)
        style_titlebar(d)
        nav = ctk.CTkFrame(d, fg_color=C.S1, corner_radius=0, width=150)
        nav.pack(side="left", fill="y")
        nav.pack_propagate(False)
        ctk.CTkFrame(d, fg_color=C.LINE, width=1, corner_radius=0).pack(side="left", fill="y")
        ctk.CTkFrame(nav, fg_color="transparent", height=SP["xl"] - 4).pack()
        self.pages, self.nav_btns = {}, {}
        content = ctk.CTkFrame(d, fg_color="transparent", width=440, height=500)
        content.pack(side="left", fill="both", expand=True)
        content.pack_propagate(False)
        for name, fn in (("일반", self._page_general), ("비디오", self._page_video), ("오디오", self._page_audio),
                         ("단축키", self._page_hotkeys)):
            b = ctk.CTkButton(nav, text=name, anchor="w", height=32, corner_radius=8, fg_color="transparent",
                              hover_color=C.S2, text_color=C.SUB, font=self.font(13),
                              command=lambda n=name: self._show_page(n))
            b.pack(fill="x", padx=SP["s"], pady=1)
            self.nav_btns[name] = b
            pg = ctk.CTkFrame(content, fg_color="transparent")
            inner = ctk.CTkFrame(pg, fg_color="transparent")
            inner.pack(fill="both", expand=True, padx=SP["xl"], pady=SP["xl"])
            self._label(inner, name, 15, "bold", anchor="w").pack(anchor="w", pady=(0, SP["s"]))
            fn(inner)
            self.pages[name] = pg
        self._label(nav, "변경 사항은 바로 저장돼요", 12, color=C.MUTED, wraplength=120, justify="left").pack(
            side="bottom", anchor="w", padx=SP["l"], pady=SP["l"])
        self._show_page(page)
        d.bind("<Escape>", lambda e: d.destroy())
        d.after(10, lambda: d.winfo_exists() and (d.lift(), d.focus_force()))
        d.after(250, lambda: d.winfo_exists() and exclude_from_capture(d, bool(self.cfg["exclude_self"])))

    def _show_page(self, name):
        for n, pg in self.pages.items():
            pg.pack_forget()
            self.nav_btns[n].configure(fg_color=C.S3 if n == name else "transparent",
                                       text_color=C.TEXT if n == name else C.SUB)
        self.pages[name].pack(fill="both", expand=True)

    def _row(self, parent, title, desc=None):
        """설정 한 줄. 모든 줄이 56px 간격으로 같은 리듬을 갖는다."""
        row = ctk.CTkFrame(parent, fg_color="transparent", height=56)
        row.pack(fill="x")
        row.pack_propagate(False)
        txt = ctk.CTkFrame(row, fg_color="transparent")
        txt.pack(side="left", anchor="w")
        t = self._label(txt, title, 13, anchor="w", height=20)
        t.pack(anchor="w")
        d = None
        if desc is not None:
            d = self._label(txt, desc, 12, color=C.MUTED, anchor="w", height=18)
            d.pack(anchor="w")
        row.title_lbl = t
        return row, d

    def _switch(self, parent, key):
        v = self._var(key, tk.BooleanVar)
        sw = ctk.CTkSwitch(parent, text="", variable=v, onvalue=True, offvalue=False, width=38, switch_width=38,
                           switch_height=20, progress_color="#e6e6e9", fg_color="#4a4a50", border_width=1,
                           border_color="#4a4a50")
        try:  # CTkSwitch는 글자 칸(빈 칸이어도 6px+)을 오른쪽에 두므로 없애서 다른 컨트롤과 끝을 맞춘다
            sw._text_label.grid_forget()
            sw.grid_columnconfigure(1, minsize=0)
            sw.grid_columnconfigure(2, minsize=0)
        except Exception:
            pass
        self.switches = [s for s in getattr(self, "switches", []) if s[0].winfo_exists()]
        self.switches.append((sw, key))
        self._style_switch(sw, key)
        return sw

    def _style_switch(self, sw, key):
        on = bool(self.cfg[key])
        sw.configure(button_color="#18181b" if on else "#9a9aa0", button_hover_color="#2a2a2e" if on else "#b0b0b5",
                     border_color="#e6e6e9" if on else "#4a4a50")

    def _restyle_switches(self):
        for sw, key in getattr(self, "switches", []):
            try:
                self._style_switch(sw, key)
            except tk.TclError:
                pass

    OPT_W = 200

    def _option(self, parent, values, current, command, width=None):
        m = ctk.CTkOptionMenu(parent, values=values, command=command, width=width or self.OPT_W, height=28,
                              corner_radius=8, fg_color=C.S2, button_color=C.S2, button_hover_color=C.S3,
                              dropdown_fg_color=C.S2, dropdown_hover_color=C.S3, dropdown_text_color=C.TEXT,
                              text_color=C.TEXT, font=self.font(13), dropdown_font=self.font(13),
                              dynamic_resizing=False)
        m.set(current)
        return m

    def _seg(self, parent, values, current, command):
        s = ctk.CTkSegmentedButton(parent, values=values, command=command, height=28, corner_radius=8,
                                   font=self.font(13), fg_color=C.S2, selected_color="#45454c",
                                   selected_hover_color="#4f4f57", unselected_color=C.S2, unselected_hover_color=C.S3,
                                   text_color=C.TEXT, border_width=2, width=self.OPT_W, dynamic_resizing=False)
        s.set(current)
        return s

    def _page_general(self, p):
        row, self.out_lbl = self._row(p, "저장 폴더", "")
        self._ghost(row, "폴더 바꾸기…", self.browse_dir, self.OPT_W).pack(side="right")
        self.out_lbl.configure(cursor="hand2")
        self.out_lbl.bind("<Button-1>", lambda e: self.open_path(self.cfg["out_dir"]))
        self.out_lbl.bind("<Enter>", lambda e: self.out_lbl.configure(text_color=C.TEXT))
        self.out_lbl.bind("<Leave>", lambda e: self.out_lbl.configure(text_color=C.MUTED))
        self._update_out_lbl()
        row, _ = self._row(p, "카운트다운", "녹화 시작 전 대기")
        cur = next((k for k, v in COUNTDOWN_OPTS.items() if v == int(self.cfg["countdown"] or 0)), "끔")
        self._seg(row, list(COUNTDOWN_OPTS), cur,
                  lambda v: self._set_cfg("countdown", COUNTDOWN_OPTS[v])).pack(side="right")
        row, _ = self._row(p, "자동 정지", "정한 시간이 지나면 녹화를 멈춰요")
        cur = next((k for k, v in LIMIT_OPTS.items() if v == int(self.cfg["time_limit_min"] or 0)), "끔")
        self._option(row, list(LIMIT_OPTS), cur,
                     lambda v: self._set_cfg("time_limit_min", LIMIT_OPTS[v])).pack(side="right")
        for key, title, desc in (("exclude_self", "miyaRec 창 숨기기", "녹화 영상에 이 프로그램이 찍히지 않아요"),
                                 ("beep", "효과음", "시작·정지·캡처할 때 짧은 소리"),
                                 ("open_after", "녹화 후 바로 재생", "저장이 끝나면 영상을 열어요")):
            row, _ = self._row(p, title, desc)
            self._switch(row, key).pack(side="right")

    def _page_video(self, p):
        row, _ = self._row(p, "프레임", "초당 프레임 수 (fps)")
        self._seg(row, ["24", "30", "60", "120"], str(self.cfg["fps"]),
                  lambda v: self._set_cfg("fps", int(v))).pack(side="right")
        row, _ = self._row(p, "화질", "높을수록 선명하고 파일이 커져요")
        self._seg(row, ["낮음", "보통", "높음"], self.cfg["quality"],
                  lambda v: self._set_cfg("quality", v)).pack(side="right")
        row, self.enc_desc = self._row(p, "인코더", self.enc_desc_text)
        self._option(row, ["자동", "NVIDIA", "AMD", "Intel", "CPU"], self.cfg["encoder"],
                     lambda v: (self._set_cfg("encoder", v), self._update_enc_desc())).pack(side="right")
        self._update_enc_desc()
        row, _ = self._row(p, "캡처 방식", "자동이면 가장 빠른 방식을 골라요")
        self._option(row, ["자동", "GPU", "GDI"], self.cfg["capture"],
                     lambda v: self._set_cfg("capture", v)).pack(side="right")

    def _update_enc_desc(self):
        if self.probed:
            enc = self.rec.pick_encoder()
            self.enc_desc_text = "지금: " + {"h264_nvenc": "그래픽카드 (NVIDIA)", "h264_amf": "그래픽카드 (AMD)",
                                             "h264_qsv": "그래픽카드 (Intel)"}.get(enc, "CPU")
        try:
            if getattr(self, "enc_desc", None) is not None:
                self.enc_desc.configure(text=self.enc_desc_text)
        except tk.TclError:
            pass

    def _audio_row(self, p, key, gain_key, title, desc):
        row, _ = self._row(p, title, desc)
        self._switch(row, key).pack(side="right")
        vrow, _ = self._row(p, "볼륨")
        vol = vrow.title_lbl
        vol.configure(text_color=C.MUTED)
        vol.master.pack_configure(padx=(SP["l"], 0))
        line = ctk.CTkFrame(vrow, fg_color="transparent", width=self.OPT_W, height=28)
        line.pack(side="right")
        line.pack_propagate(False)
        pct = self._label(line, f"{self.cfg[gain_key]}%", 12, color=C.SUB, width=40, anchor="e")
        pct.pack(side="right")
        sl = ctk.CTkSlider(line, from_=0, to=100, number_of_steps=20, variable=self._var(gain_key, tk.IntVar),
                           height=14, button_color=C.TEXT, button_hover_color="#ffffff", progress_color=C.SUB,
                           fg_color=C.S3, command=lambda v, lb=pct: lb.configure(text=f"{int(v)}%"))
        sl.pack(side="left", fill="x", expand=True, padx=(0, SP["xs"]))
        self.audio_rows[key] = (sl, pct, vol, row.title_lbl)

    def _update_audio_page(self):
        """소리를 끄면 볼륨 슬라이더도 잠근다 (꺼짐과 비활성의 차이를 보여준다)."""
        for key, (sl, pct, vol, title) in getattr(self, "audio_rows", {}).items():
            try:
                on = bool(self.cfg[key])
                sl.configure(state="normal" if on else "disabled", button_color=C.TEXT if on else C.DIM,
                             progress_color=C.SUB if on else C.S3)
                pct.configure(text_color=C.SUB if on else C.DIM)
                vol.configure(text_color=C.MUTED if on else C.DIM)
                title.configure(text_color=C.TEXT)
            except tk.TclError:
                pass
        try:
            if getattr(self, "mic_menu", None) is not None and self.mic_menu.winfo_exists():
                on = bool(self.cfg["mic_audio"])
                self.mic_menu.configure(state="normal" if on else "disabled",
                                        text_color=C.TEXT, text_color_disabled="#5a5d63", fg_color=C.S2 if on else C.S1,
                                        button_color=C.S2 if on else C.S1)
                self.mic_row_title.configure(text_color=C.TEXT if on else C.DIM)
                self.mic_row_desc.configure(text_color=C.MUTED if on else C.DIM)
        except tk.TclError:
            pass

    def _page_audio(self, p):
        self.audio_rows = {}
        self._audio_row(p, "sys_audio", "sys_gain", "시스템 소리", "게임·영상 등 PC에서 나는 소리")
        self._audio_row(p, "mic_audio", "mic_gain", "마이크", "내 목소리를 함께 녹음해요")
        self._update_audio_page()
        self.mic_names = {"기본 장치": ""}
        try:
            import soundcard as sc
            for m in sc.all_microphones():
                self.mic_names[m.name] = m.id
        except Exception:
            pass
        cur = next((n for n, i in self.mic_names.items() if i == self.cfg["mic_id"]), "기본 장치")
        row, self.mic_row_desc = self._row(p, "마이크 장치", "녹음에 쓸 마이크")
        self.mic_row_title = row.title_lbl

        def mic_changed(v):
            self.cfg["mic_id"] = self.mic_names.get(v, "")
            save_settings(self.cfg)

        self.mic_menu = self._option(row, list(self.mic_names), cur, mic_changed)
        self.mic_menu.pack(side="right")
        self._update_audio_page()

    def _hk_map(self):
        return {"record": self.cfg["hk_record"], "pause": self.cfg["hk_pause"], "shot": self.cfg["hk_shot"]}

    def _page_hotkeys(self, p):
        for label, key in (("녹화 시작 / 정지", "hk_record"), ("일시정지 / 재개", "hk_pause"),
                           ("화면 캡처", "hk_shot")):
            row, _ = self._row(p, label)
            self._hotkey_field(row, key).pack(side="right")
        self._label(p, "칸을 누른 뒤 원하는 키를 누르세요 · Backspace 해제 · Esc 취소", 12, color=C.MUTED,
                    anchor="w").pack(anchor="w", pady=(SP["m"], 0))
        self.hk_warn = self._label(p, "", 11, color=C.AMBER, anchor="w")
        self.hk_warn.pack(anchor="w", pady=(SP["xs"], 0))
        self._check_hotkeys()

    def _hotkey_field(self, parent, key):
        """키캡 칩으로 단축키를 보여 주고, 누르면 다음 키 입력을 받는 필드."""
        fr = ctk.CTkFrame(parent, fg_color=C.S2, corner_radius=8, border_width=1, border_color=C.LINE,
                          width=self.OPT_W, height=32, cursor="hand2")
        fr.pack_propagate(False)
        inner = ctk.CTkFrame(fr, fg_color="transparent")
        inner.place(relx=0.5, rely=0.5, anchor="center")
        state = {"capturing": False}
        top = parent.winfo_toplevel()

        def draw():
            for w in inner.winfo_children():
                w.destroy()
            if state["capturing"]:
                self._label(inner, "키를 누르세요…", 13, color=C.SUB).pack()
            elif self.cfg[key]:
                for i, part in enumerate(self.cfg[key].split("+")):
                    if i:
                        self._label(inner, "+", 12, color=C.MUTED).pack(side="left", padx=2)
                    cap = self._keycap(inner, part)
                    cap.pack(side="left")
                    cap.bind("<Button-1>", start)
                    for c in cap.winfo_children():
                        c.bind("<Button-1>", start)
            else:
                self._label(inner, "없음", 13, color=C.MUTED).pack()
            for w in inner.winfo_children():
                w.bind("<Button-1>", start)

        def finish(hk=None, cancel=False):
            state["capturing"] = False
            top.unbind("<KeyPress>")
            fr.configure(border_color=C.LINE)
            if not cancel:
                self.cfg[key] = hk
                save_settings(self.cfg)
                self.hotkeys.set_keys(self._hk_map())
                self.root.after(300, self._check_hotkeys)
            draw()

        def on_key(ev):
            if ev.keysym == "Escape":
                finish(cancel=True)
            elif ev.keysym in ("BackSpace", "Delete") and not ev.state & 0x5:
                finish("")
            else:
                hk = event_to_hotkey(ev)
                if hk:
                    finish(hk)
            return "break"

        def start(e=None):
            state["capturing"] = True
            fr.configure(border_color=C.SUB)
            draw()
            top.focus_set()
            top.bind("<KeyPress>", on_key)

        fr.bind("<Button-1>", start)
        inner.bind("<Button-1>", start)
        draw()
        return fr

    # ------------------------------------------------------------ 표시 갱신
    def _set_pill(self, kind):
        """상태 배지는 '알릴 것이 있을 때'만 보인다: 준비 중 / 녹화 중 / 일시정지 / 저장 중."""
        txt, fg, col, img = {
            "idle": (" 준비됨  ", "#212125", "#b0b3b8", "pill_idle"),
            "loading": ("준비 중…  ", C.S2, C.MUTED, None),
            "rec": (" 녹화 중  ", C.RED_DIM, C.RED, "pill_rec"),
            "rec2": (" 녹화 중  ", C.RED_DIM, C.RED, "pill_rec2"),
            "paused": (" 일시정지  ", C.AMBER_DIM, C.AMBER, "pill_pause"),
            "saving": ("저장 중…  ", C.S2, C.SUB, None),
        }[kind]
        self.pill.configure(text=("  " + txt) if txt and not img else txt, fg_color=fg, text_color=col,
                            image=self.ic[img] if img else "", compound="left")

    def _update_meta(self):
        if not hasattr(self, "meta_lbl") or self.rec.state != "idle":
            return
        rect = self.rec.resolve_target()
        res = f"{rect[2]}×{rect[3]}" if rect else "창을 찾을 수 없어요"
        self.meta_lbl.configure(text=f"{res}  ·  {self.cfg['fps']}fps  ·  {self.cfg['quality']} 화질")

    def _update_out_lbl(self):
        if getattr(self, "out_lbl", None) is None:
            return
        try:
            self.out_lbl.configure(text=short_path(self.cfg["out_dir"]))
        except tk.TclError:
            pass

    def _update_hk_hint(self):
        for w in self.keys_bar.winfo_children():
            w.destroy()
        for key, name in (("hk_record", "녹화"), ("hk_pause", "일시정지"), ("hk_shot", "캡처")):
            if self.cfg[key]:
                for i, part in enumerate(self.cfg[key].split("+")):
                    if i:
                        self._label(self.keys_bar, "+", 11, color="#6b6e74").pack(side="left", padx=2)
                    self._keycap(self.keys_bar, part).pack(side="left", padx=(SP["m"] if i == 0 else 0, 0))
                self._label(self.keys_bar, name, 12, color=C.MUTED).pack(side="left", padx=(SP["xs"], 0))

    def _status(self, text, color=C.MUTED):
        self.status.configure(text=text, text_color=color)

    def browse_dir(self):
        d = filedialog.askdirectory(initialdir=self.cfg["out_dir"])
        if d:
            self.cfg["out_dir"] = os.path.normpath(d)
            save_settings(self.cfg)
            self._update_out_lbl()
            self.refresh_files()

    def _apply_exclude(self):
        exclude_from_capture(self.root, bool(self.cfg["exclude_self"]))

    def _check_hotkeys(self):
        self._update_hk_hint()
        try:
            if getattr(self, "hk_warn", None) is not None:
                self.hk_warn.configure(text=("다른 프로그램이 이미 쓰는 키: " + ", ".join(self.hotkeys.failed))
                                       if self.hotkeys.failed else "")
        except tk.TclError:
            pass

    def _update_buttons(self):
        st = self.rec.state
        active = st in ("recording", "paused")
        self.rec_btn.set(self.ic["stop" if active else "rec"], "disabled" if st == "saving" else "normal")
        self.pause_btn.set(self.ic["play" if st == "paused" else "pause"], "normal" if active else "disabled")
        self.pause_btn.grid()
        self.time_lbl.configure(text_color={"recording": C.TEXT, "paused": C.AMBER, "saving": C.SUB}.get(st, TIMER_IDLE))
        self.meta.configure(cursor="arrow" if st != "idle" else "hand2")
        self._update_stage()
        if st == "idle":
            self.meta_chev.pack(side="left", padx=(0, SP["s"]))
            self.meta.configure(border_color=C.LINE)
            self.meta_lbl.pack_configure(padx=(SP["s"], 2))
        else:
            self.meta_chev.pack_forget()
            self.meta.configure(border_color=C.S1)
            self.meta_lbl.pack_configure(padx=(0, 0))
        self._update_toggles()
        self._paint_tiles()
        self._render_monitor_bar()
        if st != getattr(self, "_last_state", None):
            self._last_state = st
            self.refresh_files()
        if st == "recording":
            self._set_pill("rec")
        elif st == "paused":
            self._set_pill("paused")
        elif st == "saving":
            self._set_pill("saving")
        else:
            self._set_pill("idle" if self.probed else "loading")

    # ------------------------------------------------------------ 최근 녹화
    def _highlight_new(self):
        """방금 저장된 파일을 목록 첫 줄에서 1.5초 동안 밝게 보여 준다."""
        self.highlight_until = time.time() + 4
        self.refresh_files()
        self.root.after(4100, self.refresh_files)

    def _thumb(self, path):
        """영상은 0.5초 지점, 사진은 그 자체로 64×36 썸네일을 만든다 (백그라운드, 캐시).
        영상이면 왼쪽 아래에 ▶ 글리프를 얹고, 길이(초)도 함께 기록한다."""
        key = hashlib.md5(f"{path}|{os.path.getmtime(path)}".encode()).hexdigest()
        if key in self.thumbs:
            return self.thumbs[key]
        tp = os.path.join(THUMB_DIR, key + ".png")
        dp = os.path.join(THUMB_DIR, key + ".dur")
        if os.path.exists(tp):
            try:
                im = Image.open(tp).convert("RGBA")
                dur = float(open(dp).read()) if os.path.exists(dp) else None
                self.thumbs[key] = (ctk.CTkImage(light_image=im, dark_image=im, size=(72, 40)), dur)
                return self.thumbs[key]
            except Exception:
                pass
        if key not in self.thumb_jobs:
            self.thumb_jobs.add(key)

            def work():
                try:
                    W, H = 128, 72
                    if path.lower().endswith(".png"):
                        src = Image.open(path).convert("RGB")
                    else:
                        raw = os.path.join(THUMB_DIR, key + "_raw.png")
                        p = run_quiet([FFMPEG, "-hide_banner", "-y", "-ss", "0.5", "-i", path, "-frames:v", "1",
                                       "-vf", "scale=256:-2", raw], 30)
                        src = Image.open(raw).convert("RGB")
                        os.remove(raw)
                        m = re.search(r"Duration: (\d+):(\d+):(\d+\.\d+)", p.stderr or "")
                        if m:
                            sec = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
                            open(dp, "w").write(str(sec))
                    src.thumbnail((W, H))
                    im = Image.new("RGBA", (W, H), _rgba(C.S2))
                    im.paste(src, ((W - src.width) // 2, (H - src.height) // 2))
                    if not path.lower().endswith(".png"):
                        dr = ImageDraw.Draw(im)
                        dr.rounded_rectangle([6, H - 26, 30, H - 6], radius=5, fill=(15, 15, 17, 210))
                        dr.polygon([(14, H - 21), (14, H - 11), (23, H - 16)], fill=(244, 244, 245, 255))
                    im = round_corners(im, 8)
                    im.save(tp)
                except Exception:
                    pass
                self.events.put(("thumb", None))

            threading.Thread(target=work, daemon=True).start()
        return None

    def refresh_files(self):
        if not hasattr(self, "recent"):
            return
        for w in self.recent.winfo_children():
            w.destroy()
        try:
            d = self.cfg["out_dir"]
            items = [os.path.join(d, f) for f in os.listdir(d) if f.lower().endswith((".mp4", ".png"))]
            items.sort(key=os.path.getmtime, reverse=True)
        except Exception:
            items = []
        self.recent.configure(height=max(1, min(3, len(items))) * 64 - SP["s"])
        if not items:
            busy = self.rec.state != "idle"
            msg = "녹화를 멈추면 여기에 저장돼요" if busy else "아직 녹화한 영상이 없어요 · 빨간 버튼을 누르면 시작돼요"
            box = ctk.CTkFrame(self.recent, fg_color="transparent", corner_radius=10, border_width=1,
                               border_color=C.LINE)
            box.place(x=0, y=0, relwidth=1, relheight=1)
            self._label(box, msg, 13, color=C.MUTED).place(relx=0.5, rely=0.5, anchor="center")
            return
        now = time.time()
        for i, p in enumerate(items[:3]):
            hl = i == 0 and now < self.highlight_until
            row = ctk.CTkFrame(self.recent, fg_color=C.S3 if hl else C.S1, corner_radius=10, border_width=1,
                               border_color=C.LINE_HI if hl else C.LINE, height=56, cursor="hand2")
            row.pack(fill="x", pady=(0, SP["s"]))
            row.pack_propagate(False)
            t = self._thumb(p)
            th, dur = t if t else (None, None)
            thumb = ctk.CTkLabel(row, text="", image=th, width=72, height=40, fg_color="transparent")
            thumb.pack(side="left", padx=(SP["s"], SP["m"]))
            mt = datetime.fromtimestamp(os.path.getmtime(p))
            kind = "스크린샷" if p.lower().endswith(".png") else "녹화"
            h12 = mt.hour % 12 or 12
            when = f"{'오전' if mt.hour < 12 else '오후'} {h12}:{mt.minute:02d}"
            if mt.date() != datetime.now().date():
                when = f"{mt.month}/{mt.day} " + when
            nm = self._label(row, f"{kind} · {when}", 13, anchor="w")
            nm.pack(side="left")
            parts = ["저장됨"] if hl else []
            if dur:
                parts.append(f"{int(dur // 60)}:{int(dur % 60):02d}")
            parts.append(fmt_size(os.path.getsize(p)))
            meta = self._label(row, "  ·  ".join(parts), 11, color=C.TEXT if hl else C.MUTED)
            meta.pack(side="right", padx=SP["m"])
            acts = ctk.CTkFrame(row, fg_color="transparent")
            b_open = self._tool_btn(acts, "play_s", lambda p=p: self.open_path(p), 28)
            b_open.pack(side="left")
            b_dir = self._tool_btn(acts, "folder_s", lambda p=p: self.reveal(p), 28)
            b_dir.pack(side="left", padx=(2, 0))
            ws = (row, thumb, nm, meta)

            def enter(e, r=row, a=acts, m=meta):
                r.configure(fg_color=C.S2)
                m.pack_forget()
                a.pack(side="right", padx=SP["s"])

            def leave(e, r=row, a=acts, m=meta):
                x, y = r.winfo_pointerxy()
                w = r.winfo_containing(x, y)
                if w is not None and str(w).startswith(str(r)):
                    return
                r.configure(fg_color=C.S1)
                a.pack_forget()
                m.pack(side="right", padx=SP["m"])

            bind_all(ws, "<Double-Button-1>", lambda e, p=p: self.open_path(p))
            bind_all(ws + (acts, b_open, b_dir), "<Enter>", enter)
            bind_all(ws + (acts, b_open, b_dir), "<Leave>", leave)

    def reveal(self, p):
        try:
            subprocess.Popen(["explorer", "/select,", os.path.normpath(p)])
        except Exception:
            self.open_path(os.path.dirname(p))

    def open_path(self, p):
        try:
            if not os.path.splitext(p)[1]:
                os.makedirs(p, exist_ok=True)
            os.startfile(p)
        except Exception as e:
            messagebox.showerror(APP_NAME, str(e))

    # ------------------------------------------------------------ 녹화 동작
    def toggle_record(self):
        if self.rec.state == "idle":
            self.start_record()
        elif self.rec.state in ("recording", "paused"):
            self.stop()

    def start_record(self):
        if self.rec.state != "idle" or getattr(self, "_counting", False):
            return
        n = int(self.cfg["countdown"] or 0)
        if n > 0:
            self._counting = True
            self._countdown(n)
        else:
            self._do_start()

    def _countdown(self, n):
        if not hasattr(self, "_cd_win") or not self._cd_win.winfo_exists():
            rect = self.rec.resolve_target() or self.monitors[0]
            w = self._cd_win = tk.Toplevel(self.root)
            w.overrideredirect(True)
            w.attributes("-topmost", True)
            w.attributes("-transparentcolor", "#010203")
            size = 200
            cv = self._cd_cv = tk.Canvas(w, width=size, height=size, bg="#010203", highlightthickness=0)
            cv.pack()
            cv.create_oval(4, 4, size - 4, size - 4, fill=C.S1, outline=C.LINE_HI, width=2)
            self._cd_text = cv.create_text(size // 2, size // 2 - 6, fill=C.TEXT, font=(UI_FONT, 72, "bold"))
            cv.create_text(size // 2, size - 46, fill=C.MUTED, text="녹화 준비", font=(UI_FONT, 12))
            w.update_idletasks()
            exclude_from_capture(w)
            x, y, rw, rh = rect
            w.geometry(f"+{x + rw // 2 - size // 2}+{y + rh // 2 - size // 2}")
        if n <= 0:
            self._cd_win.destroy()
            self._counting = False
            self._do_start()
            return
        self._cd_cv.itemconfigure(self._cd_text, text=str(n))
        self.root.after(1000, lambda: self._countdown(n - 1))

    def _do_start(self):
        self._status("")
        self.rec_btn.set(state="disabled")
        self.root.update_idletasks()
        err = self.rec.start()
        self.rec_btn.set(state="normal")
        if err:
            self._status("녹화를 시작하지 못했어요", C.RED)
            messagebox.showerror(APP_NAME, err)
            return
        if self.cfg["beep"]:
            threading.Thread(target=beep, args=("start",), daemon=True).start()
        if self.cfg["target"] == "region":
            self.border = Border(self.root, self.rec.rect, C.RED)
        x, y, w, h = self.rec.rect
        self.meta_lbl.configure(text=f"{w}×{h}  ·  {self.cfg['fps']}fps  ·  {self.cfg['quality']} 화질")
        self.limit_stopped = False
        self._update_buttons()

    def pause(self):
        if self.rec.state not in ("recording", "paused"):
            return
        err = self.rec.pause()
        if err:
            messagebox.showerror(APP_NAME, err)
        if self.border:
            self.border.set_color(C.AMBER if self.rec.state == "paused" else C.RED)
        self._update_buttons()

    def stop(self):
        if self.rec.state not in ("recording", "paused"):
            return
        if self.border:
            self.border.destroy()
            self.border = None
        if self.cfg["beep"]:
            threading.Thread(target=beep, args=("stop",), daemon=True).start()
        self.rec.stop(lambda ok, msg: self.events.put(("saved", (ok, msg))))
        self._update_buttons()

    def screenshot(self):
        os.makedirs(self.cfg["out_dir"], exist_ok=True)
        path = os.path.join(self.cfg["out_dir"], f"miyaRec {datetime.now():%Y-%m-%d %H-%M-%S-%f}"[:-3] + ".png")
        mouse = "1" if self.cfg["cursor"] else "0"
        hwnd = None
        if self.cfg["target"] == "window":
            hwnd = self.rec.hwnd if self.rec.state != "idle" else find_window(self.cfg.get("window"))
            if not hwnd:
                self._status("캡처하지 못했어요 · 창을 찾을 수 없어요", C.RED)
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

    # ------------------------------------------------------------ 장치 확인
    def _probe(self):
        enc = probe_encoders()
        dims = probe_dda_outputs(len(self.monitors))
        dda = {}
        mon_dims = [(w, h) for (_, _, w, h) in self.monitors]
        if all(d is not None for d in dims) and dims == mon_dims:
            dda = {i: i for i in range(len(dims))}
        else:
            for i, d in enumerate(dims):
                if d is not None and i < len(mon_dims) and d == mon_dims[i]:
                    dda[i] = i
        self.events.put(("probed", (enc, dda)))

    def log(self, text):
        pass  # 엔진 내부 로그는 화면에 노출하지 않는다 (logs/ 폴더에 기록됨)

    def _levels(self):
        mixer = self.rec.mixer
        if not mixer or self.rec.state != "recording":
            return {}
        srcs = mixer.sources
        out, i = {}, 0
        if self.cfg["sys_audio"] and i < len(srcs):
            out["sys_audio"] = srcs[i].level
            i += 1
        if self.cfg["mic_audio"] and i < len(srcs):
            out["mic_audio"] = srcs[i].level
        return out

    # ------------------------------------------------------------ 이벤트 루프
    def _tick(self):
        try:
            while True:
                kind, data = self.events.get_nowait()
                if kind == "hotkey":
                    {"record": self.toggle_record, "pause": self.pause, "shot": self.screenshot}[data]()
                elif kind == "probed":
                    self.encoders, self.dda_map = data
                    self.probed = True
                    self._update_enc_desc()
                    self._update_meta()
                    self._update_buttons()
                    if self.hotkeys.failed:
                        self._status(f"단축키 {', '.join(self.hotkeys.failed)}를 다른 프로그램이 쓰고 있어요 · ⚙에서 변경",
                                     C.AMBER)
                elif kind == "saved":
                    ok, msg = data
                    self._update_buttons()
                    self.time_lbl.configure(text="00:00:00")
                    self._update_meta()
                    if ok:
                        self._status("")
                        self._highlight_new()
                        if self.cfg["open_after"]:
                            self.open_path(msg)
                    else:
                        self._status("저장하지 못했어요", C.RED)
                        messagebox.showerror(APP_NAME, msg)
                elif kind == "shot":
                    if data:
                        self._highlight_new()
                    else:
                        self._status("캡처하지 못했어요", C.RED)
                elif kind == "thumb":
                    self.refresh_files()
        except queue.Empty:
            pass

        st = self.rec.state
        if st in ("recording", "paused"):
            el = self.rec.elapsed()
            self.time_lbl.configure(text=fmt_time(el))
            sz = self.rec.current_size()
            self.size_lbl.configure(text=f"  ·  {fmt_size(sz)}" if sz else "")
            if st == "recording":
                self.blink = not self.blink
                self._set_pill("rec" if self.blink else "rec2")
                self._update_toggles(self._levels())
            if st == "recording" and self.rec.proc and self.rec.proc.poll() is not None:
                self._status("ffmpeg가 멈춰서 지금까지 녹화한 부분을 저장해요", C.AMBER)
                self.stop()
            limit = int(self.cfg["time_limit_min"] or 0)
            if limit and st == "recording" and el >= limit * 60 and not self.limit_stopped:
                self.limit_stopped = True
                self.stop()
        else:
            self.size_lbl.configure(text="")
        self.root.after(250 if st != "recording" else 400, self._tick)

    def on_close(self):
        if self.rec.state in ("recording", "paused"):
            if not messagebox.askyesno(APP_NAME, "녹화 중이에요. 저장하고 끝낼까요?"):
                return
            done = threading.Event()
            self.rec.stop(lambda ok, msg: done.set())
            self.root.update()
            done.wait(120)
        save_settings(self.cfg)
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except Exception:
        pass
    App().run()
