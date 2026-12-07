"""휴대폰에서 열기 (같은 와이파이) — 2026-12-07

PC에서 켜면 이 PC의 와이파이 주소(예: 192.168.0.5:8772)에도 서버를 하나 더 연다.
휴대폰은 PC 화면의 QR(주소 + PIN)을 찍거나 PIN을 넣어 한 번 연결하면, 그 기기에 쿠키(pt_lan)가 남는다.
- 연결 안 된 기기: 화면(index.html)과 /api/pair만 받는다.
- 연결된 기기: 읽기·메모·밑줄·후기·읽은 위치만(ALLOW). 받기·삭제·로그인·폴더 열기·끄기는 PC에서만.
- PIN은 6자리, 5번 틀리면 새 PIN으로 바뀐다(PC 화면에서 새로 확인).
기록: data/lan.json {"on": bool, "devices": [{"t": 토큰, "name", "at"}]}
"""
from __future__ import annotations

import json
import secrets
import socket
import threading
import time

import postype as pt

FILE = pt.DATA / "lan.json"
COOKIE = "pt_lan"
ALLOW_GET = {"/", "/index.html", "/api/library", "/api/notes", "/api/reading", "/api/about", "/api/search",
             "/api/epub", "/api/status", "/api/backup", "/api/remote"}
ALLOW_POST = {"/api/notes", "/api/reading", "/api/seen"}
OPEN = {"/", "/index.html", "/api/pair", "/api/remote"}   # 연결 전에도 되는 것

_lock = threading.Lock()
st = {"srv": None, "ip": None, "pin": None, "miss": 0, "error": ""}


def load() -> dict:
    try:
        return json.loads(FILE.read_text("utf-8"))
    except (OSError, ValueError):
        return {"on": False, "devices": []}


def save(d: dict):
    pt.DATA.mkdir(parents=True, exist_ok=True)
    tmp = FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), "utf-8")
    tmp.replace(FILE)


def _private(ip: str | None) -> bool:
    if not ip:
        return False
    if ip.startswith(("10.", "192.168.")):
        return True
    try:
        return ip.startswith("172.") and 16 <= int(ip.split(".")[1]) <= 31
    except (ValueError, IndexError):
        return False


