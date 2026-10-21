import { randomUUID } from "node:crypto";
import {
	DeleteCommand,
	GetCommand,
	UpdateCommand,
} from "@aws-sdk/lib-dynamodb";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { fixture } from "./fixture.js";

describe("missing native MicroVM recovery", () => {
	let f: Awaited<ReturnType<typeof fixture>>;
	beforeEach(async () => {
		f = await fixture();
	}, 30000);
	afterEach(async () => {
		await f.cleanup();
	});
	const owner = () => ({
		requestId: randomUUID(),
		attemptId: randomUUID(),
		expiresAt: f.state.now + 960,
	});
	const signal = () => AbortSignal.timeout(20000);
	async function seed() {
		const first = await f.pool.acquire(owner(), signal());
		await f.pool.release(first.permit);
		return first;
	}
	it.each(["ready", "draining"])(
		"replaces a missing %s VM at the conservative lifetime boundary",
		async (status) => {
			// Given
			const first = await seed();
			await f.db.send(
				new UpdateCommand({
					TableName: "pool",
					Key: { pk: "SLOT#0", sk: "META" },
					UpdateExpression: "SET #s = :s",
					ExpressionAttributeNames: { "#s": "status" },
					ExpressionAttributeValues: { ":s": status },
				}),
			);
			f.state.machines.clear();
			f.state.now += 57600;
			// When
			const next = await f.pool.acquire(owner(), signal());
			// Then
			expect(next.permit.generation).not.toBe(first.permit.generation);
			const row = await f.db.send(
				new GetCommand({
					TableName: "pool",
					Key: { pk: "SLOT#0", sk: "META" },
					ConsistentRead: true,
				}),
			);
			expect(row.Item?.["generation"]).toBe(next.permit.generation);
			expect(row.Item?.["status"]).toBe("ready");
			await f.pool.release(next.permit);
		},
	);
	it.each([0, 28801, 57599])(
		"preserves a missing VM before the conservative lifetime boundary at +%i seconds",
		async (elapsed) => {
			// Given
			const first = await seed();
			f.state.machines.clear();
			f.state.now += elapsed;
			// When / Then
			await expect(f.pool.acquire(owner(), signal())).rejects.toMatchObject({
				name: "ResourceNotFoundException",
			});
			expect((await f.pool.read(0, signal()))?.generation).toBe(
				first.permit.generation,
			);
			expect(f.state.machines.size).toBe(0);
		},
	);
	it("preserves expired metadata when the inspect request is aborted", async () => {
		// Given
		const first = await seed();
		f.state.machines.clear();
		f.state.now += 57601;
		const cancel = new AbortController();
		f.state.beforeMissing = async () => {
			cancel.abort();
		};
		// When / Then
		await expect(f.pool.acquire(owner(), cancel.signal)).rejects.toMatchObject({
			name: "AbortError",
		});
		expect((await f.pool.read(0, signal()))?.generation).toBe(
			first.permit.generation,
		);
	});
	it.each([
		{ status: "provisioning", duration: 28800 },
		{ status: "ready", duration: 1 },
	])(
		"preserves missing metadata outside the registered lifetime contract: $status/$duration",
		async ({ status, duration }) => {
			// Given
			const first = await seed();
			await f.db.send(
				new UpdateCommand({
					TableName: "pool",
					Key: { pk: "SLOT#0", sk: "META" },
					UpdateExpression:
						"SET #s = :s, runInput.maximumDurationInSeconds = :d",
					ExpressionAttributeNames: { "#s": "status" },
					ExpressionAttributeValues: { ":s": status, ":d": duration },
				}),
			);
			f.state.machines.clear();
			f.state.now += 57601;
			// When
			await expect(f.pool.acquire(owner(), signal())).rejects.toMatchObject({
				name: "ResourceNotFoundException",
			});
			// Then
			expect((await f.pool.read(0, signal()))?.generation).toBe(
				first.permit.generation,
			);
		},
	);
	it.each([
		{ code: "AccessDeniedException", status: 403 },
		{ code: "ServiceUnavailableException", status: 503 },
	])("preserves expired metadata on $code", async (failure) => {
		// Given
		const first = await seed();
		f.state.now += 57601;
		f.state.inspectFailure = failure;
		// When / Then
		await expect(f.pool.acquire(owner(), signal())).rejects.toMatchObject({
			name: failure.code,
		});
		expect((await f.pool.read(0, signal()))?.generation).toBe(
			first.permit.generation,
		);
		expect(f.state.machines.size).toBe(1);
	});
	it("preserves a concurrent replacement when stale cleanup loses its condition", async () => {
		// Given
		await seed();
		f.state.machines.clear();
		f.state.now += 57601;
		let replacement = "";
		f.state.beforeMissing = async () => {
			f.state.beforeMissing = undefined;
			await f.db.send(
				new DeleteCommand({
					TableName: "pool",
					Key: { pk: "SLOT#0", sk: "META" },
				}),
			);
			const current = await f.pool.acquire(owner(), signal());
			replacement = current.permit.generation;
			await f.pool.release(current.permit);
		};
		// When
		const next = await f.pool.acquire(owner(), signal());
		// Then
		expect(replacement).not.toBe("");
		expect(next.permit.generation).toBe(replacement);
		expect((await f.pool.read(0, signal()))?.generation).toBe(replacement);
		expect(f.state.machines.size).toBe(1);
		await f.pool.release(next.permit);
	});
});
