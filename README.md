# 논문 본문 분석 · 의약품 파이프라인 검색 로컬 구축 가이드
### ScienceDirect · SpringerLink · Cortellis × Open WebUI × Ollama (Windows 11)

이 구성의 **주목적은 구독 논문 본문 전체를 내려받아 실험방법·처방(조성)비율·표 내용을 검색하는 것**입니다.
채팅창에 "이 논문들 실험방법에서 바인더 비율이랑 건조 온도 뽑아줘"라고 입력하면,
로컬 LLM(Ollama)이 Open WebUI 도구를 호출해 ScienceDirect·SpringerLink에서 본문을 받아 로컬에 저장하고,
저장된 본문에서 해당 부분을 찾아 정리합니다. Cortellis 의약품 파이프라인 검색도 함께 들어 있습니다.

```
[사용자 프롬프트] → Open WebUI (localhost:8080) ── Ollama 모델 (qwen2.5, localhost:11434)
   │
   ├─ ① ScienceDirect Search ─ 검색 → 본문 추출 (Article API, view=FULL, XML)
   ├─ ② SpringerLink Search  ─ 검색 → 본문 추출 (TDM API → Open Access JATS → 플랫폼 HTML)
   │        │ (본문 1편 = JSON 1개, 섹션·문단·표 구조로 저장)
   │        ▼
   │   문서\fulltext_cache\*.json   ← 로컬 본문 저장소 (①②가 쓰고 ③이 읽음)
   │        ▲
   ├─ ③ Full-Text Analyzer   ─ 본문 검색 · 실험방법 · 처방/조성 비율 · 공정조건 · 표 · CSV 저장 (오프라인)
   └─ ④ Cortellis Drug Search ─ 의약품 파이프라인 · 개발 단계 · 적응증 · 기전 · 회사
```

## 제공 파일

| 파일 | 용도 |
|---|---|
| `sciencedirect_tool.py` | Open WebUI 도구 ① ScienceDirect: 검색, 초록, **본문 추출**, CSV |
| `springer_tool.py` | Open WebUI 도구 ② SpringerLink: 검색, 초록, **본문 추출**, CSV |
| `fulltext_analyzer_tool.py` | Open WebUI 도구 ③ Full-Text Analyzer: 저장된 본문 검색·추출 (키 불필요) |
| `cortellis_tool.py` | Open WebUI 도구 ④ Cortellis: 의약품 파이프라인 |
| `test_api.py` | WebUI 없이 검색·본문 추출·본문 분석을 먼저 검증하는 테스트 스크립트 |
| `setup_windows.ps1` | 사전 점검 → 도구 파일 복사·저장 폴더 생성 → 모델·Open WebUI 설치 → (선택) 키 저장·테스트 → 실행 |

## 도구별 함수

| 도구 | 함수 | 하는 일 |
|---|---|---|
| ① ScienceDirect | `search_sciencedirect` | 키워드 검색 (연도 범위, 페이지) |
| | `get_abstract` | DOI로 초록 |
| | **`get_sciencedirect_fulltext`** | DOI 1편 본문 다운로드·저장 후 `focus`(overview/methods/tables/all) 또는 `keyword`로 발췌 |
| | **`fetch_sciencedirect_fulltext_batch`** | 검색 결과(또는 DOI 목록) 여러 편 본문 일괄 다운로드 |
| | `export_last_results_csv` | 검색 결과 목록 CSV |
| ② SpringerLink | `search_springer` / `get_springer_abstract` / `export_springer_csv` | 검색·초록·CSV |
| | **`get_springer_fulltext`** | DOI 1편 본문 다운로드·저장 후 발췌 |
| | **`fetch_springer_fulltext_batch`** | 여러 편 본문 일괄 다운로드 |
| ③ Full-Text Analyzer | `list_fulltext_corpus` | 저장된 본문 목록 (접근 상태, 실험방법 섹션 수, 표 수) |
| | `search_fulltext` | 여러 논문 본문·표에서 키워드 검색 (any/all, 범위: 실험방법/결과/표) |
| | `get_methods` | 실험방법 섹션 전문 |
| | `extract_formulation_ratios` | **처방·조성 비율**(wt%, mol%, x:y:z, phr, 농도, 투입량)과 **공정조건**(온도, 시간, rpm, pH, 압력) 문장 + 조성/배합 표 |
| | `get_fulltext_tables` | 표를 마크다운 표로 (조성표만 / 키워드 행만) |
| | `export_fulltext_csv` | 비율·조건 / 실험방법 문단 / 표(표마다 CSV) 저장 |
| ④ Cortellis | `search_cortellis_drugs` / `get_cortellis_drug_detail` / `explore_cortellis_ontology` / `export_cortellis_csv` | 파이프라인 검색·상세·용어·CSV |

