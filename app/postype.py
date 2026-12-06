"""포스타입 글 받기: 링크 판별 · API 호출 · TXT/HTML/PDF 저장.

API (2026-12 확인, 로그인 없이도 공개 글은 열림):
  GET https://api.postype.com/api/v1/posts/<postId>            글 정보(제목·채널·시리즈·가격·구매 여부)
  GET https://api.postype.com/api/v1/post/content/<postId>     본문 HTML (data.html)
  GET https://api.postype.com/api/v1/series/<seriesId>          시리즈 정보
  GET https://api.postype.com/api/v1/series/<seriesId>/posts?page=N&size=50   시리즈 글 목록
  GET https://api.postype.com/api/v1/account                    로그인 확인(200 / 401)
로그인 안 하면 무료 글도 중간에 <div class="post-login-wall">에서 잘린다 → 로그인 쿠키 필요.
유료·성인 글은 사용자가 그 계정으로 볼 수 있는 만큼만 받는다(우회하지 않는다).
"""
from __future__ import annotations

import html as htmlmod
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup, NavigableString, Tag

API = "https://api.postype.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
def _documents() -> Path:
    """내 문서 폴더 (윈도우는 OneDrive 등으로 옮겨 둔 경우도 레지스트리에서 찾음)."""
    if sys.platform == "win32":
        try:
            import winreg
            k = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                               r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders")
            p = Path(os.path.expandvars(winreg.QueryValueEx(k, "Personal")[0]))
            if p.exists():
                return p
        except OSError:
            pass
    return Path.home() / "Documents"


# 데이터 위치
# · 소스로 돌릴 때(개발·지금 쓰는 PC): 프로그램 폴더 안 data\ · 보관함\ (예전 그대로)
# · 빌드한 프로그램(PyInstaller): 프로그램과 따로 — 업데이트로 프로그램을 덮어써도 남게
#     데이터: 윈도우 %LOCALAPPDATA%\PotaArchive · 맥 ~/Library/Application Support/PotaArchive
#     보관함: 내 문서\포타 보관함
FROZEN = bool(getattr(sys, "frozen", False))
if FROZEN or os.environ.get("POTA_USER_DIRS"):
    if sys.platform == "darwin":
        DATA = Path.home() / "Library" / "Application Support" / "PotaArchive"
    else:
        DATA = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "PotaArchive"
    LIB = _documents() / "포타 보관함"
else:
    ROOT = Path(__file__).resolve().parent.parent
    DATA = ROOT / "data"
    LIB = ROOT / "보관함"
# 시험용: 위치를 바꿔 띄우기 (빌드한 프로그램을 시험할 때 실제 내 문서·AppData를 건드리지 않게)
if os.environ.get("POTA_DATA"):
    DATA = Path(os.environ["POTA_DATA"])
if os.environ.get("POTA_LIB"):
    LIB = Path(os.environ["POTA_LIB"])
COOKIES = DATA / "cookies.json"
INDEX = DATA / "index.json"
KEEP_FIELDS = ("category", "categoryManual", "tags", "tagsRemoved", "isNew")  # 사용자 편집 칸·새 글 표시


# ───────────────────────── 세션 · 로그인 ─────────────────────────
def session() -> requests.Session:
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Origin": "https://www.postype.com",
                      "Referer": "https://www.postype.com/", "Accept": "application/json, text/plain, */*"})
    if COOKIES.exists():
        for c in json.loads(COOKIES.read_text("utf-8")):
            s.cookies.set(c["name"], c["value"], domain=c.get("domain"), path=c.get("path", "/"))
    return s


