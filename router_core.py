#!/usr/bin/env python3
"""Core pricing, cost-optimal routing, gateway probing, and monetization gate."""

from __future__ import annotations

from contextlib import closing
import base64
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
DEFAULT_CACHE_PATH = Path(__file__).resolve().parent / ".cache" / "openrouter_models.json"
DEFAULT_DB_PATH = Path(__file__).resolve().parent / ".cache" / "entitlements.db"
DEFAULT_SIGNING_SECRET = os.environ.get("MCR_LICENSE_SECRET", "miner-dev-demo-secret-v1")
DEFAULT_PAYHIP_CHECKOUT_URL = os.environ.get(
    "MCR_PAYHIP_CHECKOUT_URL", "https://github.com/talkingape/llm-cost-router-mcp"
)
DEFAULT_PAYHIP_PRODUCT_SECRET = os.environ.get("MCR_PAYHIP_PRODUCT_SECRET", "")
DEFAULT_PAYHIP_VERIFY_URL = os.environ.get(
    "MCR_PAYHIP_VERIFY_URL", "https://payhip.com/api/v2/license/verify"
)
OWNER_DEFAULT_X402_RECIPIENT = "0x13523bEBaf8d054beB8470911F5A6d5275E7E60a"
DEFAULT_X402_RECIPIENT = os.environ.get("MCR_X402_RECIPIENT", OWNER_DEFAULT_X402_RECIPIENT)
XLAYER_MAINNET_USDC_CONTRACT = "0x74b7f16337b8972027f6196a17a631ac6de26d22"
BASE_MAINNET_USDC_CONTRACT = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
USER_AGENT = "LLM-Cost-Router-MCP/0.2.0"


def is_valid_evm_address(address: str) -> bool:
    """Validate 0x-prefixed 20-byte EVM address format."""
    if not isinstance(address, str) or len(address) != 42 or not address.startswith("0x"):
        return False
    try:
        int(address[2:], 16)
        return True
    except ValueError:
        return False


def build_x402_accepts(pay_to: str, amount_usdc: str = "0.01") -> list[dict[str, Any]]:
    """Build dual-chain native USDC x402 payment options (X Layer primary, Base fallback)."""
    max_amount_required = str(int(round(float(amount_usdc) * 1_000_000)))
    return [
        {
            "scheme": "exact",
            "network": "xlayer-mainnet",
            "chainId": "eip155:196",
            "currency": "USDC",
            "asset": XLAYER_MAINNET_USDC_CONTRACT,
            "amount_usdc": amount_usdc,
            "maxAmountRequired": max_amount_required,
            "payTo": pay_to,
            "maxTimeoutSeconds": 300,
            "description": "Primary: OKX X Layer Mainnet Native USDC",
        },
        {
            "scheme": "exact",
            "network": "base-mainnet",
            "chainId": "eip155:8453",
            "currency": "USDC",
            "asset": BASE_MAINNET_USDC_CONTRACT,
            "amount_usdc": amount_usdc,
            "maxAmountRequired": max_amount_required,
            "payTo": pay_to,
            "maxTimeoutSeconds": 300,
            "description": "Fallback: Base Mainnet Native USDC",
        },
    ]


def _utc_day() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64u_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


