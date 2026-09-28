# Research: làm Plane MCP nhẹ và nhanh hơn

**Ngày kiểm tra:** 28/09/2026

**Baseline:** Plane self-hosted `v1.3.1`; fork `linnoedge/plane-mcp-server` tại `7aa63f91b0f8c88c7c6784444225eb178e1491a3`.

**Trạng thái:** đề xuất kiến trúc, chưa refactor runtime hoặc thay đổi deployment.

## 1. Kết luận và hướng nên chọn

**Giữ fork hiện tại, cải tiến có chọn lọc từ official mới; đồng thời thử nâng Plane lên `v1.4.2` trong staging. Chưa nên thay bằng một MCP bên thứ ba hoặc rewrite sang TypeScript.**

Lý do:

1. Fork có giá trị thực: filter SQLite, incremental sync, isolation theo credential, xử lý API self-host khác Cloud, activity filtering và weekly-report completeness. Các repo thay thế chưa chứng minh thay thế được những phần này.
2. Có khoản giảm rất rõ ở discovery: catalogue hiện tại **163.766 bytes**; bỏ `outputSchema` khỏi listing còn **59.161 bytes**, giảm **63,9%**, không cần gộp hoặc đổi tên 56 tools.
3. Độ trễ thao tác không chỉ đến từ framework. Có full scans, validation API key phát sinh request, không tái sử dụng connection giữa các tool calls, và rate limit mặc định **60 request/phút/API key**.
4. **Plane `v1.4.2` hỗ trợ MCP tốt hơn một phần:** có public REST lite endpoints, kế thừa từ `v1.4.0`. Nhưng không bổ sung PQL cho CE; list work items trả HTTP 400 nếu gửi `pql`/`filters`.
5. Official MCP **`v0.3.3`** đã tối ưu catalogue, nhưng vẫn dùng SDK synchronous và có các thao tác dựa vào API không hiện diện trong CE. Nâng MCP nguyên khối không tự giải quyết compatibility hoặc request volume.

> Đánh giá public backend trong báo cáo này áp dụng cho source Community Edition của `makeplane/plane`. Nếu deployment thực tế là Commercial hoặc có patch riêng, cần xác nhận image/version/edition trước khi áp dụng capability matrix.

## 2. Phạm vi và độ chắc chắn

Đã thực hiện:

- Đọc code fork, installed SDK/FastMCP, tests và source Plane đúng tag `v1.3.1`.
- Đối chiếu **public `/api/v1/`** của Plane `v1.4.2` từ raw source pinned commit; không suy ra hỗ trợ từ internal `/api/` hoặc Cloud docs.
- Kiểm tra official MCP mới và ba alternative repositories.
- Đo offline FastMCP `tools/list`; thử transforms trong bộ nhớ, không sửa implementation.
- Chạy **113 tests chọn lọc: tất cả pass**, với outbound socket bị chặn.

**Chưa làm:** benchmark deployment, đo RTT/DB/429 thực tế, live CRUD, migration hoặc integration-test với Plane `v1.4.2`. Không đọc `.env`/credentials và không gọi Plane production. Số bytes không phải số tokens; benchmark discovery không chứng minh mức cải thiện end-to-end.

## 3. Các version mới có đáng nâng không?

| Thành phần | Baseline | Mới nhất đã xác minh | Khuyến nghị |
|---|---|---|---|
| Plane CE | `v1.3.1` | **`v1.4.2`**, 23/08/2026 | Ưu tiên staging upgrade: lite APIs và các security fixes của 1.4.x. Không kỳ vọng có PQL. |
| Official Plane MCP | Fork khai báo `0.2.10` + custom commits | **`v0.3.3`**, 22/09/2026 | Backport ý tưởng tối ưu; không thay fork trực tiếp. |
| Plane Python SDK | `0.2.19` | **`0.3.1`**, 22/09/2026 | Không phải performance fix: vẫn `requests.Session` trên từng resource. Chỉ nâng sau contract tests. |
| FastMCP | `3.2.0` | **`4.0.10`**, 25/09/2026 | Đánh giá riêng, không trộn vào refactor đầu tiên. Bản 4 dùng MCP SDK v2; fork đang pin `mcp==1.26.0`. |

