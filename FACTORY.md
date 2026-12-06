# Corda — Dispatch Software Factory

**Event:** BAND Dark Factory Buildathon: Tel Aviv  
**Owner:** Yonatan Levin · **Track:** Dispatch  
**Run:** 5 December 2026 · **Band room:** Dispatch 2026-12-05

## 1. What this factory delivered

Corda is a four-seat software factory named after its coordinator seat. The other seats are two builders and an independent verification seat. One human dispatch started all four stages. The seats divided implementation, reviewed committed work, rejected unsuccessful experiments, and produced a frozen service revision for each stage. The operator's subsequent isolated run of the organizers' shipped checks reported that all four folders claimed their own stage, with a share of 1.0 each.

The measured delivery time was **7 h 47 min 54 s**, including two usage-limit stalls. Cost was **$208.58 at the organizers' kit list prices** for the eight run sessions; **Band Desktop displayed $231** for the room. Recovery required four runtime restarts and one account change outside the room. The run also has two material departures from the participant guide: early exposure to later-stage simulator material, and handoffs that referenced the original task instead of repeating it. These are documented below alongside the results.

## 2. Seats and ownership

Every seat used **Claude Code**, model **`claude-opus-5-5`**, with **`Effort: xhigh`** declared in its mandate. The runtime effort value was 40, previously calibrated as `xhigh`.

| Seat | Mandate | Responsibility in this run | Recorded contributions |
|---|---|---|---|
| **Corda** | [corda.md](mandates/corda.md) | Coordinate work, relay requirements, inspect implementation, apply the dispatch and mandates' acceptance rules, and report each frozen stage. | 72 seat messages; no code commits. |
| **Builder A** | [builder-a.md](mandates/builder-a.md) | HTTP service, storage, operations console, and implementation of policy experiments. | 46 seat messages; 15 commits. |
| **Builder B** | [builder-b.md](mandates/builder-b.md) | Engine, domain rules, starting policy, measuring tool, and measurement of experiments. | 52 seat messages; 11 commits. |
| **Reviwer** | [reviwer.md](mandates/reviwer.md) | Independently verify committed work and report findings. Its profile had no permission rule to edit the result repository. | 27 seat messages; no code commits. |

Exactly these four seats participated. The room contains 197 seat text messages and 2,863 tool calls. All six pairs of seats exchanged mentions in both directions. The substantive collaboration evidence is the division of code between both builders and the rejection and repair trails in section 5.

Throughout this document, **the operator** means Yonatan Levin working with a separate Claude Code session outside the four-seat room. That session assisted with setup, dispatch preparation, monitoring, runtime recovery, and post-run checks. It sent no room message after the initial dispatch and wrote no stage-folder code.

## 3. Stand up the factory

The setup used Band Desktop, four Windows Claude Code profiles, WSL, Git, Python 3.12, and a running Docker daemon. Run the organizers' harness from Linux or WSL. The preparation run from native Windows passed Windows-style paths into the test container and errored at every stage. The service itself uses the Python 3.12 standard library.

