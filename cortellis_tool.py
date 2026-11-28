"""
title: Cortellis Drug Search
author: local-user
description: Clarivate Cortellis API로 의약품 파이프라인(개발 단계, 적응증, 기전, 개발사) 검색, 상세 조회, 온톨로지 탐색, CSV 저장
version: 1.0.0
requirements: requests
"""

# ---------------------------------------------------------------------------
# Open WebUI > Workspace > Tools > (+) 에 이 파일 전체를 붙여넣고 저장하세요.
# Cortellis API는 유료 구독(Clarivate 계약) 계정 전용입니다.
# 저장 후 톱니바퀴(Valves)에서 CORTELLIS_USERNAME / CORTELLIS_PASSWORD 를 입력하세요.
# 인증 방식: HTTP Digest (requests.auth.HTTPDigestAuth)
# ---------------------------------------------------------------------------

import csv
import json
import os
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import quote

import requests
from pydantic import BaseModel, Field
from requests.auth import HTTPDigestAuth

BASE = "https://api.cortellis.com/api-ws/ws/rs"
DRUG_SEARCH_URL = BASE + "/drugs-v2/drug/search"
DRUG_DETAIL_URL = BASE + "/drugs-v2/drug/{drug_id}"
ONTOLOGY_URL = BASE + "/ontologies-v1/taxonomy/{category}/search/{term}"

PHASE_CODES = {
    "S": "Suspended", "DR": "Discovery", "CU": "Clinical (unknown phase)",
    "C1": "Phase 1", "C2": "Phase 2", "C3": "Phase 3", "PR": "Pre-registration",
    "R": "Registered", "L": "Launched", "OL": "Outlicensed",
    "NDR": "No development reported", "DX": "Discontinued", "W": "Withdrawn",
}


def _val(v: Any) -> str:
    """Cortellis JSON은 {"$": "값", "@id": ...} 형태가 많으므로 사람이 읽을 문자열로 변환."""
    if v is None:
        return ""
    if isinstance(v, (str, int, float)):
        return str(v)
    if isinstance(v, list):
        return "; ".join(x for x in (_val(i) for i in v) if x)
    if isinstance(v, dict):
        if "$" in v:
            return str(v["$"])
        # {"Indication": [...]} 처럼 한 겹 감싼 경우 안쪽 값을 사용
        inner = [x for x in (_val(i) for i in v.values()) if x]
        return "; ".join(inner)
    return str(v)


def _get(d: dict, *keys: str) -> str:
    """키 이름이 '@name' / 'name' / 'Name' 등으로 다를 수 있어 여러 후보를 순서대로 확인."""
    for k in keys:
        for cand in (k, "@" + k, k[0].upper() + k[1:], k[0].lower() + k[1:]):
            if cand in d and d[cand] not in (None, "", [], {}):
                return _val(d[cand])
    return ""