Nguồn release/package: [Plane 1.4.2][plane-release], [Plane 1.4.0][plane-140], [MCP 0.3.3][mcp-release], [SDK PyPI][sdk-pypi], [FastMCP PyPI][fastmcp-pypi].

### 3.1 Plane 1.4.x: cải thiện cụ thể

Release `v1.4.0` giới thiệu lightweight REST lists cho projects, members, cycles và modules. Source `v1.4.2` xác nhận các route:

```text
GET /api/v1/workspaces/{slug}/projects-lite/
GET /api/v1/workspaces/{slug}/members-lite/
GET /api/v1/workspaces/{slug}/projects/{project_id}/project-members-lite/
GET /api/v1/workspaces/{slug}/projects/{project_id}/cycles-lite/
GET /api/v1/workspaces/{slug}/projects/{project_id}/modules-lite/
```

Đây là cải thiện liên quan trực tiếp đến fork: giảm response backend và tránh probe 404 rồi fallback ở những tool đang thử lite trước. Không phải mọi tool hiện có đều fallback: `list_cycles` và `list_modules` hiện trả envelope rỗng khi gặp 404, nên nâng server cũng có thể giúp những tool này trả dữ liệu thật — vẫn phải test.

**Giới hạn vẫn còn:**

| Capability trên public API | Plane `v1.3.1` | Plane `v1.4.2` |
|---|---|---|
| Project-scoped work-item list, `fields`, `expand`, ordering, pagination | Có | Có |
| Các lite routes phía trên | Chưa có trong source tag | Có |
| `pql` / `filters` trên project work-item list | GET không đọc/applies các tham số này | **Explicit HTTP 400: edition không hỗ trợ** |
| State/priority/assignee/date filtering trên ordinary work-item list | Không được áp dụng trong GET đã kiểm tra | Chưa có đường xử lý các filter này trong GET |
| Date filtering trên activity list | Không được áp dụng; lọc local | Vẫn phải lọc local |
| Generic workspace-wide work-item list/count và type catalogue | Không có route tương ứng trong public URL tree đã kiểm tra | Không có route tương ứng trong public URL tree đã kiểm tra |
| Ordinary API-key throttle | Mặc định `60/minute`, configurable | Mặc định `60/minute`, configurable |

Điểm khác biệt dễ bỏ sót: `v1.3.1` có nhánh service-token `300/minute`; source `v1.4.2` kiểm tra chỉ còn `ApiKeyRateThrottle` dùng `settings.API_KEY_RATE_LIMIT`. Nếu deployment dùng service token, phải test throughput sau nâng, không mang giả định 300/min sang bản mới.

Nguồn: [project routes][plane-project-routes], [member routes][plane-member-routes], [cycle routes][plane-cycle-routes], [module routes][plane-module-routes], [work-item GET][plane-workitem-get], [v1.3.1 throttle][plane-old-throttle], [v1.4.2 throttle][plane-new-throttle].

### 3.2 Rủi ro nâng Plane cần test

- **Lite không có mọi field.** [`ProjectLiteSerializer`][plane-project-lite-schema] chỉ có identity/display/description/archive fields; không có `is_member`, `project_lead`, `members`. `filter_projects` hiện dùng lite trước nhưng có filter dựa vào những field này. Endpoint mới chạy được chưa chắc filter đúng. Với filter cần field thiếu, phải chọn full endpoint/hydrate có giới hạn, không coi field thiếu là `False` hoặc rỗng.
- 1.4.x thêm allowlist `order_by`; trường không hợp lệ có thể bị thay bằng default. `updated_at` vẫn có trong allowlist, nhưng cần test ordering và incremental watermark.
- Security fixes có thể đổi permission behavior/API keys của tài khoản deactivated.
- Backup DB, object storage và config; rehearsal trên bản sao dữ liệu. Không giả định rollback migration bằng cách đổi image ngược lại là an toàn.
- Theo hướng dẫn **Community Edition** trong [upgrade guide][plane-upgrade]; không chạy hướng dẫn Prime/Commercial như thể đây chỉ là bump version CE.

### 3.3 Official MCP mới: nên học gì?

