import { useEffect, useId, useRef, useState } from "react";
import { version } from "../../package.json";
import type { Membership } from "../api/client";

export const navigation = [
	{ path: "dashboard", label: "대시보드", admin: false },
	{ path: "keys", label: "API 키", admin: false },
	{ path: "accounts", label: "구성원", admin: true },
	{ path: "organization", label: "조직·팀", admin: true },
	{ path: "models", label: "모델", admin: false },
	{ path: "usage", label: "사용 내역", admin: true },
	{ path: "playground", label: "플레이그라운드", admin: false },
	{ path: "guide", label: "연동 가이드", admin: false },
] as const;

export const roleLabels = {
	owner: "소유자",
	admin: "관리자",
	member: "구성원",
} as const;

type Props = {
	readonly canManageTeams?: boolean;
	readonly route: string;
	readonly role: Membership["role"] | undefined;
	readonly profile: {
		readonly name: string | null;
		readonly email: string | null;
	} | null;
	readonly onLogout: () => void;
	readonly onNavigate: () => void;
};

export function Header({
	route,
	role,
	profile,
	onLogout,
	onNavigate,
	canManageTeams = false,
}: Props) {
	const [open, setOpen] = useState(false);
	const [managementOpen, setManagementOpen] = useState(false);
	const header = useRef<HTMLElement>(null);
	const menuButton = useRef<HTMLButtonElement>(null);
	const managementButton = useRef<HTMLButtonElement>(null);
	const management = useRef<HTMLDivElement>(null);
	const content = useRef<HTMLDivElement>(null);
	const id = useId();
	const canManage = role === "owner" || role === "admin";
	const name = profile?.name || profile?.email || "조직 계정";

	useEffect(() => {
		if (!open && !managementOpen) return;
		const escapePressed = (event: KeyboardEvent) => {
			if (event.key !== "Escape") return;
			if (managementOpen) {
				setManagementOpen(false);
				managementButton.current?.focus();
			} else if (open) {
				setOpen(false);
				menuButton.current?.focus();
			}
		};
		const outside = (event: Event) => {
			if (!(event.target instanceof Node)) return;
			if (!management.current?.contains(event.target)) setManagementOpen(false);
			if (!header.current?.contains(event.target)) setOpen(false);
		};
		document.addEventListener("keydown", escapePressed);
		document.addEventListener("pointerdown", outside);
		document.addEventListener("focusin", outside);
		return () => {
			document.removeEventListener("keydown", escapePressed);
			document.removeEventListener("pointerdown", outside);
			document.removeEventListener("focusin", outside);
		};
	}, [open, managementOpen]);

	useEffect(() => {
		const wide = window.matchMedia("(min-width: 1280px)");
		const resized = () => {
			if (!wide.matches && content.current?.contains(document.activeElement))
				menuButton.current?.focus();
			else if (wide.matches && document.activeElement === menuButton.current)
				content.current?.querySelector<HTMLAnchorElement>("a")?.focus();
			else if (
				management.current
					?.querySelector(".management-links")
					?.contains(document.activeElement)
			)
				managementButton.current?.focus();
			setOpen(false);
			setManagementOpen(false);
		};
		wide.addEventListener("change", resized);
		return () => wide.removeEventListener("change", resized);
	}, []);

	useEffect(() => {
		const node = header.current;
		const navigate = (event: MouseEvent) => {
			if (!(event.target instanceof Element) || !event.target.closest("a"))
				return;
			setOpen(false);
			setManagementOpen(false);
			onNavigate();
		};
		node?.addEventListener("click", navigate);
		return () => node?.removeEventListener("click", navigate);
	}, [onNavigate]);

	return (
		<header className="topbar" ref={header}>
			<a className="brand" href="#dashboard">
				LLM Gateway
			</a>
			<button
				className="header-toggle"
				type="button"
				ref={menuButton}
				aria-expanded={open}
				aria-controls={`${id}-navigation`}
				onClick={() => {
					setOpen(!open);
					setManagementOpen(false);
				}}
			>
				<NavigationIcon name="menu" />
				메뉴
			</button>
			<div
				className="header-content"
				id={`${id}-navigation`}
				ref={content}
				data-open={open}
			>
				<nav className="primary-nav" aria-label="주 메뉴">
					{navigation
						.filter(
							(item) =>
								item.path !== "accounts" &&
								(!item.admin ||
									canManage ||
									(item.path === "organization" && canManageTeams)),
						)
						.map((item) => (
							<a
								key={item.path}
								href={`#${item.path}`}
								aria-current={route === item.path ? "page" : undefined}
							>
								<NavigationIcon name={item.path} />
								{item.label}
							</a>
						))}
				</nav>
				<div className="header-tools">
					<span className="header-language" title="한국어">
						<NavigationIcon name="language" />
						<span aria-hidden="true">KO</span>
						<span className="visually-hidden">언어: 한국어</span>
					</span>
					<span className="header-version" title={`앱 버전 ${version}`}>
						<span className="visually-hidden">앱 버전 </span>v{version}
					</span>
					{canManage && (
						<div className="header-management" ref={management}>
							<button
								type="button"
								ref={managementButton}
								aria-expanded={managementOpen}
								aria-controls={`${id}-management`}
								onClick={() => setManagementOpen(!managementOpen)}
							>
								<NavigationIcon name="settings" />
								관리
								<NavigationIcon name="chevron" />
							</button>
							{managementOpen && (
								<div className="management-links" id={`${id}-management`}>
									<a href="#accounts">
										<strong>
											{role === "owner" ? "계정·키·예산 관리" : "계정·키 관리"}
										</strong>
										<span>
											{role === "owner"
												? "계정 선택 후 키와 월 예산을 관리합니다."
												: "계정 선택 후 키를 관리합니다."}
										</span>
									</a>
								</div>
							)}
						</div>
					)}
					<div className="header-profile">
						<NavigationIcon name="profile" />
						<div className="profile-copy">
							<div className="profile-heading">
								<strong title={name}>{name}</strong>
								{role && <span>{roleLabels[role]}</span>}
							</div>
							{profile?.email && (
								<span className="profile-email" title={profile.email}>
									{profile.email}
								</span>
							)}
						</div>
					</div>
					<button
						className="header-logout"
						type="button"
						aria-label="로그아웃"
						title="로그아웃"
						onClick={onLogout}
					>
						<NavigationIcon name="logout" />
					</button>
				</div>
			</div>
		</header>
	);
}

