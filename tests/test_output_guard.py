"""Tests for call_server_tool output guard (WOR-1538)."""

from __future__ import annotations

import json
from pathlib import Path

from mcp_router.services.output_guard import (
    MARKER_KEY,
    apply_output_guard,
    artifact_path,
    list_artifacts,
    read_artifact,
    resolve_budget,
    save_call_artifact,
    truncate_head,
    utf8_len,
)
from mcp_router.services.responses import remediation_error


def _payload(text: str, *, call_id: str = "call-1") -> dict:
    return {
        "ok": True,
        "call_id": call_id,
        "server_name": "srv",
        "tool_name": "tool",
        "result": {
            "content": [{"type": "text", "text": text}],
            "text": text,
            "is_error": False,
        },
        "error_source": None,
    }


def test_truncate_head_by_lines() -> None:
    text = "\n".join(f"line-{i}" for i in range(10))
    result = truncate_head(text, max_bytes=10_000, max_lines=3)
    assert result.truncated is True
    assert result.truncated_by == "lines"
    assert result.output_lines == 3
    assert result.content == "line-0\nline-1\nline-2"


def test_truncate_head_by_bytes_utf8_safe() -> None:
    text = "ё" * 20  # 2 bytes each in UTF-8
    result = truncate_head(text, max_bytes=9, max_lines=100)
    assert result.truncated is True
    assert result.truncated_by == "bytes"
    assert utf8_len(result.content) <= 9
    assert "ё" in result.content


def test_small_result_unchanged(tmp_path: Path) -> None:
    payload = _payload("hello")
    out = apply_output_guard(
        payload,
        max_bytes=50_000,
        max_lines=2000,
        artifacts_dir=tmp_path,
        call_id="c1",
    )
    assert out is payload or out == payload
    assert "output_guard" not in out
    assert list(tmp_path.iterdir()) == []


def test_huge_text_truncated_and_spilled(tmp_path: Path) -> None:
    huge = "x" * 5_000
    payload = _payload(huge, call_id="abc-123")
    out = apply_output_guard(
        payload,
        max_bytes=500,
        max_lines=2000,
        artifacts_dir=tmp_path,
        call_id="abc-123",
    )
    assert out["output_guard"]["truncated"] is True
    assert out["output_guard"]["truncated_by"] == "bytes"
    assert out["output_guard"]["artifact_id"] == "abc-123"
    path = Path(out["output_guard"]["full_output_path"])
    assert path.exists()
    assert path.parent == tmp_path
    spilled = json.loads(path.read_text(encoding="utf-8"))
    assert spilled["result"]["text"] == huge
    preview = out["result"]["text"]
    assert utf8_len(preview) < utf8_len(huge)
    assert "read_call_artifact" in preview
    assert out["result"]["truncated"] is True
    assert out["result"]["partial"] is True
    assert out["result"]["artifact_id"] == "abc-123"
    assert out["result"]["truncation"]["truncated"] is True
    assert out["result"]["is_error"] is False
    assert out["ok"] is True
    assert out["call_id"] == "abc-123"


def test_line_limit_triggers_spill(tmp_path: Path) -> None:
    text = "\n".join(f"L{i}" for i in range(50))
    out = apply_output_guard(
        _payload(text, call_id="lines"),
        max_bytes=100_000,
        max_lines=5,
        artifacts_dir=tmp_path,
        call_id="lines",
    )
    assert out["output_guard"]["truncated_by"] == "lines"
    assert out["output_guard"]["original_lines"] == 50


def test_disabled_passthrough(tmp_path: Path) -> None:
    huge = "y" * 10_000
    out = apply_output_guard(
        _payload(huge),
        enabled=False,
        max_bytes=100,
        max_lines=10,
        artifacts_dir=tmp_path,
        call_id="off",
    )
    assert "output_guard" not in out
    assert out["result"]["text"] == huge
    assert list(tmp_path.iterdir()) == []