## 서비스별 접근 조건

| 항목 | ScienceDirect | SpringerLink | Cortellis |
|---|---|---|---|
| 제공처 | Elsevier | Springer Nature | Clarivate |
| 검색용 계정 | 무료 API 키 | 무료 API 키(Basic, 일일 한도) | **유료 구독 계약 필수** |
| **본문(구독 논문)** | 구독 기관 IP/VPN 또는 Insttoken + API 키 | ⓐ TDM API(기관 TDM 계약) ⓑ 오픈액세스는 무료 키 ⓒ 구독 기관 IP에서 플랫폼 다운로드 | 해당 없음 |
| 인증 | 헤더 `X-ELS-APIKey`, `X-ELS-Insttoken` | 쿼리 `api_key=` | HTTP Digest |
| 발급처 | dev.elsevier.com | dev.springernature.com / tdm@springernature.com | 소속 기관 Clarivate 담당자 |

---

## 1단계. 사전 준비

### 1-1. Python 3.11 설치
- python.org에서 **Python 3.11.x** Windows 설치 파일을 받아 설치, **"Add python.exe to PATH"** 체크.
- 확인: `py -3.11 --version` (Open WebUI는 3.11 기준. 3.12/3.13은 설치 실패 가능)

### 1-2. Ollama 설치
- ollama.com에서 Windows용 설치 → 백그라운드 서비스로 실행(트레이 아이콘).
- 확인: `ollama --version`, 브라우저 `http://localhost:11434` → "Ollama is running"

### 1-3. 모델 선택

본문 발췌는 한 번에 수천~1만 자가 모델에 들어가므로 **컨텍스트 길이**가 중요합니다.

| PC 사양 (GPU VRAM / RAM) | 권장 모델 | 비고 |
|---|---|---|
| VRAM 6~8GB 또는 RAM 16GB | `qwen2.5:7b`, `llama3.1:8b` | 도구 1~2개씩 사용, num_ctx 8192~16384 |
| VRAM 12~16GB | `qwen2.5:14b` | **본문 분석 권장 사양**, num_ctx 16384~32768 |
| VRAM 24GB 이상 | `qwen2.5:32b` | 여러 논문 비교·요약 품질 우수 |

```powershell
ollama pull qwen2.5:14b      # 또는 qwen2.5:7b
```

## 2단계. Open WebUI 설치 및 실행

### 방법 A. 자동 설치 스크립트 (권장)

받은 파일 6개를 한 폴더에 두고 PowerShell에서 그 폴더로 이동해 실행합니다.

```powershell
# 기본 설치 + 실행
powershell -ExecutionPolicy Bypass -File .\setup_windows.ps1

# 14B 모델 + 키 입력 + 검색·본문·분석 테스트 후 실행 (구독 기관 네트워크에서)
powershell -ExecutionPolicy Bypass -File .\setup_windows.ps1 -Model qwen2.5:14b -SetKeys -RunTests

# 다음부터는 실행만
powershell -ExecutionPolicy Bypass -File .\setup_windows.ps1 -SkipInstall
```

| 옵션 | 설명 |
|---|---|
| `-Model` | 내려받을 Ollama 모델 (기본 `qwen2.5:7b`) |
| `-SetKeys` | Elsevier 키·Insttoken, Springer 키·TDM 주소·TDM 키·연락처, Cortellis 계정을 입력받아 사용자 환경 변수로 저장 |
| `-RunTests` | 키가 있는 서비스만 골라 검색 + 본문 1편 다운로드 + 비율 추출 테스트 |
| `-SkipInstall` | 모델 다운로드·패키지 설치 생략 |
| `-NoServe` | 설치·테스트만 하고 Open WebUI는 실행하지 않음 |
| `-Port` | Open WebUI 포트 (기본 8080) |

