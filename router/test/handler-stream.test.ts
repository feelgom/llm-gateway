import { EventEmitter, once } from "node:events";
import {
	createServer,
	get,
	type IncomingHttpHeaders,
	ServerResponse,
} from "node:http";
import { Writable } from "node:stream";
import { GetCommand } from "@aws-sdk/lib-dynamodb";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { Intake } from "../src/intake.js";
import type { Permit } from "../src/pool.js";
import { transport } from "../src/transport.js";
import { evidence } from "./evidence.js";
import { close, fixture, listen } from "./fixture.js";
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
	it("streams the first SSE chunk before the final chunk through real localhost HTTP and strips forged headers", async () => {
		// Given: final data cannot be produced until the public client receives first data.
		await seed(f.db, { name: "valid", status: 200 });
		const finish = new EventEmitter();
		const finished = once(finish, "finish");
		let upstreamHeaders: IncomingHttpHeaders = {};
		let claimed: Permit | undefined;
		const upstream = createServer(async (req, res) => {
			upstreamHeaders = req.headers;
			res.writeHead(200, { "content-type": "text/event-stream" });
			res.write('data: {"delta":"first"}\n\n');
			await finished;
			res.end("data: [DONE]\n\n");
		});
		const destination = await listen(upstream);
		const publicServer = createServer(async (_req, res) => {
			try {
				await route(
					event({
						authorization: `Bearer ${contract.secret}`,
						host: "attacker.example",
						"x-aws-proxy-auth": "forged",
						"x-aws-proxy-port": "8081",
						"x-gateway-slot": "999",
						"x-gateway-request-id": "forged",
						"provider-url": "https://attacker.example",
						origin: "https://ui.example.com",
					}),
					res,
					{
						...dependencies(),
						pool: {
							acquire: async (owner, signal) => {
								const result = await f.pool.acquire(owner, signal);
								claimed = result.permit;
								return { ...result, endpoint: destination };
							},
							release: (permit) => f.pool.release(permit),
						},
						respond: (stream, metadata) => {
							if (!(stream instanceof ServerResponse))
								throw new Error("HTTP surface required");
							stream.writeHead(metadata.statusCode, metadata.headers);
							return stream;
						},
					},
				);
			} catch (error) {
				res.destroy(error instanceof Error ? error : undefined);
			}
		});
		const url = await listen(publicServer);
		try {
			// When
			const response = await new Promise<import("node:http").IncomingMessage>(
				(resolve, reject) => {
					get(url, resolve).once("error", reject);
				},
			);
			const iterator = response[Symbol.asyncIterator]();
			const first = await iterator.next();
			const firstAt = performance.now();
			expect(String(first.value)).toContain("first");
			expect(String(first.value)).not.toContain("[DONE]");
			finish.emit("finish");
			let remaining = "";
			for await (const chunk of { [Symbol.asyncIterator]: () => iterator })
				remaining += String(chunk);
			// Then
			expect(remaining).toContain("[DONE]");
			evidence("http-stream", {
				surface:
					"production route + real localhost HTTP client/server + real DDB Local",
				firstChunkBeforeFinalProduction: true,
				firstChunkAtMs: firstAt,
				completedAtMs: performance.now(),
				finalPresent: remaining.includes("[DONE]"),
				responseStatus: response.statusCode,
				gatewayPort: url.port,
				upstreamPort: destination.port,
				runtime: "synthetic SSE fixture, not AWS MicroVM",
			});
			expect(upstreamHeaders["x-aws-proxy-auth"]).toBe("synthetic-jwe");
			expect(upstreamHeaders["x-aws-proxy-port"]).toBe("8080");
			expect(upstreamHeaders["x-gateway-slot"]).toBe("0");
			expect(upstreamHeaders["x-gateway-request-id"]).not.toBe("forged");
			expect(upstreamHeaders["host"]).toBe(destination.host);
			expect(upstreamHeaders["provider-url"]).toBeUndefined();
			expect(response.headers["access-control-allow-origin"]).toBe(
				"https://ui.example.com",
			);
			if (!claimed) throw new Error("permit missing");
			const row = await f.db.send(
				new GetCommand({
					TableName: "pool",
					Key: { pk: `SLOT#${claimed.slot}`, sk: `PERMIT#${claimed.permit}` },
					ConsistentRead: true,
				}),
			);
			expect(row.Item?.["requestId"]).toBe(claimed.requestId);
			await f.pool.release(claimed);
		} finally {
			finish.emit("finish");
			await close(publicServer);
			await close(upstream);
		}
	});
	it("keeps the lease when upstream disconnects after dispatch", async () => {
		// Given
		await seed(f.db, { name: "valid", status: 200 });
		let claimed: Permit | undefined;
		const upstream = createServer((req) => req.socket.destroy());
		const destination = await listen(upstream);
		const output = new Writable({
			write(_chunk, _encoding, done) {
				done();
			},
		});
		try {
			// When
			await route(
				event({ authorization: `Bearer ${contract.secret}` }),
				output,
				{
					...dependencies(),
					pool: {
						acquire: async (owner, signal) => {
							const result = await f.pool.acquire(owner, signal);
							claimed = result.permit;
							return { ...result, endpoint: destination };
						},
						release: (permit) => f.pool.release(permit),
					},
				},
			);
			// Then
			if (!claimed) throw new Error("permit missing");
			const row = await f.db.send(
				new GetCommand({
					TableName: "pool",
					Key: { pk: `SLOT#${claimed.slot}`, sk: `PERMIT#${claimed.permit}` },
					ConsistentRead: true,
				}),
			);
			expect(row.Item?.["requestId"]).toBe(claimed.requestId);
			await f.pool.release(claimed);
		} finally {
			await close(upstream);
		}
	});
});
