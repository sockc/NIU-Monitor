# RC15.5 / MotoDash RC7.5.1
Owner confirmed against official app: mileage_total and mileage are meters, time is seconds, estimatedMileage is km.
- Telegram latest ride: 1516 m -> 1.52 km; 264 s -> 4分24秒; cumulative 4687908 m -> 4687.91 km.
- Owner-scoped existing read cache publishes mileageTotalKm, lastRideDistanceM, lastRideDurationSeconds. Old RC7.4 raw cached reports are projected on read. The original report query timestamp is retained, not replaced with a vehicle report time.
- Daily mileage, energy units and reporting periods remain unverified. Energy raw fields stay in bounded private cache; not shown as actual energy. No fabricated average speed.
- Only existing manually requested ride_stats is used; no extra upstream request, control policy, credential, SQLite schema or backoff change.
- Upgrade script requires exact RC7.4 base and existing running service, preserves credentials and compose overlays; no real controls.
