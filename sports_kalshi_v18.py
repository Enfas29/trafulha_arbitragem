"""Trafulha Sports V18: Kalshi public, READ-ONLY discovery and diagnostics.

This module deliberately does not change Sports V17 paper ledger or claim
cross-venue arbitrage. It adds a safe third source in the existing worker.
All HTTP calls are GET; credentials are not required for discovery.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

import requests

LOG = logging.getLogger("monitor_v11")
ROOT = "https://external-api.kalshi.com/trade-api/v2"
SERIES = ROOT + "/series"
MARKETS = ROOT + "/markets"
TICKER = re.compile(r"[A-Za-z0-9_-]{2,100}\Z")
ACTIVE = {"active", "open"}
INTERVAL = max(300, min(3600, int(os.getenv("SPORTS_KALSHI_INTERVAL_SECONDS", "600"))))
MAX_SERIES = max(2, min(24, int(os.getenv("SPORTS_KALSHI_SERIES_PER_PASS", "8"))))
MAX_PAGES = max(1, min(3, int(os.getenv("SPORTS_KALSHI_PAGES_PER_SERIES", "1"))))
CATALOG_TTL = 3600
SPORT_TERMS = {
    "soccer": ("soccer", "football", "uefa", "champions league", "premier league", "la liga", "mls", "epl"),
    "basketball": ("basketball", "nba", "wnba", "ncaa basketball"),
    "hockey": ("hockey", "nhl"),
    "baseball": ("baseball", "mlb"),
    "tennis": ("tennis", "atp", "wta"),
    "american_football": ("nfl", "american football", "college football"),
}
SPORT_PREFIXES = ("KXNBA", "KXNHL", "KXNFL", "KXMLB", "KXMLS", "KXNCA", "KXEPL", "KXUCL")
MAX_PAGE_BYTES = 32_000_000


def sport_of(series):
    """Only explicit series categorisation; a team name is not proof."""
    category = str(series.get("category") or "").casefold().strip()
    if category not in ("sports", "sport"):
        return None
    text = " ".join(str(series.get(k) or "") for k in ("title", "tags", "ticker")).casefold()
    labels = [sport for sport, needles in SPORT_TERMS.items()
              if any(re.search(r"(?<![a-z])" + re.escape(term) + r"(?![a-z])", text)
                     for term in needles)]
    return labels[0] if len(labels) == 1 else "unknown"


def parse_decimal(value):
    try:
        if isinstance(value, bool):
            return None
        x = float(value)
        return x if 0 < x < 1 and x == x else None
    except (TypeError, ValueError, OverflowError):
        return None


def get_json(url, params, *, session=None):
    if url not in (SERIES, MARKETS):
        raise ValueError("kalshi_forbidden_url")
    get = (session or requests).get
    for attempt in range(2):
        response = get(url, params=params, timeout=12, allow_redirects=False,
                       headers={"Accept":"application/json","User-Agent":"TrafulhaSports18/0"})
        if response.status_code in (429, 502, 503) and attempt == 0:
            time.sleep(1.0)
            continue
        response.raise_for_status()
        if len(response.content) > MAX_PAGE_BYTES:
            raise ValueError("kalshi_response_too_large")
        return response.json()
    raise ValueError("kalshi_unavailable")


class SportsKalshiScanner:
    """Bounded background query with categorical/freshness provenance.

    Uses an executor so a slow Kalshi API cannot block the Sports V17 loop.
    Never requests odds from the other providers or writes paper balances.
    """
    def __init__(self, getter=get_json, clock=time.monotonic):
        self.getter = getter
        self.clock = clock
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="kalshi-sports-v18")
        self.future = None
        self.next_run = 0.0
        self.catalog = []
        self.catalog_time = 0.0
        self.cursor = 0
        self.last = None

    def _catalog(self):
        now = self.clock()
        if self.catalog and now - self.catalog_time < CATALOG_TTL:
            return self.catalog, {}
        response = self.getter(SERIES, {"category": "Sports"})
        if not isinstance(response,dict) or not isinstance(response.get("series"),list):
            raise ValueError("kalshi_invalid_series")
        series, ignored = [], Counter()
        for raw in response["series"]:
            if not isinstance(raw,dict):
                ignored["invalid"] += 1
                continue
            ticker = raw.get("ticker")
            if not isinstance(ticker,str) or not TICKER.fullmatch(ticker):
                ignored["invalid_ticker"] += 1
                continue
            sport = sport_of(raw)
            if sport is None:
                ignored["not_sports"] += 1
                continue
            series.append({"ticker":ticker,"sport":sport,
                           "title":str(raw.get("title") or "")[:160]})
        # Prevent huge alphabetical blocks (e.g. EPL first-half derivatives)
        # from crowding out basketball, hockey, tennis and other sports.
        def rank(item):
            title = item["title"].casefold()
            ticker = item["ticker"].upper()
            derivative = bool(re.search(
                r"(first half|1st half|2nd half|quarter|spread|handicap|"
                r"exact score|correct score|total goals|both teams|btts|"
                r"1H|2H|SPREAD|SCORE|TOTAL|BTTS)", title + " " + ticker,
                re.I))
            winner = bool(re.search(
                r"\b(win|winner|moneyline|match result|game result|to win)\b",
                title))
            return (int(derivative), 0 if winner else 1,
                    0 if ticker.startswith(SPORT_PREFIXES) else 1, ticker)
        groups = {}
        for item in series:
            groups.setdefault(item["sport"],[]).append(item)
        for group in groups.values():
            group.sort(key=rank)
        order = ("soccer","basketball","hockey","baseball",
                 "tennis","american_football","unknown")
        interleaved=[]
        for i in range(max(map(len,groups.values()),default=0)):
            for sport in order:
                if i < len(groups.get(sport,())):
                    interleaved.append(groups[sport][i])
        self.catalog, self.catalog_time = interleaved,now
        return self.catalog,dict(ignored)

    def _query_series(self, item):
        count=0
        sample=[]
        cursor=""
        visits=set()
        page_count=0
        errors=[]
        for _ in range(MAX_PAGES):
            params={"status":"open", "series_ticker":item["ticker"],"limit":200,
                    "mve_filter":"exclude"}
            if cursor:
                params["cursor"]=cursor
            data=self.getter(MARKETS,params)
            if not isinstance(data,dict) or not isinstance(data.get("markets"),list):
                raise ValueError("kalshi_invalid_markets")
            page_count+=1
            for raw in data["markets"]:
                if not isinstance(raw,dict) or str(raw.get("status","")).lower() not in ACTIVE:
                    continue
                if raw.get("mve_collection_ticker"):
                    continue
                ticker=raw.get("ticker")
                if not isinstance(ticker,str) or not TICKER.fullmatch(ticker):
                    continue
                count+=1
                if len(sample)<3:
                    sample.append({
                        "ticker":ticker,"sport":item["sport"],
                        "event_ticker":str(raw.get("event_ticker") or "")[:120],
                        "title":str(raw.get("title") or "")[:160],
                        "yes_sub_title":str(raw.get("yes_sub_title") or "")[:120],
                        "occurrence_datetime":raw.get("occurrence_datetime"),
                        "status":"RESEARCH_ONLY_NO_SETTLEMENT_PROOF",
                        "yes_ask_indicator":parse_decimal(raw.get("yes_ask_dollars")),
                        "no_ask_indicator":parse_decimal(raw.get("no_ask_dollars")),
                    })
            nxt=data.get("cursor")
            if not isinstance(nxt,str) or not nxt or nxt == cursor:
                break
            if nxt in visits:
                errors.append("cursor_repeat")
                break
            visits.add(nxt)
            cursor=nxt
        return {"markets":count,"samples":sample,"pages":page_count,
                "partial":bool(cursor and page_count>=MAX_PAGES),"errors":errors}

    def scan(self):
        begin=self.clock()
        try:
            catalog,ignored=self._catalog()
        except Exception as exc:
            return {"status":"kalshi_catalog_unavailable",
                    "error":type(exc).__name__,
                    "reason":str(exc)[:100] if isinstance(exc, ValueError) else "network_error",
                    "markets":0,
                    "verified_cross_pairs":0,"paper_trades":0}
        if not catalog:
            return {"status":"kalshi_no_sports_series","markets":0,
                    "verified_cross_pairs":0,"paper_trades":0}
        start=self.cursor%len(catalog)
        chosen=[catalog[(start+i)%len(catalog)] for i in
                range(min(MAX_SERIES,len(catalog)))]
        self.cursor=(start+len(chosen))%len(catalog)
        count=0
        sample=[]
        faults={}
        pages=0
        per_sport=Counter()
        partial=bool(len(chosen)<len(catalog))
        for item in chosen:
            try:
                entry=self._query_series(item)
                count+=entry["markets"]
                per_sport[item["sport"]]+=entry["markets"]
                pages+=entry["pages"]
                partial=partial or entry["partial"]
                sample.extend(entry["samples"][:max(0,8-len(sample))])
            except Exception as exc:
                faults[item["ticker"]]=type(exc).__name__
                partial=True
        return {
            "status":"ok" if not faults else "partial_api_errors",
            "source":"kalshi_public_get_only","catalog_sports_series":len(catalog),
            "series_checked":len(chosen),"pages_checked":pages,
            "markets":count,"markets_by_sport":dict(per_sport),
            "partial_coverage":partial,"errors":dict(list(faults.items())[:5]),
            "sample":sample[:8],"verified_cross_pairs":0,"paper_trades":0,
            "duration_ms":round((self.clock()-begin)*1000),
            "warning":"prices indicative; contract equivalence not proven",
        }

    def tick(self):
        """Schedule one scan; consume completed results without blocking."""
        now=self.clock()
        if self.future is not None and self.future.done():
            try:
                self.last=self.future.result()
            except Exception as exc:
                self.last={"status":"unexpected_error","error":type(exc).__name__,
                           "verified_cross_pairs":0,"paper_trades":0}
            LOG.info("KALSHI_SPORTS_V18 | %s",json.dumps(self.last,ensure_ascii=False))
            self.future=None
        if self.future is None and now>=self.next_run:
            self.future=self.pool.submit(self.scan)
            self.next_run=now+INTERVAL

    def once(self):
        self.last=self.scan()
        LOG.info("KALSHI_SPORTS_V18 | %s",json.dumps(self.last,ensure_ascii=False))
        return self.last

    def stop(self):
        if self.future is not None:
            self.future.cancel()
        self.pool.shutdown(wait=False,cancel_futures=True)
