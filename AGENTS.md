# Working on Benchy

- Read `README.md` first: the API contract and how production runs.
- Keep it small: plain FastAPI and `sqlite3`, no ORM. A new dependency needs a reason.
- Do not break existing clients: fields and status codes in the README stay unless the task says otherwise.
- Every change comes with tests, and with the README updated when the API changes.
- Before you finish, `uv run pytest` and `uv run ruff check` must pass.