@dataclass(frozen=True)
class ModelEntry:
    id: str
    base_id: str
    name: str
    context_length: int
    prompt_usd_per_m: float
    completion_usd_per_m: float
    is_free: bool
    is_batch: bool
    is_text_output: bool = True

    def call_cost_usd(self, input_tokens: int, output_tokens: int) -> float:
        return (
            (input_tokens / 1_000_000.0) * self.prompt_usd_per_m
            + (output_tokens / 1_000_000.0) * self.completion_usd_per_m
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ModelPricingCatalog:
    """Loads and caches OpenRouter model pricing or accepts an offline fixture."""

    def __init__(
        self,
        cache_path: Path | None = DEFAULT_CACHE_PATH,
        cache_ttl_seconds: int = 3600,
        models_data: list[dict[str, Any]] | None = None,
    ) -> None:
        self.cache_path = cache_path
        self.cache_ttl_seconds = cache_ttl_seconds
        self._raw_models = models_data
        self._entries: list[ModelEntry] | None = None
        self.source: str = "fixture" if models_data is not None else "unloaded"

    def load(self, force_refresh: bool = False) -> list[ModelEntry]:
        if self._entries is not None and not force_refresh:
            return self._entries

        if self._raw_models is not None:
            raw = self._raw_models
            self.source = "fixture"
        else:
            raw = self._load_from_cache_or_network(force_refresh=force_refresh)

        entries: list[ModelEntry] = []
        for item in raw:
            mid = str(item.get("id") or "").strip()
            if not mid:
                continue
            pricing = item.get("pricing") or {}
            try:
                prompt_per_tok = float(pricing.get("prompt") or 0.0)
                comp_per_tok = float(pricing.get("completion") or 0.0)
            except (TypeError, ValueError):
                continue
            if prompt_per_tok < 0 or comp_per_tok < 0:
                continue
            prompt_per_m = round(prompt_per_tok * 1_000_000.0, 6)
            comp_per_m = round(comp_per_tok * 1_000_000.0, 6)
            ctx = int(item.get("context_length") or 0)
            base_id, _, variant = mid.partition(":")
            is_free = (prompt_per_m == 0.0 and comp_per_m == 0.0) or variant == "free"
            is_batch = variant == "batch"
            out_mods = ((item.get("architecture") or {}).get("output_modalities")) or ["text"]
            is_text_output = out_mods == ["text"]
            entries.append(
                ModelEntry(
                    id=mid,
                    base_id=base_id,
                    name=str(item.get("name") or mid),
                    context_length=ctx,
                    prompt_usd_per_m=prompt_per_m,
                    completion_usd_per_m=comp_per_m,
                    is_free=is_free,
                    is_batch=is_batch,
                    is_text_output=is_text_output,
                )
            )
        self._entries = entries
        return entries

    def _load_from_cache_or_network(self, force_refresh: bool) -> list[dict[str, Any]]:
        if (
            not force_refresh
            and self.cache_path is not None
            and self.cache_path.exists()
        ):
            age = time.time() - self.cache_path.stat().st_mtime
            if age <= self.cache_ttl_seconds:
                cached = json.loads(self.cache_path.read_text(encoding="utf-8"))
                self.source = f"cache:{self.cache_path}"
                return cached.get("data", [])

        req = urllib.request.Request(
            OPENROUTER_MODELS_URL,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except Exception:
            if self.cache_path is not None and self.cache_path.exists():
                cached = json.loads(self.cache_path.read_text(encoding="utf-8"))
                self.source = f"stale-cache:{self.cache_path}"
                return cached.get("data", [])
            raise

        if self.cache_path is not None:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload), encoding="utf-8")
            os.replace(tmp, self.cache_path)

        self.source = "live:openrouter"
        return payload.get("data", [])


