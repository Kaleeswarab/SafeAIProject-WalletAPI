# Wallet service

A Python HTTP API for accounts that hold whole paise. It uses only the Python standard library and stores balances and successful idempotency records in SQLite. The service binds to loopback by default and has no authentication.

## Run

With Python 3.10 or later, run:

```sh
python wallet.py
```

The API listens at `http://127.0.0.1:8000`. Open that address in a browser to see the available endpoints. Use `--host` and `--port` to override the address.

The default database is `wallet.sqlite3` in the current directory. Restart from the same directory or pass the same path with `--database` to reuse your data.

## API

Open `http://127.0.0.1:8000/docs` for Swagger UI. Expand an operation, select **Try it out**, fill in the fields, and click **Execute**. Create two accounts and copy their IDs. Deposit 500 paise into one account, transfer 175 paise to the other, then read both balances. They should be 325 and 175 paise.

The OpenAPI JSON is available at `/openapi.json`. Swagger UI loads its JavaScript and CSS from unpkg and needs browser internet access.

Send request bodies as UTF-8 JSON. Use the `account_id` returned by creation in later requests.

| Request | Body | Successful response |
| --- | --- | --- |
| `POST /accounts` | Empty or `{}` | `201` with `account_id` and `balance_paise` (0) |
| `POST /accounts/{id}/deposits` | `{"amount_paise": 500}` | `200` with `account_id` and `balance_paise` |
| `POST /transfers` | `{"source_account_id": "…", "destination_account_id": "…", "amount_paise": 175}` | `200` with `source_balance_paise` and `destination_balance_paise` |
| `GET /accounts/{id}/balance` | Empty | `200` with `account_id` and `balance_paise` |

Amounts must be JSON integers from 1 through 9,223,372,036,854,775,807, which is also the maximum balance. A transfer checks and updates both accounts in one SQLite transaction. Refused transfers leave both balances unchanged.

To retry a deposit or transfer safely, set the optional `Idempotency-Key` header to a unique value such as a UUID. In Swagger UI, enter it in the header field before clicking **Execute**. Send the same key, path, and JSON body again to replay the original successful status and response without applying the operation twice. Use a new key for each new operation. Reusing a successful key with a different path or body returns `409 idempotency_key_conflict`. Keys accept 1–128 printable ASCII characters without spaces. Successful keys commit in the same transaction as the wallet operation and survive restarts. Failed requests can be retried, and omitting the header makes each request a separate operation. Every successful `POST /accounts` creates a new account, even if the request includes the header.

Application errors have the shape `{"error": "insufficient_funds"}`.

| Status | Error codes |
| --- | --- |
| `400` | `invalid_body`, `invalid_amount`, `invalid_account_id`, `same_account`, `invalid_idempotency_key` |
| `404` | `account_not_found`, `route_not_found` |
| `409` | `insufficient_funds`, `balance_limit_exceeded`, `idempotency_key_conflict` |
| `413` | `body_too_large` (over 4 KiB) |

## Test

```sh
python -m unittest -v
```

The HTTP tests cover successful transfers, insufficient funds, destination overflow, duplicate requests, and conservation of funds during concurrent transfers. The restart test launches two service processes in sequence with the same temporary SQLite file and verifies that balances and a successful transfer key survive.
