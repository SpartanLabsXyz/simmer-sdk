"""x402_fetch max_usd enforcement — local fake sellers only, no live network."""

import asyncio
import base64
import importlib.util
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

_SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _SKILL_DIR not in sys.path:
    sys.path.insert(0, _SKILL_DIR)

os.environ.setdefault("EVM_PRIVATE_KEY", "0x" + "11" * 32)

import x402_cli  # noqa: E402

USDC = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
USDC_TESTNET = "0x036CbD53842c5426634e7929541eC2318f3dCF7e"
PAY = "0x0000000000000000000000000000000000000002"
BOGUS_ASSET = "0x0000000000000000000000000000000000000001"
EXTRA = {"name": "USD Coin", "version": "2"}

LIMIT_MSG = "exceeds limit"

# CI installs only the SDK and pytest, not this skill's requirements.txt.
needs_x402 = pytest.mark.skipif(
    importlib.util.find_spec("x402") is None or importlib.util.find_spec("httpx") is None,
    reason="needs skills/simmer-x402/requirements.txt",
)


def _usd_to_atomic(usd):
    return str(int(usd * 1_000_000))


class FakeSeller:
    """Configurable 127.0.0.1 HTTP seller for v1/v2 x402 shapes."""

    def __init__(self):
        self.signed_amounts = []
        self.unpaid_402_count = 0
        self.amount_usd = 0.5
        self.mode = "v2header"
        self.second_amount_usd = None
        self.extra_accepts = []
        self.unknown_asset = False
        self.network_v2 = "eip155:8453"
        self.asset_v2 = USDC

    def bind(self):
        state = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                return

            def do_GET(self):
                sig = self.headers.get("PAYMENT-SIGNATURE") or self.headers.get(
                    "X-PAYMENT"
                )
                if sig:
                    payload = json.loads(base64.b64decode(sig))
                    state.signed_amounts.append(
                        int(payload["payload"]["authorization"]["value"])
                    )
                    return state._respond(self, 200, {"ok": True})

                state.unpaid_402_count += 1
                usd = state.amount_usd
                if state.second_amount_usd is not None and state.unpaid_402_count >= 2:
                    usd = state.second_amount_usd
                url = f"http://127.0.0.1:{self.server.server_port}{self.path}"
                asset = BOGUS_ASSET if state.unknown_asset else state.asset_v2
                accept_v1 = {
                    "scheme": "exact",
                    "network": "base",
                    "maxAmountRequired": _usd_to_atomic(usd),
                    "resource": url,
                    "description": "",
                    "mimeType": "application/json",
                    "payTo": PAY,
                    "maxTimeoutSeconds": 60,
                    "asset": asset,
                    "extra": EXTRA,
                }
                accept_v2 = {
                    "scheme": "exact",
                    "network": state.network_v2,
                    "amount": _usd_to_atomic(usd),
                    "payTo": PAY,
                    "maxTimeoutSeconds": 60,
                    "asset": asset,
                    "extra": EXTRA,
                }
                accepts = [accept_v2] + list(state.extra_accepts)
                pr = {
                    "x402Version": 2,
                    "error": "pay",
                    "resource": {"url": url},
                    "accepts": accepts,
                }
                if self.path.endswith("/v1"):
                    state._respond(
                        self,
                        402,
                        {
                            "x402Version": 1,
                            "error": "pay",
                            "accepts": [accept_v1],
                        },
                    )
                elif self.path.endswith("/v2body"):
                    state._respond(self, 402, pr)
                else:
                    body = {} if state.mode == "v2header" else pr
                    encoded = base64.b64encode(json.dumps(pr).encode()).decode()
                    state._respond(self, 402, body, payment_required=encoded)

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self._srv.server_port}"

    def close(self):
        self._srv.shutdown()

    @staticmethod
    def _respond(handler, code, body, payment_required=None):
        raw = json.dumps(body).encode()
        handler.send_response(code)
        handler.send_header("Content-Type", "application/json")
        if payment_required:
            handler.send_header("PAYMENT-REQUIRED", payment_required)
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)


