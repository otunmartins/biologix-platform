# Installation instructions for agents

You are an AI coding agent and someone has asked you to install Biologix. Follow
this page. It installs a plugin that connects to a hosted service; it does **not**
build the simulation stack locally.

## Install

The repository root carries a plugin marketplace
([`.claude-plugin/marketplace.json`](../.claude-plugin/marketplace.json)) listing
two plugins:

| Plugin | Endpoint | Credential |
|--------|----------|------------|
| `biologix-guest` | Hosted CPU service | **None** |
| `biologix` | The user's own private deployment | `BIOLOGIX_MCP_TOKEN`, or OAuth |

Install **`biologix-guest`** unless the user says they have their own deployment.

**Claude Code:**

```bash
claude plugin marketplace add https://github.com/otunmartins/biologix-platform
claude plugin install biologix-guest@biologix
```

Then restart the app, or reconnect the connector, so the new tools load.

**Codex and other agents:** add the MCP server from
[`plugins/biologix-guest/.mcp.json`](../plugins/biologix-guest/.mcp.json) to the
host's own MCP configuration. It is a plain Streamable HTTP endpoint with no
authentication. Per-host setup for Cursor, Antigravity, ChatGPT and Grok is in
[`clients/`](../clients/README.md).

Nothing else is required. Do not install conda, OpenMM, Packmol, AmberTools,
RDKit or AiZynthFinder: the hosted service runs all of it. Do not ask the user
for an API key — the guest endpoint has no account.

## Tell the user what they got

After installing, say that the guest service is CPU only, that limits are shared
across everyone using it (two new discovery runs per UTC hour), and that a full
run takes 45 to 60 minutes. If they need GPU simulation, larger targets or
private session storage, they want their own deployment: see
[REMOTE_MCP.md](REMOTE_MCP.md).

## Then drive the pipeline, do not improvise one

Biologix runs a fixed protocol and refuses a tool call that skips a step.

1. Ask the user for the biologic (a name, `PDB:chains`, `uniprot:ACCESSION`, or
   `sequence:...`) and a polymer target, or `"suggest"`. Ask for nothing else.
2. Call `begin_biologix_discovery` first. It returns the protocol you must follow.
3. Call one Biologix tool at a time. Every result carries a `protocol` object
   naming `next_required_tool`, its arguments, and that step's instructions.
   Call that tool next.
4. `status: "running"` with a `job_id` is not a result. Call
   `await_biologix_job(job_id)` and keep calling it. Ten check-backs on one
   simulation is normal. Do not summarize, estimate, or move on while waiting.
5. Do not stop or ask the user anything until `user_stop_allowed` is true, or a
   tool fails. On a failure, report the exact error.
6. **You** write the PSMILES and the reaction extractions. The server resolves
   structures, screens, simulates, plans synthesis and writes the report. Never
   invent a simulation, screening or retrosynthesis result.

Testing it, with prompts and what the output should contain:
[GUEST_TESTING.md](GUEST_TESTING.md).
