#!/usr/bin/env python3
"""AI Gateway Pulse & Cost-Router MCP Server (JSON-RPC 2.0 over stdio + CLI demo)."""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sys
import tempfile
import threading
from typing import Any

from router_core import (
    DEFAULT_CACHE_PATH,
    DEFAULT_DB_PATH,
    DEFAULT_SIGNING_SECRET,
    CostOptimalRouter,
    EntitlementGuard,
    GatewayHealthProber,
    ModelPricingCatalog,
    issue_license_key,
)

SERVER_NAME = "llm-cost-router-mcp"
SERVER_VERSION = "0.2.0"
PROTOCOL_VERSION = "2024-11-05"

TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "list_free_high_context_models",
        "description": (
            "Scan live OpenRouter pricing to list $0/token models meeting a minimum "
            "context window (e.g. 128k+) for zero-cost agent routing."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "min_context": {"type": "integer", "default": 128000, "minimum": 0},
                "keyword": {"type": "string", "default": ""},
                "limit": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50},
                "license_key": {"type": "string"},
            },
        },
    },
    {
        "name": "recommend_cost_optimal_route",
        "description": (
            "Compare a flagship baseline model against cheaper/free high-context "
            "models for a workload and compute savings per 1,000 calls plus fallback chain."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["baseline_model"],
            "properties": {
                "baseline_model": {"type": "string"},
                "input_tokens": {"type": "integer", "default": 4000, "minimum": 0},
                "output_tokens": {"type": "integer", "default": 1000, "minimum": 0},
                "min_context": {"type": "integer", "default": 64000, "minimum": 0},
                "allow_free": {"type": "boolean", "default": True},
                "allow_batch": {"type": "boolean", "default": False},
                "license_key": {"type": "string"},
            },
        },
    },
    {
        "name": "probe_openai_gateway",
        "description": (
            "Perform a read-only /v1/models health, latency, and model inventory check "
            "on an OpenAI-compatible gateway such as sub2api, new-api, or LiteLLM."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["base_url"],
            "properties": {
                "base_url": {"type": "string"},
                "api_key": {"type": "string"},
                "timeout_seconds": {"type": "number", "default": 6.0, "minimum": 0.5},
            },
        },
    },
    {
        "name": "get_savings_and_entitlement",
        "description": (
            "Return current tier (free/pro), daily routing quota usage, and cumulative "
            "estimated USD savings recorded in SQLite."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "license_key": {"type": "string"},
            },
        },
    },
]


