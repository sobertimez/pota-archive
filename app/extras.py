"""설정 · 본문 검색 · EPUB 내보내기.

- 설정: data/settings.json  {"autoHours": 6}  (0이면 자동 확인 끔)
- 본문 검색: 보관한 TXT 전체에서 찾기 (머리 부분은 빼고 본문만)
- EPUB: 시리즈 하나를 전자책 한 권으로 (EPUB 3, 그림 포함). 보관함\\<채널>\\<시리즈>\\<시리즈>.epub
"""
from __future__ import annotations

import html as htmlmod
import json
import mimetypes
import re
import threading
import time
import uuid
import zipfile
from pathlib import Path

from bs4 import BeautifulSoup

import postype as pt

SETTINGS = pt.DATA / "settings.json"
DEFAULTS = {"autoHours": 6}
_lock = threading.Lock()


# ───────────────────────── 설정 ─────────────────────────
def load_settings() -> dict:
    d = dict(DEFAULTS)
    if SETTINGS.exists():
        try:
            d.update(json.loads(SETTINGS.read_text("utf-8")))
        except ValueError:
            pass
    return d


def save_settings(new: dict) -> dict:
    d = load_settings()
    if "autoHours" in new:
        try:
            d["autoHours"] = max(0, min(168, float(new["autoHours"])))
        except (TypeError, ValueError):
            pass
    with _lock:
        pt.DATA.mkdir(parents=True, exist_ok=True)
        SETTINGS.write_text(json.dumps(d, ensure_ascii=False, indent=1), "utf-8")
    return d


# ───────────────────────── 메모 · 밑줄 · 감상평 ─────────────────────────
# data/notes.json  {"p<글번호>": {"memo", "hl": [{id,text,pre,suf,note,t}], "review", "t"},
#                   "s<시리즈번호>": {"review", "t"}}  — 단편은 글 항목(p)에 review
NOTES = pt.DATA / "notes.json"
NOTE_FIELDS = ("memo", "hl", "review")


def load_notes() -> dict:
    if NOTES.exists():
        try:
            return json.loads(NOTES.read_text("utf-8"))
        except ValueError:
            # 깨진 파일은 덮어쓰지 않게 옆에 남겨 둔다
            NOTES.replace(NOTES.with_name(f"notes.broken-{int(time.time())}.json"))
    return {}


def save_note(key: str, patch: dict) -> dict:
    """key 하나의 메모·밑줄·감상평을 고친다. 모두 비면 항목을 지운다."""
    if not re.fullmatch(r"[ps]\d+", key or ""):
        raise ValueError("잘못된 항목")
    with _lock:
        d = load_notes()
        e = d.get(key, {})
        for f in NOTE_FIELDS:
            if f in patch:
                v = patch[f]
                if f == "hl":
                    v = [h for h in (v or []) if isinstance(h, dict) and str(h.get("text", "")).strip()][:2000]
                else:
                    v = str(v or "")[:200000]
                if v:
                    e[f] = v
                else:
                    e.pop(f, None)
        if any(e.get(f) for f in NOTE_FIELDS):
            e["t"] = int(time.time())
            d[key] = e
        else:
            d.pop(key, None)
        _write_json(NOTES, d)
    return d.get(key, {})


# ───────────────────────── 읽은 위치 (2026-12-07) ─────────────────────────
# 예전엔 브라우저 localStorage에만 있어 브라우저를 바꾸면 사라졌다 → data/reading.json {"글번호": {"r": 0~1, "t": ms}}
READING = pt.DATA / "reading.json"


def load_reading() -> dict:
    if READING.exists():
        try:
            return json.loads(READING.read_text("utf-8"))
        except ValueError:
            READING.replace(READING.with_name(f"reading.broken-{int(time.time())}.json"))
    return {}


def save_reading(items: dict) -> dict:
    """{글번호: {r, t}}를 더한다. 같은 글은 t(시각)가 더 나중인 쪽이 이긴다."""
    with _lock:
        d = load_reading()
        for k, v in (items or {}).items():
            if not re.fullmatch(r"\d+", str(k)) or not isinstance(v, dict):
                continue
            try:
                r, t = max(0.0, min(1.0, float(v.get("r", 0)))), int(v.get("t", 0))
            except (TypeError, ValueError):
                continue
            if t >= int((d.get(str(k)) or {}).get("t", 0)):
                d[str(k)] = {"r": round(r, 4), "t": t}
        _write_json(READING, d)
    return d


def _write_json(path: Path, d: dict):
    pt.DATA.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), "utf-8")
    tmp.replace(path)


