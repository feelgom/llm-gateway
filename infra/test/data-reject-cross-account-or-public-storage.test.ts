import { mkdirSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";
import { afterAll, describe, expect, it } from "vitest";
import { ConfigurationError, deploymentConfig } from "../lib/data-stack.js";

const valid = {
	GATEWAY_ACCOUNT: "111111111111",
	CDK_DEFAULT_ACCOUNT: "111111111111",
	CDK_DEFAULT_REGION: "ap-northeast-1",
	GATEWAY_CALLBACK_URL: "https://gateway.example.test/callback",
};
const results: string[] = [];
const rejected = [
	["cross-account", { CDK_DEFAULT_ACCOUNT: "222222222222" }],
	["missing-account", { GATEWAY_ACCOUNT: undefined }],
	["malformed-account", { GATEWAY_ACCOUNT: "11111111111X" }],
	["wrong-region", { CDK_DEFAULT_REGION: "us-east-1" }],
	["public-storage", { GATEWAY_PUBLIC_STORAGE: "true" }],
	["malformed-storage", { GATEWAY_PUBLIC_STORAGE: "FALSE" }],
	["unsafe-callback", { GATEWAY_CALLBACK_URL: "http://example.test/callback" }],
	[
		"credential-callback",
		{ GATEWAY_CALLBACK_URL: "https://user:password@example.test" },
	],
	["invalid-callback", { GATEWAY_CALLBACK_URL: "javascript:alert(1)" }],
] as const;

describe("reject-cross-account-or-public-storage", () => {
	for (const [name, overrides] of rejected)
		it(`rejects ${name} before creating any stack`, () => {
			// Given: untrusted deployment environment with one invalid field.
			const input = { ...valid, ...overrides };
			// When / Then: boundary fails before CDK construction or cloud calls.
			expect(() => deploymentConfig(input)).toThrow(ConfigurationError);
			results.push(name);
		});
});

afterAll(() => {
	const evidence = resolve(
		process.env["E"] ?? "../.omo/evidence/serverless-llm-gateway",
		"task-2",
	);
	mkdirSync(evidence, { recursive: true });
	writeFileSync(
		resolve(evidence, "rejected-config.json"),
		JSON.stringify(
			{
				passed: results.length === rejected.length,
				scenario: "reject-cross-account-or-public-storage",
				results,
				fixture: "synthetic accounts only; no AWS calls",
			},
			null,
			2,
		),
	);
});
