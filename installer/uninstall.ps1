# miyaRec 제거 (설치 프로그램이 '설정 › 앱 › 설치된 앱'의 제거 버튼에 연결해 둔다)
# 바로가기, 등록 정보, 설치 폴더를 지운다. 녹화한 영상(동영상 폴더)은 지우지 않는다.
param([string]$Tag = "miyaRec")
Add-Type -AssemblyName System.Windows.Forms
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path

$running = Get-Process miyaRec -ErrorAction SilentlyContinue | Where-Object { $_.Path -like "$dir\*" }
if ($running) {
    [System.Windows.Forms.MessageBox]::Show("miyaRec가 켜져 있어요. 닫은 뒤 다시 제거해 주세요.", "miyaRec 제거", "OK", "Information") | Out-Null
    exit
}
$r = [System.Windows.Forms.MessageBox]::Show("miyaRec를 제거할까요?`n`n녹화한 영상은 지워지지 않아요.", "miyaRec 제거", "YesNo", "Question")
if ($r -ne "Yes") { exit }

$progs = [Environment]::GetFolderPath("Programs")
$desk = [Environment]::GetFolderPath("Desktop")
Remove-Item -LiteralPath "$progs\$Tag.lnk", "$desk\$Tag.lnk" -ErrorAction SilentlyContinue
Remove-Item -LiteralPath "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\$Tag" -Recurse -ErrorAction SilentlyContinue
# 이 스크립트가 끝난 뒤 설치 폴더를 지운다
Start-Process cmd -ArgumentList "/c timeout /t 2 /nobreak >nul & rmdir /s /q `"$dir`"" -WindowStyle Hidden
[System.Windows.Forms.MessageBox]::Show("miyaRec를 제거했어요.", "miyaRec 제거", "OK", "Information") | Out-Null