def login_state(s: requests.Session | None = None) -> dict:
    if not COOKIES.exists():
        return {"loggedIn": False}
    s = s or session()
    # 포스타입 화면이 쓰는 내 정보 주소(/api/v1/user/me)로 확인한다.
    # 예전에 쓰던 /api/v1/account는 정산 계좌 쪽이라 로그인해도 401이 나와 「로그인됐어요」가 안 떴다(2026-12-03).
    status = None
    for path in ("/api/v1/user/me", "/api/v1/account"):
        try:
            r = s.get(f"{API}{path}", timeout=15)
        except requests.RequestException as e:
            return {"loggedIn": False, "error": str(e)}
        status = r.status_code
        if r.status_code != 200:
            continue
        name = ""
        try:
            d = r.json()
            d = d.get("data", d) if isinstance(d, dict) else {}
            prof = d.get("profile") or d.get("userProfile") or {}
            name = (d.get("nickname") or prof.get("nickname") or d.get("name") or "") if isinstance(d, dict) else ""
        except ValueError:
            pass
        return {"loggedIn": True, "name": name, "via": path}
    return {"loggedIn": False, "expired": True, "status": status}


# ───────────────────────── 링크 판별 ─────────────────────────
def resolve(url: str) -> tuple[str, int] | None:
    """링크 → ('post', id) / ('series', id) / ('channel', 채널이름). posty.pe 짧은 주소는 따라간다."""
    url = url.strip()
    if not url:
        return None
    if not url.startswith("http"):
        url = "https://" + url
    host = urlparse(url).netloc.lower()
    if host.endswith("posty.pe"):
        r = requests.get(url, headers={"User-Agent": UA}, allow_redirects=True, timeout=20)
        url = r.url
        host = urlparse(url).netloc.lower()
    if "postype.com" not in host:
        return None
    path = urlparse(url).path
    m = re.search(r"/post/(\d+)", path)
    if m:
        return ("post", int(m.group(1)))
    m = re.search(r"/series/(\d+)", path)
    if m:
        return ("series", int(m.group(1)))
    # 채널(작가 페이지): www.postype.com/@이름 (뒤에 /post·/series가 아닌 탭 주소도) · 옛 주소 이름.postype.com
    m = re.match(r"/@([A-Za-z0-9_.-]+)", path)
    if m:
        return ("channel", m.group(1))
    sub = host.split(".postype.com")[0] if host.endswith(".postype.com") else ""
    if sub and sub not in ("www", "api", "m", "studio", "help"):
        return ("channel", sub)
    return None


# ───────────────────────── API ─────────────────────────
class PostypeError(Exception):
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


def _json(s: requests.Session, path: str, **params):
    for attempt in range(3):
        r = s.get(API + path, params=params or None, timeout=30)
        if r.status_code == 429:
            time.sleep(10 * (attempt + 1))
            continue
        break
    try:
        d = r.json()
    except ValueError:
        raise PostypeError(f"응답을 읽지 못했어요 ({r.status_code})", r.status_code)
    if r.status_code != 200:
        raise PostypeError(d.get("userMessage") or d.get("message") or f"오류 {r.status_code}", r.status_code)
    return d


def get_post(s, pid: int) -> dict:
    return _json(s, f"/api/v1/posts/{pid}")


def get_content(s, pid: int) -> dict:
    d = _json(s, f"/api/v1/post/content/{pid}")
    if d.get("status") != "success" or not d.get("data"):
        msg = {"no-login": "로그인이 필요한 글이에요", "adult": "성인 인증이 필요한 글이에요"}.get(d.get("status"))
        raise PostypeError(msg or d.get("message") or f"본문을 받지 못했어요 ({d.get('status')})")
    return d["data"]


def get_series(s, sid: int) -> dict:
    return _json(s, f"/api/v1/series/{sid}")


def series_posts(s, sid: int) -> list[dict]:
    out, page = [], 0
    while True:
        d = _json(s, f"/api/v1/series/{sid}/posts", page=page, size=50)
        for c in d.get("content", []):
            fi = c.get("feedItem") or {}
            if fi.get("postId"):
                out.append(fi)
        if d.get("last", True) or not d.get("content"):
            break
        page += 1
        time.sleep(0.5)
    out.sort(key=lambda x: x.get("publishedAt") or 0)
    return out


def channel_info(s, name: str) -> dict:
    return _json(s, f"/api/v1/channels/by/channel-name/{name}")


def channel_series(s, cid: int) -> list[dict]:
    out, page = [], 0
    while True:
        d = _json(s, f"/api/v1/channel/{cid}/series", page=page, size=50)
        out += d.get("content", [])
        if d.get("last", True) or not d.get("content"):
            break
        page += 1
        time.sleep(0.5)
    return out


