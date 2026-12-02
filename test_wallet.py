import http.client
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from wallet import MAX_BALANCE, WalletHandler, WalletServer


class WalletAPITest(unittest.TestCase):
    def setUp(self):
        log_patch = patch.object(WalletHandler, "log_message")
        log_patch.start()
        self.addCleanup(log_patch.stop)
        server = WalletServer(("127.0.0.1", 0))
        self.address = server.server_address
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)

    def request(self, method, path, body=None, *, key=None):
        connection = http.client.HTTPConnection(*self.address, timeout=5)
        try:
            payload = None if body is None else json.dumps(body)
            headers = {"Content-Type": "application/json"}
            if key is not None:
                headers["Idempotency-Key"] = key
            connection.request(method, path, payload, headers)
            response = connection.getresponse()
            return response.status, json.load(response)
        finally:
            connection.close()

    def account(self, deposit=0):
        status, body = self.request("POST", "/accounts")
        self.assertEqual(status, 201)
        self.assertEqual(body["balance_paise"], 0)
        account = body["account_id"]
        if deposit:
            self.assertEqual(
                self.request("POST", f"/accounts/{account}/deposits", {"amount_paise": deposit}),
                (200, {"account_id": account, "balance_paise": deposit}),
            )
        return account

    def balance(self, account):
        status, body = self.request("GET", f"/accounts/{account}/balance")
        self.assertEqual(status, 200)
        return body["balance_paise"]

    def transfer(self, source, destination, amount):
        return self.request("POST", "/transfers", {
            "source_account_id": source,
            "destination_account_id": destination,
            "amount_paise": amount,
        })

    def test_root_lists_api_endpoints(self):
        status, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("POST /accounts", body["endpoints"])

    def test_openapi_documents_wallet_operations(self):
        status, spec = self.request("GET", "/openapi.json")
        self.assertEqual(status, 200)
        self.assertEqual(spec["openapi"], "3.0.3")
        for path, method in (
            ("/accounts", "post"),
            ("/accounts/{id}/deposits", "post"),
            ("/transfers", "post"),
            ("/accounts/{id}/balance", "get"),
        ):
            self.assertIn(method, spec["paths"][path])

    def test_swagger_ui_loads_local_spec(self):
        connection = http.client.HTTPConnection(*self.address, timeout=5)
        try:
            connection.request("GET", "/docs")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Content-Type"), "text/html; charset=utf-8")
            self.assertIn(b'url: "/openapi.json"', response.read())
        finally:
            connection.close()

    def test_successful_transfer(self):
        source, destination = self.account(500), self.account(100)
        self.assertEqual(self.transfer(source, destination, 175), (
            200, {"source_balance_paise": 325, "destination_balance_paise": 275},
        ))
        self.assertEqual((self.balance(source), self.balance(destination)), (325, 275))

    def test_create_ignores_idempotency_key(self):
        created = self.request("POST", "/accounts", key="shared")
        repeated = self.request("POST", "/accounts", {}, key="shared")
        self.assertEqual(created[0], 201)
        self.assertEqual(repeated[0], 201)
        self.assertNotEqual(created[1]["account_id"], repeated[1]["account_id"])
        path = f"/accounts/{created[1]['account_id']}/deposits"
        self.assertEqual(self.request("POST", path, {"amount_paise": 1}, key="shared")[0], 200)

    def test_deposit_replays_and_rejects_key_reuse(self):
        account = self.account()
        path = f"/accounts/{account}/deposits"
        deposited = self.request("POST", path, {"amount_paise": 500}, key="deposit")
        self.assertEqual(deposited[0], 200)
        self.assertEqual(self.request("POST", path, {"amount_paise": 500}, key="deposit"), deposited)
        self.assertEqual(self.request("POST", path, {"amount_paise": 501}, key="deposit"), (
            409, {"error": "idempotency_key_conflict"},
        ))
        self.assertEqual(self.balance(account), 500)

    def test_concurrent_duplicate_transfers_apply_once(self):
        source, destination = self.account(500), self.account()
        barrier = threading.Barrier(2, timeout=5)
        body = {
            "source_account_id": source,
            "destination_account_id": destination,
            "amount_paise": 175,
        }

        def send():
            barrier.wait()
            return self.request("POST", "/transfers", body, key="transfer")

        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(send)
            second = executor.submit(send)
            expected = (200, {"source_balance_paise": 325, "destination_balance_paise": 175})
            self.assertEqual(first.result(), expected)
            self.assertEqual(second.result(), expected)
        self.assertEqual((self.balance(source), self.balance(destination)), (325, 175))

    @contextmanager
    def service_process(self, database):
        script = Path(__file__).with_name("wallet.py")
        command = [sys.executable, str(script), "--port", "0", "--database", str(database)]
        with subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True
        ) as process:
            try:
                startup = process.stdout.readline().strip()
                self.assertTrue(startup.startswith("Wallet listening on "), startup)
                self.address = ("127.0.0.1", int(startup.rsplit(":", 1)[1]))
                yield
            finally:
                process.terminate()
                process.wait(timeout=5)

    def test_balances_and_idempotency_survive_process_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "wallet.sqlite3"
            with self.service_process(database):
                source, destination = self.account(500), self.account()
                body = {
                    "source_account_id": source,
                    "destination_account_id": destination,
                    "amount_paise": 175,
                }
                original = self.request("POST", "/transfers", body, key="restart-transfer")
                self.assertEqual(original[0], 200)
            with self.service_process(database):
                self.assertEqual((self.balance(source), self.balance(destination)), (325, 175))
                self.assertEqual(
                    self.request("POST", "/transfers", body, key="restart-transfer"), original
                )
                self.assertEqual((self.balance(source), self.balance(destination)), (325, 175))

    def test_insufficient_funds_leaves_both_balances_unchanged(self):
        source, destination = self.account(500), self.account(100)
        self.assertEqual(self.transfer(source, destination, 501), (
            409, {"error": "insufficient_funds"},
        ))
        self.assertEqual((self.balance(source), self.balance(destination)), (500, 100))

    def test_destination_overflow_leaves_both_balances_unchanged(self):
        source, destination = self.account(1), self.account(MAX_BALANCE)
        self.assertEqual(self.transfer(source, destination, 1), (
            409, {"error": "balance_limit_exceeded"},
        ))
        self.assertEqual((self.balance(source), self.balance(destination)), (1, MAX_BALANCE))

    def test_concurrent_transfers_conserve_funds(self):
        source, destination = self.account(3), self.account()
        barrier = threading.Barrier(6, timeout=5)

        def send():
            barrier.wait()
            return self.transfer(source, destination, 1)

        with ThreadPoolExecutor(max_workers=6) as executor:
            futures = [executor.submit(send) for _ in range(6)]
            responses = [future.result() for future in futures]
        self.assertCountEqual([status for status, _ in responses], [200] * 3 + [409] * 3)
        self.assertEqual((self.balance(source), self.balance(destination)), (0, 3))
