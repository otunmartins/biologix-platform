#!/usr/bin/env python3
"""
Biologix MCP server: polymer excipient discovery for any biologic.

Consolidated: literature mining, PaperQA2 RAG, PSMILES, OpenMM screening,
PubMed, arXiv, Semantic Scholar, web search, retrosynthesis planning, ADMET.

Profiles (``BIOLOGIX_MCP_PROFILE``):

* ``protocol`` (default; always used over HTTP): only the discovery-protocol
  tools, the protocol gate, per-client serialization, and long calls handed
  back as jobs. Any MCP client (Claude, ChatGPT, Cursor, Antigravity, Grok)
  then behaves as the Biologix discovery agent.
* ``full``: every tool, ungated, for the OpenCode agent's own prompt.
"""

import contextlib
import html
import hmac
import json
import os
import shutil
import subprocess
import sys
import time
import traceback
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import uvicorn

try:
    import requests
except ImportError:
    requests = None

# Project root
ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "src", "python"))
sys.path.insert(0, os.path.join(ROOT, "extern", "RetroSynthesisAgent"))

from mcp.server.auth.settings import (
    AuthSettings,
    ClientRegistrationOptions,
    RevocationOptions,
)
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
)

from biologix_ai.run_paths import ENV_SESSION, new_session_dir, session_dir_from_env
from biologix_ai.discovery_world import (
    apply_patch,
    ensure_world_for_session,
    load_world,
    planning_context,
    save_world,
    touch_meta_after_iteration,
    world_path_for_session,
)
from biologix_ai.mcp_jobs import AWAIT_TOOL, await_job, install_job_runner
from biologix_ai.mcp_stdio_guard import install_stdio_guards
from biologix_ai.protocol import load_protocol
from biologix_ai.mcp_tool_guard import (
    McpProgressReporter,
    log_tool_budget,
    mcp_admet_batch_timeout_s,
    mcp_admet_timeout_s,
    mcp_index_timeout_s,
    mcp_mine_timeout_s,
    mcp_openmm_timeout_s,
    mcp_retro_timeout_s,
    run_guarded_tool,
    run_instant_mcp_tool,
    truncate_mcp_json,
)
from biologix_ai.oauth_provider import (
    OAUTH_SCOPE,
    BiologixOAuthProvider,
    OAuthApprovalError,
)
from biologix_ai.protocol_gate import (
    EXPORT_TOOL,
    FIRST_CONTACT_DIRECTIVE,
    REMOTE_PROTOCOL_TOOLS,
    REMOTE_TOOL_STEPS,
    ProtocolGate,
    install_protocol_gate,
)


def _normalize_psmiles_list_for_eval(psmiles_list: Union[str, List[Any], None]) -> List[str]:
    """
    Build a list of PSMILES strings from MCP arguments.

    Some clients send a comma-separated string (schema-native); others send a JSON array of
    strings. A few send a single string that is itself a JSON array. All are accepted so tool
    validation does not abort before the handler runs.
    """
    if psmiles_list is None:
        return []
    if isinstance(psmiles_list, list):
        out: List[str] = []
        for p in psmiles_list:
            if p is None:
                continue
            s = str(p).strip().strip('"').strip("'")
            if s:
                out.append(s)
        return out

    s = str(psmiles_list).strip()
    if not s:
        return []
    if s.startswith("["):
        try:
            parsed = json.loads(s)
            if isinstance(parsed, list):
                return [
                    str(x).strip().strip('"').strip("'")
                    for x in parsed
                    if str(x).strip()
                ]
        except json.JSONDecodeError:
            pass
    return [p.strip().strip('"').strip("'") for p in s.split(",") if p.strip()]


def _coerce_bool_flag(value: Any, default: bool = True) -> bool:
    """Accept bool or common string/int shapes from MCP clients."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("0", "false", "no", "off", ""):
            return False
        if v in ("1", "true", "yes", "on"):
            return True
    return default


def _coerce_single_psmiles_string(value: Union[str, List[Any], None]) -> str:
    """
    Normalize MCP ``psmiles`` for ``validate_psmiles`` (one repeat unit).

    Hosts sometimes send a JSON array with one element or mangle quoting; this
    avoids schema/type failures and empty tool results.
    """
    if value is None:
        return ""
    if isinstance(value, list):
        if not value:
            return ""
        return str(value[0]).strip().strip('"').strip("'")
    s = str(value).strip()
    if s.startswith("[") and "[*]" in s:
        try:
            parsed = json.loads(s)
            if isinstance(parsed, list) and len(parsed) == 1:
                return str(parsed[0]).strip()
        except json.JSONDecodeError:
            pass
    return s


def _abort_install_json(error: str, *, extra: Optional[dict] = None) -> str:
    """Structured failure when a required stack component is missing."""
    payload: dict = {
        "error": error,
        "abort": True,
        "fix": "./install",
    }
    if extra:
        payload.update(extra)
    return json.dumps(payload, indent=2)


LOCAL_MCP_INSTRUCTIONS = (
    "Biologics stabilisation: resolve_biologic_target, start_biologics_session, "
    "run_biologics_discovery; prepare_retrosynthesis, submit_retro_extractions, "
    "plan_retrosynthesis, assemble_retrosynthesis_report, check_monomer_admet, "
    "check_monomers_batch, compile_results; ADMET and literature; PSMILES tools; "
    "OpenMM; discovery world; transcripts. Call tools one at a time. If any MCP "
    "tool times out, follow .opencode/MCP_CLI_FALLBACK.md for the rest of the session."
)

HEALTH_PATH = "/healthz"
DOWNLOAD_ROUTE = "/downloads"

TOOL_FAILURE_HINT = (
    "Report this exact error and the last completed stage to the user. Do not substitute "
    "an estimate or a local command for the failed result."
)

def load_remote_mcp_instructions(root: Optional[Path] = None) -> str:
    """Return the discovery protocol (``biologix_ai/protocol/PROTOCOL.md``).

    The repo-root CLAUDE.md is the developer guide; the protocol ships inside the
    package so every client and every install gets the same text. *root* is
    accepted for backward compatibility and ignored.
    """
    return load_protocol()


def mcp_profile(environment: Mapping[str, str] = os.environ) -> str:
    """``protocol`` (gated discovery surface) or ``full`` (every tool, ungated)."""
    value = environment.get("BIOLOGIX_MCP_PROFILE", "protocol").strip().lower() or "protocol"
    if value not in ("protocol", "full"):
        raise ValueError("BIOLOGIX_MCP_PROFILE must be 'protocol' or 'full'")
    return value


class BearerTokenAuth:
    """ASGI middleware enforcing a single server-side bearer token."""

    def __init__(self, app: Any, token: str) -> None:
        clean_token = token.strip()
        if not clean_token:
            raise RuntimeError("BIOLOGIX_MCP_TOKEN must be configured for HTTP transport")
        self._app = app
        self._expected_header = f"Bearer {clean_token}".encode("utf-8")

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        path = str(scope.get("path", ""))
        signed_download = path.startswith(DOWNLOAD_ROUTE + "/")
        if scope.get("type") == "http" and path != HEALTH_PATH and not signed_download:
            headers = dict(scope.get("headers", []))
            supplied_header = headers.get(b"authorization", b"")
            if not hmac.compare_digest(supplied_header, self._expected_header):
                response = PlainTextResponse(
                    "Unauthorized",
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return
        await self._app(scope, receive, send)


def selected_transport(environment: Mapping[str, str]) -> str:
    """Return the configured MCP transport, defaulting to local stdio."""
    raw_transport = environment.get("BIOLOGIX_MCP_TRANSPORT", "stdio")
    transport = raw_transport.strip().lower()
    if transport == "stdio":
        return "stdio"
    if transport in {"http", "streamable-http"}:
        return "http"
    raise ValueError(
        "BIOLOGIX_MCP_TRANSPORT must be 'stdio', 'http', or 'streamable-http'"
    )


def http_bind_address(environment: Mapping[str, str]) -> tuple[str, int]:
    """Return the HTTP bind host and validated TCP port."""
    host = environment.get("BIOLOGIX_MCP_HOST", "0.0.0.0").strip() or "0.0.0.0"
    raw_port = environment.get("BIOLOGIX_MCP_PORT", "8000").strip()
    try:
        port = int(raw_port)
    except ValueError as error:
        raise ValueError("BIOLOGIX_MCP_PORT must be an integer") from error
    if not 1 <= port <= 65535:
        raise ValueError("BIOLOGIX_MCP_PORT must be between 1 and 65535")
    return host, port


def oauth_runtime_from_environment(
    environment: Mapping[str, str],
) -> tuple[BiologixOAuthProvider | None, AuthSettings | None]:
    """Build the production OAuth provider and MCP auth settings when configured."""
    if selected_transport(environment) != "http":
        return None, None
    issuer_url = environment.get("BIOLOGIX_OAUTH_ISSUER_URL", "").strip().rstrip("/")
    resource_url = environment.get("BIOLOGIX_MCP_RESOURCE_URL", "").strip()
    if not issuer_url and not resource_url:
        return None, None
    required = {
        "BIOLOGIX_OAUTH_ISSUER_URL": issuer_url,
        "BIOLOGIX_MCP_RESOURCE_URL": resource_url,
        "BIOLOGIX_OAUTH_APPROVAL_TOKEN": environment.get(
            "BIOLOGIX_OAUTH_APPROVAL_TOKEN", ""
        ).strip(),
        "BIOLOGIX_OAUTH_STORAGE_KEY": environment.get(
            "BIOLOGIX_OAUTH_STORAGE_KEY", ""
        ).strip(),
        "BIOLOGIX_MCP_TOKEN": environment.get("BIOLOGIX_MCP_TOKEN", "").strip(),
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        raise RuntimeError(
            "OAuth HTTP transport is missing required settings: "
            + ", ".join(sorted(missing))
        )
    store_path = Path(
        environment.get(
            "BIOLOGIX_OAUTH_STORE_PATH",
            "/app/runs/.oauth/state.enc",
        )
    )
    provider = BiologixOAuthProvider(
        issuer_url=issuer_url,
        resource_url=resource_url,
        storage_path=store_path,
        approval_token=required["BIOLOGIX_OAUTH_APPROVAL_TOKEN"],
        storage_key=required["BIOLOGIX_OAUTH_STORAGE_KEY"],
        legacy_bearer_token=required["BIOLOGIX_MCP_TOKEN"],
    )
    settings = AuthSettings(
        issuer_url=issuer_url,
        resource_server_url=resource_url,
        client_registration_options=ClientRegistrationOptions(
            enabled=True,
            client_secret_expiry_seconds=30 * 24 * 3_600,
            valid_scopes=[OAUTH_SCOPE],
            default_scopes=[OAUTH_SCOPE],
        ),
        revocation_options=RevocationOptions(enabled=True),
        required_scopes=[OAUTH_SCOPE],
        validate_token_resource=True,
    )
    return provider, settings


oauth_provider, oauth_settings = oauth_runtime_from_environment(os.environ)

mcp = FastMCP(
    "biologics-ai",
    instructions=LOCAL_MCP_INSTRUCTIONS,
    auth=oauth_settings,
    auth_server_provider=oauth_provider,
    # A secret bearer token protects the public endpoint. Host validation is
    # disabled because Modal assigns the HTTPS hostname only at deployment.
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=False,
    ),
)


APPROVAL_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; "
        "form-action 'self' https:; frame-ancestors 'none'; base-uri 'none'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


def _approval_html(
    request_id: str,
    context: Mapping[str, str],
    error: str = "",
) -> str:
    """Render the local OAuth approval form without embedding any credential."""
    error_markup = (
        f'<p class="error">{html.escape(error)}</p>' if error else ""
    )
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Authorize Biologix</title>
  <style>
    body {{ font: 16px system-ui, sans-serif; max-width: 38rem; margin: 4rem auto;
            padding: 0 1.5rem; background: #fff; color: #17212b;
            color-scheme: light; }}
    form {{ display: grid; gap: 1rem; }}
    input, button {{ font: inherit; padding: .75rem; background: #fff; color: #17212b; }}
    .actions {{ display: flex; gap: .75rem; }}
    .error {{ color: #a11; }}
    code {{ overflow-wrap: anywhere; }}
  </style>
</head>
<body>
  <h1>Authorize Biologix</h1>
  <p><strong>{html.escape(context["client_name"])}</strong> requests
     <code>{html.escape(context["scope"])}</code> access.</p>
  <p>After approval, you will return to
     <code>{html.escape(context["redirect_uri"])}</code>.</p>
  {error_markup}
  <form method="post" action="/oauth/approve">
    <input type="hidden" name="request_id" value="{html.escape(request_id)}">
    <label>Biologix access token
      <input type="password" name="access_token" required autocomplete="current-password">
    </label>
    <div class="actions">
      <button type="submit" name="action" value="approve">Approve</button>
      <button type="submit" name="action" value="deny">Deny</button>
    </div>
  </form>
</body>
</html>"""


