# UI shell

`pnpm --filter @llm-gateway/web build`로 정적 파일을 만듭니다. 배포 packaging(Task21)은
`dist/config.json`에 `apiBaseUrl`, `gatewayUrl`, `cognitoDomain`, `clientId`, `redirectUri`를
공개 outputs에서 넣어야 합니다. 비밀값은 넣지 않습니다. callback은 Cognito 등록 URL과
일치해야 하고 API CORS는 UI origin을 명시적으로 허용해야 합니다.

access token은 sessionStorage에만 유지하고 만료 시 재로그인합니다. ID/refresh token은
보관하지 않습니다. API는 현재 권한을 재검사해야 하며 UI 메뉴는 보안 경계가 아닙니다.

조직·팀·계정·키·모델·예산 관리, 사용 내역 조회와 Playground를 포함합니다.
로컬 QA는 `qa/ui_fixture.mjs`의 합성 identity/admin API를 사용하며 운영 번들에 포함되지 않습니다.
