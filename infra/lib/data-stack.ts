import { CfnOutput, Duration, RemovalPolicy, Stack } from "aws-cdk-lib";
import * as dsql from "aws-cdk-lib/aws-dsql";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as sqs from "aws-cdk-lib/aws-sqs";
import type { Construct } from "constructs";

export class ConfigurationError extends Error {
	readonly field: string;
	constructor(field: string) {
		super(`Invalid deployment configuration: ${field}`);
		this.name = "ConfigurationError";
		this.field = field;
	}
}

export function deploymentConfig(
	input: Readonly<Record<string, string | undefined>>,
) {
	const account = input["GATEWAY_ACCOUNT"];
	if (
		!account ||
		!/^\d{12}$/.test(account) ||
		account !== input["CDK_DEFAULT_ACCOUNT"]
	) {
		throw new ConfigurationError("account");
	}
	if (input["CDK_DEFAULT_REGION"] !== "ap-northeast-1") {
		throw new ConfigurationError("region");
	}
	if (
		input["GATEWAY_PUBLIC_STORAGE"] !== undefined &&
		input["GATEWAY_PUBLIC_STORAGE"] !== "false"
	) {
		throw new ConfigurationError("public storage");
	}
	const callbackUrl = input["GATEWAY_CALLBACK_URL"];
	const callback = callbackUrl ? URL.parse(callbackUrl) : null;
	if (
		!callback ||
		callback.username ||
		callback.password ||
		callback.hash ||
		!(
			callback.protocol === "https:" ||
			(callback.protocol === "http:" && callback.hostname === "localhost")
		)
	) {
		throw new ConfigurationError("callback URL");
	}
	return {
		account,
		region: "ap-northeast-1",
		callbackUrl: callback.href,
	} as const;
}

export type DeploymentConfig = ReturnType<typeof deploymentConfig>;

export class DataStack extends Stack {
	readonly control: dynamodb.Table;
	readonly ledger: dynamodb.Table;
	readonly pool: dynamodb.Table;
	readonly usageQueue: sqs.Queue;
	readonly usageDlq: sqs.Queue;
	readonly artifacts: s3.Bucket;
	readonly archive: s3.Bucket;
	readonly web: s3.Bucket;
	readonly cluster: dsql.CfnCluster;
	readonly usageConsumer = {
		batchSize: 10,
		reportBatchItemFailures: true,
	} as const;
	readonly usageWorkerTimeout = Duration.seconds(30);

	constructor(scope: Construct, id: string, config: DeploymentConfig) {
		super(scope, id, { env: config, terminationProtection: true });
		const tableProps = {
			partitionKey: { name: "pk", type: dynamodb.AttributeType.STRING },
			sortKey: { name: "sk", type: dynamodb.AttributeType.STRING },
			billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
			pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true },
			encryption: dynamodb.TableEncryption.AWS_MANAGED,
			timeToLiveAttribute: "ttlEpochSeconds",
			deletionProtection: true,
			removalPolicy: RemovalPolicy.RETAIN,
		};
		this.control = new dynamodb.Table(this, "Control", tableProps);
		this.control.addGlobalSecondaryIndex({
			indexName: "org-keys",
			partitionKey: { name: "orgPk", type: dynamodb.AttributeType.STRING },
			sortKey: { name: "orgSk", type: dynamodb.AttributeType.STRING },
			projectionType: dynamodb.ProjectionType.ALL,
		});
		this.ledger = new dynamodb.Table(this, "Ledger", {
			...tableProps,
			stream: dynamodb.StreamViewType.NEW_IMAGE,
		});
		for (const [indexName, partition, sort] of [
			["pending-outbox", "pendingPk", "pendingSk"],
			["unfinished-attempts", "unfinishedPk", "unfinishedSk"],
		] as const) {
			this.ledger.addGlobalSecondaryIndex({
				indexName,
				partitionKey: { name: partition, type: dynamodb.AttributeType.STRING },
				sortKey: { name: sort, type: dynamodb.AttributeType.STRING },
				projectionType: dynamodb.ProjectionType.ALL,
			});
		}
		this.pool = new dynamodb.Table(this, "Pool", tableProps);
		this.usageDlq = new sqs.Queue(this, "UsageDlq", {
			retentionPeriod: Duration.days(14),
			encryption: sqs.QueueEncryption.SQS_MANAGED,
			enforceSSL: true,
			removalPolicy: RemovalPolicy.RETAIN,
		});
		this.usageQueue = new sqs.Queue(this, "UsageQueue", {
			retentionPeriod: Duration.days(14),
			visibilityTimeout: Duration.seconds(180),
			encryption: sqs.QueueEncryption.SQS_MANAGED,
			enforceSSL: true,
			deadLetterQueue: { queue: this.usageDlq, maxReceiveCount: 5 },
			removalPolicy: RemovalPolicy.RETAIN,
		});
		const bucketProps = {
			blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
			encryption: s3.BucketEncryption.S3_MANAGED,
			enforceSSL: true,
			objectOwnership: s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
			removalPolicy: RemovalPolicy.RETAIN,
		};
		this.artifacts = new s3.Bucket(this, "Artifacts", {
			...bucketProps,
			versioned: true,
			lifecycleRules: [
				{
					noncurrentVersionExpiration: Duration.days(90),
					abortIncompleteMultipartUploadAfter: Duration.days(1),
				},
			],
		});
		this.archive = new s3.Bucket(this, "Archive", {
			...bucketProps,
			lifecycleRules: [
				{ prefix: "terminal/", expiration: Duration.days(90) },
				{ prefix: "audit/", expiration: Duration.days(90) },
				{
					abortIncompleteMultipartUploadAfter: Duration.days(1),
				},
			],
		});
		this.web = new s3.Bucket(this, "Web", {
			...bucketProps,
			enforceSSL: false,
			versioned: true,
			lifecycleRules: [{ noncurrentVersionExpiration: Duration.days(90) }],
		});
		this.cluster = new dsql.CfnCluster(this, "Dsql", {
			deletionProtectionEnabled: true,
		});
		this.cluster.applyRemovalPolicy(RemovalPolicy.RETAIN);
		for (const [name, value] of Object.entries({
			ControlTableName: this.control.tableName,
			LedgerTableName: this.ledger.tableName,
			PoolTableName: this.pool.tableName,
			UsageQueueUrl: this.usageQueue.queueUrl,
			UsageDlqUrl: this.usageDlq.queueUrl,
			ArtifactsBucketName: this.artifacts.bucketName,
			ArchiveBucketName: this.archive.bucketName,
			WebBucketName: this.web.bucketName,
			DsqlEndpoint: this.cluster.attrEndpoint,
			DsqlClusterArn: this.cluster.attrResourceArn,
		}))
			new CfnOutput(this, name, { value });
	}
}
