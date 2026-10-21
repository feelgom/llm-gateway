# 공급자 연결

`providers.provider_call`은 준비된 `PreparedCall`을 LiteLLM async SDK로 한 번 전송합니다. OpenAI, Anthropic(Claude), Google Gemini, OpenRouter를 지원하며 Bedrock 경로도 유지합니다. gateway HTTP 서버·인증·예약·정산·durable `[DONE]` 연결은 별도 작업입니다. 이 transport가 끝났다는 사실만으로 정산이 끝난 것은 아닙니다.

| catalog provider | model ID 형식 | 고정 endpoint |
| --- | --- | --- |
| openai | 검증된 OpenAI 모델 ID | `https://api.openai.com/v1` |
| anthropic | 검증된 Claude 모델 ID | `https://api.anthropic.com` |
| gemini | 검증된 Gemini 모델 ID | `https://generativelanguage.googleapis.com` |
| openrouter | `vendor/model` 전체 | `https://openrouter.ai/api/v1` |
| bedrock | 검증된 Bedrock 모델 ID/ARN | AWS SDK region/IAM 경로 |

LiteLLM route에는 provider prefix가 한 번 더 붙습니다. 예를 들어 OpenRouter ID `vendor/model`은 `openrouter/vendor/model`로 전달되며 중간 vendor를 제거하지 않습니다. 모델 ID와 가격은 공급자의 현재 공식 문서로 확인해야 합니다. `config/models.example.json`의 다섯 예시는 모두 disabled이며 그대로 호출할 수 없습니다. 검증된 가격·입출력/캐시/reasoning 상한·자격증명과 유효한 fingerprint receipt가 없는 모델은 fail closed입니다.

## 서버에서 사용

`provider_credentials.secrets_provider_call(prepared, secrets_client)`에 lifecycle이 소유한 boto3 Secrets Manager client를 전달합니다. direct 네 공급자의 `credential_reference`는 도쿄 Secrets Manager ARN이고 SecretString에는 API 키 원문 하나를 저장합니다. JSON 객체나 Base64 SecretBinary는 받지 않습니다. Bedrock은 API 키 대신 runtime IAM을 사용합니다.

```python
async with secrets_provider_call(prepared, secrets_client) as result:
    async for chunk in result.chunks:
        # 기존 gateway 응답 경계로 전달. tool argument fragment를 JSON 파싱하지 않는다.
        await forward(chunk)
    native_usage = result.usage.native
```

호출 전에 인증·카탈로그 검증·예약·dispatched 영속 기록을 끝내야 합니다. transport는 이 순서를 대신 실행하지 않습니다. `PreparedCall`은 신뢰된 서버 내부 타입으로, 클라이언트 JSON을 직접 변환해 만들면 안 됩니다. 공개 요청은 `ChatRequest` allowlist를 통과해야 하며 `api_key`, `base_url`, `api_base`, `extra_body`, fallback/provider routing 옵션을 받지 않습니다.

컨텍스트 밖으로 iterator를 보관하지 마십시오. 컨텍스트 종료와 취소에서 SDK 스트림·실제 HTTP response·connection pool을 닫습니다. snapshot/resume 이후에는 lifecycle의 Secrets Manager client와 호출 컨텍스트를 새로 만듭니다. 키를 cache하거나 환경변수/SDK 전역에 대입하지 않습니다. 클라이언트의 debug 로깅 및 전역 LiteLLM callback은 운영에서 활성화하지 마십시오. 호출별 `no-log`를 사용하며 자체 로그에는 요청·응답·키·upstream 오류 원문을 기록하지 않습니다.

SDK retry/max_retry는 0이고 fallback 목록도 비어 있습니다. OpenRouter 요청에도 `provider.allow_fallbacks=false`를 보내 서버 측 공급자 fallback을 차단합니다. 최초 공급자는 OpenRouter가 선택할 수 있으므로 모델 enable 전 그 모델의 가능한 최초 공급자 가격 상한을 검증해야 합니다. 모델 fallback 배열은 보내지 않습니다. HTTP connect=10초/read=120초, 전체 컨텍스트 deadline=840초입니다. 외부 HTTP proxy 환경변수와 redirect는 사용하지 않습니다.

## 사용량과 실패

