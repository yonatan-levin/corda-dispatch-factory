# Dispatch — stage 3: build and run

The service is Python 3.12 standard library only; the image needs nothing at run time
beyond itself. From the repository root:

```sh
docker build -t dispatch-stage-3 stage-3
docker run -d --name dispatch-stage-3 -e PORT=8080 -p 18080:8080 dispatch-stage-3
curl -s http://127.0.0.1:18080/health    # {"status":"ok"} once ready
```

- `PORT` (default 8080) is the port the service listens on inside the container, on all
  interfaces; publish it on any free host port (18080 above).
- State lives under `/data` in the container (`DATA_DIR`). It survives a restart of the
  container, including `docker kill --signal KILL` followed by `docker start`.
- `DISPATCH_POLICY` selects the dispatch policy. The default is `replan-scheduled`: the stage-3
  starting policy plus one re-placement of each scheduled order when its dispatch window opens.
  `DISPATCH_POLICY=reference` selects the starting policy itself (the stage-2 plans with
  traffic, shifts and the 1,800 s dispatch window).
- The operations console is at `http://127.0.0.1:18080/console`. It is served by the service
  itself and loads nothing from another host; type the ops token and choose **Open**.
- `POST /_test/import` accepts documents exported by this service and by the stage-1 and
  stage-2 services (`GET /_test/export` of `dispatch-stage-1` or `dispatch-stage-2`), so an
  earlier day can be upgraded: a block then takes 20 s all day and no courier has a shift.

Stop and remove: `docker rm -f dispatch-stage-3`.

## Tests

Unit and in-process API tests (no container needed). The upgrade tests run the frozen
stage-1 and stage-2 services from `../stage-1` and `../stage-2` (or `DISPATCH_STAGE1_DIR`,
`DISPATCH_STAGE2_DIR`) in a subprocess to produce real exports of those stages:

```sh
python3 -m pytest stage-3/tests/test_engine.py stage-3/tests/test_api.py
```

The browser check of the console needs Playwright with Chromium
(`pip install playwright && python -m playwright install chromium`); it starts the
service in-process on a free local port. `DISPATCH_EVIDENCE_DIR=<dir>` keeps screenshots:

```sh
python3 -m pytest stage-3/tests/test_console.py
```

The same API and console tests over HTTP against the running container, including a
`kill -9` restart of it:

```sh
DISPATCH_URL=http://127.0.0.1:18080 DISPATCH_CONTAINER=dispatch-stage-3 \
  python3 -m pytest stage-3/tests/test_api.py stage-3/tests/test_console.py
```

`DISPATCH_HEAVY=1` makes `test_ten_exports_and_forty_reads_in_flight` play a full-size day
first (300 restaurants, 200 couriers, 5,000 orders) and hold every request of the burst to
1 s; it takes several minutes.

Design notes (concurrency, durability, idempotency, state transfer, the console):
`DESIGN.md`; the engine and the policy: `ENGINE.md`.
