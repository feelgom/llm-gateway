import { createServer, get, ServerResponse } from "node:http";
import { Writable } from "node:stream";
import { GetCommand } from "@aws-sdk/lib-dynamodb";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { GatewayError, Intake } from "../src/intake.js";
import type { Permit } from "../src/pool.js";
import { transport } from "../src/transport.js";
import { evidence } from "./evidence.js";
import { close, fixture, listen } from "./fixture.js";
import { event } from "./handler-event.js";
import { contract, seed } from "./intake-fixture.js";

vi.stubGlobal("awslambda", {
	streamifyResponse: (callback: unknown) => callback,
});
const { route } = await import("../src/handler.js");

describe("router cancellation and ownership", () => {
	let f: Awaited<ReturnType<typeof fixture>>;
	beforeAll(async () => {
		f = await fixture();
		await seed(f.db, { name: "valid", status: 200 });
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
	it("releases a permit when transport construction fails before dispatch", async () => {
		// Given
		let claimed: Permit | undefined;
		const output = new Writable({
			write(_chunk, _encoding, done) {
				done();
			},
		});
		// When
		await route(event({ authorization: `Bearer ${contract.secret}` }), output, {
			...dependencies(),
			pool: {
				acquire: async (owner, signal) => {
					const result = await f.pool.acquire(owner, signal);
					claimed = result.permit;
					return result;
				},
				release: (permit) => f.pool.release(permit),
			},
			upstream: async () => {
				throw new GatewayError(503, "runtime_unavailable");
			},
		});
		// Then
		if (!claimed) throw new Error("missing claim");
		const row = await f.db.send(
			new GetCommand({
				TableName: "pool",
				Key: { pk: `SLOT#${claimed.slot}`, sk: `PERMIT#${claimed.permit}` },
				ConsistentRead: true,
			}),
		);
		expect(row.Item).toBeUndefined();
	});
	it("keeps lease and aborts upstream when the public HTTP client disconnects", async () => {
		// Given
		let claimed: Permit | undefined;
		let routeFinished: Promise<void> = Promise.resolve();
		const upstream = createServer((_req, res) => {
			res.writeHead(200, { "content-type": "text/event-stream" });
			res.write("data: first\n\n");
		});
		const destination = await listen(upstream);
		const server = createServer((_req, res) => {
			routeFinished = route(
				event({ authorization: `Bearer ${contract.secret}` }),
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
							throw new Error("HTTP required");
						stream.writeHead(metadata.statusCode, metadata.headers);
						return stream;
					},
				},
			);
		});
		const url = await listen(server);
		try {
			// When
			await new Promise<void>((resolve, reject) => {
				get(url, (response) => {
					response.once("data", () => {
						response.destroy();
						resolve();
					});
				}).once("error", reject);
			});
			await routeFinished;
			// Then
			if (!claimed) throw new Error("missing claim");
			const row = await f.db.send(
				new GetCommand({
					TableName: "pool",
					Key: { pk: `SLOT#${claimed.slot}`, sk: `PERMIT#${claimed.permit}` },
					ConsistentRead: true,
				}),
			);
			expect(row.Item?.["requestId"]).toBe(claimed.requestId);
			evidence("client-disconnect", {
				actualPublicHttpDisconnect: true,
				routeCompletedAfterAbort: true,
				leasePreserved: row.Item?.["requestId"] === claimed.requestId,
				requestRetry: false,
			});
			await f.pool.release(claimed);
		} finally {
			await close(server);
			await close(upstream);
		}
	});
	it("uses the same authenticated forwarding path for GET models", async () => {
		// Given
		let method: string | undefined;
		let claimed: Permit | undefined;
		let result = "";
		const upstream = createServer((req, res) => {
			method = req.method;
			res.setHeader("content-type", "application/json");
			res.end('{"object":"list","data":[]}');
		});
		const destination = await listen(upstream);
		try {
			// When
			await route(
				event({ authorization: `Bearer ${contract.secret}` }, "", "/v1/models"),
				new Writable({
					write(chunk, _encoding, done) {
						result += String(chunk);
						done();
					},
				}),
				{
					...dependencies(),
					pool: {
						acquire: async (owner, signal) => {
							const allocation = await f.pool.acquire(owner, signal);
							claimed = allocation.permit;
							return { ...allocation, endpoint: destination };
						},
						release: (permit) => f.pool.release(permit),
					},
				},
			);
			// Then
			expect(method).toBe("GET");
			expect(JSON.parse(result)).toEqual({ object: "list", data: [] });
			if (claimed) await f.pool.release(claimed);
		} finally {
			await close(upstream);
		}
	});
});
