import { App } from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import { expect, it } from "vitest";
import { ComputeStack } from "../lib/compute-stack.js";
import { DataStack } from "../lib/data-stack.js";
import { IdentityStack } from "../lib/identity-stack.js";

it("requires Cognito scopes and digest-pinned ARM64 admin image", () => {
	const app = new App();
	const config = {
		account: "123456789012",
		region: "ap-northeast-1",
		callbackUrl: "https://example.test/callback",
	} as const;
	const data = new DataStack(app, "Data", config);
	const identity = new IdentityStack(app, "Identity", { config, data });
	const template = Template.fromStack(
		new ComputeStack(app, "Compute", { config, data, identity }),
	);
	template.hasResourceProperties("AWS::Lambda::Function", {
		PackageType: "Image",
		Architectures: ["arm64"],
		Timeout: 30,
		ImageConfig: { Command: ["llm_gateway.admin_runtime.handler"] },
		Code: {
			ImageUri: {
				"Fn::If": [
					"UseAdminImageOverride",
					{ Ref: "AdminImageOverride" },
					{ Ref: "AdminImageUri" },
				],
			},
		},
		Environment: {
			Variables: Match.objectLike({ DSQL_ENDPOINT: Match.anyValue() }),
		},
	});
	template.hasParameter("AdminImageOverride", { Type: "String", Default: "" });
	template.hasCondition("UseAdminImageOverride", {
		"Fn::Not": [{ "Fn::Equals": [{ Ref: "AdminImageOverride" }, ""] }],
	});
	for (const name of ["relay", "worker", "reconcile"]) {
		template.hasResourceProperties("AWS::Lambda::Function", {
			ImageConfig: { Command: [`llm_gateway.${name}.handler`] },
			Code: { ImageUri: { Ref: "AdminImageUri" } },
		});
	}
	const resources = template.toJSON()["Resources"];
	const consumers = Object.entries(resources)
		.filter(([, resource]) =>
			JSON.stringify(resource).includes('"Ref":"AdminImageOverride"'),
		)
		.map(([name]) => name);
	expect(consumers).toEqual(["Admin"]);
	template.hasResourceProperties("AWS::ApiGatewayV2::Authorizer", {
		AuthorizerType: "JWT",
		IdentitySource: ["$request.header.Authorization"],
		JwtConfiguration: {
			Audience: [Match.anyValue()],
			Issuer: Match.anyValue(),
		},
	});
	for (const [method, scope] of [
		["GET", "read"],
		["POST", "write"],
		["PATCH", "write"],
		["DELETE", "write"],
	]) {
		template.hasResourceProperties("AWS::ApiGatewayV2::Route", {
			RouteKey: `${method} /admin/{proxy+}`,
			AuthorizationType: "JWT",
			AuthorizationScopes: [`gateway/${scope}`],
		});
	}
});

it("scopes new model credential writes and metadata checks to tenant provider paths", () => {
	const app = new App();
	const config = {
		account: "123456789012",
		region: "ap-northeast-1",
		callbackUrl: "https://example.test/callback",
	} as const;
	const data = new DataStack(app, "ModelData", config);
	const identity = new IdentityStack(app, "ModelIdentity", { config, data });
	const compute = new ComputeStack(app, "ModelCompute", {
		config,
		data,
		identity,
	});
	const policy = Template.fromStack(identity);
	policy.hasResourceProperties("AWS::IAM::Policy", {
		PolicyDocument: {
			Statement: Match.arrayWith([
				Match.objectLike({
					Action: [
						"secretsmanager:CreateSecret",
						"secretsmanager:DeleteSecret",
					],
					Resource: {
						"Fn::Join": [
							"",
							[
								"arn:",
								{ Ref: "AWS::Partition" },
								":secretsmanager:ap-northeast-1:123456789012:secret:llm-gateway/providers/*/*",
							],
						],
					},
				}),
			]),
		},
	});
	Template.fromStack(compute).hasResourceProperties("AWS::Lambda::Function", {
		ImageConfig: { Command: ["llm_gateway.admin_runtime.handler"] },
		Environment: {
			Variables: Match.objectLike({
				AWS_ACCOUNT_ID: "123456789012",
				BEDROCK_IAM_AVAILABLE: "false",
			}),
		},
	});
});
