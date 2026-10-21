import { useEffect, useRef, useState } from "react";
import type { Context } from "../api/client";
import type { AppConfig } from "../api/config";
import {
	loadModels,
	type Model,
	type ModelFields,
	saveModel,
} from "../api/models";
import {
	dollarsToMicrodollars,
	GatewayError,
	gatewayMessage,
	microdollarsToDollars,
} from "../api/playground";
import { type Session, SessionError } from "../auth/session";
import { StatusPanel } from "../components/StatusPanel";

type Props = {
	readonly config: AppConfig;
	readonly session: Session;
	readonly context: Context;
	readonly teamId: string;
	readonly onSessionExpired: () => void;
};

export function Models(props: Props) {
	const [revision, setRevision] = useState(0);
	return (
		<ModelsContent
			key={`${props.context.organization?.orgId}:${props.teamId}:${props.context.membership?.userSub}:${revision}`}
			{...props}
			retry={() => setRevision((value) => value + 1)}
		/>
	);
}

function ModelsContent({
	config,
	session,
	context,
	onSessionExpired,
	retry,
}: Props & { readonly retry: () => void }) {
	const [models, setModels] = useState<Model[] | null>(null);
	const [error, setError] = useState("");
	const [editing, setEditing] = useState<Model | "new" | null>(null);
	const [saving, setSaving] = useState(false);
	const [mutationError, setMutationError] = useState("");
	const request = useRef<AbortController | null>(null);
	useEffect(() => () => request.current?.abort(), []);
	const manager =
		context.membership?.enabled && context.membership.role !== "member";
	async function mutate(
		existing: Model | null,
		fields: ModelFields | { enabled: boolean },
	) {
		if (!orgId || !manager) return;
		const controller = new AbortController();
		request.current?.abort();
		request.current = controller;
		setSaving(true);
		setMutationError("");
		try {
			const updated = await saveModel(
				config,
				session,
				orgId,
				existing,
				fields,
				controller.signal,
			);
			if (controller.signal.aborted) return;
			setModels((previous) =>
				existing
					? (previous ?? []).map((item) =>
							item.alias === updated.alias ? updated : item,
						)
					: [...(previous ?? []), updated],
			);
			setEditing(null);
		} catch (failure) {
			if (!controller.signal.aborted)
				setMutationError(
					failure instanceof GatewayError &&
						failure.code === "verification_unavailable"
						? "운영자의 서버 검증 또는 자격 증명이 준비되지 않아 활성화할 수 없습니다. 설정 변경 후에는 재검증이 필요합니다."
						: gatewayMessage(failure),
				);
		} finally {
			if (!controller.signal.aborted) setSaving(false);
		}
	}

	const orgId = context.organization?.orgId;
	useEffect(() => {
		setEditing(null);
		setSaving(false);
		request.current?.abort();
		if (!orgId) return;
		const controller = new AbortController();
		setModels(null);
		setError("");
		void loadModels(config, session, orgId, controller.signal)
			.then((value) => {
				if (!controller.signal.aborted) setModels(value);
			})
			.catch((failure: unknown) => {
				if (controller.signal.aborted) return;
				if (
					failure instanceof SessionError ||
					(failure instanceof GatewayError && failure.status === 401)
				)
					onSessionExpired();
				else setError(gatewayMessage(failure));
			});
		return () => controller.abort();
	}, [config, session, orgId, onSessionExpired]);
	if (!orgId)
		return (
			<StatusPanel
				title="조직을 선택해 주세요"
				message="조직을 선택하면 등록된 모델을 확인할 수 있습니다."
			/>
		);
	if (error)
		return (
			<StatusPanel
				title="모델을 불러오지 못했습니다"
				message={error}
				error
				retry={retry}
			/>
		);
	if (!models)
		return (
			<StatusPanel
				title="모델 확인 중"
				message="조직에 등록된 모델을 불러오고 있습니다."
			/>
		);
	return (
		<section className="panel page-stack">
			<h2>조직 모델</h2>
			{manager && (
				<button
					type="button"
					disabled={saving}
					onClick={() => {
						setEditing("new");
						setMutationError("");
					}}
				>
					모델 등록
				</button>
			)}
			{manager && editing && (
				<ModelForm
					key={editing === "new" ? "new" : editing.alias}
					existing={editing === "new" ? null : editing}
					busy={saving}
					onSave={(fields) =>
						void mutate(editing === "new" ? null : editing, fields)
					}
					onClose={() => {
						request.current?.abort();
						setSaving(false);
						setEditing(null);
					}}
				/>
			)}
			{mutationError && (
				<p role="alert">
					{mutationError}{" "}
					<button type="button" onClick={retry}>
						모델 최신 정보 불러오기
					</button>
				</p>
			)}
			{!models.length && <p role="status">등록된 모델이 없습니다.</p>}
			{manager && (
				<p>
					등록·설정 변경 모델은 비활성 상태입니다. 활성화는 운영자가 발급한 서버
					검증과 자격 증명이 유효할 때만 허용됩니다.
				</p>
			)}
			<p className="muted">
				팀 선택과 관계없이 조직에 등록된 모델입니다. 실제 호출 가능 여부는 API
				키의 허용 모델과 권한에 따라 다릅니다.
			</p>
			{/* biome-ignore lint/a11y/noNoninteractiveTabindex: Keyboard users must scroll the overflow table. */}
			<section className="table-wrap" tabIndex={0} aria-label="조직 모델 표">
				<table className="model-table">
					<caption>표준 단가: USD / 100만 토큰</caption>
					<thead>
						<tr>
							{[
								"별칭",
								"제공자 / 모델",
								"상태",
								"컨텍스트 / 최대 출력 토큰",
								"입력 / 출력 / 캐시 입력 단가",
								...(manager ? ["관리"] : []),
							].map((label) => (
								<th key={label} scope="col">
									{label}
								</th>
							))}
						</tr>
					</thead>
					<tbody>
						{models.map((model) => (
							<tr key={model.alias}>
								<td>{model.alias}</td>
								<td>
									{model.provider}
									<br />
									{model.providerModelId}
								</td>
								<td>
									{model.enabled ? "활성" : "비활성"}
									<br />
									{model.verificationStatus === "verified"
										? "서버 검증 완료 · 활성화 시 자격 증명 확인"
										: model.verificationStatus === "expired"
											? "검증 만료 · 운영자 재검증 필요"
											: "서버 검증 전 · 운영자 검증 필요"}
								</td>
								<td>
									{model.contextTokenCeiling.toLocaleString("ko-KR")} /{" "}
									{model.outputTokenCeiling.toLocaleString("ko-KR")}
								</td>
								<td>
									{model.standardPricing
										? [
												model.standardPricing.inputMicrodollarsPerMillion,
												model.standardPricing.outputMicrodollarsPerMillion,
												model.standardPricing.cachedInputMicrodollarsPerMillion,
											]
												.map(microdollarsToDollars)
												.join(" / ")
										: "단가 정보 없음"}
								</td>
								{manager && (
									<td>
										<button
											type="button"
											disabled={saving || !model.version}
											onClick={() => {
												setEditing(model);
												setMutationError("");
											}}
										>
											수정
										</button>
										<button
											type="button"
											disabled={
												saving ||
												!model.version ||
												(!model.enabled &&
													model.verificationStatus !== "verified")
											}
											onClick={() =>
												void mutate(model, { enabled: !model.enabled })
											}
										>
											{model.enabled ? "비활성화" : "서버 검증 후 활성화"}
										</button>
									</td>
								)}
							</tr>
						))}
					</tbody>
				</table>
			</section>
		</section>
	);
}

