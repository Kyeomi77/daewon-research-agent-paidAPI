"""
Open WebUI에 등록하기 전에 API 키·계정·본문 권한과 네트워크가 정상인지 확인하는 단독 테스트 스크립트.
ScienceDirect / SpringerLink / Cortellis 검색, 논문 본문 추출, 본문 분석(Full-Text Analyzer)을 지원합니다.
(sciencedirect_tool.py, springer_tool.py, cortellis_tool.py, fulltext_analyzer_tool.py 와 같은 폴더에 두세요)

사용법 (PowerShell):
  # ScienceDirect 검색 (+ 상위 3편 본문 다운로드)
  $env:ELSEVIER_API_KEY = "키"
  python test_api.py sciencedirect "sulfide solid electrolyte cathode" --date 2023-2026 --fulltext 3

  # ScienceDirect 특정 논문 본문 (실험방법만 / 키워드 검색)
  python test_api.py sciencedirect --doi 10.1016/j.jpowsour.2024.234567 --focus methods
  python test_api.py sciencedirect --doi 10.1016/j.jpowsour.2024.234567 --keyword "wt%, ratio"

  # SpringerLink 검색 (+ 본문), 특정 논문 본문
  $env:SPRINGER_API_KEY = "키"
  python test_api.py springer "epoxy composite curing" --fulltext 3
  python test_api.py springer --doi 10.1007/s10853-024-09999-1 --focus tables

  # 저장된 본문 분석
  python test_api.py analyze --list
  python test_api.py analyze --ratios                     # 처방·조성 비율 + 공정조건
  python test_api.py analyze --ratios --keyword binder
  python test_api.py analyze --search "annealing, temperature" --scope methods
  python test_api.py analyze --tables --composition
  python test_api.py analyze --export ratios              # ratios | methods | tables

  # Cortellis (검색어 = 적응증, --phase 로 개발 단계 지정)
  $env:CORTELLIS_USERNAME = "아이디"; $env:CORTELLIS_PASSWORD = "비밀번호"
  python test_api.py cortellis "obesity" --phase C3 --count 10 --csv obesity_p3.csv

환경 변수 FULLTEXT_DIR 로 본문 저장 폴더를 바꿀 수 있습니다 (기본: 문서\\fulltext_cache).
"""

import argparse
import asyncio
import os
import sys


async def printer(evt):  # Open WebUI의 상태 표시를 콘솔로 흉내
    print(f"[상태] {evt['data']['description']}")


def need(name: str) -> str:
    v = os.environ.get(name, "")
    if not v:
        sys.exit(f'환경 변수 {name}가 없습니다. PowerShell 예: $env:{name}="값"')
    return v


def apply_fulltext_dir(tool):
    if os.environ.get("FULLTEXT_DIR") and hasattr(tool.valves, "FULLTEXT_DIR"):
        tool.valves.FULLTEXT_DIR = os.environ["FULLTEXT_DIR"]


def line():
    print("\n" + "=" * 78)


async def run_sciencedirect(a):
    from sciencedirect_tool import Tools

    t = Tools()
    t.valves.ELSEVIER_API_KEY = need("ELSEVIER_API_KEY")
    t.valves.ELSEVIER_INSTTOKEN = os.environ.get("ELSEVIER_INSTTOKEN", "")
    apply_fulltext_dir(t)
    if a.doi:
        print(await t.get_sciencedirect_fulltext(a.doi, a.focus, a.keyword, a.refresh, __event_emitter__=printer))
        return
    if not a.query:
        sys.exit("검색어 또는 --doi 를 입력하세요.")
    print(await t.search_sciencedirect(a.query, a.count, 0, a.date, __event_emitter__=printer))
    if a.abstract and t._last_results and t._last_results[0]["doi"]:
        line()
        print(await t.get_abstract(t._last_results[0]["doi"], __event_emitter__=printer))
    if a.fulltext:
        line()
        print(await t.fetch_sciencedirect_fulltext_batch("", a.fulltext, __event_emitter__=printer))
        first = next((r["doi"] for r in t._last_results if r.get("doi")), "")
        if first:
            line()
            print(await t.get_sciencedirect_fulltext(first, a.focus, a.keyword, __event_emitter__=printer))
    if a.csv:
        t.valves.EXPORT_DIR = os.getcwd()
        print("\n" + await t.export_last_results_csv(a.csv, __event_emitter__=printer))


async def run_springer(a):
    from springer_tool import Tools

    t = Tools()
    t.valves.SPRINGER_API_KEY = os.environ.get("SPRINGER_API_KEY", "")
    t.valves.SPRINGER_TDM_URL = os.environ.get("SPRINGER_TDM_URL", "")
    t.valves.SPRINGER_TDM_API_KEY = os.environ.get("SPRINGER_TDM_API_KEY", "")
    t.valves.CONTACT_EMAIL = os.environ.get("TDM_CONTACT_EMAIL", "")
    apply_fulltext_dir(t)
    if a.doi:  # 본문 추출은 키 없이도 플랫폼 경로(구독 기관 IP)로 시도 가능
        print(await t.get_springer_fulltext(a.doi, a.focus, a.keyword, a.refresh, __event_emitter__=printer))
        return
    need("SPRINGER_API_KEY")
    if not a.query:
        sys.exit("검색어 또는 --doi 를 입력하세요.")
    print(await t.search_springer(a.query, a.count, 0, a.year, a.oa, __event_emitter__=printer))
    if a.abstract and t._last_results and t._last_results[0]["doi"]:
        line()
        print(await t.get_springer_abstract(t._last_results[0]["doi"], __event_emitter__=printer))
    if a.fulltext:
        line()
        print(await t.fetch_springer_fulltext_batch("", a.fulltext, __event_emitter__=printer))
        first = next((r["doi"] for r in t._last_results if r.get("doi")), "")
        if first:
            line()
            print(await t.get_springer_fulltext(first, a.focus, a.keyword, __event_emitter__=printer))
    if a.csv:
        t.valves.EXPORT_DIR = os.getcwd()
        print("\n" + await t.export_springer_csv(a.csv, __event_emitter__=printer))


