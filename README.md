# Corda — Dispatch Software Factory

**Event:** BAND Dark Factory Buildathon: Tel Aviv  
**Owner:** Yonatan Levin · **Track:** Dispatch  
**Run:** 5 December 2026 · **Room:** Dispatch 2026-12-05

Corda is the factory name and the name of its coordinator seat. The factory built a food-delivery service through four cumulative stages: orders and dispatch, multi-order routes and an operations console, traffic and scheduling, then cancellations and two-restaurant orders. One human dispatch started the run; 197 seat messages followed.

The four seats were **Corda** (coordination), **Builder A** (HTTP service, storage, console, and experiment implementation), **Builder B** (engine, rules, starting policy, and measurement), and **Reviwer** (independent verification). All used Claude Code with `claude-opus-5-5` and declared effort `xhigh`. The builders made 26 commits. Two earlier Operator commits changed mandates only. The operator was Yonatan Levin working with a separate Claude Code session for setup, recovery, and post-run checks, without further room messages or stage-folder edits.

## Delivered stages

The frozen service revision is `f26a232c4289f5d502e46ef3437791bf5d7ae068`. After the run, the operator exercised it with the organizers’ shipped checks in isolated Docker. Each folder claimed its own stage with a reported share of **1.0**.

| Stage and instructions | Frozen revision | Isolated claim |
|---|---|---|
| [Stage 1](stage-1/RUN.md) | `23a3840ec4932e2f55913d839b2cfffa1d903873` | Stage 1 · 1.0 |
| [Stage 2](stage-2/RUN.md) | `1ef7d3e886801fc7e7340153321bfab035bcfc82` | Stage 2 · 1.0 |
| [Stage 3](stage-3/RUN.md) | `d42e360cd7692a642e953bbc639c2d6f6b8f6482` | Stage 3 · 1.0 |
| [Stage 4](stage-4/RUN.md) | `f26a232c4289f5d502e46ef3437791bf5d7ae068` | Stage 4 · 1.0 |

Each folder is a complete service with source, tests, a `Dockerfile`, and `RUN.md`. The operator also followed all four run instructions from clean copies: each returned `{"status":"ok"}` from `/health`. Stages 2–4 provide `/console`; Stage 1 has no console.

## Read the repository

| Path | Purpose |
|---|---|
| [FACTORY.md](FACTORY.md) | Setup, ownership, decisions, measured results, failures, and disclosures. |
| [mandates/](mandates/) | Instructions for Corda, Builder A, Builder B, and Reviwer, with runtime declarations. |
| [room.json](room.json) | Unchanged full-room export, containing 7,331 records. |
| [usage.json](usage.json) | Organizers' usage summary for the eight sessions belonging to the run. |
| [stage-1/](stage-1/) through [stage-4/](stage-4/) | The four stage-specific service snapshots. |
| [Stage 4 design](stage-4/DESIGN.md) and [engine](stage-4/ENGINE.md) | Implementation documentation. |

See the [recorded package status](FACTORY.md#8-frozen-output-and-verification) for the successful check on a scratch clone and its scope. Service execution and validation of the final submission package are separate checks.

## Run the app

Use Docker on Linux or WSL; the service uses the Python 3.12 standard library. From the submission root, this example starts a temporary Stage 4 service locally:

```bash
docker build -t corda-dispatch-stage4 ./stage-4
docker run --rm -e PORT=8080 -p 127.0.0.1:18080:8080 corda-dispatch-stage4
```

Open [health](http://127.0.0.1:18080/health) or the [operations console](http://127.0.0.1:18080/console). Follow each stage’s `RUN.md` for its full instructions. All four use host port 18080 by default, so run one at a time or select distinct host ports.

For a day loaded into the service, enter that day’s operations token and select **Open**. The console shows summary totals, courier status, shifts, loads and routes, and the order list. **Orders shown** filters the list by status; **Refresh** reloads the displayed state.

## Reproduce the checks

Run the organizers’ harness **inside Linux or WSL**, with Docker available, using the [participant guide](https://github.com/band-ai/tlv-buildathon-2026/blob/6a0e0257285c5ae698f40dca68d0b7117e1adda4/docs/participant-guide.md) to prepare the environment. The native-Windows isolated run failed during preparation because it passed Windows-style paths into the test container. From the competition checkout containing `harness/`, point to a fresh clone using paths valid inside Linux or WSL:

```bash
submission_repo="/absolute/path/to/submission-clone"
check_output="/absolute/path/to/new-check-output"

python -m harness check "$submission_repo" --track dispatch
python -m harness run --track dispatch --repo "$submission_repo" --all --mode isolated --out "$check_output"
```

The output directory must not already exist. The package check and the service run are separate checks. A next-stage probe can fail while a folder correctly claims its own stage.

## Trace the work and its limits

Match commit authors and hashes to the room’s handoffs and stage reports. Two concrete trails are Stage 2 experiments `06d1fdf` and `795fdb2`, both reverted by `1ef7d3e`, and Stage 3’s missed requirements in `31f4e55`, corrected by `8c2dc77`.

[FACTORY.md](FACTORY.md) documents two usage-limit stalls, four runtime restarts and one account change; early exposure to later-stage simulator features; and handoffs that pasted the specification but pointed to the saved task text. The measurement and acceptance rules came from the operator’s dispatch and the mandates; the band applied them.

The final report records these service limits:

- **Requests:** an empty report `order_id` returns 409 instead of 422; HEAD, OPTIONS, and malformed request lines receive Python `http.server` HTML responses; idempotency comparison uses the raw percent-encoded path.
- **Undo after import:** undoing a stop report made before importing an older-stage export returns `409 wrong_state`, a known specification deviation.
- **Exports:** the first export after a change is built under a lock. A Stage 2 export reached 11.4 MB at 5,000 orders, and Stage 1 export latency approached one second under concurrent stress.
- **Unverified by the band:** hidden judge checks, power-loss durability, and the `DISPATCH_HEAVY=1` run.

The shipped checks cover part of the full suite. Practice measurements are tied to their own days and references; the organizers’ private-day score is not known.

## Presentation materials

A 78-second video and five-slide deck were prepared for this entry. The video was recorded on 6 December from the finished room and the Stage 4 console; its room scenes replay the completed run, which was not captured live. No room message was sent while recording.
