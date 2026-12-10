"""Tests for MCP progress reporter and JSON truncation helpers."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src" / "python"))

from biologix_ai.mcp_tool_guard import (  # noqa: E402
    McpProgressReporter,
    truncate_mcp_json,
)


def test_mcp_progress_reporter_throttles_and_calls_ctx() -> None:
    ctx = MagicMock()
    reporter = McpProgressReporter(ctx, interval_s=0.05, tool="openmm_evaluate_psmiles")
    reporter.heartbeat("packmol", progress=1.0, total=5.0)
    reporter.heartbeat("packmol again")
    time.sleep(0.06)
    reporter.heartbeat("minimize", progress=2.0, total=5.0)
    assert ctx.report_progress.call_count >= 2


def test_mcp_progress_reporter_without_ctx_still_logs_stderr(capsys) -> None:
    reporter = McpProgressReporter(None, interval_s=0.0, tool="test_tool")
    reporter.heartbeat("stage=test")
    err = capsys.readouterr().err
    assert "test_tool" in err


def test_truncate_mcp_json_strips_heavy_fields() -> None:
    big = {
        "ok": True,
        "evaluation_progress": [{"index": i, "data": "x" * 5000} for i in range(20)],
        "structure_artifact_paths": [{"path": "/tmp/" + "p" * 2000}],
        "candidate_outcomes": [{"index": 0, "status": "completed"}],
    }
    trimmed = truncate_mcp_json(big, max_bytes=4096)
    assert trimmed.get("truncated") is True
    assert "evaluation_progress" not in trimmed
    assert "structure_artifact_paths" not in trimmed
    assert trimmed["candidate_outcomes"]
    assert len(json.dumps(trimmed).encode()) <= 4096


def test_truncate_mcp_json_passthrough_when_small() -> None:
    payload = {"ok": True, "value": 1}
    assert truncate_mcp_json(payload, max_bytes=65536) == payload


def test_openmm_tool_leaves_modal_execution_under_the_worker_deadline(monkeypatch):
    pytest.importorskip("fcntl", reason="The MCP OAuth provider requires POSIX file locking")
    import biologix_ai_mcp_server as server

    monkeypatch.setattr(server, "session_dir_from_env", lambda root: None)
    monkeypatch.setattr(server, "log_tool_budget", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        server, "run_guarded_tool", lambda *args, timeout_s, **kwargs: {"timeout_s": timeout_s}
    )
    monkeypatch.setenv("BIOLOGIX_AI_MCP_TIMEOUT_MS", "600000")
    monkeypatch.setenv("BIOLOGIX_AI_COMPUTE_BACKEND", "modal")
    assert json.loads(server.openmm_evaluate_psmiles(None))["timeout_s"] is None

    monkeypatch.setenv("BIOLOGIX_AI_COMPUTE_BACKEND", "local")
    assert json.loads(server.openmm_evaluate_psmiles(None))["timeout_s"] == 585


def test_progress_survives_the_timeout_thread_and_reaches_the_job():
    """run_guarded_tool runs the tool in its own thread; the job must follow it."""
    import contextvars

    from biologix_ai.mcp_jobs import CURRENT_JOB, Job, note_progress
    from biologix_ai.mcp_tool_guard import run_guarded_tool

    job = Job(job_id="j1", client="local", tool="openmm_evaluate_psmiles")

    def _work():
        note_progress("packing 8 polymer chains", stage="packmol")
        return {"ok": True}

    def _call():
        CURRENT_JOB.set(job)
        return run_guarded_tool("openmm_evaluate_psmiles", None, _work, timeout_s=30)

    result = contextvars.copy_context().run(_call)
    assert result["ok"] is True
    assert job.progress == "packing 8 polymer chains"
    assert job.stage == "packmol"
