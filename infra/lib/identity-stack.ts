import {
	ArnFormat,
	CfnOutput,
	Duration,
	RemovalPolicy,
	Stack,
} from "aws-cdk-lib";
import * as cognito from "aws-cdk-lib/aws-cognito";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import type { Construct } from "constructs";
import type { DataStack, DeploymentConfig } from "./data-stack.js";

export class IdentityStack extends Stack {
	readonly userPool: cognito.UserPool;
	readonly client: cognito.UserPoolClient;
	readonly gatewayRole: iam.Role;
	readonly adminRole: iam.Role;
	readonly workerRole: iam.Role;
	readonly relayRole: iam.Role;
	readonly migrationRole: iam.Role;
	readonly runtimePolicy: iam.ManagedPolicy;
	readonly logGroups: Readonly<Record<string, logs.LogGroup>>;

	constructor(
		scope: Construct,
		id: string,
		props: { readonly config: DeploymentConfig; readonly data: DataStack },
	) {
		super(scope, id, { env: props.config, terminationProtection: true });
		const { data, config } = props;
		this.userPool = new cognito.UserPool(this, "Users", {
			selfSignUpEnabled: false,
			signInAliases: { email: true },
			accountRecovery: cognito.AccountRecovery.EMAIL_ONLY,
			deletionProtection: true,
			removalPolicy: RemovalPolicy.RETAIN,
		});
		const readScope = new cognito.ResourceServerScope({
			scopeName: "read",
			scopeDescription: "Read authorized resources",
		});
		const writeScope = new cognito.ResourceServerScope({
			scopeName: "write",
			scopeDescription: "Mutate authorized resources",
		});
		const resourceServer = this.userPool.addResourceServer("GatewayApi", {
			identifier: "gateway",
			scopes: [readScope, writeScope],
		});
		this.client = this.userPool.addClient("WebClient", {
			generateSecret: false,
			preventUserExistenceErrors: true,
			enableTokenRevocation: true,
			accessTokenValidity: Duration.minutes(15),
			idTokenValidity: Duration.minutes(15),
			refreshTokenValidity: Duration.days(1),
			authFlows: { userPassword: false },
			oAuth: {
				flows: { authorizationCodeGrant: true },
				scopes: [
					cognito.OAuthScope.OPENID,
					cognito.OAuthScope.EMAIL,
					cognito.OAuthScope.resourceServer(resourceServer, readScope),
					cognito.OAuthScope.resourceServer(resourceServer, writeScope),
				],
				callbackUrls: [config.callbackUrl],
				logoutUrls: [new URL(config.callbackUrl).origin],
			},
		});
		const domain = this.userPool.addDomain("Login", {
			cognitoDomain: { domainPrefix: `llm-gateway-${config.account}` },
		});
		this.gatewayRole = new iam.Role(this, "GatewayRole", {
			assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),
		});
		this.adminRole = new iam.Role(this, "AdminRole", {
			assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),
		});
		this.workerRole = new iam.Role(this, "WorkerRole", {
			assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),
		});
		this.relayRole = new iam.Role(this, "RelayRole", {
			assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),
		});
		this.migrationRole = new iam.Role(this, "MigrationRole", {
			assumedBy: new iam.AccountPrincipal(config.account),
		});
		const logGroups: Record<string, logs.LogGroup> = {};
		for (const [name, role] of Object.entries({
			gateway: this.gatewayRole,
			admin: this.adminRole,
			worker: this.workerRole,
			relay: this.relayRole,
		})) {
			const group = new logs.LogGroup(this, `${name}Logs`, {
				retention: logs.RetentionDays.TWO_WEEKS,
				removalPolicy: RemovalPolicy.RETAIN,
			});
			group.grantWrite(role);
			logGroups[name] = group;
		}
		const runtimeLogs = new logs.LogGroup(this, "RuntimeLogs", {
			retention: logs.RetentionDays.TWO_WEEKS,
			removalPolicy: RemovalPolicy.RETAIN,
		});
		logGroups["runtime"] = runtimeLogs;
		this.logGroups = logGroups;
		const read = [
			"dynamodb:GetItem",
			"dynamodb:Query",
			"dynamodb:BatchGetItem",
		];
		const write = [
			...read,
			"dynamodb:PutItem",
			"dynamodb:UpdateItem",
			"dynamodb:DeleteItem",
			"dynamodb:ConditionCheckItem",
		];
		this.gatewayRole.addToPolicy(
			new iam.PolicyStatement({
				actions: read,
				resources: [data.control.tableArn],
			}),
		);
		this.gatewayRole.addToPolicy(
			new iam.PolicyStatement({
				actions: write,
				resources: [data.pool.tableArn],
			}),
		);
		this.adminRole.addToPolicy(
			new iam.PolicyStatement({
				actions: write,
				resources: [
					data.control.tableArn,
					data.ledger.tableArn,
					`${data.control.tableArn}/index/org-keys`,
					`${data.ledger.tableArn}/index/unfinished-attempts`,
				],
			}),
		);
		this.adminRole.addToPolicy(
			new iam.PolicyStatement({
				actions: ["cognito-idp:AdminGetUser", "cognito-idp:ListUsers"],
				resources: [this.userPool.userPoolArn],
			}),
		);
		const secretArn = this.formatArn({
			service: "secretsmanager",
			resource: "secret",
			resourceName: "llm-gateway/providers/*",
			arnFormat: ArnFormat.COLON_RESOURCE_NAME,
		});
		this.adminRole.addToPolicy(
			new iam.PolicyStatement({
				actions: ["secretsmanager:PutSecretValue"],
				resources: [secretArn],
			}),
		);
		this.runtimePolicy = new iam.ManagedPolicy(this, "RuntimePolicy", {
			statements: [
				new iam.PolicyStatement({
					actions: [...read, "dynamodb:ConditionCheckItem"],
					resources: [data.control.tableArn],
				}),
				new iam.PolicyStatement({
					actions: write,
					resources: [data.ledger.tableArn, data.pool.tableArn],
				}),
				new iam.PolicyStatement({
					actions: ["secretsmanager:GetSecretValue"],
					resources: [secretArn],
				}),
				new iam.PolicyStatement({
					actions: ["logs:CreateLogStream", "logs:PutLogEvents"],
					resources: [runtimeLogs.logGroupArn],
				}),
			],
		});
		this.relayRole.addToPolicy(
			new iam.PolicyStatement({
				actions: ["dynamodb:GetItem", "dynamodb:Query", "dynamodb:UpdateItem"],
				resources: [
					data.ledger.tableArn,
					`${data.ledger.tableArn}/index/pending-outbox`,
				],
			}),
		);
		// ListStreams does not support resource-level IAM; CDK scopes the remaining stream actions.
		data.ledger.grantStreamRead(this.relayRole);
		data.usageQueue.grantSendMessages(this.relayRole);
		data.usageQueue.grantConsumeMessages(this.workerRole);
		this.workerRole.addToPolicy(
			new iam.PolicyStatement({
				actions: ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"],
				resources: [
					data.archive.arnForObjects("unresolved/*"),
					data.archive.arnForObjects("terminal/*"),
					data.archive.arnForObjects("audit/*"),
				],
			}),
		);
		this.workerRole.addToPolicy(
			new iam.PolicyStatement({
				actions: ["s3:ListBucket"],
				resources: [data.archive.bucketArn],
				conditions: {
					StringLike: {
						"s3:prefix": ["unresolved/*", "terminal/*", "audit/*"],
					},
				},
			}),
		);
		this.workerRole.addToPolicy(
			new iam.PolicyStatement({
				actions: write,
				resources: [
					data.ledger.tableArn,
					`${data.ledger.tableArn}/index/pending-outbox`,
					`${data.ledger.tableArn}/index/unfinished-attempts`,
				],
			}),
		);
		this.workerRole.addToPolicy(
			new iam.PolicyStatement({
				actions: ["dynamodb:GetItem", "dynamodb:ConditionCheckItem"],
				resources: [data.control.tableArn],
			}),
		);
		this.workerRole.addToPolicy(
			new iam.PolicyStatement({
				actions: ["dynamodb:Query", "dynamodb:DeleteItem"],
				resources: [data.pool.tableArn],
			}),
		);
		data.usageQueue.grantSendMessages(this.workerRole);
		this.workerRole.addToPolicy(
			new iam.PolicyStatement({
				actions: ["cloudwatch:PutMetricData"],
				resources: ["*"],
				conditions: { StringEquals: { "cloudwatch:namespace": "LLMGateway" } },
			}),
		);
		for (const role of [this.adminRole, this.workerRole])
			role.addToPolicy(
				new iam.PolicyStatement({
					actions: ["dsql:DbConnect"],
					resources: [data.cluster.attrResourceArn],
				}),
			);
		this.migrationRole.addToPolicy(
			new iam.PolicyStatement({
				actions: ["dsql:DbConnectAdmin"],
				resources: [data.cluster.attrResourceArn],
			}),
		);
		for (const [name, value] of Object.entries({
			UserPoolId: this.userPool.userPoolId,
			UserPoolClientId: this.client.userPoolClientId,
			IssuerUrl: this.userPool.userPoolProviderUrl,
			LoginUrl: domain.baseUrl(),
			ReadScope: "gateway/read",
			WriteScope: "gateway/write",
			GatewayRoleArn: this.gatewayRole.roleArn,
			AdminRoleArn: this.adminRole.roleArn,
			WorkerRoleArn: this.workerRole.roleArn,
			RelayRoleArn: this.relayRole.roleArn,
			MigrationRoleArn: this.migrationRole.roleArn,
			RuntimePolicyArn: this.runtimePolicy.managedPolicyArn,
			ProviderSecretArnPattern: secretArn,
		}))
			new CfnOutput(this, name, { value });
	}
}
