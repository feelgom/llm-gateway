export function StatusPanel({
	title,
	message,
	error = false,
	retry,
}: {
	readonly title: string;
	readonly message: string;
	readonly error?: boolean;
	readonly retry?: () => void;
}) {
	return (
		<section className="status-panel" role={error ? "alert" : "status"}>
			<h2>{title}</h2>
			<p>{message}</p>
			{retry && (
				<button type="button" onClick={retry}>
					다시 시도
				</button>
			)}
		</section>
	);
}