스크립트가 하는 일:
1. Ollama, Python 3.11 설치 여부 점검
2. `%USERPROFILE%\openwebui\tools`에 도구 파일 5개 복사, `문서`에 `fulltext_cache`(본문 저장소)와 결과 폴더 4개 생성
3. 모델 다운로드, 가상환경 생성, `open-webui`·`requests`·`beautifulsoup4` 설치
4. (선택) 키 저장, 테스트
5. Open WebUI에서 할 일 안내 후 실행

> `-SetKeys`로 저장한 환경 변수는 **테스트용**입니다. Open WebUI 안의 도구는 환경 변수를 읽지 않으므로
> 5단계에서 각 도구의 Valves에 같은 값을 따로 입력해야 합니다.

### 방법 B. 수동 설치

```powershell
mkdir $env:USERPROFILE\openwebui; cd $env:USERPROFILE\openwebui
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1        # 실행 정책 오류 시: Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
pip install open-webui requests beautifulsoup4
open-webui serve
```

- `http://localhost:8080` 접속 → 첫 계정이 관리자 계정.
- 모델 목록에 Ollama 모델이 보이면 연결 성공. 안 보이면 **관리자 패널 > 설정 > 연결**에서 `http://127.0.0.1:11434` 지정.

## 3단계. API 키·계정 준비

필요한 서비스만 준비하면 됩니다.

### 3-1. Elsevier (ScienceDirect)
1. **dev.elsevier.com** → 로그인 → **My API Key → Create API Key** (Website: `http://localhost`).
2. **본문을 받으려면** 아래 중 하나가 필요합니다.
   - 소속 기관이 ScienceDirect를 구독하고, PC가 **기관 네트워크(교내·사내망 또는 기관 VPN)** 에 연결되어 있을 것
   - 또는 기관 도서관/Elsevier에 요청해 받은 **Insttoken** (기관 밖에서도 본문 수신)
3. 본문 TDM은 반드시 API로만 합니다. ScienceDirect 웹페이지를 크롤링하면 기관 접속이 차단될 수 있습니다.

### 3-2. Springer Nature (SpringerLink)
1. **dev.springernature.com** → 애플리케이션 생성 → API 키 발급 (검색·초록·오픈액세스 본문용).
2. 구독 논문 본문은 아래 경로를 **순서대로 자동 시도**합니다.

| 순서 | 경로 | 필요 조건 | Valves |
|---|---|---|---|
| ⓐ | TDM Full Text API (JATS XML, 분당 최대 150회) | 기관의 Springer Nature **TDM 계약** (tdm@springernature.com 문의). 계약 시 받은 주소·키 | `SPRINGER_TDM_URL`, `SPRINGER_TDM_API_KEY` |
| ⓑ | Open Access JATS | 무료 키 (오픈액세스 논문만) | `SPRINGER_API_KEY` |
| ⓒ | 플랫폼 다운로드 (link.springer.com / nature.com 논문·표 페이지) | **구독 기관 IP/VPN** | `ALLOW_PLATFORM_DOWNLOAD`(기본 켜짐), `CONTACT_EMAIL` |

- ⓒ는 Springer Nature TDM 정책(구독 콘텐츠의 비상업적 연구용 TDM 허용, **초당 1회 이하**)에 맞춰 1.1초 간격으로 요청합니다.
  표는 별도 페이지(`/tables/n`)에 있어 표 수만큼 추가 요청이 생깁니다(`MAX_TABLE_PAGES`로 제한).
- 받은 본문은 PC 내부에만 보관하고 프로젝트가 끝나면 삭제하라는 것이 정책 조건입니다.

### 3-3. Cortellis
- 유료 구독 전용. Clarivate 담당자 또는 사내 관리자에게 **API 사용자 이름/비밀번호**(웹 로그인과 별개일 수 있음)를 요청합니다.

## 4단계. 단독 테스트 (권장)

도구 파일과 `test_api.py`가 있는 폴더(자동 설치 시 `%USERPROFILE%\openwebui\tools`)에서 가상환경을 켠 뒤 실행합니다.
**본문 테스트는 구독 기관 네트워크에서** 하세요.

