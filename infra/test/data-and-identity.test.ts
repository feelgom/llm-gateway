import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import {
	mkdirSync,
	mkdtempSync,
	readFileSync,
	rmSync,
	writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { resolve } from "node:path";
import { App } from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import { afterAll, describe, it } from "vitest";
import { DataStack, deploymentConfig } from "../lib/data-stack.js";
import { IdentityStack } from "../lib/identity-stack.js";

const evidence = resolve(
	process.env["E"] ?? "../.omo/evidence/serverless-llm-gateway",
	"task-2",
);
const outdir = mkdtempSync(resolve(tmpdir(), "gateway-data-test-"));
const results: string[] = [];
// Given: a synthetic account fixture; no AWS credentials or service calls.
const config = deploymentConfig({
	GATEWAY_ACCOUNT: "111111111111",
	CDK_DEFAULT_ACCOUNT: "111111111111",
	CDK_DEFAULT_REGION: "ap-northeast-1",
	GATEWAY_CALLBACK_URL: "http://localhost:5173/callback",
});
const app = new App({ outdir });
const dataStack = new DataStack(app, "TestData", config);
const identityStack = new IdentityStack(app, "TestIdentity", {
	config,
	data: dataStack,
});
// When: synthesize native constructs into real CloudFormation templates.
const assembly = app.synth();
const data = Template.fromJSON(
	assembly.getStackArtifact(dataStack.artifactId).template,
);
const identity = Template.fromJSON(
	assembly.getStackArtifact(identityStack.artifactId).template,
);

describe("data-and-identity", () => {
	it("retains encrypted on-demand state when data stacks are synthesized", () => {
		// Then: all state tables survive replacement/deletion and expose delayed-cleanup TTL.
		data.resourceCountIs("AWS::DynamoDB::Table", 3);
		data.allResources(
			"AWS::DynamoDB::Table",
			Match.objectLike({
				DeletionPolicy: "Retain",
				UpdateReplacePolicy: "Retain",
				Properties: Match.objectLike({
					BillingMode: "PAY_PER_REQUEST",
					DeletionProtectionEnabled: true,
					KeySchema: [
						{ AttributeName: "pk", KeyType: "HASH" },
						{ AttributeName: "sk", KeyType: "RANGE" },
					],
					SSESpecification: { SSEEnabled: true },
					PointInTimeRecoverySpecification: {
						PointInTimeRecoveryEnabled: true,
					},
					TimeToLiveSpecification: {
						AttributeName: "ttlEpochSeconds",
						Enabled: true,
					},
				}),
			}),
		);
		results.push("encrypted-retained-tables");
	});
	it("exposes recovery indexes and new images when ledger is synthesized", () => {
		// Then: pending delivery and unfinished reconciliation can query without scans.
		data.hasResourceProperties("AWS::DynamoDB::Table", {
			StreamSpecification: { StreamViewType: "NEW_IMAGE" },
			GlobalSecondaryIndexes: [
				{
					IndexName: "pending-outbox",
					KeySchema: [
						{ AttributeName: "pendingPk", KeyType: "HASH" },
						{ AttributeName: "pendingSk", KeyType: "RANGE" },
					],
					Projection: { ProjectionType: "ALL" },
				},
				{
					IndexName: "unfinished-attempts",
					KeySchema: [
						{ AttributeName: "unfinishedPk", KeyType: "HASH" },
						{ AttributeName: "unfinishedSk", KeyType: "RANGE" },
					],
					Projection: { ProjectionType: "ALL" },
				},
			],
		});
		data.hasResourceProperties("AWS::DynamoDB::Table", {
			GlobalSecondaryIndexes: [
				{
					IndexName: "org-keys",
					KeySchema: [
						{ AttributeName: "orgPk", KeyType: "HASH" },
						{ AttributeName: "orgSk", KeyType: "RANGE" },
					],
					Projection: { ProjectionType: "ALL" },
				},
			],
		});
		results.push("recoverable-indexes-and-stream");
	});
	it("bounds redelivery when queues are synthesized", () => {
		// Then: queues retain 14 days; consumer visibility spans six worker timeouts.
		data.resourceCountIs("AWS::SQS::Queue", 2);
		data.allResourcesProperties("AWS::SQS::Queue", {
			MessageRetentionPeriod: 1209600,
			SqsManagedSseEnabled: true,
		});
		data.hasResourceProperties("AWS::SQS::Queue", {
			VisibilityTimeout: 180,
			RedrivePolicy: {
				deadLetterTargetArn: dataStack.resolve(dataStack.usageDlq.queueArn),
				maxReceiveCount: 5,
			},
		});
		data.hasResourceProperties("AWS::SQS::Queue", {
			VisibilityTimeout: dataStack.usageWorkerTimeout.toSeconds() * 6,
		});
		assert.deepEqual(dataStack.usageConsumer, {
			batchSize: 10,
			reportBatchItemFailures: true,
		});
		results.push("queue-retention-dlq-visibility-consumer-contract");
	});
	it("blocks public storage when buckets are synthesized", () => {
		// Then: no website/ACL exposure, retained encrypted buckets and 90-day archive expiry.
		data.resourceCountIs("AWS::S3::Bucket", 3);
		data.allResources(
			"AWS::S3::Bucket",
			Match.objectLike({
				DeletionPolicy: "Retain",
				Properties: Match.objectLike({
					PublicAccessBlockConfiguration: {
						BlockPublicAcls: true,
						BlockPublicPolicy: true,
						IgnorePublicAcls: true,
						RestrictPublicBuckets: true,
					},
					BucketEncryption: {
						ServerSideEncryptionConfiguration: [
							{ ServerSideEncryptionByDefault: { SSEAlgorithm: "AES256" } },
						],
					},
					OwnershipControls: {
						Rules: [{ ObjectOwnership: "BucketOwnerEnforced" }],
					},
					WebsiteConfiguration: Match.absent(),
					AccessControl: Match.absent(),
				}),
			}),
		);
		data.hasResourceProperties("AWS::S3::Bucket", {
			LifecycleConfiguration: {
				Rules: Match.arrayWith([
					Match.objectLike({ ExpirationInDays: 90, Status: "Enabled" }),
				]),
			},
		});
		data.allResourcesProperties("AWS::S3::BucketPolicy", {
			PolicyDocument: {
				Statement: Match.arrayWith([
					Match.objectLike({
						Effect: "Deny",
						Condition: { Bool: { "aws:SecureTransport": "false" } },
					}),
				]),
			},
		});
		results.push("private-encrypted-storage-retention");
	});
	it("retains a single native cluster when analytics is synthesized", () => {
		// Then: no custom resource or multi-region substitute; endpoint comes from CFN.
		data.resourceCountIs("AWS::DSQL::Cluster", 1);
		data.hasResource("AWS::DSQL::Cluster", {
			DeletionPolicy: "Retain",
			UpdateReplacePolicy: "Retain",
			Properties: {
				DeletionProtectionEnabled: true,
				MultiRegionProperties: Match.absent(),
			},
		});
		data.hasOutput("DsqlEndpoint", {
			Value: { "Fn::GetAtt": ["Dsql", "Endpoint"] },
		});
		assert.equal(dataStack.region, "ap-northeast-1");
		for (const type of [
			"AWS::EC2::NatGateway",
			"AWS::EC2::Instance",
			"AWS::EC2::VPC",
			"AWS::ElasticLoadBalancingV2::LoadBalancer",
			"AWS::CloudFormation::CustomResource",
		])
			data.resourceCountIs(type, 0);
		results.push("native-single-region-dsql-no-fixed-network");
	});
	it("allows only private public-client code login when identity is synthesized", () => {
		// Then: public signup is closed; browser uses code+PKCE without a client secret.
		identity.hasResourceProperties("AWS::Cognito::UserPool", {
			AdminCreateUserConfig: { AllowAdminCreateUserOnly: true },
			DeletionProtection: "ACTIVE",
		});
		const [resourceServerId] = Object.keys(
			identity.findResources("AWS::Cognito::UserPoolResourceServer", {
				Properties: Match.objectLike({ Identifier: "gateway" }),
			}),
		);
		assert(resourceServerId);
		identity.hasResourceProperties("AWS::Cognito::UserPoolClient", {
			GenerateSecret: false,
			AllowedOAuthFlows: ["code"],
			AllowedOAuthFlowsUserPoolClient: true,
			ExplicitAuthFlows: ["ALLOW_REFRESH_TOKEN_AUTH"],
			AllowedOAuthScopes: [
				"openid",
				"email",
				{ "Fn::Join": ["", [{ Ref: resourceServerId }, "/read"]] },
				{ "Fn::Join": ["", [{ Ref: resourceServerId }, "/write"]] },
			],
			CallbackURLs: [config.callbackUrl],
			PreventUserExistenceErrors: "ENABLED",
			EnableTokenRevocation: true,
		});
		results.push("private-cognito-code-public-client");
	});
	it("separates runtime and migration privileges when IAM is synthesized", () => {
		// Then: service policies cannot grant account-wide access or DSQL admin to workers.
		identity.hasResourceProperties("AWS::IAM::Policy", {
			Roles: [identityStack.resolve(identityStack.migrationRole.roleName)],
			PolicyDocument: {
				Statement: [
					{
						Action: "dsql:DbConnectAdmin",
						Effect: "Allow",
						Resource: Match.anyValue(),
					},
				],
				Version: "2012-10-17",
			},
		});
		const resources = identity.findResources("AWS::IAM::Policy");
		const managed = identity.findResources("AWS::IAM::ManagedPolicy");
		for (const resource of Object.values({ ...resources, ...managed })) {
			for (const statement of resource["Properties"].PolicyDocument.Statement) {
				if (statement.Resource === "*") {
					if (statement.Action === "cloudwatch:PutMetricData") {
						assert.deepEqual(statement.Condition, {
							StringEquals: { "cloudwatch:namespace": "LLMGateway" },
						});
					} else {
						assert.equal(statement.Action, "dynamodb:ListStreams");
					}
				}
				assert.notEqual(statement.Action, "*");
				assert(!JSON.stringify(statement.Action).includes(":*"));
			}
		}
		identity.hasResourceProperties("AWS::IAM::ManagedPolicy", {
			PolicyDocument: {
				Statement: Match.arrayWith([
					Match.objectLike({
						Action: "secretsmanager:GetSecretValue",
						Resource: {
							"Fn::Join": [
								"",
								[
									"arn:",
									{ Ref: "AWS::Partition" },
									":secretsmanager:ap-northeast-1:111111111111:secret:llm-gateway/providers/*",
								],
							],
						},
					}),
				]),
			},
		});
		identity.allResourcesProperties("AWS::Logs::LogGroup", {
			RetentionInDays: 14,
		});
		results.push("scoped-iam-and-14-day-logs");
	});
});

afterAll(() => {
	mkdirSync(evidence, { recursive: true });
	const templates = { data: data.toJSON(), identity: identity.toJSON() };
	writeFileSync(
		resolve(evidence, "templates.json"),
		JSON.stringify(templates, null, 2),
	);
	writeFileSync(
		resolve(evidence, "template-assertions.json"),
		JSON.stringify(
			{
				passed: results.length === 7,
				scenario: "data-and-identity",
				fixture: "synthetic account 111111111111; offline CDK synthesis",
				results,
				sha256: createHash("sha256")
					.update(readFileSync(resolve(evidence, "templates.json")))
					.digest("hex"),
				limits: [
					"PKCE S256 is supplied by the web OAuth client; Cognito CFN has no require-PKCE property",
					"Consumer mapping is bound by compute task; only its exported configuration is tested here",
				],
			},
			null,
			2,
		),
	);
	rmSync(outdir, { recursive: true, force: true });
});
