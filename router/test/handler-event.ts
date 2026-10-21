import type { LambdaFunctionURLEvent } from "aws-lambda";
export function event(
	headers: Record<string, string> = {},
	body = "{}",
	path = "/v1/chat/completions",
): LambdaFunctionURLEvent {
	return {
		version: "2.0",
		routeKey: "$default",
		rawPath: path,
		rawQueryString: "",
		headers,
		body,
		isBase64Encoded: false,
		requestContext: {
			accountId: "synthetic",
			apiId: "synthetic",
			domainName: "synthetic",
			domainPrefix: "synthetic",
			http: {
				method: path === "/v1/models" ? "GET" : "POST",
				path,
				protocol: "HTTP/1.1",
				sourceIp: "127.0.0.1",
				userAgent: "fixture",
			},
			requestId: "untrusted-client-request",
			routeKey: "$default",
			stage: "$default",
			time: "",
			timeEpoch: 0,
		},
	};
}
