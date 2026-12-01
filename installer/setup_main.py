"""miyaRec 설치 프로그램 (miyaRec-Setup-x.y.z.exe).

Python이 없는 PC에도 설치된다. 안에 든 payload.zip(실행 파일판 + ffmpeg)을 풀고,
시작 메뉴·바탕화면 바로가기와 '설치된 앱' 등록 정보를 만든다.
시험용 숨은 옵션: --dir <폴더> --tag <이름>  (실제 설치본을 건드리지 않고 시험할 때)
"""
import ctypes
import json
import os
import subprocess
import sys
import threading
import tkinter as tk
import winreg
import zipfile
from tkinter import ttk

try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
except Exception:
    pass

RES = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
APP_ID = "miyaRec.ScreenRecorder"


def _arg(name, default):
    if name in sys.argv:
        i = sys.argv.index(name)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return default


TAG = _arg("--tag", "miyaRec")
DST = _arg("--dir", os.path.join(os.environ["LOCALAPPDATA"], "Programs", "miyaRec"))
with open(os.path.join(RES, "version.json"), encoding="utf-8") as f:
    INFO = json.load(f)
VERSION = INFO["version"]
EXE = os.path.join(DST, "miyaRec.exe")
UNINSTALL_KEY = rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{TAG}"

BG, S1, S2, LINE, TEXT, SUB, MUTED, RED = "#0f0f11", "#18181b", "#232327", "#2c2c31", "#ffffff", "#b0b3b8", "#8b8e95", "#ff6363"
FONT = "Malgun Gothic"


def app_running():
    """설치된 miyaRec.exe가 켜져 있으면 파일을 덮어쓸 수 없다."""
    if not os.path.exists(EXE):
        return False
    try:
        with open(EXE, "r+b"):
            return False
    except PermissionError:
        return True
    except OSError:
        return False


def make_shortcut(path, target, workdir, icon):
    import pythoncom
    from win32com.propsys import propsys, pscon
    from win32com.shell import shell
    link = pythoncom.CoCreateInstance(shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER,
                                      shell.IID_IShellLink)
    link.SetPath(target)
    link.SetWorkingDirectory(workdir)
    link.SetIconLocation(icon, 0)
    link.SetDescription("miyaRec 화면 녹화")
    store = link.QueryInterface(propsys.IID_IPropertyStore)
    store.SetValue(pscon.PKEY_AppUserModel_ID, propsys.PROPVARIANTType(APP_ID, pythoncom.VT_LPWSTR))
    store.Commit()
    link.QueryInterface(pythoncom.IID_IPersistFile).Save(path, 0)


def folders():
    from win32com.shell import shell, shellcon
    return (shell.SHGetFolderPath(0, shellcon.CSIDL_PROGRAMS, None, 0),
            shell.SHGetFolderPath(0, shellcon.CSIDL_DESKTOPDIRECTORY, None, 0))


def install(desktop, progress):
    import pythoncom
    pythoncom.CoInitialize()
    os.makedirs(DST, exist_ok=True)
    with zipfile.ZipFile(os.path.join(RES, "payload.zip")) as z:
        items = z.infolist()
        total = sum(i.file_size for i in items) or 1
        done = 0
        for it in items:
            z.extract(it, DST)  # settings.json·logs는 들어 있지 않으므로 기존 설정은 그대로 남는다
            done += it.file_size
            progress(done / total)
    progs, desk = folders()
    make_shortcut(os.path.join(progs, f"{TAG}.lnk"), EXE, DST, EXE)
    if desktop:
        make_shortcut(os.path.join(desk, f"{TAG}.lnk"), EXE, DST, EXE)
    size_kb = sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(DST) for f in fs) // 1024
    ps = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0",
                      "powershell.exe")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY) as k:
        for name, value in (("DisplayName", TAG), ("DisplayVersion", VERSION), ("Publisher", "miyaRec"),
                            ("DisplayIcon", EXE), ("InstallLocation", DST),
                            ("UninstallString", f'"{ps}" -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden '
                                                f'-File "{os.path.join(DST, "uninstall.ps1")}" -Tag "{TAG}"')):
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)
        for name, value in (("NoModify", 1), ("NoRepair", 1), ("EstimatedSize", size_kb)):
            winreg.SetValueEx(k, name, 0, winreg.REG_DWORD, value)


