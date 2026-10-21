import ky from "ky";
import { z } from "zod";
import type { AppConfig } from "../api/config";

const pendingKey = "llm-gateway.pkce";
const sessionKey = "llm-gateway.session";
const pendingSchema = z.object({
	state: z.string(),
	verifier: z.string(),
	createdAt: z.number(),
});
const sessionSchema = z.object({
	accessToken: z.string().min(1),
	expiresAt: z.number().finite(),
});
const tokenSchema = z.object({
	access_token: z.string().min(1),
	token_type: z.literal("Bearer"),
	expires_in: z.number().int().positive().max(86400),
});
export type Session = z.infer<typeof sessionSchema>;

export class SessionError extends Error {
	constructor(readonly reason: "expired" | "callback") {
		super(reason);
		this.name = "SessionError";
	}
}

function base64url(bytes: Uint8Array): string {
	return btoa(String.fromCharCode(...bytes))
		.replaceAll("+", "-")
		.replaceAll("/", "_")
		.replace(/=+$/, "");
}

export function clearSession(storage: Storage): void {
	storage.removeItem(pendingKey);
	storage.removeItem(sessionKey);
}

export function readSession(
	storage: Storage,
	now = Date.now(),
): Session | null {
	const raw = storage.getItem(sessionKey);
	if (!raw) return null;
	let value: unknown;
	try {
		value = JSON.parse(raw);
	} catch (error) {
		if (!(error instanceof SyntaxError)) throw error;
		clearSession(storage);
		return null;
	}
	const parsed = sessionSchema.safeParse(value);
	if (!parsed.success || parsed.data.expiresAt <= now) {
		clearSession(storage);
		return null;
	}
	return parsed.data;
}

export async function loginUrl(
	config: AppConfig,
	storage: Storage,
): Promise<string> {
	clearSession(storage);
	const verifier = base64url(crypto.getRandomValues(new Uint8Array(32)));
	const state = base64url(crypto.getRandomValues(new Uint8Array(32)));
	const challenge = base64url(
		new Uint8Array(
			await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier)),
		),
	);
	storage.setItem(
		pendingKey,
		JSON.stringify({ verifier, state, createdAt: Date.now() }),
	);
	const url = new URL("/oauth2/authorize", config.cognitoDomain);
	url.search = new URLSearchParams({
		response_type: "code",
		client_id: config.clientId,
		redirect_uri: config.redirectUri,
		scope: "openid email gateway/read gateway/write",
		code_challenge_method: "S256",
		code_challenge: challenge,
		state,
	}).toString();
	return url.href;
}

export async function completeLogin(
	config: AppConfig,
	search: string,
	storage: Storage,
): Promise<Session> {
	const params = new URLSearchParams(search);
	const raw = storage.getItem(pendingKey);
	clearSession(storage);
	let pending: z.infer<typeof pendingSchema>;
	try {
		pending = pendingSchema.parse(raw ? JSON.parse(raw) : null);
	} catch (error) {
		if (error instanceof SyntaxError || error instanceof z.ZodError)
			throw new SessionError("callback");
		throw error;
	}
	const code = params.get("code");
	if (
		params.has("error") ||
		!code ||
		params.getAll("code").length !== 1 ||
		params.getAll("state").length !== 1 ||
		params.get("state") !== pending.state ||
		Date.now() - pending.createdAt > 600_000 ||
		pending.createdAt > Date.now()
	)
		throw new SessionError("callback");
	const response = await ky
		.post(new URL("/oauth2/token", config.cognitoDomain), {
			body: new URLSearchParams({
				grant_type: "authorization_code",
				client_id: config.clientId,
				redirect_uri: config.redirectUri,
				code,
				code_verifier: pending.verifier,
			}),
			retry: 0,
			timeout: 10_000,
			credentials: "omit",
		})
		.json<unknown>();
	const token = tokenSchema.parse(response);
	const session = {
		accessToken: token.access_token,
		expiresAt: Date.now() + token.expires_in * 1000,
	};
	storage.setItem(sessionKey, JSON.stringify(session));
	return session;
}

export function logoutUrl(config: AppConfig, storage: Storage): string {
	clearSession(storage);
	const url = new URL("/logout", config.cognitoDomain);
	url.search = new URLSearchParams({
		client_id: config.clientId,
		logout_uri: new URL(config.redirectUri).origin,
	}).toString();
	return url.href;
}
