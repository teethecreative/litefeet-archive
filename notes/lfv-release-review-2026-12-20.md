# LFV release review — December 20, 2026

## Prepared changes
- Active app now exposes editorial administration, public articles and revocable private draft links. The earlier editor was registered in the legacy application only.
- The 2026 Awards URL opens the final ballot. Remove public participation totals and the nightly notice.
- Admins can merge confirmed duplicate finalists within a category. Original votes and candidate records remain intact, with an audit record of the merge.
- Aggregate new crawler requests by New York day and source. Keep existing traffic rows unchanged. Exclude private draft URLs from analytics.
- Serve versioned static assets with a 30-day cache and add root Apple touch icons. Preserve branded 404s for ordinary visitors and return minimal 404s for known probe paths.
- Share the common stylesheet includes across templates.

## Release checks
Run `python -m pytest -q` and the focused release tests before merging. The pre-change suite had 64 failures, 305 passes and 10 skips in the local environment. Several failures involve outdated copy, data counts or redirects. Investigate each failure before release. Do not replace assertions with unconditional passes.

## Remaining work
- Verify the actual deployed editorial flow with an authenticated administrator and a separate visitor after release.
- Review all failing tests and reconcile expectations with approved current behavior.
- Review legacy entrypoint dependencies before deleting code. The legacy application still has separate routes and data workflows.
- Verify production backup and rollback readiness before structural migrations. This change adds tables and does not migrate existing votes.
