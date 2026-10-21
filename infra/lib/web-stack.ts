import { CfnOutput, Stack } from "aws-cdk-lib";
import * as cloudfront from "aws-cdk-lib/aws-cloudfront";
import * as origins from "aws-cdk-lib/aws-cloudfront-origins";
import * as iam from "aws-cdk-lib/aws-iam";
import type * as s3 from "aws-cdk-lib/aws-s3";
import { CfnBucketPolicy } from "aws-cdk-lib/aws-s3";
import type { Construct } from "constructs";
import type { DeploymentConfig } from "./data-stack.js";

export class WebStack extends Stack {
	readonly distribution: cloudfront.Distribution;

	constructor(
		scope: Construct,
		id: string,
		props: { readonly config: DeploymentConfig; readonly bucket: s3.Bucket },
	) {
		super(scope, id, { env: props.config });
		const oac = new cloudfront.CfnOriginAccessControl(this, "Oac", {
			originAccessControlConfig: {
				name: `${id}-s3`,
				originAccessControlOriginType: "s3",
				signingBehavior: "always",
				signingProtocol: "sigv4",
			},
		});
		const spa = new cloudfront.Function(this, "SpaRoutes", {
			code: cloudfront.FunctionCode.fromInline(
				"function handler(event) { var r = event.request; if (!r.uri.split('/').pop().includes('.')) r.uri = '/index.html'; return r; }",
			),
			runtime: cloudfront.FunctionRuntime.JS_2_0,
		});
		this.distribution = new cloudfront.Distribution(this, "Distribution", {
			defaultRootObject: "index.html",
			minimumProtocolVersion: cloudfront.SecurityPolicyProtocol.TLS_V1_2_2021,
			defaultBehavior: {
				origin: new origins.HttpOrigin(props.bucket.bucketRegionalDomainName),
				viewerProtocolPolicy: cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
				allowedMethods: cloudfront.AllowedMethods.ALLOW_GET_HEAD_OPTIONS,
				cachePolicy: cloudfront.CachePolicy.CACHING_DISABLED,
				responseHeadersPolicy:
					cloudfront.ResponseHeadersPolicy.SECURITY_HEADERS,
				functionAssociations: [
					{
						function: spa,
						eventType: cloudfront.FunctionEventType.VIEWER_REQUEST,
					},
				],
			},
		});
		const resource = this.distribution.node.defaultChild;
		if (!(resource instanceof cloudfront.CfnDistribution))
			throw new TypeError("CloudFront resource missing");
		resource.addPropertyDeletionOverride(
			"DistributionConfig.Origins.0.CustomOriginConfig",
		);
		resource.addPropertyOverride(
			"DistributionConfig.Origins.0.S3OriginConfig",
			{ OriginAccessIdentity: "" },
		);
		resource.addPropertyOverride(
			"DistributionConfig.Origins.0.OriginAccessControlId",
			oac.attrId,
		);
		new CfnBucketPolicy(this, "BucketPolicy", {
			bucket: props.bucket.bucketName,
			policyDocument: new iam.PolicyDocument({
				statements: [
					new iam.PolicyStatement({
						effect: iam.Effect.DENY,
						principals: [new iam.AnyPrincipal()],
						actions: ["s3:*"],
						resources: [
							props.bucket.bucketArn,
							props.bucket.arnForObjects("*"),
						],
						conditions: { Bool: { "aws:SecureTransport": "false" } },
					}),
					new iam.PolicyStatement({
						principals: [new iam.ServicePrincipal("cloudfront.amazonaws.com")],
						actions: ["s3:GetObject"],
						resources: [props.bucket.arnForObjects("*")],
						conditions: {
							StringEquals: {
								"AWS:SourceArn": this.formatArn({
									service: "cloudfront",
									region: "",
									resource: "distribution",
									resourceName: this.distribution.distributionId,
								}),
							},
						},
					}),
				],
			}).toJSON(),
		});
		new CfnOutput(this, "UiUrl", {
			value: `https://${this.distribution.distributionDomainName}`,
		});
		new CfnOutput(this, "DistributionId", {
			value: this.distribution.distributionId,
		});
	}
}