class CostRouterMCPApp:
    """Dispatches MCP JSON-RPC 2.0 requests to router, prober, and entitlement guard."""

    def __init__(
        self,
        catalog: ModelPricingCatalog,
        guard: EntitlementGuard,
        prober: GatewayHealthProber | None = None,
    ) -> None:
        self.catalog = catalog
        self.router = CostOptimalRouter(catalog)
        self.guard = guard
        self.prober = prober or GatewayHealthProber()

    def call_tool(self, name: str, arguments: dict[str, Any] | None) -> tuple[dict[str, Any], bool]:
        args = arguments or {}
        if name == "get_savings_and_entitlement":
            return self.guard.status(license_key_override=args.get("license_key")), False

        if name == "probe_openai_gateway":
            base_url = str(args.get("base_url") or "").strip()
            if not base_url:
                return {"error": "Missing required argument: base_url"}, True
            res = self.prober.probe_endpoint(
                base_url=base_url,
                api_key=args.get("api_key"),
                timeout=float(args.get("timeout_seconds", 6.0)),
            )
            return res, False

        if name == "list_free_high_context_models":
            gate = self.guard.check_and_consume(license_key_override=args.get("license_key"))
            if not gate["allowed"]:
                return gate, True
            models = self.router.find_free_models(
                min_context=int(args.get("min_context", 128000)),
                keyword=str(args.get("keyword", "")),
                limit=int(args.get("limit", 10)),
            )
            return {
                "entitlement": gate,
                "catalog_source": self.catalog.source,
                "count": len(models),
                "models": models,
            }, False

        if name == "recommend_cost_optimal_route":
            gate = self.guard.check_and_consume(license_key_override=args.get("license_key"))
            if not gate["allowed"]:
                return gate, True
            baseline_model = str(args.get("baseline_model") or "").strip()
            if not baseline_model:
                return {"error": "Missing required argument: baseline_model"}, True
            try:
                rec = self.router.recommend_route(
                    baseline_model=baseline_model,
                    input_tokens=int(args.get("input_tokens", 4000)),
                    output_tokens=int(args.get("output_tokens", 1000)),
                    min_context=int(args.get("min_context", 64000)),
                    allow_free=bool(args.get("allow_free", True)),
                    allow_batch=bool(args.get("allow_batch", False)),
                )
            except ValueError as exc:
                return {"error": str(exc)}, True
            self.guard.record_savings(rec.get("saving_per_call_usd", 0.0))
            rec["entitlement"] = self.guard.status(license_key_override=args.get("license_key"))
            return rec, False

        return {"error": f"Unknown tool: {name}"}, True

    def handle_jsonrpc(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method")
        req_id = msg.get("id")

        # JSON-RPC notifications have no id and expect no reply
        if method == "notifications/initialized" or (req_id is None and str(method).startswith("notifications/")):
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS_SPEC}}

        if method == "tools/call":
            params = msg.get("params") or {}
            tool_name = params.get("name", "")
            tool_args = params.get("arguments") or {}
            payload, is_err = self.call_tool(tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}
                    ],
                    "isError": is_err,
                },
            }

        if req_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def serve_stdio(app: CostRouterMCPApp) -> int:
    for line in sys.stdin:
        text = line.strip()
        if not text:
            continue
        try:
            msg = json.loads(text)
        except json.JSONDecodeError as exc:
            err_resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(err_resp) + "\n")
            sys.stdout.flush()
            continue

        resp = app.handle_jsonrpc(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


def _start_local_demo_gateway() -> tuple[HTTPServer, str]:
    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/v1/models":
                body = json.dumps(
                    {
                        "object": "list",
                        "data": [
                            {"id": "claude-sonnet-4-5", "object": "model"},
                            {"id": "gpt-4o", "object": "model"},
                            {"id": "gemini-2.5-pro", "object": "model"},
                        ],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


def run_demo(cache_path: Path, gateway_url: str | None = None) -> int:
    catalog = ModelPricingCatalog(cache_path=cache_path)
    entries = catalog.load()
    router = CostOptimalRouter(catalog)

    free_models = router.find_free_models(min_context=128000, limit=5)
    spreads = router.find_tier_spreads(limit=5)

    # Pick a representative paid flagship baseline present in the live catalog
    preferred = [
        "anthropic/claude-fable-5.2",
        "openai/gpt-6.2-astra",
        "anthropic/claude-sonnet-4.5",
        "openai/gpt-4o",
    ]
    available_ids = {e.id for e in entries}
    baseline_id = next((m for m in preferred if m in available_ids), None)
    if baseline_id is None:
        paid = sorted(
            [e for e in entries if not e.is_free and e.prompt_usd_per_m > 0],
            key=lambda e: e.prompt_usd_per_m + e.completion_usd_per_m,
            reverse=True,
        )
        baseline_id = paid[0].id

    paid_route = router.recommend_route(
        baseline_model=baseline_id,
        input_tokens=8000,
        output_tokens=2000,
        min_context=128000,
        allow_free=False,
    )
    free_route = router.recommend_route(
        baseline_model=baseline_id,
        input_tokens=8000,
        output_tokens=2000,
        min_context=128000,
        allow_free=True,
    )

    prober = GatewayHealthProber()
    local_server = None
    try:
        if gateway_url:
            probe_target = gateway_url
            probe_label = f"外部网关 `{gateway_url}`"
        else:
            local_server, probe_target = _start_local_demo_gateway()
            probe_label = f"本地模拟 sub2api 兼容网关 `{probe_target}`"
        probe_res = prober.probe_endpoint(probe_target, api_key="sk-demo-sub2api")
    finally:
        if local_server is not None:
            local_server.shutdown()
            local_server.server_close()

    with tempfile.TemporaryDirectory() as tmpdir:
        demo_guard = EntitlementGuard(
            db_path=Path(tmpdir) / "demo_entitlements.db",
            free_daily_limit=2,
            signing_secret=DEFAULT_SIGNING_SECRET,
        )
        app = CostRouterMCPApp(catalog=catalog, guard=demo_guard, prober=prober)
        r1, err1 = app.call_tool(
            "recommend_cost_optimal_route",
            {"baseline_model": baseline_id, "input_tokens": 8000, "output_tokens": 2000},
        )
        r2, err2 = app.call_tool(
            "list_free_high_context_models",
            {"min_context": 128000, "limit": 3},
        )
        r3_blocked, err3 = app.call_tool(
            "recommend_cost_optimal_route",
            {"baseline_model": baseline_id, "input_tokens": 8000, "output_tokens": 2000},
        )
        pro_key = issue_license_key(tier="pro", subject="talkingape", secret=DEFAULT_SIGNING_SECRET)
        r4_unlocked, err4 = app.call_tool(
            "recommend_cost_optimal_route",
            {
                "baseline_model": baseline_id,
                "input_tokens": 8000,
                "output_tokens": 2000,
                "license_key": pro_key,
            },
        )

    print("# AI Gateway Pulse & Cost-Router MCP — Live MVP Demo")
    print("")
    print(f"- **实时价格源**: `{catalog.source}`（共加载 **{len(entries)}** 个模型）")
    print(f"- **网关探测 ({probe_label})**: ok=`{probe_res['ok']}`, status=`{probe_res['status_code']}`, "
          f"latency=`{probe_res['latency_ms']}ms`, models=`{probe_res['model_count']}` ({probe_res['sample_models']})")
    print("")
    print("## 1. 旗舰模型降本路由测算 (8k in / 2k out, min_context=128k)")
    print(f"- **基线模型**: `{baseline_id}` — 每 1,000 次调用成本 `${paid_route['baseline_per_1k_calls_usd']:.2f}`")
    print(f"- **付费最优替代**: `{paid_route['recommended_model']}` — 每 1,000 次成本 `${paid_route['recommended_per_1k_calls_usd']:.4f}`，"
          f"立省 `${paid_route['saving_per_1k_calls_usd']:.2f}` ({paid_route['discount_pct']}%)")
    print(f"- **限免最优替代**: `{free_route['recommended_model']}` — 每 1,000 次成本 `$0.00`，"
          f"立省 `${free_route['saving_per_1k_calls_usd']:.2f}` (回退链: `{' -> '.join(free_route['fallback_chain'])}`)")
    print("")
    print("## 2. 当前在线高上下文 (>=128k) 限免模型 Top 5")
    for m in free_models:
        print(f"- `{m['id']}` (context={m['context_length']:,})")
    print("")
    print("## 3. 同基座标准版 vs 折扣/限免价差 Top 5")
    for sp in spreads:
        print(
            f"- `{sp['base_id']}`: `{sp['standard_model']}` (${sp['standard_prompt_per_m']}/${sp['standard_completion_per_m']}) "
            f"-> `{sp['discount_model']}` (${sp['discount_prompt_per_m']}/${sp['discount_completion_per_m']}) "
            f"[降本 {sp['discount_pct']}%]"
        )
    print("")
    print("## 4. 商业化配额与 HTTP 402 / Payhip + x402 门禁闭环实测")
    print(f"- 第 1 次免费调用: allowed=`{not err1}`, remaining=`{r1['entitlement']['quota_remaining_today']}`")
    print(f"- 第 2 次免费调用: allowed=`{not err2}`, remaining=`{r2['entitlement']['quota_remaining']}`")
    accepted_networks = ", ".join(item["network"] for item in r3_blocked.get("accepts", []))
    print(
        f"- 第 3 次超额触发: isError=`{err3}`, http_status=`{r3_blocked['http_status']}`, "
        f"payhip=`{r3_blocked['upgrade_options']['payhip_checkout_url']}`, "
        f"x402=`{r3_blocked['x402']['amount_usdc']} {r3_blocked['x402']['currency']}` "
        f"(accepts=[`{accepted_networks}`], payTo=`{r3_blocked['x402']['payTo']}`, "
        f"recipient_configured=`{r3_blocked['x402']['recipient_configured']}`)"
    )
    print(f"- 传入签名 Pro Key 后第 4 次调用: allowed=`{not err4}`, tier=`{r4_unlocked['entitlement']['tier']}`, "
          f"subject=`{r4_unlocked['entitlement']['license_subject']}`")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="AI Gateway Pulse & Cost-Router MCP Server")
    parser.add_argument("--demo", action="store_true", help="Run live end-to-end MVP demo")
    parser.add_argument("--gateway-url", default=None, help="Optional OpenAI-compatible gateway URL for --demo")
    parser.add_argument("--issue-demo-license", metavar="TIER", help="Issue a signed demo license key (e.g. pro)")
    parser.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH, help="SQLite database path")
    parser.add_argument("--cache-path", type=Path, default=DEFAULT_CACHE_PATH, help="Pricing cache JSON path")
    parser.add_argument("--free-limit", type=int, default=20, help="Daily free routing quota (default: 20)")
    args = parser.parse_args()

    if args.issue_demo_license:
        print(issue_license_key(tier=args.issue_demo_license, subject="talkingape"))
        return 0

    if args.demo:
        return run_demo(cache_path=args.cache_path, gateway_url=args.gateway_url)

    catalog = ModelPricingCatalog(cache_path=args.cache_path)
    guard = EntitlementGuard(db_path=args.db_path, free_daily_limit=args.free_limit)
    app = CostRouterMCPApp(catalog=catalog, guard=guard)
    return serve_stdio(app)


if __name__ == "__main__":
    sys.exit(main())
