import { describe, expect, it } from "vitest";
import {
	GatewayError,
	gatewayMessage,
	mergeChunk,
	readStream,
	type StreamResult,
} from "../src/api/playground";

describe("gateway error messages", () => {
	it.each([
		new GatewayError("request_failed", 503),
		new TypeError("private-network-details"),
		new DOMException("private-timeout-details", "TimeoutError"),
		new SyntaxError("private-response-details"),
	])(
		"does not imply inference billing when a catalog read fails: %s",
		(error) => {
			// Given: a failed read that cannot have reserved inference usage.
			// When: the shared request error is presented to the user.
			const message = gatewayMessage(error);
			// Then: no inference billing claim or raw transport detail is displayed.
			expect(message).not.toMatch(/사용량|예약금|private-/);
			expect(message).not.toBe("");
		},
	);
	it("keeps the reservation warning when chat ends without settlement", async () => {
		// Given: the inference transport ends before its completion marker.
		const failure = await readStream(
			response(['data: {"choices":[]}\n\n']),
			new AbortController().signal,
			() => {},
		).catch((error: unknown) => error);
		// When: chat presents its unresolved result.
		const message = gatewayMessage(failure, "inference");
		// Then: reservation and automatic resend warnings remain visible.
		expect(message).toMatch(/사용량.*미확정.*예약금.*유지/);
		expect(message).toMatch(/자동.*재전송.*않/);
	});
});

function response(parts: readonly string[]) {
	return new Response(
		new ReadableStream({
			start(controller) {
				for (const part of parts)
					controller.enqueue(new TextEncoder().encode(part));
				controller.close();
			},
		}),
	);
}

describe("gateway stream", () => {
	it("preserves text and tool argument order when frames cross transport chunks", async () => {
		// Given: SSE frames split across transport boundaries, including CRLF.
		const wire =
			'data: {"choices":[{"delta":{"content":"한글","tool_calls":[{"index":0,"function":{"name":"lookup","arguments":"{\\"x\\":"}}]}}]}\r\n\r\ndata: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"1}"}}]}}]}\n\ndata: [DONE]\n\n';
		let result: StreamResult = { text: "", tools: [] };
		// When: the stream is consumed.
		await readStream(
			response([wire.slice(0, 17), wire.slice(17, 130), wire.slice(130)]),
			new AbortController().signal,
			(chunk) => {
				result = mergeChunk(result, chunk);
			},
		);
		// Then: arguments remain literal fragments, never executed or parsed.
		expect(result).toEqual({
			text: "한글",
			tools: [{ index: 0, name: "lookup", arguments: '{"x":1}' }],
		});
	});
	it.each([
		['data: {"choices":[]}\n\n', "usage_unavailable"],
		[
			'event: error\ndata: {"error":{"code":"usage_unavailable","message":"private-provider-body"}}\n\ndata: [DONE]\n\n',
			"usage_unavailable",
		],
	])(
		"rejects unknown settlement without a successful DONE: %s",
		async (wire, code) => {
			// Given: missing DONE or an explicit failure before DONE.
			const stream = response([wire]);
			// When / Then: no successful completion is reported.
			await expect(
				readStream(stream, new AbortController().signal, () => {}),
			).rejects.toMatchObject({ code });
		},
	);
	it("rejects malformed event payload instead of silently completing", async () => {
		// Given / When / Then: malformed input cannot become a completed stream.
		await expect(
			readStream(
				response(["data: broken\n\ndata: [DONE]\n\n"]),
				new AbortController().signal,
				() => {},
			),
		).rejects.toBeInstanceOf(GatewayError);
	});
	it("cancels a held stream without accepting late output when stopped", async () => {
		// Given: an open transport with no terminal frame.
		const controller = new AbortController();
		let cancelled = false;
		let chunks = 0;
		const stream = new Response(
			new ReadableStream({
				cancel() {
					cancelled = true;
				},
			}),
		);
		const pending = readStream(stream, controller.signal, () => {
			chunks++;
		});
		// When: the caller stops receiving.
		controller.abort();
		// Then: the reader releases transport and cannot report completion or output.
		await expect(pending).rejects.toMatchObject({ name: "AbortError" });
		expect(cancelled).toBe(true);
		expect(chunks).toBe(0);
	});
	it("rejects a DONE marker in an error event", async () => {
		// Given / When / Then: terminal-looking data cannot override an error event.
		await expect(
			readStream(
				response(["event: error\ndata: [DONE]\n\n"]),
				new AbortController().signal,
				() => {},
			),
		).rejects.toMatchObject({ code: "invalid_stream" });
	});
});