def channel_posts(s, cid: int) -> list[dict]:
    """채널 활동 목록에서 글(POST)만. 최신순으로 온다 → 발행순으로 돌려준다."""
    out, page = [], 0
    while True:
        d = _json(s, f"/api/v2/channel/{cid}/activity/all", page=page, size=50)
        for c in d.get("content", []):
            fi = c.get("feedItem") or {}
            if c.get("type") == "POST" and fi.get("postId"):
                out.append(fi)
        if d.get("last", True) or not d.get("content"):
            break
        page += 1
        time.sleep(0.5)
    out.sort(key=lambda x: x.get("publishedAt") or 0)
    return out


# ───────────────────────── 색인 ─────────────────────────
def load_index() -> dict:
    if INDEX.exists():
        return json.loads(INDEX.read_text("utf-8"))
    return {"posts": {}, "series": {}}


def save_index(idx: dict):
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = INDEX.with_suffix(".tmp")
    tmp.write_text(json.dumps(idx, ensure_ascii=False, indent=1), "utf-8")
    tmp.replace(INDEX)


def safe(name: str, limit: int = 60) -> str:
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", name or "").strip().rstrip(".")
    name = re.sub(r"\s+", " ", name)
    return (name[:limit].rstrip() or "제목 없음")


# ───────────────────────── 본문 → TXT ─────────────────────────
BLOCKS = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "div", "blockquote", "figure", "ul", "ol", "li",
          "pre", "table", "tr", "hr", "section", "figcaption"}


def _inline_text(el) -> str:
    parts = []
    for n in el.descendants:
        if isinstance(n, NavigableString):
            if n.parent and n.parent.name in ("script", "style"):
                continue
            parts.append(str(n))
        elif isinstance(n, Tag) and n.name == "br":
            parts.append("\n")
    return "".join(parts)


def html_to_text(root: Tag) -> str:
    lines: list[str] = []

    def walk(el: Tag):
        for ch in el.children:
            if isinstance(ch, NavigableString):
                t = str(ch).strip()
                if t:
                    lines.append(t)
                continue
            if not isinstance(ch, Tag) or ch.name in ("script", "style"):
                continue
            cls = " ".join(ch.get("class", []))
            if ch.name == "hr" or "hr" in ch.get("class", []):
                lines.append("")
                lines.append("* * *")
                lines.append("")
            elif ch.name == "figure" or "photoset" in cls:
                n = len(ch.find_all("img"))
                cap = ch.find("figcaption")
                lines.append(f"[그림{' ' + str(n) + '장' if n > 1 else ''}]" + (f" {cap.get_text(' ', strip=True)}" if cap else ""))
            elif ch.name == "iframe":
                lines.append(f"[임베드] {ch.get('src', '')}")
            elif ch.name == "li":
                lines.append("· " + _inline_text(ch).strip())
            elif ch.name == "blockquote" and ({"blockquote-type5", "blockquote-type6"} & set(ch.get("class", []))):
                # 문자·카톡 말풍선: 받은 쪽(왼쪽 회색) ◀ · 보낸 쪽(오른쪽 파랑) ▶, 여러 줄이면 둘째 줄부터 들여쓰기
                mark = "▶ " if "blockquote-type6" in ch.get("class", []) else "◀ "
                t = _inline_text(ch).replace("\xa0", " ").strip()
                lines.append(mark + t.replace("\n", "\n  "))
            elif any(isinstance(c, Tag) and c.name in BLOCKS for c in ch.children):
                walk(ch)
            elif ch.name in BLOCKS:
                t = _inline_text(ch).replace("\xa0", " ")
                lines.append(t.rstrip() if t.strip() else "")
            else:
                t = _inline_text(ch).strip()
                if t:
                    lines.append(t)

    walk(root)
    text = "\n".join(lines)
    text = re.sub(r"\n{4,}", "\n\n\n", text)
    return text.strip("\n")


