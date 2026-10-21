import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { once } from "node:events";
import { createServer, type Server } from "node:http";
import { setTimeout } from "node:timers/promises";
import {
	CreateTableCommand,
	DynamoDBClient,
	ListTablesCommand,
} from "@aws-sdk/client-dynamodb";
import { LambdaMicrovmsClient } from "@aws-sdk/client-lambda-microvms";
import { DynamoDBDocumentClient, UpdateCommand } from "@aws-sdk/lib-dynamodb";
import { Microvms } from "../src/microvms.js";
import { Pool } from "../src/pool.js";
import { parseHook, parseRun, type Run } from "./aws-schema.js";
import { evidence } from "./evidence.js";

export async function listen(server: Server): Promise<URL> {
	server.listen(0, "127.0.0.1");
	await once(server, "listening");
	const address = server.address();
	if (!address || typeof address === "string")
		throw new Error("missing listener");
	return new URL(`http://127.0.0.1:${address.port}`);
}
export async function close(server: Server): Promise<void> {
	server.closeAllConnections();
	await new Promise<void>((resolve, reject) =>
		server.close((error) => (error ? reject(error) : resolve())),
	);
}

export async function fixture() {
	const container = `minimum-router-${randomUUID()}`;
	execFileSync(
		"docker",
		[
			"run",
			"--rm",
			"-d",
			"--name",
			container,
			"-p",
			"127.0.0.1::8000",
			"amazon/dynamodb-local:3.3.0",
			"-jar",
			"DynamoDBLocal.jar",
			"-inMemory",
			"-sharedDb",
		],
		{ stdio: "pipe" },
	);
	const endpoint = `http://${execFileSync("docker", ["port", container, "8000/tcp"], { encoding: "utf8" }).trim()}`;
	const credentials = {
		accessKeyId: "synthetic",
		secretAccessKey: "synthetic",
	};
	const client = new DynamoDBClient({
		endpoint,
		region: "ap-northeast-1",
		credentials,
		maxAttempts: 3,
	});
	const db = DynamoDBDocumentClient.from(client);
	const config = {
		poolTable: "pool",
		controlTable: "control",
		ledgerTable: "ledger",
		region: "ap-northeast-1",
		imageIdentifier:
			"arn:aws:lambda:ap-northeast-1:123456789012:microvm-image:fixture",
		imageVersion: "1",
		executionRoleArn: "arn:aws:iam::123456789012:role/fixture",
	};
	try {
		let ready = false;
		for (let attempt = 0; attempt < 100; attempt++) {
			try {
				await client.send(new ListTablesCommand({}));
				ready = true;
				break;
			} catch (error) {
				if (!(error instanceof Error)) throw error;
				await setTimeout(100);
			}
		}
		if (!ready) throw new Error("DDB Local startup deadline");
		for (const TableName of ["pool", "control"])
			await client.send(
				new CreateTableCommand({
					TableName,
					BillingMode: "PAY_PER_REQUEST",
					KeySchema: [
						{ AttributeName: "pk", KeyType: "HASH" },
						{ AttributeName: "sk", KeyType: "RANGE" },
					],
					AttributeDefinitions: [
						{ AttributeName: "pk", AttributeType: "S" },
						{ AttributeName: "sk", AttributeType: "S" },
					],
				}),
			);
	} catch (error) {
		client.destroy();
		execFileSync("docker", ["rm", "-f", container]);
		throw error;
	}
	const faults: {
		inspectFailure: { code: string; status: number } | undefined;
		beforeMissing: (() => Promise<void>) | undefined;
	} = { inspectFailure: undefined, beforeMissing: undefined };
	const state = {
		...faults,
		now: 1800000000,
		loseRunResponses: 0,
		register: true,
		runCalls: [] as Run[],
		tokenCalls: 0,
		tokenPorts: [] as unknown[],
		tokenMinutes: [] as unknown[],
		machines: new Map<
			string,
			{ readonly microvmId: string; readonly input: Run; state: string }
		>(),
	};
	const server = createServer((req, res) => {
		void (async () => {
			const buffers: Buffer[] = [];
			for await (const chunk of req) buffers.push(Buffer.from(chunk));
			const body: unknown = buffers.length
				? JSON.parse(Buffer.concat(buffers).toString())
				: {};
			res.setHeader("content-type", "application/json");
			if (req.method === "POST" && req.url === "/2025-09-09/microvms") {
				if (!parseRun(body)) throw new Error("invalid synthetic AWS Run wire");
				state.runCalls.push(body);
				let vm = state.machines.get(body.clientToken);
				if (!vm) {
					vm = {
						microvmId: `mvm-${randomUUID()}`,
						input: body,
						state: "RUNNING",
					};
					state.machines.set(body.clientToken, vm);
				}
				if (JSON.stringify(vm.input) !== JSON.stringify(body))
					throw new Error("idempotency mismatch");
				const hook: unknown = JSON.parse(body.runHookPayload);
				if (!parseHook(hook)) throw new Error("invalid hook");
				if (state.register)
					await db.send(
						new UpdateCommand({
							TableName: "pool",
							Key: { pk: `SLOT#${hook.slot}`, sk: "META" },
							UpdateExpression: "SET microvmId = :id, #s = :ready",
							ConditionExpression:
								"generation = :g AND (#s = :provisioning OR #s = :ready) AND (attribute_not_exists(microvmId) OR microvmId = :id) AND expiresAt > :now",
							ExpressionAttributeNames: { "#s": "status" },
							ExpressionAttributeValues: {
								":id": vm.microvmId,
								":ready": "ready",
								":provisioning": "provisioning",
								":g": hook.generation,
								":now": state.now,
							},
						}),
					);
				if (state.loseRunResponses > 0) {
					state.loseRunResponses--;
					req.socket.destroy();
					return;
				}
				res.end(
					JSON.stringify({
						microvmId: vm.microvmId,
						state: vm.state,
						endpoint: "https://synthetic.amazonaws.com",
					}),
				);
				return;
			}
			if (req.url?.endsWith("/auth-token")) {
				state.tokenCalls++;
				if (body && typeof body === "object") {
					state.tokenPorts.push(Reflect.get(body, "allowedPorts"));
					state.tokenMinutes.push(Reflect.get(body, "expirationInMinutes"));
				}
				res.end(
					JSON.stringify({
						authToken: { "X-aws-proxy-auth": "synthetic-jwe" },
					}),
				);
				return;
			}
			const vm = [...state.machines.values()].find((vm) =>
				req.url?.endsWith(`/${vm.microvmId}`),
			);
			if (state.inspectFailure) {
				res.statusCode = state.inspectFailure.status;
				res.setHeader("x-amzn-errortype", state.inspectFailure.code);
				res.end(JSON.stringify({ message: state.inspectFailure.code }));
				return;
			}
			if (!vm) {
				await state.beforeMissing?.();
				res.statusCode = 404;
				res.setHeader("x-amzn-errortype", "ResourceNotFoundException");
				res.end(JSON.stringify({ message: "MicroVM not found" }));
				return;
			}
			res.end(
				JSON.stringify({
					microvmId: vm.microvmId,
					state: vm.state,
					endpoint: "https://synthetic.amazonaws.com",
					imageArn: config.imageIdentifier,
					imageVersion: "1",
					maximumDurationInSeconds: 28800,
					startedAt: state.now,
				}),
			);
		})().catch(() => {
			res.statusCode = 500;
			res.end("{}");
		});
	});
	const awsEndpoint = await listen(server);
	const sdk = new LambdaMicrovmsClient({
		region: config.region,
		credentials,
		endpoint: awsEndpoint.href,
		maxAttempts: 1,
	});
	const vms = new Microvms(sdk, () => state.now);
	const pool = new Pool(db, config, vms);
	return {
		db,
		config,
		pool,
		state,
		container,
		endpoint,
		async cleanup() {
			await close(server);
			sdk.destroy();
			client.destroy();
			execFileSync("docker", ["rm", "-f", container], { stdio: "pipe" });
			evidence(`cleanup-${container}`, {
				ownedContainer: container,
				dynamodbEndpoint: endpoint,
				syntheticAwsEndpoint: awsEndpoint.href,
				fixturePid: process.pid,
				serverClosed: !server.listening,
				clientsDestroyed: true,
				containerRemoveExit: 0,
			});
		},
	};
}