def _continuation_html(redirect_url: str, approved: bool) -> str:
    """Show the OAuth result and continue with a normal browser navigation."""
    safe_url = html.escape(redirect_url, quote=True)
    heading = "Approved" if approved else "Access denied"
    detail = (
        "Returning to Claude."
        if approved
        else "Returning to Claude without granting access."
    )
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="refresh" content="0;url={safe_url}">
  <title>{heading}</title>
  <style>
    body {{ font: 16px system-ui, sans-serif; max-width: 38rem; margin: 4rem auto;
            padding: 0 1.5rem; background: #fff; color: #17212b;
            color-scheme: light; }}
    a {{ color: #17212b; }}
  </style>
</head>
<body>
  <h1>{heading}</h1>
  <p>{detail}</p>
  <p><a href="{safe_url}">Continue</a></p>
</body>
</html>"""


def _advertise_public_oauth_clients() -> None:
    """Tell ChatGPT that PKCE public clients are accepted.

    The MCP SDK metadata lists only confidential clients. ChatGPT refuses to
    finish connector setup unless ``none`` is advertised.
    """
    import mcp.server.auth.routes as auth_routes

    if getattr(auth_routes.build_metadata, "_biologix_public_clients", False):
        return
    original_build_metadata = auth_routes.build_metadata

    def build_metadata(*args: Any, **kwargs: Any) -> Any:
        metadata = original_build_metadata(*args, **kwargs)
        methods = list(metadata.token_endpoint_auth_methods_supported or [])
        if "none" not in methods:
            methods.insert(0, "none")
        metadata.token_endpoint_auth_methods_supported = methods
        revocation_methods = list(metadata.revocation_endpoint_auth_methods_supported or [])
        if revocation_methods and "none" not in revocation_methods:
            revocation_methods.insert(0, "none")
            metadata.revocation_endpoint_auth_methods_supported = revocation_methods
        return metadata

    build_metadata._biologix_public_clients = True  # type: ignore[attr-defined]
    auth_routes.build_metadata = build_metadata


if oauth_provider is not None:
    _advertise_public_oauth_clients()

    @mcp.custom_route("/.well-known/oauth-protected-resource", methods=["GET", "OPTIONS"])
    async def chatgpt_protected_resource_metadata(_request: Request) -> JSONResponse:
        """Serve the root metadata document ChatGPT requests during connector setup."""
        issuer = str(oauth_settings.issuer_url) if oauth_settings is not None else ""
        resource = str(oauth_settings.resource_server_url) if oauth_settings is not None else ""
        return JSONResponse(
            {
                "resource": resource,
                "authorization_servers": [issuer],
                "scopes_supported": [OAUTH_SCOPE],
                "bearer_methods_supported": ["header"],
            }
        )

    @mcp.custom_route("/oauth/approve", methods=["GET", "POST"])
    async def oauth_approval(request: Request) -> HTMLResponse | RedirectResponse:
        """Display and complete the Biologix owner approval step."""
        if request.method == "GET":
            request_id = request.query_params.get("request_id", "")
            context = await oauth_provider.get_pending_approval(request_id)
            if context is None:
                return HTMLResponse(
                    "Approval request not found or expired. Return to Claude and choose Connect again.",
                    status_code=404,
                    headers=APPROVAL_HEADERS,
                )
            return HTMLResponse(
                _approval_html(request_id, context),
                headers=APPROVAL_HEADERS,
            )

        form = await request.form()
        request_id = str(form.get("request_id", ""))
        supplied_token = str(form.get("access_token", ""))
        approved = form.get("action") == "approve"
        context = await oauth_provider.get_pending_approval(request_id)
        if context is None:
            return HTMLResponse(
                "Approval request not found or expired. Return to Claude and choose Connect again.",
                status_code=404,
                headers=APPROVAL_HEADERS,
            )
        try:
            redirect_url = await oauth_provider.approve_authorization(
                request_id=request_id,
                supplied_token=supplied_token,
                approved=approved,
            )
        except OAuthApprovalError as error:
            return HTMLResponse(
                _approval_html(request_id, context, str(error)),
                status_code=401,
                headers=APPROVAL_HEADERS,
            )
        return HTMLResponse(
            _continuation_html(redirect_url, approved),
            status_code=200,
            headers=APPROVAL_HEADERS,
        )


_INLINE_DOWNLOAD_SUFFIXES = {".png", ".jpg", ".jpeg", ".pdf"}


def runs_root() -> Path:
    """Where session folders live; downloads never leave it."""
    return Path(ROOT) / "runs"


@mcp.custom_route(DOWNLOAD_ROUTE + "/{token}/{filename}", methods=["GET"])
async def download_session_file(request: Request) -> Any:
    """Serve one file named by a signed, unexpired link from ``export_session_outputs``."""
    from biologix_ai.session_export import resolve_download

    target = resolve_download(request.path_params["token"], runs_root())
    if target is None:
        return PlainTextResponse(
            "This download link is invalid or has expired. Ask the agent to package the "
            "session again.",
            status_code=404,
        )
    disposition = "inline" if target.suffix.lower() in _INLINE_DOWNLOAD_SUFFIXES else "attachment"
    return FileResponse(
        target,
        filename=target.name,
        content_disposition_type=disposition,
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


protocol_gate = ProtocolGate()


@mcp.custom_route(HEALTH_PATH, methods=["GET"])
async def healthz(_request: Request) -> JSONResponse:
    """Unauthenticated liveness probe. Reports no session data."""
    from biologix_ai.simulation.openmm_compat import openmm_available, packmol_available

    return JSONResponse(
        {
            "ok": True,
            "service": "biologix-mcp",
            "openmm": openmm_available(),
            "packmol": packmol_available(),
        }
    )


# MCP tool annotations for the protocol surface. ChatGPT and Claude use
# readOnlyHint to decide whether a call needs user approval; nothing here
# deletes user data, and literature/structure tools reach the open web.
_READ_ONLY_TOOLS = {
    "resolve_biologic_target",
    "validate_psmiles",
    "check_monomers_batch",
    "check_excipient_compliance",
    AWAIT_TOOL,
    "biologix_runtime_status",
}
_OPEN_WORLD_TOOLS = {
    "resolve_biologic_target",
    "start_biologics_session",
    "mine_literature",
    "validate_psmiles",
    "prepare_retrosynthesis",
    "screen_candidate_library",
}
_TOOL_TITLES = {
    "begin_biologix_discovery": "Start Biologix discovery",
    "resolve_biologic_target": "Resolve biologic structure",
    "start_biologics_session": "Start discovery session",
    "mine_literature": "Mine literature",
    "validate_psmiles": "Validate PSMILES",
    "screen_candidate_library": "Screen candidates (ADMET, compliance, MD readiness)",
    "openmm_evaluate_psmiles": "OpenMM encapsulation screen",
    "save_pipeline_stage": "Save pipeline stage",
    "prepare_retrosynthesis": "Prepare retrosynthesis",
    "submit_retro_extractions": "Submit reaction extractions",
    "diagnose_retro_extractions": "Diagnose reaction extractions",
    "register_retro_precursors": "Register precursors",
    "plan_retrosynthesis": "Plan retrosynthesis",
    "check_monomers_batch": "Check route monomers",
    "check_excipient_compliance": "Check excipient compliance",
    "assemble_retrosynthesis_report": "Assemble retrosynthesis report",
    "save_discovery_state": "Save discovery state",
    "write_discovery_summary_report": "Write summary report",
    "compile_discovery_markdown_to_pdf": "Compile report PDF",
    "save_funnel_context": "Save funnel context",
    "save_session_transcript": "Save session transcript",
    "mutate_psmiles": "Mutate PSMILES",
    AWAIT_TOOL: "Wait for a running Biologix job",
    "biologix_runtime_status": "Biologix runtime status",
    EXPORT_TOOL: "Download session outputs",
}


def portable_schema(schema: Any) -> Any:
    """Rewrite a tool input schema into the subset every client accepts.

    Gemini-based clients (Antigravity) and some Grok paths reject ``anyOf``,
    ``oneOf``, ``$ref`` and ``$defs``. Only the advertised schema changes:
    FastMCP still validates with the original model, so a client that sends a
    JSON array where a comma-separated string is advertised is still accepted.
    """
    defs = schema.get("$defs", {}) if isinstance(schema, dict) else {}

    def simplify(node: Any) -> Any:
        if isinstance(node, list):
            return [simplify(item) for item in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            target = defs.get(str(node["$ref"]).rsplit("/", 1)[-1], {})
            merged = {**target, **{k: v for k, v in node.items() if k != "$ref"}}
            return simplify(merged)
        variants = node.get("anyOf") or node.get("oneOf")
        if variants:
            options = [v for v in variants if not (isinstance(v, dict) and v.get("type") == "null")]
            types = {v.get("type") for v in options if isinstance(v, dict)}
            # "string or list of strings" is advertised as the comma-separated string.
            prefer = "string" if {"string", "array"} <= types else None
            chosen = next(
                (v for v in options if isinstance(v, dict) and prefer and v.get("type") == prefer),
                options[0] if options else {"type": "string"},
            )
            rest = {k: v for k, v in node.items() if k not in ("anyOf", "oneOf")}
            if rest.get("default") is None:
                rest.pop("default", None)
            return simplify({**chosen, **rest})
        return {k: simplify(v) for k, v in node.items() if k != "$defs"}

    return simplify(schema)


def _configure_protocol_surface(server: FastMCP) -> None:
    """Titles, annotations, and portable schemas for every exposed tool."""
    from mcp.types import ToolAnnotations

    for name, tool in server._tool_manager._tools.items():
        tool.title = _TOOL_TITLES.get(name, tool.title)
        tool.annotations = ToolAnnotations(
            title=_TOOL_TITLES.get(name),
            readOnlyHint=name in _READ_ONLY_TOOLS,
            destructiveHint=False,
            idempotentHint=name in _READ_ONLY_TOOLS,
            openWorldHint=name in _OPEN_WORLD_TOOLS,
        )
        tool.parameters = portable_schema(tool.parameters)


def install_protocol_profile(server: FastMCP) -> None:
    """The discovery surface used over HTTP and by default over stdio.

    Order matters: the gate runs innermost, then the per-client lock, then the
    job runner that moves the call off the event loop.
    """
    load_remote_mcp_instructions()
    server._mcp_server.instructions = FIRST_CONTACT_DIRECTIVE
    _restrict_to_protocol_tools(server)
    _configure_protocol_surface(server)
    install_protocol_gate(server, protocol_gate)
    install_stdio_guards(server)
    install_job_runner(server)


def _restrict_to_protocol_tools(server: FastMCP) -> None:
    """Expose only the CLAUDE.md protocol tools, bootstrap first, each labelled with its step.

    Remote clients pick tools from names and descriptions alone, so side
    searches and autonomous runners are removed rather than left to compete.
    """
    tools = server._tool_manager._tools
    missing = [name for name in REMOTE_PROTOCOL_TOOLS if name not in tools]
    if missing:
        raise RuntimeError("Remote protocol tools are not registered: " + ", ".join(missing))
    for name in list(tools):
        if name not in REMOTE_PROTOCOL_TOOLS:
            server.remove_tool(name)
    ordered = {name: tools[name] for name in REMOTE_PROTOCOL_TOOLS}
    tools.clear()
    tools.update(ordered)
    for name, tool in tools.items():
        prefix = REMOTE_TOOL_STEPS[name]
        description = tool.description or ""
        if not description.startswith(prefix):
            tool.description = f"{prefix}\n\n{description}".strip()


def create_http_app(token: Optional[str] = None) -> Any:
    """Create the authenticated Streamable HTTP ASGI application.

    Remote clients get a 512-character first-contact directive, only the
    protocol tools, and the protocol gate. The gate is installed before the
    serialization guard so the guard's lock also covers stage updates.
    """
    configured_token = token if token is not None else os.environ.get("BIOLOGIX_MCP_TOKEN", "")
    if not configured_token.strip():
        raise RuntimeError("BIOLOGIX_MCP_TOKEN must be configured for HTTP transport")
    install_protocol_profile(mcp)
    if oauth_provider is not None:
        oauth_provider.cleanup_expired()
        return mcp.streamable_http_app()
    return BearerTokenAuth(mcp.streamable_http_app(), configured_token)


# --- PaperQA2 helpers (optional; paper-qa may not be installed) ---
def _paper_qa_available():
    try:
        import paperqa
        return True
    except ImportError:
        return False


def _paper_qa_settings():
    from biologix_ai.paper_qa_config import get_paper_qa_settings
    return get_paper_qa_settings()


def _paper_qa_index_status():
    """Check index status. Returns dict with ready, message, etc."""
    if not _paper_qa_available():
        return {"ready": False, "message": "paper-qa not installed. pip install paper-qa"}
    try:
        from pathlib import Path
        settings = _paper_qa_settings()
        paper_dir = Path(settings.agent.index.paper_directory)
        if not paper_dir.is_dir():
            return {"ready": False, "message": f"Paper dir not found: {paper_dir}"}
        total = sum(1 for f in paper_dir.rglob("*") if f.suffix.lower() == ".pdf")
        if total == 0:
            return {"ready": False, "message": f"No PDFs in {paper_dir}. Add papers and run index_papers."}
        # Check for built index (paper-qa stores in index_directory / get_index_name())
        index_dir = Path(settings.agent.index.index_directory)
        index_name = settings.get_index_name()
        manifest_path = index_dir / index_name / "files.zip"
        if not manifest_path.exists():
            return {"ready": total <= 10, "message": f"0/{total} indexed. Run index_papers first."}
        try:
            import pickle
            import zlib
            manifest = pickle.loads(zlib.decompress(manifest_path.read_bytes()))
            errored = sum(1 for v in manifest.values() if v == "ERROR")
            indexed = len(manifest) - errored
            unindexed = max(0, total - len(manifest))
            ready = unindexed <= 10 and errored == 0
            msg = f"{indexed}/{total} indexed"
            if errored:
                msg += f", {errored} errors"
            if unindexed:
                msg += f", {unindexed} unindexed"
            return {"ready": ready, "message": msg}
        except Exception:
            return {"ready": False, "message": f"Index may be incomplete. Try running index_papers."}
    except Exception as e:
        return {"ready": False, "message": str(e)}


@mcp.tool()
def mine_literature(
    query: str = "",
    max_candidates: int = 15,
    iteration: int = 1,
    top_candidates: str = "",
    stability_mechanisms: str = "",
    limitations: str = "",
    use_paper_qa: bool = True,
    run_dir: str = "",
) -> str:
    """
    Literature: **Asta MCP** when ASTA_API_KEY is set (server-side); else Semantic Scholar REST.
    Optional PaperQA2 if indexed. The digest is evidence for the candidates, not the iteration
    result: write a PSMILES for each literature-supported candidate and continue with
    validate_psmiles, screening, OpenMM, and retrosynthesis in the same iteration.

    For iteration 2+, pass feedback from the previous iteration:
      top_candidates: comma-separated high performers (e.g. "chitosan,PEG")
      stability_mechanisms: comma-separated mechanisms (e.g. "hydrogen bonding,hydrophobic")
      limitations: comma-separated problems to avoid (e.g. "high_crystallinity")
    use_paper_qa: if True and papers are indexed, appends PaperQA2 synthesis to results.
    query: defaults to polymer excipient stabilization of the session's biologic.
    run_dir: the session; the digest and candidates are saved there.
    """
    session = _optional_session_dir(run_dir) or session_dir_from_env(Path(ROOT))
    biologic = _session_biologic_name(session) or "biologic"
    query = (query or "").strip() or (
        f"{biologic} polymer excipient stabilization formulation delivery"
    )

    def _run() -> Dict[str, Any]:
        out: List[str] = []
        if use_paper_qa and _paper_qa_available():
            status = _paper_qa_index_status()
            if status.get("ready"):
                try:
                    import asyncio
                    from paperqa import agent_query

                    pqa_query = (
                        f"What polymer materials and stabilization mechanisms are effective for "
                        f"{biologic} formulation and delivery? Query focus: {query}"
                    )
                    if top_candidates or stability_mechanisms:
                        pqa_query += (
                            f". Prior high performers: {top_candidates or 'none'}. "
                            f"Mechanisms: {stability_mechanisms or 'none'}."
                        )
                    settings = _paper_qa_settings()
                    response = asyncio.run(agent_query(query=pqa_query, settings=settings))
                    if response.session.formatted_answer:
                        out.append("--- PaperQA2 synthesis (from your indexed PDFs) ---")
                        out.append(response.session.formatted_answer)
                        out.append("")
                except Exception as e:
                    out.append(f"(PaperQA2 skipped: {e})")
                    out.append("")
            elif status.get("message"):
                out.append(f"(PaperQA2: {status['message']})")
                out.append("")

        from biologix_ai.literature.literature_scholar_only import (
            format_mine_literature_text,
            run_scholar_mine,
        )

        mine_dir = session
        top = [s.strip() for s in top_candidates.split(",") if s.strip()] or None
        mechs = [s.strip() for s in stability_mechanisms.split(",") if s.strip()] or None
        lims = [s.strip() for s in limitations.split(",") if s.strip()] or None
        asta_key = os.environ.get("ASTA_API_KEY")
        if asta_key:
            from biologix_ai.literature.literature_scholar_only import run_asta_mine

            results = run_asta_mine(
                asta_api_key=asta_key,
                base_query=query,
                iteration=iteration,
                top_candidates=top,
                stability_mechanisms=mechs,
                limitations=lims,
                run_dir=mine_dir,
                num_candidates=max_candidates,
            )
        else:
            results = run_scholar_mine(
                api_key=os.environ.get("SEMANTIC_SCHOLAR_API_KEY"),
                base_query=query,
                iteration=iteration,
                top_candidates=top,
                stability_mechanisms=mechs,
                limitations=lims,
                run_dir=mine_dir,
                num_candidates=max_candidates,
            )
        out.append(format_mine_literature_text(results))
        return {"ok": True, "text": "\n".join(out)}

    payload = run_guarded_tool(
        "mine_literature",
        session,
        _run,
        stage="mine_literature",
        timeout_s=mcp_mine_timeout_s(),
        failure_hint=TOOL_FAILURE_HINT,
    )
    if payload.get("ok") and "text" in payload:
        return str(payload["text"])
    err = payload.get("error", "mine_literature failed")
    return f"Error: {err}" if payload.get("stage") == "timeout" else json.dumps(payload, indent=2, default=str)


@mcp.tool()
async def paper_qa(question: str) -> str:
    """
    Deep synthesis across indexed PDFs with citations (PaperQA2 RAG).
    Ask a question; get an answer from your papers/ directory with inline citations.
    Best for: mechanisms, material comparisons, literature-backed validation.
    If index incomplete, run index_papers first. Can take 30–90 seconds.
    """
    if not _paper_qa_available():
        return "paper-qa not installed. pip install paper-qa"
    status = _paper_qa_index_status()
    if not status.get("ready"):
        return f"Index incomplete: {status.get('message', 'Run index_papers first.')}"
    try:
        from paperqa import agent_query
        settings = _paper_qa_settings()
        response = await agent_query(query=question, settings=settings)
        return response.session.formatted_answer or f"PaperQA could not answer (status: {response.status})"
    except Exception as e:
        return f"PaperQA error: {e}"


@mcp.tool()
def paper_qa_index_status() -> str:
    """Check PaperQA2 index status (indexed/unindexed counts). Run index_papers to build."""
    status = _paper_qa_index_status()
    return status.get("message", str(status))


@mcp.tool()
def index_papers() -> str:
    """Build PaperQA2 search index over papers in papers/. Run once before using paper_qa. May take minutes for many PDFs."""
    if not _paper_qa_available():
        return "paper-qa not installed. pip install paper-qa"

    def _run() -> Dict[str, Any]:
        from biologix_ai.paper_qa_config import build_index

        message = build_index()
        return {"ok": True, "text": message}

    payload = run_guarded_tool(
        "index_papers",
        None,
        _run,
        stage="index_papers",
        timeout_s=mcp_index_timeout_s(),
        failure_hint=TOOL_FAILURE_HINT,
    )
    if payload.get("ok") and "text" in payload:
        return str(payload["text"])
    if payload.get("stage") == "timeout":
        return f"Index error: {payload.get('error', 'timeout')}"
    return f"Index error: {payload.get('error', 'unknown')}"


@mcp.tool()
def lookup_material(material_name: str, max_results: int = 5) -> str:
    """
    Quick lookup for polymer/structure info when translating material names to PSMILES.
    Searches PubMed (API-free) for papers about the material's repeat unit, SMILES, or structure.
    Use when unsure about a material's PSMILES; then validate_psmiles your translation.
    """
    if not material_name or not material_name.strip():
        return "Error: provide a material name (e.g. chitosan, PLGA, PEG)."
    if not requests:
        return "Error: requests library required for lookup."
    query = f"{material_name.strip()} polymer repeat unit SMILES structure"
    try:
        base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
        params = {
            "term": query,
            "db": "pubmed",
            "retmax": min(max_results, 10),
            "retmode": "json",
            "tool": "biologix-ai",
            "email": "research@example.com",
        }
        time.sleep(0.35)
        r = requests.get(f"{base}/esearch.fcgi", params=params, timeout=15)
        r.raise_for_status()
        ids = r.json().get("esearchresult", {}).get("idlist", [])
        if not ids:
            return f"No PubMed hits for '{material_name}'. Try a different query or use your chemistry knowledge."
        params2 = {"id": ",".join(ids), "db": "pubmed", "rettype": "xml", "tool": "biologix-ai", "email": "research@example.com"}
        time.sleep(0.35)
        r2 = requests.get(f"{base}/efetch.fcgi", params=params2, timeout=15)
        if r2.status_code != 200 or not r2.text.strip():
            return "Could not fetch abstracts."
        root = ET.fromstring(r2.content)
        lines = [f"PubMed lookup for '{material_name}' (query: {query})", ""]
        for art in root.findall(".//PubmedArticle")[:max_results]:
            title_el = art.find(".//ArticleTitle")
            abs_el = art.find(".//AbstractText")
            title = (title_el.text or "") if title_el is not None else ""
            abstract = (abs_el.text or "") if abs_el is not None else ""
            lines.append(f"Title: {title[:100]}...")
            lines.append(f"Abstract: {abstract[:500]}..." if len(abstract) > 500 else f"Abstract: {abstract}")
            lines.append("")
        return "\n".join(lines).strip()
    except Exception as e:
        return f"Lookup error: {e}"


@mcp.tool()
def validate_psmiles(
    ctx: Context,
    psmiles: Union[str, List[Any]],
    material_name: str = "",
    crosscheck_web: bool = False,
) -> str:
    """
    Validate, annotate functional groups, and check name-structure consistency of a PSMILES.

    **Always returned:** ``valid``, ``canonical`` (when valid), and ``functional_groups``
    (RDKit SMARTS-based counts of carboxylic_acid, ester, ether, amine, amide, hydroxyl,
    aldehyde, ketone, aromatic, etc.).

    **When ``material_name`` is set:** ``name_consistency`` checks whether the name's
    implied chemistry (e.g. "acid" expects carboxylic_acid or ester) matches the actual
    functional groups. ``pubchem_lookup`` queries PubChem (cached per monomer in-process,
    bounded HTTP timeouts) for the monomer SMILES and Tanimoto similarity vs the repeat
    unit. If ``name_consistency.consistent`` is false, **fix the PSMILES before evaluating**.

    **When ``crosscheck_web`` is also true:** adds ``name_crosscheck`` with DuckDuckGo
    snippets (heuristic aid for manual comparison).
    """
    session = session_dir_from_env(Path(ROOT))

    def _run() -> Dict[str, Any]:
        from biologix_ai.material_mappings import (
            annotate_functional_groups,
            check_name_structure_consistency,
            lookup_monomer_pubchem,
            pubchem_timeout_s,
            validate_psmiles as _validate,
        )
        from biologix_ai.services import novelty_record

        reporter = McpProgressReporter(
            ctx,
            tool="validate_psmiles",
            session_dir=session,
        )
        reporter.heartbeat("validating PSMILES", stage="validate", force=True)

        psm = _coerce_single_psmiles_string(psmiles)
        out = dict(_validate(psm))

        fg = annotate_functional_groups(psm)
        if fg.get("ok"):
            out["functional_groups"] = fg["groups"]
        else:
            out["functional_groups_error"] = fg.get("error", "unknown")

        name = (material_name or "").strip()
        if name:
            out["name_consistency"] = check_name_structure_consistency(name, psm)
            try:
                out["pubchem_lookup"] = lookup_monomer_pubchem(
                    name, psm, timeout=pubchem_timeout_s()
                )
            except Exception as e:
                out["pubchem_lookup"] = {"ok": False, "error": str(e)}
            # Keep the evidence so the report can state it; the lookup is not repeated.
            # Report whether it was stored: when this failed silently the report simply
            # had no prior-art line and nothing said why.
            out["prior_art_recorded"] = bool(
                novelty_record.save(session, psm, name, out["pubchem_lookup"])
            )

        if crosscheck_web and name:
            reporter.heartbeat("web crosscheck", stage="crosscheck_web")
            q = f"{name} polymer repeat unit SMILES structure"
            raw = _ddg_text_results(q, max_results=5)
            snippets = []
            for r in raw:
                snippets.append(
                    {
                        "title": (r.get("title") or "")[:120],
                        "snippet": (r.get("body") or r.get("snippet", ""))[:500],
                        "url": r.get("href") or r.get("link", ""),
                    }
                )
            out["name_crosscheck"] = {
                "material_name": name,
                "query": q,
                "snippets": snippets,
                "disclaimer": (
                    "Web snippets are for human/agent review only. They do not prove the PSMILES "
                    "matches the material name; compare chemistry carefully."
                ),
                "psmiles_submitted": psm.strip()[:200],
            }
        elif crosscheck_web and not name:
            out["name_crosscheck"] = {
                "error": "crosscheck_web requires a non-empty material_name",
            }
        return {"ok": True, **out}

    if crosscheck_web:
        payload = run_guarded_tool(
            "validate_psmiles",
            session,
            _run,
            stage="validate_crosscheck",
        )
        return json.dumps(truncate_mcp_json(payload), indent=2, default=str)

    try:
        from biologix_ai.material_mappings import (
            annotate_functional_groups,
            check_name_structure_consistency,
            lookup_monomer_pubchem,
            pubchem_timeout_s,
            validate_psmiles as _validate,
        )

        psm = _coerce_single_psmiles_string(psmiles)
        out = dict(_validate(psm))

        fg = annotate_functional_groups(psm)
        if fg.get("ok"):
            out["functional_groups"] = fg["groups"]
        else:
            out["functional_groups_error"] = fg.get("error", "unknown")

        name = (material_name or "").strip()
        if name:
            out["name_consistency"] = check_name_structure_consistency(name, psm)
            try:
                out["pubchem_lookup"] = lookup_monomer_pubchem(
                    name, psm, timeout=pubchem_timeout_s()
                )
            except Exception as e:
                out["pubchem_lookup"] = {"ok": False, "error": str(e)}

        return json.dumps(out, indent=2)
    except Exception as e:
        return json.dumps({"valid": False, "error": str(e)})


@mcp.tool()
def openmm_evaluate_psmiles(
    ctx: Context,
    psmiles_list: Union[str, List[Any]] = "",
    verbose: Union[bool, str, int] = False,
    run_dir: str = "",
    artifacts_dir: str = "",
    max_workers: int = 0,
    response_format: str = "concise",
    compute: str = "",
) -> str:
    """
    OpenMM encapsulation screen: the session's biologic (AMBER14SB, prepared by
    resolve_biologic_target) plus polymer oligomer chains (GAFF, Gasteiger charges)
    packed by Packmol, energy-minimized, optional short NPT, then the protein-polymer
    interaction energy. A screening calculation, not production MD.

    **psmiles_list:** one PSMILES per call in the discovery protocol (a comma-separated
    string or a JSON array is accepted).

    **compute:** ``"cpu"`` or ``"gpu"``; empty uses the deployment default
    (``BIOLOGIX_DEFAULT_COMPUTE``). On the Modal deployment each choice runs on its own
    worker (GPU: CUDA, mixed precision). A GPU request never falls back to CPU silently.
    Large targets (a full IgG) should use ``gpu``; next_arguments says so.

    **Target:** read from ``<run_dir>/structures/biologic_target.json``; without a
    session the bundled insulin (4F1C chains A+B) is used. The Packmol box is enlarged
    to fit the protein when needed (``box_enlarged`` in the outcome).

    **response_format:** ``"concise"`` (default) returns energies and per-candidate
    ``candidate_outcomes``; ``"full"`` adds ``evaluation_progress`` and the structure
    artifact paths (PDB, PNG) under ``<run_dir>/structures/``.

    **candidate_outcomes** always lists status, interaction energy or the verbatim failure
    reason (Packmol, force field, timeout), and the ``openmm_platform`` that ran it.

    **max_workers:** parallel candidates in one call; 0 reads ``BIOLOGIX_AI_EVAL_MAX_WORKERS``.
    """
    session = _optional_session_dir(run_dir) or session_dir_from_env(Path(ROOT))
    from biologix_ai import compute as compute_backend
    from biologix_ai.simulation.md_simulator import _candidate_timeout_s, _env_max_workers

    modal_backend = os.environ.get(compute_backend.BACKEND_ENV, "").strip().lower() == "modal"
    log_tool_budget(
        session,
        tool="openmm_evaluate_psmiles",
        candidate_timeout_s=None if modal_backend else _candidate_timeout_s(),
        mcp_timeout_ms=None if modal_backend else int(os.environ.get("BIOLOGIX_AI_MCP_TIMEOUT_MS", "600000")),
    )
    reporter = McpProgressReporter(
        ctx,
        tool="openmm_evaluate_psmiles",
        session_dir=session,
    )

    def _progress_callback(event: Dict[str, Any]) -> None:
        stage = str(event.get("stage", "progress"))
        msg = str(event.get("message", stage))
        idx = event.get("candidate_index")
        total = event.get("total")
        progress_val = float(idx) + 1.0 if idx is not None else None
        total_val = float(total) if total is not None else None
        reporter.heartbeat(
            msg,
            stage=stage,
            progress=progress_val,
            total=total_val,
            extra=event,
        )

    def _run() -> Dict[str, Any]:
        reporter.heartbeat("openmm batch starting", stage="openmm_matrix_eval", force=True)
        parts = _normalize_psmiles_list_for_eval(psmiles_list)
        if not parts:
            return {
                "ok": False,
                "error": "psmiles_list is empty or was not provided",
                "hint": (
                    "Pass psmiles_list as one PSMILES from a screen_candidate_library row "
                    "with library_disposition='pass'."
                ),
                "received_type": type(psmiles_list).__name__,
                "received_value": repr(psmiles_list)[:120],
            }
        try:
            target_compute = compute_backend.resolve_compute(compute)
        except compute_backend.ComputeError as exc:
            return {"ok": False, "error": str(exc)}
        if compute_backend.backend() == "local":
            from biologix_ai.simulation.openmm_compat import openmm_available

            if not openmm_available():
                return {
                    "ok": False,
                    "abort": True,
                    "error": (
                        "OpenMM screening stack incomplete (openmm, openmmforcefields, "
                        "openff.toolkit, and AmberTools antechamber/parmchk2 on PATH)."
                    ),
                }
        target = _session_target(session)
        target_pdb = ""
        target_chains = ""
        if target is not None and target.fetch_ok and target.pdb_path:
            target_pdb = target.pdb_path
            target_chains = ",".join(target.chains)
        else:
            # Sessions from before biologic_target.json (and runs without a
            # session) keep the target start_biologics_session exported.
            target_pdb = os.environ.get("BIOLOGIX_AI_TARGET_PROTEIN_PDB", "")
            target_chains = os.environ.get("BIOLOGIX_AI_TARGET_PROTEIN_CHAINS", "")
        ad = (artifacts_dir or "").strip()
        if not ad and session is not None:
            ad = str(Path(session) / "structures")
        spec = compute_backend.OpenMMJobSpec(
            psmiles=parts,
            verbose=_coerce_bool_flag(verbose, default=False),
            concise=str(response_format).strip().lower() == "concise",
            max_workers=int(max_workers) if max_workers else _env_max_workers(),
            target_chains=target_chains,
        )
        out = compute_backend.run_openmm(
            spec,
            compute=target_compute,
            target_pdb_path=target_pdb,
            run_dir=session,
            artifacts_dir=ad or None,
            progress_callback=_progress_callback,
        )
        if target is not None:
            out["target"] = {
                "resolved_target": target.resolved_target,
                "source": target.source,
                "chains": target.chains,
                "n_atoms": target.n_atoms,
            }
        return out

    # The MCP job runner hands off the HTTP request while a Modal call is active.
    # A web-side thread timeout would report failure without stopping that call.
    payload = run_guarded_tool(
        "openmm_evaluate_psmiles",
        session,
        _run,
        stage="openmm_matrix_eval",
        timeout_s=None if modal_backend else mcp_openmm_timeout_s(),
        failure_hint=TOOL_FAILURE_HINT,
    )
    return json.dumps(truncate_mcp_json(payload), indent=2, default=str)


@mcp.tool()
def generate_psmiles_from_name(ctx: Context, material_name: str) -> str:
    """
    Record that a polymer name needs a model-written PSMILES.

    This tool does not look up or invent a repeat unit. It returns
    ``ok: false``, ``source: "model_required"``, and authoring hints. Write the
    PSMILES, then call ``validate_psmiles`` and read ``graph_report``.
    """
    session = session_dir_from_env(Path(ROOT))

    def _run() -> Dict[str, Any]:
        from biologix_ai.material_mappings import name_to_psmiles

        reporter = McpProgressReporter(
            ctx,
            tool="generate_psmiles_from_name",
            session_dir=session,
        )
        reporter.heartbeat(f"lookup {material_name}", stage="name_to_psmiles", force=True)
        result = name_to_psmiles(material_name)
        if not isinstance(result, dict):
            return {"ok": True, "result": result}
        return result

    payload = run_guarded_tool(
        "generate_psmiles_from_name",
        session,
        _run,
        stage="name_to_psmiles",
        failure_hint=TOOL_FAILURE_HINT,
    )
    return json.dumps(truncate_mcp_json(payload), indent=2, default=str)


@mcp.tool()
def mutate_psmiles(library_size: int = 10, feedback_json: str = "", run_dir: str = "") -> str:
    """
    Generate mutated PSMILES candidates via cheminformatics.
    Optionally pass feedback JSON with high_performer_psmiles, problematic_psmiles for feedback-guided mutation.
    Returns JSON list of candidates with material_name, chemical_structure. Validate each
    one with validate_psmiles before screening. ``run_dir`` names the session.
    """
    try:
        import json as _json
        from biologix_ai.mutation import MaterialMutator, feedback_guided_mutation
        feedback = {}
        if feedback_json:
            feedback = _json.loads(feedback_json)
        if feedback.get("high_performer_psmiles"):
            cands = feedback_guided_mutation(feedback, library_size=library_size, random_seed=42)
        else:
            mutator = MaterialMutator(random_seed=42)
            cands = mutator.generate_library(library_size=library_size)
        return _json.dumps([
            {"material_name": c["material_name"], "chemical_structure": c["chemical_structure"]}
            for c in cands
        ], indent=2)
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
def start_discovery_session(run_name: str = "") -> str:
    """
    Start a new discovery session. All subsequent saves and autonomous runs can use this folder.
    Returns session_dir path; pass it to save_discovery_state(run_dir=...) or set BIOLOGIX_AI_SESSION_DIR in shell.
    Also snapshots the active agent instructions (biologics-delivery-discovery.md) to
    agent_instructions_snapshot.md inside the session folder for reproducibility.
    """
    try:
        d = new_session_dir(Path(ROOT), name=run_name.strip() or None)
        os.environ[ENV_SESSION] = str(d)
        snapshot_note = ""
        instructions_src = Path(ROOT) / ".opencode" / "agent" / "biologics-delivery-discovery.md"
        if instructions_src.exists():
            try:
                shutil.copy2(str(instructions_src), str(d / "agent_instructions_snapshot.md"))
                snapshot_note = " Agent instructions snapshotted to agent_instructions_snapshot.md."
            except Exception as snap_err:
                snapshot_note = f" Warning: could not snapshot agent instructions: {snap_err}"
        return json.dumps(
            {
                "session_dir": str(d),
                "note": (
                    "Server process now uses this session for mine_literature saves and "
                    "save_discovery_state when run_dir omitted." + snapshot_note
                ),
            },
            indent=2,
        )
    except Exception as e:
        return json.dumps({"error": str(e)})


ONBOARDING_QUESTIONS = {
    "biologic_target": (
        "Which biologic should the formulation stabilize? Give a name (e.g. semaglutide), "
        "a PDB ID with optional chains (4ZGM:B), a UniProt accession (uniprot:P01308), "
        "or a sequence (sequence:HAEGTFTSDV...)."
    ),
    "polymer_target": (
        "Which polymer should I evaluate? Name one, or say \"suggest\" to derive candidates "
        "from the literature."
    ),
}


@mcp.tool()
def begin_biologix_discovery(biologic_target: str = "", polymer_target: str = "") -> str:
    """Call this first in every Biologix chat, before any other Biologix tool.

    Returns the discovery protocol you must follow (``discovery_protocol``). Pass the
    user's biologic (name, PDB:chains, uniprot:ACCESSION, or sequence:...) and polymer
    target (or "suggest"). When either is
    missing, ``questions`` lists what to ask the user; ask only those and wait. When
    both are present, any previous session in this server process is cleared so the
    new run starts clean.
    """
    answers = {
        "biologic_target": biologic_target.strip(),
        "polymer_target": polymer_target.strip(),
    }
    questions = [ONBOARDING_QUESTIONS[key] for key, value in answers.items() if not value]
    if not questions:
        os.environ.pop(ENV_SESSION, None)
        os.environ.pop("BIOLOGIX_AI_TARGET_PROTEIN_PDB", None)
    return json.dumps(
        {
            "ok": True,
            "needs_user_input": bool(questions),
            "questions": questions,
            **answers,
            "discovery_protocol": load_remote_mcp_instructions(),
        },
        indent=2,
    )


@mcp.prompt(
    name="biologix_discovery",
    description="The Biologix discovery protocol: onboarding, pipeline order, and the iteration checkpoint.",
)
def biologix_discovery_prompt() -> str:
    """Return the discovery protocol as a prompt for clients that list MCP prompts."""
    return load_remote_mcp_instructions()


@mcp.resource(
    "biologix://protocol",
    name="biologix_protocol",
    description="The Biologix discovery protocol followed by every discovery session.",
    mime_type="text/markdown",
)
def biologix_protocol_resource() -> str:
    """Return the discovery protocol as a resource for clients that read MCP resources."""
    return load_remote_mcp_instructions()


@mcp.tool()
async def await_biologix_job(ctx: Context, job_id: str, wait_s: int = 0) -> str:
    """Wait for a Biologix job and return its result.

    Long tools (OpenMM, retrosynthesis, literature) return ``status: "running"`` and a
    ``job_id`` when they outlast the client's patience. Call this with that job_id: it
    waits up to ``wait_s`` seconds (0 = the server default, which is also the cap, 45 s
    over HTTP) and returns the finished
    tool result, with its protocol envelope, or another ``running`` payload.
    """
    return await await_job(job_id, float(wait_s or 0), ctx)


@mcp.tool()
def export_session_outputs(run_dir: str = "", include_logs: bool = True) -> str:
    """Package the session's output into a zip and return download links.

    Everything a run produced stays on the server: the summary report (PDF and
    Markdown), minimized complex PDBs, structure renders and PyMOL images, energies
    and candidate data, retrosynthesis output, and logs. This zips the session folder
    and returns signed links (valid for 24 hours) to the zip and to the key files.
    ``run_dir`` defaults to this client's active session. Safe at any step, including
    mid-run and after the report; call it again for fresh links.
    """
    from biologix_ai.session_export import package_session

    session = _optional_session_dir(run_dir) or session_dir_from_env(Path(ROOT))
    if session is None:
        return json.dumps(
            {"ok": False, "error": "No session to export. Start a discovery session first."}
        )
    root = runs_root().resolve()
    if root not in session.resolve().parents:
        return json.dumps({"ok": False, "error": "run_dir must be a session folder under runs/."})
    return json.dumps(package_session(session, root, include_logs=include_logs), indent=2)


@mcp.tool()
def biologix_runtime_status() -> str:
    """Report what this server can run: Packmol, OpenMM platforms, AiZynthFinder, ADMET, compute.

    Safe at any step; it never changes the pipeline. Use it to explain a dependency
    failure precisely instead of guessing.
    """
    from biologix_ai import compute as compute_backend
    from biologix_ai.simulation.openmm_compat import openmm_available

    report: Dict[str, Any] = {"ok": True, "compute": compute_backend.describe()}
    try:
        from biologix_ai.simulation.packmol_packer import packmol_executable

        exe = packmol_executable()
        report["packmol"] = {"path": exe or "", "available": bool(exe)}
    except Exception as exc:
        report["packmol"] = {"available": False, "error": str(exc)}
    report["openmm_stack"] = openmm_available()
    try:
        import openmm

        report["openmm"] = {
            "version": openmm.__version__,
            "platforms_loaded": [
                openmm.Platform.getPlatform(i).getName()
                for i in range(openmm.Platform.getNumPlatforms())
            ],
            "platform_setting": os.environ.get("BIOLOGIX_AI_OPENMM_PLATFORM", "CPU"),
        }
    except Exception as exc:
        report["openmm"] = {"error": str(exc)}
    try:
        from biologix_ai.retrosynthesis.aizynth_config import get_configfile

        cfg = get_configfile()
        report["aizynthfinder"] = {"config": cfg or "", "available": bool(cfg)}
    except Exception as exc:
        report["aizynthfinder"] = {"available": False, "error": str(exc)}
    try:
        from biologix_ai.services.toxicity_service import _is_admet_available

        report["admet"] = {"available": bool(_is_admet_available())}
    except Exception as exc:
        report["admet"] = {"available": False, "error": str(exc)}
    report["paperqa"] = _paper_qa_index_status()
    return json.dumps(report, indent=2, default=str)


@mcp.tool()
def resolve_biologic_target(
    name_or_pdb_id: str,
    fetch_pdb: bool = True,
    run_dir: str = "",
) -> str:
    """Resolve any biologic to a prepared, AMBER14-checked structure for OpenMM.

    ``name_or_pdb_id`` forms:

    - a name: ``semaglutide``, ``adalimumab``, ``human growth hormone`` (curated table,
      then RCSB search for the entity that names it)
    - ``PDB`` or ``PDB:chains``: ``4ZGM:B``, ``1N8Z:A,B``, ``1HZH`` (assembly 1)
    - ``uniprot:ACCESSION`` or ``uniprot:ACCESSION:start-end`` (AlphaFold DB model)
    - ``sequence:ONE_LETTER``: one chain of at most 400 residues (ESMFold)

    The structure is prepared with PDBFixer (chains selected, non-standard residues
    substituted, ligands/glycans/waters removed, missing atoms added) and built with
    AMBER14 exactly as OpenMM will build it. The result lists every change
    (``modifications``, ``removed_heterogens``, ``warnings``) for the report.

    Returns JSON with ``fetch_ok``, ``resolved_target`` (pass it to
    start_biologics_session), ``chains``, ``n_atoms``, ``suggested_compute``, and
    ``errors``. On failure, retry with a more specific form; do not ask the user.
    """
    from biologix_ai.services import biologic_resolver as bio_res

    session = _optional_session_dir(run_dir) or session_dir_from_env(Path(ROOT))
    bio = bio_res.resolve_biologic_target(
        name_or_pdb_id,
        Path(ROOT),
        session_dir=Path(session) if session else None,
        fetch_pdb=fetch_pdb,
    )
    return json.dumps(bio.model_dump(), indent=2, default=str)


@mcp.tool()
def start_biologics_session(
    biologic_target: str,
    polymer_target: str = "",
    run_name: str = "",
    fetch_pdb: bool = True,
    biologic_name: str = "",
) -> str:
    """Start a discovery session: new ``runs/<id>/``, world file, and the prepared target.

    Pass ``biologic_target=resolved_target`` from resolve_biologic_target (any form it
    accepts works) and ``biologic_name`` = the user's name for it (e.g. semaglutide),
    which literature mining and screening use. The prepared structure and its metadata are written to
    ``<session>/structures/biologic_target.{pdb,json}``; openmm_evaluate_psmiles reads
    the target from there. Returns ``session_dir``: pass it as ``run_dir`` to every
    later tool.
    """
    try:
        from biologix_ai.services import biologic_resolver as bio_res

        d = new_session_dir(Path(ROOT), name=(run_name.strip() or None))
        os.environ[ENV_SESSION] = str(d)
        bio = bio_res.resolve_biologic_target(
            biologic_target,
            Path(ROOT),
            session_dir=d,
            fetch_pdb=fetch_pdb,
        )
        display_name = (biologic_name or "").strip() or biologic_target.strip()
        if bio.fetch_ok and (biologic_name or "").strip():
            bio.canonical_name = display_name
            bio = bio_res._write_target(d / "structures", bio, Path(bio.pdb_path))
        if bio.pdb_path and bio.fetch_ok:
            os.environ["BIOLOGIX_AI_TARGET_PROTEIN_PDB"] = bio.pdb_path
            os.environ["BIOLOGIX_AI_TARGET_PROTEIN_CHAINS"] = ",".join(bio.chains)
        else:
            os.environ.pop("BIOLOGIX_AI_TARGET_PROTEIN_PDB", None)
            os.environ.pop("BIOLOGIX_AI_TARGET_PROTEIN_CHAINS", None)

        obj = (
            f"Biologics stabilisation: {display_name}"
            + (f"; polymer: {polymer_target}" if polymer_target.strip() else "")
        )
        ensure_world_for_session(d, objective=obj)
        wpath = world_path_for_session(d)
        world = load_world(wpath)
        meta_links = {
            "biologic_target": display_name,
            "polymer_target": (polymer_target or "").strip(),
            "biologic_pdb_id": bio.pdb_id,
            "biologic_pdb_path": bio.pdb_path,
            "biologic_resolved_target": bio.resolved_target,
        }
        world = apply_patch(world, {"meta": {"links": meta_links}})
        save_world(wpath, world)

        snap_note = ""
        instructions_src = Path(ROOT) / ".opencode" / "agent" / "biologics-retrosynthesis.md"
        if instructions_src.is_file():
            try:
                shutil.copy2(str(instructions_src), str(d / "agent_instructions_snapshot.md"))
                snap_note = " Agent instructions snapshotted to agent_instructions_snapshot.md."
            except OSError as e:
                snap_note = f" Warning: could not snapshot agent instructions: {e}"

        return json.dumps(
            {
                "session_dir": str(d),
                "biologic_resolution": bio.model_dump(),
                "note": "Use run_dir=this path in plan_retrosynthesis / compile_results for persistence." + snap_note,
            },
            indent=2,
            default=str,
        )
    except Exception as e:
        return json.dumps({"error": str(e)})


@mcp.tool()
def run_autonomous_discovery(
    budget_minutes: float = 60.0,
    run_in_background: bool = True,
    run_name: str = "",
    md_steps: int = 5000,
    max_eval_per_iteration: int = 8,
) -> str:
    """
    Autonomous loop; all outputs live in one new folder runs/<session_id>/ (TSV, log, summary, iteration JSON).
    When run_in_background=True, subprocess logs to that folder's autoresearch_subprocess.log.
    """
    session_dir = new_session_dir(Path(ROOT), name=(run_name.strip() or f"autonomous_{time.strftime('%Y%m%d_%H%M%S')}"))
    log_out = session_dir / "autoresearch_subprocess.log"
    script = os.path.join(ROOT, "scripts", "run_autonomous_discovery.py")
    env = os.environ.copy()
    env["BIOLOGIX_AI_ROOT"] = ROOT
    env[ENV_SESSION] = str(session_dir)

    if run_in_background:
        if not os.path.isfile(script):
            return json.dumps({"error": f"Script not found: {script}"})
        cmd = [
            sys.executable,
            script,
            "--budget-minutes",
            str(budget_minutes),
            "--session-dir",
            str(session_dir),
            "--md-steps",
            str(md_steps),
            "--max-eval",
            str(max_eval_per_iteration),
        ]
        try:
            log_f = open(log_out, "a", encoding="utf-8")
            log_f.write(f"\n--- start {time.strftime('%Y-%m-%d %H:%M:%S')} budget={budget_minutes}m ---\n")
            log_f.flush()
            proc = subprocess.Popen(
                cmd,
                cwd=ROOT,
                env=env,
                stdout=log_f,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            log_f.close()
            return json.dumps(
                {
                    "status": "started_background",
                    "pid": proc.pid,
                    "session_dir": str(session_dir),
                    "budget_minutes": budget_minutes,
                    "subprocess_log": str(log_out),
                    "results_tsv": str(session_dir / "autoresearch_results.tsv"),
                    "summary_json_when_done": str(session_dir / "autoresearch_summary.json"),
                },
                indent=2,
            )
        except Exception as e:
            return json.dumps({"error": str(e)})

    try:
        from biologix_ai.autonomous_discovery import run_autonomous_discovery_loop

        summary = run_autonomous_discovery_loop(
            budget_minutes=budget_minutes,
            session_dir=session_dir,
            root=ROOT,
            md_steps=md_steps,
            max_eval_per_iteration=max_eval_per_iteration,
        )
        return json.dumps(summary, indent=2)
    except Exception as e:
        return json.dumps({"error": str(e), "traceback": traceback.format_exc()})


@mcp.tool()
def run_biologics_discovery(
    biologic_target: str,
    polymer_target: str = "",
    budget_minutes: float = 60.0,
    run_in_background: bool = True,
    run_name: str = "",
    max_routes: int = 5,
    run_admet: bool = True,
    run_openmm: bool = False,
) -> str:
    """Scripted biologics retrosynthesis loop (retro + ADMET + compile; optional OpenMM). Outputs under ``runs/<id>/``."""
    session_dir = new_session_dir(
        Path(ROOT),
        name=(run_name.strip() or f"biologics_{time.strftime('%Y%m%d_%H%M%S')}"),
    )
    log_out = session_dir / "biologics_discovery_subprocess.log"
    script = os.path.join(ROOT, "scripts", "run_biologics_discovery.py")
    env = os.environ.copy()
    env["BIOLOGIX_AI_ROOT"] = ROOT
    env[ENV_SESSION] = str(session_dir)

    if run_in_background:
        if not os.path.isfile(script):
            return json.dumps({"error": f"Script not found: {script}"})
        cmd = [
            sys.executable,
            script,
            "--biologic-target",
            biologic_target,
            "--budget-minutes",
            str(budget_minutes),
            "--session-dir",
            str(session_dir),
            "--max-routes",
            str(max_routes),
        ]
        if polymer_target.strip():
            cmd.extend(["--polymer-target", polymer_target.strip()])
        if not run_admet:
            cmd.append("--no-admet")
        if run_openmm:
            cmd.append("--openmm")
        try:
            log_f = open(log_out, "a", encoding="utf-8")
            log_f.write(f"\n--- start biologics {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
            log_f.flush()
            proc = subprocess.Popen(
                cmd,
                cwd=ROOT,
                env=env,
                stdout=log_f,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            log_f.close()
            return json.dumps(
                {
                    "status": "started_background",
                    "pid": proc.pid,
                    "session_dir": str(session_dir),
                    "budget_minutes": budget_minutes,
                    "subprocess_log": str(log_out),
                    "summary_json_when_done": str(session_dir / "biologics_discovery_summary.json"),
                },
                indent=2,
            )
        except Exception as e:
            return json.dumps({"error": str(e)})

    try:
        from biologix_ai.autonomous_biologics import run_biologics_discovery_loop

        summary = run_biologics_discovery_loop(
            biologic_target=biologic_target,
            polymer_target=polymer_target,
            session_dir=session_dir,
            root=ROOT,
            budget_minutes=budget_minutes,
            max_routes=max_routes,
            run_admet=run_admet,
            run_openmm=run_openmm,
        )
        return json.dumps(summary, indent=2, default=str)
    except Exception as e:
        return json.dumps({"error": str(e), "traceback": traceback.format_exc()})


@mcp.tool()
def get_materials_status() -> str:
    """Get status of materials discovery system (MD, literature, PaperQA2, mutation)."""
    lines = ["Biologix Materials Discovery Status"]
    try:
        from biologix_ai.simulation.openmm_compat import describe_md_backend

        from biologix_ai import compute as _compute

        lines.append(
            f"MD Simulation: {describe_md_backend()} "
            f"(OpenMM platform {os.environ.get('BIOLOGIX_AI_OPENMM_PLATFORM', 'CPU')}; "
            f"compute {_compute.describe()})"
        )
    except Exception:
        lines.append("MD Simulation: unavailable")
    try:
        from biologix_ai.mutation import MaterialMutator
        lines.append("Mutation: available (cheminformatics)")
    except ImportError:
        lines.append("Mutation: unavailable (pip install psmiles)")
    lines.append("Literature Mining: Semantic Scholar + agent extraction (no Ollama)")
    pqa = _paper_qa_index_status()
    lines.append(f"PaperQA2: {pqa.get('message', 'unavailable')}")
    return "\n".join(lines)


def _session_dir_for_mcp(run_dir: str = "") -> Path:
    if run_dir.strip():
        return Path(run_dir.strip()).resolve()
    d = session_dir_from_env(Path(ROOT))
    if d:
        return d
    d = new_session_dir(Path(ROOT), name=None)
    os.environ[ENV_SESSION] = str(d)
    return d


def _optional_session_dir(run_dir: str) -> Optional[Path]:
    if not (run_dir or "").strip():
        return None
    return Path(run_dir.strip()).resolve()


def _session_target(session: Optional[Path]) -> Any:
    """The ``BiologicTarget`` resolved into *session*, or None."""
    if session is None:
        return None
    from biologix_ai.services.biologic_resolver import load_session_target

    return load_session_target(Path(session))


def _session_biologic_name(session: Optional[Path]) -> str:
    """Display name of the session's biologic (for literature queries and screening)."""
    target = _session_target(session)
    if target is not None:
        return target.canonical_name or target.query or target.resolved_target
    if session is not None:
        try:
            world = load_world(world_path_for_session(Path(session)))
            return str(world.get("meta", {}).get("links", {}).get("biologic_target", ""))
        except Exception:
            return ""
    return ""


def _biologic_name_for(biologic_target: str, run_dir: str = "") -> str:
    """The biologic a tool acts on: the caller's name, else the session's, else generic.

    Never assumes a particular biologic: a plan or report for calcitonin must not be
    filed under insulin because the argument was left out.
    """
    return (
        (biologic_target or "").strip()
        or _session_biologic_name(_optional_session_dir(run_dir))
        or "the biologic"
    )


def _persist_retrosynthesis_plan(
    session: Path,
    target: str,
    biologic_target: str,
    result_dict: dict,
) -> str:
    from biologix_ai.services.biologics_session import patch_world_retrosynthesis, write_retrosynthesis_artifact

    stem = f"plan_{int(time.time())}"
    path = write_retrosynthesis_artifact(
        session,
        f"{stem}.json",
        {"target": target, "biologic_target": biologic_target, "result": result_dict},
    )
    try:
        rel_art = os.path.relpath(str(path), str(session))
    except ValueError:
        rel_art = str(path)
    patch_world_retrosynthesis(
        session,
        {
            "id": stem,
            "polymer_target": target,
            "biologic_target": biologic_target,
            "n_routes": len(result_dict.get("polymer_routes", [])),
            "artifact": rel_art,
        },
    )
    return str(path)


def _persist_compiled_report(session: Path, target: str, biologic_target: str, report_dict: dict) -> str:
    from biologix_ai.services.biologics_session import patch_world_retrosynthesis, write_retrosynthesis_artifact

    stem = f"compile_{int(time.time())}"
    path = write_retrosynthesis_artifact(
        session,
        f"{stem}.json",
        {"target": target, "biologic_target": biologic_target, "report": report_dict},
    )
    try:
        rel_art = os.path.relpath(str(path), str(session))
    except ValueError:
        rel_art = str(path)
    n_card = len(report_dict.get("scorecards", []))
    patch_world_retrosynthesis(
        session,
        {
            "id": stem,
            "polymer_target": target,
            "biologic_target": biologic_target,
            "n_routes": n_card,
            "artifact": rel_art,
            "kind": "compiled_report",
        },
    )
    return str(path)


def _persist_monomer_admet(session: Path, smiles: str, admet_dict: dict) -> None:
    from biologix_ai.services.biologics_session import write_retrosynthesis_artifact

    safe = "".join(c if c.isalnum() else "_" for c in smiles[:40])
    write_retrosynthesis_artifact(session, f"admet_{safe}_{int(time.time())}.json", admet_dict)


def _allowed_transcript_source(src: Path, repo_root: Path) -> bool:
    """Allow repo files or Cursor/OpenCode agent-transcripts under ~/.cursor."""
    try:
        src = src.resolve()
    except OSError:
        return False
    repo_root = repo_root.resolve()
    if src == repo_root or repo_root in src.parents:
        return True
    cursor_home = (Path.home() / ".cursor").resolve()
    if not cursor_home.is_dir():
        return False
    try:
        src.relative_to(cursor_home)
    except ValueError:
        return False
    return "agent-transcripts" in src.parts


@mcp.tool()
def save_session_transcript(
    content: str,
    filename: str = "SESSION_TRANSCRIPT.md",
    run_dir: str = "",
) -> str:
    """
    Step 7: save a complete Markdown recap of this iteration (tool calls, decisions,
    results, and failures) into the session. Call it once per iteration, after
    save_funnel_context; its result allows the iteration checkpoint.

    Writes UTF-8 to ``<session>/<filename>`` (default ``SESSION_TRANSCRIPT.md``).
    """
    session = _session_dir_for_mcp(run_dir)
    session.mkdir(parents=True, exist_ok=True)
    fn = (filename or "SESSION_TRANSCRIPT.md").strip()
    if not fn or ".." in fn.replace("\\", "/"):
        return json.dumps({"error": "invalid filename"})

    def _run() -> Dict[str, Any]:
        path = session / fn
        path.write_text(content, encoding="utf-8")
        return {"ok": True, "saved": str(path), "session_dir": str(session)}

    payload = run_instant_mcp_tool(
        "save_session_transcript",
        session,
        _run,
        stage="transcript_write",
        artifact_key="saved",
    )
    return json.dumps(payload, indent=2, default=str)


@mcp.tool()
def import_chat_transcript_file(
    source_path: str,
    dest_filename: str = "",
    run_dir: str = "",
) -> str:
    """
    Copy a chat transcript **file** from disk **into** ``runs/<session>/`` (same folder as SUMMARY_REPORT
    and other iteration outputs). **Do not** use ``.cursor/`` as the **destination**; it may be the
    **source** path only. Allowed sources only:

    - Any path **under this repository** (biologix-ai), or
    - Files under ``~/.cursor/.../agent-transcripts/`` (OpenCode parent chat JSONL).

    **Materials discovery:** invoke **by default at the end of every iteration** so the session folder
    contains the OpenCode chat snapshot. If this fails, use ``save_session_transcript`` instead.
    See ``docs/OpenCode_PLATFORM.md``.
    """
    src = Path(source_path).expanduser()
    if not src.is_file():
        return json.dumps({"error": f"not a file: {src}"})
    if not _allowed_transcript_source(src, Path(ROOT)):
        return json.dumps(
            {
                "error": "path not allowed (use repo path or ~/.cursor/.../agent-transcripts/...)",
                "hint": "see docs/OpenCode_PLATFORM.md",
            },
            indent=2,
        )
    session = _session_dir_for_mcp(run_dir)
    session.mkdir(parents=True, exist_ok=True)
    dest = (dest_filename or "").strip() or src.name
    if ".." in dest.replace("\\", "/"):
        return json.dumps({"error": "invalid dest_filename"})
    out = session / dest

    def _run() -> Dict[str, Any]:
        shutil.copy2(src, out)
        return {"ok": True, "copied_to": str(out), "session_dir": str(session)}

    payload = run_instant_mcp_tool(
        "import_chat_transcript_file",
        session,
        _run,
        stage="transcript_import",
        artifact_key="copied_to",
    )
    return json.dumps(payload, indent=2, default=str)


@mcp.tool()
def save_discovery_state(
    iteration: int,
    feedback_json: str,
    query_used: str = "",
    notes: str = "",
    run_dir: str = "",
) -> str:
    """
    Persist discovery state under the session folder (runs/.../iteration_N.json).
    If run_dir omitted, uses active session (start_discovery_session) or creates a new session.
    """
    session = _session_dir_for_mcp(run_dir)
    session.mkdir(parents=True, exist_ok=True)
    os.environ[ENV_SESSION] = str(session)
    try:
        feedback = json.loads(feedback_json) if feedback_json else {}
    except json.JSONDecodeError as e:
        return f"Error parsing feedback_json: {e}"

    def _run() -> Dict[str, Any]:
        from datetime import datetime

        state = {
            "iteration": iteration,
            "timestamp": datetime.now().isoformat(),
            "query_used": query_used,
            "notes": notes,
            "feedback": feedback,
        }
        path = session / f"agent_iteration_{iteration}.json"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)

        wp = world_path_for_session(session)
        if wp.is_file():
            try:
                world = load_world(wp)
                world = touch_meta_after_iteration(world, iteration, path.name)
                save_world(wp, world)
            except OSError:
                pass
        return {"ok": True, "saved": str(path), "session_dir": str(session)}

    payload = run_instant_mcp_tool(
        "save_discovery_state",
        session,
        _run,
        stage="discovery_state",
        artifact_key="saved",
    )
    return json.dumps(payload, indent=2, default=str)