# ───────────────────────── 백업 (메모·밑줄·후기·읽은 위치) ─────────────────────────
def backup() -> dict:
    idx = pt.load_index()
    return {"app": "pota-archive", "kind": "notes-backup", "savedAt": int(time.time()),
            "notes": load_notes(), "reading": load_reading(),
            "titles": {k: e.get("title", "") for k, e in idx["posts"].items()}}


def import_backup(b: dict) -> dict:
    """백업 파일을 지금 것과 합친다(지우지 않음). 밑줄은 id로 합치고, 메모·후기는 지금 비어 있을 때만 채운다."""
    if not isinstance(b, dict) or b.get("app") != "pota-archive":
        raise ValueError("포타 보관함 백업 파일이 아니에요")
    added = {"notes": 0, "hl": 0, "reading": 0}
    with _lock:
        d = load_notes()
        for k, e in (b.get("notes") or {}).items():
            if not re.fullmatch(r"[ps]\d+", k) or not isinstance(e, dict):
                continue
            cur = d.get(k, {})
            ch = False
            for f in ("memo", "review"):
                if e.get(f) and not cur.get(f):
                    cur[f] = str(e[f])[:200000]
                    ch = True
            have = {h.get("id") for h in cur.get("hl", [])}
            new = [h for h in (e.get("hl") or []) if isinstance(h, dict) and h.get("text") and h.get("id") not in have]
            if new:
                cur["hl"] = cur.get("hl", []) + new
                added["hl"] += len(new)
                ch = True
            if ch:
                cur["t"] = max(int(cur.get("t", 0)), int(e.get("t", 0) or 0))
                d[k] = cur
                added["notes"] += 1
        _write_json(NOTES, d)
    before = load_reading()
    after = save_reading(b.get("reading") or {})
    added["reading"] = sum(1 for k in after if after[k] != before.get(k))
    return added


# ───────────────────────── 밑줄을 HTML에 칠하기 (EPUB · PDF) ─────────────────────────
HL_CSS = "mark.pt-hl{background:#fff2a8 !important;color:inherit;-webkit-print-color-adjust:exact;print-color-adjust:exact}"


def _find_hl(text: str, h: dict):
    t = h.get("text") or ""
    if not t:
        return None
    if "pre" in h:
        i = text.find((h.get("pre") or "") + t + (h.get("suf") or ""))
        if i >= 0:
            a = i + len(h.get("pre") or "")
            return a, a + len(t)
    i = text.find(t)
    if i >= 0:
        return i, i + len(t)
    idx = [k for k, c in enumerate(text) if not c.isspace()]  # 띄어쓰기·줄바꿈 차이 무시
    flat, q = "".join(text[k] for k in idx), re.sub(r"\s+", "", t)
    j = flat.find(q) if q else -1
    return (idx[j], idx[j + len(q) - 1] + 1) if j >= 0 else None


def apply_highlights(root, hls) -> int:
    """root(BeautifulSoup 요소) 안의 글자에서 밑줄 문장을 찾아 <mark class="pt-hl">로 감싼다. 칠한 개수."""
    from bs4 import NavigableString, Comment, Declaration, Doctype, CData, ProcessingInstruction
    skip = (Comment, Declaration, Doctype, CData, ProcessingInstruction)
    soup = root
    while soup.parent is not None:
        soup = soup.parent
    n = 0
    for h in hls or []:
        nodes, pos = [], 0
        for st in root.find_all(string=True):
            if isinstance(st, skip):
                continue
            nodes.append((st, pos))
            pos += len(st)
        rng = _find_hl("".join(str(x) for x, _ in nodes), h)
        if not rng:
            continue
        a, b = rng
        for st, p0 in nodes:
            s0, s1 = max(a, p0), min(b, p0 + len(st))
            if s0 >= s1 or not str(st)[s0 - p0:s1 - p0].strip() or st.parent is None or st.parent.name in ("style", "script", "title"):
                continue
            txt = str(st)
            m = soup.new_tag("mark", attrs={"class": "pt-hl"})
            m.string = txt[s0 - p0:s1 - p0]
            parts = [x for x in (txt[:s0 - p0], m, txt[s1 - p0:]) if not isinstance(x, str) or x]
            st.replace_with(*[NavigableString(x) if isinstance(x, str) else x for x in parts])
        n += 1
    return n


def hl_html(html_path: Path, hls) -> tuple[str, int]:
    """보관 HTML에 밑줄을 칠한 문서(인쇄용)."""
    soup = BeautifulSoup(html_path.read_text("utf-8"), "html.parser")
    n = apply_highlights(soup.body or soup, hls)
    st = soup.new_tag("style")
    st.string = HL_CSS
    (soup.head or soup).append(st)
    return str(soup), n