1. **Separate the working locations.** Keep the organizers' checkout, the result Git repository, and an evidence directory distinct. The checkout supplies specifications and evaluation tools. The result repository holds mandates and complete stage folders. The evidence directory holds measurements, review reports, and temporary outputs.
2. **Create and bind the four seats.** Use the literal names in section 2, bind the corresponding mandate before dispatch, and add every seat to a fresh room. Give each seat its own starting directory and `.claude/settings.local.json` profile. Route assignments through explicit seat mentions; split long handoffs into numbered messages.
3. **Configure permissions and identity.** The run used `dontAsk` mode and one authorized `wsl.exe` command prefix per profile. Configure access to the intended working locations and keep Reviwer unable to edit product code. Assign each seat a distinct Git name and a non-personal address on `dispatch.invalid` before its first commit.
4. **Start without practice memory.** Disable automatic memory, the advisor, and plugins; the run profiles disabled twelve plugin identifiers and enabled none. Set `claudeMdExcludes` to exclude all files. No `CLAUDE.md` or other outside instruction-file text was loaded in the eight run sessions. Ambient connector/server instructions and an account reminder remained; their tools were refused.
5. **Check readiness before the run.** Confirm that all seats can receive addressed messages, read their permitted locations, and perform their assigned work. Verify Docker access and Git identity. Use separate preflight rooms, then start the judged work in a fresh room and result repository.
6. **Dispatch the task and constraints.** Supply the working locations, specification paths, evaluation objective, environment, stage-order rule, and measurement budget. Leave product implementation design to the seats. The submitted dispatch also prescribed the simulator, baseline measurement, reconfirmation of carried changes, and the switch-off and fallback rules. It named all four specification files in one message and delegated stage progression to Corda.
7. **Preserve the evidence.** Keep the builders' original history and complete stage folders. Export the whole Band room and generate `usage.json` with the organizers' usage tool. The [participant guide](https://github.com/band-ai/tlv-buildathon-2026/blob/6a0e0257285c5ae698f40dca68d0b7117e1adda4/docs/participant-guide.md) defines the required package and checks; the [README](README.md) gives the execution commands.

For a future run, also apply the two corrections in section 10: paste the complete task into every delegated handoff, and restrict access to simulator material by stage.

## 4. Workflow and design choices

The human dispatch was sent at **2026-12-05T14:56:18Z**. It named the four specification files, quoted the organizers' Dispatch scoring description, and supplied the time budget and environment. Product architecture and implementation were left to the band. The operator's dispatch prescribed the measurement framework: use the simulator, measure the starting policy first, measure every carried change again, apply the switch-off and fallback rules, and observe the time caps. The band applied that framework. Corda opened the specifications sequentially, delegated implementation and verification, and reported a frozen revision before moving on. There were no operator checks between stages.

Corda's stage messages contained every specification line newly introduced in that stage: 112, 91, 51, and 78 lines. The original task was referenced through its saved `dispatch.txt`, rather than repeated. That reference was allowed by the dispatch but falls short of the guide's requirement to paste the complete task and specification into each delegated handoff.

Each stage had a reviewed fallback. The dispatch and mandates supplied the acceptance rules before measurement: a stage-specific or carried change that was not confirmed again was switched off, and the fallback shipped when no better candidate was confirmed. Design days and sealed confirmation days were separate. The dispatch capped measurement work at 100 minutes in Stage 1 and 45 minutes in each later stage, counted from the recorded fallback.

| Choice | Reason | Cost or trade-off |
|---|---|---|
| Two builders, one coordinator, one independent verification seat | Divide implementation while keeping coordination and verification explicit. | Four active contexts require more handoffs and model usage; seat count alone establishes no quality advantage. |
| Reviwer cannot edit product code | Findings return to the responsible builder and remain traceable. | Repairs require another handoff and verification cycle. |
| Acceptance rules supplied by the dispatch and mandates, with a reviewed fallback | Prevent a promising average from overriding unacceptable regressions. | Some locally promising changes are discarded; Stage 2 provides a concrete example. |
| Separate design and confirmation days | Test whether a candidate survives days not used to design it. | Extra simulation work and a finite confirmation sample. |
| Measurement time limits | Bound experimentation and leave a deliverable fallback. | Potential improvements can remain unexplored. |
| One dispatch for all stages | Let the seats manage progression without operator approval between stages. | Correct sequencing and recovery depend on the seats and their access controls. |
| Use Claude Code for all four seats | The planned three Codex seats could not run because their workspace had reached its spend cap; the owner kept the cap in place. | Review shares the same model family, and the shared Claude account limit caused two recorded usage-limit stalls. |

## 5. How review changed the delivered work

### Stage 2: reject a positive average and ship the fallback

Candidate **S2-E1** averaged **+6.37** on eight locally scored days, but two days—`S2-small-busy` and `B2-very-busy`—fell below the reference. The acceptance rule in the operator's dispatch and the mandates forbade that regression. Builder B measured the candidate and posted the rejection at **19:27:30Z**; Corda confirmed it at **19:29:00Z** and allowed one rework, **S2-E3**. That rework was also rejected.

Builder A implemented the experiments in commits `06d1fdf` and `795fdb2`; Builder B owned their measurement. The final Stage 2 commit, `1ef7d3e886801fc7e7340153321bfab035bcfc82`, reverted both. Its `stage-2/` tree is identical to the reviewed fallback at `cee1aa9eb764c25500a42c186f3f890d84489278`. The rejection therefore changed what shipped.

### Stage 3: catch missing requirements before independent review

Builder B's first engine commit, `31f4e55`, missed two requirement points labelled **K1** and **K2**, which Corda had relayed 21 minutes earlier. Corda found the omission by reading the code. Commit `8c2dc77` corrected it before review. Corda recorded the repair in the Stage 3 report at **21:33:12Z**.

### Stage 4: verify both the fallback and the final candidate

Corda's final report records Reviwer's independent checks on the fallback: the organizers' harness in host and isolated modes for Stages 1–4, **123 inline HTTP black-box checks with zero failures**, and an upgrade from a real Stage 3 export.

For the frozen candidate, the report records passing host and isolated harness checks, **100 inline HTTP black-box checks with zero failures**, the builders' **324 tests passing on a clean archive**, and a code inspection with no defect found. These are separate check sets on different revisions; they are not one combined count of unique tests.

### Experiment outcomes across the four stages

| Stage | Decision | Seats' reported confirmation result |
|---|---|---|
| 1 | Keep `idle-takes-over`; reject five other candidates. | Mean gain +6.14 over 4 sealed days. (Day 5 could not be scored. The starting policy already earned the full sum of order prices there (15,352,500 of 15,352,500), so there was nothing to gain.)|
| 2 | Reject S2-E1 and S2-E3; freeze the reviewed fallback. | S2-E1 failed the dispatch and mandates' no-regression rule despite its positive mean. |
| 3 | Keep `replan-scheduled`. | Mean gain +8.21 over five sealed days. |
| 4 | Reimplement `replan-scheduled` for the new requirements and confirm it again. | Mean gain +8.53 over five sealed days; +7.01 over eleven design days; no day below the reference. |

These gains are the seats' local evaluator values against their own reference builds. No conversion to percentage improvements or official Dispatch points is claimed. The judges' private-day score is not known.

## 6. Preparation failures, stalls, and recovery

Preflight work on **5 December**, before this room's dispatch, exposed six setup problems. The largest was provider capacity: the planned team had three Codex seats and one Claude Code seat, but at approximately **10:40 local time (UTC−3)** every Codex turn failed with a workspace spend-cap error. The owner retained the cap and moved Corda, Builder B, and Reviwer to Claude Code. All four seats passed preflight at approximately **11:45**.

The other five problems were seats missing context unless explicitly addressed, missing Git identities, doubled backslashes lost during shell transport, plugin instructions loading into seat contexts, and shared-folder access that allowed the verification seat to edit code. The resulting setup used explicit mentions, per-seat identities and profiles, disabled plugins, and a restricted Reviwer profile. The shell-transport failure also makes comparison of the intended and stored dispatch a necessary preparation check.

During the run, four seats shared the machine's Claude usage limit with the operator's separate Claude Code session. The limit was reached twice. The operator, assisted by that session, performed recovery outside the room; it was not autonomous recovery by the seats.

| Stall, local time (UTC−3) | Observed effect | Outside action |
|---|---|---|
| 13:31:52–approximately 15:23; about 1 h 52 min | The room fell silent and queued handoffs remained unsettled after runtime errors. | Reviwer restarted at 15:22:47, Builder A at 15:23:34, and Builder B at 15:23:51. |
| 17:46:11–17:58:20; about 12 min | A second usage-limit interruption. | Reviwer restarted again; the machine's Claude sign-in changed to a second account at approximately 17:55. |

Total intervention was **four runtime restarts and one account change**, with approximately **2 h 04 min stalled**. No additional human room message was sent. The pauses remain included in delivery time. Machine memory was also constrained; the runtime stopped a watcher twice.

## 7. Measured time and model cost

The guide measures delivery from the first to the last seat text message, including pauses.

| Measure | Recorded value |
|---|---|
| First seat text | 2026-12-05T15:05:06.737Z |
| Last seat text | 2026-12-05T22:53:00.413Z |
| Delivery time | **7 h 47 min 54 s**, rounded to the nearest second |
| Human dispatch to Stage 4 final | 7 h 51 min 11 s |
| Human dispatch to Corda's final report | 7 h 56 min 42 s |
| Usage-log window | 2026-12-05T14:56:27.941Z–22:53:17.282Z |

The organizers' usage tool aggregated **eight run-room session logs**, all for `claude-opus-5-5`: Corda 1, Builder A 2, Builder B 2, and Reviwer 3. Restarts created additional sessions. **Twelve other logs were excluded**: six preflight sessions—four started at 11:37 local time (14:37Z) and two at 11:50 (14:50Z)—and six sessions started about three hours after the final report. None of those twelve belonged to the submitted run room.

| Token category | Tokens | Kit price per million tokens | Extended cost, USD |
|---|---:|---:|---:|
| Input | 5,060 | $4.00 | $0.020240 |
| Cache write | 7,320,849 | $5.00 | $36.604245 |
| Cache read | 553,369,673 | $0.20 | $110.673935 |
| Output | 3,063,975 | $20.00 | $61.279500 |
| **Total, rounded** | | | **$208.58** |

The table gives the reproducible calculation at the organizers' kit list prices: **$208.58**. **Band Desktop's room header displays $231**, also visible in the video. These are two cost estimates with different reported totals; neither is verified provider-billed spend. The token table covers the eight run sessions, excluding preparation, later documentation, and post-run measurement.

## 8. Frozen output and verification

The final frozen service revision is `f26a232c4289f5d502e46ef3437791bf5d7ae068`.

| Stage | Frozen revision | Final time, UTC−3 | Operator's post-run isolated result |
|---|---|---|---|
| 1 | `23a3840ec4932e2f55913d839b2cfffa1d903873` | 13:19:05 | Claims Stage 1; share 1.0. |
| 2 | `1ef7d3e886801fc7e7340153321bfab035bcfc82` | 16:39:44 | Claims Stage 2; share 1.0. |
| 3 | `d42e360cd7692a642e953bbc639c2d6f6b8f6482` | 18:32:25 | Claims Stage 3; share 1.0. |
| 4 | `f26a232c4289f5d502e46ef3437791bf5d7ae068` | 19:47:29 | Claims Stage 4; share 1.0. |

The operator ran those isolated checks **after the room's run**, on the frozen service revision. Separately, the operator followed each stage's `RUN.md` from a clean copy: all four built and returned `{"status":"ok"}` from `/health`. Stages 2–4 served `/console`. Each stage has its own source, tests, Dockerfile, and run instructions; Stage 4 also includes [DESIGN.md](stage-4/DESIGN.md) and [ENGINE.md](stage-4/ENGINE.md).

The shipped checks are only a portion of the organizers' full suite. On **6 December**, the organizers' offline package check reported **no problems** on a scratch clone containing the earlier versions of `README.md` and `FACTORY.md`, the full `room.json`, and the generated `usage.json`. That result covers gates **1 and 2 and the mandate portion of gate 4** for the checked clone. Gate 3—building and serving Stage 1—was demonstrated separately by the isolated run and the clean-copy run instructions. The package-check pass predates the final documentation edits here.

### Known service limitations and unverified cases

Under stress with **10 concurrent exports and 40 reads at 5,000 orders**, Stage 1's export, protected by a global lock, peaked at **0.83–0.999 seconds**. The simulator sends one request at a time; the concurrent result shows little margin against a one-second target under that heavier workload.

Corda's final report in the room also records these retained limitations and deviations:

| Area | Recorded behavior |
|---|---|
| Report validation | An empty `order_id` in a report returns **409** instead of **422**. |
| HTTP error handling | HEAD, OPTIONS, and a malformed request line receive the Python `http.server` HTML response page. |
| Idempotency | Request comparison uses the raw, percent-encoded path. |
| Export size and locking | A Stage 2 export reached **11.4 MB at 5,000 orders**. The first export after a change is built under the lock. |
| Undo after import | Undoing a stop report made before importing an older-stage export returns **`409 wrong_state`**. This is a known deviation from the specification. |

The band did **not verify** the hidden judge checks, power-loss durability, or the **`DISPATCH_HEAVY=1`** run. Terminating a process with `kill -9` cannot discard the operating system's page cache, so it does not establish durability through power loss. These are unverified cases, not reported test failures.

### Post-run practice measurement

The operator also evaluated the frozen entry after the run on **64 simulated practice days**. The local evaluator reported an overall value of **5.23**, with stage values **9.06, 2.95, 3.71, and 5.21**. There was no broken day or request over one second; the slowest measured request was **0.060 seconds**. These values retain the local evaluator's scale and are not an official score. They use a different reference and day set from the seats' confirmation gains in section 5.

## 9. Boundaries and disclosures

### Human input and authorship

There was exactly **one human text message** in the room, sent through the command line under the owner's account. The room itself was created through the command line as Corda because that interface could not create it as the human; this explains the **"Started by Corda"** header. Corda addressed the human five times: task acceptance and four stage reports, all status messages with no input requested. The owner worked with a separate Claude Code session for setup, dispatch preparation, monitoring, the four restarts, and post-run checks. That session sent no further room message and wrote no stage-folder code. Outside-room intervention during the run is itemized in section 6; verification and practice-day measurement in section 8 happened afterward.

The repository history through the frozen service revision contains **28 commits**: 15 by Builder A, 11 by Builder B, and two by **Operator**. The Operator commits, `a9bc051` and `4edaad4`, predate the run and touch `mandates/` only. No human edited a stage folder. The audit found no merge commit, history rewrite in the reflog, or nested repository or link inside a stage folder. Every author and committer address **in those 28 commits** used `dispatch.invalid`. These submission documents were prepared after the run and are outside the 26 builder commits and measured room usage.

### Later-stage material reached seats early

The specification files were opened in order, after the preceding folder's last commit. This did **not** fully isolate later requirements: seats read parts of the shared simulator's `world.py`, which named later-stage features.

| Point in the run | Exposure recorded in tool output |
|---|---|
| Stage 1 | Corda at 14:59:58Z, Reviwer at 15:09:02Z–15:11:39Z, and Builder B at 15:17:42Z–15:17:47Z printed portions containing later-stage names or fields. Reviwer disclosed the later-field names at 15:30:27Z. The audited reads did not print the later-stage day-setting block. |
| Stage 2 | Builder B's search at 18:25:44Z printed the header, function names, and Stage 3/4 conditional lines. |
| Stage 3 | Builder B's broad search at 20:11:36Z printed Stage 4 features, including cancellations, a second restaurant, and couriers going offline. Builder B disclosed this at 20:17:36Z, about 64 minutes before the final Stage 3 commit. |

Corda told the seats at **20:18:01Z** to treat the Stage 4 information as unseen and recorded the incident in the Stage 3 report. That instruction could not undo the exposure. Reviwer's subsequent statement at **20:18:21Z** that it had never read the source conflicts with its earlier disclosure; its runtime had restarted between those statements. The record does not support a claim of complete stage isolation.

### Instructions, access, and private metadata

The eight session logs contain no outside instruction-file text, hook text, past-work text, or memory files, and no calls to skills, subagents, or web tools. Ambient connector/server instructions and an account reminder containing the owner's email remained in the seats' contexts. Five attempts to list the wider workspace after restarts were refused and returned no listing.

The full-scope `room.json` export was downloaded on **5 December at 23:32 local time**, with export timestamp **2026-12-06T02:32:48Z**, and contains **7,331 records**. A counts-only pattern scan found **no credential-shaped string and no personal email address**. It found the owner's Windows user-folder name **2,273 times in file paths**. The export is retained unchanged as evidence. A pattern scan is not a guarantee that every private value has been identified; the name-bearing paths remain in the export. This scan concerns the exported room, while the account reminder described above concerns the seat session contexts.

### Video and presentation

The run was not screen-recorded while it was happening. A **78-second video** was recorded on **6 December** from the finished room and the Stage 4 console in a browser. The room was navigated with its scrollbar and no message was sent. Its five scenes show the room start and single dispatch, Corda's handoffs and replies, Builder B's rejection of S2-E1, the console, and the result. The room portion is a replay of the completed run. A **five-slide presentation** was also prepared. The owner's name and names of other rooms are visible in the recording.

## 10. Reuse and changes for the next run

The reusable mechanism is the separation of coordination, implementation, and independent verification; explicit ownership; acceptance rules set before measurement; a reviewed fallback; and reports tied to committed revisions. For another problem, keep those roles and replace the task, specifications, evaluator, and acceptance criteria. The organizers' mandate check reported no track-vocabulary problem in these mandates. This run does not establish their performance in another domain.

Two corrections follow directly from the recorded failures. **Every delegated handoff must repeat the complete task and specification**, even when a saved task file is available. **Stage isolation must cover tools and their source as well as specification files**: provide only the current stage's allowed evaluation material, so a broad search cannot disclose later requirements. Preparation should also test the provider capacity available to all seats; a shared usage limit can stop otherwise independent workers at once.

The submission's evidence record is the original Git history, the complete Band room export, and the organizers' usage summary. Those records let another team distinguish what the seats built, what review changed, and where outside assistance was required.
