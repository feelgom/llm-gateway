import { App, CfnParameter } from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import { expect, it } from "vitest";
import { ComputeStack } from "../lib/compute-stack.js";
import { DataStack } from "../lib/data-stack.js";
import { IdentityStack } from "../lib/identity-stack.js";

it("requires pinned build inputs and isolates snapshot build from runtime permissions", () => {
	const app = new App();
	const config = {
		account: "123456789012",
		region: "ap-northeast-1",
		callbackUrl: "https://example.test/callback",
	} as const;
	const data = new DataStack(app, "Data", config);
	const identity = new IdentityStack(app, "Identity", { config, data });
	const compute = new ComputeStack(app, "Compute", { config, data, identity });
	const template = Template.fromStack(compute);
	const buildPolicies = Object.keys(
		template.findResources("AWS::IAM::Policy"),
	).filter((id) => id.startsWith("MicrovmBuildRoleDefaultPolicy"));
	expect(buildPolicies).toHaveLength(1);
	const images = Object.values(
		template.findResources("AWS::Lambda::MicrovmImage"),
	);
	expect(images).toHaveLength(1);
	expect(images[0]?.["DependsOn"]).toContain(buildPolicies[0]);
	const version = compute.node.findChild("MicrovmBaseImageVersion");
	if (!(version instanceof CfnParameter) || !version.allowedPattern)
		throw new Error("Missing base image version constraint");
	const versionPattern = new RegExp(`^(?:${version.allowedPattern})$`);
	expect(versionPattern.test("1")).toBe(true);
	for (const invalid of ["", " ", "1 2", "1\n2"])
		expect(versionPattern.test(invalid)).toBe(false);
	expect(JSON.stringify(template.toJSON())).not.toContain(
		"bedrock:InvokeModel",
	);
	template.hasParameter("MicrovmBaseImageVersion", {
		Type: "String",
		Default: Match.absent(),
		MinLength: 1,
	});
	template.hasParameter("MicrovmArtifactSha256", {
		Type: "String",
		Default: Match.absent(),
		AllowedPattern: "[a-f0-9]{64}",
	});
	template.hasResourceProperties("AWS::Lambda::Function", {
		Environment: {
			Variables: {
				MICROVM_ARTIFACT_SHA256: { Ref: "MicrovmArtifactSha256" },
				MICROVM_IMAGE_VERSION: {
					"Fn::GetAtt": ["MicrovmImage", "LatestActiveImageVersion"],
				},
			},
		},
	});
	template.hasResourceProperties("AWS::Lambda::MicrovmImage", {
		BaseImageArn: "arn:aws:lambda:ap-northeast-1:aws:microvm-image:al2023-1",
		BaseImageVersion: { Ref: "MicrovmBaseImageVersion" },
		BuildRoleArn: {
			"Fn::GetAtt": [Match.stringLikeRegexp("MicrovmBuildRole"), "Arn"],
		},
		CodeArtifact: { Uri: Match.anyValue() },
		CpuConfigurations: [{ Architecture: "ARM_64" }],
		Resources: [{ MinimumMemoryInMiB: 2048 }],
		EnvironmentVariables: [],
		AdditionalOsCapabilities: [],
		Hooks: {
			Port: 8081,
			MicrovmImageHooks: {
				Ready: "ENABLED",
				Validate: "ENABLED",
				ReadyTimeoutInSeconds: 120,
				ValidateTimeoutInSeconds: 120,
			},
			MicrovmHooks: {
				Run: "ENABLED",
				Resume: "ENABLED",
				Suspend: "ENABLED",
				Terminate: "ENABLED",
				RunTimeoutInSeconds: 30,
				ResumeTimeoutInSeconds: 30,
				SuspendTimeoutInSeconds: 30,
				TerminateTimeoutInSeconds: 30,
			},
		},
	});
	template.hasResourceProperties("AWS::IAM::Role", {
		AssumeRolePolicyDocument: {
			Statement: [
				{
					Action: ["sts:AssumeRole", "sts:TagSession"],
					Effect: "Allow",
					Principal: { Service: "lambda.amazonaws.com" },
				},
			],
			Version: "2012-10-17",
		},
		ManagedPolicyArns: Match.arrayWith([
			{ "Fn::ImportValue": Match.stringLikeRegexp("RuntimePolicy") },
		]),
	});
	template.hasResourceProperties("AWS::IAM::Role", {
		AssumeRolePolicyDocument: {
			Statement: [
				{
					Action: ["sts:AssumeRole", "sts:TagSession"],
					Effect: "Allow",
					Principal: { Service: "lambda.amazonaws.com" },
				},
			],
			Version: "2012-10-17",
		},
		ManagedPolicyArns: Match.absent(),
	});
	Template.fromStack(identity).hasResourceProperties(
		"AWS::IAM::ManagedPolicy",
		{
			PolicyDocument: {
				Statement: Match.arrayWith([
					Match.objectLike({
						Action: [
							"dynamodb:GetItem",
							"dynamodb:Query",
							"dynamodb:BatchGetItem",
							"dynamodb:ConditionCheckItem",
						],
						Resource: { "Fn::ImportValue": Match.stringLikeRegexp("Control") },
					}),
				]),
			},
		},
	);
});

it.each([
	"arn:aws:bedrock:us-east-1::foundation-model/model",
	"arn:aws:bedrock:ap-northeast-1::foundation-model/*",
	"arn:aws:bedrock:ap-northeast-1:999999999999:inference-profile/model",
	"arn:aws:s3:ap-northeast-1::foundation-model/model",
])("rejects unapproved Bedrock target %s", (arn) => {
	const app = new App();
	const config = {
		account: "123456789012",
		region: "ap-northeast-1",
		callbackUrl: "https://example.test/callback",
	} as const;
	const data = new DataStack(app, "Data", config);
	const identity = new IdentityStack(app, "Identity", { config, data });
	expect(
		() =>
			new ComputeStack(app, "Compute", {
				config,
				data,
				identity,
				approvedBedrockModelArns: [arn],
			}),
	).toThrow("explicit approved Tokyo model ARNs");
});

it("grants only reviewed Bedrock model targets", () => {
	const app = new App();
	const config = {
		account: "123456789012",
		region: "ap-northeast-1",
		callbackUrl: "https://example.test/callback",
	} as const;
	const data = new DataStack(app, "Data", config);
	const identity = new IdentityStack(app, "Identity", { config, data });
	const arn = "arn:aws:bedrock:ap-northeast-1::foundation-model/reviewed-model";
	const compute = new ComputeStack(app, "Compute", {
		config,
		data,
		identity,
		approvedBedrockModelArns: [arn],
	});
	Template.fromStack(compute).hasResourceProperties("AWS::IAM::Policy", {
		PolicyDocument: {
			Statement: [
				{
					Effect: "Allow",
					Action: [
						"bedrock:InvokeModel",
						"bedrock:InvokeModelWithResponseStream",
					],
					Resource: arn,
				},
			],
			Version: "2012-10-17",
		},
		Roles: [{ Ref: Match.stringLikeRegexp("MicrovmRuntimeRole") }],
	});
});