const moneyFields = [
	["maxInputMicrodollarsPerMillion", "입력 상한 단가 (USD / 100만 토큰)"],
	["maxOutputMicrodollarsPerMillion", "출력 상한 단가 (USD / 100만 토큰)"],
	["maxFixedMicrodollars", "고정 비용 상한 (USD)"],
	["maxRequestMicrodollars", "요청 비용 상한 (USD)"],
] as const;
const priceFields = [
	["inputMicrodollarsPerMillion", "입력 표준 단가 (USD / 100만 토큰)"],
	["outputMicrodollarsPerMillion", "출력 표준 단가 (USD / 100만 토큰)"],
	[
		"cachedInputMicrodollarsPerMillion",
		"캐시 입력 표준 단가 (USD / 100만 토큰)",
	],
] as const;
export function positiveInteger(value: string): number {
	if (!/^[1-9]\d*$/.test(value) || !Number.isSafeInteger(Number(value)))
		throw new Error("토큰 수와 단가 버전은 양의 안전한 정수로 입력해 주세요.");
	return Number(value);
}
function ModelForm({
	existing,
	busy,
	onSave,
	onClose,
}: {
	readonly existing: Model | null;
	readonly busy: boolean;
	readonly onSave: (fields: ModelFields) => void;
	readonly onClose: () => void;
}) {
	const [provider, setProvider] = useState<Model["provider"]>(
		existing?.provider ?? "openai",
	);
	const [error, setError] = useState("");
	return (
		<form
			className="form-stack"
			aria-label={existing ? "모델 수정" : "모델 등록"}
			onSubmit={(event) => {
				event.preventDefault();
				const data = new FormData(event.currentTarget);
				const text = (name: string) => String(data.get(name) ?? "");
				try {
					const fields: ModelFields = {
						alias: existing?.alias ?? text("alias"),
						provider,
						providerModelId: text("providerModelId"),
						contextTokenCeiling: positiveInteger(text("contextTokenCeiling")),
						outputTokenCeiling: positiveInteger(text("outputTokenCeiling")),
						maxInputMicrodollarsPerMillion: dollarsToMicrodollars(
							text("maxInputMicrodollarsPerMillion"),
						),
						maxOutputMicrodollarsPerMillion: dollarsToMicrodollars(
							text("maxOutputMicrodollarsPerMillion"),
						),
						maxFixedMicrodollars: dollarsToMicrodollars(
							text("maxFixedMicrodollars"),
						),
						maxRequestMicrodollars: dollarsToMicrodollars(
							text("maxRequestMicrodollars"),
						),
						priceVersion: positiveInteger(text("priceVersion")),
						priceDate: text("priceDate"),
						standardPricing: priceFields.every(([name]) => text(name) === "")
							? null
							: {
									inputMicrodollarsPerMillion: dollarsToMicrodollars(
										text("inputMicrodollarsPerMillion"),
									),
									outputMicrodollarsPerMillion: dollarsToMicrodollars(
										text("outputMicrodollarsPerMillion"),
									),
									cachedInputMicrodollarsPerMillion: dollarsToMicrodollars(
										text("cachedInputMicrodollarsPerMillion"),
									),
								},
						...(provider !== "bedrock" && text("secret")
							? { secret: text("secret") }
							: {}),
					};
					setError("");
					onSave(fields);
				} catch (failure) {
					setError(
						failure instanceof Error
							? failure.message
							: "입력 값을 확인해 주세요.",
					);
				}
			}}
		>
			<h3>{existing ? `${existing.alias} 수정` : "모델 등록"}</h3>
			<label>
				별칭
				<input
					name="alias"
					required
					pattern="[A-Za-z0-9_-]{1,128}"
					defaultValue={existing?.alias}
					disabled={!!existing || busy}
				/>
			</label>
			<label>
				제공자
				<select
					value={provider}
					disabled={busy}
					onChange={(event) =>
						setProvider(event.target.value as Model["provider"])
					}
				>
					{["bedrock", "openai", "anthropic", "gemini", "openrouter"].map(
						(value) => (
							<option key={value}>{value}</option>
						),
					)}
				</select>
			</label>
			<label>
				제공자 모델 ID
				<input
					name="providerModelId"
					required
					defaultValue={existing?.providerModelId}
					disabled={busy}
				/>
			</label>
			{(
				[
					["contextTokenCeiling", "컨텍스트 토큰 상한"],
					["outputTokenCeiling", "출력 토큰 상한"],
					["priceVersion", "단가 버전"],
				] as const
			).map(([name, label]) => (
				<label key={name}>
					{label}
					<input
						name={name}
						required
						inputMode="numeric"
						defaultValue={
							existing?.[name] ?? (name === "priceVersion" ? 1 : "")
						}
						disabled={busy}
					/>
				</label>
			))}
			{moneyFields.map(([name, label]) => (
				<label key={name}>
					{label}
					<input
						name={name}
						required
						inputMode="decimal"
						defaultValue={
							existing?.[name] === undefined
								? ""
								: microdollarsToDollars(existing[name])
						}
						disabled={busy}
					/>
				</label>
			))}
			<label>
				단가 기준일
				<input
					name="priceDate"
					type="date"
					required
					defaultValue={existing?.priceDate}
					disabled={busy}
				/>
			</label>
			<p>표준 단가는 세 항목 모두 입력하거나 모두 비워 두세요.</p>
			{priceFields.map(([name, label]) => (
				<label key={name}>
					{label}
					<input
						name={name}
						inputMode="decimal"
						defaultValue={
							existing?.standardPricing
								? microdollarsToDollars(existing.standardPricing[name])
								: ""
						}
						disabled={busy}
					/>
				</label>
			))}
			{provider !== "bedrock" && (
				<label>
					제공자 API 자격 증명 (입력 전용)
					<input
						key={provider}
						name="secret"
						type="password"
						autoComplete="new-password"
						maxLength={4096}
						disabled={busy}
					/>
					<small>
						비워 두면 기존 자격 증명을 유지합니다. 저장 성공 또는 닫기 시 입력은
						지워집니다.
					</small>
				</label>
			)}
			{provider === "bedrock" && <p>Bedrock은 서버의 IAM 권한을 사용합니다.</p>}
			{error && <p role="alert">{error}</p>}
			<button type="submit" disabled={busy}>
				모델 저장
			</button>
			<button type="button" onClick={onClose}>
				닫기
			</button>
		</form>
	);
}