class CostOptimalRouter:
    """Finds free high-context windows, tier spreads, and cost-saving LLM routes."""

    def __init__(self, catalog: ModelPricingCatalog) -> None:
        self.catalog = catalog

    def find_free_models(
        self, min_context: int = 128000, keyword: str = "", limit: int = 20
    ) -> list[dict[str, Any]]:
        entries = self.catalog.load()
        kw = keyword.strip().lower()
        matches = [
            e
            for e in entries
            if e.is_free
            and e.is_text_output
            and e.context_length >= min_context
            and (not kw or kw in e.id.lower() or kw in e.name.lower())
        ]
        matches.sort(key=lambda e: (e.context_length, e.id), reverse=True)
        return [e.to_dict() for e in matches[:limit]]

    def find_tier_spreads(self, limit: int = 10) -> list[dict[str, Any]]:
        entries = self.catalog.load()
        by_base: dict[str, list[ModelEntry]] = {}
        for e in entries:
            by_base.setdefault(e.base_id, []).append(e)

        spreads: list[dict[str, Any]] = []
        for base_id, group in by_base.items():
            if len(group) < 2:
                continue
            ordered = sorted(
                group, key=lambda x: x.prompt_usd_per_m + x.completion_usd_per_m
            )
            cheapest = ordered[0]
            priciest = ordered[-1]
            hi = priciest.prompt_usd_per_m + priciest.completion_usd_per_m
            lo = cheapest.prompt_usd_per_m + cheapest.completion_usd_per_m
            if hi <= lo or hi <= 0:
                continue
            discount_pct = round(((hi - lo) / hi) * 100.0, 2)
            spreads.append(
                {
                    "base_id": base_id,
                    "standard_model": priciest.id,
                    "standard_prompt_per_m": priciest.prompt_usd_per_m,
                    "standard_completion_per_m": priciest.completion_usd_per_m,
                    "discount_model": cheapest.id,
                    "discount_prompt_per_m": cheapest.prompt_usd_per_m,
                    "discount_completion_per_m": cheapest.completion_usd_per_m,
                    "discount_pct": discount_pct,
                    "saving_per_1m_io_sum": round(hi - lo, 6),
                    "context_length": priciest.context_length,
                }
            )
        spreads.sort(key=lambda x: (x["discount_pct"], x["saving_per_1m_io_sum"]), reverse=True)
        return spreads[:limit]

    def recommend_route(
        self,
        baseline_model: str,
        input_tokens: int,
        output_tokens: int,
        min_context: int = 64000,
        allow_free: bool = True,
        allow_batch: bool = False,
        top_alternatives: int = 3,
    ) -> dict[str, Any]:
        if input_tokens < 0 or output_tokens < 0:
            raise ValueError("Token counts must be non-negative.")

        entries = self.catalog.load()
        by_id = {e.id: e for e in entries}
        baseline = by_id.get(baseline_model)
        if baseline is None:
            close = [e.id for e in entries if baseline_model.lower() in e.id.lower()][:5]
            raise ValueError(
                f"Unknown baseline model '{baseline_model}'. Closest matches: {close}"
            )

        base_cost = baseline.call_cost_usd(input_tokens, output_tokens)
        candidates: list[tuple[float, ModelEntry]] = []
        for e in entries:
            if e.id == baseline.id:
                continue
            if not e.is_text_output:
                continue
            if e.context_length < min_context:
                continue
            if e.is_free and not allow_free:
                continue
            if e.is_batch and not allow_batch:
                continue
            cost = e.call_cost_usd(input_tokens, output_tokens)
            if cost < base_cost:
                candidates.append((cost, e))

        candidates.sort(key=lambda pair: (pair[0], -pair[1].context_length, pair[1].id))
        if not candidates:
            return {
                "baseline_model": baseline.id,
                "baseline_call_usd": round(base_cost, 6),
                "baseline_per_1k_calls_usd": round(base_cost * 1000.0, 4),
                "recommended_model": baseline.id,
                "recommended_call_usd": round(base_cost, 6),
                "saving_per_call_usd": 0.0,
                "saving_per_1k_calls_usd": 0.0,
                "discount_pct": 0.0,
                "alternatives": [],
                "fallback_chain": [baseline.id],
                "catalog_source": self.catalog.source,
            }

        best_cost, best = candidates[0]
        paid_candidates = [pair for pair in candidates if not pair[1].is_free]
        saving_call = base_cost - best_cost
        discount_pct = round((saving_call / base_cost) * 100.0, 2) if base_cost > 0 else 0.0

        alternatives: list[dict[str, Any]] = []
        for cost, entry in candidates[:top_alternatives]:
            diff = base_cost - cost
            alternatives.append(
                {
                    "id": entry.id,
                    "context_length": entry.context_length,
                    "is_free": entry.is_free,
                    "is_batch": entry.is_batch,
                    "call_usd": round(cost, 6),
                    "per_1k_calls_usd": round(cost * 1000.0, 4),
                    "saving_per_1k_calls_usd": round(diff * 1000.0, 4),
                    "discount_pct": round((diff / base_cost) * 100.0, 2) if base_cost > 0 else 0.0,
                }
            )

        fallback_chain = [best.id]
        if paid_candidates and paid_candidates[0][1].id != best.id:
            fallback_chain.append(paid_candidates[0][1].id)
        fallback_chain.append(baseline.id)

        return {
            "baseline_model": baseline.id,
            "baseline_call_usd": round(base_cost, 6),
            "baseline_per_1k_calls_usd": round(base_cost * 1000.0, 4),
            "recommended_model": best.id,
            "recommended_call_usd": round(best_cost, 6),
            "recommended_per_1k_calls_usd": round(best_cost * 1000.0, 4),
            "saving_per_call_usd": round(saving_call, 6),
            "saving_per_1k_calls_usd": round(saving_call * 1000.0, 4),
            "discount_pct": discount_pct,
            "cheapest_paid_model": paid_candidates[0][1].id if paid_candidates else None,
            "cheapest_paid_per_1k_calls_usd": (
                round(paid_candidates[0][0] * 1000.0, 4) if paid_candidates else None
            ),
            "alternatives": alternatives,
            "fallback_chain": fallback_chain,
            "catalog_source": self.catalog.source,
        }


