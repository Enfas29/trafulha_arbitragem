"""Trafulha Markets v0.1: scanner publico, sem execucao de apostas.

Obtem mercados de criptomoedas e economia da Polymarket e Kalshi.
Nao considera texto semelhante como prova de arbitragem; nao usa chaves,
nao cria ordens e nao registra apostas ficticias sem contratos verificados.
"""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode
import requests
import argparse
import json
import logging
import os
import re
import sqlite3
import time

VERSION = "0.1.0"
POLY_API = "https://gamma-api.polymarket.com/events"
KALSHI_API = "https://api.elections.kalshi.com/trade-api/v2/markets"
DB_PATH = os.environ.get("MARKETS_DB_PATH", "/data/markets.sqlite3")
SCAN_SECONDS = max(60, min(int(os.environ.get("SCAN_SECONDS", "180")), 1800))
LOG = logging.getLogger("markets")
PATTERNS = {
    "cripto": re.compile(r"\b(bitcoin|btc|ethereum|eth|solana|sol|crypto|cryptocurrency|dogecoin|xrp)\b", re.I),
    "economia": re.compile(r"\b(federal reserve|fomc|fed rate|interest rate|inflation|cpi|pce|gdp|unemployment|nonfarm|payrolls|recession|fed funds|consumer price index)\b", re.I),
}


def classify(title):
    if not isinstance(title, str):
        return None
    return next((name for name, rx in PATTERNS.items() if rx.search(title)), None)


def public_get(url, params):
    if url not in (POLY_API, KALSHI_API):
        raise ValueError("Endereco nao permitido")
    response = requests.get(url, params=params, timeout=10,
                            headers={"Accept": "application/json",
                                     "User-Agent": "PaperTradingV13/1.0"},
                            allow_redirects=False)
    if response.status_code >= 300 and response.status_code < 400:
        raise ValueError("Redirecionamento inesperado")
    response.raise_for_status()
    if len(response.content) > 4_000_000:
        raise ValueError("Resposta demasiado grande")
    return response.json()


def short(value):
    return " ".join(value.split())[:350] if isinstance(value, str) else ""


def prob(value):
    try:
        if isinstance(value, bool):
            return None
        val = float(value)
        return round(val, 6) if 0 <= val <= 1 else None
    except (ValueError, TypeError, OverflowError):
        return None


def kalshi_ask(m, side):
    raw = m.get(side + "_ask_dollars")
    if raw not in (None, ""):
        return prob(raw)
    try:
        return prob(float(m[side + "_ask"]) / 100)
    except (ValueError, TypeError, KeyError, OverflowError):
        return None


def polylists(getter=public_get, pages=3):
    markets, seen = [], set()
    for page in range(pages):
        events = getter(POLY_API, {"active": "true", "closed": "false",
                                   "limit": 100, "offset": page * 100})
        if not isinstance(events, list):
            raise ValueError("Resposta Gamma inesperada")
        for event in events:
            if not isinstance(event, dict):
                continue
            for m in event.get("markets") or []:
                if not isinstance(m, dict) or m.get("closed") is True or m.get("active") is False:
                    continue
                title = short(m.get("question") or event.get("title"))
                cat = classify(title)
                ident = str(m.get("id") or "")
                if cat and ident and ident not in seen:
                    seen.add(ident)
                    markets.append(dict(provider="polymarket", market_id=ident, category=cat,
                                        title=title, close_time=short(m.get("endDate")),
                                        yes_ask=prob(m.get("bestAsk")), no_ask=None))
        if len(events) < 100:
            break
    return markets


def kalshilists(getter=public_get, pages=3):
    markets, seen, cursor = [], set(), ""
    for page in range(pages):
        params = {"status": "open", "limit": 200}
        if cursor:
            params["cursor"] = cursor
        response = getter(KALSHI_API, params)
        if not isinstance(response, dict) or not isinstance(response.get("markets"), list):
            raise ValueError("Resposta Kalshi inesperada")
        for m in response["markets"]:
            if not isinstance(m, dict) or m.get("status") != "open":
                continue
            ident = short(m.get("ticker"))
            title = short(m.get("title") or m.get("yes_sub_title"))
            cat = classify(title)
            if cat and ident and ident not in seen:
                seen.add(ident)
                markets.append(dict(provider="kalshi", market_id=ident, category=cat,
                                    title=title, close_time=short(m.get("close_time")),
                                    yes_ask=kalshi_ask(m, "yes"),
                                    no_ask=kalshi_ask(m, "no")))
        next_cursor = response.get("cursor")
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor
    return markets


