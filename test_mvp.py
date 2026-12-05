#!/usr/bin/env python3
"""Automated unit, integration, and live smoke tests for llm-cost-router-mcp."""

from __future__ import annotations

import csv
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp_server import CostRouterMCPApp  # noqa: E402
from router_core import (  # noqa: E402
    BASE_MAINNET_USDC_CONTRACT,
    DEFAULT_SIGNING_SECRET,
    OWNER_DEFAULT_X402_RECIPIENT,
    XLAYER_MAINNET_USDC_CONTRACT,
    CostOptimalRouter,
    EntitlementGuard,
    GatewayHealthProber,
    ModelPricingCatalog,
    is_valid_evm_address,
    issue_license_key,
    verify_license_key,
)

SAMPLE_MODELS = [
    {
        "id": "anthropic/claude-fable-5.2",
        "name": "Claude Fable 5.2",
        "context_length": 1_000_000,
        "architecture": {"output_modalities": ["text"]},
        "pricing": {"prompt": "0.000008", "completion": "0.000040"},
    },
    {
        "id": "anthropic/claude-fable-5.2:batch",
        "name": "Claude Fable 5.2 (Batch)",
        "context_length": 1_000_000,
        "architecture": {"output_modalities": ["text"]},
        "pricing": {"prompt": "0.000004", "completion": "0.000020"},
    },
    {
        "id": "deepseek/deepseek-v4.1-flash-1017",
        "name": "DeepSeek V4.1 Flash",
        "context_length": 131_072,
        "architecture": {"output_modalities": ["text"]},
        "pricing": {"prompt": "0.0000003", "completion": "0.0000012"},
    },
    {
        "id": "deepseek/deepseek-v4.1-flash-1017:batch",
        "name": "DeepSeek V4.1 Flash (Batch)",
        "context_length": 131_072,
        "architecture": {"output_modalities": ["text"]},
        "pricing": {"prompt": "0.00000004", "completion": "0.00000015"},
    },
    {
        "id": "nvidia/nemotron-3.5-super-vl:free",
        "name": "NVIDIA Nemotron 3.5 Super VL (free)",
        "context_length": 1_000_000,
        "architecture": {"output_modalities": ["text"]},
        "pricing": {"prompt": "0", "completion": "0"},
    },
    {
        "id": "google/lyria-3-pro-preview",
        "name": "Google Lyria 3 Pro (Audio)",
        "context_length": 1_048_576,
        "architecture": {"output_modalities": ["text", "audio"]},
        "pricing": {"prompt": "0", "completion": "0"},
    },
]


