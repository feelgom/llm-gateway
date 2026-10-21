import { randomUUID } from "node:crypto";
import { Readable, type Writable } from "node:stream";
import { pipeline } from "node:stream/promises";
import { DynamoDBClient } from "@aws-sdk/client-dynamodb";
import { LambdaMicrovmsClient } from "@aws-sdk/client-lambda-microvms";
import { DynamoDBDocumentClient } from "@aws-sdk/lib-dynamodb";
import type { LambdaFunctionURLEvent } from "aws-lambda";
import { bodyBytes, GatewayError, Intake } from "./intake.js";
import { Microvms } from "./microvms.js";
import { type Allocation, Pool } from "./pool.js";
import { transport } from "./transport.js";

export type ResponseMetadata = {
	readonly statusCode: number;
	readonly headers: Record<string, string>;
};
export type RouterDependencies = {
	readonly pool: Pick<Pool, "acquire" | "release">;
	readonly intake: Pick<Intake, "authorize">;
	readonly respond: (output: Writable, metadata: ResponseMetadata) => Writable;
	readonly upstream: typeof transport;
	readonly origin: string;
	readonly now: () => number;
};

export async function route(
	event: LambdaFunctionURLEvent,
	output: Writable,
	deps: RouterDependencies,
): Promise<void> {
	const receivedAt = deps.now();
	const requestId = randomUUID();
	const cancel = new AbortController();
	const signal = AbortSignal.any([cancel.signal, AbortSignal.timeout(840000)]);
	const closed = () => {
		if (!output.writableFinished) cancel.abort();
	};
	output.once("close", closed);
	let allocation: Allocation | undefined;
	let dispatched = false;
	let streaming = false;
	const headers: Record<string, string> = { "x-request-id": requestId };
	const input = Object.fromEntries(
		Object.entries(event.headers).map(([key, value]) => [
			key.toLowerCase(),
			value,
		]),
	);
	const origin = input["origin"];
	if (origin && origin === deps.origin) {
		headers["access-control-allow-origin"] = origin;
		headers["vary"] = "Origin";
		headers["access-control-expose-headers"] = "x-request-id,retry-after";
	}
	try {
		const method = event.requestContext.http.method;
		const path = event.rawPath;
		if (path !== "/v1/models" && path !== "/v1/chat/completions")
			throw new GatewayError(404, "not_found");
		if (method === "OPTIONS") {
			if (!headers["access-control-allow-origin"])
				throw new GatewayError(403, "permission_denied");
			await pipeline(
				// Lambda emits HTTP metadata only on the first write, even for 204.
				Readable.from([""]),
				deps.respond(output, {
					statusCode: 204,
					headers: {
						...headers,
						"access-control-allow-methods": "GET,POST,OPTIONS",
						"access-control-allow-headers":
							"authorization,content-type,idempotency-key",
					},
				}),
				{ signal },
			);
			return;
		}
		if (
			!(
				(method === "GET" && path === "/v1/models") ||
				(method === "POST" && path === "/v1/chat/completions")
			)
		)
			throw new GatewayError(405, "method_not_allowed");
		const body =
			method === "POST"
				? bodyBytes(event.body, event.isBase64Encoded)
				: undefined;
		await deps.intake.authorize(input["authorization"], receivedAt, signal);
		allocation = await deps.pool.acquire(
			{ requestId, attemptId: randomUUID(), expiresAt: receivedAt + 960 },
			signal,
		);
		const permit = allocation.permit;
		const forwarded: Record<string, string> = {
			authorization: input["authorization"] ?? "",
			"content-type": "application/json",
			accept:
				input["accept"] === "text/event-stream"
					? "text/event-stream"
					: "application/json",
			"x-aws-proxy-auth": allocation.token,
			"x-aws-proxy-port": "8080",
			"x-gateway-slot": String(permit.slot),
			"x-gateway-permit": String(permit.permit),
			"x-gateway-generation": permit.generation,
			"x-gateway-request-id": permit.requestId,
			"x-gateway-attempt-id": permit.attemptId,
		};
		if (input["idempotency-key"] !== undefined)
			forwarded["idempotency-key"] = input["idempotency-key"];
		const response = await deps.upstream(
			allocation.endpoint,
			{
				method,
				path,
				body,
				headers: forwarded,
				onDispatch: () => {
					dispatched = true;
				},
			},
			signal,
		);
		headers["content-type"] = response.headers["content-type"]?.startsWith(
			"text/event-stream",
		)
			? "text/event-stream"
			: "application/json";
		headers["cache-control"] = "no-store";
		if (response.headers["retry-after"] === "5") headers["retry-after"] = "5";
		streaming = true;
		await pipeline(
			response,
			deps.respond(output, { statusCode: response.statusCode ?? 502, headers }),
			{ signal },
		);
	} catch (error) {
		// no-excuse-ok: catch — public boundary exposes only fixed, safe error codes.
		if (allocation && !dispatched) await deps.pool.release(allocation.permit);
		if (streaming || output.destroyed) {
			output.destroy();
			return;
		}
		const failure =
			error instanceof GatewayError
				? error
				: new GatewayError(
						signal.aborted ? 504 : 503,
						signal.aborted ? "gateway_timeout" : "runtime_unavailable",
					);
		if (failure.status === 429 || failure.status === 503)
			headers["retry-after"] = "5";
		headers["content-type"] = "application/json";
		await pipeline(
			Readable.from([
				JSON.stringify({
					error: {
						message: failure.code,
						type:
							failure.status < 500 ? "invalid_request_error" : "server_error",
						param: null,
						code: failure.code,
					},
				}),
			]),
			deps.respond(output, { statusCode: failure.status, headers }),
		);
	} finally {
		output.removeListener("close", closed);
	}
}

function required(name: string): string {
	const value = process.env[name];
	if (!value) throw new GatewayError(503, "runtime_unavailable");
	return value;
}
let production: RouterDependencies | undefined;
export const handler = awslambda.streamifyResponse<LambdaFunctionURLEvent>(
	async (event, output) => {
		production ??= (() => {
			const region = required("AWS_REGION");
			if (region !== "ap-northeast-1")
				throw new GatewayError(503, "runtime_unavailable");
			const config = {
				region,
				poolTable: required("POOL_TABLE"),
				controlTable: required("CONTROL_TABLE"),
				ledgerTable: required("LEDGER_TABLE"),
				imageIdentifier: required("MICROVM_IMAGE_ARN"),
				imageVersion: required("MICROVM_IMAGE_VERSION"),
				executionRoleArn: required("MICROVM_EXECUTION_ROLE_ARN"),
			};
			const now = () => Math.floor(Date.now() / 1000);
			const db = DynamoDBDocumentClient.from(
				new DynamoDBClient({ region, maxAttempts: 3 }),
			);
			return {
				pool: new Pool(
					db,
					config,
					new Microvms(
						new LambdaMicrovmsClient({ region, maxAttempts: 1 }),
						now,
					),
				),
				intake: new Intake(db, config.controlTable),
				respond: (stream: Writable, metadata: ResponseMetadata) =>
					awslambda.HttpResponseStream.from(stream, metadata),
				upstream: transport,
				origin: required("WEB_ORIGIN"),
				now,
			};
		})();
		await route(event, output, production);
	},
);
