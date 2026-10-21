import { once } from "node:events";
import { createServer } from "node:http";
import { createServer as createTcpServer } from "node:net";
import { describe, expect, it } from "vitest";
import { transport } from "../src/transport.js";
import { close, listen } from "./fixture.js";

describe("real socket timeout boundaries", () => {
	it("aborts a stalled upstream at the bounded read timeout", async () => {
		// Given
		const upstream = createServer(() => undefined);
		const destination = await listen(upstream);
		try {
			// When / Then: exercise real socket timer with a short test duration.
			await expect(
				transport(
					destination,
					{
						method: "GET",
						path: "/v1/models",
						body: undefined,
						headers: {},
						onDispatch() {},
					},
					AbortSignal.timeout(2000),
					{ connect: 1000, read: 25 },
				),
			).rejects.toMatchObject({ status: 504 });
		} finally {
			await close(upstream);
		}
	});
	it("aborts a stalled TLS handshake at the bounded connect timeout", async () => {
		// Given: accepted TCP socket that never completes TLS.
		const sockets = new Set<import("node:net").Socket>();
		const server = createTcpServer((socket) => {
			sockets.add(socket);
			socket.once("close", () => sockets.delete(socket));
		});
		server.listen(0, "127.0.0.1");
		await once(server, "listening");
		const address = server.address();
		if (!address || typeof address === "string")
			throw new Error("missing port");
		try {
			// When / Then
			await expect(
				transport(
					new URL(`https://127.0.0.1:${address.port}`),
					{
						method: "GET",
						path: "/v1/models",
						body: undefined,
						headers: {},
						onDispatch() {},
					},
					AbortSignal.timeout(2000),
					{ connect: 25, read: 1000 },
				),
			).rejects.toMatchObject({ status: 504 });
		} finally {
			for (const socket of sockets) socket.destroy();
			await new Promise<void>((resolve) => server.close(() => resolve()));
		}
	});
});