@mcp.tool()
def load_discovery_state(iteration: int = 0, run_dir: str = "") -> str:
    """
    Load discovery state from session folder. iteration=0 loads latest agent_iteration_*.json.
    run_dir: session path; if empty, uses active session (same server as start_discovery_session / save).
    """
    if run_dir.strip():
        session = Path(run_dir.strip()).resolve()
    else:
        session = session_dir_from_env(Path(ROOT))
    if not session or not session.is_dir():
        return "No session directory. Call start_discovery_session or pass run_dir= path to runs/.../"

    if iteration > 0:
        path = session / f"agent_iteration_{iteration}.json"
        if not path.is_file():
            return f"No state file for iteration {iteration} in {session}."
    else:
        files = sorted(
            [f for f in os.listdir(session) if f.startswith("agent_iteration_") and f.endswith(".json")]
        )
        if not files:
            return f"No agent_iteration_*.json in {session}."
        path = session / files[-1]

    with open(path, "r", encoding="utf-8") as f:
        return f.read()


@mcp.tool()
def get_discovery_world_state(run_dir: str = "", summary: bool = False) -> str:
    """
    Read ``discovery_world.json`` for the session (Kosmos-style structured rollup).
    If ``summary=true``, returns compact JSON with ``planning_context`` text only (smaller payload).
    If the file is missing, returns a fresh empty schema (or empty planning context when summary).
    """
    session = _session_dir_for_mcp(run_dir)
    session.mkdir(parents=True, exist_ok=True)
    os.environ[ENV_SESSION] = str(session)
    wp = world_path_for_session(session)

    def _run() -> Dict[str, Any]:
        data = load_world(wp)
        if _coerce_bool_flag(summary, default=False):
            ctx = planning_context(data, max_chars=12_000)
            return {
                "ok": True,
                "session_dir": str(session),
                "world_path": str(wp),
                "planning_context": ctx,
            }
        return {
            "ok": True,
            "session_dir": str(session),
            "world_path": str(wp),
            "world": data,
        }

    payload = run_instant_mcp_tool(
        "get_discovery_world_state",
        session,
        _run,
        stage="discovery_world_read",
    )
    return json.dumps(payload, indent=2, ensure_ascii=False)


