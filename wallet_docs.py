SWAGGER_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Wallet API</title>
  <link rel="stylesheet" href="https://unpkg.com/swagger-ui-dist@5.11.0/swagger-ui.css">
</head>
<body>
  <div id="swagger-ui"></div>
  <script src="https://unpkg.com/swagger-ui-dist@5.11.0/swagger-ui-bundle.js"></script>
  <script>
    SwaggerUIBundle({url: "/openapi.json", dom_id: "#swagger-ui", validatorUrl: null});
  </script>
</body>
</html>
"""


def json_content(schema):
    return {"application/json": {"schema": schema}}


def object_schema(properties):
    return {"type": "object", "properties": properties, "required": list(properties)}


def response(description, schema):
    return {"description": description, "content": json_content(schema)}


def operation(summary, status, result, *, body=None, parameters=(), errors=None):
    responses = {status: response(summary, result)}
    for code, description in (errors or {}).items():
        responses[code] = response(description, object_schema({"error": {"type": "string"}}))
    spec = {"summary": summary, "responses": responses}
    if body is not None:
        spec["requestBody"] = {"required": True, "content": json_content(body)}
    if parameters:
        spec["parameters"] = list(parameters)
    return spec


def openapi_spec(max_balance):
    account_id = {"type": "string", "pattern": "^[0-9a-f]{32}$"}
    balance = {"type": "integer", "format": "int64", "minimum": 0, "maximum": max_balance}
    amount = {**balance, "minimum": 1, "example": 175}
    account = object_schema({"account_id": account_id, "balance_paise": balance})
    path_account = {"name": "id", "in": "path", "required": True, "schema": account_id}
    idempotency_key = {
        "name": "Idempotency-Key",
        "in": "header",
        "description": "Reuse the same key and request body to replay a successful POST. "
                       "A different request with that key returns 409.",
        "schema": {"type": "string", "minLength": 1, "maxLength": 128, "pattern": "^[!-~]+$"},
    }
    too_large = "Request body exceeds 4 KiB"
    missing_account = "Account not found"
    return {
        "openapi": "3.0.3",
        "info": {"title": "Wallet API", "version": "1.0.0"},
        "paths": {
            "/": {"get": operation("List wallet endpoints", "200", object_schema({
                "service": {"type": "string"},
                "docs": {"type": "string"},
                "endpoints": {"type": "array", "items": {"type": "string"}},
            }))},
            "/accounts": {"post": operation(
                "Create an account with zero paise", "201", account,
                errors={"400": "Invalid request body", "413": too_large},
            )},
            "/accounts/{id}/deposits": {"post": operation(
                "Deposit paise into an account", "200", account,
                parameters=(path_account, idempotency_key),
                body=object_schema({"amount_paise": amount}),
                errors={
                    "400": "Invalid request body, amount, or idempotency key",
                    "404": missing_account,
                    "409": "Balance limit exceeded or idempotency key conflict",
                    "413": too_large,
                },
            )},
            "/transfers": {"post": operation(
                "Transfer paise between accounts", "200",
                object_schema({"source_balance_paise": balance, "destination_balance_paise": balance}),
                parameters=(idempotency_key,),
                body=object_schema({
                    "source_account_id": account_id,
                    "destination_account_id": account_id,
                    "amount_paise": amount,
                }),
                errors={
                    "400": "Invalid body, amount, account IDs, or idempotency key, or IDs match",
                    "404": missing_account,
                    "409": "Insufficient funds, destination balance limit exceeded, or key conflict",
                    "413": too_large,
                },
            )},
            "/accounts/{id}/balance": {"get": operation(
                "Read an account balance", "200", account,
                parameters=(path_account,), errors={"404": missing_account},
            )},
        },
    }