`result.chunks`는 SDK의 정규화된 응답/stream chunk를 순서대로 전달합니다. 자체 `[DONE]`을 발행하지 않습니다. `result.usage.native`는 provider HTTP/SSE 원본의 usage 필드만 보존하므로 SDK가 만들어낸 0 또는 추정치를 실제 과금값으로 오인하지 않습니다. OpenAI/OpenRouter token details, Anthropic cache read/write, Gemini cached/thought token 필드가 존재하면 그대로 남습니다. 없는 항목은 **unknown**이고 확정 0이 아닙니다. 부분 스트림과 오류 뒤에 남은 사용량도 최종 과금 증명이 아닙니다. 정산 계층에서 모델의 검증된 가격 및 카테고리 의미와 대조하고 불완전하면 예약을 유지해야 합니다.

401/429/5xx/잘못된 upstream 응답은 안전한 `ProviderError(code="provider_error", status=502)`로 전달합니다. upstream 401은 gateway 사용자 인증 오류가 아닙니다. timeout은 504, 키 누락/조회 실패는 503입니다. 오류 메시지에 upstream body나 SDK 예외 문자열을 넣지 않습니다. Anthropic의 usage 누락 응답은 현재 LiteLLM parser가 거부하므로 502가 됩니다. 다른 공급자가 응답을 반환하더라도 native usage는 빈 상태로 유지합니다.

## 로컬 운영자 CLI

프로젝트 루트에서 Python 3.12와 gateway extra를 사용합니다.

```sh
uv run --project backend --extra gateway python scripts/provider_smoke.py --help
uv run --project backend --extra gateway python scripts/provider_smoke.py \
  --catalog /secure/verified-model.json \
  --request /secure/chat-request.json \
  --credential-env PROVIDER_API_KEY
```

`verified-model.json`에는 하나의 검증된 CatalogModel, `chat-request.json`에는 alias model과 messages를 포함한 ChatRequest를 넣습니다. streaming은 요청의 `"stream": true`, function tool 호출은 표준 `tools`/`tool_choice` 필드로 지정합니다. API 키는 서버 터미널의 secret 주입 도구로 환경변수에 넣습니다. 값 자체를 명령행 인자로 쓰지 마십시오. `--credential-env`는 값이 아니라 변수 이름입니다. CLI는 browser용이 아니며 AWS Secrets Manager 조회를 수행하지 않는 운영자용 경로입니다. production server는 위 Secrets Manager resolver를 사용합니다.

CLI는 검증 완료된 enabled 모델만 호출하며 결과와 native usage를 stdout으로 반환합니다. 응답 내용이 민감할 수 있으므로 로그 수집에 연결하지 마십시오. 인증/조직 예산 처리 없는 직접 smoke이므로 운영자가 호출 비용을 관리해야 합니다. 종료 코드: 0=transport 완료, 1=provider 오류, 2=입력/카탈로그 검증 실패. 0은 durable 정산 성공을 뜻하지 않습니다. 임의 provider URL 옵션은 없습니다.

## 검증 범위

```sh
PYTHONPATH=.:backend/src uv run --project backend --extra gateway pytest \
  backend/tests/integration/test_providers.py \
  backend/tests/integration/test_provider_operator.py
```

테스트는 실제 LiteLLM 1.105.1 serializer/parser와 loopback native HTTP/SSE fixture를 사용합니다. 테스트에서만 HTTP transport의 destination을 바꿉니다. Gemini `generateContent/streamGenerateContent`, Anthropic Messages/SSE, OpenAI/OpenRouter Chat Completions/SSE를 직접 관측합니다. boto3 Secrets Manager는 botocore Stubber로 외부 호출 없이 검증합니다. 실제 유료 API, 실제 AWS Secrets Manager/IAM, Bedrock 모델 성공 호출은 이 검증에 포함되지 않습니다.

SDK 내부 HTTP client 주입은 Gemini/Anthropic/OpenRouter에 필요합니다. `backend/typings/litellm/llms/custom_httpx/http_handler.pyi`는 설치된 SDK의 `AsyncHTTPHandler(timeout=...)`, `client`, `close()` 사용 표면만 기술합니다. SDK 업그레이드 시 wire 테스트와 이 signature를 함께 확인하십시오.
