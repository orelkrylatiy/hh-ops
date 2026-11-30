# Upstream review — 2026-11-30

Upstream [s3rgeym/hh-applicant-tool](https://github.com/s3rgeym/hh-applicant-tool) main
remains at [409e192](https://github.com/s3rgeym/hh-applicant-tool/commit/409e1925d55a146156d4811d985c2288975d6b1a),
the same revision covered by [the November 29 review](UPSTREAM_SYNC_2026-11-29.md).
No newer upstream commit was available at review time. Do not merge the
divergent runtime wholesale.

The local text generation adapter now delegates to the shared Humanizer
HTTP chain pinned at 03589c21aec1dcfe56278be0378562a9f509c82c. The separate
HH access-check flow is unchanged. No live HH requests were made.
