# Dispatch — stage 1: build and run

The service is Python 3.12 standard library only; the image needs nothing at run time
beyond itself. From the repository root:

```sh
docker build -t dispatch-stage-1 stage-1
docker run -d --name dispatch-stage-1 -e PORT=8080 -p 18080:8080 dispatch-stage-1
curl -s http://127.0.0.1:18080/health    # {"status":"ok"} once ready
```

- `PORT` (default 8080) is the port the service listens on inside the container, on all
  interfaces; publish it on any free host port (18080 above).
- State lives under `/data` in the container (`DATA_DIR`). It survives a restart of the
  container, including `docker kill --signal KILL` followed by `docker start`.
- `DISPATCH_POLICY` selects the dispatch policy. The default is `idle-takes-over`.
  `DISPATCH_POLICY=reference` selects the spec's §12 starting policy, the zero mark of the
  score. The other registered names are rejected experiments, kept for the record.

Stop and remove: `docker rm -f dispatch-stage-1`.

## Tests

Unit and in-process API tests (no container needed):

```sh
python3 -m pytest stage-1/tests
```

The same API tests over HTTP against the running container, including a `kill -9`
restart of it:

```sh
DISPATCH_URL=http://127.0.0.1:18080 DISPATCH_CONTAINER=dispatch-stage-1 \
  python3 -m pytest stage-1/tests/test_api.py
```

Design notes (concurrency, durability, idempotency, state transfer): `DESIGN.md`.
