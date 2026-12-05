#!/usr/bin/env python3
"""Batch license key generator for Payhip (PayPal) License Keys upload."""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
from pathlib import Path
import secrets
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))

from router_core import (  # noqa: E402
    DEFAULT_SIGNING_SECRET,
    _b64u_decode,
    issue_license_key,
    verify_license_key,
)


def generate_batch_records(
    count: int,
    tier: str = "pro",
    prefix: str = "payhip",
    days: int = 0,
    secret: str = DEFAULT_SIGNING_SECRET,
) -> list[dict[str, str]]:
    """Generate and self-verify a batch of unique MCR1 signed license keys."""
    if count < 1:
        raise ValueError("--count must be >= 1")
    if days < 0:
        raise ValueError("--days must be >= 0")

    now_ts = int(time.time())
    expires_at = now_ts + (days * 86400) if days > 0 else None
    records: list[dict[str, str]] = []

    for idx in range(1, count + 1):
        jti = f"{prefix}-{idx:04d}-{secrets.token_hex(4)}"
        subject = f"{prefix}-{tier}-{idx:04d}"
        key = issue_license_key(
            tier=tier,
            subject=subject,
            secret=secret,
            expires_at=expires_at,
            jti=jti,
        )
        ok, claims = verify_license_key(key, secret=secret, now_ts=now_ts)
        if not ok or claims is None:
            raise RuntimeError(f"Self-verification failed for generated key index {idx}")

        payload_raw = json.loads(_b64u_decode(key.split(".")[1]).decode("utf-8"))
        records.append(
            {
                "license_key": key,
                "tier": str(claims["tier"]),
                "subject": str(claims["sub"]),
                "jti": str(payload_raw.get("jti", jti)),
                "issued_at": str(payload_raw.get("iat", now_ts)),
                "expires_at": str(payload_raw.get("exp", "")),
            }
        )
    return records


def format_records(records: list[dict[str, str]], fmt: str) -> str:
    """Format generated records as Payhip newline-separated txt or audit csv."""
    if fmt == "txt":
        return "\n".join(rec["license_key"] for rec in records) + "\n"
    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.DictWriter(
            buf,
            fieldnames=["license_key", "tier", "subject", "jti", "issued_at", "expires_at"],
            lineterminator="\n",
        )
        writer.writeheader()
        writer.writerows(records)
        return buf.getvalue()
    raise ValueError(f"Unsupported output format: {fmt}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate batch MCR1 signed license keys for Payhip upload."
    )
    parser.add_argument("--count", type=int, default=100, help="Number of keys to generate (default: 100)")
    parser.add_argument(
        "--tier",
        choices=("pro", "team", "enterprise"),
        default="pro",
        help="License tier claim (default: pro)",
    )
    parser.add_argument("--prefix", default="payhip", help="Key subject/jti prefix (default: payhip)")
    parser.add_argument(
        "--days",
        type=int,
        default=0,
        help="Optional validity duration in days; 0 means non-expiring lifetime (default: 0)",
    )
    parser.add_argument(
        "--format",
        choices=("txt", "csv"),
        default="txt",
        help="Output format: txt (1 key/line for Payhip) or csv (with metadata)",
    )
    parser.add_argument("--output", type=Path, default=None, help="Output file path (default: stdout)")
    parser.add_argument(
        "--secret",
        default=None,
        help="HMAC signing secret (defaults to MCR_LICENSE_SECRET env var)",
    )
    args = parser.parse_args()

    secret = args.secret if args.secret is not None else os.environ.get("MCR_LICENSE_SECRET", DEFAULT_SIGNING_SECRET)
    if secret == "miner-dev-demo-secret-v1":
        print(
            "[WARNING] Using demo DEFAULT_SIGNING_SECRET. Set MCR_LICENSE_SECRET or pass --secret before issuing production keys.",
            file=sys.stderr,
        )

    records = generate_batch_records(
        count=args.count,
        tier=args.tier,
        prefix=args.prefix,
        days=args.days,
        secret=secret,
    )
    rendered = format_records(records, fmt=args.format)

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
        print(
            f"Generated {len(records)} verified {args.tier} keys -> {args.output} ({args.format})",
            file=sys.stderr,
        )
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