Tại commit `beee888f24fc65229a41bc4e0ede20cf4bc59444`, official MCP:

- Advertise **30 tools**, mỗi resource nhận `action`; README nội bộ liệt kê 207 actions.
- Có `StripOutputSchemas` để giảm catalogue.
- Có aliases cho tên tool cũ, không advertise trong listing.
- Có toolkit chung cho descriptions, validation, pagination và sparse fieldsets.
- Vẫn tạo `PlaneClient` mỗi lần lấy context; SDK `0.3.1` vẫn tạo `requests.Session` theo resource.
- `workitem(action="count")` vẫn gọi workspace count; project list vẫn dựa vào lite API. Không có filter-cache/weekly-report replacement tương đương fork.

**Backport nên chọn:** listing transform, sparse serialization, toolkit conformance tests, kiểm soát payload logging. Không cherry-pick mù toàn bộ commit consolidation vì nó đổi rộng tool contract.

Không nhất thiết gộp read/create/update/delete thành một tool: MCP annotations và approval thường gắn ở cấp tool, không cấp `action`; gộp có thể làm policy read-only/destructive kém rõ. Giữ write/delete tools tách biệt ở profile cần kiểm soát quyền.

## 4. Kết quả đo offline

### 4.1 Discovery payload

Đo qua `fastmcp.Client(server).list_tools()`, serialize JSON compact với alias wire-format và loại `None`. Không tính JSON-RPC envelope, instructions, network framing hoặc tokenization của client.

| Cấu hình | Số tool advertise | Bytes `{"tools": [...]}` | Ghi chú |
|---|---:|---:|---|
| Fork hiện tại | 56 | **163.766** | Baseline |
| Fork + strip output schemas, thử trong RAM | 56 | **59.161** | Giảm 63,9%; giữ tên, description, input schema |
| Fork + strip + regex tool-search | 2 | **1.061** | Catalogue ban đầu; định nghĩa tool chuyển sang search response |
| Official `v0.3.3` | 30 | **66.518** | Tool scope khác fork; không phải so sánh feature-equivalent |

Thử search chính xác `filter_work_items` trả thêm **6.512 bytes** text definition. Tool-search không làm schema biến mất; nó tải khi cần và thêm discovery round-trip.

Probe gọi `list_work_items(project_id=..., per_page=1, fields="id,name,sequence_id")` qua MCP với fake upstream:

- 56 tên, descriptions và input schemas không đổi sau strip transform.
- `structured_content` giống nhau giữa baseline, strip và search/call proxy.
- Không có Plane network calls.

**Trade-off:** `outputSchema` là optional theo [MCP spec][mcp-tools], nhưng bỏ nó làm client mất output-validation contract. Có thể giữ compact output schemas cho tool cần validation hoặc cung cấp full/compact profile. Không xóa thông tin sử dụng trong docstring để tiết kiệm bytes.

### 4.2 Startup và listing

Máy macOS arm64, Python `3.10.20`; 5 subprocess mới mỗi cấu hình, lấy median, filesystem/package cache có thể đã nóng. Client chạy **in-process**, không phải đo stdio launch hay remote HTTP production. Environment của upstream cài độc lập nên transitive dependencies không hoàn toàn giống nhau.

| Metric | Fork | Official `0.3.3` |
|---|---:|---:|
| Import | ~732 ms | ~868 ms |
| Tạo server | ~137 ms | ~243 ms |
| Từ bắt đầu probe đến `tools/list` đầu tiên | ~917 ms | ~1.120 ms |
| Riêng `tools/list` đầu tiên | ~16,9 ms | ~3,25 ms |
| Peak RSS của probe | ~110 MiB | ~121 MiB |

**Diễn giải:** official mới nhẹ hơn ở catalogue nhưng không cho thấy process nhẹ hơn trong phép đo này. Không có cơ sở kết luận đổi Python → TypeScript sẽ chữa độ trễ. Nếu client đã có lazy discovery, lợi ích model-context của strip/search còn phụ thuộc client.

### 4.3 SDK client construction

Instrument `requests.Session` trong `PlaneClient` constructor, không gọi network:

