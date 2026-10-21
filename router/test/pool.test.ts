import { randomUUID } from "node:crypto";
import { GetCommand, ScanCommand, UpdateCommand } from "@aws-sdk/lib-dynamodb";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import { evidence } from "./evidence.js";
import { fixture } from "./fixture.js";

describe("real DynamoDB pool and synthetic AWS wire", () => {
	let f: Awaited<ReturnType<typeof fixture>>;
	beforeAll(async () => {
		f = await fixture();
	}, 30000);
	afterAll(async () => {
		await f.cleanup();
	});
	const signal = () => AbortSignal.timeout(20000);
	const owner = () => ({
		requestId: randomUUID(),
		attemptId: randomUUID(),
		expiresAt: f.state.now + 960,
	});
	it("rejects an expired request deadline before creating a VM", async () => {
		// Given / When / Then
		await expect(
			f.pool.acquire({ ...owner(), expiresAt: f.state.now + 120 }, signal()),
		).rejects.toMatchObject({ status: 504 });
		expect(f.state.machines.size).toBe(0);
	});
	it("claims exactly 24 permits when 25 requests compete", async () => {
		// Given / When
		const results = await Promise.allSettled(
			Array.from({ length: 25 }, () => f.pool.acquire(owner(), signal())),
		);
		// Then: actual persisted ownership, not SDK call counts.
		const successful = results.filter(
			(result) => result.status === "fulfilled",
		);
		expect(successful).toHaveLength(24);
		const rejected = results.filter((result) => result.status === "rejected");
		expect(rejected).toHaveLength(1);
		expect(rejected[0]?.reason).toMatchObject({
			status: 429,
			code: "gateway_capacity_exceeded",
		});
		const persisted = await f.db.send(
			new ScanCommand({ TableName: "pool", ConsistentRead: true }),
		);
		expect(
			persisted.Items?.filter((item) =>
				String(item["sk"]).startsWith("PERMIT#"),
			),
		).toHaveLength(24);
		expect(f.state.machines.size).toBe(3);
		evidence("capacity", {
			surface: "real DynamoDB Local + synthetic AWS HTTP",
			successful: successful.length,
			capacityStatus: rejected[0]?.reason.status,
			persistedPermits: persisted.Items?.filter((item) =>
				String(item["sk"]).startsWith("PERMIT#"),
			).length,
			physicalSyntheticVMs: f.state.machines.size,
			uniqueOwners: new Set(
				successful.map((result) => result.value.permit.requestId),
			).size,
		});
		for (const result of successful) await f.pool.release(result.value.permit);
	}, 30000);
	it("rejects stale owner release when a lease has been reclaimed", async () => {
		// Given
		const old = await f.pool.acquire(owner(), signal());
		f.state.now += 961;
		const current = await f.pool.acquire(owner(), signal());
		// When / Then
		expect(await f.pool.release(old.permit)).toBe(false);
		const row = await f.db.send(
			new GetCommand({
				TableName: "pool",
				Key: {
					pk: `SLOT#${current.permit.slot}`,
					sk: `PERMIT#${current.permit.permit}`,
				},
				ConsistentRead: true,
			}),
		);
		expect(row.Item?.["requestId"]).toBe(current.permit.requestId);
		expect(
			await f.pool.release({ ...current.permit, generation: randomUUID() }),
		).toBe(false);
		await f.pool.release(current.permit);
	});
	it("reuses identical clientToken after a lost Run response without duplicate VM", async () => {
		// Given
		for (const vm of f.state.machines.values()) vm.state = "TERMINATED";
		f.state.register = false;
		f.state.loseRunResponses = 1;
		await expect(f.pool.acquire(owner(), signal())).rejects.toThrow();
		const lost = f.state.runCalls.at(-1);
		const count = f.state.machines.size;
		f.state.register = true;
		// When
		const recovered = await f.pool.acquire(owner(), signal());
		// Then
		expect(f.state.runCalls.at(-1)).toEqual(lost);
		expect(f.state.machines.size).toBe(count);
		evidence("run-loss", {
			samePersistedRunInput:
				JSON.stringify(f.state.runCalls.at(-1)) === JSON.stringify(lost),
			additionalSyntheticVMs: f.state.machines.size - count,
		});
		await f.pool.release(recovered.permit);
	});
	it("recovers registered microvmId when the Run response is lost", async () => {
		// Given
		for (const vm of f.state.machines.values()) vm.state = "TERMINATED";
		f.state.loseRunResponses = 1;
		await expect(f.pool.acquire(owner(), signal())).rejects.toThrow();
		const runs = f.state.runCalls.length;
		// When
		const recovered = await f.pool.acquire(owner(), signal());
		// Then
		expect(f.state.runCalls).toHaveLength(runs);
		await f.pool.release(recovered.permit);
	});
	it("refreshes a memory-only port-scoped JWE 60 seconds before expiry and resumes a suspended VM", async () => {
		// Given
		const first = await f.pool.acquire(owner(), signal());
		await f.pool.release(first.permit);
		const issued = f.state.tokenCalls;
		f.state.now += 839;
		const cached = await f.pool.acquire(owner(), signal());
		await f.pool.release(cached.permit);
		expect(f.state.tokenCalls).toBe(issued);
		f.state.now += 1;
		for (const vm of f.state.machines.values())
			if (vm.state === "RUNNING") vm.state = "SUSPENDED";
		// When
		const refreshed = await f.pool.acquire(owner(), signal());
		// Then
		expect(refreshed.permit.generation).toBe(first.permit.generation);
		expect(f.state.tokenCalls).toBe(issued + 1);
		expect(f.state.tokenPorts.at(-1)).toEqual([{ port: 8080 }]);
		expect(f.state.tokenMinutes.at(-1)).toBe(15);
		await f.pool.release(refreshed.permit);
	});
	it("drains expired slots and never creates a fourth live VM", async () => {
		// Given
		const active = await Promise.all(
			Array.from({ length: 24 }, () => f.pool.acquire(owner(), signal())),
		);
		for (const allocation of active) await f.pool.release(allocation.permit);
		for (let slot = 0; slot < 3; slot++)
			await f.db.send(
				new UpdateCommand({
					TableName: "pool",
					Key: { pk: `SLOT#${slot}`, sk: "META" },
					UpdateExpression: "SET expiresAt = :e",
					ExpressionAttributeValues: { ":e": f.state.now + 960 },
				}),
			);
		const runs = f.state.runCalls.length;
		// When / Then
		await expect(f.pool.acquire(owner(), signal())).rejects.toMatchObject({
			status: 429,
		});
		expect(f.state.runCalls).toHaveLength(runs);
		expect(
			[...f.state.machines.values()].filter((vm) => vm.state !== "TERMINATED"),
		).toHaveLength(3);
	});
});
