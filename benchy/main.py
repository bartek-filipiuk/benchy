import hashlib
import hmac
import json
import secrets
import sqlite3
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from benchy import db

MAX_BODY_BYTES = 256 * 1024
MAX_REQUESTS_PER_BIN = 200
METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init()
    yield


app = FastAPI(title="Benchy", description="Webhook bins for testing.", lifespan=lifespan)
Db = Annotated[sqlite3.Connection, Depends(db.get_db)]


class BinCreate(BaseModel):
    name: str = Field(default="", max_length=100)


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def owned_bin(
    bin_id: str,
    conn: Db,
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(HTTPBearer())],
) -> sqlite3.Row:
    """The bin, for the holder of its token. Unknown bin and wrong token look the same."""
    row = conn.execute("SELECT * FROM bins WHERE id = ?", (bin_id,)).fetchone()
    if row is None or not hmac.compare_digest(
        row["token_hash"], hash_token(credentials.credentials)
    ):
        raise HTTPException(404, "Bin not found")
    return row


OwnedBin = Annotated[sqlite3.Row, Depends(owned_bin)]


async def read_body(request: Request) -> bytes:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(413, f"Body is larger than {MAX_BODY_BYTES} bytes")
    return bytes(body)


def request_out(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "received_at": row["received_at"],
        "method": row["method"],
        "path": row["path"],
        "query": row["query"],
        "headers": json.loads(row["headers"]),
        "body": row["body"],
        "size": row["size"],
    }


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post("/v1/bins", status_code=201)
def create_bin(data: BinCreate, request: Request, conn: Db) -> dict:
    bin_id, token, created_at = secrets.token_urlsafe(9), secrets.token_urlsafe(24), now()
    with conn:
        conn.execute(
            "INSERT INTO bins (id, name, token_hash, created_at) VALUES (?, ?, ?, ?)",
            (bin_id, data.name, hash_token(token), created_at),
        )
    return {
        "id": bin_id,
        "name": data.name,
        "token": token,
        "url": str(request.url_for("capture", bin_id=bin_id)),
        "created_at": created_at,
    }


@app.get("/v1/bins/{bin_id}")
def get_bin(bin: OwnedBin, conn: Db) -> dict:
    row = conn.execute(
        "SELECT COUNT(*) AS count FROM requests WHERE bin_id = ?", (bin["id"],)
    ).fetchone()
    return {
        "id": bin["id"],
        "name": bin["name"],
        "created_at": bin["created_at"],
        "request_count": row["count"],
    }


def _ensure_bin_accepts_capture(conn: sqlite3.Connection, bin_id: str) -> None:
    if conn.execute("SELECT 1 FROM bins WHERE id = ?", (bin_id,)).fetchone() is None:
        raise HTTPException(404, "Bin not found")
    if (
        conn.execute(
            "SELECT 1 FROM requests WHERE bin_id = ? LIMIT 1 OFFSET ?",
            (bin_id, MAX_REQUESTS_PER_BIN - 1),
        ).fetchone()
        is not None
    ):
        raise HTTPException(429, f"Bin is full (maximum {MAX_REQUESTS_PER_BIN} requests)")


@app.delete("/v1/bins/{bin_id}", status_code=204)
def delete_bin(bin: OwnedBin, conn: Db) -> None:
    with conn:
        conn.execute("DELETE FROM bins WHERE id = ?", (bin["id"],))


@app.delete("/v1/bins/{bin_id}/requests", status_code=204)
def delete_bin_requests(bin: OwnedBin, conn: Db) -> None:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM requests WHERE bin_id = ?", (bin["id"],))
        cur = conn.execute(
            "UPDATE bins SET clear_epoch = clear_epoch + 1 WHERE id = ?",
            (bin["id"],),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Bin not found")


@app.get("/v1/bins/{bin_id}/requests")
def list_requests(bin: OwnedBin, conn: Db) -> dict:
    rows = conn.execute(
        "SELECT * FROM requests WHERE bin_id = ? ORDER BY received_at DESC, rowid DESC",
        (bin["id"],),
    )
    return {"items": [request_out(row) for row in rows]}


@app.get("/v1/bins/{bin_id}/requests/{request_id}")
def get_request(request_id: str, bin: OwnedBin, conn: Db) -> dict:
    row = conn.execute(
        "SELECT * FROM requests WHERE id = ? AND bin_id = ?", (request_id, bin["id"])
    ).fetchone()
    if row is None:
        raise HTTPException(404, "Request not found")
    return request_out(row)


@app.api_route("/in/{bin_id}", methods=METHODS, include_in_schema=False)
@app.api_route("/in/{bin_id}/{path:path}", methods=METHODS, include_in_schema=False)
def capture(
    bin_id: str,
    request: Request,
    conn: Db,
    raw_body: Annotated[bytes, Depends(read_body)],
    path: str = "",
) -> dict:
    # Lock-free WAL pre-check avoids write-lock contention on 404/429 floods.
    _ensure_bin_accepts_capture(conn, bin_id)
    request_id = secrets.token_urlsafe(9)
    body = raw_body.decode("utf-8", errors="replace")
    headers = json.dumps(request.headers.items())
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        _ensure_bin_accepts_capture(conn, bin_id)
        conn.execute(
            "INSERT INTO requests (id, bin_id, received_at, method, path, query, headers, body, size)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                request_id,
                bin_id,
                now(),
                request.method,
                "/" + path,
                request.url.query,
                headers,
                body,
                len(body),
            ),
        )
    return {"id": request_id}
