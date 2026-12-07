"""포타 보관함 빌드 — 각자 PC에서 쓰는 프로그램으로 묶기.

    python build/build.py            (윈도우에서 → 윈도우용 zip / 맥에서 → 맥용 zip)

하는 일
  1. app/ 의 .py · index.html만 깨끗한 임시 폴더로 복사 (내 data·보관함·로그는 처음부터 안 들어감)
  2. PyInstaller로 묶기 (onedir) — 윈도우: PotaArchive.exe(검은 창 = 서버), 맥: 포타 보관함.app
  3. 묶음 검사: 개인 데이터(로그인 쿠키·색인·규칙·설정·로그·보관함·로그인 프로필)가 들어 있으면 실패
  4. release/PotaArchive-<버전>-<win64|mac>.zip + release/version.json 만들기

업데이트할 때: app/version.py의 VERSION을 올리고 다시 실행 → release/의 zip과 version.json을 다운로드 페이지에 올린다.
PyInstaller는 다른 OS용으로 못 묶는다 → 맥용은 맥에서(또는 GitHub Actions의 macOS에서) 이 스크립트를 돌린다.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
RELEASE = ROOT / "release"
MAC = sys.platform == "darwin"

# 묶음에 있으면 안 되는 것 (이름)
FORBIDDEN_NAMES = {"cookies.json", "index.json", "rules.json", "settings.json", "server.log",
                   "login-profile", "print-profile", "보관함", "포타 보관함", "_trash", "data"}
# 이 이름들은 폴더일 때만 문제 — 맥 앱의 실행 파일 이름이 「포타 보관함」이라(Contents/MacOS/포타 보관함) 파일은 통과
DIR_ONLY = {"login-profile", "print-profile", "보관함", "포타 보관함", "_trash", "data"}
# 묶음 안 글자로 있으면 안 되는 것 (개인 정보 흔적) — 목록 자체가 개인 정보라 저장소에 올리지 않는
# build/private_words.txt(한 줄에 하나)에서 읽는다. 없으면(예: GitHub Actions) 이름 검사만 한다.
_PW = Path(__file__).resolve().parent / "private_words.txt"
FORBIDDEN_TEXT = [w.strip().encode() for w in (_PW.read_text("utf-8").splitlines() if _PW.exists() else []) if w.strip()]


def version() -> str:
    m = re.search(r'VERSION\s*=\s*"([^"]+)"', (APP / "version.py").read_text("utf-8"))
    return m.group(1)


def run(cmd, **kw):
    """명령 실행. 실패하면 마지막 출력을 GitHub Actions 요약(annotation)에도 남긴다 — 로그인 없이 원인을 볼 수 있게."""
    print("$", " ".join(str(c) for c in cmd), flush=True)
    r = subprocess.run(cmd, text=True, encoding="utf-8", errors="replace", stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kw)
    print(r.stdout, end="", flush=True)
    if r.returncode:
        if os.environ.get("GITHUB_ACTIONS"):
            tail = [l for l in r.stdout.splitlines() if l.strip()][-25:]
            msg = "%0A".join(l.replace("%", "%25").replace(chr(13), "") for l in tail)
            print(f"::error title={Path(str(cmd[0])).name} 실패 (코드 {r.returncode})::{msg}", flush=True)
        raise subprocess.CalledProcessError(r.returncode, cmd)


def build() -> Path:
    ver = version()
    work = Path(tempfile.mkdtemp(prefix="pota_build_"))
    src = work / "src"
    src.mkdir()
    for f in list(APP.glob("*.py")) + [APP / "index.html"]:
        shutil.copy2(f, src / f.name)
    sep = ":" if os.name != "nt" else ";"
    name = "PotaArchive"   # 맥도 안쪽 이름은 영어 — 한글 실행 파일 이름이면 codesign이 충돌(-11)해서. 앱 폴더 이름만 서명 뒤 한글로
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir", "--name", name,
           "--distpath", str(work / "dist"), "--workpath", str(work / "build"), "--specpath", str(work),
           "--paths", str(src), "--add-data", f"{src / 'index.html'}{sep}.",
           "--hidden-import", "lxml.etree", "--hidden-import", "lxml.html", "--hidden-import", "websocket",
           "--exclude-module", "playwright", "--exclude-module", "tkinter", "--exclude-module", "matplotlib",
           "--exclude-module", "numpy", "--exclude-module", "PIL",
           ("--windowed" if MAC else "--console"), str(src / "server.py")]
    if MAC:
        cmd[cmd.index("--onedir") + 1:cmd.index("--onedir") + 1] = ["--osx-bundle-identifier", "local.pota.archive"]
        # 인텔 맥에서 애플 실리콘용 만들기(2026-12-07: GitHub 실리콘 러너 용량 부족으로 대기 취소 반복)
        # → universal2 파이썬 + universal2 lxml 등으로 POTA_TARGET_ARCH=arm64
        if os.environ.get("POTA_TARGET_ARCH"):
            cmd[cmd.index("--onedir") + 1:cmd.index("--onedir") + 1] = ["--target-arch", os.environ["POTA_TARGET_ARCH"]]
    run(cmd, cwd=work)
    out = work / "dist" / (f"{name}.app" if MAC else name)
    if MAC:
        out = mac_finish(out, ver)
    check(out)
    return out, work, ver


def mac_finish(app: Path, ver: str) -> Path:
    """맥 앱: Info.plist에 버전·보이는 이름을 넣고 무료 서명(ad-hoc)을 붙인 뒤, 앱 폴더 이름을 「포타 보관함.app」으로 바꾼다.
    서명이 아예 없으면 인터넷에서 받은 앱을 최신 macOS가 「손상되었다」며 막는다 → 서명이 있으면 「그래도 열기」로 열 수 있다.
    --deep은 쓰지 않는다(안쪽 부품은 PyInstaller가 이미 서명, --deep은 이 앱에서 codesign이 충돌함). 앱 폴더 이름은 서명 대상이 아니라 바꿔도 된다."""
    import plistlib
    pl = app / "Contents" / "Info.plist"
    d = plistlib.loads(pl.read_bytes())
    d.update({"CFBundleShortVersionString": ver, "CFBundleVersion": ver,
              "CFBundleName": "포타 보관함", "CFBundleDisplayName": "포타 보관함",
              # 휴대폰에서 열기(같은 와이파이) — macOS 15~ 로컬 네트워크 권한 창에 보이는 설명
              "NSLocalNetworkUsageDescription": "같은 와이파이의 휴대폰에서 보관함을 열 수 있게 해요."})
    pl.write_bytes(plistlib.dumps(d))
    run(["codesign", "--force", "--sign", "-", str(app)])
    run(["codesign", "--verify", "--deep", "--strict", "--verbose=2", str(app)])
    print("맥 앱 서명(ad-hoc) 확인 통과", flush=True)
    final = app.with_name("포타 보관함.app")
    app.rename(final)
    return final


def check(out: Path):
    bad = []
    for p in out.rglob("*"):
        if p.name in FORBIDDEN_NAMES and (p.is_dir() or p.name not in DIR_ONLY):
            bad.append(f"이름: {p.relative_to(out)}")
        elif p.is_file() and p.suffix.lower() in (".py", ".pyc", ".html", ".json", ".txt", ".js", ".pyz", ".toc") or p.name == "base_library.zip":
            data = p.read_bytes()
            for w in FORBIDDEN_TEXT:
                if w in data:
                    bad.append(f"글자 {w.decode()!r}: {p.relative_to(out)}")
    if bad:
        raise SystemExit("개인 데이터가 묶음에 들어 있어요 — 빌드 중단\n  " + "\n  ".join(bad[:20]))
    print("검사 통과: 개인 데이터 없음", flush=True)


README = """포타 보관함 {ver}

