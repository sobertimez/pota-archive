"""포타 보관함 서버 — http://127.0.0.1:8772/

링크를 넣으면 작업 줄에 쌓고, 한 번에 하나씩 받아 보관함\\채널\\시리즈\\글 폴더에 TXT·HTML·PDF로 저장한다.
로그인: 「포스타입 로그인」 → 지금 화면을 연 브라우저를 전용 프로필(data/login-profile)로 띄워 사용자가 직접 로그인 → 쿠키만 data/cookies.json에 저장.
"""
from __future__ import annotations

import json
import re
import mimetypes
import os
import shutil
import sys
import threading
import time
import traceback
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import browser  # noqa: E402
import classify  # noqa: E402
import extras  # noqa: E402
import lan  # noqa: E402
import version  # noqa: E402
import postype as pt  # noqa: E402

PORT = int(os.environ.get("POTA_PORT") or 8772)  # 시험용으로 바꿀 수 있음
APP = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))  # 빌드하면 index.html이 묶음 안에
LOGIN_PROFILE = pt.DATA / "login-profile"
TRASH = pt.DATA / "_trash"

lock = threading.Lock()
queue: deque = deque()          # {"kind": "post"|"series", "id": int, "src": str}
state = {"current": None, "log": deque(maxlen=200), "done": 0, "failed": 0,
         "login": {"busy": False, "msg": ""}, "loginState": None,
         "lastAuto": 0, "loginLost": 0, "autoNote": ""}
wake = threading.Event()


def log(msg: str):
    line = time.strftime("%H:%M:%S ") + msg
    print(line, flush=True)
    state["log"].append(line)


# ───────────────────────── PDF (Edge, Playwright) ─────────────────────────
class Printer:
    """PDF = 크롬 계열 브라우저(엣지 우선)를 헤드리스로 띄워 --print-to-pdf (Playwright 없이 → 빌드가 가벼움).
    여백·A4는 PAGE_CSS의 @page. 사용자가 브라우저를 켜 둬도 되도록 전용 프로필(data/print-profile)을 쓴다."""

    _lock = threading.Lock()  # 같은 인쇄 프로필을 쓰므로 작업 줄 인쇄와 밑줄 PDF가 겹치지 않게

    def __init__(self):
        self.exe = None

    def __call__(self, html_path: Path, pdf_path: Path):
        with Printer._lock:
            self._print(html_path, pdf_path)

    def _print(self, html_path: Path, pdf_path: Path):
        import subprocess
        if self.exe is None:
            self.exe = browser.print_exe()
        if not self.exe:
            raise RuntimeError("PDF를 만들 크롬 계열 브라우저(엣지·크롬 등)를 찾지 못했어요")
        tmp = pdf_path.with_suffix(".tmp.pdf")
        tmp.unlink(missing_ok=True)
        prof = pt.DATA / "print-profile"
        prof.mkdir(parents=True, exist_ok=True)
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        subprocess.run(browser.native([self.exe, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
                        "--no-pdf-header-footer", "--virtual-time-budget=15000", f"--user-data-dir={prof}",
                        f"--print-to-pdf={tmp}", html_path.resolve().as_uri()]),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=180, creationflags=flags)
        if not tmp.exists() or tmp.stat().st_size < 1000:
            raise RuntimeError("PDF가 만들어지지 않았어요")
        tmp.replace(pdf_path)

    def close(self):
        pass


# ───────────────────────── 작업 줄 ─────────────────────────
def worker():
    printer = Printer()
    while True:
        with lock:
            job = queue.popleft() if queue else None
        if not job:
            printer.close()
            wake.wait()
            wake.clear()
            continue
        state["current"] = job
        s = pt.session()
        try:
            if job["kind"] == "series":
                run_series(s, job["id"], printer, job, job.get("onlyNew"))
            elif job["kind"] == "channel":
                run_channel(s, job["id"], printer, job)
            elif job["kind"] == "verify":
                run_verify(s, job)
            elif job["kind"] == "restyle":
                run_restyle(job, printer)
            else:
                one(s, job["id"], printer, order=job.get("order"), auto=job.get("auto"))
        except Exception as e:  # noqa: BLE001
            state["failed"] += 1
            log(f"실패 {job['kind']} {job['id']}: {e}")
            traceback.print_exc()
            record_error(job, str(e))
        state["current"] = None


def run_series(s, sid, printer, job, only_new, prefix=""):
    info = pt.get_series(s, sid)
    items = pt.series_posts(s, sid)
    log(f"{prefix}시리즈 「{info.get('title')}」 {len(items)}편")
    idx = pt.load_index()
    idx["series"][str(sid)] = {"id": sid, "title": info.get("title"),
                               "description": info.get("description") or "",
                               "posts": [it["postId"] for it in items], "checkedAt": int(time.time())}
    pt.save_index(idx)
    for i, it in enumerate(items, 1):
        job["progress"] = f"{prefix}{info.get('title')} {i}/{len(items)}"
        one(s, it["postId"], printer, order=i, only_new=only_new, auto=job.get("auto"))
    return {it["postId"] for it in items}


