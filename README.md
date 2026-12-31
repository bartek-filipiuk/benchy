# Benchy

Webhook bins for testing. Create a bin, point any webhook at its URL, read back exactly what arrived.

Three coding agents got the same task on this code: see [COMPARISON.md](COMPARISON.md) for the results and the branches.

```bash
uv sync
uv run uvicorn benchy.main:app --reload     # http://127.0.0.1:8000/docs
uv run pytest
uv run ruff check
```

```bash
curl -X POST localhost:8000/v1/bins -H 'content-type: application/json' -d '{"name": "orders"}'
# {"id": "…", "token": "…", "url": "http://localhost:8000/in/…", …}   the token is shown once
curl -X POST 'localhost:8000/in/<id>/stripe?live=1' -d '{"paid": true}'
curl localhost:8000/v1/bins/<id>/requests -H 'authorization: Bearer <token>'
```

## API

| Endpoint | Auth | What it does |
|---|---|---|
| `POST /v1/bins` | none | Create a bin (`name`, optional) |
| `GET /v1/bins/{id}` | bin token | The bin and its `request_count` |
| `DELETE /v1/bins/{id}` | bin token | Delete the bin and everything it captured |
| `GET /v1/bins/{id}/requests` | bin token | Captured requests, newest first, in pages (`limit`, `cursor`) |
| `DELETE /v1/bins/{id}/requests` | bin token | Delete everything the bin captured, keep the bin |
| `GET /v1/bins/{id}/requests/{request_id}` | bin token | One captured request |
| any method, `/in/{id}` and `/in/{id}/…` | none | Capture a request (body up to 256 KB, 200 requests per bin) |

A captured request has `id`, `received_at`, `method`, `path` (after the bin id), `query`, `headers` (a list of
name / value pairs, in order), `body` and `size` (of the body, in bytes).

The list answers `{"items": […], "next_cursor": …}`. `limit` is 1 to 100 (default 50). For the next page send
`next_cursor` back unchanged as `cursor`, until it is `null`; it is an opaque string. Following the cursors shows
every request that was there at the start exactly once, also when new ones arrive in the meantime. A bad `limit`
or `cursor` answers 422.

A full bin answers 429 and does not store the request. Make room by emptying it with
`DELETE /v1/bins/{id}/requests`. A bin that already held more than 200 requests keeps them all, but takes
nothing new until it is emptied.

Errors are `{"detail": …}`. An unknown bin and a wrong token both answer 404.

## Production

- The service is public: anybody can create a bin, without an account.
- It runs as `uvicorn benchy.main:app --workers 4` on a machine inside our network, next to our other services.
- `BENCHY_DB` is the path of the SQLite file (default `benchy.db`). The production file has data in it, and
  a deployment is only a restart with the new code: no manual steps.
