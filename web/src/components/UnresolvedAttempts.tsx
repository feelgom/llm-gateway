import { useEffect, useRef, useState } from "react";
import {
	loadUnresolvedAttempts,
	resolveAttempt,
	type UnresolvedAttempt,
} from "../api/attempts";
import type { Membership } from "../api/client";
import type { AppConfig } from "../api/config";
import {
	dollarsToMicrodollars,
	gatewayMessage,
	microdollarsToDollars,
} from "../api/playground";
import type { Session } from "../auth/session";

type Props = {
	readonly config: AppConfig;
	readonly session: Session;
	readonly member: Membership;
	readonly onResolved: () => void;
};
export function UnresolvedAttempts(props: Props) {
	const [revision, setRevision] = useState(0);
	if (!props.member.enabled || props.member.role !== "owner") return null;
	return (
		<AttemptList
			key={`${props.member.orgId}:${props.member.userSub}:${revision}`}
			{...props}
			reload={() => setRevision((value) => value + 1)}
		/>
	);
}
function AttemptList({
	config,
	session,
	member,
	onResolved,
	reload,
}: Props & { readonly reload: () => void }) {
	const [items, setItems] = useState<UnresolvedAttempt[]>([]);
	const [error, setError] = useState("");
	const [busy, setBusy] = useState(true);
	const request = useRef<AbortController | null>(null);
	useEffect(() => {
		const controller = new AbortController();
		request.current = controller;
		setBusy(true);
		setError("");
		setItems([]);
		void loadUnresolvedAttempts(config, session, member, controller.signal)
			.then((value) => {
				if (!controller.signal.aborted) setItems(value);
			})
			.catch((failure) => {
				if (!controller.signal.aborted) setError(gatewayMessage(failure));
			})
			.finally(() => {
				if (!controller.signal.aborted) setBusy(false);
			});
		return () => request.current?.abort();
	}, [config, session, member]);
	if (!member.enabled || member.role !== "owner") return null;
	return (
		<section
			className="panel page-stack"
			aria-label="미확정 요청 조정"
			aria-busy={busy}
		>
			<h2>미확정 요청 조정</h2>
			<p>
				미확정 예약금은 증거에 따른 명시적 정산 전까지 유지됩니다. 진행 중인
				요청은 조정할 수 없습니다.
			</p>
			<button type="button" disabled={busy} onClick={() => reload()}>
				미확정 요청 새로고침
			</button>
			{busy && <p role="status">요청 확인 중</p>}
			{error && <p role="alert">{error}</p>}
			{!busy && !error && !items.length && <p>미확정 요청이 없습니다.</p>}
			{items.map((item) => (
				<form
					className="form-stack"
					key={`${item.attemptId}:${item.revision}`}
					aria-label={`${item.attemptId} 정산`}
					onSubmit={(event) => {
						event.preventDefault();
						const data = new FormData(event.currentTarget);
						let knownCost: number;
						try {
							knownCost = dollarsToMicrodollars(
								String(data.get("knownCost") ?? ""),
							);
						} catch (failure) {
							setError(
								failure instanceof Error
									? failure.message
									: "금액을 확인해 주세요.",
							);
							return;
						}
						const controller = new AbortController();
						request.current?.abort();
						request.current = controller;
						setBusy(true);
						setError("");
						void resolveAttempt(
							config,
							session,
							member,
							item,
							{
								knownCost,
								reason: String(data.get("reason") ?? ""),
								evidenceReference: String(data.get("evidenceReference") ?? ""),
							},
							controller.signal,
						)
							.then(() => {
								if (!controller.signal.aborted) {
									reload();
									onResolved();
								}
							})
							.catch((failure) => {
								if (!controller.signal.aborted)
									setError(gatewayMessage(failure));
							})
							.finally(() => {
								if (!controller.signal.aborted) setBusy(false);
							});
					}}
				>
					<h3>{item.attemptId}</h3>
					<p>
						{item.model} · {item.status} · 예약 $
						{microdollarsToDollars(item.reservedCost)}
					</p>
					{item.status === "unknown" && (
						<>
							<label>
								확정 비용 (USD)
								<input
									name="knownCost"
									required
									inputMode="decimal"
									disabled={busy}
								/>
							</label>
							<label>
								조정 사유
								<input name="reason" required maxLength={256} disabled={busy} />
							</label>
							<label>
								증거 참조
								<input
									name="evidenceReference"
									required
									maxLength={256}
									disabled={busy}
								/>
							</label>
							<button type="submit" disabled={busy}>
								증거에 따라 정산
							</button>
						</>
					)}
				</form>
			))}
		</section>
	);
}