- SDK `0.2.19` tạo **61 Session objects mỗi PlaneClient**.
- Median constructor 20 lần: **~0,76 ms**.
- Default timeout: **30 giây**; `config.retry is None`.

**61 objects không phải 61 sockets hay HTTP requests.** Chi phí constructor đo được nhỏ; vấn đề đáng điều tra là pool không được giữ giữa các tool calls. Trong một tool, cùng resource vẫn có thể reuse connection qua nhiều page. Không được quy toàn bộ chậm cho constructor.

## 5. Các nguyên nhân nặng/chậm trong fork

| Phát hiện đã xác minh | Hệ quả | Hướng xử lý |
|---|---|---|
| Output schemas chiếm phần lớn catalogue | Discovery/context nặng | Strip có chọn lọc hoặc compact DTO schemas |
| `get_plane_client_context()` tạo client mới mỗi lần | Không giữ pool qua các tool calls | Transport lifecycle có quản lý, credential-scoped |
| Header auth gọi `/api/v1/users/me/` mỗi lần `verify_token`; tạo `AsyncClient` mới | Nếu dùng header HTTP, thêm RTT/request budget cả khi discovery | Reuse validation client; short TTL auth cache có isolation và revocation policy |
| HTTP mode tạo cả OAuth HTTP, API-key HTTP, OAuth SSE, register tools ba lần | Startup/memory và config phức tạp dù chỉ cần một mode | Chỉ bật transport/auth được cấu hình |
| `list_work_items` mặc định `per_page=None`, `fields=None` | Backend mặc định có thể trả **1.000 records/page**, không phải 100 như mô tả | Default nhỏ, sparse output; đổi contract phải có migration/test |
| `count_work_items` lấy mọi page, expand assignees/labels/state | N request, full materialization, không có budget | Count thường lấy `total_count` bằng 1 request; grouped count qua cache hoặc bounded scan |
| Cached filter luôn sync trước khi query; chưa có freshness TTL shortcut | Warm query vẫn thường có request | Explicit freshness policy, metadata và invalidation |
| Weekly collector forced full scan, metadata scans, activity history mỗi candidate | Workload dài/N+1, dễ chạm rate limit | Profile/report job riêng; optimize mà giữ completeness |
| SDK default không bật retry; report tự retry 429 | Policy không nhất quán giữa tools | Shared bounded retry/deadline policy |

Local evidence:

- `plane_mcp/client.py:28-81`.
- `plane_mcp/auth/plane_header_auth_provider.py:19-38,43-65`; installed MCP `bearer_auth.py:30-41` xác nhận verifier được gọi trong authentication path.
- `plane_mcp/__main__.py:146-171`.
- `plane_mcp/tools/work_items.py:300-308,348-369,243-262,575-610,488-521`.
- `plane_mcp/work_item_cache.py:80-120`.
- `plane_mcp/tools/weekly_report.py:270-296,406-473,590-629`.
- [SDK BaseResource 0.2.19][sdk-old-resource], [SDK BaseResource 0.3.1][sdk-new-resource].

### Không nên chẩn đoán sai

- **Sync tools không đồng nghĩa block event loop:** installed FastMCP `3.2.0`, `tools/function_tool.py:244-283`, dispatch synchronous handlers vào thread pool.
- Utility `issue_filters.py` tồn tại không chứng minh public work-item GET gọi nó. Internal app API và public token API là hai contract khác nhau.
- `fields` giúp response nhỏ, không có nghĩa Django query chỉ đọc đúng những DB columns đó.
- `max_pages` giới hạn mỗi lời gọi, không bảo đảm tổng workload tránh throttle.
- `expires_at` trong AccessToken không tự cache `verify_token`.
- Backend paginator default/max là 1.000 tại source hai tag; SDK `PaginatedQueryParams` chỉ cho explicit `per_page<=100`. Giữ default MCP nhỏ; không tăng page size đại trà để chữa chậm.

### Correctness cần xử lý cùng refactor

