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


def lan_ip() -> str | None:
    """와이파이(사설망) 주소. 바깥으로 패킷을 보내지 않고 경로만 물어본다."""
    import os
    if os.environ.get("POTA_LAN_IP"):  # 시험용(127.0.0.2 등 — 방화벽 창 없이 시험)
        return os.environ["POTA_LAN_IP"]
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
    except OSError:
        ip = None
    finally:
        s.close()
    if ip and (ip.startswith(("10.", "192.168.")) or (ip.startswith("172.") and 16 <= int(ip.split(".")[1]) <= 31)):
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
            st["error"] = "와이파이(공유기)에 연결돼 있지 않아요"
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
