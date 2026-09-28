# MCP performance and Plane 1.4 compatibility update

## Scope

Implement the first incremental update from `docs/research/2026-09-28-plane-mcp-refactor-research.md`. Keep the fork, 56 existing tool names, FastMCP 3.2 and SDK 0.2.19; the user upgrades the Plane deployment separately. No production API calls or automatic deployment.

## Work packages

1. **Discovery/runtime**: compact output-schema listing with full-schema opt-out; payload logging opt-in; explicit HTTP auth modes so API-key-only deployments do not instantiate OAuth/SSE; lazy auth imports.
2. **Connections/auth**: bounded thread-local SDK clients isolated by server/workspace/auth/credential, explicit cleanup; reuse async API-key validation transport; optional bounded positive validation cache, disabled by default.
3. **Work-item reads**: small default pages and sparse responses, one-request ungrouped count, bounded grouped count that fails explicitly rather than returning partial analytics as complete.
4. **Project correctness**: resumable within-page filter pagination; field-aware full/lite selection for Plane 1.4; accurate public tool contracts.
5. **Compatibility/docs**: preserve self-host 1.3 fallback behavior where reliable; document Plane CE 1.4 limitations, changed defaults, full-response escape hatch and rollout configuration.

Do not rewrite weekly-report collection, change cache completeness/freshness, enable PQL, or upgrade framework/SDK majors in this change.

## Verification gates

- Every changed tool has public docstring, exposed `tools/list` description/schema assertions and a realistic mocked MCP call.
- No loss at a result-limit boundary; no unsupported field interpreted as a legitimate negative match.
- No cross-thread or cross-credential SDK Session reuse; cleanup and eviction tested.
- API-key cache defaults to off; errors/timeouts are not cached as valid, redirects are not followed, keys are not logged.
- All selected unit/security tests pass offline; integration tests against deployed Plane are excluded.
- Re-measure catalogue payload and preserve existing tool name set.
- Review diff, run lint/format and document any live validation still required after server upgrade.

## Implementation results (2026-09-28)

Implemented all five work packages without dependency-major changes or tool renames. Added tests for discovery contracts, real in-process MCP calls with mocked upstream, project continuation, client isolation/cleanup, auth cookies/malformed credentials/cancellation and HTTP-mode selection. Authentication cache remains disabled by default; payload logging now requires opt-in.

Offline verification (outbound sockets blocked, integration test excluded): **240 passed**. Ruff lint/format checks pass. A pre-existing Starlette/httpx test-client deprecation warning remains; no runtime dependency upgrade is bundled here.

Using the same five-process discovery probe as the research baseline:

| Metric | Research baseline | Updated checkout |
|---|---:|---:|
| Tools advertised | 56 | 56 |
| Compact JSON tools/list bytes | 163,766 | 64,164 |
| Median first tools/list | 16.9 ms | 3.39 ms |
| Median startup-to-list | 916.75 ms | 756.26 ms |
| Median peak process RSS | 110.33 MiB | 92.75 MiB |

These are local in-process discovery measurements, not deployment latency guarantees. The final payload includes expanded tool documentation; the reduction relative to the original catalogue is approximately **61%**.

Rollout: install the updated checkout and restart the MCP process/client connection; for header-only HTTP, set `PLANE_MCP_HTTP_AUTH=api-key`. Keep authentication cache TTL at `0` unless its revocation trade-off is explicitly acceptable. After the separate Plane server upgrade, smoke-test project lite lists, archive/membership filters, paginated work-item reads and counts with a non-production project. No live Plane calls, migrations, release publication or deployment were performed.