1. **Project pagination có thể bỏ sót phần còn lại của page.** `_filter_projects_from_pages` dừng giữa page khi đủ `limit` nhưng chỉ giữ upstream next-page cursor. Probe một page 3 projects, `limit=1` trả 1 record, `has_more=false`; không có continuation cho 2 record còn lại. Cần cursor có intra-page offset hoặc buffer; không chỉ đổi mô tả.
2. **404 không có nghĩa collection rỗng.** Cycles/modules/types có đường trả rỗng trên 404. Nên phân biệt unsupported capability, resource không tồn tại và empty collection; không swallow 403 thành unsupported.
3. **Lite field coverage:** filter theo membership/lead không được chạy trên projection thiếu field; đặc biệt quan trọng khi nâng 1.4.x.
4. **Grouped counts/fresh cache:** không quảng cáo exact/complete khi initial sync partial hoặc full reconciliation chưa hoàn thành.

## 6. So sánh repo thay thế

Không repo bên thứ ba dưới đây có bằng chứng CI đủ để xác nhận toàn bộ workflows của fork trên Plane `v1.3.1`/`v1.4.2`. Không có benchmark end-to-end để xếp hạng tốc độ.

| Repo / revision kiểm tra | Điểm tốt | Hạn chế quan trọng | Quyết định |
|---|---|---|---|
| [makeplane/plane-mcp-server][official], `beee888`, 22/09/2026 | Maintained; 30 resource tools; schema trimming; shared toolkit/tests; MIT | Cloud/new API assumptions; vẫn synchronous SDK/per-call client; không thay thế local cache/report của fork | **Nguồn backport chính** |
| [avtechno-era/plane-mcp-server][avtechno], `ac267a2`, 16/09/2026 UTC | TS; stdio/HTTP; explicit cursor, Markdown/JSON, truncation | 67 registration calls nhưng README nói 56; chưa thấy test script/suite; không thấy LICENSE/GitHub license; advanced search gọi route không có trong CE public URL tree đã kiểm tra | Tham khảo ý tưởng, **không copy code khi chưa rõ license** |
| [nicolasegpla/plane-selfhost-mcp][nicolas], `864caed`, 23/07/2026 | Nhỏ, khoảng 13 tools; persistent `httpx.AsyncClient`; public X-API-Key; pytest/respx | Nhiều list làm mất pagination metadata; coverage hẹp; chưa có cache/report tương đương | Reference tốt cho thin client; metadata khai báo MIT, cần rà license text trước tái sử dụng |
| [philipvanlewis/plane-mcp-server][philip], `4e031f9`, 31/03/2026 | 56 tools; pages/assets; MIT | Config yêu cầu email/password + API key; session/CSRF/internal APIs; raw pretty JSON; chưa thấy tests | Không chọn làm nền cho mục tiêu nhẹ, ổn định |

Điểm kiểm chứng thêm với Avtechno:

- `plane_advanced_search_work_items` gọi `/api/v1/workspaces/{slug}/projects/{id}/work-items/advanced-search/`; không được coi là v1.3.1-compatible chỉ vì URL bắt đầu `/api/v1`.
- Search description nói tìm description, nhưng CE source search chỉ xử lý name, sequence integer và project identifier.
- Truncation text kiểu cắt ký tự có thể làm JSON text không parse được; nếu output quá lớn thì nên page/truncate theo records, giữ continuation và structured metadata hợp lệ.

## 7. Kiến trúc đề xuất

```text
MCP transport được chọn: stdio hoặc Streamable HTTP
  └─ Tool profiles + public docstrings + compact contracts
      └─ Operations: lookup / list / query / count / mutate / report
          ├─ Plane capability adapter theo edition/version đã kiểm thử
          ├─ Shared HTTP transport + deadlines + per-key rate budget
          └─ SQLite projection + metadata cache + freshness/invalidation
```

### 7.1 Tool surface

- Giữ các tool thông dụng riêng, typed và dễ dùng; tránh một `execute(action, arbitrary_json)` cho mọi thứ.
- Các profile đề xuất: **core**, **reporting**, **admin**, **legacy/full**. Read/write/delete policy rõ ràng; profile phải enforce quyền, không chỉ giấu discovery.
- Bắt đầu bằng giảm redundant output schemas, không đổi tên để giữ saved prompts/integrations.
- FastMCP `3.2.0` hiện có `RegexSearchTransform`/`BM25SearchTransform`: có thể thử on-demand discovery **không cần nâng major**. Nếu client đã discovery động, tránh thêm search layer lần hai.
- CodeMode là option orchestration khi workload thực sự cần; không chọn mặc định chỉ để có 2 tools. Nó thêm sandbox/dependency/permission complexity và không giảm số HTTP calls tự động.

