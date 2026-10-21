import { Ajv } from "ajv";
export type Run = {
	readonly clientToken: string;
	readonly runHookPayload: string;
	readonly maximumDurationInSeconds: number;
	readonly idlePolicy: {
		readonly maxIdleDurationSeconds: number;
		readonly suspendedDurationSeconds: number;
		readonly autoResumeEnabled: boolean;
	};
};
export const parseRun = new Ajv().compile<Run>({
	type: "object",
	required: [
		"clientToken",
		"runHookPayload",
		"maximumDurationInSeconds",
		"idlePolicy",
	],
	properties: {
		clientToken: { type: "string" },
		runHookPayload: { type: "string" },
		maximumDurationInSeconds: { const: 28800 },
		idlePolicy: {
			type: "object",
			required: [
				"maxIdleDurationSeconds",
				"suspendedDurationSeconds",
				"autoResumeEnabled",
			],
			properties: {
				maxIdleDurationSeconds: { const: 300 },
				suspendedDurationSeconds: { const: 1800 },
				autoResumeEnabled: { const: true },
			},
		},
	},
});
export const parseHook = new Ajv().compile<{
	readonly slot: number;
	readonly generation: string;
}>({
	type: "object",
	required: ["slot", "generation"],
	properties: {
		slot: { type: "integer", minimum: 0, maximum: 2 },
		generation: { type: "string" },
	},
});
