"""Output guard for call_server_tool (WOR-1538 / WOR-2028 / ADR 0001 Layer C).

Caps agent-facing call results (bytes + lines). Oversized payloads spill the
full JSON to ``data/call_artifacts/`` and return a **machine-readable marker**
instead of a half-cut payload:

* when the downstream text is JSON, the inline preview is itself valid JSON
  (``{"mcp_router_output_guard": {...}, "partial_payload": "..."}``), so
  ``JSON.parse`` never dies on a truncated object;
* when it is plain text, the preview is head + explicit truncation notice;
* in both cases ``result.truncated`` / ``result.truncation`` and the envelope
  ``output_guard`` carry the flag, and the spill file is readable from any
  agent host through the ``read_call_artifact`` MCP tool (offset/limit/grep).

Pattern: pi-mcp-adapter ``mcp-output-guard`` (50 KiB / 2000 lines).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

DEFAULT_MAX_BYTES = 50 * 1024  # 50 KiB — matches Pi bash / MCP output guard
DEFAULT_MAX_LINES = 2000

# Per-call overrides may raise the limit, but never past these ceilings.
DEFAULT_MAX_BYTES_CEILING = 1024 * 1024  # 1 MiB
DEFAULT_MAX_LINES_CEILING = 50_000

DEFAULT_ARTIFACT_MAX_LINES = 500
DEFAULT_ARTIFACT_MAX_BYTES = 50 * 1024
DEFAULT_ARTIFACT_LIST_LIMIT = 20

MARKER_KEY = "mcp_router_output_guard"

TruncatedBy = Literal["bytes", "lines", "none"]


@dataclass(frozen=True)
class TruncationResult:
    content: str
    truncated: bool
    truncated_by: TruncatedBy
    total_bytes: int
    total_lines: int
    output_bytes: int
    output_lines: int
    max_bytes: int
    max_lines: int


def utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def line_count(text: str) -> int:
    if not text:
        return 0
    return text.count("\n") + 1


def truncate_head(text: str, *, max_bytes: int, max_lines: int) -> TruncationResult:
    """Keep a UTF-8-safe head of ``text`` within both byte and line caps."""
    total_bytes = utf8_len(text)
    total_lines = line_count(text)
    safe_bytes = max(0, int(max_bytes))
    safe_lines = max(0, int(max_lines))

    by_lines = text
    truncated_by: TruncatedBy = "none"
    if safe_lines > 0 and total_lines > safe_lines:
        parts = text.split("\n", safe_lines)
        by_lines = "\n".join(parts[:safe_lines])
        truncated_by = "lines"
    elif safe_lines == 0 and total_lines > 0:
        by_lines = ""
        truncated_by = "lines"

    raw = by_lines.encode("utf-8")
    if safe_bytes == 0 and total_bytes > 0:
        return TruncationResult(
            content="",
            truncated=True,
            truncated_by="bytes",
            total_bytes=total_bytes,
            total_lines=total_lines,
            output_bytes=0,
            output_lines=0,
            max_bytes=safe_bytes,
            max_lines=safe_lines,
        )
    if len(raw) > safe_bytes:
        cut = raw[:safe_bytes]
        # Avoid splitting a multi-byte UTF-8 sequence.
        while cut and (cut[-1] & 0xC0) == 0x80:
            cut = cut[:-1]
        by_lines = cut.decode("utf-8", errors="ignore")
        truncated_by = "bytes"

    out_bytes = utf8_len(by_lines)
    out_lines = line_count(by_lines)
    truncated = truncated_by != "none" or out_bytes < total_bytes or out_lines < total_lines
    if not truncated:
        truncated_by = "none"
    return TruncationResult(
        content=by_lines,
        truncated=truncated,
        truncated_by=truncated_by if truncated else "none",
        total_bytes=total_bytes,
        total_lines=total_lines,
        output_bytes=out_bytes,
        output_lines=out_lines,
        max_bytes=safe_bytes,
        max_lines=safe_lines,
    )


def format_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KiB"
    return f"{num_bytes / (1024 * 1024):.1f} MiB"


@dataclass(frozen=True)
class Budget:
    max_bytes: int
    max_lines: int
    requested_max_bytes: int | None
    requested_max_lines: int | None
    clamped: bool
    warnings: tuple[str, ...]


def resolve_budget(
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_lines: int = DEFAULT_MAX_LINES,
    requested_max_bytes: int | None = None,
    requested_max_lines: int | None = None,
    max_bytes_ceiling: int = DEFAULT_MAX_BYTES_CEILING,
    max_lines_ceiling: int = DEFAULT_MAX_LINES_CEILING,
) -> Budget:
    """Honour per-call overrides, clamping to ceilings (never silently ignored)."""
    warnings: list[str] = []
    clamped = False

    effective_bytes = max_bytes
    if requested_max_bytes is not None:
        if requested_max_bytes < 1:
            raise ValueError("max_bytes must be >= 1")
        if requested_max_bytes > max_bytes_ceiling:
            clamped = True
            warnings.append(
                f"max_bytes {requested_max_bytes} clamped to ceiling {max_bytes_ceiling}"
            )
            effective_bytes = max_bytes_ceiling
        else:
            effective_bytes = requested_max_bytes

    effective_lines = max_lines
    if requested_max_lines is not None:
        if requested_max_lines < 1:
            raise ValueError("max_lines must be >= 1")
        if requested_max_lines > max_lines_ceiling:
            clamped = True
            warnings.append(
                f"max_lines {requested_max_lines} clamped to ceiling {max_lines_ceiling}"
            )
            effective_lines = max_lines_ceiling
        else:
            effective_lines = requested_max_lines

    return Budget(
        max_bytes=int(effective_bytes),
        max_lines=int(effective_lines),
        requested_max_bytes=requested_max_bytes,
        requested_max_lines=requested_max_lines,
        clamped=clamped,
        warnings=tuple(warnings),
    )


def _notice(
    truncation: TruncationResult,
    *,
    full_output_path: str | None,
    artifact_id: str | None,
    write_error: str | None,
) -> str:
    if truncation.truncated_by == "lines":
        reason = (
            f"showing {truncation.output_lines} of {truncation.total_lines} lines "
            f"({truncation.max_lines} line limit)"
        )
    else:
        reason = (
            f"{truncation.output_lines} lines shown ({format_size(truncation.max_bytes)} limit)"
        )
    base = (
        f"[mcp-router output truncated: original {truncation.total_lines} lines / "
        f"{format_size(truncation.total_bytes)}. Truncated: {reason}."
    )
    if artifact_id:
        aid = f" artifact_id={artifact_id}"
        where = f" ({full_output_path})" if full_output_path else ""
        return (
            f"{base} Full result spilled to artifact{aid}{where} — read it with "
            f"read_call_artifact(artifact_id=..., offset=..., max_lines=...) or grep.]"
        )
    return f"{base} Full output could not be saved: {write_error or 'unknown error'}]"


def _payload_text(payload: dict[str, Any]) -> str:
    """Agent-facing text used for size checks (prefer result.text, else JSON)."""
    result = payload.get("result")
    if isinstance(result, dict):
        text = result.get("text")
        if isinstance(text, str) and text:
            return text
        content = result.get("content")
        if isinstance(content, str) and content:
            return content
        try:
            return json.dumps(result, ensure_ascii=False, default=str)
        except TypeError:
            return str(result)
    try:
        return json.dumps(payload, ensure_ascii=False, default=str)
    except TypeError:
        return str(payload)


def _is_json_container(text: str) -> bool:
    stripped = text.lstrip()
    if not stripped or stripped[0] not in "{[":
        return False
    try:
        json.loads(text)
    except (ValueError, TypeError):
        return False
    return True


def _marked_json_text(
    measure: str,
    marker: dict[str, Any],
    *,
    max_bytes: int,
    max_lines: int,
    inline: bool,
) -> str:
    """Valid-JSON preview: truncation marker + head of the original JSON text."""
    head = measure if inline else ""
    text = ""
    for _ in range(80):
        payload = {
            MARKER_KEY: {
                **marker,
                "payload_partial": bool(head),
                "inline_bytes": utf8_len(head),
                "inline_lines": line_count(head) if head else 0,
            },
            "partial_payload": head,
        }
        text = json.dumps(payload, ensure_ascii=False)
        size = utf8_len(text)
        if (size <= max_bytes and line_count(text) <= max_lines) or not head:
            return text
        ratio = max_bytes / max(1, size)
        keep = max(0, int(len(head) * ratio * 0.95))
        if keep >= len(head):
            keep = len(head) - 1
        head = head[:keep]
    return text


def _artifact_filename(artifact_id: str) -> str:
    safe_id = re.sub(r"[^A-Za-z0-9._-]+", "_", artifact_id)[:120] or "artifact"
    if safe_id.endswith(".json"):
        safe_id = safe_id[: -len(".json")]
    return f"{safe_id}.json"


def artifact_path(artifacts_dir: Path, artifact_id: str) -> Path:
    """Resolve an artifact id to its spill file (id may carry the ``.json`` suffix)."""
    return Path(artifacts_dir) / _artifact_filename(artifact_id)


def save_call_artifact(artifacts_dir: Path, artifact_id: str, body: str) -> Path:
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    # Keep filename filesystem-safe (call_id is usually a UUID).
    path = artifact_path(artifacts_dir, artifact_id)
    path.write_text(body, encoding="utf-8")
    return path


def apply_output_guard(
    payload: dict[str, Any],
    *,
    enabled: bool = True,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_lines: int = DEFAULT_MAX_LINES,
    artifacts_dir: Path,
    call_id: str,
    requested_max_bytes: int | None = None,
    requested_max_lines: int | None = None,
    max_bytes_ceiling: int = DEFAULT_MAX_BYTES_CEILING,
    max_lines_ceiling: int = DEFAULT_MAX_LINES_CEILING,
    force_spill: bool = False,
) -> dict[str, Any]:
    """Return payload unchanged or with a truncation marker + ``output_guard``.

    ``force_spill`` (agent ``full_output=true``) spills the artifact and keeps
    only the marker inline, even when the result would have fit.

    Does not alter remediation / ``failure_kind`` envelopes (caller should only
    pass successful or tool-error call payloads that already have ``result``).
    """
    if not enabled or "result" not in payload:
        return payload

    budget = resolve_budget(
        max_bytes=max_bytes,
        max_lines=max_lines,
        requested_max_bytes=requested_max_bytes,
        requested_max_lines=requested_max_lines,
        max_bytes_ceiling=max_bytes_ceiling,
        max_lines_ceiling=max_lines_ceiling,
    )

    full_json = json.dumps(payload, ensure_ascii=False, default=str)
    text = _payload_text(payload)
    # Compact JSON is often one line — check text (lines) and envelope (bytes).
    text_probe = truncate_head(text, max_bytes=budget.max_bytes, max_lines=budget.max_lines)
    json_probe = truncate_head(full_json, max_bytes=budget.max_bytes, max_lines=budget.max_lines)
    oversized = text_probe.truncated or json_probe.truncated
    if not oversized and not force_spill:
        return payload
    # Prefer human-readable text for the inline preview when it was oversized;
    # otherwise spill/preview from the full envelope JSON.
    if text_probe.truncated:
        measure = text
        probe = text_probe
    else:
        measure = full_json
        probe = json_probe

    artifact_id = call_id
    full_path: str | None = None
    write_error: str | None = None
    try:
        # Pretty-printed spill: readable, grep- and line-pageable by agents.
        artifact_body = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
        path = save_call_artifact(artifacts_dir, artifact_id, artifact_body)
        full_path = str(path)
    except OSError as exc:
        write_error = str(exc)

    payload_is_json = _is_json_container(measure)
    marker: dict[str, Any] = {
        "truncated": probe.truncated,
        "truncated_by": probe.truncated_by if probe.truncated else "none",
        "original_bytes": probe.total_bytes,
        "original_lines": probe.total_lines,
        "payload_is_json": payload_is_json,
        "max_bytes": budget.max_bytes,
        "max_lines": budget.max_lines,
        "artifact_id": artifact_id,
        **({"full_output_path": full_path} if full_path else {}),
        **({"write_error": write_error} if write_error else {}),
        "hint": (
            "Full result is available via "
            f"read_call_artifact(artifact_id='{artifact_id}', offset=0, "
            f"max_lines={DEFAULT_ARTIFACT_MAX_LINES}) or grep=... — "
            "do not parse the inline preview as the complete result."
        ),
    }

    if payload_is_json:
        final_text = _marked_json_text(
            measure,
            marker,
            max_bytes=budget.max_bytes,
            max_lines=budget.max_lines,
            inline=not force_spill,
        )
        payload_partial = not force_spill and utf8_len(final_text) < utf8_len(measure)
    else:
        notice = _notice(
            probe,
            full_output_path=full_path,
            artifact_id=artifact_id,
            write_error=write_error,
        )
        if force_spill:
            final_text = notice
            payload_partial = False
        else:
            # Reserve budget for the notice so the final string stays near the caps.
            notice_bytes = utf8_len(f"\n\n{notice}")
            notice_lines = line_count(f"\n\n{notice}")
            preview = truncate_head(
                measure,
                max_bytes=max(0, budget.max_bytes - notice_bytes),
                max_lines=max(0, budget.max_lines - notice_lines),
            )
            final_text = f"{preview.content}\n\n{notice}" if preview.content else notice
            payload_partial = bool(preview.content)

    final_stats = truncate_head(final_text, max_bytes=10**9, max_lines=10**9)
    guard: dict[str, Any] = {
        **marker,
        "spilled": full_path is not None,
        "payload_partial": payload_partial,
        "original_text_bytes": utf8_len(text),
        "returned_bytes": final_stats.total_bytes,
        "returned_lines": final_stats.total_lines,
        **(
            {
                "requested_max_bytes": budget.requested_max_bytes,
                "requested_max_lines": budget.requested_max_lines,
            }
            if budget.requested_max_bytes is not None or budget.requested_max_lines is not None
            else {}
        ),
        **({"clamped": True, "budget_warnings": list(budget.warnings)} if budget.clamped else {}),
        "read_with": {
            "tool": "read_call_artifact",
            "artifact_id": artifact_id,
            "offset": 0,
            "max_lines": DEFAULT_ARTIFACT_MAX_LINES,
        },
    }

    result = dict(payload.get("result") or {})
    is_error = bool(result.get("is_error"))
    guarded_result = {
        "content": [{"type": "text", "text": final_text}],
        "text": final_text,
        "is_error": is_error,
        # WOR-2028: machine-readable truncation state inside the payload itself.
        "truncated": guard["truncated"],
        "partial": guard["payload_partial"],
        "artifact_id": artifact_id,
        "truncation": guard,
        **({"full_output_path": full_path} if full_path else {}),
    }

    out = dict(payload)
    out["result"] = guarded_result
    out["output_guard"] = guard
    return out


def default_artifacts_dir(index_db_path: Path) -> Path:
    """Spill next to the SQLite index (``data/call_artifacts`` by default)."""
    return Path(index_db_path).expanduser().resolve().parent / "call_artifacts"


def _artifact_error(artifact_id: str, artifacts_dir: Path, error: str, kind: str) -> dict[str, Any]:
    return {
        "ok": False,
        "failure_kind": kind,
        "error": error,
        "artifact_id": artifact_id,
        "artifacts_dir": str(artifacts_dir),
        "next_action": (
            "List available artifacts with list_call_artifacts(); artifacts exist only "
            "for calls whose result exceeded the inline output guard."
        ),
    }


def _window(line: str, start: int, window: int) -> str:
    """Keep a readable slice around a grep match when the line is huge (minified JSON)."""
    if len(line) <= window:
        return line
    half = max(0, window // 2)
    begin = max(0, start - half)
    end = min(len(line), begin + window)
    begin = max(0, end - window)
    prefix = "…" if begin > 0 else ""
    suffix = "…" if end < len(line) else ""
    return f"{prefix}{line[begin:end]}{suffix}"


def read_artifact(
    artifacts_dir: Path,
    artifact_id: str,
    *,
    offset: int = 0,
    max_lines: int = DEFAULT_ARTIFACT_MAX_LINES,
    max_bytes: int = DEFAULT_ARTIFACT_MAX_BYTES,
    grep: str | None = None,
) -> dict[str, Any]:
    """Page through a spilled call artifact (byte/line safe, grep-capable)."""
    if not artifact_id or not str(artifact_id).strip():
        return _artifact_error(
            str(artifact_id), artifacts_dir, "artifact_id is required", "invalid_arguments"
        )
    if offset < 0:
        return _artifact_error(
            str(artifact_id), artifacts_dir, "offset must be >= 0", "invalid_arguments"
        )
    if max_lines < 1 or max_bytes < 1:
        return _artifact_error(
            str(artifact_id),
            artifacts_dir,
            "max_lines and max_bytes must be >= 1",
            "invalid_arguments",
        )

    path = artifact_path(artifacts_dir, str(artifact_id).strip())
    if not path.is_file():
        return _artifact_error(
            str(artifact_id),
            artifacts_dir,
            f"No artifact file for id {artifact_id!r}",
            "artifact_not_found",
        )

    text = path.read_text(encoding="utf-8", errors="replace")
    total_bytes = utf8_len(text)
    lines = text.splitlines()
    total_lines = len(lines)
    base: dict[str, Any] = {
        "ok": True,
        "artifact_id": path.stem,
        "path": str(path),
        "total_bytes": total_bytes,
        "total_lines": total_lines,
        "grep": grep,
        "offset": offset,
    }

    if grep:
        try:
            pattern = re.compile(grep)
        except re.error as exc:
            return _artifact_error(
                str(artifact_id), artifacts_dir, f"Invalid regex: {exc}", "invalid_regex"
            )
        hits = []
        for idx, line in enumerate(lines):
            match = pattern.search(line)
            if match is not None:
                hits.append((idx + 1, line, match.start()))
        selected = hits[offset : offset + max_lines]
        window = max(200, max_bytes // max(1, len(selected)))
        entries = [
            {"line": num, "text": _window(line, start, window)} for num, line, start in selected
        ]
        chunk = "\n".join(f"{item['line']}: {item['text']}" for item in entries)
        probe = truncate_head(chunk, max_bytes=max_bytes, max_lines=max_lines)
        returned = line_count(probe.content) if probe.content else 0
        consumed = min(len(entries), returned)
        next_offset = offset + consumed
        has_more = next_offset < len(hits)
        return {
            **base,
            "match_count": len(hits),
            "returned_matches": consumed,
            "matches": entries[:consumed],
            "text": probe.content,
            "returned_bytes": utf8_len(probe.content),
            "has_more": has_more,
            "next_offset": next_offset if has_more else None,
            "truncated": probe.truncated or has_more,
        }

    page_lines = lines[offset : offset + max_lines]
    chunk = "\n".join(page_lines)
    probe = truncate_head(chunk, max_bytes=max_bytes, max_lines=max_lines)
    content = probe.content
    partial_line = False
    consumed = line_count(content) if content else 0
    if probe.truncated_by == "bytes" and content:
        cut = content.rfind("\n")
        if cut >= 0:
            # Drop the partially delivered line: the next page re-reads it whole.
            content = content[:cut]
            consumed = line_count(content) if content else 0
        else:
            # A single line larger than max_bytes: deliver the slice, advance by one.
            partial_line = True
            consumed = 1
    next_offset = offset + consumed
    has_more = next_offset < total_lines
    return {
        **base,
        "text": content,
        "returned_lines": consumed,
        "returned_bytes": utf8_len(content),
        "partial_line": partial_line,
        "has_more": has_more,
        "next_offset": next_offset if has_more else None,
        "truncated": probe.truncated or has_more,
    }


def list_artifacts(
    artifacts_dir: Path,
    *,
    limit: int = DEFAULT_ARTIFACT_LIST_LIMIT,
) -> dict[str, Any]:
    """Newest-first list of spilled call artifacts."""
    directory = Path(artifacts_dir)
    if limit < 1:
        limit = DEFAULT_ARTIFACT_LIST_LIMIT
    if not directory.is_dir():
        return {"ok": True, "artifacts_dir": str(directory), "count": 0, "artifacts": []}
    files: list[tuple[float, Path]] = []
    for path in directory.glob("*.json"):
        try:
            files.append((path.stat().st_mtime, path))
        except OSError:  # pragma: no cover - transient fs race
            continue
    files.sort(key=lambda item: item[0], reverse=True)
    entries = []
    for mtime, path in files[:limit]:
        try:
            size = path.stat().st_size
        except OSError:  # pragma: no cover - transient fs race
            continue
        entries.append(
            {
                "artifact_id": path.stem,
                "bytes": size,
                "modified": datetime.fromtimestamp(mtime, tz=UTC).isoformat(),
            }
        )
    return {
        "ok": True,
        "artifacts_dir": str(directory),
        "count": len(entries),
        "artifacts": entries,
    }