@pytest.fixture
def seller():
    fake = FakeSeller()
    base = fake.bind()
    yield fake, base
    fake.close()


# --- limit enforcement -----------------------------------------------------


@needs_x402
def test_v1_over_limit_raises(seller):
    seller, base = seller
    seller.mode = "v1"
    seller.amount_usd = 0.5
    with pytest.raises(Exception, match=LIMIT_MSG):
        asyncio.run(x402_cli.x402_fetch(f"{base}/v1", max_usd=0.1))
    assert seller.signed_amounts == []


@needs_x402
def test_v2_header_over_limit_raises(seller):
    seller, base = seller
    seller.amount_usd = 0.5
    with pytest.raises(Exception, match=LIMIT_MSG):
        asyncio.run(x402_cli.x402_fetch(f"{base}/v2header", max_usd=0.1))
    assert seller.signed_amounts == []


@needs_x402
def test_v2_body_over_limit_raises(seller):
    seller, base = seller
    seller.mode = "v2body"
    seller.amount_usd = 0.5
    with pytest.raises(Exception, match=LIMIT_MSG):
        asyncio.run(x402_cli.x402_fetch(f"{base}/v2body", max_usd=0.1))
    assert seller.signed_amounts == []


@needs_x402
def test_within_limit_signs(seller):
    seller, base = seller
    seller.amount_usd = 0.05
    data = asyncio.run(x402_cli.x402_fetch(f"{base}/v2header", max_usd=0.1))
    assert data == {"ok": True}
    assert seller.signed_amounts == [50_000]


@needs_x402
def test_second_402_higher_price_blocked(seller):
    seller, base = seller
    seller.amount_usd = 0.05
    seller.second_amount_usd = 0.5
    with pytest.raises(Exception, match=LIMIT_MSG):
        asyncio.run(x402_cli.x402_fetch(f"{base}/v2header", max_usd=0.1))
    assert seller.signed_amounts == []


@needs_x402
def test_unknown_asset_not_paid(seller):
    seller, base = seller
    seller.unknown_asset = True
    seller.amount_usd = 0.01
    with pytest.raises(Exception):
        asyncio.run(x402_cli.x402_fetch(f"{base}/v2header", max_usd=10.0))
    assert seller.signed_amounts == []


@needs_x402
def test_max_usd_zero_blocks_small_payment(seller):
    seller, base = seller
    seller.amount_usd = 0.01
    with pytest.raises(Exception, match=LIMIT_MSG):
        asyncio.run(x402_cli.x402_fetch(f"{base}/v2header", max_usd=0.0))
    assert seller.signed_amounts == []


@needs_x402
def test_cheaper_accept_selected_when_mixed(seller):
    seller, base = seller
    seller.amount_usd = 2.0
    seller.extra_accepts = [
        {
            "scheme": "exact",
            "network": "eip155:8453",
            "amount": _usd_to_atomic(0.05),
            "payTo": PAY,
            "maxTimeoutSeconds": 60,
            "asset": USDC,
            "extra": EXTRA,
        }
    ]
    data = asyncio.run(x402_cli.x402_fetch(f"{base}/v2body", max_usd=0.1))
    assert data == {"ok": True}
    assert seller.signed_amounts == [50_000]


def test_resolve_max_payment_usd_zero():
    assert x402_cli._resolve_max_payment_usd(0.0) == 0.0
    assert x402_cli._resolve_max_payment_usd(None) == pytest.approx(
        x402_cli._config["max_payment_usd"]
    )


@needs_x402
def test_mainnet_usdc_on_ethereum_mainnet_not_paid(seller):
    seller, base = seller
    seller.mode = "v2header"
    seller.network_v2 = "eip155:1"
    seller.amount_usd = 0.01
    with pytest.raises(Exception):
        asyncio.run(x402_cli.x402_fetch(f"{base}/v2header", max_usd=10.0))
    assert seller.signed_amounts == []