```powershell
# ① ScienceDirect: 검색 + 상위 3편 본문 다운로드
$env:ELSEVIER_API_KEY = "키"
python test_api.py sciencedirect "sulfide solid electrolyte cathode" --date 2023-2026 --fulltext 3

# ① 특정 논문 본문: 실험방법 / 표 / 키워드
python test_api.py sciencedirect --doi 10.1016/j.jpowsour.2024.234567 --focus methods
python test_api.py sciencedirect --doi 10.1016/j.jpowsour.2024.234567 --keyword "wt%, ratio, binder"

# ② SpringerLink
$env:SPRINGER_API_KEY = "키"
python test_api.py springer "epoxy composite curing" --fulltext 3
python test_api.py springer --doi 10.1007/s10853-024-09999-1 --focus tables

# ③ 저장된 본문 분석
python test_api.py analyze --list
python test_api.py analyze --ratios                          # 처방·조성 비율 + 공정조건 + 조성표
python test_api.py analyze --ratios --keyword "PVDF, binder"
python test_api.py analyze --search "annealing, temperature" --match all --scope methods
python test_api.py analyze --tables --composition
python test_api.py analyze --export ratios                   # ratios | methods | tables

# ④ Cortellis
$env:CORTELLIS_USERNAME = "아이디"; $env:CORTELLIS_PASSWORD = "비밀번호"
python test_api.py cortellis "obesity" --phase C3 --count 10 --abstract --csv obesity.csv
```

본문 다운로드 결과 표의 **결과** 열이 `본문 전체`이면 성공, `초록만(본문 권한 없음)`이면 네트워크/토큰 권한을 확인하세요.

## 5단계. Open WebUI에 도구 등록 (4개)

**작업 공간 > 도구 > +** 에서 하나씩: 기존 예시 코드를 지우고 파일 전체를 붙여넣고 저장 → **톱니바퀴(Valves)** 입력.
(파일 머리의 `requirements:` 줄 덕분에 `beautifulsoup4`가 없으면 Open WebUI가 저장 시 자동 설치를 시도합니다.)

| 도구 이름 | 파일 | 주요 Valves |
|---|---|---|
| ScienceDirect Search | `sciencedirect_tool.py` | `ELSEVIER_API_KEY`, (선택) `ELSEVIER_INSTTOKEN`, `FULLTEXT_DIR`, `MAX_CHARS`, `SAVE_RAW` |
| SpringerLink Search | `springer_tool.py` | `SPRINGER_API_KEY`, (선택) `SPRINGER_TDM_URL`·`SPRINGER_TDM_API_KEY`, `ALLOW_PLATFORM_DOWNLOAD`, `CONTACT_EMAIL`, `MAX_TABLE_PAGES`, `FULLTEXT_DIR` |
| Full-Text Analyzer | `fulltext_analyzer_tool.py` | `FULLTEXT_DIR`, `EXPORT_DIR`, `MAX_CHARS`, `MAX_HITS_PER_DOC` |
| Cortellis Drug Search | `cortellis_tool.py` | `CORTELLIS_USERNAME`, `CORTELLIS_PASSWORD`, `EXPORT_DIR` |

- **`FULLTEXT_DIR`은 ①②③이 같아야 합니다.** 기본값(`문서\fulltext_cache`)을 그대로 두면 됩니다.
- `MAX_CHARS`(기본 12000자)는 한 번에 모델에 넘기는 본문 양입니다. 모델의 num_ctx가 작으면 6000 정도로 낮추세요.
- `SAVE_RAW`를 켜면 원본 XML/HTML도 함께 저장되어, 추출이 이상할 때 원문과 비교할 수 있습니다.

## 6단계. 모델 설정

**작업 공간 > 모델 > +** 로 용도별 모델을 나눠 만들면 도구 선택이 정확해집니다.

| 모델 이름(예) | 기본 모델 | 도구 | 용도 |
|---|---|---|---|
| 논문 본문 분석 | `qwen2.5:14b` | ① + ② + ③ | 논문 검색, 본문 추출, 실험방법·비율·표 검색 |
| 파이프라인 분석 | `qwen2.5:7b` 이상 | ④ | 의약품 파이프라인 |

공통 고급 파라미터:
- **Function Calling: Native** (잘 안 되면 Default로 바꿔 비교)
- **컨텍스트 길이(num_ctx): 16384 이상**. Ollama 기본값(2048~4096)이면 본문이 잘려 모델이 내용을 못 봅니다.
- Temperature: 0.1~0.3 (수치 인용 정확도)

**"논문 본문 분석" 시스템 프롬프트 예시:**

