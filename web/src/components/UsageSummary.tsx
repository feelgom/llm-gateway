import { useEffect, useState } from "react";
import type { Membership } from "../api/client";
import type { AppConfig } from "../api/config";
import { loadUsageSummary, type UsageSummary } from "../api/dashboard";
import {
	GatewayError,
	gatewayMessage,
	microdollarsToDollars,
} from "../api/playground";
import { kstTime, recentUsagePeriod } from "../api/usage";
import { type Session, SessionError } from "../auth/session";
import { StatusPanel } from "./StatusPanel";

type Props = {
	readonly config: AppConfig;
	readonly session: Session;
	readonly member: Membership;
	readonly teamId: string;
	readonly onSessionExpired: () => void;
};
export function UsageAnalytics(props: Props) {
	const [days, setDays] = useState(7);
	const [keyInput, setKeyInput] = useState("");
	const [keyId, setKeyId] = useState("");
	const [revision, setRevision] = useState(0);
	return (
		<section className="panel page-stack" aria-label="기간별 사용량">
			<h2>기간별 사용량</h2>
			<p className="muted">
				선택한 {props.teamId ? "팀" : "조직 전체"}의 기간 집계 · 이번 UTC 월
				예산과 별도입니다.
			</p>
			<form
				className="usage-filters"
				onSubmit={(event) => {
					event.preventDefault();
					setKeyId(keyInput.trim());
					setRevision((value) => value + 1);
				}}
			>
				<label>
					조회 기간
					<select
						value={days}
						onChange={(event) => setDays(Number(event.target.value))}
					>
						{[7, 30, 90].map((value) => (
							<option key={value} value={value}>
								최근 {value}일
							</option>
						))}
					</select>
				</label>
				<label>
					집계 키 식별자
					<input
						value={keyInput}
						onChange={(event) => setKeyInput(event.target.value)}
						placeholder="전체 키"
					/>
				</label>
				<button type="submit">집계 적용</button>
			</form>
			<SummaryResults
				key={`${props.member.orgId}:${props.teamId}:${days}:${keyId}:${revision}`}
				{...props}
				days={days}
				keyId={keyId}
				retry={() => setRevision((value) => value + 1)}
			/>
		</section>
	);
}
function SummaryResults({
	config,
	session,
	member,
	teamId,
	days,
	keyId,
	onSessionExpired,
	retry,
}: Props & {
	readonly days: number;
	readonly keyId: string;
	readonly retry: () => void;
}) {
	const [period] = useState(() => recentUsagePeriod(days));
	const [data, setData] = useState<UsageSummary | null>(null);
	const [error, setError] = useState("");
	useEffect(() => {
		const controller = new AbortController();
		void loadUsageSummary(
			config,
			session,
			member,
			teamId,
			period,
			controller.signal,
			keyId,
		)
			.then((value) => {
				if (!controller.signal.aborted) setData(value);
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
	}, [config, session, member, teamId, period, keyId, onSessionExpired]);
	if (error)
		return (
			<StatusPanel
				title="기간별 사용량을 불러오지 못했습니다"
				message={error}
				error
				retry={retry}
			/>
		);
	if (!data)
		return (
			<StatusPanel
				title="기간별 사용량 확인 중"
				message="집계 데이터를 불러오고 있습니다."
			/>
		);
	return <UsageSummaryView data={data} />;
}
export function UsageSummaryView({ data }: { readonly data: UsageSummary }) {
	const maximum = Math.max(
		1,
		...data.daily.map((day) => day.knownCostMicrodollars ?? 0),
	);
	return (
		<>
			<p className="muted">
				{kstTime(data.from)} 이상 ~ {kstTime(data.to)} 미만 (KST)
			</p>
			<dl className="balance budget-metrics">
				{(
					[
						[
							"확정 비용 (USD)",
							data.knownCostMicrodollars === null
								? "미확정"
								: microdollarsToDollars(data.knownCostMicrodollars),
						],
						["요청 수", data.requestCount],
						["비용 미확정 요청", data.unknownCount],
						["오류 요청", data.errorCount],
						[
							"오류율",
							data.errorRate === null
								? "집계 없음"
								: `${(data.errorRate * 100).toFixed(1)}%`,
						],
						["지연 p50 (ms)", data.latencyP50Ms ?? "미집계"],
						["지연 p95 (ms)", data.latencyP95Ms ?? "미집계"],
						["지연 표본 수", data.latencySampleCount],
					] as const
				).map(([label, value]) => (
					<div key={label}>
						<dt>{label}</dt>
						<dd>{value}</dd>
					</div>
				))}
			</dl>
			<p className="muted">
				확정 비용은 알려진 금액만 합산합니다. 미확정 비용은 0이 아닙니다. 토큰
				범주는 겹칠 수 있어 합산하지 않습니다.
			</p>
			<dl className="balance budget-metrics">
				{(
					[
						["input", "입력"],
						["output", "출력"],
						["cacheRead", "캐시 읽기"],
						["cacheWrite", "캐시 쓰기"],
						["reasoning", "추론"],
					] as const
				).map(([key, label]) => (
					<div key={key}>
						<dt>{label} 토큰</dt>
						<dd>{data.tokens[key]?.toLocaleString("ko-KR") ?? "미집계"}</dd>
						<dd className="muted">
							미집계 요청 {data.unknownTokens[key] ?? "미집계"}
						</dd>
					</div>
				))}
			</dl>
			<p className="muted">
				데이터 최종 갱신:{" "}
				{data.asOf ? `${kstTime(data.asOf)} KST` : "기록 없음"} · 조회 시각:{" "}
				{kstTime(data.queriedAt)} KST · 비동기 반영으로 최근 기록이 늦게 나타날
				수 있습니다.
			</p>
			{data.requestCount === 0 ? (
				<p role="status">조회된 사용량이 없습니다.</p>
			) : (
				<>
					<h3>일별 확정 비용 (KST)</h3>
					<svg
						className="usage-chart"
						viewBox={`0 0 ${Math.max(data.daily.length, 1) * 32} 120`}
						role="img"
						aria-label="일별 확정 비용 그래프. 날짜별 값은 아래 표에서 확인할 수 있습니다."
					>
						{data.daily.map((day, index) => (
							<g key={day.date}>
								<title>
									{day.date}:{" "}
									{day.knownCostMicrodollars === null
										? "미확정"
										: `USD ${microdollarsToDollars(day.knownCostMicrodollars)}`}{" "}
									· 미확정 {day.unknownCount}건
								</title>
								{day.knownCostMicrodollars !== null && (
									<rect
										x={index * 32 + 4}
										y={110 - (day.knownCostMicrodollars / maximum) * 100}
										width="24"
										height={Math.max(
											1,
											(day.knownCostMicrodollars / maximum) * 100,
										)}
										fill="currentColor"
									/>
								)}
							</g>
						))}
					</svg>
					<p className="muted">
						기록이 있는 날짜만 표시합니다. 비용 전체 미확정인 날은 막대를
						표시하지 않습니다.
					</p>
					<section
						className="table-wrap"
						// biome-ignore lint/a11y/noNoninteractiveTabindex: Keyboard users must scroll the overflow table.
						tabIndex={0}
						aria-label="일별 집계 표"
					>
						<table>
							<caption>일별 집계 · KST 날짜 · USD</caption>
							<thead>
								<tr>
									<th scope="col">날짜</th>
									<th scope="col">확정 비용</th>
									<th scope="col">요청</th>
									<th scope="col">비용 미확정</th>
								</tr>
							</thead>
							<tbody>
								{data.daily.map((day) => (
									<tr key={day.date}>
										<th scope="row">{day.date}</th>
										<td>
											{day.knownCostMicrodollars === null
												? "미확정"
												: microdollarsToDollars(day.knownCostMicrodollars)}
										</td>
										<td>{day.requestCount}</td>
										<td>{day.unknownCount}</td>
									</tr>
								))}
							</tbody>
						</table>
					</section>
				</>
			)}
		</>
	);
}