def _route_ip(target: str) -> str | None:
    """그 주소로 가는 경로의 내 주소. UDP connect라 패킷은 나가지 않는다."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target, 1))
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


# 가상 장치(VPN·도커·가상 머신·핫스팟 다리)는 휴대폰이 닿는 주소가 아니다
_VIRTUAL = ("utun", "ipsec", "ppp", "tun", "tap", "bridge", "vmnet", "vboxnet", "docker", "veth",
            "awdl", "llw", "gif", "stf", "anpi", "ap1", "lo")


def _mac_ips() -> list[str]:
    """맥: 바깥으로 아무것도 보내지 않고 장치 주소를 읽는다(로컬 네트워크 권한·VPN 영향 없음).
    와이파이·유선(en*) 먼저, 기본 경로 장치를 맨 앞에."""
    import re
    import subprocess

    def run(*cmd) -> str:
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=3).stdout
        except (OSError, subprocess.SubprocessError):
            return ""

    found: list[tuple[str, str]] = []   # (장치, 주소)
    dev = None
    for line in run("/sbin/ifconfig").splitlines():
        m = re.match(r"^([a-zA-Z0-9]+):", line)
        if m:
            dev = m.group(1)
            continue
        m = re.match(r"\s+inet (\d+\.\d+\.\d+\.\d+)", line)
        if m and dev and not dev.startswith(_VIRTUAL):
            found.append((dev, m.group(1)))
    default = ""
    m = re.search(r"interface:\s*(\S+)", run("/sbin/route", "-n", "get", "default"))
    if m:
        default = m.group(1)
    found.sort(key=lambda x: (x[0] != default, not x[0].startswith("en"), x[0]))
    return [ip for _, ip in found]


def lan_ip() -> str | None:
    """와이파이(사설망) 주소."""
    import os
    import sys
    if os.environ.get("POTA_LAN_IP"):  # 시험용(127.0.0.2 등 — 방화벽 창 없이 시험)
        return os.environ["POTA_LAN_IP"]
    cand: list[str] = []
    if sys.platform == "darwin":
        # 2026-12-07 맥 친구 「와이파이(공유기)에 연결돼 있지 않아요」: 경로 묻기는 맥에서
        # 로컬 네트워크 권한(macOS 15~)·VPN(utun 100.x) 때문에 실패하거나 엉뚱한 주소가 나온다.
        cand += _mac_ips()
    for target in ("10.255.255.255", "192.168.255.255", "8.8.8.8"):
        cand.append(_route_ip(target) or "")
    try:
        cand += socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        pass
    for ip in cand:
        if _private(ip) and not ip.startswith("169.254."):
            return ip
    return None


def new_pin():
    st["pin"] = f"{secrets.randbelow(1000000):06d}"
    st["miss"] = 0


def start(server_cls, handler, port: int) -> str:
    """서버를 와이파이 주소에도 연다. 실패하면 이유 글을 돌려준다."""
    with _lock:
        if st["srv"]:
            return ""
        ip = lan_ip()
        if not ip:
            st["error"] = "이 컴퓨터의 와이파이 주소를 찾지 못했어요. 와이파이에 연결돼 있는지 확인하고, VPN을 켜 두었다면 끄고 다시 켜 주세요"
            return st["error"]
        try:
            srv = server_cls((ip, port), handler)
        except OSError as ex:
            st["error"] = f"주소를 열지 못했어요 ({ex.strerror or ex})"
            return st["error"]
        srv.lan = True
        st.update(srv=srv, ip=ip, error="")
        if not st["pin"]:
            new_pin()
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return ""


def stop():
    with _lock:
        srv, st["srv"] = st["srv"], None
    if srv:
        srv.shutdown()
        srv.server_close()


def set_on(on: bool, server_cls, handler, port: int) -> str:
    d = load()
    d["on"] = bool(on)
    save(d)
    if on:
        return start(server_cls, handler, port)
    stop()
    return ""


def token_ok(cookie_header: str | None) -> bool:
    t = ""
    for part in (cookie_header or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == COOKIE:
            t = v
    return bool(t) and any(secrets.compare_digest(t, x.get("t", "")) for x in load().get("devices", []))


def device_name(ua: str) -> str:
    ua = ua or ""
    for k, n in (("iPhone", "아이폰"), ("iPad", "아이패드"), ("Android", "안드로이드"), ("Macintosh", "맥"), ("Windows", "윈도우")):
        if k in ua:
            return n
    return "기기"


def pair(pin: str, ua: str) -> str | None:
    """PIN이 맞으면 새 토큰. 5번 틀리면 PIN을 바꾼다."""
    with _lock:
        if not st["pin"]:
            return None
        if not secrets.compare_digest(str(pin or ""), st["pin"]):
            st["miss"] += 1
            if st["miss"] >= 5:
                new_pin()
            return None
        t = secrets.token_urlsafe(32)
        d = load()
        d.setdefault("devices", []).append({"t": t, "name": device_name(ua), "at": int(time.time())})
        d["devices"] = d["devices"][-20:]
        save(d)
        new_pin()  # 한 번 쓴 PIN은 다시 못 쓰게
        return t


def info(port: int) -> dict:
    d = load()
    on, ip = bool(st["srv"]), st["ip"]
    url = f"http://{ip}:{port}/" if on and ip else ""
    qr = ""
    if url:
        import segno
        qr = segno.make(f"{url}?pin={st['pin']}", error="m").svg_inline(scale=5, border=2, dark="#1d1d1f")
    return {"on": on, "want": bool(d.get("on")), "ip": ip, "url": url, "pin": st["pin"] if on else "",
            "qr": qr, "error": st["error"], "devices": [{"name": x.get("name"), "at": x.get("at")} for x in d.get("devices", [])]}


def forget_all():
    d = load()
    d["devices"] = []
    save(d)
    new_pin()