```
너는 재료·화학 분야 연구 논문 본문 분석 비서다.
[작업 순서]
1. 논문을 찾을 때: search_sciencedirect / search_springer (출처 언급 없으면 둘 다)
2. 실험방법·처방·조성비·공정조건·표를 물으면 본문이 필요하다:
   - 한 편이면 get_sciencedirect_fulltext / get_springer_fulltext (DOI가 10.1016으로 시작하면 ScienceDirect, 10.1007·10.1038이면 Springer)
   - 여러 편이면 먼저 fetch_sciencedirect_fulltext_batch / fetch_springer_fulltext_batch로 본문을 받은 뒤
     Full-Text Analyzer 도구(search_fulltext, get_methods, extract_formulation_ratios, get_fulltext_tables)로 검색한다
3. "처방비율, 배합비, 조성, wt%, 몰비, 혼합비, 실험조건" 질문 → extract_formulation_ratios
4. "표, Table" 질문 → get_fulltext_tables, "실험방법, 제조 절차" → get_methods
5. 저장 요청 → export_fulltext_csv (kind=ratios|methods|tables)
[규칙]
- 한국어 질문은 영어 학술 용어로 바꿔 keyword에 넣는다 (예: 바인더→binder, 소성→calcination, 열처리→annealing, 경화→curing).
- 수치·단위·물질명은 도구 결과의 원문 그대로 인용하고, 어느 논문 어느 섹션/표인지 함께 적는다.
- 도구 결과에 없는 수치나 논문을 절대 지어내지 않는다. 결과가 '초록만'이면 본문 권한이 없다고 알린다.
- 여러 논문을 비교할 때는 논문별로 표 형태로 정리한다.
- 답변은 한국어로 한다.
```

**"파이프라인 분석" 시스템 프롬프트 예시:**

```
너는 의약품 파이프라인 검색 비서다.
- 신약·후보물질·임상 단계·적응증·작용기전·개발사 질문 → search_cortellis_drugs
- 결과가 0건이면 explore_cortellis_ontology로 표준 용어를 찾아 다시 검색한다.
- 임상 단계는 코드로 바꾼다: 1상=C1, 2상=C2, 3상=C3, 허가신청=PR, 허가=R, 출시=L, 중단=DX.
- 도구 결과에 없는 약물·회사를 지어내지 않는다. 답변은 한국어로 한다.
```

## 7단계. 채팅에서 사용

### 본문 추출 → 실험방법·처방비율·표 검색 (주요 사용법)

```
ScienceDirect와 Springer에서 'silicon anode binder' 2023년 이후 논문을 각각 5편 찾아줘.
방금 찾은 논문들 본문을 모두 받아줘.
받아둔 논문 목록 보여줘.
각 논문 실험방법에서 활물질:도전재:바인더 비율이랑 건조 온도·시간을 논문별 표로 정리해 줘.
바인더로 CMC나 PAA를 쓴 논문만 골라서 해당 문장 보여줘.
조성표(composition, formulation)만 모아서 보여줘.
비율 추출 결과를 CSV로 저장해 줘.
```

```
10.1016/j.jpowsour.2024.234567 논문의 실험방법 섹션을 정리해 줘.
이 논문 Table 2 내용 보여줘.
10.1007/s10853-024-09999-1 논문에서 경화 조건(curing)과 충진제 함량(phr) 찾아줘.
```

### 그 밖의 사용

```
Springer에서 2025년에 나온 perovskite solar cell stability 오픈액세스 논문 5편 찾아줘.
1번 논문 초록 요약해 줘.
비만(obesity) 적응증으로 임상 3상 이상인 GLP-1 계열 약물을 Cortellis에서 찾아줘.
```

### 검색식·키워드 팁
- ScienceDirect 검색: `"solid electrolyte" AND sulfide`, `TITLE("thermal runaway")`
- Springer 검색: `title:"thermal runaway"`, `keyword:"battery"`, `year:2025`, `openaccess:true`
- 본문 keyword: 쉼표로 여러 개(`"binder, PVDF, CMC"`), 단위 포함 가능(`"wt%"`, `"°C"`), 약어·동의어를 함께 넣으면 누락이 줄어듭니다.
- Cortellis(`raw_query`): `indicationsPrimary:"Obesity" AND phaseHighest::C3`

---

## 본문 추출·분석 동작 방식

### 저장 형식
논문 1편 = `fulltext_cache\{출처}__{DOI}.json` 1개. 한 번 받은 본문은 다시 받지 않고 재사용합니다(`refresh`로 강제 갱신).
본문 권한이 없어서 초록만 받은 논문은 다음 요청 때 다시 본문을 시도합니다.

