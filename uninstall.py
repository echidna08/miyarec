"""miyaRec 제거. '설정 › 앱 › 설치된 앱'의 제거 버튼이 이 파일을 실행한다.
바로가기, 등록 정보, 설치 폴더를 지운다. 녹화한 영상(동영상 폴더)은 지우지 않는다."""
import ctypes
import os
import subprocess
import winreg

DST = os.path.dirname(os.path.abspath(__file__))
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\miyaRec"


def main():
    yes = ctypes.windll.user32.MessageBoxW(
        None, "miyaRec를 제거할까요?\n\n녹화한 영상은 지워지지 않아요.", "miyaRec 제거", 0x4 | 0x20)
    if yes != 6:  # IDYES
        return
    try:
        from win32com.shell import shell, shellcon
        for folder in (shellcon.CSIDL_PROGRAMS, shellcon.CSIDL_DESKTOPDIRECTORY):
            p = os.path.join(shell.SHGetFolderPath(0, folder, None, 0), "miyaRec.lnk")
            if os.path.exists(p):
                os.remove(p)
    except Exception:
        pass
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY)
    except OSError:
        pass
    # 실행 중인 이 스크립트가 끝난 뒤 설치 폴더를 지운다
    subprocess.Popen(f'cmd /c timeout /t 2 /nobreak >nul & rmdir /s /q "{DST}"',
                     shell=True, creationflags=0x08000000)
    ctypes.windll.user32.MessageBoxW(None, "miyaRec를 제거했어요.", "miyaRec 제거", 0x40)


if __name__ == "__main__":
    main()
