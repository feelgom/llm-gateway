import { App, Stack } from "aws-cdk-lib";
import { Match, Template } from "aws-cdk-lib/assertions";
import { BlockPublicAccess, Bucket } from "aws-cdk-lib/aws-s3";
import { describe, expect, it } from "vitest";
import { WebStack } from "../lib/web-stack.js";

describe("web stack", () => {
	it("restricts private origin reads to its distribution when synthesized", () => {
		const app = new App();
		const config = {
			account: "111111111111",
			region: "ap-northeast-1",
			callbackUrl: "https://example.invalid/callback",
		} as const;
		const data = new Stack(app, "Data", { env: config });
		const bucket = new Bucket(data, "Web", {
			blockPublicAccess: BlockPublicAccess.BLOCK_ALL,
		});
		const web = new WebStack(app, "Web", { config, bucket });
		const template = Template.fromStack(web);
		template.hasResourceProperties("AWS::CloudFront::OriginAccessControl", {
			OriginAccessControlConfig: {
				SigningBehavior: "always",
				SigningProtocol: "sigv4",
				OriginAccessControlOriginType: "s3",
			},
		});
		template.hasResourceProperties("AWS::CloudFront::Distribution", {
			DistributionConfig: {
				Origins: [
					Match.objectLike({
						OriginAccessControlId: Match.anyValue(),
						S3OriginConfig: { OriginAccessIdentity: "" },
						CustomOriginConfig: Match.absent(),
					}),
				],
				DefaultCacheBehavior: Match.objectLike({
					ViewerProtocolPolicy: "redirect-to-https",
				}),
				CustomErrorResponses: Match.absent(),
			},
		});
		template.hasResourceProperties("AWS::S3::BucketPolicy", {
			PolicyDocument: {
				Statement: Match.arrayWith([
					Match.objectLike({
						Effect: "Deny",
						Action: "s3:*",
						Condition: { Bool: { "aws:SecureTransport": "false" } },
					}),
					Match.objectLike({
						Action: "s3:GetObject",
						Principal: { Service: "cloudfront.amazonaws.com" },
						Condition: { StringEquals: { "AWS:SourceArn": Match.anyValue() } },
					}),
				]),
			},
		});
		expect(() => app.synth()).not.toThrow();
	});
});
