"""Run the existing discovery protocol in an isolated, signed guest run."""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import asdict
from pathlib import Path
from typing import Any

from biologix_ai.protocol_gate import BOOTSTRAP_TOOL, ProtocolGate, load_state
from biologix_ai.run_paths import ENV_SESSION


RUNS_ROOT = Path("/app/runs")
MAX_STEPS = 80
MAX_ITERATIONS = 2
MAX_TARGET_ATOMS = 15_000
MAX_BUNDLE_BYTES = 64 * 1024 * 1024
INTERNAL_ARGUMENTS = frozenset({
    "run_dir", "run_name", "artifacts_dir", "markdown_path", "output_pdf_name", "filename", "biologic_pdb_path",
})
# Guests get the private server's defaults as ceilings. OpenMM stays bounded by the
# protocol gate (MAX_OPENMM_CANDIDATES per iteration) and one CPU worker per step.
LIMITS = {"max_workers": 1, "max_candidates": 50, "max_routes": 5, "max_pdfs": 5, "library_size": 10}
TOOL_LIMITS = {("mine_literature", "max_candidates"): 15}


def valid_run_id(run_id: str) -> bool:
    return bool(re.fullmatch(r"guest-[0-9a-f]{32}", run_id))


def public_payload(value: Any) -> Any:
    """Remove filesystem arguments and report CPU as the guest execution target."""
    if isinstance(value, list):
        return [public_payload(item) for item in value]
    if isinstance(value, dict):
        return {
            key: "cpu" if key in {"suggested_compute", "compute"} and item == "gpu" else public_payload(item)
            for key, item in value.items() if key not in INTERNAL_ARGUMENTS
        }
    if isinstance(value, str):
        return value.replace(f"{RUNS_ROOT}/", "runs/")
    return value


def _payload(text: str) -> dict[str, Any]:
    try:
        value = json.loads(text)
    except ValueError:
        body, _, last = text.rstrip().rpartition("\n")
        try:
            value = {"text": body.strip(), **json.loads(last)}
        except (TypeError, ValueError):
            value = {"text": text}
    return value if isinstance(value, dict) else {"results": value}


def _tool_arguments(name: str, arguments: dict[str, Any], parameters: dict[str, Any], session: Path | None) -> dict[str, Any]:
    if any(key not in parameters or key in INTERNAL_ARGUMENTS for key in arguments):
        raise ValueError("The call contains unknown or server-managed arguments.")
    if arguments.get("compute", "cpu").strip().lower() not in {"", "cpu"}:
        raise ValueError("Guest discovery supports CPU only.")
    out = dict(arguments)
    for key, ceiling in LIMITS.items():
        maximum = TOOL_LIMITS.get((name, key), ceiling)
        if key == "max_workers" and key in parameters:
            out[key] = 1
        elif key in out:
            value = int(out[key])
            out[key] = min(value, maximum) if value > 0 else maximum
    if session is not None and "run_dir" in parameters:
        out["run_dir"] = str(session)
    if name == "openmm_evaluate_psmiles":
        out["compute"] = "cpu"
    return out


def _bundle(path: Path) -> dict[str, bytes]:
    if path.stat().st_size > MAX_BUNDLE_BYTES:
        raise ValueError("The guest archive exceeds the download size limit.")
    return {"biologix-results.zip": path.read_bytes()}


def _paper_files(payload: dict[str, Any], session: Path) -> dict[str, bytes]:
    import pymupdf

    files: dict[str, bytes] = {}
    extracts = []
    total = 0
    for raw in payload.get("pdf_paths", [])[:3]:
        path = Path(raw).resolve()
        if session not in path.parents or not path.is_file():
            continue
        total += path.stat().st_size
        if total > MAX_BUNDLE_BYTES:
            break
        try:
            with pymupdf.open(path) as document:
                excerpt = "\n".join(document[i].get_text()[:2000] for i in range(min(4, len(document))))[:6000]
            extracts.append({"filename": path.name, "excerpt": excerpt})
        except (RuntimeError, ValueError):
            pass
        files[f"papers/{path.name}"] = path.read_bytes()
    payload["paper_excerpts"] = extracts
    return files