[윈도우]
1. 이 폴더를 원하는 곳(예: 내 문서)에 두고 PotaArchive.exe를 실행하세요.
   처음엔 「Windows의 PC 보호」가 뜰 수 있어요 → 「추가 정보」 → 「실행」.
2. 검은 창(서버)과 함께 브라우저에 포타 보관함 화면이 열려요. 검은 창을 닫으면 꺼져요.

[맥]
1. 「포타 보관함.app」을 응용 프로그램 폴더로 옮기고 실행하세요.
   처음엔 「확인되지 않은 개발자」 경고가 떠요 → 앱을 Control+클릭 → 「열기」.
   그래도 안 열리면(macOS 15 이후) 시스템 설정 → 개인정보 보호 및 보안 → 맨 아래 「그래도 열기」를 누르세요.
   애플 실리콘 맥에서 「Rosetta 설치」 창이 뜨면 「설치」를 누르세요(인텔용으로 만든 앱이라 한 번 필요해요).
2. 브라우저에 화면이 열려요. 끌 때는 화면 맨 아래 「프로그램 끄기」.

[알아 두기]
- 로그인·PDF에 크롬 계열 브라우저(엣지·크롬·웨일 등)가 필요해요. 사파리·파이어폭스만 있으면 크롬을 설치해 주세요.
- 받은 글: 내 문서/포타 보관함 · 로그인·설정: 윈도우 %LOCALAPPDATA%/PotaArchive, 맥 ~/Library/Application Support/PotaArchive
  새 버전으로 바꿔도 이 두 곳은 그대로 남아요.