def run_channel(s, name, printer, job):
    """채널(작가 페이지) 전체: 시리즈는 시리즈 순서대로, 시리즈에 없는 글은 낱개로. 이미 전문으로 받은 글은 건너뛴다."""
    info = pt.channel_info(s, name)
    cid = info.get("channelId") or info.get("id")
    series = pt.channel_series(s, cid)
    posts = pt.channel_posts(s, cid)
    log(f"채널 「{info.get('title')}」(@{name}) 시리즈 {len(series)}개 · 글 {len(posts)}편")
    idx = pt.load_index()
    idx.setdefault("channels", {})[name] = {"id": cid, "name": name, "title": info.get("title"),
                                            "series": [x.get("seriesId") or x.get("id") for x in series],
                                            "checkedAt": int(time.time())}
    pt.save_index(idx)
    done = set()
    for k, x in enumerate(series, 1):
        try:
            done |= run_series(s, x.get("seriesId") or x.get("id"), printer, job, True, prefix=f"[{k}/{len(series)}] ")
        except Exception as e:  # noqa: BLE001  시리즈 하나가 실패해도 나머지는 계속
            state["failed"] += 1
            log(f"실패 시리즈 {x.get('title')}: {e}")
    rest = [p for p in posts if p["postId"] not in done]
    for i, p in enumerate(rest, 1):
        job["progress"] = f"낱개 글 {i}/{len(rest)}"
        one(s, p["postId"], printer, only_new=True, auto=job.get("auto"))
    log(f"채널 「{info.get('title')}」 끝 — 시리즈 글 {len(done)}편 · 낱개 글 {len(rest)}편 확인")


def one(s, pid: int, printer, order=None, only_new=False, auto=False):
    first = str(pid) not in pt.load_index()["posts"]
    if only_new:
        prev = pt.load_index()["posts"].get(str(pid))
        if prev and not prev.get("error") and not prev.get("cut"):
            return
    try:
        if order is None:
            prev = pt.load_index()["posts"].get(str(pid))
            order = (prev or {}).get("order")
        e = pt.save_post(s, pid, log=log, series_order=order, pdf_fn=printer)
        state["done"] += 1
        flag = {"login": " (로그인 벽에서 잘림)", "paid": " (유료 구간 전까지)"}.get(e["cut"], "")
        if first and auto:  # 자동 확인으로 새로 받은 글 → 「새 글」 표시
            idx = pt.load_index()
            if str(pid) in idx["posts"]:
                idx["posts"][str(pid)]["isNew"] = int(time.time())
                pt.save_index(idx)
            flag += " ★새 글"
        log(f"저장 「{e['title']}」 {e['chars']:,}자 · 그림 {e['images']}{flag}")
    except Exception as ex:  # noqa: BLE001
        state["failed"] += 1
        log(f"실패 글 {pid}: {ex}")
        record_error({"kind": "post", "id": pid}, str(ex))
    time.sleep(1.0)


def record_error(job, msg):
    if job["kind"] != "post":
        return
    idx = pt.load_index()
    e = idx["posts"].get(str(job["id"])) or {"id": job["id"], "title": f"글 {job['id']}", "url": f"https://www.postype.com/post/{job['id']}"}
    e["error"] = msg
    e["errorAt"] = int(time.time())
    idx["posts"][str(job["id"])] = e
    pt.save_index(idx)


def enqueue(kind, pid, **extra):
    with lock:
        if any(j["kind"] == kind and j["id"] == pid for j in queue):
            return False
        queue.append({"kind": kind, "id": pid, **extra})
    wake.set()
    return True


