@AGENTS.md

## Project map (2026-12-30)

- `benchy/main.py` defines the FastAPI app, routes, authentication and JSON responses.
  `benchy/db.py` initializes SQLite on startup and supplies one connection per request.
- Both public capture paths use `read_body` then `capture`. Keep the size check before the write
  and check capacity inside the write transaction. Four workers share one database.
- Private routes use `OwnedBin`. Scope request queries by bin ID too. Listing and detail share
  `request_out`. Timestamps have second precision, so the list also orders by descending rowid.
- Clearing deletes captures only. Deleting a bin cascades to its captures through SQLite foreign keys.
- Match the existing parameterized SQL and HTTPException patterns. Update README.md and add API tests
  in `tests/test_api.py` using the fixture's temporary BENCHY_DB. Deployment is a restart with existing data.
- Run `uv run pytest` and `uv run ruff check` from the repository root. Both must pass.
