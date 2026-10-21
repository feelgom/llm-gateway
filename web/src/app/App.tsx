import { HTTPError } from "ky";
import { useCallback, useEffect, useRef, useState } from "react";
import {
	type Context,
	failureMessage,
	loadContext,
	type Membership,
	type Team,
} from "../api/client";
import type { AppConfig } from "../api/config";
import {
	clearSession,
	completeLogin,
	loginUrl,
	logoutUrl,
	readSession,
	type Session,
	SessionError,
} from "../auth/session";
import {
	Header,
	NavigationIcon,
	navigation,
	roleLabels,
} from "../components/Header";
import { StatusPanel } from "../components/StatusPanel";
import { Accounts } from "../pages/Accounts";
import { Dashboard } from "../pages/Dashboard";
import { Guide } from "../pages/Guide";
import { Keys } from "../pages/Keys";
import { Models } from "../pages/Models";
import { OrganizationManagement } from "../pages/OrganizationManagement";
import { Playground } from "../pages/Playground";
import { Usage } from "../pages/Usage";
import "../styles/app.css";

type View =
	| { readonly kind: "loading" }
	| { readonly kind: "ready"; readonly context: Context }
	| { readonly kind: "error"; readonly message: string };

export function App({ config }: { readonly config: AppConfig }) {
	const [session, setSession] = useState<Session | null>(null);
	const [authReady, setAuthReady] = useState(false);
	const [authMessage, setAuthMessage] = useState(
		"조직 계정으로 로그인해 주세요.",
	);
	const [view, setView] = useState<View>({ kind: "loading" });
	const [route, setRoute] = useState(location.hash.slice(1) || "dashboard");
	const [teamId, setTeamId] = useState("");
	const request = useRef<AbortController | null>(null);
	const heading = useRef<HTMLHeadingElement>(null);
	const initialized = useRef(false);

	const expire = useCallback(() => {
		request.current?.abort();
		clearSession(sessionStorage);
		setSession(null);
		setView({ kind: "loading" });
		setTeamId("");
		setAuthMessage("로그인 시간이 만료되었습니다. 다시 로그인해 주세요.");
	}, []);

	useEffect(() => {
		if (initialized.current) return;
		initialized.current = true;
		const callback = new URLSearchParams(location.search);
		const search = location.search;
		if (callback.has("code") || callback.has("error"))
			history.replaceState(null, "", location.pathname + location.hash);
		const start = async () => {
			try {
				const current =
					callback.has("code") || callback.has("error")
						? await completeLogin(config, search, sessionStorage)
						: readSession(sessionStorage);
				setSession(current);
			} catch (error) {
				if (!(error instanceof Error)) throw error;
				clearSession(sessionStorage);
				setAuthMessage("로그인을 완료하지 못했습니다. 다시 로그인해 주세요.");
			} finally {
				setAuthReady(true);
			}
		};
		void start();
	}, [config]);

	const reload = useCallback(
		async (selectedOrg?: string) => {
			if (!session) return;
			request.current?.abort();
			const controller = new AbortController();
			request.current = controller;
			setView({ kind: "loading" });
			setTeamId("");
			try {
				const context = await loadContext(
					config,
					session,
					controller.signal,
					selectedOrg,
				);
				if (!controller.signal.aborted) setView({ kind: "ready", context });
			} catch (error) {
				if (controller.signal.aborted) return;
				if (
					error instanceof SessionError ||
					(error instanceof HTTPError && error.response.status === 401)
				)
					expire();
				else setView({ kind: "error", message: failureMessage(error) });
			}
		},
		[config, session, expire],
	);

	useEffect(() => {
		if (!session) return;
		void reload();
		const timer = setTimeout(
			expire,
			Math.max(0, session.expiresAt - Date.now()),
		);
		const check = () => {
			if (session.expiresAt <= Date.now()) expire();
		};
		window.addEventListener("focus", check);
		document.addEventListener("visibilitychange", check);
		return () => {
			clearTimeout(timer);
			request.current?.abort();
			window.removeEventListener("focus", check);
			document.removeEventListener("visibilitychange", check);
		};
	}, [session, reload, expire]);

	useEffect(() => {
		const changed = () => setRoute(location.hash.slice(1) || "dashboard");
		window.addEventListener("hashchange", changed);
		return () => window.removeEventListener("hashchange", changed);
	}, []);

	const context = view.kind === "ready" ? view.context : null;
	const role = context?.membership?.role;
	const links = navigation.filter(
		(item) =>
			!item.admin ||
			role === "owner" ||
			role === "admin" ||
			(item.path === "organization" &&
				Boolean(
					context?.membership?.teamMemberships.some(
						(t) => t.enabled && t.isAdmin,
					),
				)),
	);
	const current = links.find((item) => item.path === route);
	const title =
		route === "accounts" && current
			? "구성원"
			: (current?.label ??
				(view.kind === "loading" ? "불러오는 중" : "접근할 수 없는 화면"));
	useEffect(() => {
		document.title = `${session ? title : "로그인"} · LLM Gateway`;
		if (session) heading.current?.focus();
	}, [title, session]);

	const login = async () => {
		try {
			location.assign(await loginUrl(config, sessionStorage));
		} catch (error) {
			if (!(error instanceof Error)) throw error;
			setAuthMessage(
				"로그인을 시작하지 못했습니다. 브라우저 저장소 설정을 확인해 주세요.",
			);
		}
	};

	if (!authReady)
		return (
			<main className="login">
				<StatusPanel title="로그인 확인 중" message="잠시 기다려 주세요." />
			</main>
		);
	if (!session)
		return (
			<main className="login">
				<p className="brand">LLM Gateway</p>
				<h1>조직의 AI를 한곳에서</h1>
				<p role="status">{authMessage}</p>
				<button className="primary" type="button" onClick={() => void login()}>
					조직 계정으로 로그인
				</button>
				<p className="muted">계정이 없다면 조직 관리자에게 문의해 주세요.</p>
			</main>
		);

	return (
		<div className="shell">
			<button
				className="skip-link"
				type="button"
				onClick={() => heading.current?.focus()}
			>
				본문으로 건너뛰기
			</button>
			<Header
				key={`${route}:${context?.organization?.orgId ?? ""}:${teamId}`}
				route={route}
				role={role}
				profile={context?.profile ?? null}
				canManageTeams={Boolean(
					context?.membership?.teamMemberships.some(
						(t) => t.enabled && t.isAdmin,
					),
				)}
				onNavigate={() => heading.current?.focus()}
				onLogout={() => {
					request.current?.abort();
					setSession(null);
					setView({ kind: "loading" });
					setTeamId("");
					location.assign(logoutUrl(config, sessionStorage));
				}}
			/>
			<aside className="sidebar" aria-label="조직 메뉴">
				<div className="selectors">
					<label>
						조직
						<select
							aria-label="조직"
							disabled={!context?.organizations.length}
							value={context?.organization?.orgId ?? ""}
							onChange={(event) => void reload(event.target.value)}
						>
							{!context?.organizations.length && (
								<option value="">선택할 조직 없음</option>
							)}
							{context?.organizations.map((org) => (
								<option key={org.orgId} value={org.orgId}>
									{org.name}
								</option>
							))}
						</select>
					</label>
					<label>
						팀
						<select
							aria-label="팀"
							disabled={!context?.teams.length}
							value={teamId}
							onChange={(event) => setTeamId(event.target.value)}
						>
							<option value="">
								{context?.teams.length ? "전체 소속 팀" : "선택할 팀 없음"}
							</option>
							{context?.teams.map((team) => (
								<option key={team.teamId} value={team.teamId}>
									{team.name}
								</option>
							))}
						</select>
					</label>
				</div>
				{role && (
					<p className="sidebar-role">
						나의 역할 <strong>{roleLabels[role]}</strong>
					</p>
				)}
				<nav className="organization-nav" aria-label="조직 탐색">
					<a
						href="#dashboard"
						aria-current={route === "dashboard" ? "page" : undefined}
					>
						<NavigationIcon name="dashboard" />
						대시보드
					</a>
					{(role === "owner" || role === "admin") && (
						<a
							href="#accounts"
							aria-current={route === "accounts" ? "page" : undefined}
						>
							<NavigationIcon name="accounts" />
							구성원
						</a>
					)}
				</nav>
				<button
					className="sidebar-refresh"
					type="button"
					onClick={() => void reload(context?.organization?.orgId)}
				>
					새로고침
				</button>
				<p className="sidebar-note">조직에 허용된 모델과 API를 사용합니다.</p>
			</aside>
			<div className="workspace">
				<main id="main" className="content" aria-busy={view.kind === "loading"}>
					<div className="page-heading">
						<div>
							<p className="eyebrow">
								{context?.organization?.name ?? "관리 콘솔"}
							</p>
							<h1 tabIndex={-1} ref={heading}>
								{title}
							</h1>
						</div>
					</div>
					{view.kind === "loading" && (
						<StatusPanel
							title="불러오는 중"
							message="조직과 접근 권한을 확인하고 있습니다."
						/>
					)}
					{view.kind === "error" && (
						<StatusPanel
							title="정보를 불러오지 못했습니다"
							message={view.message}
							error
							retry={() => void reload()}
						/>
					)}
					{context && !context.organization && (
						<StatusPanel
							title="아직 소속된 조직이 없습니다"
							message="관리자에게 조직 배정을 요청해 주세요."
						/>
					)}
					{context?.organization && (
						<>
							<section className="context-summary" aria-label="현재 작업 범위">
								<span>
									현재 조직 <strong>{context.organization.name}</strong>
								</span>
								<span>
									팀{" "}
									<strong>
										{context.teams.find((team) => team.teamId === teamId)
											?.name ?? "전체 소속 팀"}
									</strong>
								</span>
							</section>
							{current && context.membership ? (
								<ScopePages
									key={`${context.organization.orgId}:${teamId}`}
									config={config}
									session={session}
									member={context.membership}
									context={context}
									onSessionExpired={expire}
									onReload={reload}
									teamId={teamId}
									teams={context.teams}
									route={route}
								/>
							) : (
								<StatusPanel
									title="접근할 수 없는 화면입니다"
									message="사용 가능한 메뉴에서 화면을 선택해 주세요."
									error
								/>
							)}
						</>
					)}
				</main>
			</div>
		</div>
	);
}