class RouterMVPTests(unittest.TestCase):
    def test_catalog_spreads_and_text_modality_filter(self) -> None:
        catalog = ModelPricingCatalog(cache_path=None, models_data=SAMPLE_MODELS)
        router = CostOptimalRouter(catalog)

        free = router.find_free_models(min_context=128000)
        free_ids = [m["id"] for m in free]
        self.assertEqual(free_ids, ["nvidia/nemotron-3.5-super-vl:free"])
        self.assertNotIn("google/lyria-3-pro-preview", free_ids)

        spreads = router.find_tier_spreads(limit=5)
        self.assertEqual(len(spreads), 2)
        top = spreads[0]
        self.assertEqual(top["base_id"], "deepseek/deepseek-v4.1-flash-1017")
        self.assertGreater(top["discount_pct"], 85.0)

    def test_cost_optimal_routing_math(self) -> None:
        catalog = ModelPricingCatalog(cache_path=None, models_data=SAMPLE_MODELS)
        router = CostOptimalRouter(catalog)

        # 8k input + 2k output on Claude Fable ($8/$40 per 1M):
        # 8000/1e6 * 8 + 2000/1e6 * 40 = 0.064 + 0.08 = $0.144 per call ($144 per 1k calls)
        paid_rec = router.recommend_route(
            baseline_model="anthropic/claude-fable-5.2",
            input_tokens=8000,
            output_tokens=2000,
            min_context=128000,
            allow_free=False,
            allow_batch=False,
        )
        self.assertAlmostEqual(paid_rec["baseline_call_usd"], 0.144, places=6)
        self.assertEqual(paid_rec["recommended_model"], "deepseek/deepseek-v4.1-flash-1017")
        # 8000/1e6 * 0.3 + 2000/1e6 * 1.2 = 0.0024 + 0.0024 = $0.0048 per call ($4.80 per 1k)
        self.assertAlmostEqual(paid_rec["recommended_call_usd"], 0.0048, places=6)
        self.assertAlmostEqual(paid_rec["saving_per_1k_calls_usd"], 139.2, places=2)

        free_rec = router.recommend_route(
            baseline_model="anthropic/claude-fable-5.2",
            input_tokens=8000,
            output_tokens=2000,
            min_context=128000,
            allow_free=True,
        )
        self.assertEqual(free_rec["recommended_model"], "nvidia/nemotron-3.5-super-vl:free")
        self.assertAlmostEqual(free_rec["saving_per_1k_calls_usd"], 144.0, places=2)

    def test_local_http_gateway_health_probe(self) -> None:
        captured_auth: list[str | None] = []

        class MockSub2ApiHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                captured_auth.append(self.headers.get("Authorization"))
                if self.path != "/v1/models":
                    self.send_response(404)
                    self.end_headers()
                    return
                if self.headers.get("Authorization") != "Bearer sk-sub2api-test":
                    self.send_response(401)
                    self.end_headers()
                    return
                body = json.dumps(
                    {
                        "object": "list",
                        "data": [{"id": "claude-sonnet-4-5"}, {"id": "gpt-4o"}],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                return

        server = HTTPServer(("127.0.0.1", 0), MockSub2ApiHandler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            prober = GatewayHealthProber()
            ok_res = prober.probe_endpoint(f"http://127.0.0.1:{port}", api_key="sk-sub2api-test")
            self.assertTrue(ok_res["ok"])
            self.assertEqual(ok_res["status_code"], 200)
            self.assertEqual(ok_res["model_count"], 2)
            self.assertEqual(ok_res["sample_models"], ["claude-sonnet-4-5", "gpt-4o"])

            unauth_res = prober.probe_endpoint(f"http://127.0.0.1:{port}/v1")
            self.assertFalse(unauth_res["ok"])
            self.assertEqual(unauth_res["status_code"], 401)
            self.assertEqual(captured_auth, ["Bearer sk-sub2api-test", None])
        finally:
            server.shutdown()
            server.server_close()

    def test_entitlement_quota_402_and_license_unlock(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "entitlements.db"
            guard = EntitlementGuard(db_path=db_path, free_daily_limit=2, signing_secret="test-secret")

            g1 = guard.check_and_consume(estimated_saved_usd=0.14)
            g2 = guard.check_and_consume(estimated_saved_usd=0.14)
            self.assertTrue(g1["allowed"])
            self.assertTrue(g2["allowed"])
            self.assertEqual(g2["quota_remaining"], 0)

            blocked = guard.check_and_consume()
            self.assertFalse(blocked["allowed"])
            self.assertEqual(blocked["http_status"], 402)
            self.assertIn("x402", blocked)

            bad_ok, _ = verify_license_key("MCR1.invalid.sig", secret="test-secret")
            self.assertFalse(bad_ok)

            pro_key = issue_license_key(tier="pro", subject="talkingape", secret="test-secret")
            ok, claims = verify_license_key(pro_key, secret="test-secret")
            self.assertTrue(ok)
            self.assertEqual(claims["sub"], "talkingape")

            unlocked = guard.check_and_consume(license_key_override=pro_key, estimated_saved_usd=0.20)
            self.assertTrue(unlocked["allowed"])
            self.assertEqual(unlocked["tier"], "pro")
            self.assertIsNone(unlocked["quota_limit"])

    def test_mcp_stdio_jsonrpc_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_file = Path(tmpdir) / "models.json"
            cache_file.write_text(json.dumps({"data": SAMPLE_MODELS}), encoding="utf-8")
            db_file = Path(tmpdir) / "mcp.db"

            # Touch cache mtime so catalog treats it as fresh without hitting network
            os.utime(cache_file, None)

            server_script = Path(__file__).resolve().parent / "mcp_server.py"
            requests = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "recommend_cost_optimal_route",
                        "arguments": {
                            "baseline_model": "anthropic/claude-fable-5.2",
                            "input_tokens": 4000,
                            "output_tokens": 1000,
                            "allow_free": False,
                        },
                    },
                },
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "get_savings_and_entitlement", "arguments": {}},
                },
            ]
            stdin_payload = "\n".join(json.dumps(r) for r in requests) + "\n"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(server_script),
                    "--cache-path",
                    str(cache_file),
                    "--db-path",
                    str(db_file),
                    "--free-limit",
                    "5",
                ],
                input=stdin_payload,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            responses = [json.loads(line) for line in proc.stdout.strip().splitlines()]
            self.assertEqual(len(responses), 4)
            self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "llm-cost-router-mcp")
            tool_names = [t["name"] for t in responses[1]["result"]["tools"]]
            self.assertIn("probe_openai_gateway", tool_names)
            rec_payload = json.loads(responses[2]["result"]["content"][0]["text"])
            self.assertEqual(rec_payload["recommended_model"], "deepseek/deepseek-v4.1-flash-1017")
            ent_payload = json.loads(responses[3]["result"]["content"][0]["text"])
            self.assertEqual(ent_payload["quota_used_today"], 1)
            self.assertGreater(ent_payload["total_estimated_saved_usd"], 0.0)

    def test_live_openrouter_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            catalog = ModelPricingCatalog(
                cache_path=Path(tmpdir) / "live_cache.json",
                cache_ttl_seconds=0,
            )
            entries = catalog.load(force_refresh=True)
            self.assertGreater(len(entries), 100)
            self.assertEqual(catalog.source, "live:openrouter")

            router = CostOptimalRouter(catalog)
            free_models = router.find_free_models(min_context=128000, limit=5)
            self.assertGreater(len(free_models), 0)

            paid = sorted(
                [e for e in entries if e.is_text_output and not e.is_free and e.prompt_usd_per_m > 0],
                key=lambda e: e.prompt_usd_per_m + e.completion_usd_per_m,
                reverse=True,
            )
            rec = router.recommend_route(
                baseline_model=paid[0].id,
                input_tokens=4000,
                output_tokens=1000,
                min_context=64000,
                allow_free=False,
            )
            self.assertGreater(rec["saving_per_1k_calls_usd"], 0.0)

    def test_payhip_and_x402_upgrade_payload_and_wallet_validation(self) -> None:
        self.assertTrue(is_valid_evm_address("0x1111111111111111111111111111111111111111"))
        self.assertTrue(is_valid_evm_address(OWNER_DEFAULT_X402_RECIPIENT))
        self.assertFalse(is_valid_evm_address("0x1234"))
        self.assertFalse(is_valid_evm_address("not-an-address"))

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "wallet.db"
            with self.assertRaises(ValueError):
                EntitlementGuard(db_path=db_path, x402_recipient="0xinvalid")

            # Verify default owner EOA, default Payhip URL, and dual-chain X Layer (primary) + Base (fallback) accepts
            old_env_recipient = os.environ.pop("MCR_X402_RECIPIENT", None)
            old_env_payhip = os.environ.pop("MCR_PAYHIP_CHECKOUT_URL", None)
            try:
                default_guard = EntitlementGuard(db_path=db_path, free_daily_limit=0)
                default_res = default_guard.check_and_consume()
            finally:
                if old_env_recipient is not None:
                    os.environ["MCR_X402_RECIPIENT"] = old_env_recipient
                if old_env_payhip is not None:
                    os.environ["MCR_PAYHIP_CHECKOUT_URL"] = old_env_payhip

            self.assertFalse(default_res["allowed"])
            self.assertEqual(default_res["http_status"], 402)
            self.assertEqual(
                default_res["upgrade_options"]["payhip_checkout_url"],
                "https://payhip.com/b/AgDFy",
            )
            self.assertEqual(default_res["x402"]["payTo"], OWNER_DEFAULT_X402_RECIPIENT)
            self.assertEqual(default_res["x402"]["recipient"], OWNER_DEFAULT_X402_RECIPIENT)
            self.assertTrue(default_res["x402"]["recipient_configured"])
            self.assertEqual(len(default_res["accepts"]), 2)
            self.assertEqual(default_res["accepts"][0]["network"], "xlayer-mainnet")
            self.assertEqual(default_res["accepts"][0]["chainId"], "eip155:196")
            self.assertEqual(default_res["accepts"][0]["asset"], XLAYER_MAINNET_USDC_CONTRACT)
            self.assertEqual(default_res["accepts"][0]["payTo"], OWNER_DEFAULT_X402_RECIPIENT)
            self.assertEqual(default_res["accepts"][1]["network"], "base-mainnet")
            self.assertEqual(default_res["accepts"][1]["chainId"], "eip155:8453")
            self.assertEqual(default_res["accepts"][1]["asset"], BASE_MAINNET_USDC_CONTRACT)
            self.assertEqual(default_res["accepts"][1]["payTo"], OWNER_DEFAULT_X402_RECIPIENT)

            # Explicit empty string clears recipient into placeholder mode
            empty_guard = EntitlementGuard(db_path=db_path, free_daily_limit=0, x402_recipient="")
            empty_res = empty_guard.check_and_consume()
            self.assertFalse(empty_res["x402"]["recipient_configured"])

            # Explicit custom override works
            recipient = "0xAbCdEf0123456789AbCdEf0123456789AbCdEf01"
            guard = EntitlementGuard(
                db_path=db_path,
                free_daily_limit=0,
                payhip_checkout_url="https://payhip.com/b/DemoPayhip1",
                x402_recipient=recipient,
            )
            res = guard.check_and_consume()
            self.assertFalse(res["allowed"])
            self.assertEqual(res["http_status"], 402)
            self.assertEqual(res["upgrade_options"]["provider"], "payhip_paypal")
            self.assertEqual(
                res["upgrade_options"]["payhip_checkout_url"],
                "https://payhip.com/b/DemoPayhip1",
            )
            self.assertEqual(res["x402"]["network"], "xlayer-mainnet")
            self.assertEqual(res["x402"]["chain_id"], "eip155:196")
            self.assertEqual(res["x402"]["asset_contract"], XLAYER_MAINNET_USDC_CONTRACT)
            self.assertEqual(res["x402"]["payTo"], recipient)
            self.assertEqual(res["accepts"][0]["payTo"], recipient)
            self.assertEqual(res["accepts"][1]["payTo"], recipient)
            self.assertTrue(res["x402"]["recipient_configured"])
            serialized = json.dumps(res)
            self.assertNotIn("polar.sh", serialized.lower())
            self.assertNotIn("lemonsqueezy", serialized.lower())

    def test_payhip_v2_online_verification_and_sqlite_cache(self) -> None:
        request_count = {"n": 0}

        class MockPayhipHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                request_count["n"] += 1
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != "/api/v2/license/verify":
                    self.send_response(404)
                    self.end_headers()
                    return
                if self.headers.get("product-secret-key") != "prod-secret-xyz":
                    self.send_response(403)
                    self.end_headers()
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                key = (qs.get("license_key") or [""])[0]
                if key == "PAYHIP-VALID-001":
                    body = json.dumps(
                        {
                            "data": {
                                "enabled": True,
                                "product_link": "Demo1",
                                "license_key": key,
                                "buyer_email": "buyer@example.com",
                                "uses": 1,
                            }
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if key == "PAYHIP-REFUNDED-002":
                    body = json.dumps(
                        {
                            "data": {
                                "enabled": False,
                                "product_link": "Demo1",
                                "license_key": key,
                                "buyer_email": "refunded@example.com",
                            }
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                # Payhip returns empty body for non-existent license keys
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:
                return

        server = HTTPServer(("127.0.0.1", 0), MockPayhipHandler)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                guard = EntitlementGuard(
                    db_path=Path(tmpdir) / "payhip.db",
                    free_daily_limit=0,
                    payhip_product_secret="prod-secret-xyz",
                    payhip_verify_url=f"http://127.0.0.1:{port}/api/v2/license/verify",
                    online_cache_ttl_seconds=3600,
                )
                ok1 = guard.check_and_consume(license_key_override="PAYHIP-VALID-001")
                self.assertTrue(ok1["allowed"])
                self.assertEqual(ok1["tier"], "pro")
                self.assertEqual(ok1["license_subject"], "buyer@example.com")
                self.assertEqual(request_count["n"], 1)

                # Second call with same key should hit SQLite cache
                ok2 = guard.check_and_consume(license_key_override="PAYHIP-VALID-001")
                self.assertTrue(ok2["allowed"])
                self.assertEqual(request_count["n"], 1)

                # Refunded key (enabled=False) must be rejected with 402
                refunded = guard.check_and_consume(license_key_override="PAYHIP-REFUNDED-002")
                self.assertFalse(refunded["allowed"])
                self.assertEqual(refunded["http_status"], 402)
                self.assertEqual(request_count["n"], 2)

                # Empty-body unknown key must be rejected with 402
                unknown = guard.check_and_consume(license_key_override="PAYHIP-UNKNOWN-999")
                self.assertFalse(unknown["allowed"])
                self.assertEqual(unknown["http_status"], 402)
                self.assertEqual(request_count["n"], 3)
        finally:
            server.shutdown()
            server.server_close()

    def test_generate_payhip_keys_cli_and_expiry(self) -> None:
        script = Path(__file__).resolve().parent / "generate_payhip_keys.py"
        secret = "cli-batch-test-secret"
        with tempfile.TemporaryDirectory() as tmpdir:
            txt_path = Path(tmpdir) / "keys.txt"
            csv_path = Path(tmpdir) / "keys.csv"

            p_txt = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--count",
                    "5",
                    "--tier",
                    "pro",
                    "--prefix",
                    "batch",
                    "--format",
                    "txt",
                    "--output",
                    str(txt_path),
                    "--secret",
                    secret,
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(p_txt.returncode, 0, msg=p_txt.stderr)
            lines = [ln.strip() for ln in txt_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 5)
            self.assertEqual(len(set(lines)), 5)

            guard = EntitlementGuard(
                db_path=Path(tmpdir) / "batch.db",
                free_daily_limit=0,
                signing_secret=secret,
            )
            for key in lines:
                res = guard.check_and_consume(license_key_override=key)
                self.assertTrue(res["allowed"])
                self.assertEqual(res["tier"], "pro")

            p_csv = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--count",
                    "3",
                    "--tier",
                    "team",
                    "--days",
                    "30",
                    "--format",
                    "csv",
                    "--output",
                    str(csv_path),
                    "--secret",
                    secret,
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(p_csv.returncode, 0, msg=p_csv.stderr)
            rows = list(csv.DictReader(io.StringIO(csv_path.read_text(encoding="utf-8"))))
            self.assertEqual(len(rows), 3)
            for row in rows:
                self.assertEqual(row["tier"], "team")
                self.assertTrue(row["expires_at"].isdigit())
                ok_now, _ = verify_license_key(row["license_key"], secret=secret)
                self.assertTrue(ok_now)

            # Verify expired key rejection
            expired_key = issue_license_key(
                tier="pro",
                subject="expired-user",
                secret=secret,
                expires_at=int(time.time()) - 10,
                jti="exp-1",
            )
            ok_exp, claims_exp = verify_license_key(expired_key, secret=secret)
            self.assertFalse(ok_exp)
            self.assertIsNone(claims_exp)


if __name__ == "__main__":
    unittest.main()
