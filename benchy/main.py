import base64
import hashlib
import hmac
import json
import secrets
import sqlite3
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from benchy import db

MAX_BODY_BYTES = 256 * 1024
MAX_REQUESTS_PER_BIN = 200
DEFAULT_PAGE_LIMIT = 50
MAX_PAGE_LIMIT = 100
MAX_CURSOR_LENGTH = 512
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


def encode_cursor(
    bin_id: str, clear_epoch: int, received_at: str, rowid: int, secret: bytes
) -> str:
    payload = json.dumps([clear_epoch, received_at, rowid], separators=(",", ":")).encode("utf-8")
    sig = hmac.new(secret, bin_id.encode("utf-8") + b"\x00" + payload, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(sig + payload).rstrip(b"=").decode("ascii")


def decode_cursor(cursor: str, bin_id: str, secret: bytes) -> tuple[int, str, int]:
    invalid = HTTPException(422, "Invalid cursor")
    if not cursor or len(cursor) > MAX_CURSOR_LENGTH or not cursor.isascii() or "=" in cursor:
        raise invalid
    pad = "=" * (-len(cursor) % 4)
    try:
        raw = base64.urlsafe_b64decode(cursor + pad)
    except ValueError:
        raise invalid from None
    # Enforce exact canonical unpadded base64url (rejects non-alphabet chars and non-zero pad bits).
    if base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != cursor or len(raw) <= 32:
        raise invalid
    sig, payload = raw[:32], raw[32:]
    expected = hmac.new(secret, bin_id.encode("utf-8") + b"\x00" + payload, hashlib.sha256).digest()
    if not hmac.compare_digest(sig, expected):
        raise invalid
    try:
        data = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise invalid from None
    if not isinstance(data, list) or len(data) != 3:
        raise invalid
    epoch, received_at, rowid = data
    if (
        not isinstance(epoch, int)
        or isinstance(epoch, bool)
        or epoch < 0
        or not isinstance(received_at, str)
        or not received_at
        or not isinstance(rowid, int)
        or isinstance(rowid, bool)
        or rowid < 1
    ):
        raise invalid
    return epoch, received_at, rowid


@app.get("/v1/bins/{bin_id}/requests")
def list_requests(
    bin: OwnedBin,
    conn: Db,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_LIMIT)] = DEFAULT_PAGE_LIMIT,
    cursor: str | None = None,
) -> dict:
    with conn:
        conn.execute("BEGIN")
        secret_row = conn.execute("SELECT value FROM meta WHERE key = 'cursor_secret'").fetchone()
        bin_row = conn.execute(
            "SELECT clear_epoch FROM bins WHERE id = ?", (bin["id"],)
        ).fetchone()
        if bin_row is None:
            raise HTTPException(404, "Bin not found")
        secret = bytes.fromhex(secret_row["value"])
        current_epoch = bin_row["clear_epoch"]
        fetch_limit = limit + 1

        if cursor is not None:
            cursor_epoch, cursor_received_at, cursor_rowid = decode_cursor(
                cursor, bin["id"], secret
            )
            if cursor_epoch > current_epoch:
                raise HTTPException(422, "Invalid cursor")
            if cursor_epoch < current_epoch:
                return {"items": [], "next_cursor": None}
            # Two-branch seek uses requests_by_bin (bin_id, received_at, rowid) without scanning ties.
            same_sec = conn.execute(
                "SELECT rowid, * FROM requests"
                " WHERE bin_id = ? AND received_at = ? AND rowid < ?"
                " ORDER BY rowid DESC LIMIT ?",
                (bin["id"], cursor_received_at, cursor_rowid, fetch_limit),
            ).fetchall()
            remaining = fetch_limit - len(same_sec)
            if remaining > 0:
                older = conn.execute(
                    "SELECT rowid, * FROM requests"
                    " WHERE bin_id = ? AND received_at < ?"
                    " ORDER BY received_at DESC, rowid DESC LIMIT ?",
                    (bin["id"], cursor_received_at, remaining),
                ).fetchall()
                rows = [*same_sec, *older]
            else:
                rows = same_sec
        else:
            rows = conn.execute(
                "SELECT rowid, * FROM requests"
                " WHERE bin_id = ? ORDER BY received_at DESC, rowid DESC LIMIT ?",
                (bin["id"], fetch_limit),
            ).fetchall()

    has_more = len(rows) > limit
    page = rows[:limit]
    next_cursor = (
        encode_cursor(bin["id"], current_epoch, page[-1]["received_at"], page[-1]["rowid"], secret)
        if has_more
        else None
    )
    return {"items": [request_out(row) for row in page], "next_cursor": next_cursor}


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
