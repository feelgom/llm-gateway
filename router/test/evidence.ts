import { mkdirSync, writeFileSync } from "node:fs";

export function evidence(name: string, value: unknown): void {
	const directory = new URL(
		"../../.omo/evidence/serverless-llm-gateway/minimum-deploy/task-6/",
		import.meta.url,
	);
	mkdirSync(directory, { recursive: true });
	writeFileSync(
		new URL(`${name}.json`, directory),
		`${JSON.stringify(value, null, 2)}\n`,
	);
}