```json
{ "source": "sciencedirect", "doi": "...", "title": "...", "access": "full | partial | abstract",
  "sections": [ {"title": "2.1 Slurry preparation", "type": "methods", "level": 2, "paragraphs": ["..."]} ],
  "tables":   [ {"label": "Table 1", "caption": "Composition of ...", "header": [["Sample","NCM (wt%)"]], "rows": [["S1","90"]], "footnotes": ["..."]} ] }
```

### 섹션 분류 (실험방법 찾기)
섹션 제목으로 자동 분류하며, 하위 섹션은 상위 분류를 이어받습니다.

| 분류 | 제목에 포함된 단어 (예) |
|---|---|
| 실험방법 | method, experimental, materials, preparation, synthesis, fabrication, procedure, formulation, protocol, sample, characterization, measurement, test |
| 결과 / 고찰 | result / discussion |
| 서론 / 결론 | introduction, background / conclusion, summary |
| 부록·참고 (검색 제외) | references, acknowledgements, funding, declaration, supplementary … |

JATS의 `sec-type="materials|methods"` 속성이 있으면 그것을 우선합니다.

### 처방·조성 비율 / 공정조건 추출 규칙 (`extract_formulation_ratios`)

| 분류 | 인식 예 |
|---|---|
| 조성비(%) | `10 wt%`, `2 wt.%`, `5 mol%`, `30 vol%`, `5% (w/w)`, `1–3 wt%` |
| 혼합비(x:y) | `90:5:5`, `1:1 (v/v)` — 2항 비율은 문장에 ratio·mass·molar·v/v 등이 있을 때만 (시각 `10:30` 같은 오탐 제외) |
| phr | `30 phr` |
| 농도 | `1 M`, `0.5 mol/L`, `2 mg/mL`, `100 ppm` |
| 투입량 | `5 g`, `20 mL`, `2 mmol` |
| 비율 표현 | `weight ratio of 90:5:5`, `water-to-cement ratio was 0.45` |
| 공정조건 | 온도 `120 °C`, 시간 `12 h`·`30 min`, 회전 `2000 rpm`, `pH 7`, 압력 `5 MPa` |

캡션·머리글에 composition, formulation, recipe, ratio, mix proportion, wt%, content, dosage 등이 있는 표는 **조성표**로 판단해 함께 보여줍니다.
분야별 용어가 더 필요하면 `fulltext_analyzer_tool.py`의 `VALUE_PATTERNS`, `CONDITION_PATTERNS`, `COMP_TABLE_WORDS`에 추가하세요.

### 한계
- **이미지로만 제공된 표**와 그림 속 수치는 추출되지 않습니다(표 목록에 "이미지 표일 수 있음"으로 표시).
- 수식(MathML)은 텍스트로 풀어지며, 위·아래 첨자가 붙어 보일 수 있습니다(`Li6PS5Cl`, `10-3`).
- 규칙 기반 추출이므로 문장이 특이하면 빠질 수 있습니다. 중요한 수치는 `search_fulltext`로 원문을 함께 확인하세요.
- 오래된 논문 일부는 구조 없는 평문만 제공되어, 번호 제목(`2.1 Materials`)으로 섹션을 추정합니다.

## 데이터 접근 범위·이용 조건 (중요)

| 항목 | ScienceDirect (개인 IP) | ScienceDirect (기관 IP/Insttoken) | SpringerLink (무료 키) | SpringerLink (기관 IP / TDM 계약) | Cortellis |
|---|---|---|---|---|---|
| 메타데이터·초록 | 가능 | 가능 | 가능 | 가능 | - |
| 본문·표 | 오픈액세스 위주 | 구독 범위 내 | 오픈액세스만 | 구독 범위 내 | - |
| 약물·파이프라인 | - | - | - | - | 계약 모듈 범위 내 |

- **비상업적 연구 목적**의 TDM에 한해 사용하세요. 상업적 이용은 별도 계약이 필요합니다.
- 받은 본문(`fulltext_cache`)과 추출 결과는 **외부 공유·재배포 금지**, 내부 PC에만 보관하고 과제 종료 후 삭제하세요.
- 대량 다운로드는 한도를 넘거나 기관 접속이 차단될 수 있으니 배치당 20편 이하, 필요한 논문만 받으세요.
- Cortellis 데이터는 사내 라이선스 데이터이므로 외부에 공유하지 마세요. 응답 필드명이 계약 버전에 따라 다를 수 있어,
  빈 칸이 많으면 `get_cortellis_drug_detail`의 원본 JSON을 보고 `_parse_drug` 키 이름을 맞춰 주세요.