# ───────────────────────── 로그인 ─────────────────────────
def login_flow(ua: str = "", brave: bool = False):
    """화면을 열어 둔 브라우저를 보관함 전용 프로필로 평범하게 띄우고, 로그인되면 포스타입 쿠키만 가져온다."""
    st = state["login"]
    b = browser.pick(ua, brave)
    if not b["exe"]:
        st.update(busy=False, msg="로그인에 쓸 브라우저를 찾지 못했어요")
        return
    st.update(busy=True, msg=f"{b['name']} 창을 여는 중…")
    st["cancel"] = False
    port = 0  # 브라우저가 고른 포트를 프로필의 DevToolsActivePort에서 읽는다
    profile = LOGIN_PROFILE / Path(b["exe"]).stem.lower()
    ok, closed = False, False
    # 실패해도 예전 로그인은 지키도록 미리 보관 (2026-12-03: 두 번째 시도가 시간 초과되며 잘 되던 쿠키를 지웠음)
    prev = pt.COOKIES.read_text("utf-8") if pt.COOKIES.exists() else None
    try:
        proc = browser.launch(b["exe"], profile, "https://www.postype.com/login")
        hint = f" ({b['note']})" if b["note"] else ""
        st["msg"] = f"{b['name']} 창이 뜨면 포스타입에 로그인해 주세요 — 10분 안에{hint}"
        deadline = time.time() + 600
        misses, seen, last_status = 0, False, None
        while time.time() < deadline and not st.get("cancel"):
            time.sleep(2)
            cs = None
            # 앞선 시도의 창이 아직 떠 있으면 새 포트는 안 열리고 그 창이 주소를 받는다 → 프로필에 적힌 포트로도 붙어 본다
            for p_ in dict.fromkeys([port, browser.active_port(profile)]):
                if not p_:
                    continue
                try:
                    cs = browser.cookies(p_)
                    port = p_
                    break
                except Exception:  # noqa: BLE001  아직 안 떴거나 창을 닫음
                    pass
            if cs is None:
                misses += 1
                # 한 번 붙은 뒤 끊기면 창을 닫은 것 (웨일 등은 실행기 프로세스가 바로 끝나서 proc.poll()로는 모름)
                # 처음 뜰 때는 넉넉히 기다린다(맥은 새 프로필 첫 실행이 느림, 2026-12-06: 30초로는 모자랐음)
                if (seen and misses >= 2) or misses >= 45:
                    closed = True
                    break
                if not seen and misses in (8, 20):
                    st["msg"] = f"{b['name']} 창을 여는 중… 조금만 기다려 주세요{hint}"
                continue
            if not seen:
                st["msg"] = f"열린 {b['name']} 창에서 포스타입에 로그인해 주세요 — 10분 안에{hint}"
            misses, seen = 0, True
            if not cs:
                continue
            pt.DATA.mkdir(parents=True, exist_ok=True)
            tmp = pt.COOKIES.with_suffix(".try")
            tmp.write_text(json.dumps(cs, ensure_ascii=False), "utf-8")
            tmp.replace(pt.COOKIES)
            ls = pt.login_state()
            if ls.get("loggedIn"):
                state["loginState"] = ls
                ok = True
                break
            if ls.get("status") != last_status:
                last_status = ls.get("status")
                print(f"[로그인 확인] 쿠키 {len(cs)}개 · 계정 확인 응답 {last_status or ls.get('error')}", flush=True)
        if not ok and pt.COOKIES.exists() and pt.COOKIES.read_text("utf-8") != (prev or ""):
            # 창을 닫기 직전에 로그인했을 수 있으니 마지막으로 받은 쿠키를 한 번 더 확인
            # (2026-12-03: 유료 글은 전문으로 받아졌는데 창을 닫자 로그인이 지워졌음)
            ls = pt.login_state()
            if ls.get("loggedIn"):
                state["loginState"] = ls
                ok = True
            else:
                log(f"로그인 확인 실패 — 계정 확인 응답 {ls.get('status') or ls.get('error') or '없음'}")
        if port:
            browser.close(port)
        if ok:
            st["msg"] = "로그인됐어요"
            log(f"포스타입 로그인 연결됨 ({b['name']}) — 확인 {state['loginState'].get('via')}")
            state["loginLost"] = 0
            state["lastAuto"] = int(time.time())
            requeue_cut()
        else:
            restore_cookies(prev)
            ls = state["loginState"] = pt.login_state()
            if ls.get("loggedIn"):
                st["msg"] = ""
            elif st.get("cancel"):
                st["msg"] = ""
            else:
                st["msg"] = (("로그인 전에 창이 닫혔어요. 다시 눌러 주세요." if seen
                              else f"{b['name']} 창에 연결하지 못했어요. 열린 {b['name']} 창을 모두 닫고 다시 눌러 주세요.") if closed
                             else "로그인을 확인하지 못했어요. 다시 눌러 주세요.")
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        restore_cookies(prev)
        st["msg"] = f"로그인 창을 열지 못했어요: {e}"
    finally:
        st["busy"] = False


def requeue_cut() -> int:
    """로그인하면(또는 로그인된 채 서버를 켜면) 알아서 채우기:
    ① 로그인 벽에서 잘린 글 ② 받다가 실패한 글 → 다시 받기
    ③ 넣어 둔 채널·시리즈 → 새 글·빠진 글만 받기(이미 전문으로 받은 글은 건너뜀)."""
    idx = pt.load_index()
    n = fails = 0
    for e in idx["posts"].values():
        if e.get("cut") == "login" or e.get("error"):
            if enqueue("post", int(e["id"])):
                n += 1
                fails += bool(e.get("error"))
    in_channel = {s for c in idx.get("channels", {}).values() for s in c.get("series", [])}
    chans = [c for c in idx.get("channels", {})]
    sers = [int(s) for s in idx.get("series", {}) if int(s) not in in_channel]
    for c in chans:
        enqueue("channel", c, auto=True)
    for s in sers:
        enqueue("series", s, onlyNew=True, auto=True)
    if n or chans or sers:
        log(f"자동 확인: 다시 받을 글 {n}편(실패 {fails}편 포함) · 채널 {len(chans)}개 · 시리즈 {len(sers)}개에서 빠진 글 확인")
    state["requeued"] = n
    return n


# ───────────────────────── 자동 확인 · 원문 확인 ─────────────────────────
VERIFY_BATCH = 30  # 한 번에 원문(수정·삭제)을 확인할 글 수 — 오래 확인 안 한 글부터 돌아가며


def run_restyle(job, printer):
    """예전 판에서 받은 글을 지금 모양(글꼴·말풍선 등)으로 다시 만들기 — 내려받지 않고 저장된 파일로."""
    todo = [e for e in pt.load_index()["posts"].values() if pt.needs_restyle(e)]
    n = 0
    for i, e in enumerate(todo, 1):
        job["progress"] = f"{i}/{len(todo)}"
        try:
            n += pt.restyle_post(e, pdf_fn=printer)
        except Exception as ex:  # noqa: BLE001
            log(f"  새 모양으로 못 바꿈 「{e.get('title')}」: {ex}")
    if n:
        log(f"받아 둔 글 {n}편을 새 모양(글꼴·말풍선)으로 바꿨어요")