# ───────────────────────── HTML 틀 ─────────────────────────
PAGE_CSS = """
@page{size:A4;margin:18mm 16mm}
:root{--postype-post-text-color-red:#d9413c;--postype-post-text-color-orange:#e8772e;--postype-post-text-color-yellow:#d6a21e;
--postype-post-text-color-green:#3d9a52;--postype-post-text-color-blue:#2f6fd6;--postype-post-text-color-purple:#8a4fd1;
--postype-post-text-color-pink:#d64f95;--postype-post-text-color-gray:#8a8a8a;--postype-post-text-color-grey:#8a8a8a;
--postype-post-text-color-black:#222;--postype-post-text-color-white:#fff;--postype-post-text-color-brown:#8a5a3b}
*{box-sizing:border-box}
html{background:#f6f2ea}
body{margin:0 auto;max-width:760px;padding:48px 28px 80px;color:#26231f;background:#fffdf8;
 font-family:"Pretendard","Apple SD Gothic Neo","Malgun Gothic","Noto Sans KR",sans-serif;font-size:17px;line-height:1.85;word-break:keep-all;overflow-wrap:anywhere}
header{border-bottom:1px solid #e6dfd2;margin-bottom:36px;padding-bottom:20px}
.kicker{font:600 12px/1.4 "Pretendard","Malgun Gothic",sans-serif;letter-spacing:.06em;color:#9a8f7e}
h1.title{font-size:28px;line-height:1.35;margin:8px 0 4px}
.sub{color:#6e665a;margin:0 0 10px}
.meta{font:13px/1.6 "Pretendard","Malgun Gothic",sans-serif;color:#8b8274}
.meta a{color:inherit}
.post-content p,.post-content h1,.post-content h2,.post-content h3,.post-content h4,.post-content div{margin:0}
.post-content h3{font-size:1em;font-weight:400}
.post-content figure{margin:18px 0;text-align:center}
.post-content img{max-width:100%;height:auto}
.post-content .photoset-inner{display:flex;flex-wrap:wrap;gap:6px;justify-content:center}
.post-content hr{border:0;border-top:1px solid #d9d0c0;margin:28px auto;width:40%}
.post-content blockquote{margin:14px 0;padding:4px 16px;border-left:3px solid #ddd3c2;color:#5d564b}
/* 포스타입 인용 꼴(blockquote-type1~6) — 포스타입 스타일 파일 값 그대로(2026-12-06). 5·6 = 문자·카톡 말풍선(받은 쪽 회색 왼쪽 / 보낸 쪽 파랑 오른쪽) */
.post-content blockquote[class*=blockquote-type]{position:relative;-webkit-print-color-adjust:exact;print-color-adjust:exact;break-inside:avoid}
.post-content blockquote.blockquote-type1{border:0;width:75%;margin:18px auto;padding:32px 0 0;font-size:1.25em;line-height:1.5;text-align:center;color:inherit}
.post-content blockquote.blockquote-type1:before{content:"\\201C";position:absolute;top:0;left:calc(50% - 14px);width:28px;height:32px;font:68px/1 Georgia,Times,serif;text-align:center}
.post-content blockquote.blockquote-type2{border-left:4px solid #e3e5e8;padding:4px 0 4px 24px;color:inherit}
.post-content blockquote.blockquote-type3{border:1px solid #d5d8dc;border-radius:4px;padding:15px 27px;color:inherit}
.post-content blockquote.blockquote-type4{border:0;padding:0 0 0 28px;color:inherit}
.post-content blockquote.blockquote-type4:before{content:"\\201C";position:absolute;top:2px;left:0;width:20px;height:20px;font:44px/1 Georgia,Times,serif;text-align:center}
.post-content blockquote.blockquote-type5,.post-content blockquote.blockquote-type6{width:fit-content;min-width:48px;max-width:min(520px,100% - 28px);
 margin:6px 0;padding:10px 16px;border:0;border-radius:24px;text-align:left;
 font-family:"Pretendard","Apple SD Gothic Neo","Malgun Gothic",sans-serif;font-size:.94em;line-height:1.6}
.post-content blockquote.blockquote-type5{margin-right:auto;background:#eff1f4;color:#161d27e0}
.post-content blockquote.blockquote-type6{margin-left:auto;background:#3478ff;color:#fff}
.post-content blockquote.blockquote-type5:before,.post-content blockquote.blockquote-type6:before{content:"";position:absolute;top:0;width:14px;height:21px;
 -webkit-mask-repeat:no-repeat;mask-repeat:no-repeat;pointer-events:none}
.post-content blockquote.blockquote-type5:before{left:0;background:#eff1f4;
 -webkit-mask-image:url("data:image/svg+xml,%3Csvg width='14' height='21' viewBox='0 0 14 21' xmlns='http://www.w3.org/2000/svg'%3E%3Cpath d='M3.99998 14.5922V21L13.5 7.5C11.5 2 4.5 0 0 0C4.5 5 3.99998 8.09224 3.99998 14.5922Z'/%3E%3C/svg%3E");
 mask-image:url("data:image/svg+xml,%3Csvg width='14' height='21' viewBox='0 0 14 21' xmlns='http://www.w3.org/2000/svg'%3E%3Cpath d='M3.99998 14.5922V21L13.5 7.5C11.5 2 4.5 0 0 0C4.5 5 3.99998 8.09224 3.99998 14.5922Z'/%3E%3C/svg%3E")}
.post-content blockquote.blockquote-type6:before{right:0;background:#3478ff;
 -webkit-mask-image:url("data:image/svg+xml,%3Csvg width='14' height='21' viewBox='0 0 14 21' xmlns='http://www.w3.org/2000/svg'%3E%3Cpath d='M10 14.5922V21L0.5 7.5C2.5 2 9.5 0 14 0C9.5 5 10 8.09224 10 14.5922Z'/%3E%3C/svg%3E");
 mask-image:url("data:image/svg+xml,%3Csvg width='14' height='21' viewBox='0 0 14 21' xmlns='http://www.w3.org/2000/svg'%3E%3Cpath d='M10 14.5922V21L0.5 7.5C2.5 2 9.5 0 14 0C9.5 5 10 8.09224 10 14.5922Z'/%3E%3C/svg%3E")}
.post-content blockquote.blockquote-type6 a{color:#cfe0ff}
.post-content .text-center,.post-content [style*="text-align: center"],.post-content .align-center{text-align:center}
.post-content .text-right,.post-content .align-right{text-align:right}
.post-content .font-sans-serif{font-family:inherit}
.cut{margin:40px 0 0;padding:14px 18px;border:1px dashed #c9a96a;background:#fbf4e4;color:#7a5b1e;font:14px/1.6 "Pretendard","Malgun Gothic",sans-serif}
footer{margin-top:56px;font:12px/1.6 "Pretendard","Malgun Gothic",sans-serif;color:#a49a8a}
@media print{html,body{background:#fff}body{padding:0;max-width:none}a{text-decoration:none}figure{break-inside:avoid}}
"""


