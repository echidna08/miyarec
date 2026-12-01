"""지인에게 줄 설치 파일(miyaRec-Setup-x.y.z.exe)을 만든다.

    python installer\\build_setup.py

1) miyaRec 실행 파일판(PyInstaller, 폴더형) 빌드
2) 창 녹화가 되는 ffmpeg(8 이상)와 제거 스크립트를 함께 넣고 zip으로 압축
3) 그 zip을 품은 설치 프로그램 한 파일(PyInstaller, onefile) 빌드 → release\\
"""
import json
import os
import shutil
import subprocess
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
BUILD = os.path.join(ROOT, "build")
DIST = os.path.join(BUILD, "app", "miyaRec")
OUT = os.path.join(ROOT, "release")


def pyinstaller(*args):
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", *args], cwd=ROOT, check=True)


def main():
    import myrec
    version = json.load(open(os.path.join(ROOT, "version.json"), encoding="utf-8"))["version"]
    ico = myrec.make_app_ico()
    if not (myrec.FFMPEG and myrec.HAS_WGC):
        sys.exit("창 녹화(gfxcapture)를 지원하는 ffmpeg 8 이상이 필요해요 (winget install Gyan.FFmpeg)")

    print("1/3 실행 파일판 빌드")
    pyinstaller("--windowed", "--name", "miyaRec", "--icon", ico,
                "--add-data", f"{os.path.join(ROOT, 'ui')};ui", "--add-data", f"{os.path.join(ROOT, 'version.json')};.",
                "--collect-data", "customtkinter", "--collect-all", "soundcard", "--collect-all", "webview",
                "--hidden-import", "clr", "--exclude-module", "imageio_ffmpeg", "--exclude-module", "cryptography",
                "--exclude-module", "webview.platforms.android",
                "--distpath", os.path.join(BUILD, "app"), "--workpath", os.path.join(BUILD, "work"),
                "--specpath", BUILD, os.path.join(ROOT, "myrec_web.py"))
    shutil.copy2(myrec.FFMPEG, os.path.join(DIST, "ffmpeg.exe"))
    shutil.copy2(os.path.join(ROOT, "installer", "uninstall.ps1"), os.path.join(DIST, "uninstall.ps1"))

    print("2/3 압축")
    payload = os.path.join(BUILD, "payload.zip")
    with zipfile.ZipFile(payload, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for r, _, files in os.walk(DIST):
            for f in files:
                p = os.path.join(r, f)
                z.write(p, os.path.relpath(p, DIST))
    cat = os.path.join(BUILD, "cat.png")
    myrec.draw_cat(72).save(cat)

    print("3/3 설치 프로그램 빌드")
    name = f"miyaRec-Setup-{version}"
    pyinstaller("--onefile", "--windowed", "--name", name, "--icon", ico,
                "--add-data", f"{payload};.", "--add-data", f"{os.path.join(ROOT, 'version.json')};.",
                "--add-data", f"{cat};.", "--add-data", f"{ico};.",
                "--hidden-import", "win32com.shell.shell", "--hidden-import", "win32com.propsys.propsys",
                "--distpath", OUT, "--workpath", os.path.join(BUILD, "work_setup"), "--specpath", BUILD,
                os.path.join(ROOT, "installer", "setup_main.py"))
    exe = os.path.join(OUT, name + ".exe")
    print(f"완성: {exe} ({os.path.getsize(exe) / 1024 ** 2:.0f} MB)")


if __name__ == "__main__":
    main()