def run_verify(s, job):
    """작가가 글을 고쳤는지·지웠는지 확인. 고쳤으면 다시 받기(옛 판은 _versions에 보관), 지웠으면 「원문 삭제됨」."""
    idx = pt.load_index()
    posts = sorted((e for e in idx["posts"].values() if e.get("folder") and not e.get("error")),
                   key=lambda e: e.get("verifiedAt") or 0)[:job.get("n", VERIFY_BATCH)]
    changed = gone = 0
    for i, e in enumerate(posts, 1):
        job["progress"] = f"원문 확인 {i}/{len(posts)}"
        pid = e["id"]
        mark = {}
        try:
            raw = pt.get_content(s, pid).get("html") or ""
            mark = {"gone": None}
            if not e.get("cut") and "post-login-wall" not in raw:
                f = pt.LIB / e["folder"] / "_raw" / "content.html"
                old = e.get("hash") or (pt.content_hash(f.read_text("utf-8")) if f.exists() else "")
                if old and old != pt.content_hash(raw):
                    if f.exists() and pt.only_added(f.read_text("utf-8"), raw):
                        log(f"내용이 늘어난 글 「{e['title']}」(구독자 전용 단락 등) — 새로 받아요")
                    else:
                        changed += 1
                        log(f"고쳐진 글 발견 「{e['title']}」 — 새 판을 받고 옛 판은 따로 보관해요")
                    enqueue("post", pid)
        except pt.PostypeError as ex:
            if ex.status == 404:
                if not e.get("gone"):
                    gone += 1
                    log(f"원문이 내려간 글 「{e['title']}」 — 받아 둔 사본은 그대로 있어요")
                mark = {"gone": e.get("gone") or int(time.time())}
        except Exception as ex:  # noqa: BLE001
            log(f"원문 확인 실패 {pid}: {ex}")
        cur = pt.load_index()
        if str(pid) in cur["posts"]:
            cur["posts"][str(pid)]["verifiedAt"] = int(time.time())
            for k, v in mark.items():
                if v is None:
                    cur["posts"][str(pid)].pop(k, None)
                else:
                    cur["posts"][str(pid)][k] = v
            pt.save_index(cur)
        time.sleep(1.0)
    log(f"원문 확인 {len(posts)}편 — 고쳐짐 {changed} · 내려감 {gone}")


def auto_check(reason="자동"):
    """새 글 확인(채널·시리즈) + 잘린/실패 글 다시 받기 + 원문 수정·삭제 확인. 로그인돼 있을 때만."""
    ls = state["loginState"] = pt.login_state()
    if not ls.get("loggedIn"):
        state["autoNote"] = "로그인이 풀려서 자동 확인을 쉬고 있어요"
        log(f"{reason} 확인 건너뜀 — 로그인 필요")
        return False
    state["lastAuto"] = int(time.time())
    state["autoNote"] = ""
    log(f"{reason} 확인 시작")
    requeue_cut()
    enqueue("verify", 0)
    return True


def _vtuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v))[:3])


def check_update():
    """다운로드 페이지의 version.json만 읽어 새 버전이 있는지 본다(내 정보는 보내지 않음)."""
    if not version.UPDATE_URL:
        return
    try:
        import requests
        d = requests.get(version.UPDATE_URL, timeout=15, headers={"User-Agent": f"PotaArchive/{version.VERSION}"}).json()
        if _vtuple(d.get("version")) > _vtuple(version.VERSION):
            key = "mac" if sys.platform == "darwin" else "win"
            state["update"] = {"version": d.get("version"), "notes": d.get("notes") or "",
                               "url": d.get(key) or d.get("url") or ""}
            log(f"새 버전 {d.get('version')}이 나왔어요")
    except Exception as e:  # noqa: BLE001
        print(f"[업데이트 확인 실패] {e}", flush=True)


def scheduler():
    """1분마다: 로그인 만료 감시(30분마다) · 설정한 시간마다 자동 확인."""
    last_login_check = time.time()
    last_update = 0.0
    while True:
        if time.time() - last_update >= 86400:  # 하루 한 번 업데이트 확인
            last_update = time.time()
            check_update()
        time.sleep(60)
        try:
            now = time.time()
            if now - last_login_check >= 1800 and not state["login"]["busy"]:
                last_login_check = now
                was = (state["loginState"] or {}).get("loggedIn")
                state["loginState"] = pt.login_state()
                if was and not state["loginState"].get("loggedIn"):
                    state["loginLost"] = int(now)
                    log("로그인이 풀렸어요 — 다시 로그인해야 전문을 받아요")
            hours = extras.load_settings().get("autoHours") or 0
            busy = state["current"] or queue or state["login"]["busy"]
            if hours and not busy and now - (state["lastAuto"] or 0) >= hours * 3600:
                auto_check()
        except Exception:  # noqa: BLE001
            traceback.print_exc()


