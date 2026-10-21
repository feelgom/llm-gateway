import { useEffect, useRef, useState } from "react";
import type { Membership } from "../api/client";
import type { AppConfig } from "../api/config";
import {
	createKey,
	gatewayMessage,
	loadAliases,
	loadKeys,
	revokeKey,
	type VirtualKey,
} from "../api/playground";
import type { Session } from "../auth/session";

export function Keys({
	config,
	session,
	member,
	teamId,
	onUse,
	onRevoke,
}: {
	readonly config: AppConfig;
	readonly session: Session;
	readonly member: Membership;
	readonly teamId: string;
	readonly onUse: (key: string) => void;
	readonly onRevoke: () => void;
}) {
	const [keys, setKeys] = useState<readonly VirtualKey[]>([]);
	const [aliases, setAliases] = useState<readonly string[]>([]);
	const [alias, setAlias] = useState("");
	const [name, setName] = useState("");
	const [expires, setExpires] = useState("");
	const [secret, setSecret] = useState("");
	const [message, setMessage] = useState("");
	const [error, setError] = useState("");
	const [busy, setBusy] = useState(true);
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
					setKeys(items);
					setAliases(models);
					setAlias(models[0] ?? "");
				}
			})
			.catch((failure: unknown) => {
				if (!controller.signal.aborted) setError(gatewayMessage(failure));
			})
			.finally(() => {
				if (!controller.signal.aborted) setBusy(false);
			});
		return () => request.current?.abort();
	}, [config, session, member]);
	const create = async () => {
		const controller = new AbortController();
		request.current = controller;
		setBusy(true);
		setError("");
		setSecret("");
		setMessage("");
		try {
			const key = await createKey(
				config,
				session,
				member,
				teamId,
				name,
				alias,
				new Date(expires).toISOString(),
				controller.signal,
			);
			if (controller.signal.aborted) return;
			const { secret: raw, ...metadata } = key;
			setKeys((previous) => [metadata, ...previous]);
			setSecret(raw);
			setName("");
		} catch (failure) {
			if (!controller.signal.aborted) setError(gatewayMessage(failure));
		} finally {
			if (!controller.signal.aborted) setBusy(false);
		}
	};
	const revoke = async (key: VirtualKey) => {
		const controller = new AbortController();
		request.current = controller;
		setBusy(true);
		setError("");
		setSecret("");
		setMessage("");
		onRevoke();
		try {
			await revokeKey(config, session, key, controller.signal);
			if (!controller.signal.aborted) {
				setKeys((previous) =>
					previous.map((item) =>
						item.keyId === key.keyId
							? { ...item, enabled: false, version: item.version + 1 }
							: item,
					),
				);
				setMessage("키를 폐기했습니다.");
			}
		} catch (failure) {
			if (!controller.signal.aborted) setError(gatewayMessage(failure));
		} finally {
			if (!controller.signal.aborted) setBusy(false);
		}
	};
	const copy = async () => {
		try {
			await navigator.clipboard.writeText(secret);
			setMessage("키를 복사했습니다. 안전한 곳에 보관해 주세요.");
		} catch (failure) {
			if (!(failure instanceof Error)) throw failure;
			setError("복사하지 못했습니다. 표시된 키를 직접 복사해 주세요.");
		}
	};
	const canCreate = member.teamMemberships.some(
		(team) => team.teamId === teamId && team.enabled,
	);
	return (
		<div className="page-stack">
			<section className="panel">
				<h2>내 API 키 만들기</h2>
				<p>
					선택한 팀에서 본인에게 발급합니다. 원문 키는 생성 직후에만 표시됩니다.
				</p>
				{!canCreate && (
					<p role="status">조직 메뉴에서 현재 소속된 팀을 선택해 주세요.</p>
				)}
				<form
					onSubmit={(event) => {
						event.preventDefault();
						void create();
					}}
					className="form-stack"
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
						허용 모델
						<select
							value={alias}
							onChange={(event) => setAlias(event.target.value)}
							disabled={!aliases.length}
						>
							<option value="" disabled>
								사용 가능한 모델 없음
							</option>
							{aliases.map((item) => (
								<option key={item}>{item}</option>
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
					<button
						type="submit"
						className="primary"
						disabled={busy || !canCreate || !alias}
					>
						키 생성
					</button>
				</form>
			</section>
			{secret && (
				<section className="panel" aria-label="생성된 키">
					<h2>지금 키를 보관해 주세요</h2>
					<p>
						닫거나 화면을 떠나면 원문을 다시 볼 수 없습니다. Playground로 보낸
						키도 새로고침·조직·팀 변경·로그아웃 시 지워집니다.
					</p>
					<code className="secret">{secret}</code>
					<div className="actions">
						<button type="button" onClick={() => void copy()}>
							키 복사
						</button>
						<button type="button" onClick={() => onUse(secret)}>
							Playground에서 사용
						</button>
						<button type="button" onClick={() => setSecret("")}>
							키 표시 닫기
						</button>
					</div>
				</section>
			)}
			{error && <p role="alert">{error}</p>}
			{message && <p role="status">{message}</p>}
			<section className="panel" aria-busy={busy}>
				<h2>API 키 목록</h2>
				{busy && <p role="status">처리 중입니다.</p>}
				{!busy &&
					!error &&
					!keys.filter((key) => !teamId || key.teamId === teamId).length && (
						<p>표시할 키가 없습니다.</p>
					)}
				<ul className="key-list">
					{keys
						.filter((key) => !teamId || key.teamId === teamId)
						.map((key) => (
							<li key={key.keyId}>
								<div>
									<strong>{key.name}</strong>
									<p className="muted">
										{key.ownerUserSub === member.userSub ? "내 키" : "조직 키"}{" "}
										· {key.teamId} · {key.allowedModels.join(", ")}
									</p>
									<p className="muted">
										키 ID {key.keyId} · 만료{" "}
										{new Date(key.expiresAt).toLocaleString()}
									</p>
								</div>
								{key.enabled ? (
									<button
										type="button"
										disabled={busy}
										onClick={() => {
											if (
												window.confirm(
													"이 키를 폐기하면 새 요청에 사용할 수 없습니다. 폐기할까요?",
												)
											)
												void revoke(key);
										}}
									>
										폐기
									</button>
								) : (
									<span>폐기됨</span>
								)}
							</li>
						))}
				</ul>
			</section>
		</div>
	);
}