## 문제 해결

| 증상 | 원인 / 조치 |
|---|---|
| 본문 결과가 `초록만(본문 권한 없음)` | 기관 네트워크/VPN 연결 확인, ScienceDirect는 Insttoken, Springer는 TDM 계약 또는 기관 IP. 해당 저널이 기관 구독 범위인지 확인 |
| ScienceDirect `FULL 요청 거부 → HTTP 401/403` | 기관 IP가 아님, 또는 API 키가 기관 계정과 연결되지 않음 → 기관 도서관에 API/Insttoken 문의 |
| Springer 본문이 `본문 일부` | 플랫폼 페이지에 미리보기만 노출됨(구독 범위 밖) 또는 HTML 구조 변경 → `SAVE_RAW` 켜고 원본 HTML 확인 |
| Springer 표가 0개 | 표가 이미지이거나 표 페이지 구조 변경. `MAX_TABLE_PAGES`가 0인지 확인 |
| Springer 다운로드가 느림 | 정상. TDM 정책상 초당 1회 제한(표 많은 논문은 수십 초) |
| `No module named 'bs4'` | Open WebUI 가상환경에서 `pip install beautifulsoup4` 후 Open WebUI 재시작 |
| 분석 도구가 "저장된 본문이 없습니다" | 먼저 `fetch_*_fulltext_batch`/`get_*_fulltext` 실행, ①②③의 `FULLTEXT_DIR`이 같은지 확인 |
| 실험방법 섹션 0개 | 섹션 제목이 특이함(예: "Sample design") → `search_fulltext`로 검색하거나 `SECTION_RULES`에 단어 추가 |
| 모델이 본문 내용을 엉뚱하게 요약 | num_ctx 16384 이상으로 올림, `MAX_CHARS` 낮춤, keyword로 범위를 좁혀 질문, 14B 이상 모델 |
| 모델이 도구를 안 쓰고 답을 지어냄 | Function Calling Native/Default 전환, 시스템 프롬프트 적용, 채팅에서 도구 체크 확인 |
| `HTTP 429` (공통) | 호출 한도 초과 → 시간을 두고 재시도 |
| Springer 검색 `HTTP 401/403` | 키 오타 또는 Meta API 미허용 플랜 → 도구가 Open Access로 자동 재시도 |
| Cortellis `HTTP 401` / 결과 0건 | API 전용 계정 확인 / 온톨로지로 표준 용어 확인 후 재검색 |
| 스크립트 "실행할 수 없습니다" | `powershell -ExecutionPolicy Bypass -File .\setup_windows.ps1` 형태로 실행 |
| `-RunTests`에서 "환경 변수 없음" | `-SetKeys`를 같이 주거나, 키 저장 후 새 PowerShell 창에서 실행 |
| Valves에 키를 넣었는데 "키가 입력되지 않았습니다" | 톱니바퀴에서 저장했는지 확인. 환경 변수(`-SetKeys`)는 WebUI 도구에 적용되지 않음 |
| CSV 한글 깨짐 | `utf-8-sig`로 저장하므로 엑셀에서 바로 열면 정상 |
| `pip install open-webui` 실패 | Python 3.11 확인, 가상환경 새로 생성 |

## 원본 가이드 대비 변경 이력

- **ScienceDirect 원본 코드 수정**: API 주소(`elsevier.com` → `api.elsevier.com/content/search/sciencedirect`), DOI 링크 슬래시 누락, 저자 리스트·0건 처리, GET 실패 시 PUT(v2) 재시도.
- **SpringerLink·Cortellis 도구 추가**: Meta/Open Access 검색, Cortellis Drugs v2(Digest 인증)·온톨로지.
- **본문 추출·분석 추가 (이번 버전)**: ScienceDirect `view=FULL` XML / Springer TDM·OA JATS·플랫폼 HTML 본문 추출, 섹션·표 구조화 저장, Full-Text Analyzer(실험방법·처방/조성 비율·공정조건·표 검색, CSV 저장), 테스트 스크립트 `--fulltext`/`--doi`/`analyze`, 설치 스크립트 본문 저장소·bs4·본문 테스트.