def restore_cookies(prev):
    """로그인 시도가 실패하면 시도 전 쿠키로 되돌린다(없었으면 지운다)."""
    if prev is None:
        pt.COOKIES.unlink(missing_ok=True)
    else:
        pt.COOKIES.write_text(prev, "utf-8")


# ───────────────────────── 목록 ─────────────────────────
def backfill_tags():
    """예전에 받은 글(ptTags 없음)은 _raw/post.json에서 포스타입 태그를 채운다. 한 번만 돌면 됨."""
    idx = pt.load_index()
    changed = False
    for e in idx["posts"].values():
        if "ptTags" in e or not e.get("folder"):
            continue
        raw = pt.LIB / e["folder"] / "_raw" / "post.json"
        if raw.exists():
            try:
                d = json.loads(raw.read_text("utf-8"))
                e["ptTags"] = [x if isinstance(x, str) else (x.get("name") or "") for x in (d.get("tags") or [])]
                e["ptTags"] = [x for x in e["ptTags"] if x]
                e.setdefault("summary", (d.get("summary") or "")[:200])
                changed = True
            except ValueError:
                pass
    if changed:
        pt.save_index(idx)


def library():
    idx = pt.load_index()
    rules = classify.load_rules()
    posts = []
    for e in idx["posts"].values():
        e = classify.apply(e, rules)
        if e.get("folder"):
            e["missing"] = not (pt.LIB / e["folder"]).exists()
        posts.append(e)
    return {"posts": posts, "series": idx["series"], "rules": rules}


# ───────────────────────── 휴지통 ─────────────────────────
# 지운 글: data/_trash/<지운 때>_<postId>/ 에 글 폴더째 옮기고, 색인 항목은 그 안 _entry.json에 보관
def _prune_empty(folder: Path):
    """보관함 안에서 비어 버린 시리즈·채널 폴더를 정리한다."""
    lib = pt.LIB.resolve()
    f = folder.resolve()
    while f != lib and lib in f.parents and f.exists() and not any(f.iterdir()):
        f.rmdir()
        f = f.parent


def trash_posts(ids) -> list[str]:
    with lock:  # 받는 중인 작업 줄에서 빼기
        for j in [j for j in queue if j["kind"] == "post" and j["id"] in {int(x) for x in ids}]:
            queue.remove(j)
    idx = pt.load_index()
    keys = []
    for pid in ids:
        e = idx["posts"].pop(str(pid), None)
        if not e:
            continue
        dest = TRASH / f"{int(time.time() * 1000)}_{pid}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        src = pt.LIB / e["folder"] if e.get("folder") else None
        if src and src.exists():
            shutil.move(str(src), str(dest))
            _prune_empty(src.parent)
        else:
            dest.mkdir(parents=True, exist_ok=True)
        e["deletedAt"] = int(time.time())
        (dest / "_entry.json").write_text(json.dumps(e, ensure_ascii=False, indent=1), "utf-8")
        keys.append(dest.name)
    pt.save_index(idx)
    return keys


def trash_list():
    out = []
    if not TRASH.exists():
        return out
    for f in sorted(TRASH.iterdir(), reverse=True):
        if not f.is_dir():
            continue
        ej = f / "_entry.json"
        e = {}
        if ej.exists():
            try:
                e = json.loads(ej.read_text("utf-8"))
            except ValueError:
                pass
        size = sum(x.stat().st_size for x in f.rglob("*") if x.is_file())
        out.append({"key": f.name, "id": e.get("id"), "title": e.get("title") or f.name, "series": e.get("series") or "",
                    "channel": e.get("channel") or "", "deletedAt": e.get("deletedAt") or int(f.stat().st_mtime),
                    "size": size, "restorable": bool(e.get("id"))})
    return out


def _trash_dir(key: str) -> Path | None:
    f = (TRASH / str(key)).resolve()
    return f if TRASH.resolve() in f.parents and f.is_dir() else None


def restore_trash(keys) -> int:
    idx = pt.load_index()
    n = 0
    for key in keys:
        f = _trash_dir(key)
        if not f or not (f / "_entry.json").exists():
            continue
        e = json.loads((f / "_entry.json").read_text("utf-8"))
        if str(e.get("id")) in idx["posts"]:  # 그 사이 다시 받은 글이면 휴지통 것은 그대로 둔다
            continue
        (f / "_entry.json").unlink()
        e.pop("deletedAt", None)
        target = pt.LIB / e["folder"] if e.get("folder") else None
        if target:
            if target.exists():
                target = target.with_name(target.name + f" ({int(time.time())})")
                e["folder"] = target.relative_to(pt.LIB).as_posix()
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(f), str(target))
        else:
            shutil.rmtree(f, ignore_errors=True)
        idx["posts"][str(e["id"])] = e
        n += 1
    pt.save_index(idx)
    return n


def purge_trash(keys=None) -> int:
    """keys=None일 때만(요청에 all: true) 휴지통 전체를 완전히 지운다. 빈 목록이면 아무것도 안 지움."""
    n = 0
    targets = [_trash_dir(k) for k in keys] if keys is not None else ([x for x in TRASH.iterdir() if x.is_dir()] if TRASH.exists() else [])
    for f in targets:
        if f:
            shutil.rmtree(f, ignore_errors=True)
            n += 1
    return n