- 로그인 정보와 받은 글은 이 컴퓨터에만 저장되고 어디로도 보내지 않아요.
- 개인 소장용이에요. 받은 글을 다시 퍼뜨리지 말아 주세요. 구매하지 않은 유료 글은 받을 수 없어요.
"""


def package(out: Path, ver: str) -> Path:
    RELEASE.mkdir(exist_ok=True)
    # 맥은 칩별로 따로: 애플 실리콘(arm64) = mac-silicon, 인텔 = mac-intel (2026-12-06, 인텔 빌드를 로제타로 돌리면 로그인 창이 아주 느렸음)
    import platform
    arch = os.environ.get("POTA_TARGET_ARCH") or platform.machine()
    tag = ("mac-silicon" if arch == "arm64" else "mac-intel") if MAC else "win64"
    zpath = RELEASE / f"PotaArchive-{ver}-{tag}.zip"
    top = "포타 보관함"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"{top}/읽어 주세요.txt", README.format(ver=ver))
        for p in out.rglob("*"):
            arc = f"{top}/{out.name}/{p.relative_to(out).as_posix()}" if MAC else f"{top}/{p.relative_to(out).as_posix()}"
            if p.is_symlink() and MAC:  # 맥 .app 안 심볼릭 링크 보존
                zi = zipfile.ZipInfo(arc)
                zi.external_attr = 0o120777 << 16
                z.writestr(zi, os.readlink(p))
            elif p.is_file():
                z.write(p, arc)
    vj = RELEASE / "version.json"
    info = json.loads(vj.read_text("utf-8")) if vj.exists() else {}
    info.update({"version": ver, "notes": info.get("notes", "") if info.get("version") == ver else "",
                 "url": info.get("url", ""), tag.replace("64", ""): f"{zpath.name}"})
    vj.write_text(json.dumps(info, ensure_ascii=False, indent=1), "utf-8")
    print(f"만들었어요: {zpath} ({zpath.stat().st_size / 1048576:.1f}MB)\n           {vj}", flush=True)
    return zpath


if __name__ == "__main__":
    out, work, ver = build()
    package(out, ver)
    if "--keep" not in sys.argv:
        shutil.rmtree(work, ignore_errors=True)
    else:
        print("임시 빌드 폴더:", out)
