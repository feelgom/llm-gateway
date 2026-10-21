import { useEffect, useState } from "react";
import type { Context, Membership } from "../api/client";
import type { AppConfig } from "../api/config";
import {
	GatewayError,
	gatewayMessage,
	microdollarsToDollars,
} from "../api/playground";
import {
	kstTime,
	loadUsage,
	recentUsagePeriod,
	type UsagePeriod,
	usagePeriod,
} from "../api/usage";
import { type Session, SessionError } from "../auth/session";
import { StatusPanel } from "../components/StatusPanel";
import { Audit } from "./Audit";

type Props = {
	readonly config: AppConfig;
	readonly session: Session;
	readonly context: Context;
	readonly teamId: string;
	readonly onSessionExpired: () => void;
};

export function Usage(props: Props) {
	const member = props.context.membership;
	if (!member?.enabled || member.role === "member")
		return (
			<StatusPanel
				title="접근 권한이 없습니다"
				message="사용 내역은 조직 소유자와 관리자만 조회할 수 있습니다."
				error
			/>
		);
	return (
		<UsageContent
			key={`${member.orgId}:${member.userSub}:${props.teamId}`}
			{...props}
			member={member}
		/>
	);
}

function UsageContent(props: Props & { readonly member: Membership }) {
	const [period, setPeriod] = useState(() => recentUsagePeriod());
	const [from, setFrom] = useState(period.from.slice(0, 16));
	const [to, setTo] = useState(period.to.slice(0, 16));
	const [invalid, setInvalid] = useState(false);
	const [tab, setTab] = useState("requests");
	const [keyInput, setKeyInput] = useState("");
	const [keyId, setKeyId] = useState("");
	const [cursor, setCursor] = useState<string | null>(null);
	const [revision, setRevision] = useState(0);
	return (
		<div className="page-stack">
			<section className="panel page-stack">
				<h2>사용 내역 조회</h2>
				<section className="actions" aria-label="기록 종류">
					{[
						["requests", "요청 기록"],
						["audit", "감사 기록"],
					].map(([value, label]) => (
						<button
							type="button"
							key={value}
							aria-pressed={tab === value}
							onClick={() => {
								setTab(value ?? "requests");
								setCursor(null);
							}}
						>
							{label}
						</button>
					))}
				</section>
				<p className="muted">
					기본 최근 7일 · UTC 기준 시작 시각 포함, 종료 시각 제외 · 최대 90일
				</p>
				<form
					className="form-stack usage-filters"
					onSubmit={(event) => {
						event.preventDefault();
						const next = usagePeriod(from, to);
						setInvalid(!next);
						if (!next) return;
						setCursor(null);
						setKeyId(keyInput.trim());
						setPeriod(next);
						setRevision((value) => value + 1);
					}}
				>
					<label>
						시작 시각 (UTC)
						<input
							type="datetime-local"
							value={from}
							onChange={(event) => setFrom(event.target.value)}
							required
						/>
					</label>
					<label>
						종료 시각 (UTC)
						<input
							type="datetime-local"
							value={to}
							onChange={(event) => setTo(event.target.value)}
							required
						/>
					</label>
					{tab === "requests" && (
						<label>
							키 식별자
							<input
								value={keyInput}
								onChange={(event) => setKeyInput(event.target.value)}
								placeholder="전체 키"
							/>
						</label>
					)}
					<button type="submit">기간 적용</button>
					{invalid && (
						<p role="alert">
							종료 시각은 시작 시각보다 늦어야 하며, 기간은 90일 이하여야
							합니다.
						</p>
					)}
				</form>
				<p className="muted">
					조회 범위:{" "}
					{tab === "audit"
						? "조직 전체 (팀·키 필터 미적용)"
						: props.teamId
							? (props.context.teams.find(
									(team) => team.teamId === props.teamId,
								)?.name ?? props.teamId)
							: "조직 전체"}{" "}
					· 팀은 상단에서 변경할 수 있습니다.
				</p>
			</section>
			{tab === "audit" ? (
				<Audit
					key={`${period.from}:${period.to}:${revision}`}
					config={props.config}
					session={props.session}
					member={props.member}
					period={period}
					onSessionExpired={props.onSessionExpired}
				/>
			) : (
				<UsageResults
					key={`${period.from}:${period.to}:${keyId}:${cursor}:${revision}`}
					{...props}
					period={period}
					keyId={keyId}
					cursor={cursor}
					next={setCursor}
					retry={() => setRevision((value) => value + 1)}
				/>
			)}
		</div>
	);
}

