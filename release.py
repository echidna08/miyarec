"""작업 폴더에서 새 버전을 '배포'한다 → 설치된 miyaRec가 업데이트 알림을 띄운다.

    python release.py "이번에 바뀐 점"          # 1.0.0 → 1.0.1
    python release.py --minor "큰 기능 추가"    # 1.0.1 → 1.1.0

코드를 고치는 도중에는 알림이 가지 않고, 이 명령을 실행했을 때만 버전이 올라간다.
"""
import json
import os
import sys
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
PATH = os.path.join(HERE, "version.json")


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    with open(PATH, encoding="utf-8") as f:
        info = json.load(f)
    major, minor, patch = (int(x) for x in info["version"].split("."))
    if "--major" in sys.argv:
        major, minor, patch = major + 1, 0, 0
    elif "--minor" in sys.argv:
        minor, patch = minor + 1, 0
    else:
        patch += 1
    info["version"] = f"{major}.{minor}.{patch}"
    info["date"] = date.today().isoformat()
    info["notes"] = " ".join(args) or "자잘한 개선"
    with open(PATH, "w", encoding="utf-8") as f:
        json.dump(info, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"배포: {info['version']} · {info['notes']}")


if __name__ == "__main__":
    main()
