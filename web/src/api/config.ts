import { z } from "zod";

const endpoint = z.url().refine((value) => {
	const url = new URL(value);
	return (
		!url.username &&
		!url.password &&
		!url.hash &&
		!url.search &&
		(url.protocol === "https:" ||
			(url.protocol === "http:" &&
				["localhost", "127.0.0.1"].includes(url.hostname)))
	);
});

export const configSchema = z.object({
	apiBaseUrl: endpoint,
	gatewayUrl: endpoint,
	cognitoDomain: endpoint,
	clientId: z.string().min(1),
	redirectUri: endpoint,
});
export type AppConfig = z.infer<typeof configSchema>;