@needs_x402
def test_testnet_usdc_on_base_mainnet_not_paid(seller):
    seller, base = seller
    seller.mode = "v2header"
    seller.asset_v2 = USDC_TESTNET
    seller.amount_usd = 0.01
    with pytest.raises(Exception):
        asyncio.run(x402_cli.x402_fetch(f"{base}/v2header", max_usd=10.0))
    assert seller.signed_amounts == []


@needs_x402
def test_sdk_default_one_dollar_cap_blocks_two_dollar_payment(seller):
    from x402 import x402Client

    if not hasattr(x402Client(), "set_spend_controls"):
        pytest.skip("this x402 version has no default cap")

    seller, base = seller
    seller.amount_usd = 2.0
    with pytest.raises(Exception):
        asyncio.run(x402_cli.x402_fetch(f"{base}/v2header", max_usd=5.0))
    assert seller.signed_amounts == []


@needs_x402
def test_x402_rpc_enforces_configured_limit(monkeypatch):
    monkeypatch.setitem(x402_cli._config, "max_payment_usd", 0.1)
    signed = []

    class RpcFake(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return

        def do_POST(self):
            if self.path == "/auth":
                body = json.dumps({"token": "fake-jwt"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            sig = self.headers.get("PAYMENT-SIGNATURE") or self.headers.get(
                "X-PAYMENT"
            )
            if sig:
                payload = json.loads(base64.b64decode(sig))
                signed.append(int(payload["payload"]["authorization"]["value"]))
                body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": "0x1"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            port = self.server.server_port
            url = f"http://127.0.0.1:{port}{self.path}"
            pr = {
                "x402Version": 2,
                "error": "pay",
                "resource": {"url": url},
                "accepts": [
                    {
                        "scheme": "exact",
                        "network": "eip155:8453",
                        "amount": _usd_to_atomic(0.5),
                        "payTo": PAY,
                        "maxTimeoutSeconds": 60,
                        "asset": USDC,
                        "extra": EXTRA,
                    }
                ],
            }
            encoded = base64.b64encode(json.dumps(pr).encode()).decode()
            body = json.dumps({}).encode()
            self.send_response(402)
            self.send_header("Content-Type", "application/json")
            self.send_header("PAYMENT-REQUIRED", encoded)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), RpcFake)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    monkeypatch.setattr(x402_cli, "QUICKNODE_X402_BASE", base)
    try:
        with pytest.raises(Exception, match=LIMIT_MSG):
            asyncio.run(
                x402_cli.x402_rpc("ethereum-mainnet", "eth_blockNumber")
            )
        assert signed == []
    finally:
        srv.shutdown()


# --- limit policy, no x402 install needed ------------------------------------


def _req(usd, network="eip155:8453", asset=USDC):
    return SimpleNamespace(
        network=network, asset=asset, get_amount=lambda: _usd_to_atomic(usd)
    )


def test_policy_keeps_only_options_within_limit():
    state = x402_cli._PaymentLimitState()
    cheap, dear = _req(0.05), _req(0.5)
    policy = x402_cli._make_max_usd_policy(0.1, state)
    assert policy(2, [dear, cheap]) == [cheap]
    assert state.over_limit_usd is None


def test_policy_reports_the_refused_price():
    state = x402_cli._PaymentLimitState()
    assert x402_cli._make_max_usd_policy(0.1, state)(2, [_req(0.5)]) == []
    assert state.over_limit_usd == 0.5


def test_policy_matches_network_and_token_together():
    policy = x402_cli._make_max_usd_policy(10, x402_cli._PaymentLimitState())
    assert policy(2, [_req(0.01, network="eip155:1"), _req(0.01, asset=BOGUS_ASSET)]) == []


def test_zero_limit_in_config_file_is_kept(tmp_path, monkeypatch):
    (tmp_path / "config.json").write_text('{"max_payment_usd": 0}')
    monkeypatch.setattr(x402_cli, "__file__", str(tmp_path / "x402_cli.py"))
    assert x402_cli._load_config()["max_payment_usd"] == 0