class SetupWindow:
    def __init__(self):
        r = self.root = tk.Tk()
        r.title(f"miyaRec {VERSION} 설치")
        r.configure(bg=BG)
        r.resizable(False, False)
        try:
            r.iconbitmap(os.path.join(RES, "miyarec.ico"))
        except tk.TclError:
            pass
        st = ttk.Style(r)
        st.theme_use("clam")
        st.configure("m.Horizontal.TProgressbar", troughcolor=S2, background=RED, bordercolor=S2,
                     lightcolor=RED, darkcolor=RED, thickness=6)

        pad = tk.Frame(r, bg=BG)
        pad.pack(fill="both", expand=True, padx=28, pady=24)
        top = tk.Frame(pad, bg=BG)
        top.pack(fill="x")
        self.cat = tk.PhotoImage(file=os.path.join(RES, "cat.png"))
        tk.Label(top, image=self.cat, bg=BG).pack(side="left")
        t = tk.Frame(top, bg=BG)
        t.pack(side="left", padx=16)
        tk.Label(t, text="miyaRec", font=(FONT, 20, "bold"), fg=TEXT, bg=BG).pack(anchor="w")
        tk.Label(t, text=f"화면 녹화 프로그램 · 버전 {VERSION}", font=(FONT, 10), fg=SUB, bg=BG).pack(anchor="w")

        box = tk.Frame(pad, bg=S1, highlightthickness=1, highlightbackground=LINE)
        box.pack(fill="x", pady=(22, 0))
        tk.Label(box, text="설치 위치", font=(FONT, 9), fg=MUTED, bg=S1).pack(anchor="w", padx=14, pady=(10, 0))
        tk.Label(box, text=DST, font=(FONT, 10), fg=TEXT, bg=S1).pack(anchor="w", padx=14, pady=(0, 10))
        self.desk = tk.BooleanVar(value=True)
        self.chk = tk.Checkbutton(pad, text="바탕화면에 바로가기 만들기", variable=self.desk, font=(FONT, 10),
                                  fg=SUB, bg=BG, activebackground=BG, activeforeground=TEXT, selectcolor=S2,
                                  highlightthickness=0, bd=0)
        self.chk.pack(anchor="w", pady=(12, 0))

        self.msg = tk.Label(pad, text="설치 후 시작 메뉴에서 miyaRec를 찾을 수 있어요.", font=(FONT, 10),
                            fg=MUTED, bg=BG, anchor="w", justify="left", wraplength=420)
        self.msg.pack(fill="x", pady=(14, 6))
        self.bar = ttk.Progressbar(pad, style="m.Horizontal.TProgressbar", maximum=1.0, length=420)
        self.bar.pack(fill="x")

        btns = tk.Frame(pad, bg=BG)
        btns.pack(fill="x", pady=(20, 0))
        self.ok = self._button(btns, "설치", self.start, primary=True)
        self.ok.pack(side="right")
        self.cancel = self._button(btns, "취소", r.destroy)
        self.cancel.pack(side="right", padx=(0, 8))
        r.bind("<Return>", lambda e: self.ok.invoke())
        r.bind("<Escape>", lambda e: self.cancel.invoke())
        r.update_idletasks()
        w, h = r.winfo_width(), r.winfo_height()
        r.geometry(f"+{(r.winfo_screenwidth() - w) // 2}+{(r.winfo_screenheight() - h) // 3}")

    def _button(self, parent, text, cmd, primary=False):
        return tk.Button(parent, text=text, command=cmd, font=(FONT, 10, "bold"), width=12, pady=6, bd=0,
                         relief="flat", cursor="hand2",
                         fg="#ffffff" if primary else TEXT, bg=RED if primary else S2,
                         activebackground="#ff7a7a" if primary else LINE, activeforeground="#ffffff")

    def start(self):
        if app_running():
            self.msg.configure(text="miyaRec가 켜져 있어요. 닫은 뒤 다시 [설치]를 눌러 주세요.", fg="#ffb547")
            return
        self.ok.configure(state="disabled")
        self.cancel.configure(state="disabled")
        self.chk.configure(state="disabled")
        self.msg.configure(text="설치하는 중…", fg=SUB)
        threading.Thread(target=self._work, daemon=True).start()

    def _work(self):
        try:
            install(self.desk.get(), lambda v: self.root.after(0, self.bar.configure, {"value": v}))
            self.root.after(0, self._done)
        except Exception as e:
            self.root.after(0, self._fail, e)

    def _done(self):
        self.bar.configure(value=1.0)
        self.msg.configure(text="설치를 마쳤어요. 시작 메뉴와 바탕화면에 miyaRec가 생겼어요.", fg=TEXT)
        self.ok.configure(text="miyaRec 열기", state="normal", command=self._launch)
        self.cancel.configure(text="닫기", state="normal", command=self.root.destroy)

    def _fail(self, e):
        self.msg.configure(text=f"설치하지 못했어요: {e}", fg=RED)
        self.cancel.configure(text="닫기", state="normal", command=self.root.destroy)

    def _launch(self):
        subprocess.Popen([EXE], cwd=DST)
        self.root.destroy()


if __name__ == "__main__":
    if "--silent" in sys.argv:  # 시험용: 창 없이 설치
        install(True, lambda v: None)
    else:
        SetupWindow().root.mainloop()
