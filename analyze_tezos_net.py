#!/usr/bin/env python3
"""Net NFT spend on Tezos = (outgoing to marketplaces) - (refunds from marketplaces).

Offers / bids on fxhash, objkt, akaSwap lock XTZ in the marketplace contract.
If the offer isn't accepted, the XTZ refunds back to the wallet — this is NOT
real NFT spend. The previous gross analysis double-counts these.

Algorithm:
  1. Reuse rows from nft_spend_tezos.csv as "outflows"
  2. For each marketplace contract seen there, fetch incoming XTZ to the wallet
     from that same contract (refunds + sale proceeds if user also sold).
  3. Show both gross and net per marketplace and overall.

Note: incoming from marketplaces also includes sale proceeds if the user listed
items and sold them. To separate, would need to inspect each incoming op's
entrypoint. For now, report both flows so the user can see the picture.
"""
from __future__ import annotations
import csv
import sys
import time
from collections import defaultdict
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

try:
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass

import requests

from _config import get_tezos_wallets, get_start_date_iso

TZKT_API = "https://api.tzkt.io/v1"
WALLETS = get_tezos_wallets()
START_DATE = get_start_date_iso()

CSV = Path(__file__).parent / "nft_spend_tezos.csv"


def fetch_incoming_from(wallet: str, contracts: list[str]) -> list[dict]:
    """All incoming XTZ to wallet from any of `contracts` since START_DATE."""
    out = []
    # TzKT supports comma-list for .in filter
    for chunk_start in range(0, len(contracts), 50):
        chunk = contracts[chunk_start:chunk_start + 50]
        last_id = 0
        while True:
            url = (
                f"{TZKT_API}/operations/transactions"
                f"?target={wallet}&status=applied"
                f"&sender.in={','.join(chunk)}"
                f"&timestamp.ge={START_DATE}"
                f"&amount.gt=0"
                f"&quote=usd"
                f"&id.gt={last_id}"
                f"&sort.asc=id"
                f"&limit=10000"
            )
            r = requests.get(url, timeout=60)
            r.raise_for_status()
            batch = r.json()
            if not batch:
                break
            out.extend(batch)
            last_id = batch[-1]["id"]
            if len(batch) < 10000:
                break
    return out


def main() -> None:
    rows = list(csv.DictReader(CSV.open(encoding="utf-8")))
    for r in rows:
        r["xtz"] = float(r["xtz"])
        r["usd"] = float(r["usd"]) if r["usd"] else 0.0

    # Build outflow buckets keyed by (wallet, contract_address)
    out_by_wc: dict[tuple[str, str], dict] = defaultdict(lambda: {"xtz": 0.0, "usd": 0.0, "count": 0, "marketplace": None})
    contracts_per_wallet: dict[str, set[str]] = defaultdict(set)
    for r in rows:
        key = (r["wallet"], r["target"])
        out_by_wc[key]["xtz"] += r["xtz"]
        out_by_wc[key]["usd"] += r["usd"]
        out_by_wc[key]["count"] += 1
        out_by_wc[key]["marketplace"] = r["marketplace"]
        contracts_per_wallet[r["wallet"]].add(r["target"])

    # Fetch incoming from each marketplace contract per wallet
    in_by_wc: dict[tuple[str, str], dict] = defaultdict(lambda: {"xtz": 0.0, "usd": 0.0, "count": 0})
    for wallet, contracts in contracts_per_wallet.items():
        contracts_list = sorted(contracts)
        print(f"Fetching refunds/proceeds to {wallet[:10]}... from {len(contracts_list)} contracts", file=sys.stderr)
        ops = fetch_incoming_from(wallet, contracts_list)
        print(f"  {len(ops)} incoming ops", file=sys.stderr)
        for op in ops:
            sender = (op.get("sender") or {}).get("address", "")
            key = (wallet, sender)
            xtz = op["amount"] / 1_000_000
            usd_rate = (op.get("quote") or {}).get("usd")
            in_by_wc[key]["xtz"] += xtz
            in_by_wc[key]["usd"] += xtz * usd_rate if usd_rate else 0
            in_by_wc[key]["count"] += 1

    # Aggregate per marketplace
    mkt_agg: dict[str, dict] = defaultdict(lambda: {"out_xtz": 0.0, "out_usd": 0.0, "in_xtz": 0.0, "in_usd": 0.0, "out_count": 0, "in_count": 0})
    for (wallet, contract), v in out_by_wc.items():
        m = v["marketplace"]
        mkt_agg[m]["out_xtz"] += v["xtz"]
        mkt_agg[m]["out_usd"] += v["usd"]
        mkt_agg[m]["out_count"] += v["count"]
    for (wallet, contract), v in in_by_wc.items():
        # Find marketplace label by looking up any row with this contract
        # (in case the contract was only target of refund, not outflow — rare)
        mkt_match = None
        for r in rows:
            if r["target"] == contract:
                mkt_match = r["marketplace"]
                break
        if mkt_match is None:
            mkt_match = f"refund from {contract[:14]}…"
        mkt_agg[mkt_match]["in_xtz"] += v["xtz"]
        mkt_agg[mkt_match]["in_usd"] += v["usd"]
        mkt_agg[mkt_match]["in_count"] += v["count"]

    # Totals
    total_out_xtz = sum(v["out_xtz"] for v in mkt_agg.values())
    total_out_usd = sum(v["out_usd"] for v in mkt_agg.values())
    total_in_xtz = sum(v["in_xtz"] for v in mkt_agg.values())
    total_in_usd = sum(v["in_usd"] for v in mkt_agg.values())
    net_xtz = total_out_xtz - total_in_xtz
    net_usd = total_out_usd - total_in_usd

    print(f"\n=== GROSS vs NET TOTAL ===")
    print(f"  Outflow (NFT marketplaces):  {total_out_xtz:>12,.2f} XTZ   ${total_out_usd:>11,.2f}")
    print(f"  Inflow  (refunds + proceeds): {total_in_xtz:>12,.2f} XTZ   ${total_in_usd:>11,.2f}")
    print(f"  NET                         : {net_xtz:>12,.2f} XTZ   ${net_usd:>11,.2f}\n")

    print(f"=== BY MARKETPLACE (net = out - in) ===")
    print(f"  {'marketplace':38s}  {'out_tx':>6s} {'out_XTZ':>10s} {'out_USD':>10s}  {'in_tx':>5s} {'in_XTZ':>10s} {'in_USD':>10s}  {'net_USD':>10s}")
    for m, v in sorted(mkt_agg.items(), key=lambda x: -(x[1]["out_usd"] - x[1]["in_usd"])):
        net_u = v["out_usd"] - v["in_usd"]
        print(f"  {m[:38]:38s}  {v['out_count']:>6d} {v['out_xtz']:>10,.2f} ${v['out_usd']:>9,.0f}  {v['in_count']:>5d} {v['in_xtz']:>10,.2f} ${v['in_usd']:>9,.0f}  ${net_u:>9,.0f}")

    print(f"\nNote: 'in' includes BOTH offer/bid refunds AND legitimate sale proceeds.")
    print(f"      If you also sold NFTs on a marketplace, those proceeds are in there.")
    print(f"      Net = true net XTZ outflow to that marketplace ecosystem.")


if __name__ == "__main__":
    main()
