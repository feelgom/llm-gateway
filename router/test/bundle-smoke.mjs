import assert from "node:assert/strict";
import { writeFileSync } from "node:fs";
import { Writable } from "node:stream";

// Synthetic Lambda runtime adapter; exercises the real built entrypoint on Node24.
let wrapped = false;
let status = 0;
globalThis.awslambda = {
	streamifyResponse(callback) {
		wrapped = true;
		return callback;
	},
	HttpResponseStream: {
		from(stream, metadata) {
			status = metadata.statusCode;
			return stream;
		},
	},
};
Object.assign(process.env, {
	AWS_REGION: "ap-northeast-1",
	POOL_TABLE: "pool",
	CONTROL_TABLE: "control",
	LEDGER_TABLE: "ledger",
	MICROVM_IMAGE_ARN: "synthetic",
	MICROVM_IMAGE_VERSION: "1",
	MICROVM_EXECUTION_ROLE_ARN: "synthetic",
	WEB_ORIGIN: "https://ui.example.com",
});
const { handler } = await import("../dist/handler.mjs");
let body = "";
const output = new Writable({
	write(chunk, _encoding, done) {
		body += String(chunk);
		done();
	},
});
await handler(
	{
		headers: {},
		rawPath: "/v1/models",
		requestContext: { http: { method: "GET" } },
	},
	output,
	{},
);
assert.equal(wrapped, true);
assert.equal(status, 401);
assert.equal(JSON.parse(body).error.code, "invalid_api_key");
assert.equal(output.writableFinished, true);
writeFileSync(
	new URL(
		"../../.omo/evidence/serverless-llm-gateway/minimum-deploy/task-6/bundle-smoke.json",
		import.meta.url,
	),
	`${JSON.stringify({ node: process.version, artifact: "router/dist/handler.mjs", imported: true, streamifyResponseApplied: wrapped, actualExportedHandlerStatus: status, responseFinished: output.writableFinished, cloud: false }, null, 2)}\n`,
);
