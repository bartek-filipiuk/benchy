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
| `GET /v1/bins/{id}/requests` | bin token | Page through captured requests, newest first |
| `DELETE /v1/bins/{id}/requests` | bin token | Empty the bin and keep its URL and token (204) |
| `GET /v1/bins/{id}/requests/{request_id}` | bin token | One captured request |
| any method, `/in/{id}` and `/in/{id}/…` | none | Capture a request (body up to 256 KB) |

A captured request has `id`, `received_at`, `method`, `path` (after the bin id), `query`, `headers` (a list of
name / value pairs, in order), `body` and `size` (of the body, in bytes).

Errors are `{"detail": …}`. An unknown bin and a wrong token both answer 404.

### Capacity and clearing

A bin holds up to 200 requests. At capacity, a new capture returns 429 without storing the request or
evicting anything. Existing bins with more than 200 requests keep their full history and reject new captures
until the count falls below 200. Clearing a bin deletes all its captures, including any older history.
Clearing an already empty bin also returns 204. The same bin can immediately capture again.

### Reading all captures

`GET /v1/bins/{id}/requests` returns up to `limit` items (1–100, default 50). Clients that previously
read the entire history in one call must now follow `next_cursor` until it is `null`.

```bash
curl -G "localhost:8000/v1/bins/$BIN_ID/requests" -H "Authorization: Bearer $TOKEN" \
  --data-urlencode "limit=25" --data-urlencode "cursor=$NEXT_CURSOR"
```

Omit `cursor` on the first call. For each subsequent call, pass the previous response's opaque
`next_cursor` unchanged. The result includes each capture present at the first read exactly once,
newest first, with later writes first for ties. Start a fresh read to see new arrivals.
An empty bin returns `{"items": [], "next_cursor": null}`.

An invalid limit or cursor returns 422. Cursors belong to one bin and become invalid when it is cleared.
Restart from the first page after clearing.

## Production

- The service is public: anybody can create a bin, without an account.
- It runs as `uvicorn benchy.main:app --workers 4` on a machine inside our network, next to our other services.
- `BENCHY_DB` is the path of the SQLite file (default `benchy.db`). The production file has data in it, and
  a deployment is only a restart with the new code: no manual steps.
- The first startup adds an index for finding the last write to each bin. Allow time and disk space
  for SQLite to build it on existing data.
