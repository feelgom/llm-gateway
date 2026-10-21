# 로컬 초기 설정

저장소 루트에서 Python 3.12와 `backend`의 설치된 의존성을 사용한다. 먼저 [환경설정](environment.md)에 따라 `.env`를 작성한다. AWS profile과 계정은 `.env`의 `AWS_PROFILE`, `GATEWAY_ACCOUNT`에서 읽으며 현재 지원 리전은 `ap-northeast-1`이다. 모든 변경 전에 STS 계정을 확인하고 설정과 다른 계정·리전 입력은 거절한다.

실행 순서는 `register-secret` → `prepare-owner` → 반환된 sub로 `organization`이다. 각 명령의 `--help`에 순서와 저장·무메일 동작을 안내한다. 비밀 입력 직전에는 저장 위치와 용도를 stderr로 알리며, stdout은 성공 JSON만 반환한다.

## Gemini API 키 등록

운영자가 직접 로컬 터미널에서 실행한다. 키를 명령 인수·환경변수·파일·채팅에 넣지 않는다.

```sh
uv run --project backend python scripts/bootstrap.py register-secret
```

숨김 입력으로 받은 키를 `llm-gateway/providers/gemini`의 **raw SecretString**으로 저장하고 ARN과 생성 여부만 출력한다. JSON으로 감싸지 않는다. 모델 가격 검증·활성화나 실제 모델 호출은 수행하지 않는다. 기존 Secret이면 값을 읽거나 바꾸지 않고 ARN만 반환하며, 키 입력도 요구하지 않는다. 삭제 예약된 Secret은 거절한다. 다른 이름은 `--secret-name llm-gateway/providers/<name>`으로 지정한다. 자동 회전·덮어쓰기 명령은 제공하지 않는다.

## 최초 Owner 준비

```sh
uv run --project backend python scripts/bootstrap.py prepare-owner
```

기본 이메일은 `${GATEWAY_OWNER_EMAIL}`이다. `GatewayIdentity`의 `UserPoolId` output을 조회하며, 필요하면 `--user-pool-id ap-northeast-1_...`로 명시한다. 신규 사용자에 한해 운영자가 입력·확인한 비밀번호로 생성하고 영구 비밀번호를 설정한다. Cognito invitation은 `SUPPRESS`로 차단하며 메일을 보내지 않는다. 비밀번호를 생성하거나 출력하지 않는다. 성공 시 `ownerSub`와 생성 여부를 출력한다.

이미 활성화된 `CONFIRMED` 사용자가 있으면 비밀번호·속성을 보존하고 기존 sub만 반환한다. 비활성화된 사용자나 다른 상태를 자동 수정하지 않는다. 생성 후 영구 비밀번호 설정 전에 중단된 경우 사용자 레코드는 남을 수 있다. 재실행은 해당 상태를 알리고 실패한다. 운영자가 확인한 뒤 아래 명령으로 `FORCE_CHANGE_PASSWORD` 상태의 비밀번호 설정만 이어간다.

```sh
uv run --project backend python scripts/bootstrap.py finish-owner
```

이 명령도 비밀번호를 두 번 숨김 입력받으며, 이미 `CONFIRMED` 상태인 사용자는 거절한다. Cognito는 상태 확인과 비밀번호 설정의 조건부 원자 연산을 제공하지 않으므로, 같은 사용자의 로그인·비밀번호 변경·초기 설정 명령을 동시에 실행하지 않는다.

## 조직과 Owner 연결

위에서 얻은 sub를 사용한다. sub와 ARN은 비밀값이 아니다.

```sh
uv run --project backend python scripts/bootstrap.py organization \
  --org-id example --name Example --owner-sub <ownerSub>
```

`GatewayData`의 `ControlTableName`·`LedgerTableName`, `GatewayIdentity`의 `UserPoolId`를 조회한다. 명시적인 `--control-table`, `--ledger-table`, `--user-pool-id`도 지원한다. 기존의 subcommand 없는 `--org-id ... --name ... --owner-sub ... --control-table ... --ledger-table ... --user-pool-id ... --account-id ${GATEWAY_ACCOUNT}` 인터페이스 역시 유지한다.

활성 Cognito sub를 확인한 뒤 기존 조직 bootstrap을 호출한다. 기존 조직에서는 입력 sub의 현재 활성 Owner membership을 확인한다. 일치하면 기존 이름·조직·Owner를 보존하고, 일치하지 않으면 `owner_conflict` 오류로 거절한다. 새 조직은 예산 0으로 시작하며, 모델·팀·키 설정과 배포는 별도 단계다.

## 실패와 재실행

입력 redirect·비TTY·getpass 숨김 입력 실패·빈 입력은 거절한다. 입력 취소는 종료코드 130, AWS/검증 실패는 1, 잘못된 CLI 인수는 2다. SDK 오류 본문은 입력값을 포함할 수 있어 출력하지 않는다. 실패/취소 시 성공 JSON은 출력하지 않는다. AWS가 요청을 처리한 뒤 연결이 끊긴 경우 재실행으로 기존 리소스를 확인한다. 이미 만들어진 Secret·사용자·조직을 자동 삭제하거나 롤백하지 않는다.

Secret 쓰기와 Cognito 생성/비밀번호 설정은 실제 AWS 변경이다. CLI 검증은 합성 데이터와 SDK Stubber로 수행했으며, 실제 사용자 비밀번호 로그인과 실제 키 유효성은 별도 배포 검증 대상이다.
