import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { CalendarDays, Home, Settings } from "lucide-react";
import { ZenMarkdown } from "@/lib/ZenMarkdown";
import { api } from "@/api/client";
import { useSWR } from "@/lib/useSWR";
import { CalendarCard } from "@/components/CalendarCard";
import { SyncCard } from "@/components/SyncCard";
import { eventDayKey, fmtDateTime, fmtDateTimeInZone, fmtTime } from "@/lib/format";
import type { Event } from "@/types";

type Digest = {
	generated_at: string;
	markdown: string;
	source: string;
	generated_by?: "ai" | "deterministic" | "legacy";
};

function eventChipClass(kind: string): string {
	if (kind === "assignment" || kind === "deadline") return "chip violet";
	if (kind === "exam" || kind === "quiz") return "chip red";
	return "chip";
}

export function TodayPage() {
	// SWR-cached loads: revisiting this tab paints instantly and revalidates
	const [digest, digestLoading] = useSWR<Digest | null>(
		"digest",
		api.digest,
		null,
	);
	// The digest artifact is stamped by the UTC container. Fetch the server's
	// configured zone so the label shows 05:03 EST, not 10:03 UTC.
	const [digestZone, setDigestZone] = useState<string | null>(null)
	useEffect(() => {
		api.syncStatus()
			.then((s) => setDigestZone(s.auto_sync?.timezone ?? null))
			.catch(() => {})
	}, [])
	const [events, eventsLoading] = useSWR<Event[]>(
		"events-next-7",
		api.eventsNext7,
		[],
	);

	const today = new Date().toLocaleDateString(undefined, {
		weekday: "long",
		month: "long",
		day: "numeric",
	});

	const grouped = new Map<string, Event[]>();
	for (const e of events) {
		const k = eventDayKey(e);
		if (!grouped.has(k)) grouped.set(k, []);
		grouped.get(k)!.push(e);
	}
	const days = [...grouped.entries()].sort(([a], [b]) => a.localeCompare(b));

	return (
		<div className="page">
			<div className="page-col wide">
				<div>
					<div className="page-head">
						<div>
							<h1 className="page-title">Home</h1>
							<p className="page-sub">{today}</p>
						</div>
						<Link
							to="/settings"
							className="icon-btn mobile-only page-settings"
							title="Settings"
							aria-label="Settings"
						>
							<Settings size={18} />
						</Link>
					</div>
				</div>

				<div className="dash-grid">
					<div className="dash-col">
						<div className="card">
							<p className="card-title">
								<Home size={14} /> Digest
								{digest && (
									<span
										style={{
											marginLeft: "auto",
											fontWeight: 400,
											color: "var(--text-3)",
										}}
									>
										{fmtDateTimeInZone(digest.generated_at, digestZone)}
									</span>
								)}
							</p>
							{digest ? (
								<ZenMarkdown content={digest.markdown} />
							) : digestLoading ? (
								<div className="empty compact">Loading…</div>
							) : (
								<div className="empty compact">
									No digest yet — it generates after the next sync.
								</div>
							)}
						</div>

						<div className="card">
							<p className="card-title">
								<CalendarDays size={14} /> Next 7 days
							</p>
							{!eventsLoading && days.length === 0 && (
								<div className="empty compact">
									Nothing scheduled — the pilot term has ended.
								</div>
							)}
							{days.map(([day, evs]) => (
								<div
									className="row"
									key={day}
									style={{ alignItems: "flex-start" }}
								>
									<div style={{ minWidth: 86, paddingTop: 1 }}>
										<div className="row-title" style={{ fontSize: 13 }}>
											{new Date(`${day}T12:00`).toLocaleDateString(undefined, {
												weekday: "short",
											})}
										</div>
										<div className="row-sub">
											{new Date(`${day}T12:00`).toLocaleDateString(undefined, {
												month: "short",
												day: "numeric",
											})}
										</div>
									</div>
									<div
										className="row-main"
										style={{ display: "flex", flexDirection: "column", gap: 6 }}
									>
										{evs.map((e) => (
											<div
												key={e.id}
												style={{
													display: "flex",
													alignItems: "center",
													gap: 10,
												}}
											>
												<div className="row-main">
													<div className="row-title">{e.title}</div>
													<div className="row-sub">
														{e.course_code ?? ""}
														{e.ends_at
															? ` · ${fmtTime(e.starts_at)}–${fmtTime(e.ends_at)}`
															: ` · ${fmtDateTime(e.starts_at)}`}
													</div>
												</div>
												<span className={eventChipClass(e.kind)}>{e.kind}</span>
											</div>
										))}
									</div>
								</div>
							))}
						</div>
					</div>

					<div className="dash-col">
						<CalendarCard />
						<SyncCard />
					</div>
				</div>
			</div>
		</div>
	);
}