def _ts(sec) -> str:
    if not sec:
        return ""
    return datetime.fromtimestamp(int(sec)).strftime("%Y-%m-%d %H:%M")


def _img_ext(url: str, ctype: str) -> str:
    for e in (".jpg", ".jpeg", ".png", ".gif", ".webp"):
        if e in url.lower().split("?")[0]:
            return e
    return {"image/png": ".png", "image/gif": ".gif", "image/webp": ".webp"}.get(ctype, ".jpg")


# ───────────────────────── 글 하나 저장 ─────────────────────────
def body_text(raw: str) -> str:
    """본문 비교용 글자(벽·공백 빼고). 그림은 자리만."""
    soup = BeautifulSoup(raw or "", "html.parser")
    body = soup.find(id="post-content") or soup
    for w in body.select("[class*=-wall], [class*=paywall]"):
        w.decompose()
    return re.sub(r"\s+", "", body.get_text()) + "|img%d" % len(body.find_all("img"))


def only_added(old_raw: str, new_raw: str) -> bool:
    """새 판이 옛 글자를 하나도 빼거나 바꾸지 않고 덧붙기만 했는가 (구독자 전용 단락이 새로 보이는 경우 등)."""
    import difflib
    a, b = body_text(old_raw).rsplit("|img", 1)[0], body_text(new_raw).rsplit("|img", 1)[0]
    return all(op == "equal" or op == "insert" for op, *_ in difflib.SequenceMatcher(None, a, b).get_opcodes())