@mcp.tool()
def patch_discovery_world(patch_json: str, run_dir: str = "") -> str:
    """
    Merge a JSON patch into ``discovery_world.json`` (lists keyed by ``id`` are merged).
    Creates the file if missing. Use after iterations to record literature claims, simulation rows,
    hypotheses, open questions, and human directives.
    """
    session = _session_dir_for_mcp(run_dir)
    session.mkdir(parents=True, exist_ok=True)
    os.environ[ENV_SESSION] = str(session)
    wp = world_path_for_session(session)

    def _run() -> Dict[str, Any]:
        patch = json.loads(patch_json) if patch_json.strip() else {}
        if not isinstance(patch, dict):
            return {"ok": False, "error": "patch_json must be a JSON object"}
        existing = load_world(wp)
        merged = apply_patch(existing, patch)
        save_world(wp, merged)
        return {
            "ok": True,
            "world_path": str(wp),
            "session_dir": str(session),
            "meta": merged.get("meta", {}),
        }

    try:
        payload = run_instant_mcp_tool(
            "patch_discovery_world",
            session,
            _run,
            stage="discovery_world_patch",
        )
    except ValueError as e:
        return json.dumps({"ok": False, "error": str(e)}, indent=2)
    return json.dumps(payload, indent=2, ensure_ascii=False)