function ScopePages({
	onReload,
	onSessionExpired,
	context,
	config,
	session,
	member,
	teamId,
	teams,
	route,
}: {
	readonly onReload: (orgId?: string) => Promise<void>;
	readonly onSessionExpired: () => void;
	readonly context: Context;
	readonly config: AppConfig;
	readonly session: Session;
	readonly member: Membership;
	readonly teamId: string;
	readonly teams: readonly Team[];
	readonly route: string;
}) {
	const [rawKey, setRawKey] = useState("");
	switch (route) {
		case "organization":
			return (
				<OrganizationManagement
					config={config}
					session={session}
					member={member}
					onReload={onReload}
					onSessionExpired={onSessionExpired}
				/>
			);
		case "models":
			return (
				<Models
					onSessionExpired={onSessionExpired}
					config={config}
					session={session}
					context={context}
					teamId={teamId}
				/>
			);
		case "usage":
			return (
				<Usage
					onSessionExpired={onSessionExpired}
					config={config}
					session={session}
					context={context}
					teamId={teamId}
				/>
			);
		case "dashboard":
			return (
				<Dashboard
					onSessionExpired={onSessionExpired}
					config={config}
					session={session}
					member={member}
					teamId={teamId}
					teams={teams}
				/>
			);
		case "playground":
			return (
				<Playground
					config={config}
					session={session}
					member={member}
					rawKey={rawKey}
					onKey={setRawKey}
				/>
			);
		case "keys":
			return (
				<Keys
					config={config}
					session={session}
					member={member}
					teamId={teamId}
					onUse={(key) => {
						setRawKey(key);
						location.hash = "playground";
					}}
					onRevoke={() => setRawKey("")}
				/>
			);
		case "accounts":
			return (
				<Accounts
					teams={teams}
					config={config}
					session={session}
					member={member}
					teamId={teamId}
				/>
			);
		case "guide":
			return <Guide config={config} />;
		default:
			return null;
	}
}
