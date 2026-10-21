import { request as httpRequest, type IncomingMessage } from "node:http";
import { request as httpsRequest } from "node:https";
import { GatewayError } from "./intake.js";

export type UpstreamRequest = {
	readonly method: string;
	readonly path: string;
	readonly body: Buffer | undefined;
	readonly headers: Readonly<Record<string, string>>;
	readonly onDispatch: () => void;
};
export type Timeouts = { readonly connect: number; readonly read: number };
export const upstreamTimeouts = { connect: 10000, read: 120000 } as const;

export function transport(
	endpoint: URL,
	input: UpstreamRequest,
	signal: AbortSignal,
	timeouts: Timeouts = upstreamTimeouts,
): Promise<IncomingMessage> {
	return new Promise((resolve, reject) => {
		const request = endpoint.protocol === "https:" ? httpsRequest : httpRequest;
		const req = request(new URL(input.path, endpoint), {
			method: input.method,
			headers: input.headers,
			signal,
		});
		const connectionTimer = setTimeout(
			() => req.destroy(new GatewayError(504, "gateway_timeout")),
			timeouts.connect,
		);
		req.once("socket", (socket) => {
			if (!socket.connecting) clearTimeout(connectionTimer);
			else
				socket.once(
					endpoint.protocol === "https:" ? "secureConnect" : "connect",
					() => clearTimeout(connectionTimer),
				);
		});
		req.setTimeout(timeouts.read, () =>
			req.destroy(new GatewayError(504, "gateway_timeout")),
		);
		req.once("response", (response) => {
			clearTimeout(connectionTimer);
			resolve(response);
		});
		req.once("error", (error) => {
			clearTimeout(connectionTimer);
			reject(error);
		});
		input.onDispatch();
		req.end(input.body);
	});
}