# ───────────────────────── 본문 검색 ─────────────────────────
_cache: dict[str, tuple[float, str]] = {}  # 경로 → (수정 시각, 본문)


def _body_of(path: Path) -> str:
    try:
        m = path.stat().st_mtime
    except OSError:
        return ""
    key = str(path)
    if key in _cache and _cache[key][0] == m:
        return _cache[key][1]
    t = path.read_text("utf-8", errors="replace")
    i = t.find("─" * 30)  # 머리(제목·작가·태그·링크) 뒤부터가 본문
    body = t[i + 30:] if i >= 0 else t
    _cache[key] = (m, body)
    return body


def search(q: str, limit: int = 300) -> list[dict]:
    q = (q or "").strip()
    if len(q) < 2:
        return []
    words = [w for w in q.split() if w]
    out = []
    for e in pt.load_index()["posts"].values():
        if not e.get("folder") or not e.get("base"):
            continue
        body = _body_of(pt.LIB / e["folder"] / f"{e['base']}.txt")
        low = body.lower()
        if not all(w.lower() in low for w in words):
            continue
        i = low.find(words[0].lower())
        a, b = max(0, i - 40), min(len(body), i + len(words[0]) + 60)
        snip = re.sub(r"\s+", " ", body[a:b]).strip()
        out.append({"id": e["id"], "snippet": ("…" if a else "") + snip + ("…" if b < len(body) else ""),
                    "count": low.count(words[0].lower())})
        if len(out) >= limit:
            break
    return out


# ───────────────────────── EPUB ─────────────────────────
EPUB_CSS = """mark{background:#fff2a8;color:inherit}
body{font-family:sans-serif;line-height:1.85;margin:0 4%;word-break:keep-all}
h1{font-size:1.5em;margin:1.2em 0 .3em;line-height:1.35}
.sub{color:#666;margin:0 0 1.6em}
p{margin:0 0 .2em;text-indent:0}
img{max-width:100%;height:auto;display:block;margin:1em auto}
hr{border:none;text-align:center;margin:1.6em 0}
hr:after{content:"* * *";color:#999}
.cut{margin-top:2em;padding:.8em;border:1px dashed #b98;color:#864;font-size:.9em}
blockquote{margin:.8em 0;padding:0 0 0 1em;border-left:3px solid #ddd}
blockquote.blockquote-type5,blockquote.blockquote-type6{display:table;max-width:80%;margin:.35em 0;padding:.5em .9em;border:0;border-radius:1.1em;font-family:sans-serif;font-size:.94em;line-height:1.6}
blockquote.blockquote-type5{margin-right:auto;background:#eff1f4;color:#222}
blockquote.blockquote-type6{margin-left:auto;background:#3478ff;color:#fff}
blockquote.blockquote-type1{border:0;text-align:center;font-size:1.2em;margin:1.2em 10%}
blockquote.blockquote-type3{border:1px solid #ccc;border-radius:4px;padding:.8em 1.2em}
blockquote.blockquote-type4{border:0}
.title-page{text-align:center;margin-top:30%}
.title-page h1{font-size:1.8em}
"""


def _xhtml(title: str, inner: str) -> str:
    return ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="ko" xml:lang="ko">'
            f'<head><meta charset="utf-8"/><title>{htmlmod.escape(title)}</title>'
            '<link rel="stylesheet" type="text/css" href="style.css"/></head>'
            f'<body>{inner}</body></html>')


def _to_xhtml_fragment(html_str: str) -> str:
    """BeautifulSoup 조각을 XML로 맞는 꼴로 (lxml로 다시 써서 <br/> 등 닫기)."""
    from lxml import etree, html as lhtml
    frags = lhtml.fragments_fromstring(html_str) if html_str.strip() else []
    out = []
    for f in frags:
        if isinstance(f, str):
            out.append(htmlmod.escape(f))
        else:
            for el in f.iter():
                if not isinstance(el.tag, str):
                    continue
                for k in list(el.attrib):  # EPUB 검사기가 싫어하는 속성은 빼기
                    if k.startswith(("data-", "on")) or k in ("contenteditable", "style", "class", "id", "loading", "srcset"):
                        if k == "class" and (el.attrib.get(k) == "cut" or el.tag == "blockquote" and "blockquote-type" in el.attrib.get(k, "")):
                            if el.tag == "blockquote":  # 말풍선 등 인용 꼴은 그 클래스 하나만 남김
                                el.attrib[k] = next(c for c in el.attrib[k].split() if c.startswith("blockquote-type"))
                            continue
                        del el.attrib[k]
            out.append(etree.tostring(f, method="xml", encoding="unicode"))
    return "".join(out)


