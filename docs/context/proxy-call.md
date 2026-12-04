---
title: Proxy call (faithful relay)
status: shipped
sources:
  - src/mcp_router/http_server.py
  - src/mcp_router/http_mcp_tools.py
  - src/mcp_router/services/server_manager.py
  - src/mcp_router/services/responses.py
  - src/mcp_router/services/output_guard.py
  - src/mcp_router/services/strict_policy.py
  - src/mcp_router/services/invoke_policy.py
  - src/mcp_router/services/health_probe.py
  - src/mcp_router/services/failure_backoff.py
  - src/mcp_router/services/feedback.py
  - src/mcp_router/services/feedback_contract.py
  - src/mcp_router/transports/base.py
  - src/mcp_router/transports/stdio.py
  - src/mcp_router/transports/http.py
  - src/mcp_router/transports/sse.py
  - src/mcp_router/transports/websocket.py
related:
  - registry.md
  - search.md
---

# Proxy call

`call_server_tool` in `http_mcp_tools.py` is a thin adapter: **invoke policy**
→ strict allow-list (only on `/mcp/v2`) → registry presence → **failure
backoff** / health quarantine → `ServerManager.call_tool` → normalize result →
optional **output guard** or emit a typed remediation error. It does **not**
re-model downstream APIs.

## Faithful relay

`ServerManager` owns transport lifecycle for each registered server. Transport
choice follows registry config (`stdio` / `http` / `sse` / `websocket`). The
manager passes tool name + arguments through unchanged; only env injection
(for stdio) and connection setup are router-owned.

`services/responses.py` normalizes MCP tool results into a stable JSON shape
and classifies failures (`failure_kind`, `reconnect_hint`, `next_action`)
without leaking secrets or raw headers.

## Output guard (context budget Layer C)

Large successful (and tool-level error) results are capped so one huge
downstream reply cannot inflate the agent context:

1. Measure extracted `result.text` (or serialized `result`) against
   `OUTPUT_GUARD_MAX_BYTES` (default **50 KiB**) and
   `OUTPUT_GUARD_MAX_LINES` (default **2000**). Per-call
   `call_server_tool(max_bytes=…, max_lines=…)` overrides the caps (clamped to
   `OUTPUT_GUARD_MAX_BYTES_CEILING` / `OUTPUT_GUARD_MAX_LINES_CEILING`; clamping
   is reported in `output_guard.clamped` + `budget_warnings`).
2. If over limit: write the **pretty-printed full** call JSON under
   `data/call_artifacts/{call_id}.json` (or `OUTPUT_GUARD_DIR`) and replace
   `result` with a machine-readable truncation marker:
   - downstream text was JSON → the inline payload is itself **valid JSON**:
     `{"mcp_router_output_guard": {...}, "partial_payload": "<head>"}`;
   - plain text → head preview + explicit notice;
   - both: `result.truncated` / `result.partial` / `result.truncation` and
     envelope `output_guard` (`truncated`, `artifact_id`, `full_output_path`,
     `original_bytes`, `original_text_bytes`, `returned_bytes`, `read_with`).
   `full_output=true` spills and inlines only the marker.
3. Full result access: `read_call_artifact(artifact_id, offset, max_lines,
   max_bytes, grep)` — byte/line safe paging with `has_more` / `next_offset`, plus
   `list_call_artifacts()`. The spill path is on the router host, so the tool is
   the supported route; `docker-compose.yml` also mounts `./data:/app/data`.
4. Typed remediation envelopes (`failure_kind`, …) are **not** truncated —
   they stay short and actionable.
5. Rollback: `OUTPUT_GUARD_ENABLED=false`.

See ADR 0001 and `services/output_guard.py`.

## Invoke-time policy (discovery ≠ permission)

Optional `INVOKE_POLICY` / registry `invokePolicy` is checked on every
`call_server_tool` (order: deny globs → `denyDestructive` → allow → default).
`search_tools` does **not** filter by this policy. `get_tool_schema` returns a
`permission` verdict for inspection. Denials → `failure_kind=policy_denied`.
Unset config keeps `/mcp` open (ADR 0002). Tools without `destructiveHint` are
not treated as destructive.

## Strict surface

`/mcp/v2` uses `strict_policy` to allow-list servers/tools (and optional
read-only). Denials return `failure_kind=strict_denied`. Invoke policy (when
active) still applies on both surfaces; both layers must allow the call.

## Health + failure backoff

`health_probe` periodically checks downstream reachability for
`get_router_status` / `/status`. HTTP/SSE/WebSocket probes use a one-shot
transport (call-path pool untouched). Stdio probes reuse the pooled transport
under a per-server lock and skip spawning when a call is already in flight so
a second subprocess never races the call path (A3). Persistent stdio
(`lifecycle` `lazy` / `keep-alive` / `lazy-keep-alive`, or legacy
`session_mode=persistent` / browser allowlist) keeps one process across calls;
a live process satisfies the probe without a second spawn or tearing the
session (WOR-874). Idle TTL only applies to `lazy` (and persistent defaults);
`keep-alive` / `lazy-keep-alive` set idle to 0 — see `registry.md`.

**Failure backoff** (WOR-1539) is the fast agent-visible layer: a failed
connect/call records a sanitized reason for ~60s. While active,
`call_server_tool` returns `failure_kind=failure_backoff` with
`failed Ns ago: <reason>` instead of silent retries. Quarantine remains the
probe-based day-path policy; both can apply, backoff carries the fresher
reason when present.

## Boundaries

`services` and `transports` must not import `http_server` or `cli`.
Transports are a leaf: no imports of services, index, or storage.
