import ky from "ky";
import { createRoot } from "react-dom/client";
import { configSchema } from "../api/config";
import { StatusPanel } from "../components/StatusPanel";
import { App } from "./App";

const container = document.getElementById("root");
if (!container) throw new TypeError("Root element missing");
const root = createRoot(container);
try {
	const config = configSchema.parse(
		await ky.get("/config.json", { retry: 0, timeout: 10_000 }).json<unknown>(),
	);
	root.render(<App config={config} />);
} catch (error) {
	if (!(error instanceof Error)) throw error;
	root.render(
		<main className="login">
			<StatusPanel
				title="연결 설정을 불러오지 못했습니다"
				message="관리자에게 문의하거나 페이지를 새로고침해 주세요."
				error
			/>
		</main>,
	);
}
