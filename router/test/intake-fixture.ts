import { readFileSync } from "node:fs";
import {
	DeleteCommand,
	type DynamoDBDocumentClient,
	PutCommand,
} from "@aws-sdk/lib-dynamodb";
import { Ajv } from "ajv";

type Case = {
	readonly name: string;
	readonly status: number;
	readonly target?: string;
	readonly changes?: Record<string, unknown>;
	readonly remove?: boolean;
};
type Contract = {
	readonly secret: string;
	readonly now: number;
	readonly records: Record<string, Record<string, unknown>>;
	readonly cases: readonly Case[];
};
const parse = new Ajv().compile<Contract>({
	type: "object",
	required: ["secret", "now", "records", "cases"],
	properties: {
		secret: { type: "string" },
		now: { type: "integer" },
		records: { type: "object", additionalProperties: { type: "object" } },
		cases: {
			type: "array",
			items: {
				type: "object",
				required: ["name", "status"],
				properties: {
					name: { type: "string" },
					status: { type: "integer" },
					target: { type: "string" },
					changes: { type: "object" },
					remove: { type: "boolean" },
				},
			},
		},
	},
});
const raw: unknown = JSON.parse(
	readFileSync(
		new URL("../../contracts/fixtures/router-intake.json", import.meta.url),
		"utf8",
	),
);
if (!parse(raw)) throw new Error("invalid intake fixture");
export const contract = raw;

export async function seed(
	db: DynamoDBDocumentClient,
	scenario: Case,
): Promise<void> {
	const rows = structuredClone(contract.records);
	if (scenario.target)
		rows[scenario.target] = { ...rows[scenario.target], ...scenario.changes };
	const identities = [
		["key", `KEY#${contract.records["key"]?.["digest"]}`, "META"],
		["org", "ORG#org", "META"],
		["member", "ORG#org", "MEMBER#user"],
		["team", "ORG#org", "TEAM#team"],
	];
	for (const [name, pk, sk] of identities) {
		if (!name || !pk || !sk) throw new Error("invalid row identity");
		if (scenario.remove && scenario.target === name)
			await db.send(
				new DeleteCommand({ TableName: "control", Key: { pk, sk } }),
			);
		else
			await db.send(
				new PutCommand({
					TableName: "control",
					Item: { ...rows[name], pk, sk },
				}),
			);
	}
}
