# SPARQL 대사와 조회 패널 (DEC-H76)

2026-12-07 · 8874 격리 시연 데이터(원장 v1–v23)로 측정 · 원장·DB·원본·T-Box·예산·모델 전송 범위 변경 없음

## 왜 추가했나

설계 기준(ARCHITECTURE_BASELINE T10, IMPLEMENTATION_TASKS T10)은 OWL 의미·SHACL 제약·SPARQL 조회·Domain 계산을 서로 대체하지 않는 별도 역할로 두고, T10 완료 증거로 "실제 SPARQL 결과와 PostgreSQL/RDF/Neo4j 결과·버전·근거 대조"를 요구한다. 이전까지 SPARQL은 SHACL-SPARQL 제약과 BOM 74행 개수 테스트(`tests/test_bom_projection.py`)에만 쓰였고, 서비스 안에서 세 저장소를 SPARQL로 대조하는 검사는 없었다.

답변 숫자는 계속 PostgreSQL 원장에서 Domain Service가 계산한다. SPARQL은 투영 검증과 읽기 전용 조회에만 쓰며, 계산 경로를 둘로 만들지 않는다.

## 무엇을 바꿨나

| 영역 | 내용 |
|---|---|
| `service/sparql_checks.py` | 투영 때 저장한 버전별 N-Triples(`service_snapshots.rdf_turtle`)와 T-Box를 rdflib로 읽어 SPARQL 1.1로 센다. 대사 7항목: 객체 수, 객체 ID, 관계 수, 클래스별 객체 수, 술어별 관계 수, 끝점이 없는 관계, 근거 재현(rdf:Statement)만 있고 트리플이 없는 관계. 원장 쪽은 payload를, Neo4j 쪽은 기존 `read_projection` 결과를 Python에서 따로 센다. |
| 정해 둔 조회 5개 | 선택 객체의 직접 관계, 선택 객체의 클래스 계층(`rdfs:subClassOf*`), BOM 라인 → 원문 행·적용, LOT → 장착 보드 → 출하·도착, 승인 기록이 없는 문서 버전(`FILTER NOT EXISTS`). 필요한 용어가 T-Box에 없으면 실행하지 않고 "사용 불가"로 표시한다. |
| `GET /api/mks2/sparql/reconcile` | 현재 버전의 대사 결과와 조회 목록. 읽기 전용이며 재투영·쓰기 없음. 투영이 READY가 아니면 `NOT_RUN`. |
| `GET /api/mks2/sparql/query?name=&entity=` | 목록의 조회만 실행한다. 자유 질의문은 받지 않는다. 객체 ID는 질의문에 붙이지 않고 `initBindings` 값으로만 넘기며, 스냅숏에 없는 ID는 422로 거절한다. 결과는 최대 50행. |
| `OntologyProjector.resolve_class/resolve_predicate` | 원장 유형·술어를 투영과 같은 adapter로 T-Box 용어에 대응시키는 공개 메서드. API가 투영기 내부 속성을 직접 쓰지 않게 했다. |
| `LedgerReader.read(include_rdf=True)` | SPARQL API만 저장된 N-Triples를 받는다. 다른 화면 응답에는 들어가지 않는다. |
| 프로젝트 그래프 | 왼쪽 아래 "논리 검사" 밑에 "SPARQL 대사" 패널. 원장 / RDF(SPARQL) / Neo4j 세 칸 대조표, 조회 버튼, 결과 표(객체를 누르면 그래프에서 선택), 실제로 실행한 질의문 보기. |
| `dev/measure_sparql.py` | 아래 평가를 다시 재는 측정기. 집계 수치만 출력한다. |

응답에는 객체 ID·스키마 용어 이름·개수만 담는다. 속성 값·근거 본문·저장된 N-Triples는 서버 밖으로 나가지 않는다. 결과는 표시만 하며 그래프 READY, 수량, 답변, 승인에 쓰지 않는다.

## 성능 평가

비교한 검사:

- **T** 총 개수만 비교(객체 수·관계 수가 원장·RDF·Neo4j에서 같은지)
- **S** SPARQL 대사 전체(위 7항목) ← 이번 구현

모의 오류는 최신 snapshot(v23, 객체 327 · 관계 696)의 메모리 복사본에 하나씩 넣었다(seed 7). 대사 결과가 `MISMATCH`면 "탐지"로 셌다.