class GatewayHealthProber:
    """Read-only probe for OpenAI-compatible gateways (sub2api, new-api, LiteLLM)."""

    @staticmethod
    def _models_url(base_url: str) -> str:
        clean = base_url.strip().rstrip("/")
        if clean.endswith("/v1/models"):
            return clean
        if clean.endswith("/v1"):
            return f"{clean}/models"
        return f"{clean}/v1/models"

    def probe_endpoint(
        self, base_url: str, api_key: str | None = None, timeout: float = 6.0
    ) -> dict[str, Any]:
        endpoint = self._models_url(base_url)
        headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"

        req = urllib.request.Request(endpoint, headers=headers, method="GET")
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
                raw = resp.read().decode("utf-8", errors="replace")
                payload = json.loads(raw)
                data = payload.get("data", []) if isinstance(payload, dict) else []
                sample = [str(m.get("id")) for m in data[:5] if isinstance(m, dict) and m.get("id")]
                return {
                    "ok": resp.status == 200,
                    "status_code": resp.status,
                    "latency_ms": latency_ms,
                    "endpoint": endpoint,
                    "auth_sent": bool(api_key),
                    "model_count": len(data) if isinstance(data, list) else 0,
                    "sample_models": sample,
                    "error": None,
                }
        except urllib.error.HTTPError as exc:
            latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
            code, reason = exc.code, exc.reason
            exc.close()
            return {
                "ok": False,
                "status_code": code,
                "latency_ms": latency_ms,
                "endpoint": endpoint,
                "auth_sent": bool(api_key),
                "model_count": 0,
                "sample_models": [],
                "error": f"HTTP {code}: {reason}",
            }
        except Exception as exc:
            latency_ms = round((time.monotonic() - t0) * 1000.0, 2)
            return {
                "ok": False,
                "status_code": None,
                "latency_ms": latency_ms,
                "endpoint": endpoint,
                "auth_sent": bool(api_key),
                "model_count": 0,
                "sample_models": [],
                "error": f"{type(exc).__name__}: {exc}",
            }


def issue_license_key(
    tier: str = "pro",
    subject: str = "demo-user",
    secret: str = DEFAULT_SIGNING_SECRET,
    expires_at: int | None = None,
    jti: str | None = None,
) -> str:
    """Generate an offline HMAC-SHA256 signed Pro license key (MCR1.<payload>.<sig>)."""
    if tier not in ("pro", "team", "enterprise"):
        raise ValueError(f"Unsupported license tier: {tier}")
    payload: dict[str, Any] = {
        "tier": tier,
        "sub": subject,
        "iat": int(time.time()),
    }
    if jti:
        payload["jti"] = jti
    if expires_at is not None:
        payload["exp"] = int(expires_at)
    payload_b64 = _b64u_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return f"MCR1.{payload_b64}.{_b64u_encode(sig)}"