### 7.2 HTTP client và capability adapter

- Trước mắt giữ sync tools/thread pool. Thay hot paths bằng thin adapter có persistent `httpx.Client` hoặc managed SDK transport; chỉ chuyển async nơi bounded fan-out có lợi được đo.
- Key lifecycle theo normalized base URL, workspace, auth mode và credential fingerprint. Có eviction, close khi shutdown, xử lý token rotation; không dùng global mutable client dùng chung token.
- Không assume `requests.Session` dùng concurrent an toàn. Nếu giữ SDK, chọn thread-local/leased sessions hoặc serialize access thích hợp.
- Capability matrix explicit cho `ce-1.3`/`ce-1.4`; probe read-only tối thiểu khi cần và cache kết quả. 401/403 là auth/permission, không tự đồng nhất với unsupported. Không thăm dò toàn bộ endpoints lúc startup.
- Preserve `Retry-After` và `X-RateLimit-*`; retry GET/transient errors có bounded deadline/jitter. Không tự retry create/comment khi chưa có idempotency/reconciliation.
- Header HTTP auth cache chỉ positive TTL ngắn, bounded, isolated; invalidate trên 401/403 và document khoảng trễ revocation. Backend data operations vẫn xác thực quyền; tuyệt đối không cache kết quả giữa users.

### 7.3 Response, pagination và cache

- List mặc định gọn: IDs, identifier/name, priority, state reference, assignee IDs, dates. Description/full relations chỉ qua detail/explicit expansion.
- Output budget tính theo records/bytes; không cắt giữa JSON hoặc âm thầm drop records.
- Envelope có `results`, `next_cursor`, `has_more` và khi cần `complete`, `truncated`, `source`, `as_of`, `pages_scanned`. Tách continuation của scan/sync khỏi continuation của matching results.
- Không tự dựng Plane cursor; cursor upstream là offset-based và chứa page size. Dataset thay đổi giữa pages có thể gây duplicates/missing; preserve detection/reconciliation và không hứa snapshot consistency từ API này.
- `count(project, không group)` có thể dùng `per_page=1, fields=id` và `total_count`; vẫn là DB count phía Plane, nhưng không cần truyền toàn bộ records.
- Grouped count/query dùng SQLite sau sync với completeness rõ ràng. Có thể thêm `max_age_seconds`/freshness policy; TTL là trade-off freshness, không được biến thành stale cache ngầm.
- Giữ credential isolation, WAL/leases, schema migration, UTC date semantics, watermark inclusive và full reconciliation cho deletions. Invalidate/upsert sau successful mutations.
- Weekly report cần mode/job riêng, có progress/continuation nếu thiết kế lại. Đừng bỏ forced reconciliation hoặc activity history cần cho reconstruction chỉ để benchmark nhanh hơn.

### 7.4 Làm installation nhẹ hơn

- Tách OAuth/Redis/AWS integrations thành optional extras và lazy imports; stdio API-key không cần chạy remote-auth infrastructure.
- HTTP server chỉ tạo các auth/transport đã bật; SSE để legacy opt-in, không bật tất cả mặc định.
- Payload logging opt-in/redacted; mặc định log timing, bytes, call count, cache status, endpoint/status code, không log descriptions hoặc credentials.
- FastMCP 4 có `fastmcp-slim`, đáng evaluate cho footprint nhưng **chưa đo**. Major upgrade cần xử lý SDK v2, auth lifecycle và discovery tests; không cần để thực hiện các tối ưu đầu tiên.

## 8. Thứ tự triển khai và tiêu chí đạt

### Bước 0 — baseline đúng workload

Xác nhận transport đang dùng và workload chậm nhất: interactive query, CRUD, cold startup hay weekly report. Đo riêng discovery bytes, latency p50/p95, API calls, upstream bytes, 404/429/retry waits, cache warm/cold và peak RSS. Không log dữ liệu nhạy cảm.

