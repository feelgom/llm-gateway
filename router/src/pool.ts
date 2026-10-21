import { randomUUID } from "node:crypto";
import { setTimeout } from "node:timers/promises";
import {
	ConditionalCheckFailedException,
	TransactionCanceledException,
} from "@aws-sdk/client-dynamodb";
import { ResourceNotFoundException } from "@aws-sdk/client-lambda-microvms";
import {
	DeleteCommand,
	type DynamoDBDocumentClient,
	GetCommand,
	PutCommand,
	TransactWriteCommand,
	UpdateCommand,
} from "@aws-sdk/lib-dynamodb";
import { GatewayError } from "./intake.js";
import {
	type Microvms,
	type PoolConfig,
	parseSlot,
	runInput,
	type Slot,
} from "./microvms.js";

export type RequestOwner = {
	readonly requestId: string;
	readonly attemptId: string;
	readonly expiresAt: number;
};
export type Permit = RequestOwner & {
	readonly slot: number;
	readonly permit: number;
	readonly generation: string;
};
export type Allocation = {
	readonly permit: Permit;
	readonly endpoint: URL;
	readonly token: string;
};

export class Pool {
	constructor(
		readonly db: DynamoDBDocumentClient,
		readonly config: PoolConfig,
		readonly vms: Microvms,
	) {}
	async read(slot: number, signal: AbortSignal): Promise<Slot | undefined> {
		const response = await this.db.send(
			new GetCommand({
				TableName: this.config.poolTable,
				Key: { pk: `SLOT#${slot}`, sk: "META" },
				ConsistentRead: true,
			}),
			{ abortSignal: signal },
		);
		if (!response.Item) return undefined;
		if (
			!parseSlot(response.Item) ||
			response.Item.clientToken !== response.Item.runInput.clientToken
		)
			throw new GatewayError(503, "runtime_unavailable");
		return response.Item;
	}
	async prepare(slot: number, signal: AbortSignal): Promise<Slot | undefined> {
		let record = await this.read(slot, signal);
		if (record?.microvmId) {
			const observed = record;
			const vm = await this.vms
				.inspect(record.microvmId, signal)
				.catch((error: unknown) => {
					// Run registers before expiresAt; wait another full VM lifetime before trusting absence.
					if (
						error instanceof ResourceNotFoundException &&
						(observed.status === "ready" || observed.status === "draining") &&
						observed.runInput.maximumDurationInSeconds === 28800 &&
						this.vms.now() >= observed.expiresAt + 28800
					)
						return undefined;
					throw error;
				});
			if (vm && vm.microvmId !== record.microvmId)
				throw new GatewayError(503, "runtime_unavailable");
			if (!vm || vm.state === "TERMINATED") {
				try {
					await this.db.send(
						new DeleteCommand({
							TableName: this.config.poolTable,
							Key: { pk: record.pk, sk: "META" },
							ConditionExpression: "generation = :generation",
							ExpressionAttributeValues: { ":generation": record.generation },
						}),
						{ abortSignal: signal },
					);
					record = undefined;
				} catch (error) {
					if (!(error instanceof ConditionalCheckFailedException)) throw error;
					record = await this.read(slot, signal);
				}
			}
		}
		if (!record) {
			const generation = randomUUID();
			record = {
				pk: `SLOT#${slot}`,
				sk: "META",
				generation,
				clientToken: generation,
				status: "provisioning",
				createdAt: this.vms.now(),
				expiresAt: this.vms.now() + 28800,
				runInput: runInput(this.config, slot, generation),
			};
			try {
				await this.db.send(
					new PutCommand({
						TableName: this.config.poolTable,
						Item: record,
						ConditionExpression: "attribute_not_exists(pk)",
					}),
					{ abortSignal: signal },
				);
			} catch (error) {
				if (!(error instanceof ConditionalCheckFailedException)) throw error;
				record = await this.read(slot, signal);
				if (!record) throw new GatewayError(503, "runtime_unavailable");
			}
		}
		if (record.expiresAt <= this.vms.now() + 960) {
			await this.db.send(
				new UpdateCommand({
					TableName: this.config.poolTable,
					Key: { pk: record.pk, sk: "META" },
					UpdateExpression: "SET #status = :draining",
					ConditionExpression: "generation = :generation",
					ExpressionAttributeNames: { "#status": "status" },
					ExpressionAttributeValues: {
						":draining": "draining",
						":generation": record.generation,
					},
				}),
				{ abortSignal: signal },
			);
			return undefined;
		}
		if (record.status === "draining") return undefined;
		if (record.status === "provisioning") {
			if (!record.microvmId) await this.vms.run(record, signal);
			// Only the Run hook can publish readiness and the physical VM identity.
			while (true) {
				record = await this.read(slot, signal);
				if (record?.status === "ready") break;
				await setTimeout(100, undefined, { signal });
			}
		}
		return record;
	}
	async acquire(owner: RequestOwner, signal: AbortSignal): Promise<Allocation> {
		if (owner.expiresAt - 120 <= this.vms.now())
			throw new GatewayError(504, "gateway_timeout");
		const readiness = AbortSignal.any([signal, AbortSignal.timeout(30000)]);
		for (let slot = 0; slot < 3; slot++) {
			const record = await this.prepare(slot, readiness);
			if (!record) continue;
			for (let permit = 0; permit < 8; permit++) {
				const now = this.vms.now();
				if (owner.expiresAt - 120 <= now)
					throw new GatewayError(504, "gateway_timeout");
				const claim = { ...owner, slot, permit, generation: record.generation };
				try {
					await this.db.send(
						new TransactWriteCommand({
							TransactItems: [
								{
									ConditionCheck: {
										TableName: this.config.poolTable,
										Key: { pk: record.pk, sk: "META" },
										ConditionExpression:
											"generation = :g AND #s = :ready AND expiresAt > :drain",
										ExpressionAttributeNames: { "#s": "status" },
										ExpressionAttributeValues: {
											":g": record.generation,
											":ready": "ready",
											":drain": now + 960,
										},
									},
								},
								{
									Put: {
										TableName: this.config.poolTable,
										Item: {
											pk: record.pk,
											sk: `PERMIT#${permit}`,
											generation: claim.generation,
											requestId: owner.requestId,
											attemptId: owner.attemptId,
											expiresAt: owner.expiresAt,
										},
										ConditionExpression:
											"attribute_not_exists(pk) OR expiresAt <= :now",
										ExpressionAttributeValues: { ":now": now },
									},
								},
							],
						}),
						{ abortSignal: signal },
					);
				} catch (error) {
					if (
						error instanceof TransactionCanceledException &&
						error.CancellationReasons?.every((reason) =>
							[
								"None",
								"ConditionalCheckFailed",
								"TransactionConflict",
							].includes(reason.Code ?? ""),
						)
					)
						continue;
					throw error;
				}
				try {
					return {
						permit: claim,
						...(await this.vms.destination(record, readiness)),
					};
				} catch (error) {
					await this.release(claim);
					throw error;
				}
			}
		}
		throw new GatewayError(429, "gateway_capacity_exceeded");
	}
	async release(permit: Permit): Promise<boolean> {
		try {
			await this.db.send(
				new DeleteCommand({
					TableName: this.config.poolTable,
					Key: { pk: `SLOT#${permit.slot}`, sk: `PERMIT#${permit.permit}` },
					ConditionExpression:
						"generation = :g AND requestId = :r AND attemptId = :a",
					ExpressionAttributeValues: {
						":g": permit.generation,
						":r": permit.requestId,
						":a": permit.attemptId,
					},
				}),
				{ abortSignal: AbortSignal.timeout(5000) },
			);
			return true;
		} catch (error) {
			if (error instanceof ConditionalCheckFailedException) return false;
			throw error;
		}
	}
}