const iconPaths = {
	organization: "M3 21V3h12v18M15 9h6v12M7 7h4M7 11h4M7 15h4",
	dashboard: "M4 19V11M10 19V5M16 19v-8M22 19V3",
	keys: "M14 5a5 5 0 1 1-3 9l-7 7H1v-3l7-7a5 5 0 0 1 6-6Zm3 3h.01",
	accounts:
		"M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2M16 3a4 4 0 0 1 0 8M22 21v-2a4 4 0 0 0-3-3.87M13 7a4 4 0 1 1-8 0 4 4 0 0 1 8 0Z",
	models:
		"M8 3v3M16 3v3M8 18v3M16 18v3M3 8h3M3 16h3M18 8h3M18 16h3M6 6h12v12H6ZM10 10h4v4h-4Z",
	usage: "M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01",
	playground: "M4 3h16v14H9l-5 4V3ZM8 8h8M8 12h5",
	guide:
		"M12 5v16M12 5C9 3 5 3 2 4v15c3-1 7-1 10 2 3-3 7-3 10-2V4c-3-1-7-1-10 1Z",
	menu: "M3 6h18M3 12h18M3 18h18",
	language:
		"M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0ZM3 12h18M12 3c4 5 4 13 0 18-4-5-4-13 0-18Z",
	settings:
		"m9 3-1 3-3 1-2 3 2 2-1 4 3 2 3-1 3 3 3-2v-3l3-2-1-4-3-1-1-4Zm6 9a3 3 0 1 1-6 0 3 3 0 0 1 6 0Z",
	chevron: "m7 10 5 5 5-5",
	profile: "M16 7a4 4 0 1 1-8 0 4 4 0 0 1 8 0ZM4 21v-2a8 8 0 0 1 16 0v2",
	logout: "M9 3H3v18h6M9 12h12m-4-4 4 4-4 4",
} as const;

export function NavigationIcon({
	name,
}: {
	readonly name: keyof typeof iconPaths;
}) {
	return (
		<svg
			className="nav-icon"
			viewBox="0 0 24 24"
			fill="none"
			stroke="currentColor"
			strokeWidth="1.7"
			strokeLinecap="round"
			strokeLinejoin="round"
			aria-hidden="true"
		>
			<path d={iconPaths[name]} />
		</svg>
	);
}
