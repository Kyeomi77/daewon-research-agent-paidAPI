"""
title: ScienceDirect Search
author: local-user
description: Elsevier ScienceDirect API로 논문 검색, 초록 조회, 구독 논문 본문(섹션·표) 추출, CSV 저장
version: 2.0.0
requirements: requests
"""

# ---------------------------------------------------------------------------
# Open WebUI > Workspace > Tools > (+) 에 이 파일 전체를 붙여넣고 저장하세요.
# 저장 후 톱니바퀴(Valves)에서 ELSEVIER_API_KEY 를 입력해야 동작합니다.
#
# 본문 추출: Article Retrieval API (view=FULL, text/xml)
#   - 구독 기관 IP(또는 VPN)에서 실행하거나 ELSEVIER_INSTTOKEN 이 있어야 본문이 옵니다.
#   - 권한이 없으면 초록만 저장하고 그 사실을 알려 줍니다.
#   - 추출한 본문은 FULLTEXT_DIR 에 JSON으로 저장되며, "Full-Text Analyzer" 도구가 이를 검색합니다.
#   - Elsevier TDM 정책: 본문은 API로만 받으며(웹페이지 크롤링 금지), 비상업적 연구용으로만 사용하세요.
# ---------------------------------------------------------------------------

import asyncio
import csv
import glob
import json
import os
import re
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import quote

import requests
from pydantic import BaseModel, Field

SEARCH_URL = "https://api.elsevier.com/content/search/sciencedirect"
ARTICLE_URL = "https://api.elsevier.com/content/article/doi/{doi}"
ABSTRACT_URL = "https://api.elsevier.com/content/abstract/doi/{doi}"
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


# ==================== Elsevier 본문 XML 파서 ====================
def _els_sections(parent, level: int, ptype: str, out: list):
    for sec in parent:
        if sec.tag != "section":
            continue
        title = " ".join(x for x in (_child_text(sec, "label"), _child_text(sec, "section-title")) if x)
        typ = _classify_section(title, ptype)
        paras = []
        for c in sec:
            if c.tag in ("para", "simple-para", "list"):
                t = _xml_text(c)
                if t:
                    paras.append(t)
        out.append({"title": title or "(제목 없음)", "type": typ, "level": level, "paragraphs": paras})
        _els_sections(sec, level + 1, typ, out)


def _els_table(tbl) -> dict:
    header, rows = [], []
    for tg in tbl.iter("tgroup"):
        for part, target in (("thead", header), ("tbody", rows)):
            for p in tg.findall(part):
                for r in p.findall("row"):
                    target.append([_xml_text(e) for e in r.findall("entry")])
    foot = [_xml_text(f) for f in tbl.iter() if f.tag in ("table-footnote", "legend")]
    return {"label": _child_text(tbl, "label"), "caption": _child_text(tbl, "caption"),
            "header": header, "rows": rows, "footnotes": [f for f in foot if f]}


HEADING_RE = re.compile(r"^\s*(\d+(?:\.\d+)*)\.?\s+([A-Z][A-Za-z0-9 ,&/()\-]{2,90})\s*$")


def _split_plaintext(text: str) -> list:
    """구조 없는 본문(originalText 평문)을 '2.1 Materials' 같은 번호 제목 기준으로 나눔."""
    sections, cur = [], {"title": "Body", "type": "other", "level": 1, "paragraphs": []}
    buf = []
    for line in text.splitlines():
        m = HEADING_RE.match(line)
        if m:
            if buf:
                cur["paragraphs"].append(_norm(" ".join(buf)))
                buf = []
            sections.append(cur)
            title = f"{m.group(1)} {m.group(2)}"
            parent = sections[-1]["type"] if "." in m.group(1) and sections else "other"
            cur = {"title": title, "type": _classify_section(m.group(2), parent),
                   "level": m.group(1).count(".") + 1, "paragraphs": []}
        elif line.strip():
            buf.append(line.strip())
        elif buf:
            cur["paragraphs"].append(_norm(" ".join(buf)))
            buf = []
    if buf:
        cur["paragraphs"].append(_norm(" ".join(buf)))
    sections.append(cur)
    return [s for s in sections if s["paragraphs"]]


