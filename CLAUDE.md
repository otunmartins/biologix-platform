# Biologix platform: developer guide

This file is for working **on** the platform. The discovery agent's instructions,
which every MCP client receives, live in
`src/python/biologix_ai/protocol/PROTOCOL.md`. Edit them there, then run
`python scripts/build_client_adapters.py` to regenerate `clients/`.

## Layout

- `biologix_ai_mcp_server.py`: the FastMCP server. It has two profiles, set with
  `BIOLOGIX_MCP_PROFILE`:
  - `protocol` (default, and always used over HTTP): the 25 protocol tools, the gate,
    and the job runner.
  - `full`: every tool, ungated. OpenCode uses this through `.opencode/opencode.jsonc`.
- `src/python/biologix_ai/protocol_gate.py`: the step order and the per-client state.
  Every result carries a `protocol` envelope with `next_required_tool`,
  `next_arguments`, `step_instructions`, and `user_stop_allowed`.
- `src/python/biologix_ai/mcp_jobs.py`: moves tools off the event loop. A job is
  registered before its work starts. A call that outlasts `BIOLOGIX_TOOL_WAIT_S`
  (90 s over HTTP, unlimited over stdio) returns `status: "running"` with a
  `job_id`, and the agent collects the result with `await_biologix_job`, as many
  times as it takes. ChatGPT's proxy completed a 144.5 s call but returned HTTP 504
  at 240 s, so its ceiling lies between them; change the window only with a
  measurement. Each check-back reports `elapsed_s` and the tool's latest stage.
  Each job also leaves a record on the runs volume (`runs/.jobs/<id>.json`: arguments, Modal call
  id, and the result once done), so a deploy or crash does not lose it. After a restart a
  check-back returns the finished result, re-attaches to the still-running Modal worker
  (`FunctionCall.from_id`), or re-runs the call. Deploying still interrupts the web container,
  so avoid it mid-run.
- Progress reaches a check-back through two channels, and both are needed. Inside a
  container, a candidate runs in a worker process (a forked pool child on CPU, a fresh
  interpreter on GPU), so `_stage_heartbeat` appends each stage to a progress file
  (`BIOLOGIX_AI_PROGRESS_FILE`) that the parent tails (`md_simulator._tail_progress_file`).
  Across containers, the Modal worker writes its stage to the `biologix-job-progress`
  Dict and the web container polls it (`compute._call_worker`). The tailer must hand
  control back at the candidate deadline, or the time limit never fires.
- `src/python/biologix_ai/session_export.py` and `export_session_outputs`: session output
  (reports, PDBs, PyMOL/structure PNGs, energies, logs) lives on the server's volume, so
  the tool zips it and returns HMAC-signed links (24 h) served by the `/downloads/{token}/{name}`
  route, which needs no Authorization header. The key is `BIOLOGIX_OAUTH_STORAGE_KEY`; the
  origin comes from `BIOLOGIX_MCP_RESOURCE_URL`. A token names one file under `runs/`.
  The tool is ungated, like `biologix_runtime_status`.
- `src/python/biologix_ai/report/`: the session report. `builder.py` assembles
  `SUMMARY_REPORT.md` from the whole session (audit trail, findings, retrosynthesis report,
  images; each image once). `pdf_render.py` draws the PDF with fpdf2's own layout (images fit
  the page, DejaVu Unicode fonts, real tables), not `write_html`. `style_check.py` runs the
  vendored avoid-ai-writing detector (`vendor/avoid_ai_writing`, MIT, needs Node; Modal gets it
  from the `nodejs-wheel-binaries` layer). `write_discovery_summary_report` asks the agent to
  rewrite its `narrative` and saved findings up to twice (`revision_requested`, which the gate
  treats as neither done nor failed), then publishes. Layout tests render pages and check
  pixels in the margins (`tests/test_report.py`).
- `src/python/biologix_ai/mcp_stdio_guard.py`: a per-client `MCP_BUSY` lock.
- `src/python/biologix_ai/mcp_client.py`: the client id: the OAuth client, else a hash of
  the bearer token, else the `Mcp-Session-Id` header. Don't key on the session alone:
  ChatGPT opens a new MCP session for every tool call.