@mcp.tool()
def discovery_world_planning_context(max_chars: int = 8000, run_dir: str = "") -> str:
    """
    Return a bounded Markdown-friendly text block for prompts (objective, hypotheses, questions,
    human directives, recent literature/simulation summaries). Prefer this over full world JSON during discovery.
    """
    session = _session_dir_for_mcp(run_dir)
    session.mkdir(parents=True, exist_ok=True)
    os.environ[ENV_SESSION] = str(session)
    wp = world_path_for_session(session)

    def _run() -> Dict[str, Any]:
        data = load_world(wp)
        n = int(max_chars) if max_chars else 8000
        if n < 500:
            n = 500
        if n > 50_000:
            n = 50_000
        ctx = planning_context(data, max_chars=n)
        return {
            "ok": True,
            "session_dir": str(session),
            "world_path": str(wp),
            "planning_context": ctx,
        }

    payload = run_instant_mcp_tool(
        "discovery_world_planning_context",
        session,
        _run,
        stage="discovery_world_context",
    )
    return json.dumps(payload, indent=2, ensure_ascii=False)


# --- Literature search (folded from lit-* servers) ---
@mcp.tool()
def semantic_scholar_search(query: str, max_results: int = 20) -> str:
    """Search Semantic Scholar. No API key required (rate limited). Set SEMANTIC_SCHOLAR_API_KEY for higher limits."""
    try:
        from biologix_ai.literature.scholar_client import SemanticScholarClient
        client = SemanticScholarClient(api_key=os.environ.get("SEMANTIC_SCHOLAR_API_KEY"))
        results = client.search_papers(query=query, limit=max_results)
        papers = results.get("data", [])
        lines = [f"Found {len(papers)} papers."]
        for i, p in enumerate(papers[:10], 1):
            title = p.get("title", "")[:80]
            year = p.get("year", "")
            lines.append(f"{i}. {title}... ({year})")
        return "\n".join(lines)
    except Exception as e:
        return f"Error: {e}"


def _pubmed_esearch(query: str, retmax: int) -> list:
    if not requests:
        return []
    base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
    params = {"term": query, "db": "pubmed", "retmax": retmax, "retmode": "json", "tool": "biologix-ai", "email": "research@example.com"}
    if os.environ.get("NCBI_API_KEY"):
        params["api_key"] = os.environ["NCBI_API_KEY"]
    time.sleep(0.35)
    r = requests.get(f"{base}/esearch.fcgi", params=params, timeout=15)
    r.raise_for_status()
    return r.json().get("esearchresult", {}).get("idlist", [])


def _pubmed_get_abstracts(ids: list) -> list:
    if not requests or not ids:
        return []
    base = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
    params = {"id": ",".join(str(i) for i in ids), "db": "pubmed", "rettype": "xml", "tool": "biologix-ai", "email": "research@example.com"}
    if os.environ.get("NCBI_API_KEY"):
        params["api_key"] = os.environ["NCBI_API_KEY"]
    time.sleep(0.35)
    r = requests.get(f"{base}/efetch.fcgi", params=params, timeout=15)
    if r.status_code != 200 or not r.text.strip():
        return []
    root = ET.fromstring(r.content)
    out = []
    for art in root.findall(".//PubmedArticle"):
        aid = art.find(".//PMID")
        title = art.find(".//ArticleTitle")
        abstract = art.find(".//AbstractText")
        out.append({
            "pmid": aid.text if aid is not None else "",
            "title": (title.text or "") if title is not None else "",
            "abstract": (abstract.text or "") if abstract is not None else "",
        })
    return out


@mcp.tool()
def pubmed_search(query: str, max_results: int = 20) -> str:
    """Search PubMed for papers. No API key required. Set NCBI_API_KEY for higher rate limit."""
    try:
        ids = _pubmed_esearch(query, retmax=max_results)
        if not ids:
            return "No papers found."
        papers = _pubmed_get_abstracts(ids[:max_results])
        lines = [f"Found {len(papers)} papers."]
        for i, p in enumerate(papers[:10], 1):
            lines.append(f"{i}. {p['title'][:80]}... (PMID {p['pmid']})")
        return "\n".join(lines)
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
def arxiv_search(query: str, max_results: int = 20) -> str:
    """Search arXiv for papers. No API key required."""
    if not requests:
        return "Error: requests required"
    try:
        params = {"search_query": f"all:{query}", "start": 0, "max_results": max_results, "sortBy": "relevance", "sortOrder": "descending"}
        r = requests.get("https://export.arxiv.org/api/query", params=params, headers={"User-Agent": "biologix-ai/1.0 (research@example.com)"}, timeout=30)
        r.raise_for_status()
        root = ET.fromstring(r.content)
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        entries = root.findall("atom:entry", ns)
        lines = [f"Found {len(entries)} papers."]
        for i, entry in enumerate(entries[:10], 1):
            title = entry.find("atom:title", ns)
            aid = entry.find("atom:id", ns)
            t = (title.text or "").replace("\n", " ").strip() if title is not None else ""
            id_text = (aid.text or "").split("/")[-1] if aid is not None else ""
            lines.append(f"{i}. {t[:80]}... ({id_text})")
        return "\n".join(lines)
    except Exception as e:
        return f"Error: {e}"


def _ddg_text_results(query: str, max_results: int = 5, timeout: float = 20.0) -> list:
    """Return raw DuckDuckGo text results, or empty list on failure.

    A hard per-call timeout (default 20 s) prevents DDGS from silently stalling
    when DuckDuckGo rate-limits or the connection hangs mid-stream.
    """
    import concurrent.futures

    try:
        from duckduckgo_search import DDGS
    except ImportError:
        return []

    def _fetch() -> list:
        return list(DDGS(timeout=10).text(query, max_results=min(max_results, 10)))

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            future = ex.submit(_fetch)
            return future.result(timeout=timeout)
    except Exception:
        return []


@mcp.tool()
def web_search(query: str, max_results: int = 5) -> str:
    """Search the web via DuckDuckGo. No API key. Use for material structures, PSMILES, polymer repeat units."""
    try:
        from duckduckgo_search import DDGS  # noqa: F401 — ensure package exists before _ddg_text_results
    except ImportError:
        return "Error: pip install duckduckgo-search"
    results = _ddg_text_results(query, max_results)
    if not results:
        return f"No results for: {query}"
    lines = [f"Web search: {query}", ""]
    for i, r in enumerate(results, 1):
        title = (r.get("title") or "")[:80]
        body = (r.get("body") or r.get("snippet", ""))[:400]
        url = r.get("href") or r.get("link", "")
        lines.append(f"{i}. {title}\n   {body}...\n   {url}")
        lines.append("")
    return "\n".join(lines).strip()


# --- PSMILES (Ramprasad, folded from psmiles-ramprasad) ---
def _psmiles_check():
    try:
        from psmiles import PolymerSmiles
        return None
    except ImportError:
        return "psmiles not installed. Use biologix-ai-sim env or: pip install git+https://github.com/FermiQ/psmiles.git"