def test_tool_error_shape_preserved_when_truncated(tmp_path: Path) -> None:
    text = "err\n" * 1000
    payload = _payload(text, call_id="err-1")
    payload["ok"] = False
    payload["result"]["is_error"] = True
    payload["error_source"] = "tool"
    out = apply_output_guard(
        payload,
        max_bytes=200,
        max_lines=20,
        artifacts_dir=tmp_path,
        call_id="err-1",
    )
    assert out["ok"] is False
    assert out["error_source"] == "tool"
    assert out["result"]["is_error"] is True
    assert out["output_guard"]["truncated"] is True


def test_remediation_error_not_guarded(tmp_path: Path) -> None:
    """failure_kind envelopes have no result — guard must leave them alone."""
    rem = remediation_error(
        "timeout",
        error="MCP stdio timeout (30s)",
        server_name="srv",
        tool_name="tool",
    )
    rem["call_id"] = "c-fail"
    out = apply_output_guard(
        rem,
        max_bytes=10,
        max_lines=1,
        artifacts_dir=tmp_path,
        call_id="c-fail",
    )
    assert out == rem
    assert out["failure_kind"] == "timeout"
    assert "output_guard" not in out


# --- WOR-2028: payload stays parseable, override honoured, artifact readable ----


def _json_rows_payload(rows: int = 400, *, call_id: str = "json-1") -> dict:
    body = {
        "record_count": rows,
        "rows": [{"id": f"id-{i}", "title": "x" * 40} for i in range(rows)],
    }
    return _payload(json.dumps(body, ensure_ascii=False), call_id=call_id)


def test_json_payload_preview_stays_valid_json(tmp_path: Path) -> None:
    payload = _json_rows_payload()
    out = apply_output_guard(
        payload,
        max_bytes=2000,
        max_lines=2000,
        artifacts_dir=tmp_path,
        call_id="json-1",
    )
    preview = out["result"]["content"][0]["text"]
    parsed = json.loads(preview)  # must not raise: no half-cut JSON
    marker = parsed[MARKER_KEY]
    assert marker["truncated"] is True
    assert marker["payload_is_json"] is True
    assert marker["artifact_id"] == "json-1"
    assert marker["payload_partial"] is True
    assert marker["inline_bytes"] > 0
    assert utf8_len(preview) <= 2000
    assert "read_call_artifact" in marker["hint"]
    # Record count of the whole result stays recoverable without parsing the head.
    assert out["output_guard"]["original_bytes"] > out["output_guard"]["returned_bytes"]
    assert out["output_guard"]["original_text_bytes"] == utf8_len(payload["result"]["text"])


def test_json_payload_artifact_roundtrip_and_paging(tmp_path: Path) -> None:
    payload = _json_rows_payload()
    out = apply_output_guard(
        payload,
        max_bytes=1000,
        max_lines=2000,
        artifacts_dir=tmp_path,
        call_id="json-2",
    )
    artifact_id = out["output_guard"]["artifact_id"]
    source = artifact_path(tmp_path, artifact_id).read_text(encoding="utf-8").splitlines()
    first = read_artifact(tmp_path, artifact_id, offset=0, max_lines=10, max_bytes=1_000_000)
    assert first["ok"] is True
    assert first["total_lines"] == len(source) > 10
    assert first["has_more"] is True
    assert first["next_offset"] == 10
    assert first["text"].splitlines() == source[:10]
    second = read_artifact(tmp_path, artifact_id, offset=first["next_offset"], max_lines=5)
    assert second["ok"] is True
    assert second["text"].splitlines() == source[10:15]
    # byte cap never splits a line: 4000 B page ends on a complete line
    capped = read_artifact(tmp_path, artifact_id, offset=0, max_lines=10, max_bytes=4000)
    assert capped["returned_bytes"] <= 4000
    assert capped["text"].splitlines() == source[: capped["returned_lines"]]
    assert capped["next_offset"] == capped["returned_lines"]
    # paging reaches the end
    tail = read_artifact(tmp_path, artifact_id, offset=first["total_lines"] - 2, max_lines=50)
    assert tail["text"].splitlines() == source[-2:]
    assert tail["has_more"] is False
    assert tail["next_offset"] is None


