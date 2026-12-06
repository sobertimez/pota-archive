"""사용자의 기본 브라우저 찾기 + 로그인용으로 띄우기.

로그인은 사용자가 지금 보관함 화면을 열어 둔 브라우저(User-Agent로 판별, 크롬·엣지·웨일·브레이브·비발디·오페라 등 크롬 계열)를
**보관함 전용 프로필**(data/login-profile/<브라우저>)로 평범하게 띄운다(자동화 표시 없음 → 구글·네이버 로그인도 막히지 않게).
쿠키는 --remote-debugging-port로 붙어서(CDP) 읽기만 한다.
평소 쓰는 프로필의 쿠키는 브라우저가 암호화해 두고, 켜져 있는 동안 잠겨 있어 직접 읽지 않는다.
파이어폭스 등 크롬 계열이 아니면 윈도우 기본 브라우저(크롬 계열일 때) → Edge 순으로 대신 띄운다.
맥: 사파리·파이어폭스면 설치된 크롬 계열(크롬 → 엣지 → 웨일 → 브레이브 …)로 대신 띄운다. /Applications의 .app 안 실행 파일을 쓴다.
PDF 인쇄도 같은 브라우저를 헤드리스로 쓴다(print_exe).
"""
from __future__ import annotations

import os
import re
import shlex
import socket
import subprocess
import sys
from pathlib import Path

MAC = sys.platform == "darwin"
if not MAC:
    import winreg

CHROMIUM = {  # exe 이름 → 화면에 보일 이름
    "chrome.exe": "크롬", "msedge.exe": "엣지", "whale.exe": "웨일", "brave.exe": "브레이브",
    "vivaldi.exe": "비발디", "chromium.exe": "크로미움", "opera.exe": "오페라",
}
EDGE_PATHS = [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"]


# 맥: exe 이름 → /Applications 안의 앱 실행 파일
MAC_APPS = {
    "chrome.exe": "Google Chrome.app/Contents/MacOS/Google Chrome",
    "msedge.exe": "Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "whale.exe": "Whale.app/Contents/MacOS/Whale",
    "brave.exe": "Brave Browser.app/Contents/MacOS/Brave Browser",
    "vivaldi.exe": "Vivaldi.app/Contents/MacOS/Vivaldi",
    "opera.exe": "Opera.app/Contents/MacOS/Opera",
    "chromium.exe": "Chromium.app/Contents/MacOS/Chromium",
}


def _mac_installed(exe_name: str) -> str:
    rel = MAC_APPS.get(exe_name)
    if not rel:
        return ""
    for base in (Path("/Applications"), Path.home() / "Applications"):
        if (base / rel).exists():
            return str(base / rel)
    return ""


def _default_exe() -> tuple[str, str]:
    """(ProgId, exe 경로) — 못 찾으면 ('', ''). 윈도우만."""
    if MAC:
        return "", ""
    try:
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                           r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice")
        prog = winreg.QueryValueEx(k, "ProgId")[0]
        c = winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, prog + r"\shell\open\command")
        cmd = winreg.QueryValueEx(c, "")[0]
    except OSError:
        return "", ""
    m = re.match(r'\s*"([^"]+)"', cmd)
    exe = m.group(1) if m else (shlex.split(cmd, posix=False) or [""])[0]
    return prog, os.path.expandvars(exe)


def _edge() -> str:
    if MAC:
        return _mac_installed("msedge.exe")
    return next((p for p in EDGE_PATHS if Path(p).exists()), "")


def _installed(exe_name: str) -> str:
    """설치 경로 찾기 — 윈도우는 App Paths 레지스트리, 맥은 /Applications."""
    if MAC:
        return _mac_installed(exe_name)
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            k = winreg.OpenKey(root, r"Software\Microsoft\Windows\CurrentVersion\App Paths" + "\\" + exe_name)
            path = os.path.expandvars(winreg.QueryValueEx(k, "")[0].strip().strip('"'))
            if Path(path).exists():
                return path
        except OSError:
            pass
    return ""


def from_user_agent(ua: str, brave: bool = False) -> str:
    """화면을 열어 둔 브라우저의 exe 이름 (User-Agent로 판별). 순서가 중요: 크롬 계열은 모두 'Chrome/'을 담는다."""
    ua = ua or ""
    if "Firefox/" in ua:
        return "firefox.exe"
    for key, exe in (("Whale/", "whale.exe"), ("Edg/", "msedge.exe"), ("OPR/", "opera.exe"), ("Vivaldi/", "vivaldi.exe")):
        if key in ua:
            return exe
    if brave:
        return "brave.exe"
    if "Chrome/" in ua:
        return "chrome.exe"
    return ""