def verify_license_key(
    license_key: str | None,
    secret: str = DEFAULT_SIGNING_SECRET,
    now_ts: int | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    """Verify HMAC-SHA256 signed license key (including optional expiry)."""
    if not license_key or not isinstance(license_key, str):
        return False, None
    parts = license_key.strip().split(".")
    if len(parts) != 3 or parts[0] != "MCR1":
        return False, None
    _, payload_b64, sig_b64 = parts
    expected_sig = hmac.new(
        secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256
    ).digest()
    try:
        actual_sig = _b64u_decode(sig_b64)
    except Exception:
        return False, None
    if not hmac.compare_digest(expected_sig, actual_sig):
        return False, None
    try:
        payload = json.loads(_b64u_decode(payload_b64).decode("utf-8"))
    except Exception:
        return False, None
    if not isinstance(payload, dict) or payload.get("tier") not in ("pro", "team", "enterprise"):
        return False, None
    if "exp" in payload and payload["exp"] is not None:
        current_ts = int(now_ts) if now_ts is not None else int(time.time())
        try:
            if int(payload["exp"]) < current_ts:
                return False, None
        except (TypeError, ValueError):
            return False, None
    return True, payload


def verify_payhip_license_online(
    license_key: str,
    product_secret: str,
    verify_url: str = DEFAULT_PAYHIP_VERIFY_URL,
    timeout: float = 5.0,
) -> tuple[bool, dict[str, Any] | None]:
    """Verify a Payhip license key via Payhip License Key API v2."""
    clean_key = (license_key or "").strip()
    if not clean_key or not product_secret:
        return False, None
    sep = "&" if "?" in verify_url else "?"
    endpoint = f"{verify_url}{sep}license_key={urllib.parse.quote(clean_key)}"
    req = urllib.request.Request(
        endpoint,
        headers={
            "product-secret-key": product_secret,
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError):
        return False, None

    if not raw:
        # Payhip API returns an empty body for non-existent or invalid keys.
        return False, None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return False, None
    if not isinstance(payload, dict):
        return False, None
    data = payload.get("data")
    if not isinstance(data, dict) or data.get("enabled") is not True:
        return False, None
    claims = {
        "tier": "pro",
        "sub": data.get("buyer_email") or data.get("product_link") or "payhip-buyer",
        "source": "payhip_online",
        "payhip_data": data,
    }
    return True, claims


class EntitlementGuard:
    """SQLite-backed quota, savings meter, Payhip + offline license check, and HTTP 402/x402 gate."""

    def __init__(
        self,
        db_path: Path = DEFAULT_DB_PATH,
        free_daily_limit: int = 20,
        signing_secret: str = DEFAULT_SIGNING_SECRET,
        license_key: str | None = None,
        payhip_checkout_url: str | None = None,
        payhip_product_secret: str | None = None,
        payhip_verify_url: str | None = None,
        x402_recipient: str | None = None,
        online_cache_ttl_seconds: int = 3600,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.free_daily_limit = free_daily_limit
        self.signing_secret = signing_secret
        self.license_key = license_key or os.environ.get("MCR_LICENSE_KEY")
        self.payhip_checkout_url = (
            payhip_checkout_url
            if payhip_checkout_url is not None
            else os.environ.get("MCR_PAYHIP_CHECKOUT_URL", DEFAULT_PAYHIP_CHECKOUT_URL)
        )
        self.payhip_product_secret = (
            payhip_product_secret
            if payhip_product_secret is not None
            else os.environ.get("MCR_PAYHIP_PRODUCT_SECRET", DEFAULT_PAYHIP_PRODUCT_SECRET)
        )
        self.payhip_verify_url = (
            payhip_verify_url
            if payhip_verify_url is not None
            else os.environ.get("MCR_PAYHIP_VERIFY_URL", DEFAULT_PAYHIP_VERIFY_URL)
        )
        resolved_recipient = (
            x402_recipient
            if x402_recipient is not None
            else os.environ.get("MCR_X402_RECIPIENT", OWNER_DEFAULT_X402_RECIPIENT)
        ).strip()
        if resolved_recipient and not is_valid_evm_address(resolved_recipient):
            raise ValueError(
                "Invalid x402 USDC recipient address; expected 0x-prefixed 40 hex chars."
            )
        self.x402_recipient = resolved_recipient
        self.online_cache_ttl_seconds = max(0, int(online_cache_ttl_seconds))
        self._init_db()

    def _connect(self) -> Any:
        return closing(sqlite3.connect(str(self.db_path)))

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS usage_daily (
                    day_utc TEXT PRIMARY KEY,
                    calls_used INTEGER NOT NULL DEFAULT 0,
                    estimated_saved_usd REAL NOT NULL DEFAULT 0.0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS license_cache (
                    key_hash TEXT PRIMARY KEY,
                    valid INTEGER NOT NULL,
                    claims_json TEXT,
                    checked_at INTEGER NOT NULL
                )
                """
            )
            conn.commit()

    def set_license_key(self, license_key: str | None) -> None:
        self.license_key = license_key

    def _resolve_license(self, key: str | None) -> tuple[bool, dict[str, Any] | None]:
        if not key or not isinstance(key, str):
            return False, None
        clean_key = key.strip()
        if not clean_key:
            return False, None
        if clean_key.startswith("MCR1."):
            return verify_license_key(clean_key, secret=self.signing_secret)
        if not self.payhip_product_secret:
            return False, None

        key_hash = hashlib.sha256(clean_key.encode("utf-8")).hexdigest()
        now_ts = int(time.time())
        with self._connect() as conn:
            row = conn.execute(
                "SELECT valid, claims_json, checked_at FROM license_cache WHERE key_hash = ?",
                (key_hash,),
            ).fetchone()
            if (
                row is not None
                and self.online_cache_ttl_seconds > 0
                and (now_ts - int(row[2])) < self.online_cache_ttl_seconds
            ):
                cached_claims = json.loads(row[1]) if row[1] else None
                return bool(row[0]), cached_claims

        valid, claims = verify_payhip_license_online(
            clean_key,
            product_secret=self.payhip_product_secret,
            verify_url=self.payhip_verify_url,
        )
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO license_cache (key_hash, valid, claims_json, checked_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    key_hash,
                    1 if valid else 0,
                    json.dumps(claims) if claims is not None else None,
                    now_ts,
                ),
            )
            conn.commit()
        return valid, claims

    def check_and_consume(
        self,
        license_key_override: str | None = None,
        estimated_saved_usd: float = 0.0,
        day_utc: str | None = None,
    ) -> dict[str, Any]:
        """Verify license or enforce free daily quota; returns HTTP 402 payload when exceeded."""
        day = day_utc or _utc_day()
        key = license_key_override if license_key_override is not None else self.license_key
        valid, claims = self._resolve_license(key)

        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO usage_daily (day_utc, calls_used, estimated_saved_usd) VALUES (?, 0, 0.0)",
                (day,),
            )
            row = conn.execute(
                "SELECT calls_used, estimated_saved_usd FROM usage_daily WHERE day_utc = ?",
                (day,),
            ).fetchone()
            calls_used, total_saved = int(row[0]), float(row[1])

            if not valid and calls_used >= self.free_daily_limit:
                conn.commit()
                pay_to = self.x402_recipient or "<SET_MCR_X402_RECIPIENT_EVM_ADDRESS>"
                accepts = build_x402_accepts(pay_to=pay_to, amount_usdc="0.01")
                return {
                    "allowed": False,
                    "http_status": 402,
                    "error": "Payment Required",
                    "message": (
                        f"Daily free routing quota reached ({calls_used}/{self.free_daily_limit}). "
                        "Provide a valid Pro license key (Payhip/MCR1) or complete x402 X Layer / Base USDC micropayment."
                    ),
                    "tier": "free",
                    "day_utc": day,
                    "quota_used": calls_used,
                    "quota_limit": self.free_daily_limit,
                    "estimated_saved_today_usd": round(total_saved, 6),
                    "upgrade_options": {
                        "provider": "payhip_paypal",
                        "payhip_checkout_url": self.payhip_checkout_url,
                        "payout_rail": "PayPal instant settlement + Payhip License Key delivery",
                        "pricing_plans": [
                            {"plan": "pro_monthly", "price_usd": 9, "interval": "month"},
                            {"plan": "indie_lifetime", "price_usd": 29, "interval": "one_time"},
                        ],
                    },
                    "accepts": accepts,
                    "x402": {
                        "version": "2",
                        "scheme": "exact",
                        "network": "xlayer-mainnet",
                        "chain_id": "eip155:196",
                        "currency": "USDC",
                        "asset_contract": XLAYER_MAINNET_USDC_CONTRACT,
                        "amount_usdc": "0.01",
                        "payTo": pay_to,
                        "recipient": pay_to,
                        "recipient_configured": bool(self.x402_recipient),
                        "wallet_requirement": "OKX Web3 self-custody wallet (X Layer / Base Native USDC); never use exchange deposit address",
                        "description": "Unlock 100 extra routing evaluations via x402 (X Layer primary, Base fallback)",
                        "accepts": accepts,
                    },
                }

            new_used = calls_used + 1
            new_saved = total_saved + max(0.0, float(estimated_saved_usd))
            conn.execute(
                "UPDATE usage_daily SET calls_used = ?, estimated_saved_usd = ? WHERE day_utc = ?",
                (new_used, new_saved, day),
            )
            conn.commit()

        return {
            "allowed": True,
            "http_status": 200,
            "tier": claims.get("tier", "pro") if valid and claims else "free",
            "license_subject": claims.get("sub") if valid and claims else None,
            "day_utc": day,
            "quota_used": new_used,
            "quota_limit": None if valid else self.free_daily_limit,
            "quota_remaining": None if valid else max(0, self.free_daily_limit - new_used),
            "estimated_saved_today_usd": round(new_saved, 6),
        }

    def record_savings(self, saved_usd: float, day_utc: str | None = None) -> None:
        if saved_usd <= 0:
            return
        day = day_utc or _utc_day()
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO usage_daily (day_utc, calls_used, estimated_saved_usd) VALUES (?, 0, 0.0)",
                (day,),
            )
            conn.execute(
                "UPDATE usage_daily SET estimated_saved_usd = estimated_saved_usd + ? WHERE day_utc = ?",
                (float(saved_usd), day),
            )
            conn.commit()

    def status(
        self, license_key_override: str | None = None, day_utc: str | None = None
    ) -> dict[str, Any]:
        day = day_utc or _utc_day()
        key = license_key_override if license_key_override is not None else self.license_key
        valid, claims = self._resolve_license(key)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT calls_used, estimated_saved_usd FROM usage_daily WHERE day_utc = ?",
                (day,),
            ).fetchone()
            tot = conn.execute(
                "SELECT COALESCE(SUM(calls_used), 0), COALESCE(SUM(estimated_saved_usd), 0.0) FROM usage_daily"
            ).fetchone()
        used_today = int(row[0]) if row else 0
        saved_today = float(row[1]) if row else 0.0
        return {
            "tier": claims.get("tier", "pro") if valid and claims else "free",
            "license_valid": valid,
            "license_subject": claims.get("sub") if valid and claims else None,
            "day_utc": day,
            "quota_used_today": used_today,
            "quota_limit_today": None if valid else self.free_daily_limit,
            "quota_remaining_today": None if valid else max(0, self.free_daily_limit - used_today),
            "estimated_saved_today_usd": round(saved_today, 6),
            "total_calls_all_time": int(tot[0]),
            "total_estimated_saved_usd": round(float(tot[1]), 6),
        }
