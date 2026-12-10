# Biologics AI Platform

**Agentic discovery of formulation and delivery materials for any biologic** — insulin, mAbs, enzymes, vaccines, peptides. One OpenCode session runs literature mining, OpenMM physics screening, retrosynthesis, monomer ADMET, excipient compliance, and a compiled audit-ready report.

## Try it in one line

Paste this into Claude Code or the ChatGPT desktop app (Codex):

```
Install Biologix from https://github.com/otunmartins/biologix-platform
```

Your agent installs the plugin and connects to the hosted service. Approve the
permissions it asks for, restart the app when prompted, then ask for a run:

```
Run a full Biologix discovery for insulin. Suggest the polymer candidates
yourself, compare two of them, and give me the downloadable report.
```

No account, no API key, no local simulation stack. Already using another MCP
client? The endpoint is plain Streamable HTTP with no authentication:

```
https://otunmartins--biologix-mcp-guest-serve-guest.us-east.modal.run/mcp
```

Compute is CPU only and the limits are shared across everyone using it, so treat
it as a demonstration. Prompts, limits and what the output should contain:
[docs/GUEST_TESTING.md](docs/GUEST_TESTING.md) · what your agent is told to do on
install: [docs/AGENT_INSTALL.md](docs/AGENT_INSTALL.md).

<p align="center">
  <a href="docs/assets/product_use.mp4">
    <img src="docs/assets/product_demo.gif" alt="Biologix AI: OpenCode agent running the biologics delivery discovery pipeline" width="920"/>
  </a>
</p>

<p align="center">
  <strong>Product demo</strong> — OpenCode TUI + <code>biologics-delivery-discovery</code> agent (preview loops; click for full recording).<br/>
  <a href="docs/assets/product_use.mp4">▶ Watch full demo (MP4, ~75s)</a>
  ·
  <a href="#try-it-in-one-line">Try it with no install ↓</a>
  ·
  <a href="#run-with-docker-recommended">Run it with Docker ↓</a>
</p>

---

## At a glance

