import { resolve } from "node:path";
import {
	ArnFormat,
	CfnCondition,
	CfnOutput,
	CfnParameter,
	Duration,
	Fn,
	Stack,
} from "aws-cdk-lib";
import * as api from "aws-cdk-lib/aws-apigatewayv2";
import { HttpJwtAuthorizer } from "aws-cdk-lib/aws-apigatewayv2-authorizers";
import { HttpLambdaIntegration } from "aws-cdk-lib/aws-apigatewayv2-integrations";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as events from "aws-cdk-lib/aws-events";
import * as targets from "aws-cdk-lib/aws-events-targets";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import type { Construct } from "constructs";
import type { DataStack, DeploymentConfig } from "./data-stack.js";
import type { IdentityStack } from "./identity-stack.js";

export class ComputeStack extends Stack {
	readonly admin: lambda.CfnFunction;
	readonly adminApi: api.HttpApi;
	readonly microvmImage: lambda.CfnMicrovmImage;
	readonly runtimeRole: iam.Role;

	constructor(
		scope: Construct,
		id: string,
		props: {
			readonly config: DeploymentConfig;
			readonly data: DataStack;
			readonly identity: IdentityStack;
			readonly approvedBedrockModelArns?: readonly string[];
		},
	) {
		super(scope, id, { env: props.config, terminationProtection: true });
		const { config, data, identity } = props;
		const runtimeLogs = identity.logGroups["runtime"];
		if (!runtimeLogs) throw new Error("Runtime log group is required");
		const baseVersion = new CfnParameter(this, "MicrovmBaseImageVersion", {
			type: "String",
			minLength: 1,
			maxLength: 2048,
			allowedPattern: "[^\\s]+",
			description:
				"Required AVAILABLE managed base version from read-only Tokyo preflight; no latest fallback",
		});
		const artifactHash = new CfnParameter(this, "MicrovmArtifactSha256", {
			type: "String",
			allowedPattern: "[a-f0-9]{64}",
			description:
				"SHA256 of the reviewed locked MicroVM ZIP uploaded to artifacts/microvm/<sha256>.zip",
		});
		const principal = new iam.ServicePrincipal(
			"lambda.amazonaws.com",
		).withSessionTags();
		const buildRole = new iam.Role(this, "MicrovmBuildRole", {
			assumedBy: principal,
		});
		this.runtimeRole = new iam.Role(this, "MicrovmRuntimeRole", {
			assumedBy: principal,
		});
		this.runtimeRole.addManagedPolicy(identity.runtimePolicy);
		const modelArns = props.approvedBedrockModelArns ?? [];
		for (const arn of modelArns) {
			if (
				!new RegExp(
					`^arn:aws:bedrock:ap-northeast-1:(?:${config.account})?:(?:foundation-model|inference-profile)/[A-Za-z0-9._:-]+$`,
				).test(arn)
			)
				throw new Error(
					"Bedrock requires explicit approved Tokyo model ARNs without wildcards",
				);
		}
		if (modelArns.length > 0)
			this.runtimeRole.addToPolicy(
				new iam.PolicyStatement({
					actions: [
						"bedrock:InvokeModel",
						"bedrock:InvokeModelWithResponseStream",
					],
					resources: [...modelArns],
				}),
			);
		const buildPolicy = buildRole.addToPrincipalPolicy(
			new iam.PolicyStatement({
				actions: ["s3:GetObject"],
				resources: [
					data.artifacts.arnForObjects(
						`microvm/${artifactHash.valueAsString}.zip`,
					),
				],
			}),
		);
		runtimeLogs.grantWrite(buildRole);
		this.microvmImage = new lambda.CfnMicrovmImage(this, "MicrovmImage", {
			name: "llm-gateway-runtime",
			description: "Snapshot-safe ARM64 gateway, baseline 2048 MiB / 1 vCPU",
			baseImageArn: "arn:aws:lambda:ap-northeast-1:aws:microvm-image:al2023-1",
			baseImageVersion: baseVersion.valueAsString,
			buildRoleArn: buildRole.roleArn,
			codeArtifact: {
				uri: `s3://${data.artifacts.bucketName}/microvm/${artifactHash.valueAsString}.zip`,
			},
			cpuConfigurations: [{ architecture: "ARM_64" }],
			resources: [{ minimumMemoryInMiB: 2048 }],
			additionalOsCapabilities: [],
			environmentVariables: [],
			egressNetworkConnectors: [
				"arn:aws:lambda:ap-northeast-1:aws:network-connector:aws-network-connector:INTERNET_EGRESS",
			],
			logging: { cloudWatch: { logGroup: runtimeLogs.logGroupName } },
			hooks: {
				port: 8081,
				microvmImageHooks: {
					ready: "ENABLED",
					validate: "ENABLED",
					readyTimeoutInSeconds: 120,
					validateTimeoutInSeconds: 120,
				},
				microvmHooks: {
					run: "ENABLED",
					resume: "ENABLED",
					suspend: "ENABLED",
					terminate: "ENABLED",
					runTimeoutInSeconds: 30,
					resumeTimeoutInSeconds: 30,
					suspendTimeoutInSeconds: 30,
					terminateTimeoutInSeconds: 30,
				},
			},
		});
		if (!buildPolicy.policyDependable)
			throw new Error(
				"MicroVM build policy must provide a deployment dependency",
			);
		this.microvmImage.node.addDependency(buildPolicy.policyDependable);
		new CfnOutput(this, "MicrovmImageArn", {
			value: this.microvmImage.attrImageArn,
		});
		new CfnOutput(this, "MicrovmImageVersion", {
			value: this.microvmImage.attrLatestActiveImageVersion,
		});
		new CfnOutput(this, "MicrovmRuntimeRoleArn", {
			value: this.runtimeRole.roleArn,
		});
		identity.adminRole.addToPolicy(
			new iam.PolicyStatement({
				actions: ["secretsmanager:CreateSecret", "secretsmanager:DeleteSecret"],
				resources: [
					this.formatArn({
						service: "secretsmanager",
						resource: "secret",
						resourceName: "llm-gateway/providers/*/*",
						arnFormat: ArnFormat.COLON_RESOURCE_NAME,
					}),
				],
			}),
		);
		identity.adminRole.addToPolicy(
			new iam.PolicyStatement({
				actions: ["secretsmanager:DescribeSecret"],
				resources: [
					this.formatArn({
						service: "secretsmanager",
						resource: "secret",
						resourceName: "llm-gateway/providers/*",
						arnFormat: ArnFormat.COLON_RESOURCE_NAME,
					}),
				],
			}),
		);
		const adminLogs = identity.logGroups["admin"];
		if (!adminLogs) throw new Error("Admin log group is required");
		const image = new CfnParameter(this, "AdminImageUri", {
			type: "String",
			allowedPattern: `${config.account}\\.dkr\\.ecr\\.ap-northeast-1\\.amazonaws\\.com/[a-z0-9/_-]+@sha256:[a-f0-9]{64}`,
			description: "Built ARM64 admin image, pinned by ECR digest",
		});
		const adminImage = new CfnParameter(this, "AdminImageOverride", {
			type: "String",
			default: "",
			allowedPattern: `^$|${config.account}\\.dkr\\.ecr\\.ap-northeast-1\\.amazonaws\\.com/[a-z0-9/_-]+@sha256:[a-f0-9]{64}`,
			description:
				"Optional Admin-only image; empty preserves the shared image",
		});
		const useAdminImage = new CfnCondition(this, "UseAdminImageOverride", {
			expression: Fn.conditionNot(
				Fn.conditionEquals(adminImage.valueAsString, ""),
			),
		});
		this.admin = new lambda.CfnFunction(this, "Admin", {
			packageType: "Image",
			architectures: ["arm64"],
			code: {
				imageUri: Fn.conditionIf(
					useAdminImage.logicalId,
					adminImage.valueAsString,
					image.valueAsString,
				).toString(),
			},
			imageConfig: { command: ["llm_gateway.admin_runtime.handler"] },
			role: identity.adminRole.roleArn,
			timeout: 30,
			memorySize: 512,
			reservedConcurrentExecutions: 10,
			loggingConfig: { logGroup: adminLogs.logGroupName },
			environment: {
				variables: {
					CONTROL_TABLE: data.control.tableName,
					LEDGER_TABLE: data.ledger.tableName,
					COGNITO_POOL_ID: identity.userPool.userPoolId,
					DSQL_ENDPOINT: data.cluster.attrEndpoint,
					COGNITO_CLIENT_ID: identity.client.userPoolClientId,
					AWS_ACCOUNT_ID: config.account,
					BEDROCK_IAM_AVAILABLE: String(
						(props.approvedBedrockModelArns?.length ?? 0) > 0,
					),
					COGNITO_ISSUER: identity.userPool.userPoolProviderUrl,
				},
			},
		});
		const fn = lambda.Function.fromFunctionAttributes(this, "AdminReference", {
			functionArn: this.admin.attrArn,
			sameEnvironment: true,
		});
		const authorizer = new HttpJwtAuthorizer(
			"Cognito",
			identity.userPool.userPoolProviderUrl,
			{
				jwtAudience: [identity.client.userPoolClientId],
			},
		);
		this.adminApi = new api.HttpApi(this, "AdminApi", {
			corsPreflight: {
				allowOrigins: [new URL(config.callbackUrl).origin],
				allowHeaders: ["Authorization", "Content-Type"],
				allowMethods: [
					api.CorsHttpMethod.GET,
					api.CorsHttpMethod.POST,
					api.CorsHttpMethod.PATCH,
					api.CorsHttpMethod.DELETE,
				],
				maxAge: Duration.hours(1),
			},
		});
		const integration = new HttpLambdaIntegration("AdminIntegration", fn);
		this.adminApi.addRoutes({
			path: "/admin/{proxy+}",
			methods: [api.HttpMethod.GET],
			integration,
			authorizer,
			authorizationScopes: ["gateway/read"],
		});
		this.adminApi.addRoutes({
			path: "/admin/{proxy+}",
			methods: [
				api.HttpMethod.POST,
				api.HttpMethod.PATCH,
				api.HttpMethod.DELETE,
			],
			integration,
			authorizer,
			authorizationScopes: ["gateway/write"],
		});
		new CfnOutput(this, "AdminApiUrl", { value: this.adminApi.apiEndpoint });
		const gatewayLogs = identity.logGroups["gateway"];
		if (!gatewayLogs) throw new Error("Gateway log group is required");
		const router = new lambda.Function(this, "Router", {
			runtime: lambda.Runtime.NODEJS_24_X,
			architecture: lambda.Architecture.ARM_64,
			code: lambda.Code.fromAsset(resolve("../router/dist")),
			handler: "handler.handler",
			timeout: Duration.seconds(900),
			memorySize: 256,
			reservedConcurrentExecutions: 32,
			role: identity.gatewayRole,
			logGroup: gatewayLogs,
			environment: {
				POOL_TABLE: data.pool.tableName,
				CONTROL_TABLE: data.control.tableName,
				LEDGER_TABLE: data.ledger.tableName,
				MICROVM_IMAGE_ARN: this.microvmImage.attrImageArn,
				MICROVM_IMAGE_VERSION: this.microvmImage.attrLatestActiveImageVersion,
				MICROVM_ARTIFACT_SHA256: artifactHash.valueAsString,
				MICROVM_EXECUTION_ROLE_ARN: this.runtimeRole.roleArn,
				WEB_ORIGIN: new URL(config.callbackUrl).origin,
			},
		});
		// Keep Compute references out of Identity to avoid a cross-stack dependency cycle.
		new iam.Policy(this, "RouterMicrovmPolicy", {
			roles: [identity.gatewayRole],
			statements: [
				// PassNetworkConnector has no resource-level scope; restrict its region.
				new iam.PolicyStatement({
					actions: ["lambda:PassNetworkConnector"],
					resources: ["*"],
					conditions: {
						StringEquals: { "aws:RequestedRegion": this.region },
					},
				}),
				new iam.PolicyStatement({
					actions: [
						"lambda:RunMicrovm",
						"lambda:GetMicrovm",
						"lambda:CreateMicrovmAuthToken",
					],
					resources: [this.microvmImage.attrImageArn],
				}),
				new iam.PolicyStatement({
					actions: ["iam:PassRole"],
					resources: [this.runtimeRole.roleArn],
					conditions: {
						StringEquals: { "iam:PassedToService": "lambda.amazonaws.com" },
					},
				}),
			],
		});
		const url = router.addFunctionUrl({
			authType: lambda.FunctionUrlAuthType.NONE,
			invokeMode: lambda.InvokeMode.RESPONSE_STREAM,
		});
		new CfnOutput(this, "GatewayUrl", { value: url.url });
		new CfnOutput(this, "RouterFunctionName", { value: router.functionName });
		new CfnOutput(this, "AdminFunctionName", { value: this.admin.ref });
		const functions = { admin: fn, gateway: router };
		const pipeline: Record<string, lambda.IFunction> = {};
		for (const [name, role, memory] of [
			["relay", identity.relayRole, 256],
			["worker", identity.workerRole, 512],
			["reconcile", identity.workerRole, 512],
		] as const) {
			const logGroup =
				identity.logGroups[name === "reconcile" ? "worker" : name];
			if (!logGroup) throw new Error("Pipeline log group is required");
			const resource = new lambda.CfnFunction(this, name, {
				packageType: "Image",
				architectures: ["arm64"],
				code: { imageUri: image.valueAsString },
				imageConfig: { command: [`llm_gateway.${name}.handler`] },
				role: role.roleArn,
				timeout: 30,
				memorySize: memory,
				reservedConcurrentExecutions: name === "reconcile" ? 1 : 2,
				loggingConfig: { logGroup: logGroup.logGroupName },
				environment: {
					variables: {
						LEDGER_TABLE: data.ledger.tableName,
						USAGE_QUEUE_URL: data.usageQueue.queueUrl,
						...(name !== "relay"
							? { DSQL_ENDPOINT: data.cluster.attrEndpoint }
							: {}),
						...(name === "worker"
							? { ARCHIVE_BUCKET: data.archive.bucketName }
							: {}),
						...(name === "reconcile"
							? {
									CONTROL_TABLE: data.control.tableName,
									POOL_TABLE: data.pool.tableName,
								}
							: {}),
					},
				},
			});
			const reference = lambda.Function.fromFunctionAttributes(
				this,
				`${name}Reference`,
				{ functionArn: resource.attrArn, sameEnvironment: true },
			);
			pipeline[name] = reference;
			new CfnOutput(this, `${name}FunctionName`, { value: resource.ref });
			if (name === "reconcile") {
				new events.Rule(this, "RecoverySchedule", {
					schedule: events.Schedule.rate(Duration.minutes(5)),
					targets: [
						new targets.LambdaFunction(reference, { retryAttempts: 2 }),
					],
				});
			} else {
				const eventSourceArn =
					name === "relay"
						? data.ledger.tableStreamArn
						: data.usageQueue.queueArn;
				if (!eventSourceArn) throw new Error("Ledger stream is required");
				new lambda.CfnEventSourceMapping(this, `${name}Source`, {
					functionName: resource.ref,
					eventSourceArn,
					batchSize: 10,
					functionResponseTypes: ["ReportBatchItemFailures"],
					...(name === "relay"
						? {
								startingPosition: "TRIM_HORIZON",
								bisectBatchOnFunctionError: true,
							}
						: { scalingConfig: { maximumConcurrency: 2 } }),
				});
			}
		}
		for (const [name, target] of Object.entries({
			...functions,
			...pipeline,
		})) {
			new cloudwatch.Alarm(this, `${name}Errors`, {
				metric: target.metricErrors({ period: Duration.minutes(5) }),
				threshold: 1,
				evaluationPeriods: 1,
				treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
			});
		}
		new cloudwatch.Alarm(this, "DlqMessages", {
			metric: data.usageDlq.metricApproximateNumberOfMessagesVisible(),
			threshold: 1,
			evaluationPeriods: 1,
		});
		new cloudwatch.Alarm(this, "QueueAge", {
			metric: data.usageQueue.metricApproximateAgeOfOldestMessage(),
			threshold: 300,
			evaluationPeriods: 1,
		});
		new cloudwatch.Alarm(this, "PendingOutboxAge", {
			metric: new cloudwatch.Metric({
				namespace: "LLMGateway",
				metricName: "PendingOutboxAgeSeconds",
				dimensionsMap: { Project: "llm-gateway" },
				unit: cloudwatch.Unit.SECONDS,
				statistic: "Maximum",
				period: Duration.minutes(5),
			}),
			threshold: 300,
			evaluationPeriods: 1,
		});
	}
}
