# Control report timestamp diagnosis

The complete candidate run at `c8a854ba` exposed the existing
`test_isoformat_sentinel` failure at the new control report's history anchor.
A focused unchanged run reproduced that exact failure. The source used a direct
datetime serializer, bypassing the project's `iso_utc` report convention and
omitting the zero microsecond fraction.

The existing real `run_control_matrix` smoke test is the agreed public boundary
for the correction. A literal full-precision UTC timestamp assertion reproduced
the behavior failure before any implementation change. The correction routes
the anchor through the existing `iso_utc` helper; it does not change the instant,
historical query or control expectations, and adds no sentinel exemption.

The isolated regression reruns the complete datetime serialization and control
matrix modules, including real SQLite, FTS and Chroma paths. The stored synthetic
matrix report is regenerated through its actual command entry point. Focused
results do not replace independent review or the complete candidate and exact
mainline merge suites. No personal data or production service is involved.
