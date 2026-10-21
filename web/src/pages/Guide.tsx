import { useState } from "react";
import type { AppConfig } from "../api/config";
import { gatewayBase } from "../api/playground";

export function sdkExamples(config: AppConfig, alias: string) {
	const base = JSON.stringify(gatewayBase(config));
	const model = JSON.stringify(alias);
	const shellQuote = (value: string) => `'${value.replaceAll("'", "'\\''")}'`;
	const payload = JSON.stringify({
		model: alias,
		messages: [{ role: "user", content: "안녕하세요" }],
		max_tokens: 512,
		stream: true,
	});
	return {
		curl: `printf 'Authorization: Bearer %s\\n' "$GATEWAY_API_KEY" | \\\n  curl --disable --silent --show-error --fail-with-body --no-buffer \\\n  --retry 0 --max-time 850 \\\n  --url ${shellQuote(`${gatewayBase(config)}/chat/completions`)} \\\n  --header @- \\\n  --header 'Content-Type: application/json' \\\n  --data-raw ${shellQuote(payload)}`,
		Python: `import os\nfrom openai import OpenAI\n\nclient = OpenAI(\n    base_url=${base},\n    api_key=os.environ["GATEWAY_API_KEY"],\n    max_retries=0,\n    timeout=850.0,\n)\nstream = client.chat.completions.create(\n    model=${model},\n    messages=[{"role": "user", "content": "안녕하세요"}],\n    max_tokens=512,\n    stream=True,\n)\nfor chunk in stream:\n    if chunk.choices:\n        print(chunk.choices[0].delta.content or "", end="")`,
		JavaScript: `import OpenAI from "openai";\n\nconst client = new OpenAI({\n  baseURL: ${base},\n  apiKey: process.env.GATEWAY_API_KEY,\n  maxRetries: 0,\n  timeout: 850000,\n});\nconst stream = await client.chat.completions.create({\n  model: ${model},\n  messages: [{ role: "user", content: "안녕하세요" }],\n  max_tokens: 512,\n  stream: true,\n});\nfor await (const chunk of stream) {\n  process.stdout.write(chunk.choices[0]?.delta.content ?? "");\n}`,
	};
}
export function Guide({ config }: { readonly config: AppConfig }) {
	const [message, setMessage] = useState("");
	const [alias, setAlias] = useState("");
	const validAlias = /^[A-Za-z0-9_-]{1,128}$/.test(alias);
	const copy = async (value: string) => {
		try {
			await navigator.clipboard.writeText(value);
			setMessage("예제를 복사했습니다.");
		} catch (error) {
			if (!(error instanceof Error)) throw error;
			setMessage("복사하지 못했습니다. 예제를 직접 선택해 복사해 주세요.");
		}
	};
	return (
		<div className="page-stack">
			<section className="panel">
				<h2>OpenAI SDK로 연결하기</h2>
				<p>
					OpenAI SDK는 OpenAI 프로토콜 호환 클라이언트입니다. Gateway는 모델
					별칭에 설정된 Gemini 등 공급자로 요청을 전달합니다.
					base_url(JavaScript는 baseURL)을 아래 주소로 설정하면 요청은 Gateway로
					전달됩니다.
				</p>
				<p>
					API 주소: <code>{gatewayBase(config)}</code>
				</p>
				<p>
					서버 환경의 GATEWAY_API_KEY에는 발급받은 Gateway 가상 키를 설정하세요.
					가상 키로 소속 조직과 팀의 권한을 확인합니다. Gateway는 서버에 저장된
					공급자 원본 API 키를 사용하므로 클라이언트에 원본 키를 넣지 않습니다.
					아래 예제는 비밀을 포함하지 않습니다.
				</p>
				<p>
					아래 예제는 chat.completions API를 사용합니다. OpenAI API 전체를
					지원하는 것은 아닙니다. 모델 별칭은 Playground의 허용 모델 목록에서
					확인하고 아래에 입력하세요. 조직·팀 또는 키를 변경하면 해당 키의 허용
					모델을 다시 확인하세요. 실제 호출 시 서버에서 권한을 검사합니다.
				</p>
				<label>
					모델 별칭
					<input
						value={alias}
						onChange={(event) => {
							setAlias(event.target.value);
							setMessage("");
						}}
						placeholder="Playground에서 확인한 모델 별칭"
						aria-describedby="guide-alias-help"
						aria-invalid={alias !== "" && !validAlias}
					/>
				</label>
				<p id="guide-alias-help">
					영문·숫자·밑줄·하이픈으로 된 1~128자 별칭을 입력하면 예제가
					표시됩니다.
				</p>
				<p>
					Python은 <code>python -m pip install openai</code>, JavaScript는{" "}
					<code>npm install openai</code>로 SDK를 설치하세요. JavaScript 예제는{" "}
					<code>example.mjs</code>로 저장해 <code>node example.mjs</code>로
					실행하세요. curl은 SSE 원문을 출력합니다. 모든 예제는 재시도 0회,
					타임아웃 850초로 설정합니다.
				</p>
				<p>
					SDK 호출에도 조직·팀·계정·키 예산 한도가 모두 적용됩니다. 어느 한도의
					값이든 0이면 호출이 차단됩니다. 소유자는 계정 관리 화면에서 계정을
					선택해 예산을 확인하고 변경할 수 있습니다. 계정 합산은 이 기능 적용
					이후 요청부터 누적되며 기존 예약과 이력은 변경하지 않습니다.
				</p>
			</section>
			{Object.entries(validAlias ? sdkExamples(config, alias) : {}).map(
				([language, source]) => (
					<section className="panel" key={language}>
						<h2>{language}</h2>
						<pre>
							<code>{source}</code>
						</pre>
						<button type="button" onClick={() => void copy(source)}>
							{language} 예제 복사
						</button>
					</section>
				),
			)}
			<p role="status">{message}</p>
			<section className="panel">
				<h2>실패와 중단 처리</h2>
				<p>
					자동 재시도는 꺼져 있습니다. 연결이 끊겨도 서버 작업과 과금이 계속될
					수 있습니다. 결과가 미확정이면 예약금이 유지되므로 요청을 무조건
					반복하지 말고 관리자에게 확인하세요.
				</p>
				<p>
					도구 호출은 인자 조각만 반환합니다. Gateway와 Playground는 도구를
					실행하지 않습니다.
				</p>
			</section>
		</div>
	);
}