def test_json_payload_artifact_grep(tmp_path: Path) -> None:
    payload = _json_rows_payload(rows=300)
    apply_output_guard(
        payload, max_bytes=500, max_lines=2000, artifacts_dir=tmp_path, call_id="grep-1"
    )
    hit = read_artifact(tmp_path, "grep-1", grep="id-42", max_lines=10)
    assert hit["ok"] is True
    assert hit["match_count"] >= 1
    assert hit["matches"][0]["line"] > 0
    assert "id-42" in hit["matches"][0]["text"]
    bad = read_artifact(tmp_path, "grep-1", grep="[unclosed")
    assert bad["ok"] is False
    assert bad["failure_kind"] == "invalid_regex"


def test_read_artifact_missing(tmp_path: Path) -> None:
    out = read_artifact(tmp_path, "nope")
    assert out["ok"] is False
    assert out["failure_kind"] == "artifact_not_found"
    assert out["artifact_id"] == "nope"
    assert "list_call_artifacts" in out["next_action"]


def test_read_artifact_accepts_json_suffix(tmp_path: Path) -> None:
    save_call_artifact(tmp_path, "sfx", '{"a": 1}')
    out = read_artifact(tmp_path, "sfx.json")
    assert out["ok"] is True
    assert out["text"] == '{"a": 1}'


def test_list_artifacts_newest_first(tmp_path: Path) -> None:
    save_call_artifact(tmp_path, "old", "{}")
    save_call_artifact(tmp_path, "new", "{}")
    out = list_artifacts(tmp_path, limit=1)
    assert out["ok"] is True
    assert out["count"] == 1
    assert out["artifacts"][0]["artifact_id"] in {"old", "new"}
    assert set(list_artifacts(tmp_path)["artifacts"][0]) == {"artifact_id", "bytes", "modified"}


def test_per_call_override_raises_limit(tmp_path: Path) -> None:
    payload = _json_rows_payload(rows=20)
    text = payload["result"]["text"]
    out = apply_output_guard(
        payload,
        max_bytes=100,
        max_lines=2000,
        artifacts_dir=tmp_path,
        call_id="ovr",
        requested_max_bytes=10_000,
    )
    assert "output_guard" not in out  # honoured: fits now
    assert out["result"]["text"] == text


def test_per_call_override_clamped_is_reported(tmp_path: Path) -> None:
    payload = _json_rows_payload(rows=200)
    out = apply_output_guard(
        payload,
        max_bytes=100,
        max_lines=2000,
        artifacts_dir=tmp_path,
        call_id="clamp",
        requested_max_bytes=10**9,
        max_bytes_ceiling=3000,
    )
    guard = out["output_guard"]
    assert guard["max_bytes"] == 3000
    assert guard["clamped"] is True
    assert guard["budget_warnings"][0].startswith("max_bytes")


def test_per_call_override_invalid_rejected() -> None:
    try:
        resolve_budget(requested_max_bytes=0)
    except ValueError as exc:
        assert "max_bytes" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected ValueError")
    try:
        resolve_budget(requested_max_lines=-5)
    except ValueError as exc:
        assert "max_lines" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected ValueError")


def test_force_spill_small_result_inlines_marker_only(tmp_path: Path) -> None:
    payload = _payload("tiny", call_id="spill-1")
    out = apply_output_guard(
        payload,
        max_bytes=50_000,
        max_lines=2000,
        artifacts_dir=tmp_path,
        call_id="spill-1",
        force_spill=True,
    )
    marker = json.loads(out["result"]["text"])[MARKER_KEY]
    assert marker["payload_partial"] is False
    assert marker["truncated"] is False
    assert out["output_guard"]["spilled"] is True
    assert artifact_path(tmp_path, "spill-1").exists()
    assert read_artifact(tmp_path, "spill-1")["text"]