def content_hash(raw: str) -> str:
    import hashlib
    return hashlib.sha1(body_text(raw).encode("utf-8")).hexdigest()[:16]


def _keep_old_version(folder: Path, base: str, log) -> str:
    """작가가 글을 고쳤을 때 옛 판(TXT·HTML·PDF·그림·원본)을 _versions/<때>/로 옮겨 둔다."""
    import shutil
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    dest = folder / "_versions" / stamp
    dest.mkdir(parents=True, exist_ok=True)
    for f in list(folder.iterdir()):
        if f.name in ("_versions", "_raw"):
            continue
        shutil.move(str(f), str(dest / f.name))
    old_raw = folder / "_raw" / "content.html"
    if old_raw.exists():
        (dest / "_raw").mkdir(exist_ok=True)
        shutil.copy2(old_raw, dest / "_raw" / "content.html")
    log(f"  글이 고쳐져서 옛 판을 _versions/{stamp}에 보관했어요")
    return stamp


def restyle_post(e: dict, pdf_fn=None) -> bool:
    """예전 판에서 받아 둔 글을 지금 모양(PAGE_CSS·TXT 말풍선 표시)으로 다시 만든다 — 내려받기 없이 저장된 파일로.
    HTML은 <style>만 바꾸고(본문은 그대로), TXT는 말풍선이 있으면 본문만 _raw에서 다시, PDF는 있던 글만 다시 인쇄.
    이미 지금 모양이면 False. (2026-12-06: 1.0.2에서 글꼴·말풍선을 바꿨는데 예전에 받은 글은 그대로라 바뀌지 않았음)"""
    folder = LIB / (e.get("folder") or "")
    base = e.get("base") or ""
    h = folder / f"{base}.html"
    if not e.get("folder") or not h.exists():
        return False
    html = h.read_text("utf-8")
    m = re.search(r"<style>(.*?)</style>", html, flags=re.S)
    if not m or m.group(1) == PAGE_CSS:
        return False
    h.write_text(html[:m.start(1)] + PAGE_CSS + html[m.end(1):], "utf-8")
    raw_f, t = folder / "_raw" / "content.html", folder / f"{base}.txt"
    raw = raw_f.read_text("utf-8") if raw_f.exists() else ""
    if t.exists() and ("blockquote-type5" in raw or "blockquote-type6" in raw):
        old, sep = t.read_text("utf-8"), "─" * 30
        i = old.find(sep + "\n")
        if i >= 0:
            i += len(sep) + 1
            j = old.find("\n\n" + sep + "\n※", i)
            j = j if j >= 0 else len(old.rstrip("\n"))
            body = BeautifulSoup(raw, "html.parser")
            body = body.find(id="post-content") or body
            for w in body.select("[class*=-wall], [class*=paywall]"):
                w.decompose()
            new = html_to_text(body)
            plain = lambda x: re.sub(r"[◀▶] |\s", "", x)  # noqa: E731
            if plain(new) == plain(old[i:j]):  # 본문 글자가 같을 때만(표시만 바뀜)
                t.write_text(old[:i] + new + old[j:], "utf-8")
    if pdf_fn and ((folder / f"{base}.pdf").exists() or e.get("pdf")):
        pdf_fn(h, folder / f"{base}.pdf")
    return True


def needs_restyle(e: dict) -> bool:
    h = LIB / (e.get("folder") or "") / f"{e.get('base') or ''}.html"
    if not e.get("folder") or not h.exists():
        return False
    m = re.search(r"<style>(.*?)</style>", h.read_text("utf-8"), flags=re.S)
    return bool(m) and m.group(1) != PAGE_CSS


