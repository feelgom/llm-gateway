import {
	CreateMicrovmAuthTokenCommand,
	GetMicrovmCommand,
	type LambdaMicrovmsClient,
	RunMicrovmCommand,
	type RunMicrovmCommandInput,
} from "@aws-sdk/client-lambda-microvms";
import { Ajv } from "ajv";
import { GatewayError } from "./intake.js";

export type RuntimeConfig = {
	readonly poolTable: string;
	readonly controlTable: string;
	readonly ledgerTable: string;
	readonly region: string;
};
export type PoolConfig = RuntimeConfig & {
	readonly imageIdentifier: string;
	readonly imageVersion: string;
	readonly executionRoleArn: string;
};
export type Slot = {
	readonly pk: string;
	readonly sk: "META";
	readonly generation: string;
	readonly status: "provisioning" | "ready" | "draining";
	readonly clientToken: string;
	readonly createdAt: number;
	readonly expiresAt: number;
	readonly runInput: RunMicrovmCommandInput;
	readonly microvmId?: string;
};

export class Microvms {
	// Tokens remain in process memory and are replaced per physical slot generation.
	private readonly tokens = new Map<
		string,
		{ readonly value: string; readonly expiresAt: number }
	>();
	constructor(
		readonly client: LambdaMicrovmsClient,
		readonly now: () => number,
	) {}
	async run(slot: Slot, signal: AbortSignal): Promise<void> {
		await this.client.send(new RunMicrovmCommand(slot.runInput), {
			abortSignal: signal,
		});
	}
	async inspect(microvmId: string, signal: AbortSignal) {
		return await this.client.send(
			new GetMicrovmCommand({ microvmIdentifier: microvmId }),
			{ abortSignal: signal },
		);
	}
	async destination(
		slot: Slot,
		signal: AbortSignal,
	): Promise<{ readonly endpoint: URL; readonly token: string }> {
		if (!slot.microvmId) throw new GatewayError(503, "runtime_unavailable");
		const vm = await this.inspect(slot.microvmId, signal);
		if (
			vm.microvmId !== slot.microvmId ||
			!["RUNNING", "SUSPENDED"].includes(vm.state ?? "") ||
			!vm.endpoint
		)
			throw new GatewayError(503, "runtime_unavailable");
		const endpoint = new URL(
			vm.endpoint.startsWith("https://")
				? vm.endpoint
				: `https://${vm.endpoint}`,
		);
		if (
			endpoint.protocol !== "https:" ||
			endpoint.username ||
			endpoint.password ||
			endpoint.search ||
			endpoint.hash ||
			!endpoint.hostname ||
			(endpoint.port !== "" && endpoint.port !== "443") ||
			endpoint.pathname !== "/"
		)
			throw new GatewayError(503, "runtime_unavailable");
		const cacheKey = `${slot.generation}:${slot.microvmId}`;
		let cached = this.tokens.get(slot.pk);
		if (
			this.tokenOwners.get(slot.pk) !== cacheKey ||
			!cached ||
			cached.expiresAt - this.now() <= 60
		) {
			const issuedAt = this.now();
			const response = await this.client.send(
				new CreateMicrovmAuthTokenCommand({
					microvmIdentifier: slot.microvmId,
					expirationInMinutes: 15,
					allowedPorts: [{ port: 8080 }],
				}),
				{ abortSignal: signal },
			);
			const value = response.authToken?.["X-aws-proxy-auth"];
			if (!value) throw new GatewayError(503, "runtime_unavailable");
			cached = { value, expiresAt: issuedAt + 900 };
			this.tokens.set(slot.pk, cached);
			this.tokenOwners.set(slot.pk, cacheKey);
		}
		return { endpoint, token: cached.value };
	}
	private readonly tokenOwners = new Map<string, string>();
}

export function runInput(
	config: PoolConfig,
	slot: number,
	generation: string,
): RunMicrovmCommandInput {
	const { poolTable, controlTable, ledgerTable, region } = config;
	const payload = JSON.stringify({
		slot,
		generation,
		config: { poolTable, controlTable, ledgerTable, region },
	});
	if (Buffer.byteLength(payload) > 4095)
		throw new GatewayError(503, "runtime_unavailable");
	return {
		imageIdentifier: config.imageIdentifier,
		imageVersion: config.imageVersion,
		executionRoleArn: config.executionRoleArn,
		clientToken: generation,
		maximumDurationInSeconds: 28800,
		idlePolicy: {
			maxIdleDurationSeconds: 300,
			suspendedDurationSeconds: 1800,
			autoResumeEnabled: true,
		},
		ingressNetworkConnectors: [
			`arn:aws:lambda:${region}:aws:network-connector:aws-network-connector:ALL_INGRESS`,
		],
		egressNetworkConnectors: [
			`arn:aws:lambda:${region}:aws:network-connector:aws-network-connector:INTERNET_EGRESS`,
		],
		logging: { disabled: {} },
		runHookPayload: payload,
	};
}

export const parseSlot = new Ajv().compile<Slot>({
	type: "object",
	required: [
		"pk",
		"sk",
		"generation",
		"status",
		"clientToken",
		"createdAt",
		"expiresAt",
		"runInput",
	],
	properties: {
		pk: { type: "string", pattern: "^SLOT#[0-2]$" },
		sk: { const: "META" },
		generation: { type: "string", minLength: 1 },
		status: { enum: ["provisioning", "ready", "draining"] },
		clientToken: { type: "string", minLength: 1 },
		createdAt: { type: "integer" },
		expiresAt: { type: "integer" },
		microvmId: { type: "string", minLength: 1 },
		runInput: {
			type: "object",
			required: [
				"imageIdentifier",
				"imageVersion",
				"clientToken",
				"runHookPayload",
			],
			properties: {
				imageIdentifier: { type: "string" },
				imageVersion: { type: "string" },
				clientToken: { type: "string" },
				runHookPayload: { type: "string" },
			},
		},
	},
});