function UsageResults({
	config,
	session,
	member,
	teamId,
	period,
	keyId,
	cursor,
	onSessionExpired,
	next,
	retry,
}: Props & {
	readonly member: Membership;
	readonly period: UsagePeriod;
	readonly keyId: string;
	readonly cursor: string | null;
	readonly next: (cursor: string | null) => void;
	readonly retry: () => void;
}) {
	const [page, setPage] = useState<Awaited<
		ReturnType<typeof loadUsage>
	> | null>(null);
	const [error, setError] = useState("");
	useEffect(() => {
		const controller = new AbortController();
		setPage(null);
		setError("");
		void loadUsage(
			config,
			session,
			member,
			teamId,
			period,
			cursor,
			controller.signal,
			keyId,
		)
			.then((value) => {
				if (!controller.signal.aborted) setPage(value);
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
	}, [
		config,
		session,
		member,
		teamId,
		period,
		cursor,
		keyId,
		onSessionExpired,
	]);
	if (error)
		return (
			<StatusPanel
				title="사용 내역을 불러오지 못했습니다"
				message={error}
				error
				retry={retry}
			/>
		);
	if (!page)
		return (
			<StatusPanel
				title="사용 내역 확인 중"
				message="선택한 기간과 팀의 기록을 불러오고 있습니다."
			/>
		);
	return (
		<section className="panel page-stack">
			<h2>요청 기록</h2>
			<p className="muted">
				{period.from} 이상 · {period.to} 미만
			</p>
			<p className="muted">
				시도별 최신 상태이며 비동기로 반영되어 최근 기록이 늦게 나타날 수
				있습니다. 비용 미확정과 토큰 미집계는 0을 뜻하지 않습니다.
			</p>
			{page.items.length === 0 ? (
				<StatusPanel
					title={
						cursor ? "다음 기록이 없습니다" : "조회된 사용 내역이 없습니다"
					}
					message="선택한 기간과 팀의 기록을 모두 확인했습니다."
				/>
			) : (
				// biome-ignore lint/a11y/noNoninteractiveTabindex: Keyboard users must scroll the overflow table.
				<section className="table-wrap" tabIndex={0} aria-label="사용 내역 표">
					<table className="usage-table">
						<caption>최근순 · 현재 페이지 최대 50건 · 비용 USD</caption>
						<thead>
							<tr>
								{[
									"시각 (KST) / 요청",
									"팀 / 키",
									"모델 / 제공자",
									"상태",
									"입력 / 출력 토큰",
									"캐시 읽기 / 쓰기 / 추론 토큰",
									"확정 비용",
									"지연 (ms) / 오류",
								].map((label) => (
									<th key={label} scope="col">
										{label}
									</th>
								))}
							</tr>
						</thead>
						<tbody>
							{page.items.map((item) => (
								<tr key={item.attemptId}>
									<td>
										{kstTime(item.createdAt)}
										<br />
										{item.requestId}
										<br />
										<span className="muted">시도: {item.attemptId}</span>
									</td>
									<td>
										{item.teamId}
										<br />
										{item.keyId}
									</td>
									<td>
										{item.model}
										<br />
										{item.provider}
									</td>
									<td>
										{
											{
												reserved: "예약",
												dispatched: "전송",
												settled: "정산",
												unknown: "미확정",
												released: "해제",
											}[item.status]
										}
									</td>
									<td>
										{item.tokens.input?.toLocaleString("ko-KR") ?? "미집계"} /{" "}
										{item.tokens.output?.toLocaleString("ko-KR") ?? "미집계"}
									</td>
									<td>
										{item.tokens.cacheRead?.toLocaleString("ko-KR") ?? "미집계"}{" "}
										/{" "}
										{item.tokens.cacheWrite?.toLocaleString("ko-KR") ??
											"미집계"}{" "}
										/{" "}
										{item.tokens.reasoning?.toLocaleString("ko-KR") ?? "미집계"}
									</td>
									<td>
										{item.knownCost === null
											? "미확정"
											: microdollarsToDollars(item.knownCost)}
									</td>
									<td>
										{item.latencyMs?.toLocaleString("ko-KR") ?? "미집계"} /{" "}
										{item.errorCode ?? "없음"}
									</td>
								</tr>
							))}
						</tbody>
					</table>
				</section>
			)}
			<div className="actions">
				{cursor && (
					<button type="button" onClick={() => next(null)}>
						첫 페이지
					</button>
				)}
				{page.nextCursor && (
					<button type="button" onClick={() => next(page.nextCursor)}>
						다음 페이지
					</button>
				)}
			</div>
		</section>
	);
}
