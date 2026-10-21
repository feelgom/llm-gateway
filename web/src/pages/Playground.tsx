import { useEffect, useRef, useState } from "react";
import type { Membership } from "../api/client";
import type { AppConfig } from "../api/config";
import {
	adminApi,
	type Balance,
	balanceSchema,
	gatewayMessage,
	loadModels,
	mergeChunk,
	type StreamResult,
	streamChat,
} from "../api/playground";
import type { Session } from "../auth/session";

export function Playground({
	config,
	session,
	member,
	rawKey,
	onKey,
}: {
	readonly config: AppConfig;
	readonly session: Session;
	readonly member: Membership;
	readonly rawKey: string;
	readonly onKey: (key: string) => void;
}) {
	const [models, setModels] = useState<readonly { readonly id: string }[]>([]);
	const [model, setModel] = useState("");
	const [prompt, setPrompt] = useState("");
	const [result, setResult] = useState<StreamResult>({ text: "", tools: [] });
	const [status, setStatus] = useState(
		"키를 입력한 뒤 허용 모델을 확인해 주세요.",
	);
	const [error, setError] = useState("");
	const [busy, setBusy] = useState(false);
	const [completed, setCompleted] = useState(false);
	const [balance, setBalance] = useState<Balance | null>(null);
	const [balanceError, setBalanceError] = useState("");
	const request = useRef<AbortController | null>(null);
	useEffect(() => () => request.current?.abort(), []);
	useEffect(() => {
		if (member.role !== "owner" || busy) return;
		const controller = new AbortController();
		setBalance(null);
		setBalanceError("");
		void adminApi(config, session, controller.signal)
			.get(`admin/organizations/${member.orgId}/balance`)
			.json<unknown>()
			.then((value) => {
				const parsed = balanceSchema.parse(value);
				if (!controller.signal.aborted) setBalance(parsed);
			})
			.catch((failure: unknown) => {
				if (!controller.signal.aborted)
					setBalanceError(gatewayMessage(failure));
			});
		return () => controller.abort();
	}, [config, session, member, busy]);
	const discover = async () => {
		const controller = new AbortController();
		request.current = controller;
		setBusy(true);
		setModels([]);
		setModel("");
		setError("");
		setStatus("허용 모델을 확인하고 있습니다.");
		try {
			const items = await loadModels(config, rawKey, controller.signal);
			if (!controller.signal.aborted) {
				setModels(items);
				setModel(items[0]?.id ?? "");
				setStatus(
					items.length
						? "메시지를 입력해 주세요."
						: "이 키로 사용할 수 있는 모델이 없습니다.",
				);
			}
		} catch (failure) {
			if (!controller.signal.aborted) {
				setError(gatewayMessage(failure));
				setStatus("모델을 확인하지 못했습니다.");
			}
		} finally {
			if (!controller.signal.aborted) setBusy(false);
		}
	};
	const send = async () => {
		const controller = new AbortController();
		request.current = controller;
		setBusy(true);
		setCompleted(false);
		setError("");
		setResult({ text: "", tools: [] });
		setStatus("응답을 기다리고 있습니다.");
		try {
			await streamChat(
				config,
				rawKey,
				model,
				prompt,
				controller.signal,
				(chunk) => {
					if (!controller.signal.aborted) {
						setResult((previous) => mergeChunk(previous, chunk));
						setStatus("응답을 받고 있습니다.");
					}
				},
			);
			if (!controller.signal.aborted) {
				setCompleted(true);
				setStatus(
					"응답이 완료되었습니다. 사용량 표시는 과금 영수증이 아니며 잔액은 서버 정산 결과입니다.",
				);
			}
		} catch (failure) {
			if (!controller.signal.aborted) {
				setError(gatewayMessage(failure, "inference"));
				setStatus(
					"응답이 완료되지 않았습니다. 사용량 미확정 시 예약금이 유지되며 관리자 확인이 필요합니다.",
				);
			}
		} finally {
			if (!controller.signal.aborted) {
				setBusy(false);
			}
		}
	};
	const stop = () => {
		request.current?.abort();
		setCompleted(false);
		setBusy(false);
		setStatus(
			model
				? "수신을 중지했습니다. 서버 실행과 과금은 계속될 수 있으며 중지는 환급을 뜻하지 않습니다. 미정산 예약금은 유지될 수 있습니다."
				: "모델 조회를 중지했습니다.",
		);
	};
	return (
		<div className="page-stack">
			<section className="panel">
				<h2>Gateway 연결</h2>
				<p>
					API 키 화면에서 만든 가상 키를 사용합니다. 키와 대화는 이 화면의
					메모리에만 보관합니다.
				</p>
				<div className="form-stack">
					<label>
						가상 API 키
						<input
							type="password"
							autoComplete="off"
							spellCheck={false}
							value={rawKey}
							disabled={busy}
							onChange={(event) => {
								onKey(event.target.value);
								setModels([]);
								setModel("");
								setResult({ text: "", tools: [] });
								setError("");
							}}
						/>
					</label>
					<button
						type="button"
						disabled={busy || !rawKey.trim()}
						onClick={() => void discover()}
					>
						허용 모델 확인
					</button>
				</div>
			</section>
			<section className="panel">
				<h2>메시지 보내기</h2>
				<form
					className="form-stack"
					onSubmit={(event) => {
						event.preventDefault();
						void send();
					}}
				>
					<label>
						모델
						<select
							disabled={busy || !models.length}
							value={model}
							onChange={(event) => setModel(event.target.value)}
						>
							<option value="" disabled>
								모델을 먼저 확인해 주세요
							</option>
							{models.map((item) => (
								<option key={item.id}>{item.id}</option>
							))}
						</select>
					</label>
					<label>
						메시지
						<textarea
							required
							rows={5}
							maxLength={100000}
							value={prompt}
							disabled={busy}
							onChange={(event) => setPrompt(event.target.value)}
						/>
					</label>
					<p className="muted">
						한 번에 메시지 하나를 보냅니다. 출력은 최대 512토큰이며 자동
						재시도하지 않습니다.
					</p>
					<p className="muted">
						중지는 화면 수신만 멈춥니다. 서버 실행과 과금은 계속될 수 있으며
						환급을 뜻하지 않습니다.
					</p>
					<div className="actions">
						<button
							type="submit"
							className="primary"
							disabled={busy || !model || !prompt.trim()}
						>
							전송
						</button>
						<button type="button" disabled={!busy} onClick={stop}>
							중지
						</button>
					</div>
				</form>
			</section>
			<section className="panel" aria-label="응답">
				<h2>응답</h2>
				<p role="status">{status}</p>
				{error && <p role="alert">{error}</p>}
				<pre className="response-text">{result.text}</pre>
				{result.tools.map((tool) => (
					<div key={tool.index}>
						<h3>도구 호출 · {tool.name || `#${tool.index}`}</h3>
						<p>아래 인자는 조각을 이어 표시한 값이며 실행하지 않습니다.</p>
						<pre>{tool.arguments}</pre>
					</div>
				))}
				{completed && result.usage && (
					<p className="muted">
						표시용 사용량 · 입력 {result.usage.prompt_tokens} · 출력{" "}
						{result.usage.completion_tokens} · 합계 {result.usage.total_tokens}{" "}
						토큰
					</p>
				)}
			</section>
			{member.role === "owner" && (
				<section className="panel">
					<h2>이번 UTC 월 조직 예산</h2>
					{balanceError ? (
						<p role="alert">{balanceError}</p>
					) : balance ? (
						<dl className="balance">
							{[
								["한도", balance.limit],
								["사용", balance.used],
								["미정산 예약", balance.reserved],
								["가용", balance.available],
							].map(([label, value]) => (
								<div key={label}>
									<dt>{label}</dt>
									<dd>
										{typeof value === "number"
											? `USD ${(value / 1000000).toFixed(6)}`
											: "무제한"}
									</dd>
								</div>
							))}
						</dl>
					) : (
						<p role="status">잔액 확인 중입니다.</p>
					)}
					<p className="muted">
						예약금은 확정 사용액과 다릅니다. 팀과 키의 한도도 별도로 적용됩니다.
					</p>
				</section>
			)}
		</div>
	);
}