def _find_list(obj: Any, key: str) -> list:
    """응답 JSON 어디에 있든 key(예: 'Drug')에 해당하는 레코드 목록을 찾아 반환."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key:
                return v if isinstance(v, list) else [v]
        for v in obj.values():
            found = _find_list(v, key)
            if found:
                return found
    elif isinstance(obj, list):
        for v in obj:
            found = _find_list(v, key)
            if found:
                return found
    return []


class Tools:
    class Valves(BaseModel):
        CORTELLIS_USERNAME: str = Field(default="", description="Cortellis API 사용자 이름 (Clarivate 발급)")
        CORTELLIS_PASSWORD: str = Field(default="", description="Cortellis API 비밀번호")
        EXPORT_DIR: str = Field(
            default=os.path.join(os.path.expanduser("~"), "Documents", "cortellis_exports"),
            description="CSV 저장 폴더 (Open WebUI가 실행 중인 PC 기준)",
        )
        TIMEOUT: int = Field(default=30, description="API 요청 타임아웃(초)")

    def __init__(self):
        self.valves = self.Valves()
        self._last_results: list[dict] = []
        self._last_query: str = ""

    # ------------------------------------------------------------------ 내부 함수
    async def _status(self, emitter, msg: str, done: bool = False):
        if emitter:
            await emitter({"type": "status", "data": {"description": msg, "done": done}})

    def _ready(self) -> Optional[str]:
        if not (self.valves.CORTELLIS_USERNAME.strip() and self.valves.CORTELLIS_PASSWORD.strip()):
            return "오류: 도구 설정(Valves)에 CORTELLIS_USERNAME / CORTELLIS_PASSWORD가 입력되지 않았습니다."
        return None

    def _get_json(self, url: str, params: Optional[dict] = None) -> dict:
        resp = requests.get(
            url,
            params=params,
            auth=HTTPDigestAuth(self.valves.CORTELLIS_USERNAME.strip(), self.valves.CORTELLIS_PASSWORD.strip()),
            headers={"Accept": "application/json"},
            timeout=self.valves.TIMEOUT,
        )
        if resp.status_code != 200:
            hints = {
                401: "인증 실패(사용자 이름/비밀번호 확인, Digest 인증).",
                403: "계약 범위 밖의 API이거나 권한 없음.",
                404: "해당 ID/경로를 찾을 수 없음.",
                429: "호출 한도 초과.",
            }
            raise RuntimeError(f"HTTP {resp.status_code}: {hints.get(resp.status_code, '요청 실패')} | {resp.text[:300]}")
        try:
            return resp.json()
        except ValueError:
            raise RuntimeError("JSON이 아닌 응답을 받았습니다: " + resp.text[:300])

    @staticmethod
    def _parse_drug(d: dict) -> dict:
        phase = _get(d, "phaseHighest")
        return {
            "drug_id": _get(d, "id"),
            "name": _get(d, "name", "drugName"),
            "phase_highest": PHASE_CODES.get(phase, phase),
            "indications": _get(d, "indicationsPrimary", "IndicationsPrimary"),
            "actions": _get(d, "actionsPrimary", "ActionsPrimary"),
            "originator": _get(d, "companyOriginator", "CompanyOriginator"),
            "companies": _get(d, "companiesPrimary", "CompaniesPrimary"),
            "technologies": _get(d, "technologies", "Technologies"),
        }

    # ------------------------------------------------------------------ LLM이 호출하는 도구
    async def search_cortellis_drugs(
        self,
        drug_name: str = "",
        indication: str = "",
        company: str = "",
        action: str = "",
        phase: str = "",
        technology: str = "",
        country: str = "",
        raw_query: str = "",
        count: int = 10,
        offset: int = 0,
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        Cortellis에서 의약품 개발 파이프라인을 검색합니다. 신약 후보, 개발 단계, 적응증, 작용기전, 개발 회사 질문에 사용하세요.
        조건은 영어로 넣고, 여러 조건은 AND로 결합됩니다.
        :param drug_name: 약물 이름. 예: "semaglutide"
        :param indication: 적응증(질환). 예: "obesity", "non-small cell lung cancer"
        :param company: 개발 회사. 예: "Novo Nordisk"
        :param action: 작용기전/타깃. 예: "GLP-1 receptor agonist"
        :param phase: 최고 개발 단계 코드. DR=발굴, C1/C2/C3=임상1/2/3상, PR=허가신청, R=허가, L=출시, DX=중단
        :param technology: 기술/모달리티. 예: "Antibody", "Small molecule"
        :param country: 개발 국가 ID. 예: "US", "KR"
        :param raw_query: Cortellis 검색식을 직접 지정할 때만 사용(나머지 조건 무시)
        :param count: 화면에 보여줄 건수 (1~50, 기본 10)
        :param offset: 결과 시작 위치(페이지 넘김용)
        :return: 약물 ID, 이름, 최고 개발 단계, 적응증, 기전, 개발사 목록
        """
        err = self._ready()
        if err:
            return err

        if raw_query.strip():
            query = raw_query.strip()
        else:
            parts = []
            if drug_name:
                parts.append(f'drugNamesAll:"{drug_name}"')
            if indication:
                parts.append(f'indicationsPrimary:"{indication}"')
            if company:
                parts.append(f'companiesPrimary:"{company}"')
            if action:
                parts.append(f'actionsPrimary:"{action}"')
            if phase:
                parts.append(f"phaseHighest::{phase.strip().upper()}")
            if technology:
                parts.append(f'technologies:"{technology}"')
            if country:
                parts.append(f"LINKED(developmentStatusCountryId:{country.strip().upper()})")
            query = " AND ".join(parts) or "*"

        count = max(1, min(int(count), 50))
        offset = max(0, int(offset))
        await self._status(__event_emitter__, f"Cortellis 검색 중: {query}")
        try:
            data = self._get_json(
                DRUG_SEARCH_URL,
                {"query": query, "offset": offset, "hits": count, "filtersEnabled": "false", "fmt": "json"},
            )
        except Exception as e:
            await self._status(__event_emitter__, "검색 실패", done=True)
            return f"Cortellis API 호출 중 오류 발생: {e}"

        drugs = [self._parse_drug(d) for d in _find_list(data, "Drug") if isinstance(d, dict)][:count]
        total = _get(data.get("drugResultsOutput", {}) if isinstance(data, dict) else {}, "totalResults")
        self._last_results, self._last_query = drugs, query
        await self._status(__event_emitter__, f"{len(drugs)}건 조회 완료", done=True)

        if not drugs:
            return f"검색식 [{query}]에 해당하는 약물이 없습니다."

        lines = [f"검색식: `{query}`" + (f" | 전체 {total}건" if total else "")]
        for i, r in enumerate(drugs, offset + 1):
            lines.append(
                f"{i}. **{r['name']}** (ID: {r['drug_id']}) — 최고 단계: {r['phase_highest'] or '정보 없음'}\n"
                f"   - 적응증: {r['indications'] or '-'}\n"
                f"   - 기전: {r['actions'] or '-'}\n"
                f"   - 개발사: {r['originator'] or r['companies'] or '-'}"
            )
        return "\n\n".join(lines)

    async def get_cortellis_drug_detail(
        self,
        drug_id: str,
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        Cortellis 약물 ID로 상세 정보(개발 이력, 국가별 상태, 요약 등)를 조회합니다. 검색 결과 중 특정 약물을 자세히 알려달라고 할 때 사용하세요.
        :param drug_id: search_cortellis_drugs 결과의 약물 ID. 예: "12345"
        :return: 약물 상세 정보 요약(JSON 발췌)
        """
        err = self._ready()
        if err:
            return err
        await self._status(__event_emitter__, f"약물 상세 조회 중: {drug_id}")
        try:
            data = self._get_json(DRUG_DETAIL_URL.format(drug_id=quote(str(drug_id).strip())), {"fmt": "json"})
        except Exception as e:
            await self._status(__event_emitter__, "상세 조회 실패", done=True)
            return f"Cortellis API 호출 중 오류 발생: {e}"

        record = _find_list(data, "DrugRecordOutput") or [data]
        rec = record[0] if isinstance(record[0], dict) else data
        summary = self._parse_drug(rec)
        # 모델 컨텍스트가 넘치지 않도록 원본 JSON은 앞부분만 전달
        raw = json.dumps(rec, ensure_ascii=False)[:6000]
        await self._status(__event_emitter__, "상세 조회 완료", done=True)
        return (
            f"**{summary['name']}** (ID: {drug_id}) — 최고 단계: {summary['phase_highest']}\n"
            f"- 적응증: {summary['indications']}\n- 기전: {summary['actions']}\n"
            f"- 개발사: {summary['originator'] or summary['companies']}\n- 기술: {summary['technologies']}\n\n"
            f"원본 데이터(발췌, 6000자):\n```json\n{raw}\n```"
        )

    async def explore_cortellis_ontology(
        self,
        category: str,
        term: str,
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        Cortellis 표준 용어(온톨로지)를 찾습니다. 검색 결과가 0건일 때 정확한 적응증/기전/회사 표기를 확인하는 데 사용하세요.
        :param category: 분류. indication, action, company, drug_name, target, technology 중 하나
        :param term: 찾을 단어(영어). 예: "obesity"
        :return: 일치하는 표준 용어 목록(JSON 발췌)
        """
        err = self._ready()
        if err:
            return err
        category = category.strip().lower()
        allowed = {"indication", "action", "company", "drug_name", "target", "technology"}
        if category not in allowed:
            return f"category는 {', '.join(sorted(allowed))} 중 하나여야 합니다."
        await self._status(__event_emitter__, f"온톨로지 조회 중: {category}/{term}")
        try:
            data = self._get_json(
                ONTOLOGY_URL.format(category=category, term=quote(term.strip())),
                {"showDuplicates": 0, "hitSynonyms": 1, "fmt": "json"},
            )
        except Exception as e:
            await self._status(__event_emitter__, "온톨로지 조회 실패", done=True)
            return f"Cortellis API 호출 중 오류 발생: {e}"
        await self._status(__event_emitter__, "온톨로지 조회 완료", done=True)
        return "```json\n" + json.dumps(data, ensure_ascii=False, indent=1)[:5000] + "\n```"

    async def export_cortellis_csv(
        self,
        filename: str = "",
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]] = None,
    ) -> str:
        """
        가장 최근 Cortellis 약물 검색 결과를 CSV 파일로 저장합니다. 사용자가 파이프라인 결과 저장을 요청할 때 사용하세요.
        :param filename: 저장할 파일 이름(선택). 비우면 자동 생성
        :return: 저장된 파일 경로
        """
        if not self._last_results:
            return "저장할 검색 결과가 없습니다. 먼저 search_cortellis_drugs로 검색하세요."
        os.makedirs(self.valves.EXPORT_DIR, exist_ok=True)
        if not filename:
            safe_q = "".join(c if c.isalnum() else "_" for c in self._last_query)[:40]
            filename = f"cortellis_{datetime.now():%Y%m%d_%H%M%S}_{safe_q}.csv"
        if not filename.lower().endswith(".csv"):
            filename += ".csv"
        path = os.path.join(self.valves.EXPORT_DIR, os.path.basename(filename))
        fields = ["drug_id", "name", "phase_highest", "indications", "actions", "originator", "companies", "technologies"]
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=fields)
            w.writeheader()
            w.writerows(self._last_results)
        await self._status(__event_emitter__, "CSV 저장 완료", done=True)
        return f"{len(self._last_results)}건을 저장했습니다: {path}"
