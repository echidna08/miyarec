"""miyaRec를 이 컴퓨터에 설치한다.

    python install.py

- 프로그램을 %LOCALAPPDATA%\\Programs\\miyaRec 에 복사
- 시작 메뉴와 바탕화면에 바로가기(고양이 아이콘) 만들기
- '설정 › 앱 › 설치된 앱'에 등록 (거기서 제거 가능)
- 이 작업 폴더를 '원본'으로 기억해서, release.py로 배포하면 설치된 앱이 업데이트 알림을 띄운다
"""
import json
import os
import shutil
import sys
import winreg

import updater

SRC = os.path.dirname(os.path.abspath(__file__))
DST = os.path.join(os.environ["LOCALAPPDATA"], "Programs", "miyaRec")
APP_ID = "miyaRec.ScreenRecorder"
UNINSTALL_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\miyaRec"


def make_shortcut(path, target, args, workdir, icon, desc):
    import pythoncom
    from win32com.propsys import propsys, pscon
    from win32com.shell import shell
    link = pythoncom.CoCreateInstance(shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER,
                                      shell.IID_IShellLink)
    link.SetPath(target)
    link.SetArguments(args)
    link.SetWorkingDirectory(workdir)
    link.SetIconLocation(icon, 0)
    link.SetDescription(desc)
    # 실행 중인 창과 같은 앱 ID → 작업표시줄에 고정해도 아이콘이 하나로 묶인다
    store = link.QueryInterface(propsys.IID_IPropertyStore)
    store.SetValue(pscon.PKEY_AppUserModel_ID, propsys.PROPVARIANTType(APP_ID, pythoncom.VT_LPWSTR))
    store.Commit()
    link.QueryInterface(pythoncom.IID_IPersistFile).Save(path, 0)


def shortcut_paths():
    from win32com.shell import shell, shellcon
    start = shell.SHGetFolderPath(0, shellcon.CSIDL_PROGRAMS, None, 0)
    desk = shell.SHGetFolderPath(0, shellcon.CSIDL_DESKTOPDIRECTORY, None, 0)
    return [os.path.join(start, "miyaRec.lnk"), os.path.join(desk, "miyaRec.lnk")]


def main():
    pyw = updater.pythonw()
    print(f"설치 위치: {DST}")
    updater.copy_app(SRC, DST)

    # 설정은 처음 설치할 때만 옮긴다 (이미 설치돼 있으면 그쪽 설정을 그대로 둠)
    if not os.path.exists(os.path.join(DST, "settings.json")) and os.path.exists(os.path.join(SRC, "settings.json")):
        shutil.copy2(os.path.join(SRC, "settings.json"), os.path.join(DST, "settings.json"))
    with open(os.path.join(DST, "install.json"), "w", encoding="utf-8") as f:
        json.dump({"source": SRC}, f, ensure_ascii=False, indent=2)

    os.makedirs(os.path.join(DST, "logs"), exist_ok=True)
    ico = os.path.join(DST, "logs", "miyarec.ico")
    shutil.copy2(os.path.join(SRC, "logs", "miyarec.ico"), ico)

    for path in shortcut_paths():
        make_shortcut(path, pyw, f'"{os.path.join(DST, "myrec_web.py")}"', DST, ico, "miyaRec 화면 녹화")
        print("바로가기:", path)

    with open(os.path.join(DST, "version.json"), encoding="utf-8") as f:
        version = json.load(f)["version"]
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, UNINSTALL_KEY) as k:
        for name, value in (("DisplayName", "miyaRec"), ("DisplayVersion", version), ("Publisher", "개인용"),
                            ("DisplayIcon", ico), ("InstallLocation", DST),
                            ("UninstallString", f'"{pyw}" "{os.path.join(DST, "uninstall.py")}"')):
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)
        winreg.SetValueEx(k, "NoModify", 0, winreg.REG_DWORD, 1)
        winreg.SetValueEx(k, "NoRepair", 0, winreg.REG_DWORD, 1)
    print(f"설치 완료: miyaRec {version}")


if __name__ == "__main__":
    sys.exit(main())