| 모의 오류 | 사례 | T 총 개수만 | S SPARQL 대사 |
|---|---|---|---|
| R1 관계 트리플이 빠지고 근거 재현만 남음 (술어별 1건) | 48 | 0 (0%) | **48 (100%)** |
| R2 객체 하나가 RDF에서 빠짐 | 40 | 40 (100%) | **40 (100%)** |
| R3 객체 클래스가 바뀜 | 40 | 0 (0%) | **40 (100%)** |
| R4 관계가 다른 객체를 가리킴 (근거 재현은 그대로) | 40 | 0 (0%) | **40 (100%)** |
| R5 Neo4j에서 관계 하나가 빠짐 | 40 | 40 (100%) | **40 (100%)** |
| 합계 | 208 | 80 (38.5%) | **208 (100%)** |

- 총 개수가 같아도 내용이 어긋난 경우(R1·R3·R4)는 T가 놓친다. 클래스별·술어별 개수와 트리플–근거 재현 대조가 이를 잡는다.
- 모의 오류는 이 검사가 보는 성질을 겨냥해 만든 것이라 100%는 상한에 가까운 값이다. 원장 자체가 틀렸고 RDF·Neo4j도 똑같이 틀린 경우는 이 대사로 잡을 수 없고 업무 규칙이 필요하다.

### 깨끗한 원장 (v1–v23)

| 항목 | 결과 |
|---|---|
| 원장 ↔ RDF | 23 / 23 버전 일치 |
| Neo4j | v23 일치(객체 327 · 관계 696 · 클래스 33종 · 술어 48종). v1–v22는 투영이 이전 T-Box 판(v1.3)이라 `read_projection`이 `PROJECTION_SCHEMA_MISMATCH`로 읽기를 거절해 `PARTIAL`이다. DEC-H71대로 최신 버전만 v1.4로 다시 검사하는 정책에 따른 결과다. |
| 끝점이 없는 관계 / 트리플이 없는 근거 재현 | 0 / 0 |

### 비용

| 단계 | 중앙값 | 최대 |
|---|---|---|
| 저장된 RDF 읽기(버전당 1회, 메모리 캐시) | 89ms | 170ms |
| 대사(SPARQL 8개 + Neo4j 대조) | 136ms | 245ms |
| 정해 둔 조회 1회 (v23) | 4–38ms | |

질문마다 돌지 않고 프로젝트 그래프를 열 때 버전당 한 번 돈다. 모델 호출은 없다.

## 검증

| 구분 | 결과 |
|---|---|
| Python 전체 (일회용 PostgreSQL 17 컨테이너, 끝난 뒤 삭제) | 542 passed, 13 skipped. `tests/test_sparql_checks.py` 8개(일치·Neo4j 미확인·누락/재현만 남음/Neo4j 누락 탐지·조회 결과·용어 없음·ID 주입 거절·읽을 수 없는 RDF·SELECT 전용), API 경계 테스트(인증 없음 401, 투영 전 `NOT_RUN`/409, 불일치 보고, 사용 불가 409, 없는 ID 422, 없는 조회 404, N-Triples 미노출) |
| Node `node --test tests/*.mjs` | 261 pass (`tests/test_sparql_panel.mjs` 추가) |
| 8874 | 초기화 없이 앱만 재시작(`reset_demo.py restart`, `DEMO_MODEL=off`). 조회자 계정에서 패널 "원장·RDF·Neo4j 일치", v23 · RDF 트리플 6,469 · SPARQL 8개 · 274ms. LOT 추적: LOT 2개가 보드 30·10대에 장착, 모두 출하·도착. LOT를 누르면 그래프에서 선택되고 "직접 관계" 조회가 그 LOT로 실행됨. 콘솔 오류 없음 |

## 한계

- 모의 오류 기반이며 독립 사람 gold가 아니다. 데이터는 8874 한 시연 원장이다.
- SPARQL 엔진은 rdflib 메모리 엔진이다. 트리플스토어(Fuseki 등)나 SPARQL 엔드포인트를 띄우지 않았고, 10만 객체 규모 성능은 재지 않았다.
- 답변 숫자를 SPARQL로 계산하지 않는다. SPARQL 답변 조회와 Domain Service 숫자의 교차 확인은 남은 과제다.
- v1–v22는 Neo4j 대조를 하지 못했다(위 정책).

## 후속: 질의 최적화

같은 날 질의를 최적화했다. 대사 질의는 8개에서 6개로 줄었고, 결과가 같은 것을 확인한 뒤 바꿨다. 조회 5개는 합계 10배 빨라졌다. 원인 분석, 버린 시도, 측정값은 [SPARQL 질의 최적화 실험](SERVICE-SPARQL-OPTIMIZATION-20261207.md)에 있다. 위 비용 표는 최적화 전 값이다.