def pick(ua: str = "", brave: bool = False) -> dict:
    """로그인에 쓸 브라우저: ① 지금 화면을 열어 둔 브라우저 ② 윈도우 기본 브라우저 ③ 엣지 (크롬 계열만)."""
    tried = []
    want = from_user_agent(ua, brave)
    if want:
        tried.append(want)
        if want in CHROMIUM:
            exe = _installed(want)
            if exe:
                return {"exe": exe, "name": CHROMIUM[want], "note": ""}
    if MAC:  # 사파리·파이어폭스 → 설치된 크롬 계열 중 하나
        for x in ("chrome.exe", "msedge.exe", "whale.exe", "brave.exe", "vivaldi.exe", "opera.exe", "chromium.exe"):
            exe = _mac_installed(x)
            if exe:
                note = "" if want == x else f"사파리·파이어폭스는 지원하지 않아 {CHROMIUM[x]}(으)로 열어요"
                return {"exe": exe, "name": CHROMIUM[x], "note": note}
        return {"exe": "", "name": "", "note": "크롬·엣지·웨일 같은 크롬 계열 브라우저가 필요해요"}
    _, exe = _default_exe()
    base = Path(exe).name.lower() if exe else ""
    if base in CHROMIUM and Path(exe).exists():
        note = "파이어폭스는 지원하지 않아 기본 브라우저로 열어요" if want == "firefox.exe" else ""
        return {"exe": exe, "name": CHROMIUM[base], "note": note}
    edge = _edge()
    return {"exe": edge, "name": "엣지", "note": "파이어폭스는 지원하지 않아 엣지로 열어요" if "firefox.exe" in (want, base) else ""}


def print_exe() -> str:
    """PDF 인쇄에 쓸 크롬 계열 브라우저 (엣지 우선, 없으면 아무 크롬 계열)."""
    exe = _edge()
    if exe:
        return exe
    for x in ("chrome.exe", "whale.exe", "brave.exe", "vivaldi.exe", "chromium.exe", "opera.exe"):
        exe = _installed(x)
        if exe:
            return exe
    return pick().get("exe", "")


def open_path(path) -> None:
    """탐색기(윈도우)·Finder(맥)로 폴더나 파일 열기."""
    if MAC:
        subprocess.Popen(["open", str(path)])
    else:
        os.startfile(str(path))  # noqa: S606


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _rosetta() -> bool:
    """맥에서 이 프로그램이 로제타(인텔 번역)로 돌고 있는지 — 애플 실리콘 맥 + 인텔 빌드."""
    if not MAC:
        return False
    try:
        out = subprocess.run(["sysctl", "-n", "sysctl.proc_translated"], capture_output=True, text=True, timeout=5)
        return out.stdout.strip() == "1"
    except Exception:  # noqa: BLE001
        return False


_ROSETTA = None


def native(cmd: list[str]) -> list[str]:
    """브라우저 실행 명령을 맥 본래 방식(애플 실리콘)으로.
    인텔 빌드가 로제타로 돌면 자식 프로세스도 인텔로 떠서 크롬이 로제타 번역으로 아주 느리게 뜨고
    로그인 창이 시간 안에 안 붙었다(2026-12-06 맥 사용자). arch -arm64 -x86_64 = 애플 실리콘 우선, 안 되면 인텔."""
    global _ROSETTA
    if _ROSETTA is None:
        _ROSETTA = _rosetta()
    return ["arch", "-arm64", "-x86_64", *cmd] if _ROSETTA else cmd


def launch(exe: str, profile: Path, url: str) -> subprocess.Popen:
    """디버깅 포트는 브라우저가 고르게 하고(=0) 프로필 안 DevToolsActivePort에서 읽는다(active_port).
    고정 포트로 띄우면 이 파일이 안 생겨서, 앞선 시도의 창이 남아 있을 때 붙을 수가 없었다(2026-12-06)."""
    profile.mkdir(parents=True, exist_ok=True)
    f = profile / "DevToolsActivePort"
    if f.exists():  # 남은 파일: 그 창이 아직 떠 있으면 두고(새 명령은 그 창에 주소만 넘김), 죽은 창 것이면 지움
        try:
            _cdp(active_port(profile), "Browser.getVersion", timeout=2)
        except Exception:  # noqa: BLE001
            f.unlink(missing_ok=True)
    return subprocess.Popen(native([exe, f"--user-data-dir={profile}", "--remote-debugging-port=0",
                                    "--no-first-run", "--no-default-browser-check", "--new-window", url]))


def active_port(profile: Path) -> int:
    """이 프로필로 이미 떠 있는 브라우저의 디버깅 포트(브라우저가 프로필 안 DevToolsActivePort에 적는다).
    앞선 시도의 창이 아직 떠 있으면 새로 띄운 명령은 그 창에 주소만 넘기고 끝나서 새 포트가 열리지 않는다
    → 이 파일의 포트로 붙어야 한다. 없으면 0."""
    try:
        return int((profile / "DevToolsActivePort").read_text("utf-8").split()[0])
    except Exception:  # noqa: BLE001
        return 0


def _cdp(port: int, method: str, params: dict | None = None, timeout: float = 5):
    """브라우저 전체(탭이 아닌 browser 대상)에 CDP 명령 하나 — 페이지에는 붙지 않는다."""
    import json
    import urllib.request
    import websocket
    ver = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=timeout))
    ws = websocket.create_connection(ver["webSocketDebuggerUrl"], timeout=timeout, suppress_origin=True)
    try:
        ws.send(json.dumps({"id": 1, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(ws.recv())
            if msg.get("id") == 1:
                return msg.get("result", {})
    finally:
        ws.close()


def cookies(port: int, domain_part: str = "postype") -> list[dict]:
    res = _cdp(port, "Storage.getCookies")
    return [c for c in res.get("cookies", []) if domain_part in c.get("domain", "")]


def close(port: int):
    try:
        _cdp(port, "Browser.close")
    except Exception:  # noqa: BLE001
        pass
