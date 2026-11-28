"""
title: Full-Text Analyzer
author: local-user
description: ScienceDirect·SpringerLink 도구가 내려받은 논문 본문(로컬 저장)에서 실험방법·처방/조성 비율·공정조건·표를 검색·추출·CSV 저장
version: 1.0.0
requirements:
"""

# ---------------------------------------------------------------------------
# Open WebUI > Workspace > Tools > (+) 에 이 파일 전체를 붙여넣고 저장하세요.
# API 키가 필요 없는 로컬 분석 도구입니다. 인터넷에 접속하지 않습니다.
# FULLTEXT_DIR 은 ScienceDirect / SpringerLink 도구의 FULLTEXT_DIR 과 같아야 합니다.
#
# 사용 순서: (1) 논문 검색 → (2) 본문 일괄 다운로드(fetch_*_fulltext_batch) → (3) 이 도구로 검색·추출
# ---------------------------------------------------------------------------

import csv
import glob
import json
import os
import re
from datetime import datetime
from typing import Awaitable, Callable, Optional

from pydantic import BaseModel, Field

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


# ==================== 처방·조성 비율 / 공정조건 추출 규칙 ====================
NUM = r"\d+(?:[.,]\d+)?(?:\s*[–\-~]\s*\d+(?:[.,]\d+)?)?"
VALUE_PATTERNS = [
    ("조성비(%)", re.compile(rf"(?<![\w.]){NUM}\s*(?:wt|mol|vol|at|mass|weight|volume)\s*\.?\s*%", re.I)),
    ("조성비(%)", re.compile(rf"(?<![\w.]){NUM}\s*%\s*\(?\s*(?:w/w|w/v|v/v|m/m|m/v)\)?", re.I)),
    ("혼합비(x:y)", re.compile(r"(?<![\d:.])\d+(?:\.\d+)?(?:\s*:\s*\d+(?:\.\d+)?){1,5}(?![\d:])")),
    ("phr", re.compile(rf"(?<![\w.]){NUM}\s*phr\b", re.I)),
    ("농도", re.compile(rf"(?<![\w.]){NUM}\s*(?:mM|µM|μM|nM|mol\s*/\s*L|mol\s*L\s*[−\-]1|mg\s*/\s*mL|mg\s*mL\s*[−\-]1|"
                        rf"g\s*/\s*L|g\s*L\s*[−\-]1|ppm|ppb|M)\b")),
    ("투입량", re.compile(rf"(?<![\w.]){NUM}\s*(?:mg|g|kg|µg|μg|mL|ml|µL|μL|L|mmol|µmol|μmol|mol)\b")),
    ("비율 표현", re.compile(r"\b(?:molar|mass|weight|volume|volumetric|stoichiometric|feed|mixing|blend(?:ing)?|"
                          r"solid[- ]to[- ]liquid|liquid[- ]to[- ]solid|water[- ]to[- ]\w+)\s+ratios?\b(?:[^.;]|\.(?=\d)){0,80}", re.I)),
]
CONDITION_PATTERNS = [
    ("온도", re.compile(rf"(?<![\w.]){NUM}\s*(?:°\s*C|℃|° C|K\b)")),
    ("시간", re.compile(rf"(?<![\w.]){NUM}\s*(?:h|hr|hrs|hours?|min|minutes?|s|sec|days?)\b")),
    ("교반/회전", re.compile(rf"(?<![\w.]){NUM}\s*rpm\b", re.I)),
    ("pH", re.compile(rf"\bpH\s*(?:of\s*|=\s*|~\s*)?{NUM}")),
    ("압력", re.compile(rf"(?<![\w.]){NUM}\s*(?:MPa|kPa|GPa|bar|atm|Torr|Pa)\b")),
]
RATIO_CONTEXT = ("ratio", "mass", "molar", "weight", "volume", "mix", "blend", "composition", "proportion",
                 "w/w", "v/v", "stoichiometr", "feed", "formulation", "recipe")
COMP_TABLE_WORDS = ("composition", "formulation", "recipe", "ratio", "mixture", "mix design", "mix proportion",
                    "proportion", "wt%", "wt.%", "mol%", "content", "dosage", "ingredient", "batch", "sample code",
                    "preparation", "condition", "parameter")