@mcp.tool()
def psmiles_canonicalize(psmiles: str) -> str:
    """Canonicalize PSMILES (Ramprasad-Group). Returns unique representation."""
    err = _psmiles_check()
    if err:
        return err
    try:
        from psmiles import PolymerSmiles
        ps = PolymerSmiles(psmiles)
        c = ps.canonicalize
        if callable(c):
            c = c()
        return str(c)
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
def psmiles_dimerize(psmiles: str, star_index: int = 1) -> str:
    """Dimerize a PSMILES repeat unit head-to-tail.

    ``star_index`` is the library ``how`` flag. ``1`` (default) is the
    propagation dimer. ``0`` joins the first star and, for PEG, builds a peroxide.
    """
    err = _psmiles_check()
    if err:
        return err
    try:
        from biologix_ai.services.psmiles_service import dimerize_psmiles

        return dimerize_psmiles(psmiles, star_index=star_index)
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
def psmiles_fingerprint(psmiles: str, fingerprint_type: str = "rdkit") -> str:
    """Get fingerprint for PSMILES. Types: rdkit, mordred, polyBERT, morgan."""
    err = _psmiles_check()
    if err:
        return err
    try:
        from biologix_ai.services.psmiles_service import fingerprint_psmiles

        fp = fingerprint_psmiles(psmiles, fingerprint_type)
        if isinstance(fp, list):
            return json.dumps(fp[:20])
        return str(fp)[:500]
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
def psmiles_similarity(psmiles1: str, psmiles2: str) -> str:
    """Compute similarity between two PSMILES (Ramprasad-Group)."""
    err = _psmiles_check()
    if err:
        return err
    try:
        from biologix_ai.services.psmiles_service import similarity_psmiles

        return f"Similarity: {similarity_psmiles(psmiles1, psmiles2)}"
    except Exception as e:
        return f"Error: {e}"


@mcp.tool()
def render_psmiles_png(
    psmiles: str,
    output_basename: str = "",
    run_dir: str = "",
) -> str:
    """
    Render a 2D depiction of the polymer repeat unit to PNG (psmiles ``PolymerSmiles.savefig``).

    **Reporting workflow:** you (the agent) author ``SUMMARY_REPORT.md`` and embed figures with
    ``![caption](structures/<file>.png)`` after saving PNGs here. Requires **psmiles** (see
    ``docs/DEPENDENCIES.md``).

    Saves under ``<session>/structures/<basename>.png``. Session is the active discovery run
    (``start_discovery_session``) or ``run_dir`` when set. Use after ``validate_psmiles``.
    """
    err = _psmiles_check()
    if err:
        return err
    from biologix_ai.psmiles_drawing import safe_filename_basename, save_psmiles_png

    session = _session_dir_for_mcp(run_dir)
    session.mkdir(parents=True, exist_ok=True)

    def _run() -> Dict[str, Any]:
        struct = session / "structures"
        struct.mkdir(parents=True, exist_ok=True)
        base = (output_basename or "").strip() or safe_filename_basename(psmiles[:80])
        out = struct / f"{base}.png"
        r = save_psmiles_png(psmiles.strip(), out, overwrite=True)
        return {**r, "session_dir": str(session), "relative": f"structures/{out.name}"}

    payload = run_guarded_tool(
        "render_psmiles_png",
        session,
        _run,
        stage="psmiles_png",
        artifact_key="path",
    )
    return json.dumps(payload, indent=2, default=str)


@mcp.tool()
def compile_discovery_markdown_to_pdf(
    markdown_path: str = "SUMMARY_REPORT.md",
    output_pdf_name: str = "SUMMARY_REPORT.pdf",
    run_dir: str = "",
) -> str:
    """
    Render a Markdown file in the session folder (default ``SUMMARY_REPORT.md``) to a PDF.

    Images are scaled to fit the page and each image is drawn once, so list a figure once.
    Tables, lists, headings, code, and Unicode text are supported.

    The writing is checked first. Report text is cleaned of em dashes, curly quotes, and
    emoji. A report you wrote yourself is also held to the avoid-ai-writing check: if it
    still carries AI-sounding patterns the tool returns ``revision_requested`` with the
    findings and writes nothing; rewrite the flagged passages and call again. The report
    ``write_discovery_summary_report`` builds is only cleaned, not held back.
    """
    session = _session_dir_for_mcp(run_dir)
    from biologix_ai.discovery_report import compile_markdown_to_pdf
    from biologix_ai.report import style_check
    from biologix_ai.report.builder import GENERATED_MARKER

    md_name = markdown_path.strip() or "SUMMARY_REPORT.md"
    pdf_name = output_pdf_name.strip() or "SUMMARY_REPORT.pdf"
    md_file = Path(md_name) if Path(md_name).is_absolute() else session / md_name
    style: Dict[str, Any] = {}
    if md_file.is_file():
        original = md_file.read_text(encoding="utf-8")
        outcome = style_check.review(original, attempt=style_check.attempts(session, "compile"), label="the report")
        generated = original.lstrip().startswith(GENERATED_MARKER)
        if outcome["revise"] and not generated:
            style_check.record_attempt(session, "compile")
            return json.dumps(
                style_check.revision_payload(outcome, "the report", "compile_discovery_markdown_to_pdf"),
                indent=2,
                default=str,
            )
        if outcome["text"] != original:
            md_file.write_text(outcome["text"], encoding="utf-8")
        style = {
            "mechanical_fixes": outcome["mechanical_fixes"],
            "findings_remaining": outcome["findings_count"],
            "checked": outcome["detector_available"],
        }
        if outcome.get("note"):
            style["note"] = outcome["note"]

    def _run() -> Dict[str, Any]:
        result = compile_markdown_to_pdf(
            session, markdown_filename=md_name, output_pdf_name=pdf_name
        )
        if style:
            result["style"] = style
        return result

    payload = run_guarded_tool(
        "compile_discovery_markdown_to_pdf",
        session,
        _run,
        stage="pdf_compile",
        artifact_key="pdf",
        failure_hint="PDF compile failed; read tool_errors.log in the session folder.",
    )
    return json.dumps(payload, indent=2, default=str)


@mcp.tool()
def write_discovery_summary_report(
    title: str = "",
    run_dir: str = "",
    include_all_iterations: bool = True,
    narrative: str = "",
) -> str:
    """
    Build the session report (``SUMMARY_REPORT.md`` and its PDF) from everything the session saved.

    It carries a summary, the target structure, the method, a candidate table with screening,
    OpenMM energy, platform and retrosynthesis outcome per candidate, each structure image once,
    your saved findings and limitations, the full retrosynthesis report, and references.

    ``narrative`` is optional: 2 to 5 short paragraphs of your own interpretation, placed after
    the summary. Write them the way a chemist writes a lab report. Give the measured value, say
    what it does and does not show, and name the caveat. Avoid filler openers ("it is important
    to note"), inflated words (robust, comprehensive, seamless, landscape, leverage, delve,
    transformative), stacked hedges, and em dashes. Your narrative and your saved findings are
    checked with the avoid-ai-writing detector. If they still read as AI-written the tool
    returns ``revision_requested`` with the exact findings and writes nothing; rewrite those
    passages and call again. After two rewrites the report is written as it stands.
    """
    session = _session_dir_for_mcp(run_dir)
    from biologix_ai.report import style_check
    from biologix_ai.report.builder import agent_written_text
    from biologix_ai.discovery_report import write_session_summary_reports

    prose = agent_written_text(session, narrative, include_all_iterations)
    tries = style_check.attempts(session, "summary")
    outcome = style_check.review(prose, attempt=tries, label="your narrative and saved findings")
    if outcome["revise"]:
        style_check.record_attempt(session, "summary")
        return json.dumps(
            style_check.revision_payload(
                outcome, "your narrative and saved findings", "write_discovery_summary_report"
            ),
            indent=2,
            default=str,
        )
    clean_narrative, _ = style_check.mechanical_fixes(narrative)

    def _run() -> Dict[str, Any]:
        result = write_session_summary_reports(
            session,
            title=title,
            include_all_iterations=include_all_iterations,
            narrative=clean_narrative,
        )
        result["style"] = {
            "mechanical_fixes": outcome["mechanical_fixes"],
            "findings_remaining": outcome["findings_count"],
            "checked": outcome["detector_available"],
            "rewrites_requested": tries,
        }
        if outcome.get("note"):
            result["style"]["note"] = outcome["note"]
        return result

    payload = run_guarded_tool(
        "write_discovery_summary_report",
        session,
        _run,
        stage="summary_report",
        artifact_key="markdown",
    )
    style_check.reset_attempts(session, "summary")
    return json.dumps(payload, indent=2, default=str)


# ---------------------------------------------------------------------------
# Retrosynthesis, ADMET, and results compilation tools
# ---------------------------------------------------------------------------

@mcp.tool()
def prepare_retrosynthesis(
    target: str,
    biologic_target: str = "",
    run_dir: str = "",
    max_pdfs: int = 5,
) -> str:
    """Download literature PDFs and prepare workspace for agent-backed retrosynthesis.

    Returns material_name, pdf_paths, and extraction_schema for the OpenCode agent to
    fill via submit_retro_extractions before calling plan_retrosynthesis.
    """
    biologic_target = _biologic_name_for(biologic_target, run_dir)
    from biologix_ai.services.retrosynthesis_service import (
        _is_retrosynthesisagent_available,
        prepare_retrosynthesis_workspace,
    )

    if not _is_retrosynthesisagent_available():
        return _abort_install_json(
            "RetroSynthesisAgent not installed. Run ./install (includes git submodules)."
        )

    session = _optional_session_dir(run_dir)
    if session is None:
        return json.dumps(
            {
                "error": "run_dir is required for prepare_retrosynthesis",
                "hint": "Pass run_dir to your session folder (e.g. runs/my-campaign)",
            },
            indent=2,
        )

    def _run() -> Dict[str, Any]:
        out = prepare_retrosynthesis_workspace(
            target=target,
            session_dir=session,
            max_pdfs=max_pdfs,
        )
        out["biologic_target"] = biologic_target
        return {"ok": True, "result": out}

    payload = run_guarded_tool(
        "prepare_retrosynthesis",
        session,
        _run,
        stage="prepare_retrosynthesis",
        timeout_s=mcp_retro_timeout_s(),
        failure_hint=TOOL_FAILURE_HINT,
    )
    if payload.get("ok") and "result" in payload:
        return json.dumps(payload["result"], indent=2, default=str)
    return json.dumps(payload, indent=2, default=str)


@mcp.tool()
def submit_retro_extractions(
    run_dir: str,
    material_name: str,
    extractions: str,
    target: str = "",
) -> str:
    """Submit agent-produced reaction extractions for retrosynthesis tree building.

    ``extractions`` is a JSON object: paper_name -> reaction text (RetroSynAgent format).
    Pass ``target`` (PSMILES) when ``material_name`` may be ambiguous; names are canonicalized.
    """
    from biologix_ai.retrosynthesis.retro_adapter import (
        infer_polymer_name_from_extractions,
        normalize_extractions,
        resolve_material_name,
        validate_extractions_for_tree,
        write_llm_res,
    )

    session = _optional_session_dir(run_dir)
    if session is None:
        return json.dumps({"error": "run_dir is required"})
    try:
        canonical = resolve_material_name(target or material_name, agent_provided_name=material_name)
        data = normalize_extractions(extractions)
        target_psmiles = target if target and "[*]" in target else ""
        if "[*]" in canonical:
            # An unmapped PSMILES has no name of its own; the reactions do. Name the
            # tree root from them, and keep the PSMILES in the manifest so
            # plan_retrosynthesis(target=<PSMILES>) finds this workspace.
            target_psmiles = target_psmiles or canonical
            canonical = infer_polymer_name_from_extractions(data, target_psmiles) or canonical
        llm_path, parse_stats = write_llm_res(
            session, canonical, data, target_psmiles=target_psmiles
        )
        validation = validate_extractions_for_tree(data, canonical)
        validation["parse_stats"] = parse_stats
        return json.dumps(
            {
                "ok": True,
                "material_name": canonical,
                "llm_res_path": str(llm_path),
                "paper_count": len(data),
                "validation": validation,
                "next_step": f"Call plan_retrosynthesis(target={target or material_name!r}, run_dir={run_dir!r})",
            },
            indent=2,
        )
    except ValueError as exc:
        try:
            canonical = resolve_material_name(target or material_name, agent_provided_name=material_name)
        except Exception:
            canonical = material_name
        return json.dumps(
            {
                "ok": False,
                "error": str(exc),
                "material_name": canonical,
                "validation": validate_extractions_for_tree({}, canonical),
            },
            indent=2,
        )
    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)}, indent=2)


@mcp.tool()
def plan_retrosynthesis(
    target: str,
    biologic_target: str = "",
    max_routes: int = 5,
    allowed_mechanisms: str = "",
    banned_reagents: str = "",
    run_dir: str = "",
    biologic_pdb_path: str = "",
) -> str:
    """Plan retrosynthetic routes for a target polymer excipient.

    **Agent-backed path (default, no RetroSyn OpenAI key):** prepare_retrosynthesis →
    agent extracts reactions → submit_retro_extractions → plan_retrosynthesis (with run_dir).

    **Engines:** RetroSynthesisAgent KG tree from session extractions (via
    ``submit_retro_extractions``); AiZynthFinder enriches leaf monomers when models are installed.

    When ``run_dir`` is set, uses session workspace and writes ``retrosynthesis/plan_*.json``.

    Args:
        target: polymer as PSMILES, SMILES, or common name (e.g. 'Polyimide', '[*]OCC[*]')
        biologic_target: the biologic being stabilized (default: the session's biologic)
        max_routes: maximum number of routes to return
        allowed_mechanisms: comma-separated (e.g. 'RAFT,condensation'); empty means all
        banned_reagents: comma-separated SMILES of reagents to exclude
        run_dir: session directory for persistence (optional)
        biologic_pdb_path: optional PDB path for metadata; defaults to ``BIOLOGIX_AI_TARGET_PROTEIN_PDB`` if set
    """
    biologic_target = _biologic_name_for(biologic_target, run_dir)
    from biologix_ai.retrosynthesis.models import (
        RetrosynthesisConstraints,
        RetrosynthesisRequest,
        PolymerizationType,
    )
    from biologix_ai.services.retrosynthesis_service import (
        _is_retrosynthesisagent_available,
        plan_retrosynthesis as _plan,
    )

    if not _is_retrosynthesisagent_available():
        return _abort_install_json(
            "RetroSynthesisAgent not installed. Run ./install (includes git submodules)."
        )

    mechanisms = None
    if allowed_mechanisms.strip():
        mechanisms = []
        for m in allowed_mechanisms.split(","):
            m = m.strip().upper()
            try:
                mechanisms.append(PolymerizationType(m))
            except ValueError:
                mechanisms.append(PolymerizationType.OTHER)

    banned = [r.strip() for r in banned_reagents.split(",") if r.strip()] if banned_reagents else []

    pdb_effective = (biologic_pdb_path or "").strip() or os.environ.get("BIOLOGIX_AI_TARGET_PROTEIN_PDB", "").strip()

    session = _optional_session_dir(run_dir)
    request = RetrosynthesisRequest(
        target=target,
        biologic_target=biologic_target,
        biologic_pdb_path=pdb_effective or None,
        session_dir=str(session) if session is not None else None,
        constraints=RetrosynthesisConstraints(
            max_routes=max_routes,
            allowed_mechanisms=mechanisms,
            banned_reagents=banned,
        ),
    )

    def _run() -> Dict[str, Any]:
        result = _plan(request)
        out = result.model_dump()
        if session is not None:
            try:
                art = _persist_retrosynthesis_plan(session, target, biologic_target, out)
                out["session_artifact"] = art
            except Exception as exc:
                out["session_persist_warning"] = str(exc)
        return {"ok": True, "result": out}

    payload = run_guarded_tool(
        "plan_retrosynthesis",
        session,
        _run,
        stage="plan_retrosynthesis",
        timeout_s=mcp_retro_timeout_s(),
        failure_hint=TOOL_FAILURE_HINT,
    )
    if payload.get("ok") and "result" in payload:
        return json.dumps(payload["result"], indent=2, default=str)
    return json.dumps(payload, indent=2, default=str)


