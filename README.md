# Serverless LLM Gateway

AWS Lambda MicroVM, DynamoDB, DSQL, Cognito와 LiteLLM을 사용하는 LLM Gateway입니다.
Gemini, OpenAI, Anthropic, OpenRouter와 Bedrock 공급자 연결 코드, OpenAI 호환 API,
스트리밍 Playground, 조직·팀·계정·키·모델·예산 관리 화면을 포함합니다.

## 로컬 준비

Node 버전은 `.node-version`, pnpm 버전은 `package.json`을 따릅니다.
Python 3.12, uv가 필요하며 통합 테스트에는 Docker가 필요합니다.

```sh
make bootstrap
cp .env.example .env
chmod 600 .env
```

AWS 계정, profile, ARN과 운영 URL은 `.env`에 입력합니다. `.env`를 커밋하지 않습니다.
AWS 인증은 SSO/profile/IAM으로, 공급자 API 키 원문은 Secrets Manager로 관리합니다.

- [환경변수 설정](docs/environment.md)
- [관리자 및 공급자 초기 설정](docs/setup.md)
- [공급자 연결](docs/providers.md)
- [QA 도구](qa/README.md)

## 구성

- `backend/`: 인증, 관리 API, 모델 호출, 예산 예약·정산, 사용량 저장
- `router/`: Lambda 스트리밍 진입점과 MicroVM 연결
- `web/`: 관리 콘솔과 Playground
- `infra/`: CDK 인프라 정의
- `scripts/`: 초기 설정, 패키징, 배포, 마이그레이션과 정리
- `contracts/`, `qa/`: API 계약과 로컬·클라우드 검증 도구

```sh
make typecheck
make build
pnpm -r test
uv run --project backend --frozen pytest backend/tests/unit/test_deployment_environment.py
```

## 저장소에 포함하지 않은 항목

이 저장소는 최신 구현의 소스 snapshot으로 시작합니다. 과거 Git 이력, `.omo`,
실제 `.env`, 운영 화면 캡처, 배포 기록과 빌드 산출물은 포함하지 않습니다.

`config/models.playground.json`은 설정 형식을 보존한 운영 검증 receipt입니다.
참조한 비공개 증거가 없거나 소스·자격증명이 달라지면 모델 seed/배포가 거절됩니다.
사용 전에 해당 환경에서 새 검증과 승인이 필요합니다. 검증 해시를 임의로 갱신하지 않습니다.

일부 cloud-capacity/fault QA와 관련 테스트는 제외된 `.omo`의 실행 코드·증거 및
기존 빌드에 의존합니다. 새 checkout의 Backend 단위 테스트는 446개 통과,
22개 실패, 15개 오류였으며 미통과 37개는 이 파일 의존성에 해당합니다.
테스트를 삭제하거나 skip 처리하지 않았습니다. 해당 QA를 재현하려면 필요한 실행 코드와
합성 fixture를 정식 소스로 분리하는 작업이 남아 있습니다.

웹 161개, Router 54개, 인프라 27개 테스트와 Python·Node 각각 77개 계약 검증,
Backend 및 TypeScript 타입 검사, Python 패키지와 웹·Router·인프라 빌드는 통과했습니다.
이는 실제 AWS 배포나 모델 호출의 검증을 뜻하지 않습니다. 이 저장소를 만드는 과정에서는
AWS 배포·모델 호출을 하지 않았습니다.
