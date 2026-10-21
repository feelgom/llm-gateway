import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { randomUUID } from "node:crypto";
import { once } from "node:events";
import { writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { resolve } from "node:path";

// Runs the real Lambda runtime against a local Runtime API; no cloud or provider calls.
const [artifact, evidencePath] = process.argv.slice(2);
assert.ok(
	artifact && evidencePath,
	"usage: native-stream.mjs <bundle> <evidence.json>",
);
const image =
	"public.ecr.aws/lambda/nodejs@sha256:6a2bf271bdb996645b570e35ba9ed777dfb9845b801fc7ab4ac32849d2aea3c4";
const origin = "https://ui.example.com";
const cases = [
	{
		name: "allowed-chat",
		path: "/v1/chat/completions",
		method: "OPTIONS",
		origin,
		status: 204,
	},
	{
		name: "allowed-models",
		path: "/v1/models",
		method: "OPTIONS",
		origin,
		status: 204,
	},
	{
		name: "denied-origin",
		path: "/v1/chat/completions",
		method: "OPTIONS",
		origin: "https://attacker.example",
		status: 403,
	},
	{
		name: "missing-origin",
		path: "/v1/chat/completions",
		method: "OPTIONS",
		status: 403,
	},
	{
		name: "anonymous-models",
		path: "/v1/models",
		method: "GET",
		origin,
		status: 401,
	},
];
const results = [];
const container = `router-native-stream-${randomUUID()}`;
let next = 0;
let complete;
let fail;
const completed = new Promise((resolve, reject) => {
	complete = resolve;
	fail = reject;
});
const server = createServer((request, response) => {
	void (async () => {
		if (request.method === "GET" && request.url.endsWith("/invocation/next")) {
			const scenario = cases[next++];
			if (!scenario) return;
			response.writeHead(200, {
				"lambda-runtime-aws-request-id": scenario.name,
				"lambda-runtime-deadline-ms": String(Date.now() + 30000),
				"lambda-runtime-invoked-function-arn":
					"arn:aws:lambda:ap-northeast-1:123456789012:function:fixture",
			});
			response.end(
				JSON.stringify({
					headers: scenario.origin ? { origin: scenario.origin } : {},
					rawPath: scenario.path,
					requestContext: { http: { method: scenario.method } },
				}),
			);
			return;
		}
		const chunks = [];
		for await (const chunk of request) chunks.push(chunk);
		const wire = Buffer.concat(chunks);
		const delimiter = wire.indexOf(Buffer.alloc(8));
		const metadata =
			delimiter < 0 ? null : JSON.parse(wire.subarray(0, delimiter).toString());
		results.push({
			name: cases[results.length].name,
			responsePath: request.url,
			integrationContentType: request.headers["content-type"],
			wireBytes: wire.length,
			metadata,
			bodyBytes: delimiter < 0 ? wire.length : wire.length - delimiter - 8,
		});
		response.writeHead(202);
		response.end();
		if (results.length === cases.length) complete();
	})().catch(fail);
});
server.listen(0, "0.0.0.0");
await once(server, "listening");
const address = server.address();
assert.ok(address && typeof address !== "string");
const environment = {
	AWS_LAMBDA_RUNTIME_API: `host.docker.internal:${address.port}`,
	AWS_LAMBDA_NODEJS_USE_ALTERNATIVE_CLIENT_1: "true",
	AWS_LAMBDA_FUNCTION_NAME: "fixture",
	AWS_LAMBDA_FUNCTION_VERSION: "1",
	AWS_LAMBDA_FUNCTION_MEMORY_SIZE: "256",
	AWS_LAMBDA_LOG_GROUP_NAME: "fixture",
	AWS_LAMBDA_LOG_STREAM_NAME: "fixture",
	AWS_REGION: "ap-northeast-1",
	POOL_TABLE: "fixture",
	CONTROL_TABLE: "fixture",
	LEDGER_TABLE: "fixture",
	MICROVM_IMAGE_ARN: "fixture",
	MICROVM_IMAGE_VERSION: "1",
	MICROVM_EXECUTION_ROLE_ARN: "fixture",
	WEB_ORIGIN: origin,
};
const child = spawn(
	"docker",
	[
		"run",
		"--rm",
		"--platform",
		"linux/arm64",
		"--name",
		container,
		"-v",
		`${resolve(artifact)}:/var/task/handler.mjs:ro`,
		...Object.entries(environment).flatMap(([key, value]) => [
			"-e",
			`${key}=${value}`,
		]),
		image,
		"handler.handler",
	],
	{ stdio: ["ignore", "pipe", "pipe"] },
);
const exited = once(child, "exit");
child.stdout.on("data", (data) => process.stderr.write(data));
child.stderr.on("data", (data) => process.stderr.write(data));
child.once("error", fail);
const timer = setTimeout(
	() => fail(new Error("native runtime deadline exceeded")),
	30000,
);
let removed = false;
try {
	// When: invoke the built production handler through the native Runtime API loop.
	await Promise.race([
		completed,
		exited.then(() => {
			throw new Error("runtime exited before completion");
		}),
	]);
} finally {
	clearTimeout(timer);
	execFileSync("docker", ["rm", "-f", container], { stdio: "pipe" });
	removed = true;
	await exited;
	server.closeAllConnections();
	await new Promise((resolve) => server.close(resolve));
	writeFileSync(
		evidencePath,
		`${JSON.stringify({ image, artifact: resolve(artifact), nativeRuntime: true, cloud: false, results, cleanup: { container, removed, serverClosed: !server.listening } }, null, 2)}\n`,
	);
}
// Then: assert delivered protocol bytes, not adapter calls or metadata construction.
assert.equal(results.length, cases.length);
for (const [index, result] of results.entries()) {
	assert.equal(result.responsePath.endsWith("/response"), true);
	assert.equal(result.metadata?.statusCode, cases[index].status, result.name);
	assert.equal(
		result.integrationContentType,
		"application/vnd.awslambda.http-integration-response",
	);
	assert.equal(
		result.metadata.headers["access-control-allow-origin"],
		cases[index].origin === origin ? origin : undefined,
	);
	if (cases[index].status === 204) {
		assert.equal(result.bodyBytes, 0);
		assert.equal(
			result.metadata.headers["access-control-allow-methods"],
			"GET,POST,OPTIONS",
		);
		assert.equal(
			result.metadata.headers["access-control-allow-headers"],
			"authorization,content-type,idempotency-key",
		);
	} else assert.ok(result.bodyBytes > 0);
}
console.log(
	`PASS: ${results.length} native streaming responses; container and HTTP server removed`,
);
