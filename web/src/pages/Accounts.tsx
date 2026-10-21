import { useEffect, useRef, useState } from "react";
import { reloadBudget } from "../api/budgets";
import type { Membership, Team } from "../api/client";
import type { AppConfig } from "../api/config";
import {
	type Balance,
	createAccountKey,
	dollarsToMicrodollars,
	editAccountKey,
	GatewayError,
	gatewayMessage,
	loadAliases,
	loadKeys,
	loadMembers,
	loadPolicies,
	loadPolicyBalance,
	microdollarsToDollars,
	type Policy,
	revokeKey,
	savePolicy,
	type VirtualKey,
} from "../api/playground";
import type { Session } from "../auth/session";
import { UnresolvedAttempts } from "../components/UnresolvedAttempts";

type Props = {
	readonly config: AppConfig;
	readonly session: Session;
	readonly member: Membership;
	readonly teamId: string;
	readonly teams?: readonly Team[];
};
export function Accounts(props: Props) {
	const [revision, setRevision] = useState(0);
	if (!props.member.enabled || props.member.role === "member")
		return <p role="alert">계정 관리 권한이 없습니다.</p>;
	return (
		<AccountList
			key={`${props.member.orgId}:${props.member.userSub}:${props.teamId}:${revision}`}
			{...props}
			retry={() => setRevision((value) => value + 1)}
		/>
	);
}
function AccountList(props: Props & { readonly retry: () => void }) {
	const { config, session, member } = props;
	const [members, setMembers] = useState<Membership[]>([]);
	const [selected, setSelected] = useState("");
	const [budgetRevision, setBudgetRevision] = useState(0);
	const [error, setError] = useState("");
	const [busy, setBusy] = useState(true);
	useEffect(() => {
		const controller = new AbortController();
		setMembers([]);
		setSelected("");
		setError("");
		setBusy(true);
		void loadMembers(config, session, member, controller.signal)
			.then((items) => {
				if (!controller.signal.aborted) setMembers(items);
			})
			.catch((failure) => {
				if (!controller.signal.aborted) setError(gatewayMessage(failure));
			})
			.finally(() => {
				if (!controller.signal.aborted) setBusy(false);
			});
		return () => controller.abort();
	}, [config, session, member]);
	const visible = members.filter(
		(item) =>
			!props.teamId ||
			item.teamMemberships.some(
				(team) => team.teamId === props.teamId && team.enabled,
			),
	);
	const target = visible.find((item) => item.userSub === selected);
	return (
		<div className="page-stack">
			<section className="panel" aria-busy={busy}>
				<h2>{props.teamId ? "선택 팀 구성원" : "조직 구성원"}</h2>
				<p className="muted">
					{props.teamId
						? "선택한 팀에 활성 소속된 계정입니다."
						: "조직에 등록된 모든 계정입니다."}{" "}
					계정을 선택해 API 키와 예산을 관리하세요.
				</p>
				{busy && <p role="status">구성원을 불러오고 있습니다.</p>}
				{error && (
					<div role="alert">
						<p>{error}</p>
						<button type="button" onClick={props.retry}>
							다시 시도
						</button>
					</div>
				)}
				{!busy && !error && visible.length === 0 && (
					<p role="status">구성원이 없습니다.</p>
				)}
				{!busy && !error && visible.length > 0 && (
					<table className="members-table">
						<thead>
							<tr>
								<th scope="col">이메일 / 이름</th>
								<th scope="col">역할</th>
								<th scope="col">상태</th>
								<th scope="col">소속 팀</th>
								<th scope="col">관리</th>
							</tr>
						</thead>
						<tbody>
							{visible.map((item) => (
								<tr
									key={item.userSub}
									data-selected={selected === item.userSub}
								>
									<td data-label="이메일 / 이름" className="member-identity">
										<strong>{item.email || item.name || item.userSub}</strong>
										{item.email && item.name && <small>{item.name}</small>}
									</td>
									<td data-label="역할">
										{
											{ owner: "소유자", admin: "관리자", member: "구성원" }[
												item.role
											]
										}
									</td>
									<td data-label="상태">
										<span className="member-status" data-active={item.enabled}>
											{item.enabled ? "활성" : "비활성"}
										</span>
									</td>
									<td data-label="소속 팀">
										{item.teamMemberships.length
											? item.teamMemberships
													.map(
														(team) =>
															`${props.teams?.find((value) => value.teamId === team.teamId)?.name ?? team.teamId}${team.enabled ? "" : " (비활성)"}`,
													)
													.join(", ")
											: "소속 팀 없음"}
									</td>
									<td data-label="관리">
										<button
											type="button"
											aria-label={`${item.email || item.name || item.userSub} 계정 관리`}
											aria-pressed={selected === item.userSub}
											onClick={() => setSelected(item.userSub)}
										>
											{selected === item.userSub ? "선택됨" : "계정 관리"}
										</button>
									</td>
								</tr>
							))}
						</tbody>
					</table>
				)}
			</section>
			{member.role === "owner" && (
				<UnresolvedAttempts
					config={config}
					session={session}
					member={member}
					onResolved={() => setBudgetRevision((value) => value + 1)}
				/>
			)}
			{target && (
				<AccountDetails
					key={`${target.userSub}:${budgetRevision}`}
					{...props}
					target={target}
				/>
			)}
		</div>
	);
}
function AccountDetails(props: Props & { readonly target: Membership }) {
	const { config, session, member, target, teamId } = props;
	const [keys, setKeys] = useState<VirtualKey[]>([]);
	const [aliases, setAliases] = useState<string[]>([]);
	const [selected, setSelected] = useState<VirtualKey | null>(null);
	const [secret, setSecret] = useState("");
	const [error, setError] = useState("");
	const [busy, setBusy] = useState(true);
	const [revision, setRevision] = useState(0);
	const request = useRef<AbortController | null>(null);
	useEffect(() => {
		const controller = new AbortController();
		request.current = controller;
		void Promise.all([
			loadKeys(config, session, member, controller.signal),
			loadAliases(config, session, member.orgId, controller.signal),
		])
			.then(([items, models]) => {
				if (!controller.signal.aborted) {
					setKeys(items.filter((item) => item.ownerUserSub === target.userSub));
					setAliases(models);
				}
			})
			.catch((failure) => {
				if (!controller.signal.aborted) setError(gatewayMessage(failure));
			})
			.finally(() => {
				if (!controller.signal.aborted) setBusy(false);
			});
		return () => request.current?.abort();
	}, [config, session, member, target]);
	async function mutate(action: (signal: AbortSignal) => Promise<void>) {
		request.current?.abort();
		const controller = new AbortController();
		request.current = controller;
		setBusy(true);
		setError("");
		setSecret("");
		try {
			await action(controller.signal);
		} catch (failure) {
			if (!controller.signal.aborted) setError(gatewayMessage(failure));
		} finally {
			if (!controller.signal.aborted) setBusy(false);
		}
	}
	const canCreate =
		target.enabled &&
		target.teamMemberships.some(
			(team) => team.teamId === teamId && team.enabled,
		);
	return (
		<div className="page-stack">
			<section className="panel">
				<h2>{target.name || target.email || target.userSub}의 API 키</h2>
				<p>계정 식별자: {target.userSub}</p>
				{!canCreate && (
					<p>
						키를 발급하려면 대상 계정이 소속된 팀을 조직 메뉴에서 선택해 주세요.
					</p>
				)}
				<KeyForm
					key={selected?.keyId ?? "new"}
					aliases={aliases}
					existing={selected}
					disabled={busy || (!selected && !canCreate)}
					onSave={(fields) =>
						void mutate(async (signal) => {
							const result = selected
								? await editAccountKey(
										config,
										session,
										member,
										selected,
										fields,
										signal,
									)
								: await createAccountKey(
										config,
										session,
										member,
										target,
										teamId,
										fields,
										signal,
									);
							if (signal.aborted) return;
							if ("secret" in result && typeof result.secret === "string") {
								const { secret: raw, ...metadata } = result;
								setSecret(raw);
								setKeys((previous) => [metadata, ...previous]);
							} else
								setKeys((previous) =>
									previous.map((item) =>
										item.keyId === result.keyId ? result : item,
									),
								);
							setSelected(null);
							setRevision((value) => value + 1);
						})
					}
				/>
				{selected && (
					<button
						type="button"
						disabled={busy}
						onClick={() => setSelected(null)}
					>
						수정 취소
					</button>
				)}
			</section>
			{secret && (
				<section className="panel" aria-label="관리자가 생성한 키">
					<h2>원문 키는 지금만 표시됩니다</h2>
					<p>
						안전하게 전달해 주세요. 계정·팀·조직 또는 화면을 바꾸면 지워집니다.
					</p>
					<code className="secret">{secret}</code>
					<button type="button" onClick={() => setSecret("")}>
						키 표시 닫기
					</button>
				</section>
			)}
			{error && <p role="alert">{error}</p>}
			<section className="panel" aria-busy={busy}>
				<h2>선택 계정의 키 목록</h2>
				{!busy && !keys.length && <p>발급된 키가 없습니다.</p>}
				<div className="table-wrap">
					<table>
						<thead>
							<tr>
								<th>이름</th>
								<th>팀</th>
								<th>모델</th>
								<th>만료</th>
								<th>상태</th>
								<th>관리</th>
							</tr>
						</thead>
						<tbody>
							{keys.map((key) => (
								<tr key={key.keyId}>
									<td>{key.name}</td>
									<td>{key.teamId}</td>
									<td>{key.allowedModels.join(", ")}</td>
									<td>{key.expiresAt}</td>
									<td>{key.enabled ? "사용 가능" : "폐기됨"}</td>
									<td>
										<button
											type="button"
											disabled={busy || !key.enabled}
											onClick={() => {
												setSecret("");
												setSelected(key);
											}}
										>
											수정
										</button>
										<button
											type="button"
											disabled={busy || !key.enabled}
											onClick={() =>
												void mutate(async (signal) => {
													await revokeKey(config, session, key, signal);
													if (!signal.aborted) {
														setKeys((previous) =>
															previous.map((item) =>
																item.keyId === key.keyId
																	? {
																			...item,
																			enabled: false,
																			version: item.version + 1,
																		}
																	: item,
															),
														);
														setSelected(null);
													}
												})
											}
										>
											폐기
										</button>
									</td>
								</tr>
							))}
						</tbody>
					</table>
				</div>
			</section>
			{member.role === "owner" && (
				<Budgets key={revision} {...props} keys={keys} />
			)}
		</div>
	);
}
function KeyForm({
	aliases,
	existing,
	disabled,
	onSave,
}: {
	readonly aliases: string[];
	readonly existing: VirtualKey | null;
	readonly disabled: boolean;
	readonly onSave: (
		fields: Pick<VirtualKey, "name" | "allowedModels" | "expiresAt">,
	) => void;
}) {
	const [name, setName] = useState(existing?.name ?? "");
	const [models, setModels] = useState(existing?.allowedModels ?? []);
	const [initialExpires] = useState(() => {
		if (!existing) return "";
		const date = new Date(existing.expiresAt);
		return new Date(date.getTime() - date.getTimezoneOffset() * 60_000)
			.toISOString()
			.slice(0, 16);
	});
	const [expires, setExpires] = useState(initialExpires);
	const [error, setError] = useState("");
	return (
		<form
			className="form-stack"
			onSubmit={(event) => {
				event.preventDefault();
				const date = new Date(
					existing && expires === initialExpires ? existing.expiresAt : expires,
				);
				if (!Number.isFinite(date.getTime()) || date.getTime() <= Date.now()) {
					setError("미래의 유효한 만료 일시를 입력해 주세요.");
					return;
				}
				setError("");
				onSave({ name, allowedModels: models, expiresAt: date.toISOString() });
			}}
		>
			<label>
				키 이름
				<input
					required
					maxLength={256}
					value={name}
					onChange={(event) => setName(event.target.value)}
				/>
			</label>
			<label>
				허용 모델 (여러 개 선택 가능)
				<select
					multiple
					required
					value={models}
					onChange={(event) =>
						setModels(
							Array.from(
								event.target.selectedOptions,
								(option) => option.value,
							),
						)
					}
				>
					{Array.from(
						new Set([...aliases, ...(existing?.allowedModels ?? [])]),
					).map((alias) => (
						<option key={alias}>{alias}</option>
					))}
				</select>
			</label>
			<label>
				만료 일시 (현지 시간)
				<input
					type="datetime-local"
					required
					value={expires}
					onChange={(event) => setExpires(event.target.value)}
				/>
			</label>
			{error && <p role="alert">{error}</p>}
			<button
				className="primary"
				type="submit"
				disabled={disabled || !models.length}
			>
				{existing ? "키 변경 저장" : "계정 키 생성"}
			</button>
		</form>
	);
}
function Budgets(
	props: Props & { readonly target: Membership; readonly keys: VirtualKey[] },
) {
	const { config, session, member, target, teamId, keys } = props;
	const [policies, setPolicies] = useState<Policy[] | null>(null);
	const [keyId, setKeyId] = useState("");
	const [error, setError] = useState("");
	useEffect(() => {
		const controller = new AbortController();
		void loadPolicies(config, session, member, controller.signal)
			.then((items) => {
				if (!controller.signal.aborted) setPolicies(items);
			})
			.catch((failure) => {
				if (!controller.signal.aborted) setError(gatewayMessage(failure));
			});
		return () => controller.abort();
	}, [config, session, member]);
	const scopes: [Policy["scope"], string, string][] = [
		["organization", member.orgId, "조직"],
		["account", target.userSub, "선택 계정"],
	];
	if (teamId) scopes.push(["team", teamId, "현재 팀"]);
	if (keyId && keys.some((key) => key.keyId === keyId))
		scopes.push(["key", keyId, "선택 키"]);
	return (
		<section className="page-stack" aria-label="예산 관리">
			<h2>월 예산 관리</h2>
			<p>
				계정 합산은 배포 이후 요청부터 누적됩니다. 기존 예약·이력은 변경하지
				않습니다. 추가 제한 없음도 상위 조직·팀의 한도를 따릅니다.
			</p>
			{!teamId && <p>팀 예산은 조직 메뉴에서 팀을 선택하면 표시됩니다.</p>}
			<label>
				예산을 확인할 키
				<select
					value={keyId}
					onChange={(event) => setKeyId(event.target.value)}
				>
					<option value="">키 선택</option>
					{keys.map((key) => (
						<option key={key.keyId} value={key.keyId}>
							{key.name}
						</option>
					))}
				</select>
			</label>
			{error && <p role="alert">{error}</p>}
			{policies &&
				scopes.map(([scope, subjectId, label]) => {
					const policy =
						policies.find(
							(item) => item.scope === scope && item.subjectId === subjectId,
						) ??
						(scope === "account"
							? {
									orgId: member.orgId,
									scope,
									subjectId,
									monthlyBudgetMicrodollars: null,
									rpm: null,
									version: 0,
								}
							: null);
					return policy ? (
						<BudgetPanel
							key={`${scope}:${subjectId}`}
							{...props}
							initial={policy}
							label={label}
						/>
					) : (
						<p role="alert" key={scope}>
							{label} 정책이 없습니다. 새로고침해 주세요.
						</p>
					);
				})}
		</section>
	);
}
function BudgetPanel({
	config,
	session,
	member,
	initial,
	label,
}: Props & { readonly initial: Policy; readonly label: string }) {
	const [policy, setPolicy] = useState(initial);
	const [balance, setBalance] = useState<Balance | null>(null);
	const [amount, setAmount] = useState(
		initial.monthlyBudgetMicrodollars === null
			? ""
			: microdollarsToDollars(initial.monthlyBudgetMicrodollars),
	);
	const [unlimited, setUnlimited] = useState(
		initial.monthlyBudgetMicrodollars === null,
	);
	const [busy, setBusy] = useState(true);
	const [error, setError] = useState("");
	const request = useRef<AbortController | null>(null);
	useEffect(() => {
		const controller = new AbortController();
		request.current = controller;
		void loadPolicyBalance(config, session, member, policy, controller.signal)
			.then((value) => {
				if (!controller.signal.aborted) setBalance(value);
			})
			.catch((failure) => {
				if (!controller.signal.aborted) setError(gatewayMessage(failure));
			})
			.finally(() => {
				if (!controller.signal.aborted) setBusy(false);
			});
		return () => request.current?.abort();
	}, [config, session, member, policy]);
	async function save() {
		let value: number | null;
		try {
			value = unlimited ? null : dollarsToMicrodollars(amount);
		} catch (failure) {
			setError(
				failure instanceof Error ? failure.message : "금액을 확인해 주세요.",
			);
			return;
		}
		request.current?.abort();
		const controller = new AbortController();
		request.current = controller;
		setBusy(true);
		setError("");
		try {
			const updated = await savePolicy(
				config,
				session,
				member,
				policy,
				value,
				controller.signal,
			);
			if (!controller.signal.aborted) {
				setBalance(null);
				setPolicy(updated);
			}
		} catch (failure) {
			if (!controller.signal.aborted) {
				if (failure instanceof GatewayError && failure.status === 409) {
					setBalance(null);
					try {
						const { policy: latest, balance: latestBalance } =
							await reloadBudget(
								config,
								session,
								member,
								policy,
								controller.signal,
							);
						if (controller.signal.aborted) return;
						setPolicy(latest);
						setBalance(latestBalance);
						setUnlimited(latest.monthlyBudgetMicrodollars === null);
						setAmount(
							latest.monthlyBudgetMicrodollars === null
								? ""
								: microdollarsToDollars(latest.monthlyBudgetMicrodollars),
						);
						setError(
							"다른 변경이 있어 최신 정책과 잔액을 불러왔습니다. 금액을 확인·수정한 뒤 직접 다시 저장해 주세요.",
						);
					} catch (refreshFailure) {
						if (!controller.signal.aborted)
							setError(
								`최신 정보 조회 실패: ${gatewayMessage(refreshFailure)} 화면을 새로고침해 주세요.`,
							);
						return;
					}
				} else setError(gatewayMessage(failure));
				setBusy(false);
			}
		}
	}
	const money = (value: number | null) =>
		value === null ? "추가 제한 없음" : `$${microdollarsToDollars(value)}`;
	return (
		<section className="panel" aria-label={`${label} 예산`} aria-busy={busy}>
			<h3>{label} 예산</h3>
			{balance && (
				<>
					<dl>
						<dt>한도</dt>
						<dd>{money(balance.limit)}</dd>
						<dt>사용</dt>
						<dd>{money(balance.used)}</dd>
						<dt>예약</dt>
						<dd>{money(balance.reserved)}</dd>
						<dt>가용</dt>
						<dd>{money(balance.available)}</dd>
					</dl>
					{balance.limit === 0 && (
						<p role="alert">
							{label} 한도가 0이므로 요청이 차단됩니다. 하위 한도를 높여도
							해제되지 않습니다.
						</p>
					)}
				</>
			)}
			<form
				className="form-stack"
				onSubmit={(event) => {
					event.preventDefault();
					void save();
				}}
			>
				{policy.scope !== "organization" && (
					<label>
						<input
							type="checkbox"
							checked={unlimited}
							onChange={(event) => setUnlimited(event.target.checked)}
						/>
						추가 제한 없음
					</label>
				)}
				<label>
					{label} 월 한도 (USD)
					<input
						inputMode="decimal"
						required={!unlimited}
						disabled={unlimited}
						value={amount}
						onChange={(event) => setAmount(event.target.value)}
					/>
				</label>
				<button type="submit" disabled={busy}>
					예산 저장
				</button>
			</form>
			{error && <p role="alert">{error}</p>}
		</section>
	);
}
