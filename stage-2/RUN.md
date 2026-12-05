# Dispatch — stage 2: build and run

The service is Python 3.12 standard library only; the image needs nothing at run time
beyond itself. From the repository root:

```sh
docker build -t dispatch-stage-2 stage-2
docker run -d --name dispatch-stage-2 -e PORT=8080 -p 18080:8080 dispatch-stage-2
curl -s http://127.0.0.1:18080/health    # {"status":"ok"} once ready
```

- `PORT` (default 8080) is the port the service listens on inside the container, on all
  interfaces; publish it on any free host port (18080 above).
- State lives under `/data` in the container (`DATA_DIR`). It survives a restart of the
  container, including `docker kill --signal KILL` followed by `docker start`.
- `DISPATCH_POLICY` selects the dispatch policy. The default is `idle-takes-over-late`
  (experiment S2-E3: the starting policy plus an idle courier taking a planned order it makes
  less late). `reference`, the stage-2 starting policy (plans of stops per courier), and
  `idle-takes-over` (S2-E1) stay selectable.
- The operations console is at `http://127.0.0.1:18080/console`. It is served by the service
  itself and loads nothing from another host; type the ops token and choose **Open**.
- `POST /_test/import` accepts documents exported by this service and by the stage-1
  service (`GET /_test/export` of `dispatch-stage-1`), so a stage-1 day can be upgraded.

Stop and remove: `docker rm -f dispatch-stage-2`.

## Tests

Unit and in-process API tests (no container needed). The upgrade tests run the frozen
stage-1 service from `../stage-1` (or `DISPATCH_STAGE1_DIR`) in a subprocess to produce
real stage-1 exports:

```sh
python3 -m pytest stage-2/tests/test_engine.py stage-2/tests/test_api.py
```

The browser check of the console needs Playwright with Chromium
(`pip install playwright && python -m playwright install chromium`); it starts the
service in-process on a free local port. `DISPATCH_EVIDENCE_DIR=<dir>` keeps screenshots:

```sh
python3 -m pytest stage-2/tests/test_console.py
```

The same API and console tests over HTTP against the running container, including a
`kill -9` restart of it:

```sh
DISPATCH_URL=http://127.0.0.1:18080 DISPATCH_CONTAINER=dispatch-stage-2 \
  python3 -m pytest stage-2/tests/test_api.py stage-2/tests/test_console.py
```

`DISPATCH_HEAVY=1` makes `test_ten_exports_and_forty_reads_in_flight` play a full-size day
first (300 restaurants, 200 couriers, 5,000 orders) and hold every request of the burst to
1 s; it takes several minutes.

Design notes (concurrency, durability, idempotency, state transfer, the console):
`DESIGN.md`.
