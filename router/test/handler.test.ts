import { Writable } from "node:stream";
import type { LambdaFunctionURLEvent } from "aws-lambda";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { Intake } from "../src/intake.js";
import { transport } from "../src/transport.js";
import { fixture } from "./fixture.js";
import { contract, seed } from "./intake-fixture.js";

vi.stubGlobal("awslambda", {
	streamifyResponse: (callback: unknown) => callback,
});
const { route } = await import("../src/handler.js");

import { event } from "./handler-event.js";

describe("router public boundary", () => {
	let f: Awaited<ReturnType<typeof fixture>>;
	beforeAll(async () => {
		f = await fixture();
	}, 30000);
	afterAll(async () => {
		await f.cleanup();
	});
	function dependencies() {
		return {
			pool: f.pool,
			intake: new Intake(f.db, "control"),
			upstream: transport,
			origin: "https://ui.example.com",
			now: () => f.state.now,
			respond: (stream: Writable) => stream,
		};
	}
	async function invoke(input: LambdaFunctionURLEvent) {
		const chunks: Buffer[] = [];
		let statusCode = 0;
		let headers: Record<string, string> = {};
		const output = new Writable({
			write(chunk, _encoding, callback) {
				chunks.push(Buffer.from(chunk));
				callback();
			},
		});
		await route(input, output, {
			...dependencies(),
			respond: (stream, metadata) => {
				statusCode = metadata.statusCode;
				headers = metadata.headers;
				return stream;
			},
		});
		return { statusCode, headers, body: Buffer.concat(chunks).toString() };
	}
	it.each(contract.cases.filter((c) => c.status !== 200))(
		"returns $status without Run when $name",
		async (scenario) => {
			// Given
			await seed(f.db, scenario);
			const before = f.state.runCalls.length;
			// When
			const result = await invoke(
				event({ authorization: `Bearer ${contract.secret}` }),
			);
			// Then
			expect(result.statusCode).toBe(scenario.status);
			expect(f.state.runCalls).toHaveLength(before);
		},
	);
	it.each(["", "Bearer invalid", `Bearer sk-gw-${"☃".repeat(43)}`])(
		"rejects invalid key %s before allocation",
		async (authorization) => {
			// Given / When
			const result = await invoke(event({ authorization }));
			// Then
			expect(result.statusCode).toBe(401);
			expect(f.state.machines.size).toBe(0);
		},
	);
	it.each([
		["{", 400],
		["[]", 400],
		[JSON.stringify({ content: "한".repeat(400000) }), 413],
	])("rejects malformed or oversized body", async (body, status) => {
		// Given / When
		if (typeof body !== "string") throw new Error("invalid fixture");
		const result = await invoke(event({}, body));
		// Then
		expect(result.statusCode).toBe(status);
	});
	it("rejects invalid UTF8 and forged base64 when decoded", async () => {
		// Given / When
		const result = await invoke({
			...event({}, Buffer.from([0xff]).toString("base64")),
			isBase64Encoded: true,
		});
		// Then
		expect(result.statusCode).toBe(400);
	});
	it.each(["https://attacker.example", "http://localhost:5173"])(
		"does not reflect nonconfigured Origin %s when rejecting requests",
		async (origin) => {
			// Given / When
			const result = await invoke(event({ origin }));
			// Then
			expect(result.headers["access-control-allow-origin"]).toBeUndefined();
		},
	);
});
