"""miyaRec 업데이트 도우미.

설치된 앱이 '지금 업데이트'를 누르면 이 스크립트를 띄우고 스스로 종료한다.
앱이 완전히 꺼지기를 기다린 뒤 작업 폴더(원본)의 파일을 설치 폴더로 복사하고 앱을 다시 켠다.
설정(settings.json)과 로그(logs/)는 건드리지 않는다.

    pythonw updater.py <원본 폴더> <설치 폴더> <기다릴 앱 PID>
"""
import ctypes
import os
import shutil
import subprocess
import sys
import time
import traceback

FILES = ["myrec.py", "myrec_web.py", "updater.py", "uninstall.py", "version.json"]
DIRS = ["ui"]


def copy_app(src, dst):
    """프로그램 파일만 복사한다 (설정·로그·녹화 파일은 그대로)."""
    os.makedirs(dst, exist_ok=True)
    for name in FILES:
        shutil.copy2(os.path.join(src, name), os.path.join(dst, name))
    for name in DIRS:
        shutil.copytree(os.path.join(src, name), os.path.join(dst, name), dirs_exist_ok=True)


def wait_pid(pid, timeout=60):
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if h:
        k.WaitForSingleObject(h, int(timeout * 1000))
        k.CloseHandle(h)


def pythonw():
    exe = sys.executable
    w = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return w if os.path.exists(w) else exe


def main():
    src, dst, pid = sys.argv[1], sys.argv[2], int(sys.argv[3])
    log_dir = os.path.join(dst, "logs")
    os.makedirs(log_dir, exist_ok=True)
    with open(os.path.join(log_dir, "update.log"), "a", encoding="utf-8") as log:
        log.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] 업데이트 시작: {src} → {dst}\n")
        try:
            wait_pid(pid)
            time.sleep(0.5)
            for attempt in range(10):  # 파일이 잠깐 잠겨 있으면 다시 시도
                try:
                    copy_app(src, dst)
                    break
                except PermissionError:
                    time.sleep(0.5)
            else:
                copy_app(src, dst)
            log.write("복사 완료\n")
        except Exception:
            log.write(traceback.format_exc())
        finally:
            subprocess.Popen([pythonw(), os.path.join(dst, "myrec_web.py")], cwd=dst,
                             creationflags=0x00000008)  # DETACHED_PROCESS
            log.write("앱 다시 실행\n")


if __name__ == "__main__":
    main()