| | |
|---|---|
| **Interface** | [OpenCode](https://opencode.ai) TUI + MCP tools (Cursor-compatible) |
| **Physics** | OpenMM matrix packing, minimization, PyMOL structure figures |
| **Chemistry** | PSMILES polymers, AiZynthFinder retrosynthesis, ADMET-AI |
| **Outputs** | `runs/<session>/` — reports, structures, JSONL audit trail |
| **Fastest start** | [One line in Claude Code or Codex](#try-it-in-one-line) — nothing to install, no Docker, no conda |
| **Run it yourself** | Pre-built Docker image, or a local conda install |
| **No install at all** | Hosted MCP endpoint — connect Claude or ChatGPT to a URL ([below](#use-it-without-installing-anything)) |

**Pipeline (one session, one biologic):**

```
biologic name/PDB → candidates → OpenMM screening → retrosynthesis →
monomer ADMET → excipient compliance → compiled report + audit trail
```

Session state persists under `runs/<session_id>/` (`discovery_world.json`, funnel checkpoints, append-only audit JSONL). If the chat disconnects, `get_funnel_context` resumes from the last checkpoint.

See [Publications](#publications) for preprints.

### Quick start (Docker)

```bash
mkdir -p runs papers
curl -fsSL https://raw.githubusercontent.com/otunmartins/biologix-platform/main/scripts/docker_ghcr_run.sh -o docker_ghcr_run.sh
bash docker_ghcr_run.sh
```

Image: `ghcr.io/otunmartins/biologix-ai:0.5.27` — full options in [Run with Docker](#run-with-docker-recommended).

---

## Contents

- [Try it in one line](#try-it-in-one-line)
- [At a glance](#at-a-glance)
- [Use it without installing anything](#use-it-without-installing-anything)
- [Version history](#version-history)
- [Run with Docker (recommended)](#run-with-docker-recommended)
- [Quick start (without Docker)](#quick-start-without-docker)
- [MCP tools](#mcp-tools)
- [OpenMM: skip for fast iterations](#openmm-screening-is-expensive--skip-it-for-quick-iterations)
- [Publications](#publications)
- [Documentation](#documentation)

---

## Use it without installing anything

The platform also runs as a hosted MCP server, so an MCP client drives the same
pipeline over HTTP. Nothing to clone, no conda environment, no GPU of your own.

**Paste this into Claude Code or Codex:**

```
Install Biologix from https://github.com/otunmartins/biologix-platform
```

Your agent installs the plugin and connects to the hosted CPU service. Approve
any permissions it asks for, then restart the app when prompted. No account, no
API key, and no local simulation stack —
[what the agent is told to do](docs/AGENT_INSTALL.md).

Then ask for a run:

```
Run a full Biologix discovery for insulin. Suggest the polymer candidates
yourself, compare two of them, and give me the downloadable report.
```

**Public endpoint — no account, CPU only.** Add this as a custom connector in
Claude or ChatGPT and ask for a discovery run:

```
https://otunmartins--biologix-mcp-guest-serve-guest.us-east.modal.run/mcp
```

It serves the full discovery protocol: literature mining, PSMILES validation,
library screening, OpenMM evaluation on CPU, retrosynthesis from cited
reactions, excipient compliance, and a downloadable report with structures. A
run is bounded — CPU only, targets up to 15,000 atoms, and limits shared across
everyone using it — so treat it as a demonstration rather than a work queue.
Setup, prompts and what to expect: [docs/GUEST_TESTING.md](docs/GUEST_TESTING.md).

**Private endpoint — OAuth, CPU and GPU.** The same protocol with GPU
simulation, your own session volumes and an indexed paper library, behind OAuth
2.1 with dynamic client registration. Deployment, client setup and token
handling: [docs/REMOTE_MCP.md](docs/REMOTE_MCP.md).

Per-client setup files for Claude, Claude Code, Cursor, Antigravity, ChatGPT and
Grok are generated into [`clients/`](clients/README.md) from the protocol itself,
so they never drift from the server's behaviour.

> The model you connect writes the PSMILES and the reaction extractions. The
> server resolves structures, screens, simulates, builds retrosynthesis graphs
> and writes the report — and refuses to report a result it did not compute.

---

## MCP tools

The server exposes 25 protocol tools in a fixed order, and refuses a call that
skips a step, naming the tool it expects instead. Every result carries a
`protocol` envelope with the next required tool, its arguments and the
instructions for that step, so a client cannot silently wander off the pipeline.
The protocol itself is [`src/python/biologix_ai/protocol/PROTOCOL.md`](src/python/biologix_ai/protocol/PROTOCOL.md);
the full tool list is in [docs/MCP_SERVERS.md](docs/MCP_SERVERS.md). A few worth
knowing:

| Tool | What it does |
|------|-------------|
| `get_candidate_profile` | Single-call dossier: validate + ADMET + retro routes + compliance |
| `screen_candidate_library` | Batch screen up to 50 candidates with ADMET + compliance |
| `check_excipient_compliance` | EMA/FDA/GRAS lookup + immunogenicity SMARTS alerts |
| `save_funnel_context` / `get_funnel_context` | Named pipeline checkpoints for session resumption |
| `save_pipeline_stage` / `get_pipeline_audit` | Per-candidate GxP audit trail (21 CFR Part 11 style) |

---

## OpenMM screening is expensive — skip it for quick iterations

**`openmm_evaluate_psmiles`** runs Packmol matrix packing plus energy minimization (and optional short NPT) per candidate. That is the slowest step in the pipeline: on CPU or emulated `linux/amd64` (Docker on Apple Silicon), **one candidate can take minutes to hours**.

For **fast iteration** — literature mining, PSMILES validation, library screening, ADMET, retrosynthesis, excipient compliance — you can **optionally skip OpenMM** and still move the discovery loop forward:

- In OpenCode, tell the agent explicitly: *skip `openmm_evaluate_psmiles` this iteration* and run validate → `screen_candidate_library` → ADMET / retro / compliance only.
- Use **`get_candidate_profile`** or **`screen_candidate_library`** on a small batch without calling OpenMM.
- Re-run OpenMM on a shortlist once candidates look promising.

The default **`biologics-delivery-discovery`** agent includes OpenMM in its fixed Steps 1–6; steering it to omit that step is intentional and supported. See [docs/OPENMM_SCREENING.md](docs/OPENMM_SCREENING.md) when you want full physics-based ranking (and env vars to shorten smoke tests).

---

## Migrating from insulin-ai?

If you previously used `insulin-ai` (old name), see [docs/REBRAND_MIGRATION.md](docs/REBRAND_MIGRATION.md) for the one-time steps (conda env recreate, MCP key rename, env var prefix change).

---

## What you need

This section is for running the platform locally. The hosted service needs none
of it — see [Try it in one line](#try-it-in-one-line).

- **Conda or Mamba** — to install the simulation stack (OpenMM, RDKit, Packmol, psmiles). [Miniforge](https://github.com/conda-forge/miniforge) or Anaconda works.
- **An IDE with MCP** — Cursor is the main target; others that support MCP will work too.
- **Optional:** API keys for literature search (see [docs/SECURITY.md](docs/SECURITY.md)).

### OpenMM / RDKit are not installed until you use the conda env

**`pip install -r requirements.txt` alone does not install OpenMM, RDKit, pdbfixer, Packmol, or OpenFF Toolkit** (those are conda-forge binaries or not on PyPI). Until you run **`./install`** (or **`./install --conda-yml`** / **`mamba env create -f environment-simulation.yml`**), `python -c "import openmm"` will fail in a plain venv or a mismatched conda env.

Use the env named **`biologix-ai-sim`** (that is what `./install` and `scripts/run_mcp_server.sh` expect):

```bash
./install   # first time (default: chunked conda + pip)
mamba run -n biologix-ai-sim python -c "import openmm; print(openmm.__version__)"
```

If your shell shows a different env (for example `biologix-ai`), either activate `biologix-ai-sim` for screening or align that env with the same packages—see [docs/DEPENDENCIES.md](docs/DEPENDENCIES.md).

---

## Run with Docker (recommended)

> Docker is for running the whole platform **on your own machine** — your own GPU,
> your own session volumes, no shared limits. You do **not** need Docker, or
> anything else installed, to use the hosted service:
> [try it in one line](#try-it-in-one-line).

Pre-built images are published to **GHCR** — no conda, no `./install`, no local build unless you want one. The image runs on **Windows, macOS, and Linux**; Docker handles the OS difference.

### Prerequisites

1. **Docker installed and running**
   - [Docker Desktop](https://www.docker.com/products/docker-desktop/) on Windows or Mac (includes Compose).
   - Linux: Docker Engine + [Compose plugin](https://docs.docker.com/compose/install/linux/).
2. **Disk space** — ~10–15 GB for the pulled image.
3. **A terminal** — the container launches the **OpenCode TUI** in your shell (`stdin` + TTY required). Prefer **Terminal.app** or **iTerm** over the Cursor integrated terminal; some IDE terminals do not forward keyboard input to Docker TUIs reliably.
4. **OpenCode familiarity** — you should already know how to authenticate (`opencode auth login`), pick/switch models, and use the agent UI. This README does not teach OpenCode; see [opencode.ai](https://opencode.ai) docs.
5. **Network on first run** — slim images or missing data volumes may build the retrosynthesis precursor database (tiers 1–4). Full GHCR images already include this; Compose persists it in the `biologix-data` volume so later runs start immediately.
6. **Platform flag on ARM Macs** — the image is `linux/amd64` only. On Apple Silicon (and other ARM hosts) you **must** pass `--platform linux/amd64` on `docker pull` and `docker run` (Docker Desktop runs it under emulation).

No Anthropic (or other) API key is required before you start — configure the LLM inside OpenCode after the TUI opens.

### Pull the pre-built image and run

**Recommended release:** `ghcr.io/otunmartins/biologix-ai:0.5.27` (tag `v0.5.27`). Pin this tag for reproducible runs; `latest` and `0.5` move when new releases ship.

**Fastest start (no clone)** — from any directory where you want `runs/` and `papers/`:

```bash
mkdir -p runs papers

curl -fsSL https://raw.githubusercontent.com/otunmartins/biologix-platform/main/scripts/docker_ghcr_run.sh -o docker_ghcr_run.sh
bash docker_ghcr_run.sh
```

The launcher pulls `ghcr.io/otunmartins/biologix-ai:0.5.27` (or whatever `BIOLOGIX_AI_IMAGE` is set to), applies Rosetta-friendly CPU/timeouts on Apple Silicon, mounts `./runs` and `./papers`, and restores your host TTY when the container exits.

**Pin the image explicitly** (recommended after upgrading):

```bash
mkdir -p runs papers

curl -fsSL https://raw.githubusercontent.com/otunmartins/biologix-platform/main/scripts/docker_ghcr_run.sh -o docker_ghcr_run.sh
BIOLOGIX_AI_IMAGE=ghcr.io/otunmartins/biologix-ai:0.5.27 bash docker_ghcr_run.sh
```

**Apple Silicon** — pull with the platform flag first to avoid a slow first launch:

```bash
docker pull --platform linux/amd64 ghcr.io/otunmartins/biologix-ai:0.5.27
BIOLOGIX_AI_IMAGE=ghcr.io/otunmartins/biologix-ai:0.5.27 bash docker_ghcr_run.sh
```

**Optional API key at launch:**

```bash
BIOLOGIX_AI_IMAGE=ghcr.io/otunmartins/biologix-ai:0.5.27 bash docker_ghcr_run.sh -e ANTHROPIC_API_KEY=sk-ant-...
```

**What happens:** the entrypoint activates the conda env, seeds or builds retrosynthesis data on first run if needed, then starts **OpenCode** with the default **`biologics-delivery-discovery`** agent. Discovery outputs land in `./runs/` on your host. OpenMM structure figures use PyMOL ribbon + polymer sticks (`*_complex_chemviz.png`), not the matplotlib dot preview.

**Launcher notes:**

- Prefer **`curl … -o docker_ghcr_run.sh && bash docker_ghcr_run.sh`** over **`curl … | bash`** — piping stdin can break Docker `-it` on macOS.
- If the terminal shows gibberish like `35;90;1M` after `docker kill`, run **`reset`** in that tab, then relaunch.
- For **multi-hour discovery runs**, configure a paid LLM inside OpenCode (`opencode auth login`); avoid relying on the free Zen model (`big-pickle`) for long autonomous sessions.

**Other ways to run:**

```bash
# Option A — clone repo and use the launcher (same GHCR image, CPU quota + TTY restore)
git clone https://github.com/otunmartins/biologix-platform.git
cd biologix-platform
./scripts/docker_run.sh

# Option B — raw docker run (must set platform on ARM Macs + stability env vars)
trap 'printf "\e[?1000l\e[?1002l\e[?1003l\e[?1006l"; stty sane 2>/dev/null || true' EXIT
docker run --platform linux/amd64 -it --rm --init \
  -e OPENMM_CPU_THREADS=1 \
  -e BIOLOGIX_SKIP_ZINC_BRIDGE=1 \
  -e BIOLOGIX_TREE_TIMEOUT=300 \
  -v "$(pwd)/runs:/app/runs" \
  -v "$(pwd)/papers:/app/papers" \
  -v biologix-data:/app/data \
  ghcr.io/otunmartins/biologix-ai:0.5.27
```

**Windows (PowerShell)** — same flow; use `${PWD}` instead of `$(pwd)`:

```powershell
mkdir runs, papers -Force
docker pull --platform linux/amd64 ghcr.io/otunmartins/biologix-ai:0.5.27
docker run --platform linux/amd64 -it --rm --init `
  -e OPENMM_CPU_THREADS=1 `
  -e BIOLOGIX_SKIP_ZINC_BRIDGE=1 `
  -e BIOLOGIX_TREE_TIMEOUT=300 `
  -v "${PWD}/runs:/app/runs" `
  -v "${PWD}/papers:/app/papers" `
  -v biologix-data:/app/data `
  ghcr.io/otunmartins/biologix-ai:0.5.27
```

**LLM access:** sign in or attach a provider from inside OpenCode (`opencode auth login`, or your usual model/provider switch). Optional: pass a key at launch with `-e OPENAI_API_KEY=...` / `-e OPENROUTER_API_KEY=...` / `-e ANTHROPIC_API_KEY=...` if you prefer env-based auth.

### Alternative: build locally with Compose

If you are developing the image or GHCR is unreachable:

```bash
git clone https://github.com/otunmartins/biologix-platform.git
cd biologix-platform
docker compose build    # first build: ~20–40 min
./scripts/docker_compose_run.sh   # restores host TTY on exit (avoids mouse gibberish)
```

On Apple Silicon, Compose already targets `linux/amd64`; you may still see a platform warning — that is expected.

More detail: [docs/DOCKER.md](docs/DOCKER.md) (credentials, slim builds, troubleshooting, maintainer publish notes).

---

## Quick start (without Docker)

1. Clone this repo and run the installer from the repo root:

   ```bash
   ./install
   ```

2. Copy the MCP config and fix the paths:

   ```bash
   cp .cursor/mcp.json.example .cursor/mcp.json
   # Edit .cursor/mcp.json and replace /ABSOLUTE/PATH/TO/biologix-platform with your real path
   ```

3. Restart Cursor so it loads the MCP server.

For step-by-step instructions (including Windows), see [docs/MCP_GETTING_STARTED.md](docs/MCP_GETTING_STARTED.md).

---

## Install by platform

### macOS and Linux

From the repo root:

```bash
./install
```

**`./install`** builds **`biologix-ai-sim`**, installs **OpenMM + Packmol + OpenFF + MCP + retro/admet submodules + AiZynthFinder models** (default), and runs **`scripts/verify_install.sh`** — install fails loudly if anything is missing. Options: **`--skip-aizynth-models`**, **`--skip-submodules`**, **`--conda-yml`**, **`--pip-only`**.

Verify anytime:

```bash
bash scripts/verify_install.sh
```

Repair a partial install:

```bash
rm -f ~/.local/bin/micromamba
./install
```

Or create/update the env manually:

```bash
mamba env create -f environment-simulation.yml
# or low-RAM equivalent:  bash scripts/install_biologix_ai_sim_lowmem.sh
```

The environment is named **`biologix-ai-sim`**. You don't need to activate it to use MCP—the launcher script does that for you.

After install, launch OpenCode in this repo:

```bash
biologix-ai          # or: ./run
```

If the solver fails with **`libgfortran 1.0`** or unsatisfiable **packmol**, remove the legacy **`omnia`** channel (**`bash scripts/fix_conda_channels_for_biologix_ai.sh`**), then re-run **`./install`**. If you use **`./install --conda-yml`** and conda is **`Killed`** during **Solving environment**, use the default **`./install`** (chunked) instead. Details: [Dependencies — Troubleshooting](docs/DEPENDENCIES.md#troubleshooting-conda-solve-failures).

### Windows

The screening stack (OpenMM, Packmol, bash scripts) does **not** run on native Windows. Use **WSL2** (Windows Subsystem for Linux):

1. Install [WSL2 and Ubuntu](https://apps.microsoft.com/store/detail/ubuntu/9PDXGNCFSCZV).
2. Open a Ubuntu terminal and clone the repo inside Linux (e.g. `~/biologix-platform`).
3. Follow the same steps as macOS/Linux. In `.cursor/mcp.json`, use paths like `/home/yourname/biologix-platform/...`, not `C:\...`.

Full details: [docs/MCP_GETTING_STARTED.md](docs/MCP_GETTING_STARTED.md#windows-users-use-wsl2).

---

## Connect the MCP server in Cursor

1. Copy `.cursor/mcp.json.example` to `.cursor/mcp.json`.
2. Replace every `/ABSOLUTE/PATH/TO/biologix-platform` with the absolute path to your clone (e.g. `/Users/jane/biologix-platform` or `/home/jane/biologix-platform`).
3. Set `PAPER_DIRECTORY` and `PYTHONPATH` in the `env` block to point at your repo (the example shows the pattern).
4. Restart Cursor (Cmd/Ctrl+Shift+P → "Reload Window").

The MCP server runs via `scripts/run_mcp_server.sh`, which uses the `biologix-ai-sim` conda env automatically.

---

## Verify the setup

From a terminal:

```bash
mamba run -n biologix-ai-sim python scripts/diagnose_openmm_complex.py '[*]COC[*]'
```

You should see energies printed. If this fails, Packmol or OpenMM may be missing—see [docs/DEPENDENCIES.md](docs/DEPENDENCIES.md).

---

## New: Retrosynthesis & ADMET Pipeline

Now on `main`:

- **`prepare_retrosynthesis`** / **`submit_retro_extractions`** / **`plan_retrosynthesis`** — Agent-backed polymer retrosynthesis (OpenCode LLM extracts literature; no separate OpenAI key). AiZynthFinder enriches monomer routes. Run `bash scripts/setup_aizynthfinder.sh` once for monomer planning models.
- **`check_monomer_admet`** — SMARTS structural alerts + ADMET-AI predictions (hERG, hepatotoxicity, mutagenicity) on residual monomers.
- **`compile_results`** — Full pipeline: retrosynthesis + ADMET + composite ranking + narrative report.
- **FastAPI** — `POST /retrosynthesis/plan`, `POST /admet/screen`, `POST /pipeline/compile` at `http://localhost:8000/docs`.

### Installation (vendored tools)

**Included in `./install` by default** (submodules, AiZynthFinder package, ADMET-AI, model download). To verify:

```bash
bash scripts/verify_install.sh
```

Manual repair only if `./install` was skipped or interrupted:

```bash
bash scripts/install_submodules.sh
bash scripts/setup_aizynthfinder.sh   # ~800MB models
```

---

## Publications

| Paper | Description | Build |
|-------|-------------|-------|
| [Revised insulin manuscript (PDF)](paper/insulin/revised-manuscript.pdf) · [Original arXiv preprint](https://arxiv.org/abs/2605.18831) | Under peer review. Physics-grounded agentic discovery benchmark (insulin, RL/BO comparison). | `cd paper/insulin && ./compile_main.sh` |
| Biologics AI showcase (preprint) | End-to-end platform demo: any biologic + agent-backed retrosynthesis (insulin + adalimumab, 5 iterations each) | [biologix-paper](https://github.com/otunmartins/biologix-paper) |

Insulin benchmark source: [`paper/insulin/main.tex`](paper/insulin/main.tex). Biologics showcase: standalone repo (Overleaf-ready). Shared bibliography for insulin: [`paper/shared/references.bib`](paper/shared/references.bib). Layout: [`paper/README.md`](paper/README.md).

---

## Version history

**Docker images.** Tagged releases publish `ghcr.io/otunmartins/biologix-ai`. The
`v0.5.x` series through to **v0.5.27** (17 Jun 2026) brought the image to a working
state: PyMOL structure rendering for OpenMM output, the resumable Molport
precursor tier, retrosynthesis subprocess timeouts, and a series of MCP and
OpenMM hang fixes. Pin `0.5.27` for reproducible runs.

**Hosted private service** (`biologix-mcp`, OAuth, CPU and GPU):

| | Date | What changed |
|---|---|---|
| v1–v5 | 28 Sep 2026 | First hosted deployment and its initial corrections |
| v6 | 9 Dec 2026 | Verify the image before publishing; workers keep their own OpenMM platform and timeout; dependency pins that had broken the build |
| v7 | 10 Dec 2026 | Per-candidate structure files stop overwriting each other; monomer prior art in the report |
| v8 | 10 Dec 2026 | The seven client-driven fixes below |

**Hosted guest service** (`biologix-mcp-guest`, no account, CPU only):

| | Date | What changed |
|---|---|---|
| v1 | 9 Dec 2026 | First public endpoint: literature, one-shot discovery, single simulation, result check |
| v2 | 10 Dec 2026 | The full 25-tool protocol behind signed run handles, with per-step limits matching the private server |
| v3 | 10 Dec 2026 | Monomer prior art in the report |
| v4 | 10 Dec 2026 | Seven fixes found by driving the pipeline as a real MCP client: `await_biologix_job` honours `wait_s`; registering a precursor clears its blocker instead of looping; the precursor argument arrives as a filled JSON template; bulk commodity chemicals added and registration made run-wide; a candidate whose only screening warning is missing excipient precedent still reaches simulation; the readable material name survives; a failed prior-art write is reported rather than silent |

## Documentation

| Document | What it covers |
|----------|----------------|
| [MCP Getting Started](docs/MCP_GETTING_STARTED.md) | Full setup, WSL, Cursor config, troubleshooting. |
| [MCP Tool Reference](docs/MCP_SERVERS.md) | What each MCP tool does and what it needs. |
| [Hosted MCP server](docs/REMOTE_MCP.md) | Deploying it, OAuth, signed downloads, connecting each client. |
| [Guest connector testing](docs/GUEST_TESTING.md) | Using the public endpoint: setup, prompts, limits. |
| [API Reference](docs/api_reference.md) | The FastAPI surface for the retrosynthesis and ADMET routes. |
| [PSMILES Guide](docs/PSMILES_GUIDE.md) | Polymer notation and writing valid PSMILES. |
| [OpenMM Screening](docs/OPENMM_SCREENING.md) | How screening works, env vars, structure outputs. |
| [Dependencies](docs/DEPENDENCIES.md) | Conda env contents, Packmol, PyMOL, reporting libs. |
| [Security](docs/SECURITY.md) | API keys, where to put secrets, rotation. |
| [Project Structure](docs/PROJECT_STRUCTURE.md) | Repo layout, where code and config live. |
| [Summary Report Style](docs/SUMMARY_REPORT_STYLE.md) | How agent-written discovery reports are formatted. |
| [Third-Party Benchmarks](docs/THIRD_PARTY_BENCHMARKS.md) | Wisconsin and IBM benchmark adapters in `extern/`. |

---

## Other commands

**Optuna benchmark** (no MCP, same env):

```bash
mamba run -n biologix-ai-sim python benchmarks/optuna_psmiles_discovery.py --seed '[*]OCC[*]' --n-trials 5
```

**Matrix screening** (Packmol + OpenMM):

```bash
mamba run -n biologix-ai-sim python scripts/run_openmm_matrix.py '[*]CC[*]'
```