def matches_for_review(items):
    by_name = {}
    for item in items:
        key = (item["category"], re.sub(r"\s+", " ", item["title"].casefold()).strip(" ?!."))
        if key[1]:
            by_name.setdefault(key, set()).add(item["provider"])
    # These are merely text matches, never executable opportunities.
    return sum({"polymarket", "kalshi"} <= providers for providers in by_name.values())


def db_open(path=DB_PATH):
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.execute("PRAGMA busy_timeout=15000")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS markets (
            provider TEXT NOT NULL, market_id TEXT NOT NULL,
            category TEXT NOT NULL, title TEXT NOT NULL,
            close_time TEXT, yes_ask REAL, no_ask REAL, seen_epoch INTEGER,
            PRIMARY KEY(provider, market_id));
        CREATE TABLE IF NOT EXISTS scans (
            id INTEGER PRIMARY KEY AUTOINCREMENT, checked_epoch INTEGER,
            poly_count INTEGER, kalshi_count INTEGER, matches_for_review INTEGER,
            errors_json TEXT);
    """)
    return conn


def scan(conn, source_poly=polylists, source_kalshi=kalshilists, now=None):
    epoch = int(time.time()) if now is None else now
    datasets, errors = {}, {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {"polymarket": pool.submit(source_poly), "kalshi": pool.submit(source_kalshi)}
        for name, future in futures.items():
            try:
                datasets[name] = future.result()
            except Exception as exc:
                errors[name] = type(exc).__name__ + (":" + str(exc.response.status_code) if isinstance(exc, requests.HTTPError) and exc.response is not None else "")
                datasets[name] = []
    items = datasets["polymarket"] + datasets["kalshi"]
    count = matches_for_review(items)
    with conn:
        for m in items:
            conn.execute("""
                INSERT INTO markets VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(provider,market_id) DO UPDATE SET
                    category=excluded.category,title=excluded.title,
                    close_time=excluded.close_time,yes_ask=excluded.yes_ask,
                    no_ask=excluded.no_ask,seen_epoch=excluded.seen_epoch
            """, (m["provider"], m["market_id"], m["category"], m["title"],
                  m["close_time"], m["yes_ask"], m["no_ask"], epoch))
        conn.execute("INSERT INTO scans (checked_epoch,poly_count,kalshi_count,"
                     "matches_for_review,errors_json) VALUES (?,?,?,?,?)",
                     (epoch, len(datasets["polymarket"]), len(datasets["kalshi"]),
                      count, json.dumps(errors)))
        conn.execute("DELETE FROM markets WHERE seen_epoch < ?", (epoch - 3 * 86400,))
        conn.execute("DELETE FROM scans WHERE id NOT IN "
                     "(SELECT id FROM scans ORDER BY id DESC LIMIT 3000)")
    info = {"version": VERSION, "mode": "READ_ONLY_PAPER",
            "checked_utc": datetime.fromtimestamp(epoch, timezone.utc).isoformat(),
            "markets": {k: len(v) for k, v in datasets.items()},
            "categories": {k: sum(m["category"] == k for m in items) for k in PATTERNS},
            "text_matches_require_review": count,
            "verified_arbitrages": 0, "virtual_trades": 0, "errors": errors}
    LOG.info("SCAN %s", json.dumps(info, ensure_ascii=False))
    return info


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    LOG.info("TRAFULHA_MARKETS v%s | execucao_real=DESATIVADA | apenas leitura", VERSION)
    conn = db_open()
    try:
        while True:
            try:
                scan(conn)
            except (OSError, sqlite3.Error) as exc:
                LOG.error("ARMAZENAMENTO | erro=%s", type(exc).__name__)
            if args.once:
                break
            time.sleep(SCAN_SECONDS)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