def edit_posts(ids, fn):
    """색인의 글들을 fn(entry)로 고치고 저장. 고친 항목들을 돌려준다."""
    idx = pt.load_index()
    out = []
    for pid in ids:
        e = idx["posts"].get(str(pid))
        if e:
            fn(e)
            out.append(e)
    pt.save_index(idx)
    return out


HL_PRINTER = Printer()


def make_hl_pdf(pid: int) -> tuple[Path, int]:
    """밑줄을 칠한 PDF를 글 폴더에 「<제목> (밑줄).pdf」로 만든다. 원래 PDF는 그대로."""
    e = pt.load_index()["posts"].get(str(pid))
    if not e or not e.get("folder"):
        raise ValueError("받아 둔 글이 없어요")
    hls = (extras.load_notes().get(f"p{pid}") or {}).get("hl") or []
    if not hls:
        raise ValueError("이 글엔 밑줄이 없어요")
    folder = pt.LIB / e["folder"]
    hp = folder / f"{e['base']}.html"
    if not hp.exists():
        raise ValueError("HTML 파일이 없어요")
    doc, n = extras.hl_html(hp, hls)
    tmp = folder / "_hl_print.html"  # 그림 경로(images/…)가 맞도록 같은 폴더에
    tmp.write_text(doc, "utf-8")
    out = folder / f"{e['base']} (밑줄).pdf"
    try:
        HL_PRINTER(tmp, out)
    finally:
        tmp.unlink(missing_ok=True)
    log(f"밑줄 PDF 만듦 「{e['title']}」 밑줄 {n}/{len(hls)}개")
    return out, n