async def run_analyze(a):
    from fulltext_analyzer_tool import Tools

    t = Tools()
    apply_fulltext_dir(t)
    t.valves.EXPORT_DIR = os.path.join(os.getcwd(), "fulltext_exports")
    did = False
    if a.list:
        print(await t.list_fulltext_corpus(a.source)); did = True
    if a.search:
        line(); print(await t.search_fulltext(a.search, a.match, a.scope, a.doi, a.source)); did = True
    if a.methods:
        line(); print(await t.get_methods(a.doi, a.keyword, a.source)); did = True
    if a.ratios:
        line(); print(await t.extract_formulation_ratios(a.doi, a.keyword, a.scope if a.scope != "all" else "methods",
                                                         True, True, a.source, __event_emitter__=printer)); did = True
    if a.tables:
        line(); print(await t.get_fulltext_tables(a.doi, a.keyword, a.composition, a.source)); did = True
    if a.export:
        line(); print(await t.export_fulltext_csv(a.export, a.doi, a.keyword, a.source)); did = True
    if not did:
        print(await t.list_fulltext_corpus(a.source))


async def run_cortellis(a):
    from cortellis_tool import Tools

    t = Tools()
    t.valves.CORTELLIS_USERNAME = need("CORTELLIS_USERNAME")
    t.valves.CORTELLIS_PASSWORD = need("CORTELLIS_PASSWORD")
    print(await t.search_cortellis_drugs(indication=a.query or "", phase=a.phase, count=a.count, __event_emitter__=printer))
    if a.abstract and t._last_results and t._last_results[0]["drug_id"]:
        line()
        print(await t.get_cortellis_drug_detail(t._last_results[0]["drug_id"], __event_emitter__=printer))
    if a.csv:
        t.valves.EXPORT_DIR = os.getcwd()
        print("\n" + await t.export_cortellis_csv(a.csv, __event_emitter__=printer))


async def main():
    p = argparse.ArgumentParser(description="논문/의약품 API 연결·본문 추출·본문 분석 테스트")
    p.add_argument("source", choices=["sciencedirect", "springer", "cortellis", "analyze"])
    p.add_argument("query", nargs="?", default="", help="영어 검색어 (Cortellis는 적응증)")
    p.add_argument("--count", type=int, default=5)
    p.add_argument("--date", default="", help='ScienceDirect 연도 범위, 예: "2023-2026"')
    p.add_argument("--year", default="", help='Springer 출판 연도, 예: "2025"')
    p.add_argument("--oa", action="store_true", help="Springer 오픈액세스만")
    p.add_argument("--phase", default="", help="Cortellis 최고 개발 단계 코드, 예: C3, L")
    p.add_argument("--abstract", action="store_true", help="첫 결과의 초록(Cortellis는 상세정보) 조회")
    p.add_argument("--csv", default="", help="검색 결과를 저장할 CSV 파일 이름")
    # 본문
    p.add_argument("--fulltext", type=int, default=0, help="검색 결과 상위 N편 본문 다운로드")
    p.add_argument("--doi", default="", help="특정 논문 본문 조회 (analyze에서는 대상 DOI 필터)")
    p.add_argument("--focus", default="overview", choices=["overview", "methods", "tables", "all"])
    p.add_argument("--keyword", default="", help="본문/분석에서 찾을 단어 (쉼표로 여러 개)")
    p.add_argument("--refresh", action="store_true", help="저장된 본문 무시하고 다시 다운로드")
    # 분석
    p.add_argument("--list", action="store_true", help="[analyze] 저장된 본문 목록")
    p.add_argument("--search", default="", help="[analyze] 본문 키워드 검색")
    p.add_argument("--match", default="any", choices=["any", "all"])
    p.add_argument("--scope", default="all", choices=["all", "methods", "results", "tables", "text"])
    p.add_argument("--methods", action="store_true", help="[analyze] 실험방법 섹션 전문")
    p.add_argument("--ratios", action="store_true", help="[analyze] 처방·조성 비율/공정조건 추출")
    p.add_argument("--tables", action="store_true", help="[analyze] 표 보기")
    p.add_argument("--composition", action="store_true", help="[analyze] 조성/배합 표만")
    p.add_argument("--export", default="", choices=["", "ratios", "methods", "tables"], help="[analyze] CSV 저장")
    p.add_argument("--from", dest="source_filter", default="", help="[analyze] sciencedirect 또는 springer만")
    a = p.parse_args()
    a.source, cmd = a.source_filter, a.source
    await {"sciencedirect": run_sciencedirect, "springer": run_springer,
           "cortellis": run_cortellis, "analyze": run_analyze}[cmd](a)


if __name__ == "__main__":
    asyncio.run(main())
