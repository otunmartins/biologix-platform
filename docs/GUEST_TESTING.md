# Testing the guest connector

The public endpoint is CPU-only and shares its limits across everyone using it:

- **2** new full discovery runs per UTC hour
- **8** single-call jobs per UTC hour (a separate pool)
- **2** CPU workers at a time
- 2 iterations and 80 steps per run; targets up to 15,000 atoms

A failed or abandoned run does not give its slot back, so plan the two runs.

## Connect

URL, with **no authentication**:

```
https://otunmartins--biologix-mcp-guest-serve-guest.us-east.modal.run/mcp
```

- **ChatGPT:** see [../clients/chatgpt/README.md](../clients/chatgpt/README.md), "Guest connector".
- **Claude:** Settings → Connectors → add a custom connector with that URL.

Already added it before? Reconnect it, so the chat loads the current tool list.

## Spend the cheap pool first

`simulate_biologic` and `find_biologix_literature` draw on the 8-job pool, **not**
the 2 run slots. Use one of them to prove the connection works before starting a
full run:

> Use the Biologix connector to run one CPU simulation of insulin with the polymer
> PSMILES `[*]OCC[*]`, then give me the download link.

That exercises sign-in-free access, the job polling, and a signed download in a
few minutes. If it works, the connector is healthy and both run slots are intact.

## The full run

> Use the Biologix connector to run a full discovery for insulin. Let it suggest
> the polymer candidates. Search the literature, compare two candidates with CPU
> simulations, check their synthesis, and give me the downloadable report.

Saying "let it suggest" is the point of the test: the client designs the repeat
units, and the server only validates, simulates and plans synthesis for them.

Expect **45 to 60 minutes**. About 20 of those are container startup, because
every step runs on a fresh CPU worker. The client should keep polling
`await_biologix_job` on its own; if it stops to summarize or asks whether to
continue, reply "continue". Long waits are normal and are not a failure.

## What to check in the result

- The candidates are plausible and literature-grounded, not generic.
- Each candidate has an interaction energy with `CPU` recorded as its platform.
- The ZIP holds `SUMMARY_REPORT.pdf` and one `*_complex_minimized.pdb` **per**
  candidate, not just one.
- Each candidate carries a **Prior art (monomer)** line. A PubChem miss is
  reported as a miss, not as proof of novelty.
- Synthesis is either a cited route or an explicit "awaiting evidence". Invented
  routes are a bug worth reporting.

## Known limitations

- **Literature results can be thin.** The server shares Semantic Scholar's
  unauthenticated pool, so searches can return HTTP 429. A run still completes,
  but with weaker evidence. An API key is pending.
- **GPU is refused**, not silently downgraded. Targets over 15,000 atoms need the
  private service.
- **Run handles and download links expire after 24 hours.** Download the ZIP
  during the session.
- A run handle is the only key to its results, so nobody else can read them, and
  the run cannot be resumed without it.
