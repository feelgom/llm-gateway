import { existsSync, readFileSync } from "node:fs";
import { parseEnv } from "node:util";
import { App, Tags } from "aws-cdk-lib";
import { ComputeStack } from "../lib/compute-stack.js";
import { DataStack, deploymentConfig } from "../lib/data-stack.js";
import { IdentityStack } from "../lib/identity-stack.js";
import { WebStack } from "../lib/web-stack.js";

const envFile = new URL("../../../.env", import.meta.url);
const environment = {
	...(existsSync(envFile) ? parseEnv(readFileSync(envFile, "utf8")) : {}),
	...process.env,
};
const config = deploymentConfig({
	...environment,
	CDK_DEFAULT_REGION:
		environment["CDK_DEFAULT_REGION"] ?? environment["AWS_REGION"],
});
const app = new App({ outdir: process.env["CDK_OUTDIR"] ?? "cdk.out" });
Tags.of(app).add("project", "llm-gateway");
const data = new DataStack(app, "GatewayData", config);
const identity = new IdentityStack(app, "GatewayIdentity", { config, data });
new ComputeStack(app, "GatewayCompute", {
	config,
	data,
	identity,
	approvedBedrockModelArns:
		environment["APPROVED_BEDROCK_MODEL_ARNS"]?.split(",").filter(Boolean) ?? [],
});
new WebStack(app, "GatewayWeb", { config, bucket: data.web });
app.synth();