### Bước 1 — giảm chi phí nhưng ít thay contract

1. Listing-only schema compaction, feature flag/full-profile rollback.
2. Fix lost-in-page continuation và unsupported-versus-empty semantics với discovery tests.
3. Cache capability 404 an toàn, sử dụng field-aware lite/full strategy.
4. Quản lý client lifecycle và giảm header-auth validation RTT có kiểm soát.
5. Chỉ khởi tạo HTTP/auth modes cần dùng; payload logs opt-in.

### Bước 2 — giảm số Plane requests

1. Safe list defaults và explicit sparse responses.
2. O(1) API-call path cho ungrouped counts; grouped counts bằng projection/scan có budget.
3. Warm query freshness policy; stable metadata TTL + invalidation.
4. Reporting flow có budget/deadline riêng, bảo toàn completeness.

### Bước 3 — nâng Plane và dependency riêng biệt

- Chạy cùng contract suite trên staging `v1.3.1` và `v1.4.2`.
- Pin image/package versions; không dùng `latest`.
- Nâng Plane sau backup/rehearsal; đo lite response và xác minh filter correctness.
- Sau đó mới đánh giá SDK/FastMCP major upgrade, hoặc rebase sâu hơn lên official toolkit.

**Acceptance gates:**

| Gate | Mục tiêu / cách chứng minh |
|---|---|
| Discovery | Full-name compact profile khoảng ≤65 KB theo cùng serializer; mô tả/input semantics không bị rút mất |
| Client lifecycle | Repeated calls cùng credential reuse transport; khác credential không chia sẻ auth/data; shutdown close đúng |
| Query | Warm request counts giảm theo freshness policy; báo rõ stale/partial |
| Counts | Ungrouped count đúng với 1 upstream data request; grouped partial không tự nhận exact |
| Pagination | Không mất records khi `limit < per_page`; continuation đúng; detect repeated cursor/no progress |
| Errors | Phân biệt unsupported/empty/permission; tôn trọng 429 budget; không retry mutation mù |
| Upgrade | Lite field coverage, PQL rejection, order_by, permissions, archive behavior và types đều có fixtures/contracts |
| Agent discoverability | Public docstring và FastMCP `tools/list` tests cho mỗi đổi parameter/default/output/limitation |

Theo `AGENTS.md`, mọi thay đổi tool phải có regression tests cho **description + input schema + realistic MCP call**, không chỉ direct Python tests; cập nhật README khi thay đổi broadly useful/compatibility. Discovery-search profile phải kiểm tra synthetic tools lẫn definitions trả qua search.

## 9. Phương pháp kiểm chứng và nguồn

### Local offline tests

Chạy sáu module sau, vô hiệu outbound sockets và dùng placeholder env:

```text
tests/test_projects.py
tests/test_work_items.py
tests/test_work_item_cache.py
tests/test_work_item_activities.py
tests/test_weekly_report.py
tests/test_tool_registration.py

113 passed in 2.50s
```

Các discovery/client-constructor/mock-call probes chạy trong thư mục tạm, không sửa source/runtime. Phép đo catalogue có thể tái lập bằng cách tạo `get_stdio_mcp()`, gọi `Client.list_tools()`, serialize `tool.model_dump(mode="json", by_alias=True, exclude_none=True)` rồi đo UTF-8 bytes. Network không cần thiết.

### Source anchors quan trọng

- Fork baseline: [`7aa63f9`][fork].
- Plane `v1.3.1`: `d0a4adc55bb1fa5b8c221c0c680b992d2677e9c5`.
- Plane `v1.4.2`: `5f7d92784c403f76284f0f16718f320221dc7fec`.
- Official MCP: [`beee888`][official]; consolidation commit [`00d9d1f`][consolidation].
- SDK `0.2.19`: `125d8f8a86c1164645e22ec952b1ec4d2e8f438a`; `0.3.1`: `721061d6f0d0047e431dd5fed66920d31296ba2b`.
- [Official StripOutputSchemas][strip-schema], [tool search][tool-search], [FastMCP 4 migration][fastmcp-upgrade].