- `src/python/biologix_ai/services/biologic_resolver.py`: resolves any biologic. It
  accepts a name, `PDB:chains`, `uniprot:ACC[:a-b]`, or `sequence:`. It prepares the
  structure with PDBFixer, then runs an AMBER14 check. The bundled insulin
  (4F1C chains A+B) keeps its original, un-PDBFixed path.
- `src/python/biologix_ai/compute/`: where OpenMM runs. That is either in the MCP
  process (`local`) or on the Modal `openmm_worker_cpu` / `openmm_worker_gpu`
  functions (`modal`).
- Oligomer chains (`polymer_build.build_polymer_oligomer_smiles`) are built by joining
  `n_repeats` copies head to tail with RDKit `molzip`, and refuse a chain whose heavy-atom
  count or charge is not exactly n times the unit's. Do not go back to looping
  `psmiles.PolymerSmiles.dimer`: it doubles the chain (4 repeats built 8) and joins head to
  head (PEG became a peroxide, lysine a hydrazine). Simulations run before 2026-09-24 used
  those chains. The screen's `md_preflight` returns `oligomer_smiles` so the chain can be checked.
- `src/python/biologix_ai/simulation/`: the OpenMM matrix. A charged polymer is
  packed with counterions (`counterions_for_matrix`) so the matrix subsystem is
  neutral; a neutral polymer builds the identical force field it always did, so
  do not load the ion file unconditionally. Platform selection is in
  `select_openmm_platform` (`BIOLOGIX_AI_OPENMM_PLATFORM=CPU|CUDA|OpenCL|auto`). Packmol has no wall-clock limit: it runs until it finishes or reports failure, and
  shows "N s so far" in the job's progress. Only the per-candidate cap
  (`BIOLOGIX_AI_OPENMM_CANDIDATE_TIMEOUT_S`) and the progressive search's per-attempt limit remain. GPU
  candidates run in a fresh interpreter (`matrix_subprocess.py`).
- `modal_app.py`: the web function `serve` plus the CPU and GPU OpenMM workers.
  `verify_runtime` and `verify_gpu` check the candidate image before publishing.
- `clients/`: generated setup for Cursor, Claude Code, Antigravity, ChatGPT, and Grok.

## Tests

```bash
PYTHONPATH=src/python:. conda run -n biologix-ai-sim python -m pytest -q
```

The Docker and Modal image pins `mcp>=1.30`. Server-level tests expect that version.

## Rules

- Keep the default insulin simulation byte-identical. `tests/test_openmm_target_harness.py`
  checks this.
- A requested GPU platform must never fall back to CPU without saying so. Every
  OpenMM result records `openmm_platform`.
- Advertised tool schemas must stay portable: no `anyOf`, `$ref`, or `$defs`.
  `tests/test_tool_schema_portability.py` checks this.
- Deploy with `scripts/deploy_modal.sh` (detached: `setsid nohup scripts/deploy_modal.sh > /tmp/modal_deploy.log 2>&1 &`).
  Code-only changes deploy in minutes. Changing a base-context input rebuilds the
  base image (about an hour): see `BASE_CONTEXT_FILES` in `modal_app.py`. A new
  file that the Dockerfile build reads must be added there.
- The deployment lives under the Modal workspace named by `BIOLOGIX_MODAL_WORKSPACE`
  (`modal_app.py`, default `otunmartins`), which sets the served URL
  (`https://<workspace>--biologix-mcp-serve.modal.run`) and the OAuth issuer/resource URLs
  derived from it. `MODAL_PROFILE=<name> scripts/deploy_modal.sh` deploys under a different
  local Modal profile than the active one; use `modal profile list` to see what's configured.
  Moving to a new workspace also means: recreating the `biologix-mcp-secrets` and
  `biologix-mcp-auth` secrets there (new values, not copied), copying the `biologix-mcp-runs`
  and `biologix-mcp-papers` volumes (`modal volume get .../put ...`; skip `.jobs` and `.oauth`,
  which are tied to the old workspace's job table and OAuth signing key), and re-running
  `scripts/build_client_adapters.py` so `clients/` and `.mcp.json` point at the new URL. Every
  already-connected client (ChatGPT, Claude, Cursor, ...) must reconnect at the new URL.
