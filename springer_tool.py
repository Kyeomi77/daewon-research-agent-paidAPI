"""
title: SpringerLink Search
author: local-user
description: Springer Nature API로 SpringerLink 논문 검색, 초록 조회, 구독 논문 본문(섹션·표) 추출, CSV 저장
version: 2.0.0
requirements: requests, beautifulsoup4
"""

# ---------------------------------------------------------------------------
# Open WebUI > Workspace > Tools > (+) 에 이 파일 전체를 붙여넣고 저장하세요.
# 저장 후 톱니바퀴(Valves)에서 SPRINGER_API_KEY 를 입력해야 동작합니다.
# API 키 발급: https://dev.springernature.com (무료 Basic 플랜은 일일 호출 한도 있음)
#
# 본문 추출 경로 (위에서부터 차례로 시도):
#   1) TDM Full Text API  : 기관이 Springer Nature와 TDM 계약 시 받는 엔드포인트·키 (Valves에 입력)
#   2) Open Access JATS   : 오픈액세스 논문 (무료 키로 가능)
#   3) 플랫폼 다운로드     : 구독 기관 IP(VPN)에서 link.springer.com / nature.com 논문 페이지와 표 페이지를 받음
#      - Springer Nature TDM 정책상 구독 콘텐츠의 비상업적 연구용 TDM 허용, 요청은 초당 1회 이하
#      - 받은 본문은 내부 PC에만 보관하고 프로젝트 종료 후 삭제하세요.
# 추출한 본문은 FULLTEXT_DIR 에 JSON으로 저장되며, "Full-Text Analyzer" 도구가 이를 검색합니다.
# ---------------------------------------------------------------------------

import asyncio
import csv
import glob
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Awaitable, Callable, Optional

import requests
from pydantic import BaseModel, Field

META_URL = "https://api.springernature.com/meta/v2/json"
OA_URL = "https://api.springernature.com/openaccess/json"
OA_JATS_URL = "https://api.springernature.com/openaccess/jats"
DEFAULT_FULLTEXT_DIR = os.path.join(os.path.expanduser("~"), "Documents", "fulltext_cache")

# ==================== [공통 블록] 본문 저장 형식 · 섹션 분류 · 렌더링 ====================
# sciencedirect_tool.py / springer_tool.py / fulltext_analyzer_tool.py 에 동일하게 들어 있습니다.
# 본문 1편 = JSON 1개 (FULLTEXT_DIR\{source}__{doi}.json)
#   {source, doi, title, journal, date, access(full|partial|abstract), via, abstract,
#    sections:[{title, type, level, paragraphs:[...]}],
#    tables:[{label, caption, header:[[...]], rows:[[...]], footnotes:[...]}]}

SECTION_RULES = [
    ("back", ("reference", "acknowledg", "author information", "author contribution", "credit author",
              "ethics", "rights and permissions", "about this article", "funding", "competing interest",
              "conflict of interest", "declaration", "additional information", "supplementary",
              "abbreviation", "appendix")),
    ("methods", ("method", "experimental", "experiment", "material", "preparation", "synthes", "fabricat",
                 "procedure", "formulation", "protocol", "sample", "characteri", "measurement",
                 "statistical analysis", "test", "실험", "재료", "방법", "제조")),
    ("results", ("result", "finding", "결과")),
    ("discussion", ("discussion", "고찰")),
    ("introduction", ("introduction", "background", "서론")),
    ("conclusion", ("conclusion", "summary", "outlook", "결론")),
]
TYPE_KO = {"methods": "실험방법", "results": "결과", "discussion": "고찰", "introduction": "서론",
           "conclusion": "결론", "back": "부록/참고", "other": "기타"}
ACCESS_KO = {"full": "본문 전체", "partial": "본문 일부", "abstract": "초록만(본문 권한 없음)"}
XML_SKIP = frozenset({"table", "table-wrap", "fig", "figure", "float-anchor", "ref-list", "bibliography"})


def _norm(s) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def _classify_section(title: str, parent: str = "other") -> str:
    t = (title or "").lower()
    for typ, words in SECTION_RULES:
        if any(w in t for w in words):
            return typ
    return parent if parent else "other"


def _strip_ns(root):
    """XML 네임스페이스 제거 (ce:para → para, ja:article → article)."""
    for el in root.iter():
        if isinstance(el.tag, str) and "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
        for k in list(el.attrib):
            if "}" in k:
                el.attrib[k.split("}", 1)[1]] = el.attrib.pop(k)
    return root


def _xml_text(el, skip=XML_SKIP) -> str:
    """요소의 텍스트 (본문 안에 끼어 있는 표·그림은 제외)."""
    if el is None:
        return ""
    out = []

    def walk(e, top=False):
        if e.tag not in skip:
            if e.text:
                out.append(e.text)
            for c in e:
                walk(c)
        if not top and e.tail:
            out.append(e.tail)

    walk(el, True)
    return _norm("".join(out))