def save_post(s, pid: int, log=print, series_order: int | None = None, pdf_fn=None) -> dict:
    """글 하나를 받아 보관함에 TXT·HTML·PDF로 저장하고 색인 항목을 돌려준다."""
    post = get_post(s, pid)
    content = get_content(s, pid)
    raw = content.get("html") or ""

    ch = post.get("channel") or {}
    se = post.get("series") or {}
    author = ((post.get("author") or {}).get("profile") or {}).get("nickname") or (post.get("profile") or {}).get("nickname") or ""
    title = post.get("title") or "제목 없음"
    url = f"https://www.postype.com/@{ch.get('name')}/post/{pid}" if ch.get("name") else f"https://www.postype.com/post/{pid}"

    idx = load_index()
    prev = idx["posts"].get(str(pid))
    if prev and (LIB / prev["folder"]).exists():
        folder = LIB / prev["folder"]
    else:
        chdir = safe(ch.get("title") or ch.get("name") or "채널", 40)
        sedir = safe(se.get("title"), 40) if se.get("title") else "단편"
        num = f"{series_order:03d} " if series_order else ""
        folder = LIB / chdir / sedir / f"{num}{safe(title, 50)} [{pid}]"
    folder.mkdir(parents=True, exist_ok=True)
    # 수정 감지: 예전에도 전문이었고 지금도 전문인데 본문이 달라졌으면 옛 판을 따로 보관
    new_hash = content_hash(raw)
    versions = list((prev or {}).get("versions") or [])
    old_raw = folder / "_raw" / "content.html"
    if prev and not prev.get("cut") and old_raw.exists() and "post-login-wall" not in raw:
        old_txt = old_raw.read_text("utf-8")
        old_hash = prev.get("hash") or content_hash(old_txt)
        if old_hash != new_hash and only_added(old_txt, raw):
            log("  내용이 늘어났어요(구독자 전용 단락 등) — 옛 판은 따로 두지 않고 새로 받아요")
        elif old_hash != new_hash:
            versions.append({"at": _keep_old_version(folder, prev.get("base") or "", log), "hash": old_hash})
    (folder / "_raw").mkdir(exist_ok=True)
    (folder / "_raw" / "post.json").write_text(json.dumps(post, ensure_ascii=False, indent=1), "utf-8")
    (folder / "_raw" / "content.html").write_text(raw, "utf-8")

    soup = BeautifulSoup(raw, "html.parser")
    body = soup.find(id="post-content") or soup

    # 잘림 판정
    cut = ""
    if body.select_one(".post-login-wall"):
        cut = "login"
    elif body.select_one("[class*=paywall], [class*=purchase-wall], [class*=membership-wall]") or content.get("membershipPaywall"):
        cut = "paid"
    elif (post.get("price") or 0) > 0 and not post.get("purchased"):
        cut = "paid"
    for w in body.select("[class*=-wall], [class*=paywall]"):
        w.decompose()
    for c in list(soup.children):
        if not isinstance(c, Tag):
            c.extract()

    # 이미지 로컬로
    imgdir = folder / "images"
    imgs = body.find_all("img")
    got, n = {}, 0
    for img in imgs:
        src = img.get("src") or img.get("data-src") or ""
        if not src.startswith("http"):
            continue
        if src not in got:
            n += 1
            imgdir.mkdir(exist_ok=True)
            existing = list(imgdir.glob(f"{n:03d}.*"))
            if existing:
                got[src] = existing[0].name
            else:
                try:
                    r = s.get(src, timeout=60, headers={"Accept": "image/*"})
                    r.raise_for_status()
                    name = f"{n:03d}{_img_ext(src, r.headers.get('content-type', ''))}"
                    (imgdir / name).write_bytes(r.content)
                    got[src] = name
                except requests.RequestException as e:
                    log(f"  그림 {n} 못 받음: {e}")
                    got[src] = None
        if got.get(src):
            img["src"] = f"images/{got[src]}"
            for a in ("data-src", "srcset", "loading"):
                img.attrs.pop(a, None)
    for a in body.find_all("a", href=True):
        if a.get("class") and "photo" in a["class"]:
            im = a.find("img")
            if im and im.get("src", "").startswith("images/"):
                a["href"] = im["src"]

    text = html_to_text(body)
    tags = [t if isinstance(t, str) else (t.get("name") or "") for t in (post.get("tags") or [])]
    published = _ts(post.get("firstPublishedAt") or post.get("publishedAt"))
    cut_msg = {"login": "로그인하지 않아 여기까지만 받았어요. 로그인 후 「다시 받기」를 누르면 전문을 받아요.",
               "paid": "유료(또는 멤버십) 구간 앞까지만 받았어요. 구매한 계정으로 로그인 후 「다시 받기」를 누르면 전문을 받아요."}.get(cut, "")

    # TXT
    head = [title]
    if post.get("subTitle"):
        head.append(post["subTitle"])
    head += ["", f"작가: {author}", f"채널: {ch.get('title', '')}"]
    if se.get("title"):
        head.append(f"시리즈: {se['title']}")
    if published:
        head.append(f"발행: {published}")
    if tags:
        head.append("태그: " + " ".join("#" + t for t in tags if t))
    head += [f"링크: {url}", "", "─" * 30, ""]
    txt = "\n".join(head) + text + ("\n\n" + "─" * 30 + "\n※ " + cut_msg if cut else "") + "\n"
    base = safe(title, 60)
    (folder / f"{base}.txt").write_text(txt, "utf-8")

    # HTML
    e = htmlmod.escape
    meta_bits = [f"작가 {e(author)}"] + ([f"발행 {published}"] if published else []) + [f'<a href="{e(url)}">원문</a>']
    page = f"""<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(title)}</title><style>{PAGE_CSS}</style></head>
<body><header>
<div class="kicker">{e(ch.get('title', ''))}{' · ' + e(se['title']) if se.get('title') else ''}</div>
<h1 class="title">{e(title)}</h1>
{f'<p class="sub">{e(post["subTitle"])}</p>' if post.get('subTitle') else ''}
<div class="meta">{' · '.join(meta_bits)}{('<br>' + ' '.join('#' + e(t) for t in tags if t)) if tags else ''}</div>
</header>
{str(body)}
{f'<div class="cut">※ {e(cut_msg)}</div>' if cut else ''}
<footer>보관한 때 {datetime.now().strftime('%Y-%m-%d %H:%M')} · {e(url)}</footer>
</body></html>"""
    (folder / f"{base}.html").write_text(page, "utf-8")

    # PDF
    pdf_ok = False
    if pdf_fn:
        try:
            pdf_fn(folder / f"{base}.html", folder / f"{base}.pdf")
            pdf_ok = True
        except Exception as ex:  # noqa: BLE001
            log(f"  PDF 실패: {ex}")

    # 예전 이름 파일(제목이 바뀐 경우) 정리는 하지 않는다 — 지우지 않음
    entry = {
        "id": pid, "title": title, "subTitle": post.get("subTitle") or "", "author": author,
        "channel": ch.get("title") or ch.get("name") or "", "channelName": ch.get("name") or "",
        "seriesId": se.get("id") or se.get("seriesId"), "series": se.get("title") or "",
        "order": series_order or (prev or {}).get("order"),
        "publishedAt": post.get("firstPublishedAt") or post.get("publishedAt"),
        "url": url, "folder": folder.relative_to(LIB).as_posix(), "base": base,
        "cut": cut, "chars": len(text.replace("\n", "").replace(" ", "")), "images": sum(1 for v in got.values() if v),
        "pdf": pdf_ok or (folder / f"{base}.pdf").exists(),
        "adult": bool(post.get("adult")), "price": post.get("price") or 0,
        "savedAt": int(time.time()),
        "ptTags": [x for x in tags if x],
        "summary": (post.get("summary") or "")[:200],
        "hash": new_hash, "versions": versions, "verifiedAt": int(time.time()),
    }
    idx = load_index()
    # 사용자가 직접 정한 분류·태그는 다시 받아도 지키기
    old = idx["posts"].get(str(pid)) or {}
    for k in KEEP_FIELDS:
        if k in old:
            entry[k] = old[k]
    idx["posts"][str(pid)] = entry
    save_index(idx)
    return entry