**Quyết định cuối:** nâng Plane có lợi thật ở lite APIs và security; tối ưu fork có lợi đo được ở discovery và cơ hội giảm requests. Làm hai việc này theo từng bước, thay vì đổi repo/language rồi phải xây lại toàn bộ lớp tương thích self-host.

[fork]: https://github.com/linnoedge/plane-mcp-server/tree/7aa63f91b0f8c88c7c6784444225eb178e1491a3
[plane-release]: https://github.com/makeplane/plane/releases/tag/v1.4.2
[plane-140]: https://github.com/makeplane/plane/releases/tag/v1.4.0
[mcp-release]: https://github.com/makeplane/plane-mcp-server/releases/tag/v0.3.3
[sdk-pypi]: https://pypi.org/project/plane-sdk/0.3.1/
[fastmcp-pypi]: https://pypi.org/project/fastmcp/4.0.10/
[official]: https://github.com/makeplane/plane-mcp-server/tree/beee888f24fc65229a41bc4e0ede20cf4bc59444
[consolidation]: https://github.com/makeplane/plane-mcp-server/commit/00d9d1f15037d21569d9d39211b2c72ca5cdcebf
[strip-schema]: https://github.com/makeplane/plane-mcp-server/blob/beee888f24fc65229a41bc4e0ede20cf4bc59444/plane_mcp/toolkit/transforms.py#L7-L23
[plane-project-routes]: https://github.com/makeplane/plane/blob/5f7d92784c403f76284f0f16718f320221dc7fec/apps/api/plane/api/urls/project.py#L20-L25
[plane-member-routes]: https://github.com/makeplane/plane/blob/5f7d92784c403f76284f0f16718f320221dc7fec/apps/api/plane/api/urls/member.py#L33-L50
[plane-cycle-routes]: https://github.com/makeplane/plane/blob/5f7d92784c403f76284f0f16718f320221dc7fec/apps/api/plane/api/urls/cycle.py#L24-L27
[plane-module-routes]: https://github.com/makeplane/plane/blob/5f7d92784c403f76284f0f16718f320221dc7fec/apps/api/plane/api/urls/module.py#L23-L26
[plane-workitem-get]: https://github.com/makeplane/plane/blob/5f7d92784c403f76284f0f16718f320221dc7fec/apps/api/plane/api/views/issue.py#L310-L329
[plane-project-lite-schema]: https://github.com/makeplane/plane/blob/5f7d92784c403f76284f0f16718f320221dc7fec/apps/api/plane/api/serializers/project.py#L300-L323
[plane-old-throttle]: https://github.com/makeplane/plane/blob/d0a4adc55bb1fa5b8c221c0c680b992d2677e9c5/apps/api/plane/api/rate_limit.py#L12-L55
[plane-new-throttle]: https://github.com/makeplane/plane/blob/5f7d92784c403f76284f0f16718f320221dc7fec/apps/api/plane/api/rate_limit.py#L12-L14
[plane-upgrade]: https://developers.plane.so/self-hosting/manage/upgrade-plane
[sdk-old-resource]: https://github.com/makeplane/plane-python-sdk/blob/125d8f8a86c1164645e22ec952b1ec4d2e8f438a/plane/api/base_resource.py#L12-L35
[sdk-new-resource]: https://github.com/makeplane/plane-python-sdk/blob/721061d6f0d0047e431dd5fed66920d31296ba2b/plane/api/base_resource.py#L12-L35
[mcp-tools]: https://modelcontextprotocol.io/specification/2025-11-25/server/tools
[tool-search]: https://gofastmcp.com/servers/transforms/tool-search
[fastmcp-upgrade]: https://gofastmcp.com/getting-started/upgrading/from-fastmcp-3
[avtechno]: https://github.com/avtechno-era/plane-mcp-server/tree/ac267a2c39c81c533a10050b5718febba3fa8822
[nicolas]: https://github.com/nicolasegpla/plane-selfhost-mcp/tree/864caedef80229168dead34341d9850845acfc06
[philip]: https://github.com/philipvanlewis/plane-mcp-server/tree/4e031f91c38af02291f13776208f886c7d66ae3f