def _parse_elsevier_xml(content: bytes, doi: str) -> dict:
    root = _strip_ns(ET.fromstring(content))
    core = root.find("coredata")
    doc = {
        "source": "sciencedirect", "doi": _child_text(core, "doi") or doi,
        "title": _child_text(core, "title"), "journal": _child_text(core, "publicationName"),
        "date": _child_text(core, "coverDate"), "abstract": _child_text(core, "description"),
        "sections": [], "tables": [], "retrieved_at": datetime.now().isoformat(timespec="seconds"),
    }
    body = next(root.iter("body"), None)
    if body is not None:
        container = body.find("sections") if body.find("sections") is not None else body
        direct = [_xml_text(p) for p in container if p.tag in ("para", "simple-para")]
        if direct:
            doc["sections"].append({"title": "Body", "type": "other", "level": 1, "paragraphs": [p for p in direct if p]})
        _els_sections(container, 1, "other", doc["sections"])
    if not doc["abstract"]:
        abstracts = list(root.iter("abstract"))
        author = [a for a in abstracts if a.get("class") == "author"] or abstracts
        if author:
            doc["abstract"] = _xml_text(author[0])
    seen = set()
    for t in root.iter("table"):
        key = t.get("id") or id(t)
        if key not in seen:
            seen.add(key)
            doc["tables"].append(_els_table(t))
    if not doc["sections"]:
        ot = root.find("originalText")
        raw = "".join(ot.itertext()) if ot is not None else ""
        if len(raw) > 3000:
            doc["sections"] = _split_plaintext(raw)
    doc["access"] = _decide_access(doc)
    return doc