def _child_text(el, path: str) -> str:
    if el is None:
        return ""
    f = el.find(path)
    return _xml_text(f) if f is not None else ""


def _decide_access(doc: dict) -> str:
    chars = sum(len(p) for s in doc.get("sections", []) if s.get("type") != "back" for p in s.get("paragraphs", []))
    return "full" if chars >= 3000 else ("partial" if chars > 0 else "abstract")


def _safe_name(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", s or "")[:150]


def _cache_path(folder: str, source: str, doi: str) -> str:
    return os.path.join(folder, f"{source}__{_safe_name(doi.lower())}.json")


def _save_doc(folder: str, doc: dict) -> str:
    os.makedirs(folder, exist_ok=True)
    path = _cache_path(folder, doc["source"], doc["doi"])
    with open(path, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=1)
    return path


def _load_doc(folder: str, source: str, doi: str) -> Optional[dict]:
    path = _cache_path(folder, source, doi)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return None


def _load_all(folder: str) -> list:
    docs = []
    for p in sorted(glob.glob(os.path.join(folder, "*.json"))):
        try:
            with open(p, encoding="utf-8") as f:
                docs.append(json.load(f))
        except Exception:
            pass
    return docs


def _kw_list(keyword: str) -> list:
    return [k.strip().lower() for k in re.split(r"[,;]", keyword or "") if k.strip()]


def _matches(text: str, kws: list, mode: str = "any") -> bool:
    t = (text or "").lower()
    hits = [k in t for k in kws]
    return all(hits) if mode == "all" else any(hits)


def _snippet(p: str, kws: list, width: int = 350) -> str:
    if len(p) <= width * 2:
        return p
    low = p.lower()
    idx = min([low.find(k) for k in kws if low.find(k) >= 0] or [0])
    s, e = max(0, idx - width), min(len(p), idx + width)
    return ("…" if s else "") + p[s:e] + ("…" if e < len(p) else "")


def _clip(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + f"\n\n…(출력 제한 {max_chars}자 초과로 생략. keyword/focus/doi로 범위를 좁혀 다시 조회하세요)"


def _md_table(t: dict, max_rows: int = 30, only_rows: Optional[list] = None) -> str:
    header = t.get("header") or []
    rows = only_rows if only_rows is not None else (t.get("rows") or [])
    width = max([len(r) for r in header + rows] or [0])
    lines = [f"**{t.get('label', '')}** {t.get('caption', '')}".strip()]
    if width == 0:
        lines.append("(표 내용이 텍스트로 제공되지 않음: 이미지 표일 수 있음)")
    else:
        def cell(x):
            return (x or "").replace("|", "\\|").replace("\n", " ")

        def pad(r):
            return [cell(c) for c in r] + [""] * (width - len(r))

        if header:
            hdr = [" / ".join(x for x in col if x) for col in zip(*[pad(h) for h in header])]
        else:
            hdr = [f"열{i + 1}" for i in range(width)]
        lines.append("| " + " | ".join(hdr) + " |")
        lines.append("|" + "---|" * width)
        for r in rows[:max_rows]:
            lines.append("| " + " | ".join(pad(r)) + " |")
        if len(rows) > max_rows:
            lines.append(f"…(총 {len(rows)}행 중 {max_rows}행 표시)")
    for fn in t.get("footnotes") or []:
        lines.append(f"> {fn}")
    return "\n".join(lines)


def _doc_header(doc: dict) -> str:
    n_m = sum(1 for s in doc.get("sections", []) if s.get("type") == "methods")
    return (
        f"### {doc.get('title', '')}\n"
        f"- 출처: {doc.get('source')} | {doc.get('journal', '')} ({doc.get('date', '')})\n"
        f"- DOI: {doc.get('doi')} | 접근: {ACCESS_KO.get(doc.get('access'), doc.get('access'))} | 경로: {doc.get('via', '')}\n"
        f"- 섹션 {len(doc.get('sections', []))}개(실험방법 {n_m}개), 표 {len(doc.get('tables', []))}개"
    )


def _table_hits(t: dict, kws: list, mode: str = "any") -> Optional[str]:
    """표 캡션·각주가 일치하면 표 전체, 아니면 일치하는 행만 (머리글 유지)."""
    meta = " ".join([t.get("label", ""), t.get("caption", "")] + (t.get("footnotes") or []))
    if _matches(meta, kws, mode) or _matches(" ".join(" ".join(h) for h in t.get("header") or []), kws, mode):
        return _md_table(t)
    rows = [r for r in t.get("rows") or [] if _matches(" ".join(r), kws, mode)]
    return _md_table(t, only_rows=rows) if rows else None


def _render_doc(doc: dict, focus: str = "overview", keyword: str = "", max_chars: int = 12000) -> str:
    """focus: overview(구성) | methods(실험방법 전문) | tables(표 전체) | all(전체). keyword 지정 시 해당 범위에서 검색."""
    focus = (focus or "overview").lower().strip()
    out = [_doc_header(doc)]
    if doc.get("note"):
        out.append(f"- 참고: {doc['note']}")
    if doc.get("access") == "abstract":
        out.append("\n**Abstract**\n" + (doc.get("abstract") or "(없음)"))
        out.append("\n본문을 받을 권한이 없습니다. 구독 기관 네트워크(IP/VPN)에서 실행하거나 기관 토큰·TDM 키를 설정하세요.")
        return _clip("\n".join(out), max_chars)

    secs = [s for s in doc.get("sections", []) if s.get("type") != "back"]
    tables = doc.get("tables", [])
    kws = _kw_list(keyword)

    if kws:
        if focus != "tables":
            for s in secs:
                if focus == "methods" and s["type"] != "methods":
                    continue
                for p in s.get("paragraphs", []):
                    if _matches(p, kws):
                        out.append(f"\n[{TYPE_KO.get(s['type'], s['type'])} · {s['title']}]\n{_snippet(p, kws)}")
        if focus != "methods":
            for t in tables:
                h = _table_hits(t, kws)
                if h:
                    out.append("\n" + h)
        if len(out) == 1:
            out.append(f"\n'{keyword}'와 일치하는 문단·표가 없습니다.")
        return _clip("\n".join(out), max_chars)

    if focus in ("overview", "all") and doc.get("abstract"):
        ab = doc["abstract"]
        out.append("\n**Abstract**\n" + (ab if focus == "all" else ab[:700] + ("…" if len(ab) > 700 else "")))
    if focus == "overview":
        out.append("\n**섹션 구성**")
        for s in secs:
            out.append(f"{'  ' * (s.get('level', 1) - 1)}- [{TYPE_KO.get(s['type'], s['type'])}] {s['title']} ({len(s.get('paragraphs', []))}문단)")
        if tables:
            out.append("\n**표 목록**")
            for t in tables:
                out.append(f"- {t.get('label', '')}: {t.get('caption', '')[:150]} ({len(t.get('rows') or [])}행)")
        return _clip("\n".join(out), max_chars)
    if focus in ("methods", "all"):
        ms = secs if focus == "all" else [s for s in secs if s["type"] == "methods"]
        if not ms:
            out.append("\n실험방법으로 분류된 섹션을 찾지 못했습니다. 섹션 목록:")
            out += [f"- {s['title']}" for s in secs]
        for s in ms:
            out.append(f"\n#### [{TYPE_KO.get(s['type'], s['type'])}] {s['title']}")
            out += s.get("paragraphs", [])
    if focus in ("tables", "all"):
        if not tables:
            out.append("\n표가 없습니다.")
        for t in tables:
            out.append("\n" + _md_table(t))
    return _clip("\n".join(out), max_chars)
# ==================== [공통 블록 끝] ====================


# ==================== JATS XML 파서 (TDM API / Open Access) ====================
def _jats_sections(parent, level: int, ptype: str, out: list):
    for sec in parent.findall("sec"):
        title = " ".join(x for x in (_child_text(sec, "label"), _child_text(sec, "title")) if x)
        st = (sec.get("sec-type") or "").lower()
        typ = "methods" if ("method" in st or "material" in st) else _classify_section(title, ptype)
        paras = [t for t in (_xml_text(c) for c in sec if c.tag in ("p", "list", "disp-quote")) if t]
        out.append({"title": title or "(제목 없음)", "type": typ, "level": level, "paragraphs": paras})
        _jats_sections(sec, level + 1, typ, out)


def _jats_table(tw) -> dict:
    header, rows = [], []
    tbl = tw.find(".//table")
    if tbl is not None:
        thead = tbl.find("thead")
        if thead is not None:
            header = [[_xml_text(c) for c in tr if c.tag in ("th", "td")] for tr in thead.iter("tr")]
        bodies = tbl.findall("tbody") or [tbl]
        for tb in bodies:
            for tr in tb.findall("tr"):
                cells = [c for c in tr if c.tag in ("th", "td")]
                if not header and not rows and cells and all(c.tag == "th" for c in cells):
                    header.append([_xml_text(c) for c in cells])
                else:
                    rows.append([_xml_text(c) for c in cells])
    foot_el = tw.find("table-wrap-foot")
    foot = [_xml_text(fn) for fn in foot_el.iter("fn")] if foot_el is not None else []
    if foot_el is not None and not foot:
        foot = [_xml_text(foot_el)]
    return {"label": _child_text(tw, "label"), "caption": _child_text(tw, "caption"),
            "header": header, "rows": rows, "footnotes": [f for f in foot if f]}


def _parse_jats(content: bytes, doi: str, via: str) -> Optional[dict]:
    root = _strip_ns(ET.fromstring(content))
    art = root if root.tag == "article" else next(root.iter("article"), None)
    if art is None:
        return None
    meta = art.find(".//article-meta")
    pd = meta.find("pub-date") if meta is not None else None
    date = "-".join(x for x in (_child_text(pd, "year"), _child_text(pd, "month"), _child_text(pd, "day")) if x)
    doc = {
        "source": "springer", "doi": _child_text(meta, "article-id[@pub-id-type='doi']") or doi,
        "title": _child_text(meta, ".//article-title"), "journal": _child_text(art, ".//journal-title"),
        "date": date, "abstract": _child_text(meta, "abstract"), "via": via,
        "sections": [], "tables": [], "retrieved_at": datetime.now().isoformat(timespec="seconds"),
    }
    body = art.find("body")
    if body is not None:
        direct = [t for t in (_xml_text(p) for p in body.findall("p")) if t]
        if direct:
            doc["sections"].append({"title": "Body", "type": "other", "level": 1, "paragraphs": direct})
        _jats_sections(body, 1, "other", doc["sections"])
    doc["tables"] = [_jats_table(tw) for tw in art.iter("table-wrap")]
    doc["access"] = _decide_access(doc)
    return doc


# ==================== 플랫폼 HTML 파서 (link.springer.com / nature.com) ====================
def _html_table(tbl, caption: str = "", label: str = "", footnotes: Optional[list] = None) -> dict:
    header, rows = [], []
    thead = tbl.find("thead")
    if thead:
        header = [[_norm(c.get_text(" ")) for c in tr.find_all(["th", "td"])] for tr in thead.find_all("tr")]
    body_rows = tbl.find("tbody").find_all("tr") if tbl.find("tbody") else [
        tr for tr in tbl.find_all("tr") if not tr.find_parent("thead")]
    for tr in body_rows:
        cells = tr.find_all(["th", "td"])
        if not header and not rows and cells and all(c.name == "th" for c in cells):
            header.append([_norm(c.get_text(" ")) for c in cells])
        else:
            rows.append([_norm(c.get_text(" ")) for c in cells])
    return {"label": label, "caption": caption, "header": header, "rows": rows, "footnotes": footnotes or []}


def _parse_springer_html(html: str, doi: str) -> tuple:
    """(doc, 표 번호 목록) 반환. 표 본문은 별도 페이지(/tables/n)에 있어 호출 측에서 받아 채움."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")

    def meta(name):
        m = soup.find("meta", attrs={"name": name})
        return m.get("content", "") if m else ""

    doc = {
        "source": "springer", "doi": meta("citation_doi") or doi, "title": meta("citation_title"),
        "journal": meta("citation_journal_title") or meta("citation_inbook_title"),
        "date": meta("citation_publication_date") or meta("citation_online_date"),
        "abstract": "", "sections": [], "tables": [], "retrieved_at": datetime.now().isoformat(timespec="seconds"),
    }
    for sec in soup.select("section[data-title]"):
        if sec.find_parent("section", attrs={"data-title": True}):
            continue
        title = _norm(sec.get("data-title", ""))
        content = sec.select_one(".c-article-section__content") or sec
        if title.lower() == "abstract":
            doc["abstract"] = _norm(content.get_text(" "))
            continue
        top = _classify_section(title)
        cur = {"title": title, "type": top, "level": 1, "paragraphs": []}
        doc["sections"].append(cur)
        for el in content.find_all(["h3", "h4", "p", "li"]):
            if el.find_parent(class_=re.compile(r"c-article-table|c-article-section__figure|c-article-equation")):
                continue
            if el.name in ("h3", "h4"):
                st = _norm(el.get_text(" "))
                cur = {"title": f"{title} > {st}", "type": _classify_section(st, top),
                       "level": 2 if el.name == "h3" else 3, "paragraphs": []}
                doc["sections"].append(cur)
            elif not (el.name == "li" and el.find("p")):
                t = _norm(el.get_text(" "))
                if t:
                    cur["paragraphs"].append(t)
    doc["sections"] = [s for s in doc["sections"] if s["paragraphs"] or s["level"] == 1]
    nums = sorted({int(m.group(1)) for a in soup.find_all("a", href=True)
                   for m in [re.search(r"/tables/(\d+)", a["href"])] if m})
    # 본문 페이지 안에 표가 직접 들어 있는 경우
    if not nums:
        for i, tbl in enumerate(soup.find_all("table"), 1):
            doc["tables"].append(_html_table(tbl, label=f"Table {i}"))
    return doc, nums


class Tools:
    class Valves(BaseModel):
        SPRINGER_API_KEY: str = Field(
            default="",
            description="Springer Nature Developer Portal(dev.springernature.com)에서 발급받은 API Key",
        )
        EXPORT_DIR: str = Field(
            default=os.path.join(os.path.expanduser("~"), "Documents", "springer_exports"),
            description="CSV 저장 폴더 (Open WebUI가 실행 중인 PC 기준)",
        )
        TIMEOUT: int = Field(default=20, description="API 요청 타임아웃(초)")
        SPRINGER_TDM_URL: str = Field(
            default="",
            description="(선택) TDM 계약 시 Springer Nature가 안내한 Full Text API 주소 (JATS 응답, q=doi:\"...\" 사용)",
        )
        SPRINGER_TDM_API_KEY: str = Field(default="", description="(선택) TDM API 키. 비우면 SPRINGER_API_KEY 사용")
        ALLOW_PLATFORM_DOWNLOAD: bool = Field(
            default=True,
            description="구독 기관 IP에서 link.springer.com 논문·표 페이지로 본문 받기 (초당 1회 제한)",
        )
        CONTACT_EMAIL: str = Field(default="", description="플랫폼 요청 User-Agent에 넣을 연락처 이메일 (TDM 식별용)")
        MAX_TABLE_PAGES: int = Field(default=15, description="논문 1편당 내려받을 표 페이지 최대 수")
        FULLTEXT_DIR: str = Field(
            default=DEFAULT_FULLTEXT_DIR,
            description="본문 JSON 저장 폴더 (ScienceDirect·Full-Text Analyzer 도구와 같은 폴더로 지정)",
        )
        SAVE_RAW: bool = Field(default=False, description="원본 XML/HTML도 함께 저장 (검증용)")
        MAX_CHARS: int = Field(default=12000, description="본문 조회 시 모델에 돌려줄 최대 글자 수")

    def __init__(self):
        self.valves = self.Valves()
        self._last_results: list[dict] = []
        self._last_query: str = ""
        self._last_platform_call = 0.0

    # ------------------------------------------------------------------ 내부 함수
    async def _status(self, emitter, msg: str, done: bool = False):
        if emitter:
            await emitter({"type": "status", "data": {"description": msg, "done": done}})

    @staticmethod
    def _explain(resp: requests.Response) -> str:
        hints = {
            401: "API 키가 잘못되었거나 이 API(Meta/OpenAccess) 사용 권한이 없습니다.",
            403: "이 API는 현재 플랜에서 허용되지 않습니다.",
            429: "호출 한도 초과(무료 플랜 일일 한도 등). 잠시 후 재시도하세요.",
        }
        try:
            detail = json.dumps(resp.json(), ensure_ascii=False)[:300]
        except Exception:
            detail = resp.text[:300]
        return f"HTTP {resp.status_code}: {hints.get(resp.status_code, '요청 실패')} | {detail}"

    @staticmethod
    def _text(v) -> str:
        """abstract 등 문자열/딕셔너리/리스트가 섞여 오는 필드를 평문으로 변환."""
        if v is None:
            return ""
        if isinstance(v, str):
            return v
        if isinstance(v, list):
            return " ".join(Tools._text(x) for x in v)
        if isinstance(v, dict):
            return " ".join(Tools._text(x) for k, x in v.items() if k not in ("h1",))
        return str(v)

    def _parse(self, rec: dict) -> dict:
        creators = rec.get("creators") or []
        authors = "; ".join(c.get("creator", "") for c in creators if isinstance(c, dict))
        doi = rec.get("doi", "")
        link = ""
        for u in rec.get("url") or []:
            if isinstance(u, dict) and u.get("value"):
                link = u["value"]
                if u.get("format") == "html":
                    break
        return {
            "title": rec.get("title", ""),
            "authors": authors,
            "journal": rec.get("publicationName", ""),
            "date": rec.get("publicationDate") or rec.get("onlineDate", ""),
            "doi": doi,
            "content_type": rec.get("contentType", ""),
            "open_access": str(rec.get("openaccess", "")),
            "link": f"https://doi.org/{doi}" if doi else link,
            "abstract": self._text(rec.get("abstract")).strip(),
        }

    def _call(self, url: str, q: str, count: int, start: int) -> list[dict]:
        params = {"q": q, "p": count, "s": start + 1, "api_key": self.valves.SPRINGER_API_KEY.strip()}
        resp = requests.get(url, params=params, timeout=self.valves.TIMEOUT)
        if resp.status_code != 200:
            raise RuntimeError(self._explain(resp))
        return [self._parse(r) for r in resp.json().get("records", [])]

    # ------------------------------------------------------------------ LLM이 호출하는 도구
    async def search_springer(
        self,
        query: str,
        count: int = 5,
        start: int = 0,
        year: str = "",
        open_access_only: bool = False,
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        SpringerLink(Springer Nature)에서 키워드로 학술 논문/챕터를 검색합니다. 사용자가 Springer 논문을 찾아달라고 하면 이 도구를 사용하세요.
        :param query: 영어 검색어. 한국어 요청은 영어 학술 키워드로 번역. 예: "perovskite solar cell stability"
        :param count: 가져올 건수 (1~25, 기본 5)
        :param start: 결과 시작 위치(페이지 넘김용, 기본 0)
        :param year: 출판 연도 하나. 예: "2025". 비우면 전체 기간
        :param open_access_only: True면 오픈액세스 논문만 검색
        :return: 번호, 제목, 저자, 저널, 출판일, DOI 링크 목록
        """
        if not self.valves.SPRINGER_API_KEY.strip():
            return "오류: 도구 설정(Valves)에 SPRINGER_API_KEY가 입력되지 않았습니다."
        count = max(1, min(int(count), 25))
        start = max(0, int(start))

        q = query.strip()
        if year:
            q += f" year:{year.strip()}"
        if open_access_only:
            q += " openaccess:true"

        await self._status(__event_emitter__, f"SpringerLink 검색 중: {q}")
        try:
            url = OA_URL if open_access_only else META_URL
            try:
                results = self._call(url, q, count, start)
            except RuntimeError as first:
                if url == OA_URL:
                    raise
                # Meta API 권한이 없는 키일 수 있으므로 Open Access API로 대체
                await self._status(__event_emitter__, "Meta API 실패, Open Access API로 재시도")
                try:
                    results = self._call(OA_URL, q, count, start)
                except RuntimeError as second:
                    raise RuntimeError(f"Meta: {first}\nOpenAccess: {second}")
        except Exception as e:
            await self._status(__event_emitter__, "검색 실패", done=True)
            return f"Springer API 호출 중 오류 발생: {e}"

        self._last_results, self._last_query = results, query
        await self._status(__event_emitter__, f"{len(results)}건 검색 완료", done=True)
        if not results:
            return f"'{q}'에 대한 검색 결과가 없습니다."

        lines = []
        for i, r in enumerate(results, start + 1):
            lines.append(
                f"{i}. **{r['title']}**\n"
                f"   - 저자: {r['authors'] or '미상'} | 출처: {r['journal']} ({r['date']}) | 유형: {r['content_type']}\n"
                f"   - DOI: {r['doi'] or '없음'} | 링크: {r['link'] or '없음'}"
            )
        return "\n\n".join(lines)

    async def get_springer_abstract(
        self,
        doi: str,
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        DOI로 Springer 논문의 초록(Abstract)을 조회합니다. Springer 논문 내용 요약을 요청받으면 사용하세요.
        :param doi: 논문 DOI. 예: "10.1007/s40708-014-0001-z"
        :return: 제목, 출처, 초록
        """
        if not self.valves.SPRINGER_API_KEY.strip():
            return "오류: 도구 설정(Valves)에 SPRINGER_API_KEY가 입력되지 않았습니다."
        doi = doi.strip().replace("https://doi.org/", "").replace("doi:", "").strip('"')

        # 방금 검색한 결과에 초록이 있으면 API를 다시 부르지 않음
        for r in self._last_results:
            if r["doi"].lower() == doi.lower() and r["abstract"]:
                return f"**{r['title']}**\n- 출처: {r['journal']} ({r['date']})\n- DOI: {doi}\n\n**Abstract**\n{r['abstract']}"

        await self._status(__event_emitter__, f"초록 조회 중: {doi}")
        errors = []
        for url in (META_URL, OA_URL):
            try:
                recs = self._call(url, f'doi:"{doi}"', 1, 0)
                if recs and recs[0]["abstract"]:
                    r = recs[0]
                    await self._status(__event_emitter__, "초록 조회 완료", done=True)
                    return f"**{r['title']}**\n- 출처: {r['journal']} ({r['date']})\n- DOI: {doi}\n\n**Abstract**\n{r['abstract']}"
                errors.append(f"{url}: 결과 없음 또는 초록 필드 비어 있음")
            except Exception as e:
                errors.append(f"{url}: {e}")
        await self._status(__event_emitter__, "초록 조회 실패", done=True)
        return "초록을 가져오지 못했습니다.\n" + "\n".join(errors)

    async def export_springer_csv(
        self,
        filename: str = "",
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        가장 최근 SpringerLink 검색 결과(초록 포함)를 CSV 파일로 저장합니다. 사용자가 Springer 결과 저장을 요청할 때 사용하세요.
        :param filename: 저장할 파일 이름(선택). 비우면 자동 생성
        :return: 저장된 파일 경로
        """
        if not self._last_results:
            return "저장할 검색 결과가 없습니다. 먼저 search_springer로 검색하세요."
        os.makedirs(self.valves.EXPORT_DIR, exist_ok=True)
        if not filename:
            safe_q = "".join(c if c.isalnum() else "_" for c in self._last_query)[:40]
            filename = f"springer_{datetime.now():%Y%m%d_%H%M%S}_{safe_q}.csv"
        if not filename.lower().endswith(".csv"):
            filename += ".csv"
        path = os.path.join(self.valves.EXPORT_DIR, os.path.basename(filename))
        fields = ["title", "authors", "journal", "date", "doi", "content_type", "open_access", "link", "abstract"]
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(self._last_results)
        await self._status(__event_emitter__, "CSV 저장 완료", done=True)
        return f"{len(self._last_results)}건을 저장했습니다: {path}"

    # ================================================================== 본문 추출
    @staticmethod
    def _clean_doi(doi: str) -> str:
        return doi.strip().replace("https://doi.org/", "").replace("http://doi.org/", "").replace("doi:", "").strip('" ')

    async def _platform_get(self, url: str) -> requests.Response:
        """Springer Nature TDM 정책: 초당 1회 이하."""
        wait = 1.1 - (time.time() - self._last_platform_call)
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_platform_call = time.time()
        contact = f"; mailto:{self.valves.CONTACT_EMAIL}" if self.valves.CONTACT_EMAIL else ""
        headers = {"User-Agent": f"Mozilla/5.0 (compatible; LocalTDM/1.0{contact})", "Accept": "text/html"}
        return await asyncio.to_thread(requests.get, url, headers=headers,
                                       timeout=max(self.valves.TIMEOUT, 60), allow_redirects=True)

    def _save_raw(self, doi: str, ext: str, data: bytes):
        if self.valves.SAVE_RAW:
            os.makedirs(self.valves.FULLTEXT_DIR, exist_ok=True)
            with open(_cache_path(self.valves.FULLTEXT_DIR, "springer", doi)[:-5] + ext, "wb") as f:
                f.write(data)

    async def _fetch_fulltext(self, doi: str, refresh: bool = False, emitter=None) -> dict:
        doi = self._clean_doi(doi)
        cached = _load_doc(self.valves.FULLTEXT_DIR, "springer", doi)
        if cached and cached.get("access") == "full" and not refresh:
            cached["via"] = cached.get("via", "") + " (캐시)"
            return cached

        errors, best = [], None
        q = f'doi:"{doi}"'
        # 1) TDM Full Text API  2) Open Access JATS
        apis = []
        if self.valves.SPRINGER_TDM_URL.strip():
            apis.append(("Springer TDM Full Text API", self.valves.SPRINGER_TDM_URL.strip(),
                         (self.valves.SPRINGER_TDM_API_KEY or self.valves.SPRINGER_API_KEY).strip()))
        if self.valves.SPRINGER_API_KEY.strip():
            apis.append(("Springer Open Access JATS", OA_JATS_URL, self.valves.SPRINGER_API_KEY.strip()))
        for name, url, key in apis:
            try:
                await self._status(emitter, f"{name} 시도: {doi}")
                r = await asyncio.to_thread(requests.get, url, params={"q": q, "api_key": key},
                                            timeout=max(self.valves.TIMEOUT, 60))
                if r.status_code != 200:
                    errors.append(f"{name}: {self._explain(r)[:150]}")
                    continue
                doc = _parse_jats(r.content, doi, name)
                if doc is None:
                    errors.append(f"{name}: 해당 DOI 본문 없음(구독/비오픈액세스)")
                    continue
                if doc["access"] == "full":
                    self._save_raw(doi, ".xml", r.content)
                    _save_doc(self.valves.FULLTEXT_DIR, doc)
                    return doc
                best = best or doc
                errors.append(f"{name}: 본문 일부만 수신")
            except Exception as e:
                errors.append(f"{name}: {e}")

        # 3) 플랫폼 다운로드 (구독 기관 IP)
        if self.valves.ALLOW_PLATFORM_DOWNLOAD:
            try:
                await self._status(emitter, f"플랫폼 페이지 다운로드: {doi}")
                r = await self._platform_get(f"https://doi.org/{doi}")
                if r.status_code != 200:
                    errors.append(f"플랫폼: HTTP {r.status_code}")
                else:
                    doc, nums = _parse_springer_html(r.text, doi)
                    doc["via"] = f"플랫폼 HTML ({r.url.split('?')[0]})"
                    base = r.url.split("?")[0].split("#")[0].rstrip("/")
                    self._save_raw(doi, ".html", r.content)
                    for n in nums[: max(0, self.valves.MAX_TABLE_PAGES)]:
                        await self._status(emitter, f"표 {n} 다운로드")
                        try:
                            tr = await self._platform_get(f"{base}/tables/{n}")
                            if tr.status_code != 200:
                                continue
                            from bs4 import BeautifulSoup

                            ts = BeautifulSoup(tr.text, "html.parser")
                            tbl = ts.find("table")
                            if tbl is None:
                                continue
                            cap_el = ts.select_one(".c-article-table-title, .c-article-table__title, h1")
                            caption = _norm(cap_el.get_text(" ")) if cap_el else ""
                            caption = re.sub(rf"^Table\s*{n}\b[.:]?\s*", "", caption)  # 라벨 중복 제거
                            foot = [_norm(x.get_text(" ")) for x in ts.select(".c-article-table-footer, .c-table-footer")]
                            doc["tables"].append(_html_table(tbl, caption=caption, label=f"Table {n}",
                                                             footnotes=[f for f in foot if f]))
                        except Exception as e:
                            errors.append(f"표 {n}: {e}")
                    doc["access"] = _decide_access(doc)
                    if doc["access"] == "abstract":
                        errors.append("플랫폼: 본문이 공개되지 않음(이 IP에 구독 권한 없음)")
                    if best is None or doc["access"] == "full" or not best.get("abstract"):
                        best = doc
            except Exception as e:
                errors.append(f"플랫폼: {e}")

        if best is None:
            raise RuntimeError("; ".join(errors) or "사용 가능한 본문 경로가 없습니다(Valves 확인)")
        if best["access"] != "full" and errors:
            best["note"] = " / ".join(errors)[:400]
        _save_doc(self.valves.FULLTEXT_DIR, best)
        return best

    async def get_springer_fulltext(
        self,
        doi: str,
        focus: str = "overview",
        keyword: str = "",
        refresh: bool = False,
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        SpringerLink(Springer Nature) 구독 논문의 본문 전체를 내려받아(로컬 저장) 실험방법·표·키워드 부분을 보여줍니다.
        Springer 논문의 실험 방법, 제조 조건, 처방/조성 비율, 표 내용을 물으면 이 도구를 사용하세요.
        :param doi: 논문 DOI. 예: "10.1007/s10853-024-09999-1"
        :param focus: overview=섹션·표 목록, methods=실험방법 섹션 전문, tables=모든 표, all=전체
        :param keyword: 본문에서 찾을 단어(쉼표로 여러 개, 영어). 예: "ratio, wt%, curing". 지정하면 일치 문단·표 행만 반환
        :param refresh: True면 저장된 본문을 무시하고 다시 다운로드
        :return: 본문 발췌 (마크다운)
        """
        await self._status(__event_emitter__, f"Springer 본문 다운로드 중: {doi}")
        try:
            doc = await self._fetch_fulltext(doi, refresh, __event_emitter__)
        except Exception as e:
            await self._status(__event_emitter__, "본문 다운로드 실패", done=True)
            return f"본문을 가져오지 못했습니다: {e}"
        await self._status(__event_emitter__, f"본문 처리 완료 ({ACCESS_KO.get(doc['access'])})", done=True)
        return _render_doc(doc, focus, keyword, self.valves.MAX_CHARS)

    async def fetch_springer_fulltext_batch(
        self,
        dois: str = "",
        max_articles: int = 5,
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        여러 Springer 논문의 본문을 한꺼번에 내려받아 로컬에 저장합니다(이후 Full-Text Analyzer로 일괄 검색).
        "검색된 Springer 논문들 본문 받아줘" 같은 요청에 먼저 사용하세요.
        :param dois: 쉼표로 구분한 DOI 목록. 비우면 가장 최근 search_springer 결과를 사용
        :param max_articles: 최대 처리 편수 (1~20, 기본 5)
        :return: 논문별 다운로드 결과 표 (본문/초록만/실패, 실험방법 섹션 수, 표 수)
        """
        targets = [self._clean_doi(d) for d in dois.split(",") if d.strip()] if dois.strip() else \
            [r["doi"] for r in self._last_results if r.get("doi")]
        targets = targets[: max(1, min(int(max_articles), 20))]
        if not targets:
            return "처리할 DOI가 없습니다. dois를 지정하거나 먼저 search_springer로 검색하세요."

        lines = ["| # | DOI | 결과 | 경로 | 실험방법 섹션 | 표 | 제목 |", "|---|---|---|---|---|---|---|"]
        ok = 0
        for i, d in enumerate(targets, 1):
            await self._status(__event_emitter__, f"본문 다운로드 {i}/{len(targets)}: {d}")
            try:
                doc = await self._fetch_fulltext(d, emitter=__event_emitter__)
                n_m = sum(1 for s in doc["sections"] if s["type"] == "methods")
                ok += doc["access"] == "full"
                lines.append(f"| {i} | {d} | {ACCESS_KO.get(doc['access'])} | {doc.get('via', '')[:40]} | "
                             f"{n_m} | {len(doc['tables'])} | {doc.get('title', '')[:60]} |")
            except Exception as e:
                lines.append(f"| {i} | {d} | 실패: {str(e)[:80]} | - | - | - | - |")
        await self._status(__event_emitter__, f"완료: 본문 {ok}/{len(targets)}편", done=True)
        msg = "\n".join(lines) + f"\n\n저장 위치: {self.valves.FULLTEXT_DIR}"
        if ok < len(targets):
            msg += "\n'초록만'인 논문은 본문 권한이 없습니다(구독 기관 IP/VPN 또는 TDM 계약 필요)."
        return msg