# ───────────────────────── HTTP ─────────────────────────
class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    @property
    def remote(self) -> bool:
        """휴대폰(와이파이 주소)으로 들어온 요청인가 — lan.py"""
        return getattr(self.server, "lan", False)

    def guard(self, method: str, path: str) -> bool:
        """와이파이로 들어온 요청은 연결된 기기만, 읽기·메모 쪽만 통과."""
        if not self.remote or path in lan.OPEN:
            return True
        if not lan.token_ok(self.headers.get("Cookie")):
            self.send(401, {"error": "휴대폰 연결이 필요해요", "pair": True})
            return False
        ok = (path in lan.ALLOW_GET or path.startswith("/lib/")) if method == "GET" else path in lan.ALLOW_POST
        if not ok:
            self.send(403, {"error": "이 기능은 PC에서만 할 수 있어요"})
        return ok

    def do_GET(self):
        path = unquote(urlparse(self.path).path)
        if not self.guard("GET", path):
            return
        if path == "/api/remote":
            return self.send(200, {"remote": self.remote, "paired": not self.remote or lan.token_ok(self.headers.get("Cookie"))})
        if path == "/api/lan":
            return self.send(200, lan.info(PORT))
        if path in ("/", "/index.html"):
            return self.send(200, (APP / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/library":
            return self.send(200, library())
        if path == "/api/trash":
            return self.send(200, {"items": trash_list()})
        if path == "/api/settings":
            return self.send(200, extras.load_settings())
        if path == "/api/notes":
            return self.send(200, extras.load_notes())
        if path == "/api/reading":
            return self.send(200, extras.load_reading())
        if path == "/api/backup":
            return self.send(200, extras.backup())
        if path == "/api/about":
            return self.send(200, {"version": version.VERSION, "data": str(pt.DATA), "lib": str(pt.LIB),
                                   "update": state.get("update"), "frozen": pt.FROZEN,
                                   "platform": sys.platform})
        if path == "/api/search":
            q = parse_qs(urlparse(self.path).query).get("q", [""])[0]
            return self.send(200, {"hits": extras.search(q)})
        if path == "/api/epub":
            qs = parse_qs(urlparse(self.path).query)
            sid = qs.get("series", [""])[0]
            try:
                f = extras.build_epub(int(sid), hl=qs.get("hl", [""])[0] == "1")
            except (ValueError, KeyError) as ex:
                return self.send(400, {"error": str(ex)})
            data = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/epub+zip")
            self.send_header("Content-Disposition", f"attachment; filename=\"series.epub\"; filename*=UTF-8''{quote(f.name)}")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            log(f"EPUB 만듦 「{f.name}」")
            return
        if path == "/api/status":
            if state["loginState"] is None:
                state["loginState"] = pt.login_state()
            with lock:
                q = [dict(j) for j in queue]
            return self.send(200, {"current": state["current"], "queue": q, "log": list(state["log"])[-60:],
                                   "done": state["done"], "failed": state["failed"],
                                   "login": state["login"], "loginState": state["loginState"],
                                   "requeued": state.get("requeued", 0), "lastAuto": state["lastAuto"],
                                   "loginLost": state["loginLost"], "autoNote": state["autoNote"],
                                   "autoHours": extras.load_settings().get("autoHours"),
                                   "version": version.VERSION, "update": state.get("update")})
        if path.startswith("/lib/"):
            f = (pt.LIB / path[5:]).resolve()
            if pt.LIB.resolve() not in f.parents or not f.is_file():
                return self.send(404, {"error": "없음"})
            ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
            if ctype.startswith("text/"):
                ctype += "; charset=utf-8"
            return self.send(200, f.read_bytes(), ctype)
        self.send(404, {"error": "없음"})

    def do_POST(self):
        path = urlparse(self.path).path
        if not self.guard("POST", path):
            return
        try:
            d = self.body()
        except ValueError:
            return self.send(400, {"error": "잘못된 요청"})
        if path == "/api/pair":
            if not self.remote:
                return self.send(400, {"error": "휴대폰에서만 써요"})
            t = lan.pair(str(d.get("pin") or ""), self.headers.get("User-Agent", ""))
            if not t:
                return self.send(403, {"error": "PIN이 맞지 않아요. PC 화면의 숫자를 다시 확인해 주세요."})
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Set-Cookie", f"{lan.COOKIE}={t}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Strict")
            self.end_headers()
            self.wfile.write(body)
            log("휴대폰을 연결했어요")
            return
        if path == "/api/lan":
            if "on" in d:
                err = lan.set_on(bool(d["on"]), OneServer, H, PORT)
                if err:
                    return self.send(400, {"error": err})
            if d.get("forget"):
                lan.forget_all()
            if d.get("newPin"):
                lan.new_pin()
            return self.send(200, lan.info(PORT))
        if path == "/api/add":
            added, bad = [], []
            for line in str(d.get("text", "")).replace(",", "\n").split():
                try:
                    r = pt.resolve(line)
                except Exception:  # noqa: BLE001
                    r = None
                if not r:
                    bad.append(line)
                    continue
                # 시리즈를 다시 넣으면 이미 전문으로 받은 편은 건너뛰고 새 편·잘린 편만 받는다
                enqueue(r[0], r[1], **({"onlyNew": True} if r[0] == "series" else {}))  # 채널도 새 글·잘린 글만
                added.append({"kind": r[0], "id": r[1]})
            return self.send(200, {"added": added, "bad": bad})
        if path == "/api/classify":
            # {ids, category, learn}: 직접 분류. category ""면 자동 분류로 되돌림
            cat = str(d.get("category") or "").strip()
            def setcat(e):
                if cat:
                    e["category"], e["categoryManual"] = cat, True
                else:
                    e.pop("category", None); e.pop("categoryManual", None)
            changed = edit_posts(d.get("ids", []), setcat)
            learned = []
            if cat and d.get("learn", True):
                rules = classify.load_rules()
                learned = classify.learn(rules, cat, changed)
                classify.save_rules(rules)
            elif cat:
                rules = classify.load_rules()
                if not any(c["name"] == cat for c in rules["categories"]):
                    rules["categories"].append({"name": cat, "keywords": []})
                    classify.save_rules(rules)
            return self.send(200, {"ok": True, "learned": learned})
        if path == "/api/tags":
            # {ids, add:[], remove:[]}
            add = [str(x).strip().lstrip("#") for x in d.get("add", []) if str(x).strip().lstrip("#")]
            rem = [str(x).strip().lstrip("#") for x in d.get("remove", []) if str(x).strip().lstrip("#")]
            def settags(e):
                tags = [x for x in e.get("tags", []) if x not in rem]
                gone = [x for x in e.get("tagsRemoved", []) if x not in add]
                for x in add:
                    if x not in tags:
                        tags.append(x)
                for x in rem:
                    if x not in gone:
                        gone.append(x)
                e["tags"], e["tagsRemoved"] = tags, gone
            edit_posts(d.get("ids", []), settags)
            return self.send(200, {"ok": True})
        if path == "/api/rules":
            # {categories:[...], renames:{옛 이름: 새 이름}} — 이름 바꾸기·지우기는 직접 분류한 글에도 반영
            old = {c["name"] for c in classify.load_rules()["categories"]}
            new = classify.save_rules({"categories": d.get("categories", [])})
            names = {c["name"] for c in new["categories"]}
            renames = {k: v for k, v in (d.get("renames") or {}).items() if v in names}
            gone = old - names - set(renames)
            idx = pt.load_index()
            for e in idx["posts"].values():
                c = e.get("category")
                if e.get("categoryManual") and c in renames:
                    e["category"] = renames[c]
                elif e.get("categoryManual") and c in gone:
                    e.pop("category", None); e.pop("categoryManual", None)
            pt.save_index(idx)
            return self.send(200, new)
        if path == "/api/redo":
            for pid in d.get("ids", []):
                enqueue("post", int(pid))
            return self.send(200, {"ok": True})
        if path == "/api/series/update":
            enqueue("series", int(d["id"]), onlyNew=True)
            return self.send(200, {"ok": True})
        if path == "/api/delete":
            return self.send(200, {"ok": True, "moved": trash_posts(d.get("ids", []))})
        if path == "/api/trash/restore":
            return self.send(200, {"ok": True, "restored": restore_trash(d.get("keys", []))})
        if path == "/api/trash/purge":
            return self.send(200, {"ok": True, "purged": purge_trash(None if d.get("all") is True else list(d.get("keys") or []))})
        if path == "/api/open":
            e = pt.load_index()["posts"].get(str(d.get("id")))
            target = pt.LIB / e["folder"] if e and e.get("folder") else pt.LIB
            target.mkdir(parents=True, exist_ok=True)
            browser.open_path(target)
            return self.send(200, {"ok": True})
        if path == "/api/login":
            if not state["login"]["busy"]:
                threading.Thread(target=login_flow, args=(self.headers.get("User-Agent", ""), bool(d.get("brave"))), daemon=True).start()
            return self.send(200, {"ok": True})
        if path == "/api/settings":
            return self.send(200, extras.save_settings(d))
        if path == "/api/open-folder":
            target = pt.DATA if d.get("which") == "data" else pt.LIB
            target.mkdir(parents=True, exist_ok=True)
            browser.open_path(target)
            return self.send(200, {"ok": True})
        if path == "/api/quit":
            self.send(200, {"ok": True})
            threading.Timer(0.5, lambda: os._exit(0)).start()
            return
        if path == "/api/check":
            ok = auto_check("지금")
            return self.send(200 if ok else 409, {"ok": ok, "error": "" if ok else "로그인해야 확인할 수 있어요"})
        if path == "/api/reading":
            extras.save_reading(d.get("items") or {})
            return self.send(200, {"ok": True})
        if path == "/api/backup/import":
            try:
                return self.send(200, {"ok": True, "added": extras.import_backup(d)})
            except ValueError as ex:
                return self.send(400, {"error": str(ex)})
        if path == "/api/pdf-hl":
            try:
                f, n = make_hl_pdf(int(d.get("id") or 0))
            except (ValueError, RuntimeError) as ex:
                return self.send(400, {"error": str(ex)})
            return self.send(200, {"ok": True, "name": f.name, "marked": n})
        if path == "/api/notes":
            try:
                return self.send(200, {"ok": True, "note": extras.save_note(d.get("key", ""), d.get("patch") or {})})
            except ValueError as ex:
                return self.send(400, {"error": str(ex)})
        if path == "/api/seen":
            idx = pt.load_index()
            for pid in d.get("ids", []):
                idx["posts"].get(str(pid), {}).pop("isNew", None)
            pt.save_index(idx)
            return self.send(200, {"ok": True})
        if path == "/api/login/cancel":
            state["login"]["cancel"] = True
            return self.send(200, {"ok": True})
        if path == "/api/login/check":
            state["loginState"] = pt.login_state()
            return self.send(200, state["loginState"])
        if path == "/api/logout":
            pt.COOKIES.unlink(missing_ok=True)
            state["loginState"] = {"loggedIn": False}
            return self.send(200, {"ok": True})
        self.send(404, {"error": "없음"})


class OneServer(ThreadingHTTPServer):
    """포트를 혼자 쓰는 서버. 윈도우는 SO_REUSEADDR면 같은 포트에 서버가 여러 개 떠서
    (2026-12-03: 5개가 동시에 떠 옛 서버가 요청을 받음) 이미 켜져 있으면 실패하게 한다."""
    allow_reuse_address = False

    def server_bind(self):
        import socket
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class _Tee:
    """검은 창 출력을 data/server.log에도 남긴다(창을 닫아도 원인을 볼 수 있게)."""
    def __init__(self, a, f):
        self.a, self.f = a, f

    def write(self, s):
        for x in (self.a, self.f):
            try:
                x.write(s); x.flush()
            except Exception:  # noqa: BLE001
                pass

    def flush(self):
        pass


def main():
    pt.LIB.mkdir(parents=True, exist_ok=True)
    pt.DATA.mkdir(parents=True, exist_ok=True)
    # 포트부터 잡는다 — 이미 켜져 있으면 작업·자동 확인을 시작하지 않고 화면만 연다
    # (2026-12-03: 두 번째로 켜면 포트 확인 전에 작업 줄·자동 확인이 먼저 돌았음)
    try:
        srv = OneServer(("127.0.0.1", PORT), H)
    except OSError:
        webbrowser.open(f"http://127.0.0.1:{PORT}/")
        return
    lf = open(pt.DATA / "server.log", "a", encoding="utf-8")
    lf.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} 서버 시작 ===\n")
    sys.stdout, sys.stderr = _Tee(sys.stdout, lf), _Tee(sys.stderr, lf)
    backfill_tags()
    # 예전 판에서 받은 글이 있으면 지금 모양으로 다시 만들기(작업 줄 맨 앞, 내려받기 없음)
    if any(pt.needs_restyle(e) for e in pt.load_index()["posts"].values()):
        enqueue("restyle", 0)
    threading.Thread(target=worker, daemon=True).start()

    def _startup_check():  # 켤 때 이미 로그인돼 있으면 자동 확인 한 번
        state["loginState"] = pt.login_state()
        if state["loginState"].get("loggedIn"):
            auto_check("켤 때")
    threading.Thread(target=_startup_check, daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    if lan.load().get("on"):  # 휴대폰에서 열기를 켜 둔 채 껐으면 다시 켬
        err = lan.start(OneServer, H, PORT)
        print(f"휴대폰에서 열기: {err or lan.st['ip']}", flush=True)
    print(f"포타 보관함: http://127.0.0.1:{PORT}/  (이 창을 닫으면 꺼져요)", flush=True)
    if "--no-browser" not in sys.argv:
        webbrowser.open(f"http://127.0.0.1:{PORT}/")
    srv.serve_forever()


if __name__ == "__main__":
    main()