def execute_guest_step(run_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    from biologix_ai_mcp_server import mcp
    from biologix_ai.protocol_gate import REMOTE_PROTOCOL_TOOLS
    from biologix_ai.session_export import build_zip

    if not valid_run_id(run_id) or name not in REMOTE_PROTOCOL_TOOLS:
        raise ValueError("Invalid guest workflow step.")
    if name in {"await_biologix_job", "biologix_runtime_status"}:
        raise ValueError("This tool is handled by the guest connector.")

    root = RUNS_ROOT / run_id
    control_file = RUNS_ROOT / ".guest-control" / f"{run_id}.json"
    control = json.loads(control_file.read_text(encoding="utf-8")) if control_file.is_file() else {}
    gate = ProtocolGate()
    client = gate.client()
    for field, value in control.get("client", {}).items():
        setattr(client, field, (root if value else None) if field == "active_session" else value)
    session = client.active_session
    if session is not None:
        os.environ[ENV_SESSION] = str(session)
        os.environ["BIOLOGIX_AI_STRUCTURE_CACHE"] = str(session / ".structures")
    else:
        os.environ.pop(ENV_SESSION, None)
        os.environ["BIOLOGIX_AI_STRUCTURE_CACHE"] = f"/tmp/biologix-{run_id}-structures"

    def output(payload: dict[str, Any], files: dict[str, bytes] | None = None) -> dict[str, Any]:
        return {"result": {"ok": True, "workflow": public_payload(payload)}, "files": files or {}}

    if name == "export_session_outputs":
        if session is None:
            return output({"ok": False, "error": "Start the discovery session before exporting its results."})
        archive, manifest = build_zip(session)
        return output({"ok": True, "files_in_zip": len(manifest)}, _bundle(archive))

    steps = int(control.get("steps", 0))
    if steps >= MAX_STEPS:
        return output({"ok": False, "error": "This guest run reached its step limit. Its results can still be exported."})
    if name in {BOOTSTRAP_TOOL, "start_biologics_session"} and session is not None:
        return output({"ok": False, "error": "This run already has a session. Continue it or start a new run."})
    state = load_state(session) if session else None
    if name in {"mutate_psmiles", "mine_literature"} and state and state.at_checkpoint() and state.iteration >= MAX_ITERATIONS:
        return output({"ok": False, "error": "This guest run reached its iteration limit. Its results can still be exported."})

    tool = mcp._tool_manager._tools[name]
    try:
        prepared = _tool_arguments(name, arguments, tool.parameters.get("properties", {}), session)
    except (AttributeError, TypeError, ValueError) as exc:
        return output({"ok": False, "error": str(exc)})
    if name == "start_biologics_session":
        if root.exists():
            return output({"ok": False, "error": "This run already has a workspace."})
        prepared["run_name"] = run_id
        if client.biologic_target:
            prepared.setdefault("biologic_name", client.biologic_target)
    if name == "openmm_evaluate_psmiles":
        from biologix_ai.services.biologic_resolver import load_session_target

        target = load_session_target(session) if session else None
        if target is None or not target.fetch_ok or not target.n_atoms or target.n_atoms > MAX_TARGET_ATOMS:
            return output({"ok": False, "error": "This structure could not be prepared within the guest CPU atom limit."})

    refusal = gate.check(name, prepared)
    if refusal is not None:
        return output(refusal)
    text = asyncio.run(tool.run(prepared, context=mcp.get_context()))
    if not isinstance(text, str):
        text = json.dumps(text, default=str)
    payload = _payload(gate.record(name, prepared, text))
    updated = asdict(gate.client())
    updated["active_session"] = bool(updated["active_session"])
    control_file.parent.mkdir(parents=True, exist_ok=True)
    temporary = control_file.with_suffix(".tmp")
    temporary.write_text(json.dumps({"client": updated, "steps": steps + 1}), encoding="utf-8")
    temporary.replace(control_file)
    files = _paper_files(payload, session) if name == "prepare_retrosynthesis" and session else {}
    return output(payload, files)
