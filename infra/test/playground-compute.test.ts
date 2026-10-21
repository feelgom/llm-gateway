import { App } from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import { it } from "vitest";
import { ComputeStack } from "../lib/compute-stack.js";
import { DataStack } from "../lib/data-stack.js";
import { IdentityStack } from "../lib/identity-stack.js";

it("wires streaming ingress and replayable consumers when synthesized", () => {
		// Given: an isolated stack with a synthetic browser origin.
	const app = new App();
	const config = {
		account: "111122223333",
		region: "ap-northeast-1",
		callbackUrl: "https://gateway.example.test/callback",
	} as const;
	const data = new DataStack(app, "Data", config);
	const identity = new IdentityStack(app, "Identity", { config, data });
	// When: compile the deployable infrastructure.
	const compute = Template.fromStack(
		new ComputeStack(app, "Compute", { config, data, identity }),
	);
	// Then: streaming and retry contracts survive the deployment boundary.
	compute.hasResourceProperties("AWS::Lambda::Function", {
		Runtime: "nodejs24.x",
		Architectures: ["arm64"],
		Timeout: 900,
		MemorySize: 256,
		ReservedConcurrentExecutions: 32,
	});
	compute.hasResourceProperties("AWS::Lambda::Url", {
		AuthType: "NONE",
		InvokeMode: "RESPONSE_STREAM",
		Cors: Match.absent(),
	});
	compute.hasResourceProperties("AWS::Lambda::Permission", {
		Action: "lambda:InvokeFunction",
		Principal: "*",
		InvokedViaFunctionUrl: true,
	});
	compute.resourceCountIs("AWS::Lambda::EventSourceMapping", 2);
	compute.allResourcesProperties("AWS::Lambda::EventSourceMapping", {
		FunctionResponseTypes: ["ReportBatchItemFailures"],
	});
	compute.hasResourceProperties("AWS::Events::Rule", {
		ScheduleExpression: "rate(5 minutes)",
	});
	compute.resourceCountIs("AWS::CloudWatch::Alarm", 8);
	compute.hasResourceProperties("AWS::CloudWatch::Alarm", {
		Namespace: "LLMGateway",
		MetricName: "PendingOutboxAgeSeconds",
		Dimensions: [{ Name: "Project", Value: "llm-gateway" }],
		Threshold: 300,
	});
	// This linked account delegates AWS Budgets access to its payer account.
	compute.resourceCountIs("AWS::Budgets::Budget", 0);
	compute.hasResourceProperties("AWS::IAM::Policy", {
		PolicyDocument: {
			Statement: Match.arrayWith([
				{
					Effect: "Allow",
					Action: "lambda:PassNetworkConnector",
					Resource: "*",
					Condition: { StringEquals: { "aws:RequestedRegion": config.region } },
				},
			]),
		},
	});
	Template.fromStack(identity).hasResourceProperties("AWS::IAM::Policy", {
		PolicyDocument: {
			Statement: Match.arrayWith([
				Match.objectLike({
					Action: "cloudwatch:PutMetricData",
					Resource: "*",
					Condition: { StringEquals: { "cloudwatch:namespace": "LLMGateway" } },
				}),
			]),
		},
	});
	compute.hasResourceProperties("AWS::ApiGatewayV2::Api", {
		CorsConfiguration: {
			AllowOrigins: ["https://gateway.example.test"],
		},
	});
});

it("preserves unresolved archives when retention is synthesized", () => {
	// Given / When: retained storage is synthesized.
	const template = Template.fromStack(
		new DataStack(new App(), "Data", {
			account: "111122223333",
			region: "ap-northeast-1",
			callbackUrl: "https://example.test/callback",
		}),
	);
	// Then: only terminal and audit objects expire.
	template.hasResourceProperties("AWS::S3::Bucket", {
		LifecycleConfiguration: {
			Rules: [
				{ Prefix: "terminal/", ExpirationInDays: 90, Status: "Enabled" },
				{ Prefix: "audit/", ExpirationInDays: 90, Status: "Enabled" },
				{
					AbortIncompleteMultipartUpload: { DaysAfterInitiation: 1 },
					Status: "Enabled",
				},
			],
		},
	});
});
