# miyaRec — 개인용 화면 녹화기

**[⬇ 설치 파일 받기 (Releases)](https://github.com/echidna08/miyarec/releases/latest)** — `miyaRec-Setup-x.x.x.exe`를 실행하면 설치됩니다.

## 설치 · 업데이트
- 설치: `python install.py` → `%LOCALAPPDATA%\Programs\miyaRec`에 복사, 시작 메뉴·바탕화면 바로가기(고양이 아이콘), '설치된 앱'에 등록
- 배포: 이 폴더에서 고친 뒤 `python release.py "바뀐 점"` → 버전이 올라가고, 설치된 miyaRec가 5분 안에 "새 버전이 나왔어요" 알림을 띄움 (창이 뒤에 있으면 작업표시줄 아이콘이 깜빡임). "지금 업데이트"를 누르면 파일을 바꾸고 다시 켜짐. 설정·녹화 파일은 그대로
- 제거: 설정 › 앱 › 설치된 앱 › miyaRec › 제거 (녹화한 영상은 지우지 않음)

## 실행 (작업 폴더에서 바로)
`miyaRec.bat` 더블클릭 (또는 `python myrec_web.py`, 예전 화면은 `python myrec.py`)

필요한 것: Python 3 + `pip install imageio-ffmpeg soundcard numpy customtkinter pillow`

화면은 다크 테마(customtkinter)이고, 글꼴은 Pretendard가 있으면 Pretendard, 없으면 맑은 고딕을 씁니다.

## 화면 구성
- **녹화 대상**: 전체 화면 / 영역 / 창 타일 중 하나를 누르면 끝. 모니터가 여러 개면 아래 숫자로 고릅니다.
- **녹화 패널**: 대기 중에는 무엇을 녹화할지 크게 보여 주고, 녹화를 시작하면 같은 자리가 타이머가 됩니다.
  빨간 버튼 = 녹화/정지, 옆에 캡처·일시정지. 시스템 소리·마이크·커서는 칩으로 켜고 끕니다(녹화 중에는 잠김, 소리가 들어오면 아이콘이 초록색).
  해상도·FPS 칩을 누르면 비디오 설정이 열립니다.
- **최근 녹화**: 최근 3개를 바로 열 수 있고(마우스를 올리면 재생·폴더 버튼), 오른쪽 위 폴더 아이콘으로 저장 폴더를 엽니다.
- **설정(⚙)**: 일반 / 비디오 / 오디오 / 단축키. 바꾸면 바로 저장됩니다.

창 녹화를 제대로 쓰려면 ffmpeg 8 이상이 필요합니다 (`winget install Gyan.FFmpeg`).
MyRec은 시작할 때 `gfxcapture`를 지원하는 ffmpeg를 자동으로 찾아 씁니다.
(이 폴더의 `ffmpeg.exe` → winget 설치본 → PATH → imageio-ffmpeg 순서)

## 기능
- 모니터별 전체 화면 / 드래그로 지정한 영역 녹화 (녹화 중 빨간 테두리, 일시정지 시 주황)
- **창 녹화**: `창 선택…`에서 고른 창만 녹화. 다른 창에 가려지거나 창을 옮겨도 그 창 내용만 찍힘
  (Windows Graphics Capture, 노란 캡처 테두리 없음). 녹화를 시작하면 그 창이 맨 앞으로 옵니다.
  ffmpeg 8 미만이면 GDI 방식으로 대신 녹화하는데, 이때 게임·브라우저 창은 검게 나올 수 있습니다.
- GPU 캡처(Desktop Duplication) + 하드웨어 인코딩(NVIDIA/AMD/Intel) → 안 되면 GDI / CPU(x264)로 자동 전환
- 시스템 소리 + 마이크 동시 녹음, 각각 볼륨 0~100%
- 일시정지/재개 (구간을 나눠 녹화 후 하나의 MP4로 합침)
- PNG 이미지 캡처, 카운트다운, 자동 정지 시간, 녹화 끝나면 바로 재생
- 이 프로그램 창은 녹화 화면에서 자동으로 숨김

## 기본 단축키 (단축키 탭에서 변경)
| 동작 | 키 |
|---|---|
| 녹화 시작/정지 | F9 |
| 일시정지/재개 | Shift+F9 |
| 이미지 캡처 | F10 |

## 저장 위치
기본값 `내 동영상\MyRec` (일반 탭에서 변경). 녹화 중 생기는 `.myrec_tmp_*` 폴더는 저장이 끝나면 자동 삭제됩니다.

## 문제 해결
- `logs\ffmpeg.log`, `logs\last_command.txt` 확인
- 녹화가 안 되면 비디오 탭에서 캡처 방식 `GDI`, 인코더 `CPU` 로 바꿔보기