@mcp.tool()
def diagnose_retro_extractions(
    run_dir: str,
    material_name: str,
    target: str = "",
) -> str:
    """Diagnose why retrosynthesis returned no routes for a candidate.

    Analyses existing extraction files and reports per-reactant leaf-reachability
    without running the full KG tree build.  Call this when ``plan_retrosynthesis``
    returns ``kg_empty_after_session_extractions: true``.

    Returns:
        tree_root, reaction_count, parsed reactants, leaf_status per reactant
        (purchasable, resolution_source, blocking), missing_steps suggestions,
        and recommended_actions list.

    Args:
        run_dir: session directory (same as used for submit_retro_extractions).
        material_name: polymer name (human-readable, not PSMILES).
        target: optional PSMILES to help locate the workspace.
    """
    from biologix_ai.retrosynthesis.retro_adapter import (
        resolve_material_name,
        session_has_extractions,
    )
    from biologix_ai.retrosynthesis.retro_workspace import ensure_workspace
    from biologix_ai.retrosynthesis.precursor_registry import (
        collect_reactants_from_extractions,
        diagnose_leaf_reachability,
        seed_workspace_precursors,
    )
    from biologix_ai.services.retrosynthesis_service import _find_extractions_material_name

    session = _optional_session_dir(run_dir)
    if session is None:
        return json.dumps({"error": "run_dir is required"})

    try:
        canonical = resolve_material_name(target or material_name, agent_provided_name=material_name)
        ws_name = _find_extractions_material_name(session, canonical, target if "[*]" in target else "")

        if not session_has_extractions(session, ws_name):
            return json.dumps({
                "ok": False,
                "error": f"No extractions found for {material_name!r}. Call submit_retro_extractions first.",
                "material_name": canonical,
            }, indent=2)

        dirs = ensure_workspace(session, ws_name)
        llm_path = dirs["results"] / "llm_res.json"
        results_dict: dict = {}
        try:
            results_dict = json.loads(llm_path.read_text(encoding="utf-8"))
        except Exception:
            pass

        reactants = collect_reactants_from_extractions(results_dict)
        # Seed to populate workspace caches
        resolution_map = seed_workspace_precursors(dirs["workspace"], reactants)
        leaf_status = diagnose_leaf_reachability(reactants)

        blocking = [n for n, s in leaf_status.items() if s["blocking"]]
        resolved = [n for n, s in leaf_status.items() if not s["blocking"]]

        missing_steps: list = []
        recommended_actions: list = []
        for name in blocking:
            missing_steps.append(
                f"{name!r} not purchasable — add a reaction step showing its synthesis, "
                f"or call register_retro_precursors(run_dir, {material_name!r}, "
                f'[{{"name": "{name}"}}]) if it is commercially available.'
            )
        if blocking:
            recommended_actions.append(
                "Submit additional upstream reactions for: " + ", ".join(blocking)
            )
            recommended_actions.append(
                "Or call register_retro_precursors to mark specialty monomers as purchasable"
            )
        else:
            recommended_actions.append(
                "All reactants resolve — re-run plan_retrosynthesis; check Products line matches "
                f"tree root {canonical.strip().lower()!r}"
            )

        # Count parsed reactions
        reaction_count = sum(
            text.lower().count("reactants:") for text in results_dict.values()
        )

        return json.dumps({
            "ok": True,
            "material_name": canonical,
            "tree_root": canonical.strip().lower(),
            "reaction_count": reaction_count,
            "reactants_found": sorted(reactants),
            "leaf_status": leaf_status,
            "blocking_count": len(blocking),
            "blocking_reactants": blocking,
            "resolved_reactants": resolved,
            "missing_steps": missing_steps,
            "recommended_actions": recommended_actions,
            "hint": (
                "Add upstream reactions for blocking reactants via submit_retro_extractions, "
                "then plan_retrosynthesis again."
            ),
        }, indent=2)

    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)}, indent=2)


@mcp.tool()
def register_retro_precursors(
    run_dir: str,
    material_name: str,
    precursors: str,
) -> str:
    """Explicitly register specialty reagents as purchasable leaves for a campaign.

    Use when a precursor is commercially available but PubChem or the bundled DB
    cannot resolve it automatically (e.g. proprietary NCA reagents, specialty monomers).
    Must be called BEFORE plan_retrosynthesis for the registration to take effect.

    Args:
        run_dir: session directory.
        material_name: polymer target name (human-readable).
        precursors: JSON array of objects: [{\"name\": str, \"smiles\": str (optional)}]

    Returns:
        registered count, names added, workspace registry path.
    """
    from biologix_ai.retrosynthesis.retro_adapter import resolve_material_name
    from biologix_ai.retrosynthesis.retro_workspace import ensure_workspace
    from biologix_ai.retrosynthesis.precursor_registry import (
        _workspace_precursors,
        get_bundled_precursors,
    )
    from biologix_ai.services.retrosynthesis_service import _find_extractions_material_name

    session = _optional_session_dir(run_dir)
    if session is None:
        return json.dumps({"error": "run_dir is required"})

    try:
        prec_list = json.loads(precursors) if isinstance(precursors, str) else precursors
        if not isinstance(prec_list, list):
            return json.dumps({"error": "precursors must be a JSON array"})
    except json.JSONDecodeError as exc:
        return json.dumps({"error": f"Invalid JSON for precursors: {exc}"})

    try:
        canonical = resolve_material_name(material_name, agent_provided_name=material_name)
        ws_name = _find_extractions_material_name(session, canonical)
        dirs = ensure_workspace(session, ws_name)
        ws = dirs["workspace"]
        registry_path = ws / "precursor_registry.json"

        registry: list = []
        if registry_path.is_file():
            try:
                registry = json.loads(registry_path.read_text(encoding="utf-8"))
                if not isinstance(registry, list):
                    registry = []
            except Exception:
                registry = []

        # Load workspace-level substance_query_result
        substance_result_path = ws / "substance_query_result.json"
        substance_result: dict = {}
        if substance_result_path.is_file():
            try:
                substance_result = json.loads(substance_result_path.read_text(encoding="utf-8"))
            except Exception:
                pass

        added: list = []
        for item in prec_list:
            if not isinstance(item, dict):
                continue
            name = (item.get("name") or "").strip().lower()
            smiles = (item.get("smiles") or "").strip() or None
            if not name:
                continue

            # Mark purchasable in module-level set (immediate effect)
            _workspace_precursors.add(name)
            substance_result[name] = True

            registry.append({
                "name": name,
                "smiles": smiles,
                "source": "agent_registered",
            })
            added.append(name)

        registry_path.write_text(json.dumps(registry, indent=2), encoding="utf-8")
        substance_result_path.write_text(json.dumps(substance_result, indent=2), encoding="utf-8")
        # Also record them for the whole run, so the next candidate does not have to
        # register the same commodity reagent again.
        from biologix_ai.retrosynthesis.precursor_registry import add_session_registered

        add_session_registered(ws, {
            entry["name"]: entry.get("smiles") or ""
            for entry in registry if isinstance(entry, dict) and entry.get("name")
        })

        return json.dumps({
            "ok": True,
            "material_name": canonical,
            "registered_count": len(added),
            "registered_names": added,
            "registry_path": str(registry_path),
            "next_step": f"Call plan_retrosynthesis(target={material_name!r}, run_dir={run_dir!r})",
        }, indent=2)

    except Exception as exc:
        return json.dumps({"ok": False, "error": str(exc)}, indent=2)


@mcp.tool()
def check_monomer_admet(
    smiles: str,
    run_dir: str = "",
) -> str:
    """Screen a monomer SMILES for toxicity using SMARTS alerts and ADMET-AI predictions.

    Returns SMARTS structural alerts (acrylamide, epoxide, etc.) and ADMET endpoint
    predictions (hERG, hepatotoxicity, mutagenicity). Use on residual monomers identified
    by plan_retrosynthesis.

    With ``run_dir``, writes a JSON artifact under ``<session>/retrosynthesis/``.

    Requires: pip install biologix-ai[admet] for ADMET-AI predictions.
    SMARTS screening works with rdkit only.
    """
    from biologix_ai.services.toxicity_service import screen_monomer

    session = _optional_session_dir(run_dir)

    def _run() -> Dict[str, Any]:
        result = screen_monomer(smiles)
        out = result.model_dump()
        if session is not None:
            try:
                _persist_monomer_admet(session, smiles, out)
            except Exception as exc:
                out["session_persist_warning"] = str(exc)
        return {"ok": True, "result": out}

    payload = run_guarded_tool(
        "check_monomer_admet",
        session,
        _run,
        stage="check_monomer_admet",
        timeout_s=mcp_admet_timeout_s(),
        failure_hint=TOOL_FAILURE_HINT,
    )
    if payload.get("ok") and "result" in payload:
        return json.dumps(payload["result"], indent=2, default=str)
    return json.dumps(payload, indent=2, default=str)


@mcp.tool()
def check_monomers_batch(
    smiles_list: Union[str, List[Any]],
    run_dir: str = "",
) -> str:
    """Screen multiple monomer SMILES for toxicity (SMARTS + ADMET-AI).

    Pass a comma-separated string or JSON array of SMILES.
    With ``run_dir``, writes one artifact per SMILES under ``<session>/retrosynthesis/``.
    """
    from biologix_ai.services.toxicity_service import (
        _is_admet_available,
        screen_monomers_batch,
    )

    if not _is_admet_available():
        return _abort_install_json(
            "ADMET-AI not importable. Run ./install (includes ADMET-AI submodule)."
        )

    session = _optional_session_dir(run_dir)
    parsed = _normalize_psmiles_list_for_eval(smiles_list)

    def _run() -> Dict[str, Any]:
        results = screen_monomers_batch(parsed)
        out = [r.model_dump() for r in results]
        if session is not None:
            for r in results:
                try:
                    _persist_monomer_admet(session, r.smiles, r.model_dump())
                except Exception:
                    pass
        return {"ok": True, "result": out}

    payload = run_guarded_tool(
        "check_monomers_batch",
        session,
        _run,
        stage="check_monomers_batch",
        timeout_s=mcp_admet_batch_timeout_s(),
        failure_hint=TOOL_FAILURE_HINT,
    )
    if payload.get("ok") and "result" in payload:
        return json.dumps(payload["result"], indent=2, default=str)
    return json.dumps(payload, indent=2, default=str)


@mcp.tool()
def compile_results(
    target: str,
    biologic_target: str = "",
    max_routes: int = 5,
    run_admet: bool = True,
    run_dir: str = "",
    biologic_pdb_path: str = "",
    use_cached_plan: bool = True,
) -> str:
    """Run full pipeline and compile results: retrosynthesis + ADMET screening + ranking.

    This is the final reasoning step: runs retrosynthesis, screens monomers for toxicity,
    ranks routes by composite score, and produces a structured report with recommended
    next steps. Call this when you want the full picture, or call plan_retrosynthesis
    and check_monomer_admet separately for step-by-step control.

    With ``run_dir``, persists the compiled report under ``<session>/retrosynthesis/`` and patches
    ``discovery_world.json``.

    Args:
        target: polymer as PSMILES, SMILES, or common name
        biologic_target: the biologic being stabilized
        max_routes: max routes to evaluate
        run_admet: whether to run ADMET-AI on identified monomers
        run_dir: session directory for persistence
        biologic_pdb_path: optional; defaults to ``BIOLOGIX_AI_TARGET_PROTEIN_PDB`` env if set
    """
    biologic_target = _biologic_name_for(biologic_target, run_dir)
    from biologix_ai.retrosynthesis.models import (
        RetrosynthesisConstraints,
        RetrosynthesisRequest,
    )
    from biologix_ai.services.retrosynthesis_service import plan_retrosynthesis as _plan
    from biologix_ai.services.toxicity_service import screen_monomer
    from biologix_ai.services.results_compiler import compile_results as _compile

    pdb_effective = (biologic_pdb_path or "").strip() or os.environ.get("BIOLOGIX_AI_TARGET_PROTEIN_PDB", "").strip()

    session = _optional_session_dir(run_dir)
    request = RetrosynthesisRequest(
        target=target,
        biologic_target=biologic_target,
        biologic_pdb_path=pdb_effective or None,
        session_dir=str(session) if session is not None else None,
        constraints=RetrosynthesisConstraints(max_routes=max_routes),
    )

    def _run() -> Dict[str, Any]:
        retro_result = None
        if session is not None and use_cached_plan:
            from biologix_ai.services.retrosynthesis_service import load_cached_plan_result

            retro_result = load_cached_plan_result(session, target)
        if retro_result is None:
            retro_result = _plan(request)

        tox_results = {}
        if run_admet:
            seen_smiles = set()
            for route in retro_result.polymer_routes:
                for monomer in route.monomers:
                    if monomer.smiles not in seen_smiles:
                        seen_smiles.add(monomer.smiles)
                        tox_results[monomer.smiles] = screen_monomer(monomer.smiles)

        report = _compile(retro_result, tox_results=tox_results)
        rep_dict = report.model_dump()
        if session is not None:
            try:
                art = _persist_compiled_report(session, target, biologic_target, rep_dict)
                rep_dict["session_artifact"] = art
            except Exception as exc:
                rep_dict["session_persist_warning"] = str(exc)
        return {"ok": True, "result": rep_dict}

    payload = run_guarded_tool(
        "compile_results",
        session,
        _run,
        stage="compile_results",
        timeout_s=mcp_retro_timeout_s(),
        failure_hint=TOOL_FAILURE_HINT,
    )
    if payload.get("ok") and "result" in payload:
        return json.dumps(payload["result"], indent=2, default=str)
    return json.dumps(payload, indent=2, default=str)


@mcp.tool()
def assemble_retrosynthesis_report(
    run_dir: str,
    targets: str = "",
    include_compile_narrative: bool = False,
    biologic_target: str = "",
) -> str:
    """Build markdown retrosynthesis section from session plan_*.json artifacts.

    Writes ``retrosynthesis/RETROSYNTHESIS_REPORT.md``. Use output verbatim in
    SUMMARY_REPORT § Retrosynthesis. ``targets``: comma-separated PSMILES/names; empty = all plans.
    """
    biologic_target = _biologic_name_for(biologic_target, run_dir)
    from biologix_ai.retrosynthesis.retro_report import (
        assemble_session_retrosynthesis_markdown,
        parse_targets_csv,
    )

    session = _optional_session_dir(run_dir)
    if session is None:
        return json.dumps({"error": "run_dir is required"})
    target_list = parse_targets_csv(targets)
    md = assemble_session_retrosynthesis_markdown(session, target_list)
    out_path = session / "retrosynthesis" / "RETROSYNTHESIS_REPORT.md"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(md, encoding="utf-8")

    provenance_summary = []
    if include_compile_narrative and target_list:
        extra = []
        for t in target_list:
            try:
                comp = json.loads(
                    compile_results(
                        target=t,
                        biologic_target=biologic_target,
                        run_dir=run_dir,
                        run_admet=False,
                        use_cached_plan=True,
                    )
                )
                if comp.get("narrative"):
                    extra.append(f"### Compile narrative: {t}\n\n{comp['narrative']}")
            except Exception as exc:
                extra.append(f"### Compile failed for {t}: {exc}")
        if extra:
            md = md + "\n\n" + "\n\n".join(extra)
            out_path.write_text(md, encoding="utf-8")

    return json.dumps(
        {
            "ok": True,
            "markdown_path": str(out_path),
            "markdown": md,
            "polymer_count": md.count("### "),
            "provenance_summary": provenance_summary,
        },
        indent=2,
        default=str,
    )


# ---------------------------------------------------------------------------
# NovoMCP-inspired composite and pipeline tools
# ---------------------------------------------------------------------------

@mcp.tool()
def get_candidate_profile(
    psmiles: str,
    biologic_target: str = "",
    run_retro: bool = True,
    run_admet: bool = True,
    run_compliance: bool = True,
    jurisdiction: str = "FDA,EMA",
    run_dir: str = "",
) -> str:
    """Single-call candidate dossier for one polymer PSMILES.

    Combines validate_psmiles + ADMET screening + retrosynthesis metadata +
    excipient compliance into one structured JSON response. Equivalent to
    NovoMCP ``get_molecule_profile`` for polymers.

    With ``run_dir``, persists ADMET and retro artifacts to the session folder and
    logs audit records for each stage.

    Args:
        psmiles: Polymer SMILES repeat unit (with [*] connection points).
        biologic_target: Biologic being stabilised (default: the session's biologic).
        run_retro: Whether to run plan_retrosynthesis.
        run_admet: Whether to screen residual monomers with ADMET.
        run_compliance: Whether to check excipient compliance (EMA/FDA/GRAS).
        jurisdiction: Comma-separated jurisdictions for compliance (FDA, EMA).
        run_dir: Session directory for persistence and audit.
    """
    biologic_target = _biologic_name_for(biologic_target, run_dir)
    profile: dict = {"psmiles": psmiles, "biologic_target": biologic_target}
    session = _optional_session_dir(run_dir)

    # 1. Validate. Call the service, not the MCP tool: the tool requires a
    # request Context that this in-process dossier does not have.
    try:
        from biologix_ai.services.psmiles_service import validate_psmiles as _validate_record

        val_result = _validate_record(psmiles)
        profile["validation"] = val_result
        if session:
            disp = "pass" if val_result.get("valid") else "fail"
            from biologix_ai.services.pipeline_audit import save_pipeline_stage as _audit
            _audit(session, psmiles, "validation", disp,
                   json.dumps({"functional_groups": val_result.get("functional_groups", {})}))
    except Exception as exc:
        profile["validation"] = {"error": str(exc)}

    # 2. ADMET on the methyl-capped repeat unit. Deleting [*] leaves empty
    # parentheses in branched vinyl repeats and screens PEG as ethanol.
    if run_admet:
        try:
            from biologix_ai.material_mappings import repeat_unit_screen_smiles

            screened_smiles = repeat_unit_screen_smiles(psmiles)
            admet_result = json.loads(check_monomer_admet(smiles=screened_smiles, run_dir=run_dir))
            admet_result["screened_smiles"] = screened_smiles
            admet_result["source_psmiles"] = psmiles
            admet_result["note"] = (
                "ADMET-AI ran on the methyl-capped repeat unit, not the polymer. "
                "Endpoint values are a small-molecule proxy."
            )
            profile["admet"] = admet_result
            if session:
                from biologix_ai.services.pipeline_audit import save_pipeline_stage as _audit
                disp = "pass" if admet_result.get("safe") else "fail"
                _audit(session, psmiles, "admet", disp,
                       json.dumps({"alerts": admet_result.get("structural_alerts", [])}))
        except Exception as exc:
            profile["admet"] = {"error": str(exc)}

    # 3. Retrosynthesis
    if run_retro:
        try:
            retro_result = json.loads(plan_retrosynthesis(
                target=psmiles,
                biologic_target=biologic_target,
                max_routes=3,
                run_dir=run_dir,
            ))
            n_routes = len(retro_result.get("polymer_routes", []))
            profile["retrosynthesis"] = {
                "n_routes": n_routes,
                "routes_summary": [
                    {
                        "steps": len(r.get("steps", [])),
                        "monomers": [m.get("smiles") for m in r.get("monomers", [])],
                        "recommended": r.get("recommended", False),
                    }
                    for r in retro_result.get("polymer_routes", [])[:3]
                ],
                "warnings": retro_result.get("warnings", []),
            }
            if session:
                from biologix_ai.services.pipeline_audit import save_pipeline_stage as _audit
                _audit(session, psmiles, "retro",
                       "pass" if n_routes else "warning",
                       f"routes={n_routes}")
        except Exception as exc:
            profile["retrosynthesis"] = {"error": str(exc)}

    # 4. Compliance
    if run_compliance:
        try:
            comp = check_excipient_compliance(psmiles=psmiles, jurisdiction=jurisdiction, run_dir=run_dir)
            comp_dict = json.loads(comp)
            profile["compliance"] = comp_dict
            if session:
                from biologix_ai.services.pipeline_audit import save_pipeline_stage as _audit
                status = comp_dict.get("overall_status", "unknown")
                disp = "pass" if status == "approved" else ("fail" if status == "flagged" else "warning")
                _audit(session, psmiles, "compliance", disp, f"status={status}")
        except Exception as exc:
            profile["compliance"] = {"error": str(exc)}

    return json.dumps(profile, indent=2, default=str)