class Tools:
    class Valves(BaseModel):
        ELSEVIER_API_KEY: str = Field(
            default="",
            description="Elsevier Developer Portal(dev.elsevier.com)에서 발급받은 API Key",
        )
        ELSEVIER_INSTTOKEN: str = Field(
            default="",
            description="(선택) 기관 토큰. 기관 외부 IP에서 초록/본문 권한이 필요할 때 입력",
        )
        EXPORT_DIR: str = Field(
            default=os.path.join(os.path.expanduser("~"), "Documents", "sciencedirect_exports"),
            description="CSV 저장 폴더 (Open WebUI가 실행 중인 PC 기준)",
        )
        TIMEOUT: int = Field(default=20, description="API 요청 타임아웃(초)")
        FULLTEXT_DIR: str = Field(
            default=DEFAULT_FULLTEXT_DIR,
            description="본문 JSON 저장 폴더 (SpringerLink·Full-Text Analyzer 도구와 같은 폴더로 지정)",
        )
        SAVE_RAW: bool = Field(default=False, description="원본 XML도 함께 저장 (검증용)")
        MAX_CHARS: int = Field(default=12000, description="본문 조회 시 모델에 돌려줄 최대 글자 수")

    def __init__(self):
        self.valves = self.Valves()
        # 마지막 검색 결과를 보관해 두었다가 CSV 저장에 재사용
        self._last_results: list[dict] = []
        self._last_query: str = ""

    # ------------------------------------------------------------------ 내부 함수
    def _headers(self) -> dict:
        h = {
            "X-ELS-APIKey": self.valves.ELSEVIER_API_KEY.strip(),
            "Accept": "application/json",
        }
        if self.valves.ELSEVIER_INSTTOKEN.strip():
            h["X-ELS-Insttoken"] = self.valves.ELSEVIER_INSTTOKEN.strip()
        return h

    @staticmethod
    def _explain_http_error(resp: requests.Response) -> str:
        code = resp.status_code
        hints = {
            400: "요청 형식 오류(검색식 문법을 확인하세요).",
            401: "API 키가 잘못되었거나 이 API에 대한 권한이 없습니다.",
            403: "접근 거부(기관 IP 또는 Insttoken이 필요한 리소스일 수 있음).",
            404: "해당 DOI/리소스를 찾을 수 없습니다.",
            429: "호출 한도(Quota) 초과. 잠시 후 다시 시도하세요.",
        }
        detail = ""
        try:
            detail = json.dumps(resp.json(), ensure_ascii=False)[:300]
        except Exception:
            detail = resp.text[:300]
        return f"HTTP {code}: {hints.get(code, '알 수 없는 오류')} | {detail}"

    async def _status(self, emitter, msg: str, done: bool = False):
        if emitter:
            await emitter({"type": "status", "data": {"description": msg, "done": done}})

    def _search_get(self, query: str, count: int, start: int, date: str) -> list[dict]:
        """ScienceDirect Search API (GET 방식)."""
        params = {"query": query, "count": count, "start": start}
        if date:
            params["date"] = date  # 예: "2022-2026"
        resp = requests.get(SEARCH_URL, headers=self._headers(), params=params, timeout=self.valves.TIMEOUT)
        if resp.status_code != 200:
            raise RuntimeError(self._explain_http_error(resp))
        entries = resp.json().get("search-results", {}).get("entry", [])
        # 결과 0건이면 [{"error": "Result set was empty"}] 형태로 오는 경우가 있음
        entries = [e for e in entries if "error" not in e]
        out = []
        for e in entries:
            authors = e.get("authors") or {}
            names = []
            if isinstance(authors, dict):
                a = authors.get("author", [])
                if isinstance(a, dict):
                    a = [a]
                names = [x.get("$", "") if isinstance(x, dict) else str(x) for x in a]
            creator = ", ".join(n for n in names if n) or e.get("dc:creator", "")
            doi = e.get("prism:doi", "")
            out.append(
                {
                    "title": e.get("dc:title", ""),
                    "authors": creator,
                    "journal": e.get("prism:publicationName", ""),
                    "date": e.get("prism:coverDate", ""),
                    "doi": doi,
                    "pii": e.get("pii", ""),
                    "open_access": str(e.get("openaccess", "")),
                    "link": f"https://doi.org/{doi}" if doi else "",
                }
            )
        return out

    def _search_put(self, query: str, count: int, start: int, date: str) -> list[dict]:
        """ScienceDirect Search API v2 (PUT 방식). GET이 실패할 때 대체 경로로 사용."""
        body: dict[str, Any] = {"qs": query, "display": {"offset": start, "show": count, "sortBy": "relevance"}}
        if date:
            body["date"] = date
        h = self._headers()
        h["Content-Type"] = "application/json"
        resp = requests.put(SEARCH_URL, headers=h, json=body, timeout=self.valves.TIMEOUT)
        if resp.status_code != 200:
            raise RuntimeError(self._explain_http_error(resp))
        out = []
        for r in resp.json().get("results", []):
            doi = r.get("doi", "")
            out.append(
                {
                    "title": r.get("title", ""),
                    "authors": ", ".join(a.get("name", "") for a in r.get("authors", []) or []),
                    "journal": r.get("sourceTitle", ""),
                    "date": r.get("publicationDate", ""),
                    "doi": doi,
                    "pii": r.get("pii", ""),
                    "open_access": str(r.get("openAccess", "")),
                    "link": f"https://doi.org/{doi}" if doi else r.get("uri", ""),
                }
            )
        return out

    # ------------------------------------------------------------------ LLM이 호출하는 도구
    async def search_sciencedirect(
        self,
        query: str,
        count: int = 5,
        start: int = 0,
        date_range: str = "",
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        ScienceDirect에서 키워드로 학술 논문을 검색합니다. 사용자가 논문/문헌/연구를 찾아달라고 하면 이 도구를 사용하세요.
        :param query: 영어 검색어. 한국어 요청은 영어 키워드로 번역해서 넣으세요. 예: "lithium-ion battery thermal runaway"
        :param count: 가져올 논문 수 (1~25, 기본 5)
        :param start: 결과 시작 위치(페이지 넘김용, 기본 0)
        :param date_range: 출판 연도 범위. 예: "2023-2026" 또는 "2025". 최신 논문 요청 시 최근 2~3년을 지정하세요.
        :return: 번호, 제목, 저자, 저널, 출판일, DOI 링크 목록
        """
        if not self.valves.ELSEVIER_API_KEY.strip():
            return "오류: 도구 설정(Valves)에 ELSEVIER_API_KEY가 입력되지 않았습니다."

        count = max(1, min(int(count), 25))
        start = max(0, int(start))
        await self._status(__event_emitter__, f"ScienceDirect 검색 중: {query}")

        try:
            try:
                results = self._search_get(query, count, start, date_range)
            except RuntimeError as get_err:
                await self._status(__event_emitter__, "GET 실패, v2(PUT) 방식으로 재시도")
                try:
                    results = self._search_put(query, count, start, date_range)
                except RuntimeError as put_err:
                    raise RuntimeError(f"GET: {get_err}\nPUT: {put_err}")
        except Exception as e:
            await self._status(__event_emitter__, "검색 실패", done=True)
            return f"ScienceDirect API 호출 중 오류 발생: {e}"

        self._last_results, self._last_query = results, query
        await self._status(__event_emitter__, f"{len(results)}건 검색 완료", done=True)

        if not results:
            return f"'{query}'에 대한 검색 결과가 없습니다."

        lines = []
        for i, r in enumerate(results, start + 1):
            lines.append(
                f"{i}. **{r['title']}**\n"
                f"   - 저자: {r['authors'] or '미상'} | 저널: {r['journal']} ({r['date']})\n"
                f"   - DOI: {r['doi'] or '없음'} | 링크: {r['link'] or '없음'}"
            )
        return "\n\n".join(lines)

    async def get_abstract(
        self,
        doi: str,
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        DOI로 논문의 초록(Abstract)과 키워드를 조회합니다. 검색 결과 논문의 내용 요약을 요청받으면 사용하세요.
        :param doi: 논문 DOI. 예: "10.1016/j.jpowsour.2024.123456"
        :return: 제목, 초록, 키워드 (권한이 없으면 오류 사유)
        """
        if not self.valves.ELSEVIER_API_KEY.strip():
            return "오류: 도구 설정(Valves)에 ELSEVIER_API_KEY가 입력되지 않았습니다."
        doi = doi.strip().replace("https://doi.org/", "").replace("doi:", "")
        await self._status(__event_emitter__, f"초록 조회 중: {doi}")

        errors = []
        # 1) Article Retrieval API → 2) Scopus Abstract Retrieval API 순으로 시도
        for url in (ARTICLE_URL.format(doi=doi), ABSTRACT_URL.format(doi=doi)):
            try:
                resp = requests.get(url, headers=self._headers(), timeout=self.valves.TIMEOUT)
                if resp.status_code != 200:
                    errors.append(self._explain_http_error(resp))
                    continue
                data = resp.json()
                root = data.get("full-text-retrieval-response") or data.get("abstracts-retrieval-response") or {}
                core = root.get("coredata", {})
                abstract = core.get("dc:description") or ""
                if isinstance(abstract, dict):
                    abstract = json.dumps(abstract, ensure_ascii=False)
                kws = root.get("authkeywords") or root.get("subject-areas") or ""
                if isinstance(kws, (dict, list)):
                    kws = json.dumps(kws, ensure_ascii=False)[:500]
                if not abstract:
                    errors.append(f"{url}: 응답은 받았으나 초록 필드가 비어 있음(권한 제한 가능)")
                    continue
                await self._status(__event_emitter__, "초록 조회 완료", done=True)
                return (
                    f"**{core.get('dc:title', '')}**\n"
                    f"- 저널: {core.get('prism:publicationName', '')} ({core.get('prism:coverDate', '')})\n"
                    f"- DOI: {doi}\n\n"
                    f"**Abstract**\n{abstract.strip()}\n\n"
                    f"키워드: {kws or '없음'}"
                )
            except Exception as e:
                errors.append(f"{url}: {e}")

        await self._status(__event_emitter__, "초록 조회 실패", done=True)
        return "초록을 가져오지 못했습니다. 개인 IP에서는 권한이 제한될 수 있습니다(기관 IP/Insttoken 필요).\n" + "\n".join(errors)

    async def export_last_results_csv(
        self,
        filename: str = "",
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        가장 최근 ScienceDirect 검색 결과를 CSV 파일로 저장합니다. 사용자가 결과를 엑셀/CSV로 저장해 달라고 할 때 사용하세요.
        :param filename: 저장할 파일 이름(선택). 비우면 날짜와 검색어로 자동 생성
        :return: 저장된 파일 경로
        """
        if not self._last_results:
            return "저장할 검색 결과가 없습니다. 먼저 search_sciencedirect로 검색하세요."
        os.makedirs(self.valves.EXPORT_DIR, exist_ok=True)
        if not filename:
            safe_q = "".join(c if c.isalnum() else "_" for c in self._last_query)[:40]
            filename = f"sciencedirect_{datetime.now():%Y%m%d_%H%M%S}_{safe_q}.csv"
        if not filename.lower().endswith(".csv"):
            filename += ".csv"
        path = os.path.join(self.valves.EXPORT_DIR, os.path.basename(filename))

        fields = ["title", "authors", "journal", "date", "doi", "pii", "open_access", "link"]
        # utf-8-sig: 한글 Windows 엑셀에서 깨지지 않도록 BOM 포함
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

    async def _fetch_fulltext(self, doi: str, refresh: bool = False) -> dict:
        doi = self._clean_doi(doi)
        cached = _load_doc(self.valves.FULLTEXT_DIR, "sciencedirect", doi)
        if cached and cached.get("access") == "full" and not refresh:
            cached["via"] = cached.get("via", "") + " (캐시)"
            return cached

        h = self._headers()
        h["Accept"] = "text/xml"
        url = ARTICLE_URL.format(doi=quote(doi, safe="/()"))
        timeout = max(self.valves.TIMEOUT, 60)
        resp = await asyncio.to_thread(requests.get, url, headers=h, params={"view": "FULL"}, timeout=timeout)
        via, note = "Elsevier Article API (view=FULL)", ""
        if resp.status_code in (400, 401, 403):
            # FULL 권한이 없으면 오류가 나므로, 초록이라도 받도록 META_ABS로 재요청
            note = "FULL 요청 거부 → " + self._explain_http_error(resp)[:200]
            resp = await asyncio.to_thread(requests.get, url, headers=h, params={"view": "META_ABS"}, timeout=timeout)
            via = "Elsevier Article API (view=META_ABS)"
        if resp.status_code != 200:
            raise RuntimeError(self._explain_http_error(resp))

        doc = _parse_elsevier_xml(resp.content, doi)
        doc["via"] = via
        if note and doc["access"] != "full":
            doc["note"] = note
        if self.valves.SAVE_RAW:
            os.makedirs(self.valves.FULLTEXT_DIR, exist_ok=True)
            with open(_cache_path(self.valves.FULLTEXT_DIR, "sciencedirect", doi)[:-5] + ".xml", "wb") as f:
                f.write(resp.content)
        _save_doc(self.valves.FULLTEXT_DIR, doc)
        return doc

    async def get_sciencedirect_fulltext(
        self,
        doi: str,
        focus: str = "overview",
        keyword: str = "",
        refresh: bool = False,
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        ScienceDirect 구독 논문의 본문 전체를 내려받아(로컬 저장) 실험방법·표·키워드 부분을 보여줍니다.
        논문의 실험 방법, 제조 조건, 처방/조성 비율, 표 내용을 물으면 이 도구를 사용하세요.
        :param doi: 논문 DOI. 예: "10.1016/j.jpowsour.2024.123456"
        :param focus: overview=섹션·표 목록, methods=실험방법 섹션 전문, tables=모든 표, all=전체
        :param keyword: 본문에서 찾을 단어(쉼표로 여러 개, 영어). 예: "ratio, wt%, annealing". 지정하면 일치 문단·표 행만 반환
        :param refresh: True면 저장된 본문을 무시하고 다시 다운로드
        :return: 본문 발췌 (마크다운)
        """
        if not self.valves.ELSEVIER_API_KEY.strip():
            return "오류: 도구 설정(Valves)에 ELSEVIER_API_KEY가 입력되지 않았습니다."
        await self._status(__event_emitter__, f"ScienceDirect 본문 다운로드 중: {doi}")
        try:
            doc = await self._fetch_fulltext(doi, refresh)
        except Exception as e:
            await self._status(__event_emitter__, "본문 다운로드 실패", done=True)
            return f"본문을 가져오지 못했습니다: {e}"
        await self._status(__event_emitter__, f"본문 처리 완료 ({ACCESS_KO.get(doc['access'])})", done=True)
        return _render_doc(doc, focus, keyword, self.valves.MAX_CHARS)

    async def fetch_sciencedirect_fulltext_batch(
        self,
        dois: str = "",
        max_articles: int = 5,
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        여러 ScienceDirect 논문의 본문을 한꺼번에 내려받아 로컬에 저장합니다(이후 Full-Text Analyzer로 일괄 검색).
        "검색된 논문들 본문 받아줘", "이 논문들에서 실험조건 비교해줘" 같은 요청에 먼저 사용하세요.
        :param dois: 쉼표로 구분한 DOI 목록. 비우면 가장 최근 search_sciencedirect 결과를 사용
        :param max_articles: 최대 처리 편수 (1~20, 기본 5)
        :return: 논문별 다운로드 결과 표 (본문/초록만/실패, 실험방법 섹션 수, 표 수)
        """
        if not self.valves.ELSEVIER_API_KEY.strip():
            return "오류: 도구 설정(Valves)에 ELSEVIER_API_KEY가 입력되지 않았습니다."
        targets = [self._clean_doi(d) for d in dois.split(",") if d.strip()] if dois.strip() else \
            [r["doi"] for r in self._last_results if r.get("doi")]
        targets = targets[: max(1, min(int(max_articles), 20))]
        if not targets:
            return "처리할 DOI가 없습니다. dois를 지정하거나 먼저 search_sciencedirect로 검색하세요."

        lines = ["| # | DOI | 결과 | 실험방법 섹션 | 표 | 제목 |", "|---|---|---|---|---|---|"]
        ok = 0
        for i, d in enumerate(targets, 1):
            await self._status(__event_emitter__, f"본문 다운로드 {i}/{len(targets)}: {d}")
            try:
                doc = await self._fetch_fulltext(d)
                n_m = sum(1 for s in doc["sections"] if s["type"] == "methods")
                ok += doc["access"] == "full"
                lines.append(f"| {i} | {d} | {ACCESS_KO.get(doc['access'])} | {n_m} | {len(doc['tables'])} | {doc['title'][:60]} |")
            except Exception as e:
                lines.append(f"| {i} | {d} | 실패: {str(e)[:80]} | - | - | - |")
            await asyncio.sleep(0.3)  # 호출 간격 (API 한도 보호)
        await self._status(__event_emitter__, f"완료: 본문 {ok}/{len(targets)}편", done=True)
        msg = "\n".join(lines) + f"\n\n저장 위치: {self.valves.FULLTEXT_DIR}"
        if ok < len(targets):
            msg += "\n'초록만'인 논문은 본문 권한이 없습니다(구독 기관 IP/VPN 또는 Insttoken 필요)."
        return msg