def build_epub(series_id: int, hl: bool = False) -> Path:
    idx = pt.load_index()
    ser = idx["series"].get(str(series_id)) or {}
    posts = [e for e in idx["posts"].values() if str(e.get("seriesId")) == str(series_id) and e.get("folder")]
    if not posts:
        raise ValueError("이 시리즈에 받아 둔 글이 없어요")
    posts.sort(key=lambda e: (e.get("order") or 9999, e.get("publishedAt") or 0))
    title = ser.get("title") or posts[0].get("series") or "시리즈"
    author = posts[0].get("author") or ""
    channel = posts[0].get("channel") or ""
    sdir = (pt.LIB / posts[0]["folder"]).parent
    out = sdir / f"{pt.safe(title, 60)}{' (밑줄)' if hl else ''}.epub"
    notes = load_notes() if hl else {}
    bid = f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, f'postype-series-{series_id}')}"

    chapters, images, manifest_imgs = [], [], []
    for n, e in enumerate(posts, 1):
        folder = pt.LIB / e["folder"]
        hp = folder / f"{e['base']}.html"
        if not hp.exists():
            continue
        soup = BeautifulSoup(hp.read_text("utf-8"), "html.parser")
        if hl:
            apply_highlights(soup.body or soup, (notes.get(f"p{e['id']}") or {}).get("hl") or [])
        body = soup.find(id="post-content") or soup.body or soup
        for img in body.find_all("img"):
            src = img.get("src") or ""
            if src.startswith("images/") and (folder / src).exists():
                new = f"img/{n:03d}_{Path(src).name}"
                images.append((folder / src, new))
                img["src"] = new
                img["alt"] = img.get("alt") or ""
            else:
                img.decompose()
        cut = soup.select_one(".cut")
        inner = (f"<h1>{htmlmod.escape(e['title'])}</h1>"
                 + (f'<p class="sub">{htmlmod.escape(e["subTitle"])}</p>' if e.get("subTitle") else "")
                 + _to_xhtml_fragment(body.decode_contents() if hasattr(body, "decode_contents") else str(body))
                 + (f'<div class="cut">{htmlmod.escape(cut.get_text(" ", strip=True))}</div>' if cut else ""))
        chapters.append((f"c{n:03d}.xhtml", e["title"], _xhtml(e["title"], inner)))

    tmp = out.with_suffix(".epub.part")
    with zipfile.ZipFile(tmp, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        zc = dict(compress_type=zipfile.ZIP_DEFLATED)
        z.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>', **zc)
        z.writestr("OEBPS/style.css", EPUB_CSS, **zc)
        e_ = htmlmod.escape
        z.writestr("OEBPS/title.xhtml", _xhtml(title, f'<div class="title-page"><h1>{e_(title)}</h1><p>{e_(author)}</p><p class="sub">{e_(channel)} · 포스타입</p></div>'), **zc)
        for fn, _, x in chapters:
            z.writestr(f"OEBPS/{fn}", x, **zc)
        seen = set()
        for src, new in images:
            if new in seen:
                continue
            seen.add(new)
            z.write(src, f"OEBPS/{new}", **zc)
            mt = mimetypes.guess_type(new)[0] or "image/jpeg"
            manifest_imgs.append(f'<item id="i{len(manifest_imgs)}" href="{new}" media-type="{mt}"/>')
        nav = "".join(f'<li><a href="{fn}">{e_(t)}</a></li>' for fn, t, _ in chapters)
        z.writestr("OEBPS/nav.xhtml", _xhtml("차례", f'<nav epub:type="toc" id="toc"><h1>차례</h1><ol>{nav}</ol></nav>'), **zc)
        items = "".join(f'<item id="c{i}" href="{fn}" media-type="application/xhtml+xml"/>' for i, (fn, _, _) in enumerate(chapters))
        spine = "".join(f'<itemref idref="c{i}"/>' for i in range(len(chapters)))
        opf = f'''<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bid" xml:lang="ko">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="bid">{bid}</dc:identifier><dc:title>{e_(title)}</dc:title>
<dc:creator>{e_(author)}</dc:creator><dc:language>ko</dc:language><dc:publisher>{e_(channel)} (포스타입)</dc:publisher>
<meta property="dcterms:modified">{time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}</meta></metadata>
<manifest><item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
<item id="css" href="style.css" media-type="text/css"/><item id="title" href="title.xhtml" media-type="application/xhtml+xml"/>
{items}{"".join(manifest_imgs)}</manifest>
<spine><itemref idref="title"/>{spine}</spine></package>'''
        z.writestr("OEBPS/content.opf", opf, **zc)
    tmp.replace(out)
    return out
