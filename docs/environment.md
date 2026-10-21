# 운영 환경변수

저장소 루트의 `.env.example`을 `.env`로 복사하고 운영값을 입력한다.
`.env`는 Git에서 제외되며 파일 권한은 `chmod 600 .env`로 제한한다.
공개 저장소에는 값이 비어 있는 `.env.example`만 포함한다.

Python 운영 CLI와 CDK synth는 작업 디렉터리와 관계없이 저장소 루트의
`.env`를 읽는다. 프로세스 환경변수가 `.env`보다 우선하며, 명시적인 빈 값도
설정 누락으로 처리한다. `${VAR}` 확장이나 셸 명령 실행은 하지 않는다.
CI에서는 같은 이름의 환경변수를 주입할 수 있다.

| 환경변수 | 용도 |
|---|---|
| `AWS_PROFILE` | AWS SSO 또는 로컬 shared configuration의 profile 이름 |
| `AWS_REGION` | 배포 리전. 현재 구현은 `ap-northeast-1`만 허용 |
| `GATEWAY_ACCOUNT` | 명시적으로 허용할 AWS 계정 ID. 실제 STS 계정과 대조 |
| `GATEWAY_CALLBACK_URL` | Cognito callback URL |
| `GATEWAY_ARTIFACTS_BUCKET` | 격리 capacity QA artifact 업로드 대상 |
| `GATEWAY_GEMINI_SECRET_ARN` | Gemini 키를 저장한 Secrets Manager ARN |
| `GATEWAY_OWNER_EMAIL` | 최초 관리자 이메일. `--email`로 명시 가능 |
| `GATEWAY_DSQL_ENDPOINT` | DSQL migration 대상 hostname |
| `GATEWAY_READER_ROLE_ARN`, `GATEWAY_WORKER_ROLE_ARN` | migration 역할 ARN |
| `APPROVED_BEDROCK_MODEL_ARNS` | 허용 Bedrock 모델 ARN 목록, 쉼표 구분 |
| `CDK_DEFAULT_ACCOUNT` | standalone synth에 전달할 인증된 AWS 계정 ID |

`preflight.py`, `deploy.py`, `cleanup.py`, `bootstrap.py`, `qa/run_cloud.py`는
환경설정에 지정한 계정·profile·리전을 기준으로 실행한다. CLI 인자로 다른
대상을 지정해도 설정과 불일치하면 거절한다. `preflight`·배포·bootstrap의
계정 확인과 cleanup의 자원 소유권 검증은 유지된다.

```sh
uv run --project backend --frozen python scripts/preflight.py \
  --evidence .omo/evidence/preflight
uv run --project backend --frozen python scripts/bootstrap.py prepare-owner
```

첫 명령은 AWS 조회를 수행한다. 두 번째 명령은 기존 사용자 상태에 따라
Cognito 사용자를 생성할 수 있으므로 대상 설정과 기존 운영 절차를 확인한다.

`config/models.playground.json`의 `${GATEWAY_GEMINI_SECRET_ARN}`은
모델 승인 경계에서만 해석한다. 해석 후 ARN을 포함한 기존 fingerprint와
증거 파일 해시를 검증한다. ARN이나 소스가 바뀌면 기존 검증 receipt를
자동 갱신하지 않으며, 새 검증과 승인이 필요하다.

AWS access key·session token은 AWS SSO/shared credentials/IAM role로 관리한다.
모델 API 키 원문은 기존 Secrets Manager에 보관하고 `.env`에는 ARN만 둔다.
`.env`는 암호화 저장소가 아니다. 프런트엔드의 `VITE_*` 변수에 운영 설정이나
비밀값을 넣지 않는다. 현재 빌드는 `.env`를 Lambda/MicroVM 이미지나 Web 자산에
복사하지 않으며, 필요한 runtime 설정은 기존 CDK의 환경변수 전달을 사용한다.

배포 output, CloudFormation template, 실행 로그 같은 생성물에는 실제 ARN과
리소스 이름이 포함될 수 있다. 이 파일들은 Git에서 제외된 `build/`,
`cdk.out/`, `.omo/evidence/`에 보관하고 공개하지 않는다.
`.env` 분리는 과거 커밋에 들어간 운영값까지 지우지는 않는다.
