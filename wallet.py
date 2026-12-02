import argparse
import json
import sqlite3
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

from wallet_docs import SWAGGER_HTML, openapi_spec


MAX_BALANCE = 2**63 - 1
MAX_BODY_SIZE = 4096
OPENAPI_SPEC = openapi_spec(MAX_BALANCE)


class WalletError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def validate_amount(amount):
    if type(amount) is not int or not 1 <= amount <= MAX_BALANCE:
        raise WalletError(HTTPStatus.BAD_REQUEST, "invalid_amount")


class Wallet:
    def __init__(self, database):
        self.db = sqlite3.connect(database, check_same_thread=False)
        try:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS accounts (
                    id TEXT PRIMARY KEY,
                    balance INTEGER NOT NULL CHECK (balance >= 0)
                );
                CREATE TABLE IF NOT EXISTS idempotency_results (
                    key TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    status INTEGER NOT NULL,
                    payload TEXT NOT NULL
                );
            """)
        except BaseException:
            self.db.close()
            raise

    def create(self):
        while True:
            account_id = uuid4().hex
            inserted = self.db.execute(
                "INSERT INTO accounts VALUES (?, 0) ON CONFLICT(id) DO NOTHING",
                (account_id,),
            )
            if inserted.rowcount:
                return account_id

    def balance(self, account_id):
        if not account_id.isascii():
            raise WalletError(HTTPStatus.NOT_FOUND, "account_not_found")
        row = self.db.execute(
            "SELECT balance FROM accounts WHERE id = ?", (account_id,)
        ).fetchone()
        if row is None:
            raise WalletError(HTTPStatus.NOT_FOUND, "account_not_found")
        return row[0]

    def _set_balance(self, account_id, balance):
        self.db.execute("UPDATE accounts SET balance = ? WHERE id = ?", (balance, account_id))

    def deposit(self, account_id, amount):
        validate_amount(amount)
        balance = self.balance(account_id) + amount
        if balance > MAX_BALANCE:
            raise WalletError(HTTPStatus.CONFLICT, "balance_limit_exceeded")
        self._set_balance(account_id, balance)
        return balance

    def transfer(self, source, destination, amount):
        validate_amount(amount)
        if not all(isinstance(account, str) and account for account in (source, destination)):
            raise WalletError(HTTPStatus.BAD_REQUEST, "invalid_account_id")
        if source == destination:
            raise WalletError(HTTPStatus.BAD_REQUEST, "same_account")
        source_balance = self.balance(source) - amount
        destination_balance = self.balance(destination) + amount
        if source_balance < 0:
            raise WalletError(HTTPStatus.CONFLICT, "insufficient_funds")
        if destination_balance > MAX_BALANCE:
            raise WalletError(HTTPStatus.CONFLICT, "balance_limit_exceeded")
        self._set_balance(source, source_balance)
        self._set_balance(destination, destination_balance)
        return source_balance, destination_balance


class WalletServer(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, address, database=":memory:"):
        self.wallet = Wallet(database)
        self.database_lock = threading.Lock()
        super().__init__(address, WalletHandler)

    def server_close(self):
        super().server_close()
        self.wallet.db.close()


class WalletHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def _json_body(self):
        if self.headers.get("Transfer-Encoding"):
            raise WalletError(HTTPStatus.BAD_REQUEST, "invalid_body")
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) > 1:
            raise WalletError(HTTPStatus.BAD_REQUEST, "invalid_body")
        try:
            size = int(lengths[0]) if lengths else 0
            if size < 0:
                raise ValueError
            if size > MAX_BODY_SIZE:
                raise WalletError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "body_too_large")
            if not size:
                return {}
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError
            body = json.loads(raw.decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError
            return body
        except (ValueError, RecursionError):
            raise WalletError(HTTPStatus.BAD_REQUEST, "invalid_body") from None

    def _route(self, body=None):
        wallet = self.server.wallet
        parts = self.path.partition("?")[0].split("/")
        if parts == ["", "openapi.json"] and self.command == "GET":
            return HTTPStatus.OK, OPENAPI_SPEC
        if parts == ["", ""] and self.command == "GET":
            return HTTPStatus.OK, {
                "service": "wallet",
                "docs": "/docs",
                "endpoints": [
                    "POST /accounts",
                    "POST /accounts/{id}/deposits",
                    "POST /transfers",
                    "GET /accounts/{id}/balance",
                ],
            }
        if parts == ["", "accounts"] and self.command == "POST":
            if body:
                raise WalletError(HTTPStatus.BAD_REQUEST, "invalid_body")
            return HTTPStatus.CREATED, {"account_id": wallet.create(), "balance_paise": 0}
        if parts == ["", "transfers"] and self.command == "POST":
            source, destination = wallet.transfer(
                body.get("source_account_id"),
                body.get("destination_account_id"),
                body.get("amount_paise"),
            )
            return HTTPStatus.OK, {
                "source_balance_paise": source,
                "destination_balance_paise": destination,
            }
        if len(parts) == 4 and parts[1] == "accounts" and parts[2]:
            account_id = parts[2]
            if parts[3] == "balance" and self.command == "GET":
                balance = wallet.balance(account_id)
                return HTTPStatus.OK, {"account_id": account_id, "balance_paise": balance}
            if parts[3] == "deposits" and self.command == "POST":
                balance = wallet.deposit(account_id, body.get("amount_paise"))
                return HTTPStatus.OK, {"account_id": account_id, "balance_paise": balance}
        raise WalletError(HTTPStatus.NOT_FOUND, "route_not_found")

    def _dispatch(self):
        if self.command != "POST":
            with self.server.database_lock:
                return self._route()

        path = self.path.partition("?")[0]
        keys = [] if path == "/accounts" else self.headers.get_all("Idempotency-Key", [])
        key = keys[0] if keys else None
        if key is not None and (
            len(keys) != 1 or not 1 <= len(key) <= 128
            or any(not 33 <= ord(char) <= 126 for char in key)
        ):
            raise WalletError(HTTPStatus.BAD_REQUEST, "invalid_idempotency_key")

        body = self._json_body()
        db = self.server.wallet.db
        with self.server.database_lock, db:
            db.execute("BEGIN IMMEDIATE")
            if key is None:
                return self._route(body)
            return self._idempotent_post(db, key, body)

    def _idempotent_post(self, db, key, body):
        path = self.path.partition("?")[0]
        fingerprint = json.dumps([path, body], sort_keys=True)
        previous = db.execute(
            "SELECT fingerprint, status, payload FROM idempotency_results "
            "WHERE key = ? AND fingerprint != ?",
            (key, json.dumps(["/accounts", {}])),
        ).fetchone()
        if previous is not None:
            previous_fingerprint, status, payload = previous
            if fingerprint != previous_fingerprint:
                raise WalletError(HTTPStatus.CONFLICT, "idempotency_key_conflict")
            return status, json.loads(payload)

        status, payload = self._route(body)
        db.execute(
            "INSERT INTO idempotency_results VALUES (?, ?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET fingerprint = excluded.fingerprint, "
            "status = excluded.status, payload = excluded.payload",
            (key, fingerprint, status, json.dumps(payload)),
        )
        return status, payload

    def _handle(self):
        if self.command == "GET" and self.path.partition("?")[0] in ("/docs", "/docs/"):
            self._send(HTTPStatus.OK, SWAGGER_HTML, "text/html; charset=utf-8")
            return
        try:
            status, payload = self._dispatch()
        except WalletError as error:
            status, payload = error.status, {"error": error.code}
        self._send(status, json.dumps(payload), "application/json")

    def _send(self, status, content, content_type):
        body = content.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _handle
    do_POST = _handle


def main():
    parser = argparse.ArgumentParser(description="Run the wallet HTTP service.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--database", default="wallet.sqlite3", help="SQLite database file")
    args = parser.parse_args()
    with WalletServer((args.host, args.port), args.database) as server:
        host, port = server.server_address
        print(f"Wallet listening on http://{host}:{port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