SENT_SPLIT = re.compile(r"(?<=[.!?;])\s+(?=[A-Z(\[])")


def _sentences(p: str) -> list:
    return [s.strip() for s in SENT_SPLIT.split(p) if s.strip()]


def _extract_values(sentence: str, with_conditions: bool) -> dict:
    found = {}
    low = sentence.lower()
    for cat, pat in VALUE_PATTERNS + (CONDITION_PATTERNS if with_conditions else []):
        for m in pat.finditer(sentence):
            v = _norm(m.group(0))
            if cat == "혼합비(x:y)":
                parts = v.count(":") + 1
                if parts < 3 and not any(w in low for w in RATIO_CONTEXT):
                    continue  # 시간(10:30)·참조 표기 등 오탐 제외
            found.setdefault(cat, [])
            if v not in found[cat]:
                found[cat].append(v)
    return found


def _is_comp_table(t: dict) -> bool:
    txt = " ".join([t.get("caption", "")] + [" ".join(h) for h in t.get("header") or []]).lower()
    return any(w in txt for w in COMP_TABLE_WORDS)


class Tools:
    class Valves(BaseModel):
        FULLTEXT_DIR: str = Field(default=DEFAULT_FULLTEXT_DIR, description="본문 JSON 저장 폴더 (논문 도구들과 동일하게)")
        EXPORT_DIR: str = Field(
            default=os.path.join(os.path.expanduser("~"), "Documents", "fulltext_exports"),
            description="추출 결과 CSV 저장 폴더",
        )
        MAX_CHARS: int = Field(default=12000, description="모델에 돌려줄 최대 글자 수")
        MAX_HITS_PER_DOC: int = Field(default=8, description="논문 1편당 보여줄 최대 일치 항목 수")

    def __init__(self):
        self.valves = self.Valves()

    # ------------------------------------------------------------------ 내부 함수
    async def _status(self, emitter, msg: str, done: bool = False):
        if emitter:
            await emitter({"type": "status", "data": {"description": msg, "done": done}})

    def _docs(self, doi: str = "", source: str = "", full_only: bool = True) -> list:
        docs = _load_all(self.valves.FULLTEXT_DIR)
        if source.strip():
            docs = [d for d in docs if d.get("source", "").lower().startswith(source.strip().lower()[:5])]
        wanted = [x.strip().lower().replace("https://doi.org/", "") for x in doi.split(",") if x.strip()]
        if wanted:
            docs = [d for d in docs if any(w in d.get("doi", "").lower() for w in wanted)]
        if full_only:
            docs = [d for d in docs if d.get("access") in ("full", "partial")]
        return docs

    def _empty_msg(self) -> str:
        n = len(_load_all(self.valves.FULLTEXT_DIR))
        if n == 0:
            return (f"저장된 본문이 없습니다 ({self.valves.FULLTEXT_DIR}). 먼저 fetch_sciencedirect_fulltext_batch 또는 "
                    "fetch_springer_fulltext_batch로 본문을 내려받으세요.")
        return f"조건에 맞는 본문이 없습니다. (저장된 논문 {n}편 중 본문이 있는 논문/DOI/출처 조건을 확인하세요)"

    def _ratio_rows(self, docs: list, keyword: str, scope: str, with_conditions: bool) -> list:
        kws = _kw_list(keyword)
        rows = []
        for d in docs:
            for s in d.get("sections", []):
                if s.get("type") == "back" or (scope == "methods" and s.get("type") != "methods"):
                    continue
                for p in s.get("paragraphs", []):
                    for sent in _sentences(p):
                        if kws and not _matches(sent, kws):
                            continue
                        vals = _extract_values(sent, with_conditions)
                        if vals:
                            rows.append({"doc": d, "section": s["title"], "sentence": sent, "values": vals})
        return rows

    # ------------------------------------------------------------------ LLM이 호출하는 도구
    async def list_fulltext_corpus(
        self,
        source: str = "",
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        로컬에 저장된 논문 본문 목록을 보여줍니다. "받아둔 논문 뭐 있어?", "분석 가능한 논문 목록" 요청에 사용하세요.
        :param source: 출처 필터. sciencedirect 또는 springer. 비우면 전체
        :return: 번호, 출처, DOI, 접근 상태, 실험방법 섹션 수, 표 수, 제목
        """
        docs = self._docs(source=source, full_only=False)
        if not docs:
            return self._empty_msg()
        lines = [f"저장 폴더: {self.valves.FULLTEXT_DIR}", "",
                 "| # | 출처 | DOI | 접근 | 실험방법 섹션 | 표 | 제목 |", "|---|---|---|---|---|---|---|"]
        for i, d in enumerate(docs, 1):
            n_m = sum(1 for s in d.get("sections", []) if s.get("type") == "methods")
            lines.append(f"| {i} | {d.get('source')} | {d.get('doi')} | {ACCESS_KO.get(d.get('access'), '')} | "
                         f"{n_m} | {len(d.get('tables', []))} | {d.get('title', '')[:70]} |")
        return "\n".join(lines)

    async def search_fulltext(
        self,
        keywords: str,
        match: str = "any",
        scope: str = "all",
        doi: str = "",
        source: str = "",
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        저장된 논문 본문 전체에서 키워드를 검색해 일치 문단과 표 행을 논문별로 보여줍니다.
        여러 논문의 실험방법·조건·물질을 비교하거나 특정 용어가 나오는 부분을 찾을 때 사용하세요.
        :param keywords: 찾을 단어(영어, 쉼표로 여러 개). 예: "annealing, calcination", "PVDF, binder"
        :param match: any=하나라도 포함, all=모두 포함(같은 문단/행 안에서)
        :param scope: all=본문+표, methods=실험방법 섹션만, results=결과·고찰만, tables=표만, text=본문만
        :param doi: 특정 논문만(쉼표로 여러 DOI). 비우면 전체
        :param source: sciencedirect 또는 springer. 비우면 전체
        :return: 논문별 일치 문단(섹션명 포함)과 표
        """
        kws = _kw_list(keywords)
        if not kws:
            return "keywords를 입력하세요."
        docs = self._docs(doi, source)
        if not docs:
            return self._empty_msg()
        scope = (scope or "all").lower()
        out, total = [f"검색어: {', '.join(kws)} ({match}) | 범위: {scope} | 대상 {len(docs)}편"], 0
        for d in docs:
            hits = []
            if scope != "tables":
                for s in d.get("sections", []):
                    typ = s.get("type")
                    if typ == "back" or (scope == "methods" and typ != "methods") or \
                            (scope == "results" and typ not in ("results", "discussion")):
                        continue
                    for p in s.get("paragraphs", []):
                        if _matches(p, kws, match):
                            hits.append(f"[{TYPE_KO.get(typ, typ)} · {s['title']}]\n{_snippet(p, kws)}")
            if scope in ("all", "tables"):
                for t in d.get("tables", []):
                    h = _table_hits(t, kws, match)
                    if h:
                        hits.append(h)
            if hits:
                total += len(hits)
                more = len(hits) - self.valves.MAX_HITS_PER_DOC
                out.append(f"\n### {d.get('title', '')}\n({d.get('source')} | DOI: {d.get('doi')}) — {len(hits)}건")
                out += hits[: self.valves.MAX_HITS_PER_DOC]
                if more > 0:
                    out.append(f"…외 {more}건 (doi를 지정해 다시 검색하면 더 볼 수 있음)")
        if total == 0:
            out.append("\n일치하는 문단·표가 없습니다. 동의어나 단수/복수형, 약어로 다시 검색해 보세요.")
        return _clip("\n".join(out), self.valves.MAX_CHARS)

    async def get_methods(
        self,
        doi: str = "",
        keyword: str = "",
        source: str = "",
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        저장된 논문의 실험방법(Materials and Methods / Experimental) 섹션 전문을 보여줍니다.
        "이 논문 실험방법 정리해줘", "시료 제조 절차 비교해줘" 요청에 사용하세요.
        :param doi: 논문 DOI(쉼표로 여러 개). 비우면 저장된 전체 논문
        :param keyword: (선택) 실험방법 중 이 단어가 들어간 문단만. 예: "mixing, curing"
        :param source: sciencedirect 또는 springer. 비우면 전체
        :return: 논문별 실험방법 섹션 텍스트
        """
        docs = self._docs(doi, source)
        if not docs:
            return self._empty_msg()
        return _clip("\n\n---\n\n".join(_render_doc(d, "methods", keyword, self.valves.MAX_CHARS) for d in docs),
                     self.valves.MAX_CHARS)

    async def extract_formulation_ratios(
        self,
        doi: str = "",
        keyword: str = "",
        scope: str = "methods",
        include_conditions: bool = True,
        include_tables: bool = True,
        source: str = "",
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        저장된 논문 본문에서 처방·조성 비율(wt%, mol%, x:y:z 혼합비, phr, 농도, 투입량)과 공정조건(온도, 시간, rpm, pH, 압력)이
        들어 있는 문장, 그리고 조성/배합 표를 뽑아 보여줍니다. "처방비율", "배합비", "조성", "실험 조건" 질문에 사용하세요.
        :param doi: 특정 논문만(쉼표로 여러 DOI). 비우면 저장된 전체 논문
        :param keyword: (선택) 이 단어가 들어간 문장만. 예: "binder", "PEG"
        :param scope: methods=실험방법 섹션만(기본), all=본문 전체
        :param include_conditions: True면 온도·시간·rpm·pH·압력도 추출
        :param include_tables: True면 조성/배합/조건 관련 표도 함께 표시
        :param source: sciencedirect 또는 springer. 비우면 전체
        :return: 논문별 [섹션] 문장 → 추출값 목록, 그리고 조성 표
        """
        docs = self._docs(doi, source)
        if not docs:
            return self._empty_msg()
        await self._status(__event_emitter__, f"{len(docs)}편에서 비율·조건 추출 중")
        rows = self._ratio_rows(docs, keyword, (scope or "methods").lower(), include_conditions)
        kws = _kw_list(keyword)
        out = [f"대상 {len(docs)}편 | 범위: {scope} | 키워드: {keyword or '(없음)'}"]
        for d in docs:
            drows = [r for r in rows if r["doc"] is d]
            tables = [t for t in d.get("tables", []) if _is_comp_table(t) and (not kws or _table_hits(t, kws))] \
                if include_tables else []
            if not drows and not tables:
                continue
            out.append(f"\n### {d.get('title', '')}\n({d.get('source')} | DOI: {d.get('doi')})")
            for r in drows[: self.valves.MAX_HITS_PER_DOC * 2]:
                vals = " | ".join(f"{k}: {', '.join(v)}" for k, v in r["values"].items())
                out.append(f"- [{r['section']}] {r['sentence']}\n  → **{vals}**")
            if len(drows) > self.valves.MAX_HITS_PER_DOC * 2:
                out.append(f"…외 {len(drows) - self.valves.MAX_HITS_PER_DOC * 2}문장 (CSV 저장으로 전체 확인)")
            for t in tables:
                out.append("\n" + _md_table(t))
        await self._status(__event_emitter__, f"추출 완료: 문장 {len(rows)}개", done=True)
        if len(out) == 1:
            out.append("\n비율·조건 값이 있는 문장이나 조성 표를 찾지 못했습니다. scope='all'로 넓히거나 keyword를 바꿔 보세요.")
        return _clip("\n".join(out), self.valves.MAX_CHARS)

    async def get_fulltext_tables(
        self,
        doi: str = "",
        keyword: str = "",
        composition_only: bool = False,
        source: str = "",
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        저장된 논문의 표를 마크다운 표로 보여줍니다. "Table 2 보여줘", "조성표만 모아줘", "표에서 OO 값 찾아줘"에 사용하세요.
        :param doi: 특정 논문만(쉼표로 여러 DOI). 비우면 전체
        :param keyword: (선택) 캡션·머리글·행에 이 단어가 있는 표/행만. 예: "Table 2", "tensile", "LiFePO4"
        :param composition_only: True면 조성/배합/조건 관련 표만
        :param source: sciencedirect 또는 springer. 비우면 전체
        :return: 논문별 표 (캡션, 머리글, 행, 각주)
        """
        docs = self._docs(doi, source)
        if not docs:
            return self._empty_msg()
        kws = _kw_list(keyword)
        out = []
        for d in docs:
            parts = []
            for t in d.get("tables", []):
                if composition_only and not _is_comp_table(t):
                    continue
                h = _table_hits(t, kws) if kws else _md_table(t)
                if h:
                    parts.append(h)
            if parts:
                out.append(f"### {d.get('title', '')}\n({d.get('source')} | DOI: {d.get('doi')})\n\n" + "\n\n".join(parts))
        if not out:
            return "조건에 맞는 표가 없습니다. (이미지로만 제공된 표는 텍스트로 추출되지 않습니다)"
        return _clip("\n\n---\n\n".join(out), self.valves.MAX_CHARS)

    async def export_fulltext_csv(
        self,
        kind: str = "ratios",
        doi: str = "",
        keyword: str = "",
        source: str = "",
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        저장된 본문에서 추출한 결과를 CSV로 저장합니다(엑셀에서 바로 열림). "비율 추출 결과 엑셀로 저장해줘", "표들 CSV로 내보내줘"에 사용하세요.
        :param kind: ratios=비율·조건 문장, methods=실험방법 문단, tables=표(표마다 CSV 1개 + 목록 파일)
        :param doi: 특정 논문만(쉼표로 여러 DOI). 비우면 전체
        :param keyword: (선택) 이 단어가 들어간 항목만
        :param source: sciencedirect 또는 springer. 비우면 전체
        :return: 저장된 파일 경로
        """
        docs = self._docs(doi, source)
        if not docs:
            return self._empty_msg()
        kind = (kind or "ratios").lower()
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        os.makedirs(self.valves.EXPORT_DIR, exist_ok=True)
        kws = _kw_list(keyword)

        if kind == "tables":
            folder = os.path.join(self.valves.EXPORT_DIR, f"tables_{stamp}")
            os.makedirs(folder, exist_ok=True)
            index = []
            for d in docs:
                for i, t in enumerate(d.get("tables", []), 1):
                    if kws and not _table_hits(t, kws):
                        continue
                    name = f"{_safe_name(d['doi'])}__{_safe_name(t.get('label') or f'table{i}')}.csv"
                    with open(os.path.join(folder, name), "w", newline="", encoding="utf-8-sig") as f:
                        w = csv.writer(f)
                        w.writerow([f"{t.get('label', '')} {t.get('caption', '')}".strip()])
                        for h in t.get("header") or []:
                            w.writerow(h)
                        for r in t.get("rows") or []:
                            w.writerow(r)
                        for fn in t.get("footnotes") or []:
                            w.writerow([fn])
                    index.append([d.get("source"), d.get("doi"), d.get("title"), t.get("label"), t.get("caption"),
                                  len(t.get("rows") or []), name])
            with open(os.path.join(folder, "_index.csv"), "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow(["source", "doi", "title", "table", "caption", "rows", "file"])
                w.writerows(index)
            return f"표 {len(index)}개를 저장했습니다: {folder} (목록: _index.csv)"

        path = os.path.join(self.valves.EXPORT_DIR, f"fulltext_{kind}_{stamp}.csv")
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            if kind == "methods":
                w.writerow(["source", "doi", "title", "section", "paragraph"])
                n = 0
                for d in docs:
                    for s in d.get("sections", []):
                        if s.get("type") != "methods":
                            continue
                        for p in s.get("paragraphs", []):
                            if not kws or _matches(p, kws):
                                w.writerow([d.get("source"), d.get("doi"), d.get("title"), s["title"], p])
                                n += 1
            else:
                rows = self._ratio_rows(docs, keyword, "methods", True)
                cats = [c for c, _ in VALUE_PATTERNS + CONDITION_PATTERNS]
                cats = list(dict.fromkeys(cats))
                w.writerow(["source", "doi", "title", "section", "sentence"] + cats)
                for r in rows:
                    d = r["doc"]
                    w.writerow([d.get("source"), d.get("doi"), d.get("title"), r["section"], r["sentence"]] +
                               ["; ".join(r["values"].get(c, [])) for c in cats])
                n = len(rows)
        return f"{n}행을 저장했습니다: {path}"
