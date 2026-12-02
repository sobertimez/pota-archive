"""카테고리(그룹·CP) · 해시태그 자동 분류.

규칙: data/rules.json
  {"categories": [{"name": "카테고리 이름", "keywords": ["CP명", "태그", ...],
                   "members": [{"name": "활동명(태그로 붙일 이름)", "aliases": ["본명", "영문명", ...]}]}, ...]}
멤버: 포스타입 태그·제목·부제·시리즈명에서 활동명이나 다른 이름(본명 등)을 찾으면 #활동명 해시태그를 붙이고,
      분류할 때도 그 카테고리 쪽 점수로 센다. 3글자 이상 이름은 들어 있으면, 2글자 이하는 낱말로(뒤에 조사까지) 있을 때만
      ('지우개'·'이안에' 같은 엉뚱한 말에 붙지 않게).

글 하나의 분류(매번 계산하므로 규칙을 고치면 지난 글에도 바로 적용된다):
  · 사용자가 직접 정한 카테고리(categoryManual)가 있으면 그것
  · 없으면 규칙의 알아볼 말을 글에서 찾아 가장 많이 맞은 카테고리 (같으면 규칙 순서가 앞선 것)
    - 포스타입 태그와는 '같은 말'로 비교
    - 제목 · 부제 · 시리즈 제목에서는 '들어 있는지'로 비교 (2글자 이상만)
  · 못 찾으면 "" (화면에서 「미분류」)
해시태그 = 포스타입 태그 + 제목·부제·시리즈에서 찾은 알아볼 말 + 직접 단 태그 − 직접 뺀 태그
직접 분류하면(learn) 그 글의 포스타입 태그를 그 카테고리의 알아볼 말로 배운다(흔한 말은 빼고).
"""
from __future__ import annotations

import json
import re
import threading

from postype import DATA

RULES = DATA / "rules.json"
_lock = threading.Lock()

# 배우지 않을 흔한 태그 (어느 카테고리에나 붙을 수 있는 말)
STOP = {
    "소설", "단편", "장편", "중편", "연재", "완결", "글", "만화", "일러스트", "그림", "낙서", "팬픽", "팬픽션", "드림",
    "rps", "알페스", "패러디", "au", "현대au", "학원au", "오메가버스", "수인", "조각글", "썰", "번외", "외전",
    "커미션", "공지", "후기", "백업", "성인", "19", "15", "bl", "gl", "nl", "hl", "개그", "일상", "로맨스", "판타지",
}


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", (s or "")).lstrip("#").lower()


def load_rules() -> dict:
    if RULES.exists():
        try:
            d = json.loads(RULES.read_text("utf-8"))
            if isinstance(d.get("categories"), list):
                return d
        except ValueError:
            pass
    return {"categories": []}


def save_rules(rules: dict):
    cats, seen = [], set()
    for c in rules.get("categories", []):
        name = str(c.get("name", "")).strip()
        if not name or name in seen:
            continue
        seen.add(name)
        kws, ks = [], set()
        for k in c.get("keywords", []):
            k = str(k).strip().lstrip("#")
            if k and _norm(k) not in ks:
                ks.add(_norm(k))
                kws.append(k)
        mems, ms = [], set()
        for m in c.get("members", []) or []:
            mn = str(m.get("name", "")).strip().lstrip("#")
            if not mn or _norm(mn) in ms:
                continue
            ms.add(_norm(mn))
            al = []
            for a in m.get("aliases", []) or []:
                a = str(a).strip().lstrip("#")
                if a and _norm(a) != _norm(mn) and a not in al:
                    al.append(a)
            mems.append({"name": mn, "aliases": al})
        cats.append({"name": name, "keywords": kws, "members": mems})
    with _lock:
        DATA.mkdir(parents=True, exist_ok=True)
        tmp = RULES.with_suffix(".tmp")
        tmp.write_text(json.dumps({"categories": cats}, ensure_ascii=False, indent=1), "utf-8")
        tmp.replace(RULES)
    return {"categories": cats}


def _matches(e: dict, keywords: list[str]) -> tuple[int, list[str]]:
    """(맞은 수, 제목 등에서 찾아 태그로 붙일 말)"""
    tags = {_norm(t) for t in e.get("ptTags") or []} | {_norm(t) for t in e.get("tags") or []}
    text = _norm(" ".join([e.get("title") or "", e.get("subTitle") or "", e.get("series") or ""]))
    n, found = 0, []
    for k in keywords:
        nk = _norm(k)
        if not nk:
            continue
        if nk in tags:
            n += 1
        elif len(nk) >= 2 and nk in text:
            n += 1
            found.append(k)
    return n, found


