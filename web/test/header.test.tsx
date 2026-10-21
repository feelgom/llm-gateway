import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { version } from "../package.json";
import type { Membership } from "../src/api/client";
import { Header, navigation } from "../src/components/Header";

function render(
	role: Membership["role"] | undefined,
	profile: { name: string | null; email: string | null } | null = null,
) {
	return renderToStaticMarkup(
		<Header
			route="models"
			role={role}
			profile={profile}
			onLogout={() => {}}
			onNavigate={() => {}}
		/>,
	);
}

function destinations(html: string) {
	const nav = html.match(/<nav[^>]*>(.*?)<\/nav>/)?.[1] ?? "";
	return [...nav.matchAll(/href="#([^"]+)"/g)].map((match) => match[1]);
}

describe("console header", () => {
	it.each(["owner", "admin"] as const)(
		"connects all seven primary destinations for %s",
		(role) => {
			const html = render(role);
			expect(destinations(html)).toEqual([
				"dashboard",
				"keys",
				"organization",
				"models",
				"usage",
				"playground",
				"guide",
			]);
			expect(html).toContain('href="#models" aria-current="page"');
			expect(html).toContain("플레이그라운드");
			expect(html).toContain('-management"');
			expect(navigation.find((item) => item.path === "accounts")).toMatchObject(
				{ admin: true },
			);
		},
	);

	it("does not expose organization administration or usage to members", () => {
		const html = render("member");
		expect(destinations(html)).toEqual([
			"dashboard",
			"keys",
			"models",
			"playground",
			"guide",
		]);
		expect(html).not.toContain('-management"');
	});

	it("renders actual name, email, role and package version without interpreting profile HTML", () => {
		const html = render("owner", {
			name: "<script>real name</script>",
			email: "real@example.test",
		});
		expect(html).toContain("&lt;script&gt;real name&lt;/script&gt;");
		expect(html).not.toContain("<script>");
		expect(html).toContain("real@example.test");
		expect(html).toContain("소유자");
		expect(html).toContain(`v${version}`);
		expect(html).toContain("언어: 한국어");
		expect(html).toContain('aria-label="로그아웃"');
	});

	it("uses the actual email when a name is absent and a neutral label when profile is absent", () => {
		expect(
			render("admin", { name: null, email: "person@example.test" }),
		).toContain('title="person@example.test"');
		const html = render(undefined);
		expect(html).toContain("조직 계정");
		expect(html).not.toContain("profile-email");
		expect(html).not.toContain('-management"');
		expect(html).toContain('aria-expanded="false"');
	});
});