def _md_preflight_enabled() -> bool:
    if os.environ.get("BIOLOGIX_AI_SCREEN_MD_PREFLIGHT", "1").strip().lower() in ("0", "false", "no"):
        return False
    from biologix_ai.simulation.openmm_compat import openmm_available

    return openmm_available()


def _md_preflight(psmiles: str) -> Dict[str, Any]:
    """GAFF parameterization of the capped oligomer (seconds, no Packmol or MD)."""
    try:
        from biologix_ai.simulation.openmm_complex import polymer_md_preflight

        with contextlib.redirect_stdout(sys.stderr):
            return polymer_md_preflight(psmiles)
    except Exception as exc:
        return {"md_ready": False, "stage": "preflight", "error": f"{type(exc).__name__}: {exc}"}


@mcp.tool()
def screen_candidate_library(
    psmiles_list: Union[str, List[Any]],
    biologic_target: str = "",
    run_retro: bool = False,
    run_admet: bool = True,
    run_compliance: bool = True,
    jurisdiction: str = "FDA,EMA",
    max_candidates: int = 50,
    run_dir: str = "",
) -> str:
    """Batch screen a candidate library: validate + ADMET + optional retro + compliance.

    Equivalent to NovoMCP ``screen_library``. Returns a ranked JSON array with
    per-candidate profile and a composite pass/fail/warning disposition.

    Each row also has ``md_ready``: the capped oligomer builds, embeds, and gets
    GAFF parameters exactly as the OpenMM run will build it (``md_preflight`` holds
    the failing stage and error). It does not change the disposition; prefer
    ``md_ready`` rows for OpenMM. Set ``BIOLOGIX_AI_SCREEN_MD_PREFLIGHT=0`` to skip it.

    With ``run_dir``, persists ADMET artifacts and audit records per candidate.

    Args:
        psmiles_list: Comma-separated string or JSON array of PSMILES strings.
        biologic_target: Biologic being stabilised (default: the session's target).
        run_retro: Include retrosynthesis routes (slower; set True for top candidates).
        run_admet: Screen residual monomers with ADMET-AI.
        run_compliance: Check excipient compliance.
        jurisdiction: Comma-separated jurisdictions (FDA, EMA).
        max_candidates: Hard cap on library size.
        run_dir: Session directory for persistence.
    """
    if run_admet:
        from biologix_ai.services.toxicity_service import _is_admet_available

        if not _is_admet_available():
            return _abort_install_json(
                "ADMET-AI not importable (run_admet=true). Run ./install."
            )

    candidates = _normalize_psmiles_list_for_eval(psmiles_list)[:max_candidates]
    biologic_target = _biologic_name_for(biologic_target, run_dir)
    preflight = _md_preflight_enabled()
    results = []
    for psmiles in candidates:
        try:
            profile = json.loads(get_candidate_profile(
                psmiles=psmiles,
                biologic_target=biologic_target,
                run_retro=run_retro,
                run_admet=run_admet,
                run_compliance=run_compliance,
                jurisdiction=jurisdiction,
                run_dir=run_dir,
            ))
        except Exception as exc:
            profile = {"psmiles": psmiles, "error": str(exc)}

        # Derive overall disposition. Only a structure the tools cannot use is a
        # hard fail. ADMET runs on a methyl-capped monomer proxy, not the polymer,
        # so an alert there is a disclosure that follows the candidate through the
        # report, not a reason to refuse to simulate it.
        disposition = "pass"
        reason = ""
        admet = profile.get("admet") or {}
        admet_warnings = " ".join(str(item) for item in admet.get("warnings") or [])
        if profile.get("validation", {}).get("valid") is False:
            disposition, reason = "fail", "PSMILES did not validate; rewrite the repeat unit"
        elif "did not parse" in admet_warnings:
            disposition, reason = "warning", "ADMET could not parse the capped-monomer proxy"
        elif admet.get("safe") is False:
            disposition, reason = (
                "warning",
                "ADMET alert on the capped-monomer proxy (residual-monomer risk, not polymer "
                "safety): simulate it, and report the alert with the result",
            )
        elif profile.get("compliance", {}).get("overall_status") == "flagged":
            disposition, reason = "warning", "no approved excipient precedent found"

        profile["library_disposition"] = disposition
        if reason:
            profile["disposition_reason"] = reason
        if preflight:
            check = _md_preflight(psmiles)
            profile["md_ready"] = check.get("md_ready")
            profile["md_preflight"] = check
        results.append(profile)

    # Sort: pass first, then warning, then fail
    order = {"pass": 0, "warning": 1, "fail": 2}
    results.sort(key=lambda r: order.get(r.get("library_disposition", "fail"), 2))
    return json.dumps(results, indent=2, default=str)


@mcp.tool()
def check_excipient_compliance(
    psmiles: str,
    jurisdiction: str = "FDA,EMA",
    check_gras: bool = True,
    check_immunogenicity: bool = True,
    run_dir: str = "",
) -> str:
    """Regulatory excipient compliance check.

    Checks a polymer PSMILES against EMA/FDA approved excipient databases, GRAS
    status, and structural immunogenicity alerts (anti-PEG motifs, etc.). Equivalent
    to NovoMCP FAVES / ``check_compliance``.

    Aligns with blueprint section 4 (toxicity) and scoring dimension 5
    (Regulatory Precedent).

    Args:
        psmiles: Polymer SMILES repeat unit.
        jurisdiction: Comma-separated jurisdictions to check (FDA, EMA).
        check_gras: Whether to report FDA GRAS status.
        check_immunogenicity: Whether to run immunogenicity SMARTS alerts.
        run_dir: Session directory for audit persistence.
    """
    from biologix_ai.services.compliance_service import check_excipient_compliance as _check

    result = _check(
        psmiles=psmiles,
        jurisdiction=jurisdiction,
        check_gras=check_gras,
        check_immunogenicity=check_immunogenicity,
    )
    out = result.to_dict()
    session = _optional_session_dir(run_dir)
    if session:
        try:
            from biologix_ai.services.pipeline_audit import save_pipeline_stage as _audit
            disp = "pass" if result.overall_status == "approved" else (
                "fail" if result.overall_status == "flagged" else "warning"
            )
            _audit(session, psmiles, "compliance", disp,
                   json.dumps({"overall_status": result.overall_status,
                                "immunogenicity_flags": len(result.immunogenicity_flags)}))
        except Exception:
            pass
    return json.dumps(out, indent=2, default=str)


@mcp.tool()
def save_funnel_context(
    stage: str,
    checkpoint_data: str,
    run_dir: str = "",
) -> str:
    """Persist a named pipeline checkpoint so the session can be resumed.

    Equivalent to NovoMCP ``save_funnel_context``. Writes a JSON checkpoint
    to ``<session>/checkpoints/<stage>.json`` and updates the stage manifest.

    Use after each major pipeline phase (e.g. "post_screening", "post_retro",
    "post_compile") so that a resumed session can call get_funnel_context and
    skip already-completed phases.

    Args:
        stage: Pipeline stage label (e.g. "post_screening", "post_retro").
        checkpoint_data: JSON string containing the pipeline state to persist
            (e.g. top candidates, retro results, compliance summaries).
        run_dir: Session directory. Defaults to active BIOLOGIX_AI_SESSION_DIR.
    """
    from biologix_ai.services.funnel_context import save_funnel_context as _save

    session = _optional_session_dir(run_dir) or session_dir_from_env(Path(ROOT))
    if session is None:
        return json.dumps({"error": "No session directory. Provide run_dir or call start_biologics_session first."})
    try:
        data = json.loads(checkpoint_data) if isinstance(checkpoint_data, str) else checkpoint_data
    except json.JSONDecodeError as exc:
        return json.dumps({"error": f"checkpoint_data is not valid JSON: {exc}"})

    def _run() -> Dict[str, Any]:
        path = _save(stage=stage, checkpoint_data=data, session_dir=Path(session))
        return {"ok": True, "saved": True, "stage": stage, "path": str(path)}

    payload = run_instant_mcp_tool(
        "save_funnel_context",
        session,
        _run,
        stage="funnel_checkpoint",
        artifact_key="path",
    )
    return json.dumps(payload, indent=2, default=str)


@mcp.tool()
def get_funnel_context(
    stage: str = "",
    run_dir: str = "",
) -> str:
    """Retrieve a named pipeline checkpoint or the most recent one.

    Equivalent to NovoMCP ``get_funnel_context``. Returns the checkpoint data
    persisted by save_funnel_context, or null when no checkpoints exist.

    Use at the start of a resumed session or at the beginning of each iteration
    to check for prior completed phases before re-running them.

    Args:
        stage: Stage to retrieve (e.g. "post_retro"). Empty = latest checkpoint.
        run_dir: Session directory.
    """
    from biologix_ai.services.funnel_context import get_funnel_context as _get, list_funnel_stages

    session = _optional_session_dir(run_dir) or session_dir_from_env(Path(ROOT))
    if session is None:
        return json.dumps({"checkpoint": None, "stages_available": []})

    def _run() -> Dict[str, Any]:
        cp = _get(session_dir=Path(session), stage=stage)
        stages = list_funnel_stages(Path(session))
        return {
            "ok": True,
            "checkpoint": cp,
            "stages_available": [s.get("stage") for s in stages],
        }

    payload = run_instant_mcp_tool(
        "get_funnel_context",
        session,
        _run,
        stage="funnel_read",
    )
    return json.dumps(payload, indent=2, default=str)


@mcp.tool()
def save_pipeline_stage(
    ctx: Context,
    candidate_psmiles: str,
    stage: str,
    disposition: str,
    detail: str = "",
    run_dir: str = "",
) -> str:
    """Append an audit record for one pipeline stage applied to one candidate.

    Equivalent to NovoMCP ``save_funnel_stage``. Records are written to an
    append-only JSONL file under ``<session>/audit/pipeline_audit.jsonl`` and
    are never modified — providing a GxP / 21 CFR Part 11 compliant audit trail.

    Args:
        candidate_psmiles: The polymer PSMILES being processed.
        stage: Pipeline stage label: "validation", "admet", "retro", "compliance",
            "scoring", "openmm", "compile", etc.
        disposition: Outcome: "pass", "fail", or "warning".
        detail: Optional JSON or text explaining the disposition (alert names,
            scores, exclusion reason, route count, etc.).
        run_dir: Session directory.

    The append is capped by ``BIOLOGIX_AI_MCP_INSTANT_TIMEOUT_S`` (default 30 s).
    """
    from biologix_ai.services.pipeline_audit import save_pipeline_stage as _save

    session = _optional_session_dir(run_dir) or session_dir_from_env(Path(ROOT))
    if session is None:
        return json.dumps({"error": "No session directory. Provide run_dir or call start_biologics_session first."})

    def _run() -> Dict[str, Any]:
        record = _save(
            session_dir=Path(session),
            candidate_psmiles=candidate_psmiles,
            stage=stage,
            disposition=disposition,
            detail=detail,
        )
        return {"ok": True, "recorded": True, "audit_id": record["audit_id"]}

    payload = run_instant_mcp_tool(
        "save_pipeline_stage",
        session,
        _run,
        stage="pipeline_audit",
    )
    return json.dumps(payload, indent=2, default=str)


@mcp.tool()
def get_pipeline_audit(
    candidate_psmiles: str = "",
    run_dir: str = "",
) -> str:
    """Retrieve the audit trail for one candidate or the entire session.

    Equivalent to NovoMCP ``get_pipeline_audit``. Returns every audit record
    appended by save_pipeline_stage, filtered to a specific candidate when
    candidate_psmiles is provided.

    Args:
        candidate_psmiles: Filter to this PSMILES only. Empty = return all records.
        run_dir: Session directory.
    """
    from biologix_ai.services.pipeline_audit import get_pipeline_audit as _get

    session = _optional_session_dir(run_dir) or session_dir_from_env(Path(ROOT))
    if session is None:
        return json.dumps([])

    def _run() -> Dict[str, Any]:
        records = _get(session_dir=Path(session), candidate_psmiles=candidate_psmiles)
        return {"ok": True, "records": records}

    payload = run_instant_mcp_tool(
        "get_pipeline_audit",
        session,
        _run,
        stage="pipeline_audit_read",
    )
    if payload.get("ok") and "records" in payload:
        return json.dumps(payload["records"], indent=2, default=str)
    return json.dumps(payload, indent=2, default=str)


@mcp.tool()
def get_retrosynthesis_templates() -> str:
    """List recognised polymerisation types accepted by plan_retrosynthesis.

    HTTP API parity: GET /api/retrosynthesis/templates.
    """
    from biologix_ai.retrosynthesis.models import PolymerizationType

    def _run() -> Dict[str, Any]:
        return {
            "ok": True,
            "polymerization_types": [t.value for t in PolymerizationType],
            "note": "Template catalog is extensible via rxnutils.",
        }

    payload = run_instant_mcp_tool(
        "get_retrosynthesis_templates",
        None,
        _run,
        stage="catalog",
    )
    if payload.get("ok"):
        return json.dumps(
            {
                "polymerization_types": payload["polymerization_types"],
                "note": payload["note"],
            },
            indent=2,
        )
    return json.dumps(payload, indent=2, default=str)


@mcp.tool()
def get_personas() -> str:
    """List all expert persona presets with scoring weight vectors.

    HTTP API parity: GET /api/personas.
    """
    from biologix_ai.persona_presets import PERSONAS

    def _run() -> Dict[str, Any]:
        return {"ok": True, "personas": [p.model_dump() for p in PERSONAS]}

    payload = run_instant_mcp_tool("get_personas", None, _run, stage="catalog")
    if payload.get("ok") and "personas" in payload:
        return json.dumps(payload["personas"], indent=2, default=str)
    return json.dumps(payload, indent=2, default=str)


@mcp.tool()
def get_persona(persona_id: str) -> str:
    """Return one persona preset by id.

    HTTP API parity: GET /api/personas/{persona_id}.
    """
    from biologix_ai.persona_presets import PERSONA_MAP

    pid = persona_id.strip()

    def _run() -> Dict[str, Any]:
        persona = PERSONA_MAP.get(pid)
        if persona is None:
            return {
                "ok": False,
                "error": f"Persona '{persona_id}' not found.",
                "available": list(PERSONA_MAP),
            }
        return {"ok": True, "persona": persona.model_dump()}

    payload = run_instant_mcp_tool("get_persona", None, _run, stage="catalog")
    if payload.get("ok") and "persona" in payload:
        return json.dumps(payload["persona"], indent=2, default=str)
    return json.dumps(payload, indent=2, default=str)


def run_server(environment: Mapping[str, str] = os.environ) -> None:
    """Run stdio locally or authenticated Streamable HTTP when requested."""
    transport = selected_transport(environment)
    if transport == "stdio":
        if mcp_profile(environment) == "protocol":
            install_protocol_profile(mcp)
        else:
            mcp._mcp_server.instructions = LOCAL_MCP_INSTRUCTIONS
            install_stdio_guards(mcp)
        mcp.run()
        return

    host, port = http_bind_address(environment)
    uvicorn.run(create_http_app(environment.get("BIOLOGIX_MCP_TOKEN")), host=host, port=port)


if __name__ == "__main__":
    run_server()