_JOSA = ("", "이", "가", "은", "는", "을", "를", "의", "와", "과", "랑", "이랑", "도", "만", "에게", "한테", "께", "야", "아", "이는", "이가", "이의")
_WORD = re.compile(r"[0-9A-Za-z가-힣]+")


def _split(tag: str, names: dict) -> list[str] | None:
    """태그가 멤버 이름들로만 이어져 있으면 그 멤버들(활동명)을, 아니면 None."""
    if not tag:
        return []
    for k in sorted(names, key=len, reverse=True):
        if tag.startswith(k):
            rest = _split(tag[len(k):], names)
            if rest is not None:
                return [names[k]] + rest
    return None


def _member_hits(e: dict, members: list[dict]) -> list[str]:
    """글에 나온 멤버의 활동명 목록."""
    tags = {_norm(t) for t in e.get("ptTags") or []} | {_norm(t) for t in e.get("tags") or []}
    raw = " ".join([e.get("title") or "", e.get("subTitle") or "", e.get("series") or ""])
    text = _norm(raw)
    words = {w.lower() for w in _WORD.findall(raw)}
    # CP 태그를 멤버 이름(검색 방지명 등)으로 쪼개 보기: #가나 → 가 + 나 → 두 멤버의 활동명
    names = {}
    for m in members or []:
        for n in [m.get("name", "")] + list(m.get("aliases") or []):
            if _norm(n):
                names[_norm(n)] = m["name"]
    paired = set()
    for tg in tags:
        got = _split(tg, names)
        if got and len(set(got)) >= 2:
            paired |= set(got)
    out = []
    for m in members or []:
        if m["name"] in paired:
            out.append(m["name"])
            continue
        for n in [m.get("name", "")] + list(m.get("aliases") or []):
            nn = _norm(n)
            if not nn:
                continue
            if nn in tags or (len(nn) >= 3 and nn in text) or (len(nn) <= 2 and any(nn + j in words for j in _JOSA)):
                out.append(m["name"])
                break
    return out


def apply(e: dict, rules: dict) -> dict:
    """색인 항목에 category(표시용)·categoryAuto·allTags를 채워 돌려준다(원본은 안 바꿈)."""
    e = dict(e)
    best, best_n, found_all = "", 0, []
    for c in rules.get("categories", []):
        n, found = _matches(e, c.get("keywords", []))
        mem = _member_hits(e, c.get("members", []))
        n += len(mem)
        found_all += mem + found
        if n > best_n:
            best, best_n = c["name"], n
    if e.get("categoryManual") and e.get("category"):
        e["categoryAuto"] = False
    else:
        e["category"] = best
        e["categoryAuto"] = bool(best)
    removed = {_norm(t) for t in e.get("tagsRemoved") or []}
    out, seen = [], set()
    for t in list(e.get("ptTags") or []) + found_all + list(e.get("tags") or []):
        nt = _norm(t)
        if nt and nt not in seen and nt not in removed:
            seen.add(nt)
            out.append(t.lstrip("#"))
    e["allTags"] = out
    return e


def learn(rules: dict, category: str, entries: list[dict]) -> list[str]:
    """직접 분류한 글들의 포스타입 태그를 그 카테고리의 알아볼 말로 더한다. 더한 말을 돌려준다."""
    cats = rules.setdefault("categories", [])
    cat = next((c for c in cats if c["name"] == category), None)
    if cat is None:
        cat = {"name": category, "keywords": []}
        cats.append(cat)
    have = {_norm(k) for c in cats for k in c.get("keywords", [])}
    have |= {_norm(n) for c in cats for m in c.get("members", []) for n in [m["name"], *m.get("aliases", [])]}  # 다른 카테고리에 이미 있는 말은 빼기
    added = []
    for e in entries:
        for t in e.get("ptTags") or []:
            nt = _norm(t)
            if not nt or nt in have or nt in STOP or nt.isdigit():
                continue
            have.add(nt)
            cat["keywords"].append(t.lstrip("#"))
            added.append(t.lstrip("#"))
    return added
