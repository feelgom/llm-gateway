# Local QA foundation

이 디렉터리는 loopback provider fixture와 실제 제품 코드의 로컬 통합 실행기를 제공한다. DynamoDB Local·PostgreSQL·합성 provider HTTP를 사용하며 AWS 배포나 실제 유료 모델 성공을 증명하지 않는다.

```sh
uv run --project backend python qa/run_local.py --list
uv run --project backend python qa/run_local.py --scenario provider-stub-contract --evidence .omo/evidence/provider-stub
uv run --project backend python qa/provider_stub.py --port 8002
```

Python 3.12 표준 라이브러리, backend에 이미 포함된 Pydantic, `curl`을 사용한다. runner는 임의의 빈 loopback port에 자식 fixture를 시작하고 성공·실패 모두 종료한다. 단독 실행 기본 port는 8002이며 router 8088, admin 8001, UI 5173과 겹치지 않는다. Ctrl-C로 단독 fixture를 종료한다. HTTP body 한도는 65,536 bytes, body read timeout은 1초다. access log와 요청 원문 저장은 없다.

`POST /v1/chat/completions`에 JSON과 boolean `stream`을 전달한다. `X-Fixture-Mode`는 `success`, `tool-fragments`, `provider-error`(HTTP 503), `missing-usage`, `disconnect`(미완성 chunked 응답), `stream-error`(SSE error, DONE 없음)를 지원한다. 기본 success는 120ms 간격 delta, 고정 usage와 DONE을 보낸다. tool arguments는 두 불완전 JSON 조각이며 실행하지 않는다. 응답은 요청 내용과 무관한 합성 데이터다. 이 header는 제품 API의 옵션이 아니다.

`--scenario`와 `--evidence`는 함께 필수다. 실제 assertion 및 teardown 성공만 exit 0, unknown/planned/missing-implementation/assertion 실패는 nonzero다. `result.json`에는 상태·exit code·UTC 시각·artifact SHA256, `*.http`에는 합성 응답, probe JSON에는 curl invocation·수신 시각·exit code, `cleanup.json`에는 owned PID 종료와 port 폐쇄를 기록한다. 새 실행에는 비어 있는 새 evidence 디렉터리를 사용한다. 과거 evidence 재사용과 Python `-O`는 거절한다.

후속 task는 `scenarios.json`에 이름·status·task·설명을 추가하고 `run_local.py`의 명시적 dispatch에 해당 assertion 함수를 연결한다. 시나리오 함수는 실패를 예외로 전달한다. 시나리오별 데이터 reset과 owned process cleanup을 구현한 뒤에만 status를 implemented로 바꾼다. implemented는 실행 가능하다는 뜻이며 수락 완료를 뜻하지 않는다.

`provider-stub-contract`와 통합 시나리오는 각각 소유한 일회성 fixture를 사용하며 기존 UI 호스트를 재사용·종료하지 않는다. 명시적인 `ui-shell`/`session-expired` fixture 기동은 별도이며 기동만으로 브라우저 QA가 통과한 것은 아니다. 통합 실행에서 기존 타 프로젝트 컨테이너·포트를 종료하지 않고 고유 container와 fixture cleanup을 사용한다.

## Task19 통합 실행

```sh
uv run --project backend python qa/run_local.py --scenario all-local \
  --evidence .omo/evidence/task19-new --browser-receipt /absolute/path/browser.json
uv run --project backend python qa/run_local.py --scenario cross-boundary-faults \
  --evidence .omo/evidence/task19-faults-new
```

Node 24, Docker, backend 개발 의존성이 필요하다. `integration_scenarios.py`의 고정 `LOCAL_FILES`/`FAULT_FILES`와 `CLI_SCENARIOS`가 정확한 실행 목록이다. 기존 관리·예산·lifecycle CLI, 실제 Node→runtime→native provider→DDB/SQL/archive 경로, SDK 예제, 정식 backend integration suites를 사용한다. 동일 pytest 파일은 한 manifest에서 한 번만 실행한다. membership CLI를 다시 호출하는 pytest wrapper는 중복 실행하지 않는다. 기존 단독 `playground-minimum`, `playground-minimum-faults`, `sdk-examples`의 assertions는 해당 canonical pytest 파일로 포함한다.

`collected.json`의 모든 nodeid와 실제 `junit.xml` case를 대조한다. 누락·중복·skip·failure·error, child nonzero, source 변경은 실패다. stdout의 성공 문구만으로 통과하지 않는다. `command.json`에는 argv·실제 exit·시각, `result.json`에는 하위 artifact SHA256도 기록한다. timeout/Ctrl-C에는 소유한 child process group에 SIGINT를 보내 fixture teardown 시간을 주며, 종료하지 않으면 SIGKILL한다. 강제 종료는 실패이며 Docker cleanup을 성공으로 추정하지 않는다.

`local-manifest.json`은 CLI/backend와 browser 상태를 별도로 기록한다. `fault-matrix.json`은 reserved 직후 및 dispatched/첫 delta 뒤 실제 SIGKILL, client disconnect, 정산 쓰기 실패, 권한 철회, duplicate sink, stale generation을 정식 테스트에 연결한다. `privacy-scan.json`은 실제 DDB/SQL/archive prompt·응답·key canary와 runtime/provider 오류 log assertion의 근거 파일을 나열한다. 브라우저 storage/telemetry 검사는 별도다. `make test && make typecheck && make lint && make build`는 최종 소스에서 별도로 실행하고 해당 증거를 Task19 수락 보고서에 포함해야 한다.

브라우저 실행은 자동 시작하지 않는다. 같은 Ego TaskSpace에서 수행한 결과만 아래 계약으로 전달한다. 각 scenario의 실제 assertion 및 nonempty evidence 파일이 필요하며 `passed: true`만 적은 문서는 인정하지 않는다. 모든 파일 경로는 receipt 부모 기준 상대 경로이고 SHA256이 일치해야 한다. `source_sha256`은 `integration_receipts.source_digest()`이며 git에 등록되거나 ignore되지 않은 제품·테스트·설정 source의 내용으로 계산한다. `build_sha256`은 `digest_files([web/dist 아래 모든 파일], web/dist)`이다. 소스나 실행한 build가 달라지면 재검증해야 한다. receipt에 임의 유효기간은 없다.

```json
{
  "schema_version": 1,
  "source_sha256": "<current source digest>",
  "build_sha256": "<tested web/dist digest>",
  "finished_at": "<timezone-aware ISO8601>",
  "tool": "ego-browser",
  "cases": [{
    "scenario": "all-local-ui",
    "task_space": "<same actual Ego TaskSpace ID for every case>",
    "status": "passed",
    "assertions": {"<actual observed assertion>": true},
    "artifacts": {"journey-assertions.json": "<sha256>", "journey.png": "<sha256>"}
  }]
}
```

`cases`에는 `BROWSER_SCENARIOS`의 11개 ID가 각각 정확히 한 번 필요하다: `ui-shell`, `session-expired`, `organization-ui`, `organization-ui-denials`, `key-model-budget-ui`, `policy-ui-errors`, `usage-dashboard`, `usage-dashboard-errors`, `playground-stream`, `playground-errors-and-stop`, `all-local-ui`. 위 예시는 계약 설명이며 QA 증거가 아니다. 실제 browser assertion 로그와 screenshot을 기록한 실행자가 receipt를 만들어야 하며 외부 파일의 진위를 runner가 대신 보증하지 않는다. browser receipt가 없거나 incomplete이면 backend가 모두 통과해도 `all-local`은 nonzero다.
