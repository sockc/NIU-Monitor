# RC7.4 candidate: bounded read coalescing and diagnostics
Production report: endpoint /v5/scooter/list HTTP 500, persisted failure streak 8, 3600 second retry; root cause upstream is not established.

- A successful explicit owner-list refresh can supply one immediately following selected vehicle display refresh (15 seconds, same in-memory auth generation, single use). Explicit list requests, expired proof, restart, ownership/auth transition, and post-control refresh revalidate ownership. All actual control preflight remains unchanged.
- Active global backoff is surfaced immediately on last-good projected cache, including keys which did not themselves fail; missing snapshots return rate/backoff response. No new refresh queued during active backoff.
- Service status includes bounded per-source/per-endpoint actual upstream GET attempts during the last hour since process start (in RAM only). No tokens, serials or payloads logged. Source categories distinguish Dashboard display/control, Telegram, and heartbeat; Telegram control is included under Telegram.
- Existing persisted ownership-scoped SOC/status/mileage cache retained, with original sampling/query timestamps. No schema or authenticated request-frequency increase.
- The upstream 500 root cause, broader per-endpoint backoff separation, full ride report persistence, verified mileage units, and physical control behavior remain to be verified. Existing global backoff and current required ownership checks are intentionally retained.
