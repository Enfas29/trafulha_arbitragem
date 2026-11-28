"""PAPER V12 — ledger de arbitragem simulada Polymarket + SX Bet.

SOMENTE paper trading. Não contém chaves de carteira nem endpoints de apostas.
O lucro é CONDICIONAL a ambos os mercados serem liquidados normalmente e a
ambas as pernas hipoteticamente serem preenchidas. Não é lucro garantido.

Usar com monitor_v11.py; teste: python paper_v12.py --self-test
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import time
import uuid
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import bankroll_v14 as bankroll
from market_costs_v15 import FeeContext
import market_contracts_v16 as contracts

INITIAL_CENTS = 100_000                 # 1.000 EUR em cada plataforma
MIN_TRADE_CENTS = 500                  # mínimo de 5 EUR por operação
# Percentagem para papel: PAPER_V12_MIN_NET_ROI_PCT=0.5 significa 0,5%.
# A configuração não ativa ordens REAIS; só muda o limiar de registo virtual.
def read_min_roi():
    raw = os.getenv("PAPER_V12_MIN_NET_ROI_PCT", "1.5").strip().replace(",", ".")
    try:
        pct = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("PAPER_V12_MIN_NET_ROI_PCT deve ser uma percentagem, ex. 0.5") from exc
    if not (math.isfinite(pct) and 0.5 <= pct <= 15.0):
        raise ValueError("PAPER_V12_MIN_NET_ROI_PCT deve estar entre 0.5 e 15.0")
    return pct / 100.0


MIN_NET_ROI = read_min_roi()          # padrão 1,5%; piloto 0,5% no Railway
POLY_TAKER_FEE_RATE = 0.05             # parâmetro desportivo indicado no help center
ADVERSE_PRICE_BUFFER = 0.0125          # 1,25% por perna, reserva NÃO oficial
MAX_SNAPSHOT_GAP_SECONDS = 4.0
# Bloquear novas operações paper com margens invulgares, sujeitas a auditoria.
# Não altera nem liquida operações já registadas.
MAX_AUTO_PAPER_ROI = 0.10

PAPER_DB = os.getenv("PAPER_V12_DB", "/data/paper_v12.sqlite3")
ALLOWED_SPORTS = {"tennis", "basketball", "american_football",
                  "baseball", "cricket", "esports", "combat", "soccer", "hockey"}
CONTRACT_SPORTS = frozenset({"soccer", "hockey"})
MAX_CONTRACT_EVIDENCE_BYTES = 32_768
# Observação: elegibilidade em paper não prova equivalência de liquidação.
# Variável antiga mantida apenas para compatibilidade das configurações.
# Nunca autoriza novas operações LIVE_NAO_CONFIRMADO.
ALLOW_LIVE_UNVERIFIED = os.getenv("PAPER_V12_LIVE_UNVERIFIED", "0") == "1"
PAPER_LIVE_ENABLED = os.getenv("PAPER_LIVE_ENABLED", "1").strip().lower() in {"1", "true"}
MAX_LIVE_EVIDENCE_SECONDS = 3.0
MAX_ENTRY_EVIDENCE_BYTES = 8192

SCHEMA_VERSION = 18
MIGRATION_RESERVE_BYTES = 32 * 1024 * 1024
LOG = logging.getLogger("paper_v13")
TRADE_COLUMNS_V13 = {
    "game_start_epoch": "INTEGER",
    "poly_token_id": "TEXT",
    "sx_outcome_one": "INTEGER",
    "settled_epoch": "INTEGER",
    "poly_won": "INTEGER",
    "sx_won": "INTEGER",
    "poly_credit_cents": "INTEGER",
    "sx_credit_cents": "INTEGER",
    "resolution_evidence_json": "TEXT",
    "entry_evidence_json": "TEXT",
    "bankroll_evidence_json": "TEXT",
    "fee_evidence_json": "TEXT",
    "poly_net_payout_cents": "INTEGER",
    "sx_net_payout_cents": "INTEGER",
    "sx_payout_fee_cents": "INTEGER",
    "contract_evidence_json": "TEXT",
    "fixture_key": "TEXT",
    "entry_signal_key": "TEXT",
    "entry_poly_price": "REAL",
    "entry_sx_price": "REAL",
}


def cents_up(value: float) -> int:
    return int((Decimal(str(value)) * 100).to_integral_value(rounding=ROUND_CEILING))


def cents_down(value: float) -> int:
    return int((Decimal(str(value)) * 100).to_integral_value(rounding=ROUND_FLOOR))


def walk_book(levels, payout, *, fee_rate=POLY_TAKER_FEE_RATE):
    """Custo e distribuição por níveis para um mesmo payout em USD/USDC.

    Ambos os livros têm formato (preço/probabilidade, capacidade em payout).
    O livro SX já deve estar convertido do referencial maker para taker.
    """
    if payout <= 0 or not math.isfinite(payout):
        return None
    remaining, cost, poly_fee_units = payout, 0.0, 0.0
    for price, capacity in sorted(levels, key=lambda row: row[0]):
        price, capacity = float(price), float(capacity)
        if not (math.isfinite(price) and math.isfinite(capacity) and
                0 < price < 1 and capacity > 0):
            continue
        size = min(remaining, capacity)
        cost += size * price
        poly_fee_units += size * fee_rate * price * (1 - price)
        remaining -= size
        if remaining <= 1e-7:
            return cost, poly_fee_units
    return None


@dataclass(frozen=True)
class ShadowQuote:
    payout_usdc: float
    fx_eur_per_usd: float
    poly_debit_cents: int
    sx_debit_cents: int
    poly_fee_cents: int
    total_cents: int
    payout_eur_cents: int
    conditional_profit_cents: int
    roi: float
    # None identifies a legacy/offline quote. Production supplies verified
    # context and freezes both possible net credits separately.
    fee_context: FeeContext | None = None
    poly_net_payout_cents: int | None = None
    sx_net_payout_cents: int | None = None
    sx_payout_fee_cents: int = 0
    sx_stake_usdc: float = 0.0

    @property
    def total_eur(self):
        return self.total_cents / 100

    @property
    def profit_eur(self):
        return self.conditional_profit_cents / 100


def quote_for_payout(poly_levels, sx_levels, payout_usdc, fx, *, fee_context=None):
    """Inclui fee de taker Poly, buffers, arredondamento a cêntimos."""
    if not (math.isfinite(fx) and 0 < fx < 10):
        return None
    if fee_context is not None and (not isinstance(fee_context, FeeContext) or not fee_context.valid()):
        return None
    rate = fee_context.poly_rate if fee_context is not None else POLY_TAKER_FEE_RATE
    poly = walk_book(poly_levels, payout_usdc, fee_rate=rate)
    sx = walk_book(sx_levels, payout_usdc)
    if poly is None or sx is None:
        return None
    poly_stake, poly_fee = poly
    sx_stake, _ = sx
    # Reserva adversa independente em cada leg. Não simula a execução real.
    poly_debit = cents_up((poly_stake * (1 + ADVERSE_PRICE_BUFFER) + poly_fee) * fx)
    sx_debit = cents_up(sx_stake * (1 + ADVERSE_PRICE_BUFFER) * fx)
    fee_cents = cents_up(poly_fee * fx)
    total = poly_debit + sx_debit
    gross_payout_cents = cents_down(payout_usdc * fx)
    # SX charges the actual profit of its winning leg, not the fictitious
    # adverse-price reserve. A lost leg pays no payout fee.
    sx_payout_fee = (cents_up(max(0.0, payout_usdc - sx_stake)
                             * fee_context.sx_taker_payout_rate * fx)
                     if fee_context is not None else 0)
    sx_net_payout = max(0, gross_payout_cents - sx_payout_fee)
    payout_cents = min(gross_payout_cents, sx_net_payout)
    if total <= 0:
        return None
    profit = payout_cents - total
    return ShadowQuote(
        payout_usdc, fx, poly_debit, sx_debit, fee_cents, total,
        payout_cents, profit, profit / total, fee_context,
        gross_payout_cents if fee_context is not None else None,
        sx_net_payout if fee_context is not None else None,
        sx_payout_fee, sx_stake,
    )


def select_shadow_quote(poly_levels, sx_levels, fx,
                        free_poly_cents, free_sx_cents, *, allocation=None,
                        fee_context=None):
    """Size a virtual pair using current reserves, depth and the net margin.

    Production supplies ``allocation_budget(conn)`` so already committed
    stakes participate in accounting equity and exposure. Standalone callers
    get a conservative budget from their supplied free balances, with no
    presumed open stakes. No fixed EUR trade, payout or exposure cap applies.
    """
    if not (poly_levels and sx_levels and 0 < fx < 10):
        return None
    if fee_context is not None and (not isinstance(fee_context, FeeContext) or not fee_context.valid()):
        return None
    if allocation is None:
        allocation = bankroll.budget_for_entry(
            {"poly": free_poly_cents, "sx": free_sx_cents}, {"poly": 0, "sx": 0},
        )
    if not isinstance(allocation, bankroll.EntryBudget):
        raise ValueError("Orçamento de banca inválido")
    total_limit = allocation.total_cap_cents
    poly_limit = min(allocation.poly_available_cents, free_poly_cents)
    sx_limit = min(allocation.sx_available_cents, free_sx_cents)
    if total_limit < MIN_TRADE_CENTS or min(poly_limit, sx_limit) <= 0:
        return None
    for book in (poly_levels, sx_levels):
        for price, capacity in book:
            if not (math.isfinite(price) and math.isfinite(capacity)
                    and 0 < price < 1 and capacity > 0):
                return None

    capacity = min(
        sum(cap for _, cap in poly_levels),
        sum(cap for _, cap in sx_levels),
        # Even the cheapest levels cannot buy more payout than this bound.
        # Fees and buffers only reduce the eventual capacity further.
        total_limit / (100 * fx * (min(p for p, _ in poly_levels)
                                   + min(p for p, _ in sx_levels))),
    )
    if not math.isfinite(capacity) or capacity <= 0:
        return None

    low, high = 0.0, capacity
    for _ in range(45):
        middle = (low + high) / 2
        quote = quote_for_payout(poly_levels, sx_levels, middle, fx, fee_context=fee_context)
        allowed = (
            quote is not None
            and quote.total_cents <= total_limit
            and quote.poly_debit_cents <= poly_limit
            and quote.sx_debit_cents <= sx_limit
        )
        if allowed:
            low = middle
        else:
            high = middle

    def rounded_quote(payout):
        payout = math.floor(payout * 1_000_000) / 1_000_000
        return quote_for_payout(poly_levels, sx_levels, payout, fx, fee_context=fee_context)

    quote = rounded_quote(low)
    if quote is None:
        return None
    if quote.roi < MIN_NET_ROI and quote.total_cents >= MIN_TRADE_CENTS:
        # Taking deeper, worse prices can consume the margin before the money
        # budget. Keep a smaller valid opportunity instead of discarding it
        # merely because the largest affordable stake has an inadequate ROI.
        minimum, maximum = 0.0, low
        for _ in range(45):
            middle = (minimum + maximum) / 2
            trial = quote_for_payout(poly_levels, sx_levels, middle, fx, fee_context=fee_context)
            if trial is not None and trial.total_cents >= MIN_TRADE_CENTS:
                maximum = middle
            else:
                minimum = middle
        # Move one payout micro-unit past the minimum to survive flooring.
        smallest = rounded_quote(maximum + 0.000001)
        if (smallest is not None and smallest.total_cents >= MIN_TRADE_CENTS
                and smallest.roi >= MAX_AUTO_PAPER_ROI):
            return None
        # Exact cent rounding is stepwise near the 5 EUR minimum. Do not
        # assume an unprofitable minimum rules out a larger, good shallow
        # level. Book breakpoints provide finite anchors for that case.
        anchors = [smallest] if smallest is not None else []
        for book in (poly_levels, sx_levels):
            cumulative = 0.0
            for _, size in sorted(book):
                cumulative += size
                if cumulative > low:
                    break
                anchors.append(rounded_quote(cumulative))
        eligible = [item for item in anchors if item is not None
                    and MIN_TRADE_CENTS <= item.total_cents <= total_limit
                    and MIN_NET_ROI <= item.roi < MAX_AUTO_PAPER_ROI]
        if not eligible:
            return None
        best = max(eligible, key=lambda item: item.payout_usdc)
        minimum, maximum = best.payout_usdc, low
        for _ in range(45):
            middle = (minimum + maximum) / 2
            trial = rounded_quote(middle)
            if trial is not None and trial.roi >= MIN_NET_ROI:
                minimum, best = middle, trial
            else:
                maximum = middle
        quote = best
    if not (MIN_TRADE_CENTS <= quote.total_cents <= total_limit):
        return None
    if quote.poly_debit_cents > poly_limit or quote.sx_debit_cents > sx_limit:
        return None
    if (quote.roi < MIN_NET_ROI or quote.roi >= MAX_AUTO_PAPER_ROI
            or quote.conditional_profit_cents <= 0):
        return None
    return quote


def _table_names(conn):
    return {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )}


def _trade_column_names(conn):
    return {row[1] for row in conn.execute("PRAGMA table_info(paper_v12_trades)")}


def _migration_needed(conn):
    tables = _table_names(conn)
    return (not set(TRADE_COLUMNS_V13).issubset(_trade_column_names(conn))
            or "paper_v12_settlement_notifications" not in tables
            or "paper_v13_migrations" not in tables
            or conn.execute("SELECT 1 FROM paper_v13_migrations WHERE version=?",
                            (SCHEMA_VERSION,)).fetchone() is None)


def _migration_snapshot(conn):
    """Invariantes lidas dentro do bloqueio de escrita da migração."""
    wallets = tuple(tuple(row) for row in conn.execute(
        "SELECT platform,free_cents FROM paper_v12_wallets ORDER BY platform"
    ))
    trades = int(conn.execute("SELECT COUNT(*) FROM paper_v12_trades").fetchone()[0])
    return wallets, trades


def _backup_before_migration(conn, source_path):
    """Backup SQLite consistente, verificado, antes de qualquer DDL no ledger.

    Usa a API SQLite, incluindo alterações já confirmadas no WAL. Não copia
    cegamente o ficheiro principal nem apaga backups ou operações anteriores.
    """
    source_path = Path(source_path).resolve()
    configured = os.getenv("PAPER_V13_BACKUP_DIR", "").strip()
    backup_dir = Path(configured).expanduser().resolve() if configured else source_path.parent / "backups"
    existing_parent = backup_dir
    while not existing_parent.exists():
        existing_parent = existing_parent.parent
    pages = int(conn.execute("PRAGMA page_count").fetchone()[0])
    page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
    estimated_bytes = max(source_path.stat().st_size, pages * page_size)
    required = math.ceil(estimated_bytes * 1.2) + MIGRATION_RESERVE_BYTES
    if shutil.disk_usage(existing_parent).free < required:
        raise RuntimeError(
            "Migração PAPER bloqueada: espaço insuficiente para backup "
            "consistente e reserva de 32 MiB. Carteiras e histórico preservados."
        )
    if shutil.disk_usage(source_path.parent).free < MIGRATION_RESERVE_BYTES:
        raise RuntimeError("Migração PAPER bloqueada: menos de 32 MiB livres no volume original")
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = backup_dir / f"{source_path.stem}-pre-v{SCHEMA_VERSION}-{stamp}-{uuid.uuid4().hex[:8]}.sqlite3"
    partial = Path(str(target) + ".partial")
    deadline = time.monotonic() + 30

    def check_progress(_status, _remaining, _total):
        if time.monotonic() > deadline:
            raise TimeoutError("Backup PAPER demorou demasiado; migração não iniciada")
        if shutil.disk_usage(backup_dir).free < MIGRATION_RESERVE_BYTES:
            raise RuntimeError("Backup PAPER interrompido para preservar a reserva de espaço")

    try:
        destination = sqlite3.connect(str(partial), timeout=20)
        try:
            conn.backup(destination, pages=128, progress=check_progress, sleep=0.05)
            check = destination.execute("PRAGMA quick_check").fetchone()[0]
            if check != "ok":
                raise RuntimeError("Backup PAPER não passou a verificação de integridade")
            if not {"paper_v12_wallets", "paper_v12_trades"}.issubset(_table_names(destination)):
                raise RuntimeError("Backup PAPER sem as tabelas esperadas")
        finally:
            destination.close()
        partial.chmod(0o600)
        os.replace(partial, target)
        return str(target)
    except Exception:
        # Apenas remove o ficheiro parcial criado por esta tentativa.
        partial.unlink(missing_ok=True)
        raise


def open_database(path=PAPER_DB):
    memory = str(path) == ":memory:"
    source_path = None if memory else Path(path).expanduser().resolve()
    existing_file = bool(source_path and source_path.is_file() and source_path.stat().st_size > 0)
    if source_path is not None:
        source_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(":memory:" if memory else str(source_path), timeout=20)
    conn.execute("PRAGMA busy_timeout=20000")
    backup_path = None
    try:
        if existing_file:
            tables = _table_names(conn)
            if not {"paper_v12_wallets", "paper_v12_trades"}.issubset(tables):
                raise RuntimeError("Base PAPER existente inesperada; não inicializar ou substituir carteiras")
            existing_wallets = dict(conn.execute(
                "SELECT platform, free_cents FROM paper_v12_wallets"
            ))
            if set(existing_wallets) != {"poly", "sx"}:
                raise RuntimeError("Carteiras PAPER incompletas; revisão necessária antes de continuar")
            if _migration_needed(conn):
                backup_path = _backup_before_migration(conn, source_path)
        conn.execute("BEGIN IMMEDIATE")
        before_migration = (
            _migration_snapshot(conn) if existing_file and _migration_needed(conn) else None
        )
        schema = """
      CREATE TABLE IF NOT EXISTS paper_v12_wallets(
        platform TEXT PRIMARY KEY, free_cents INTEGER NOT NULL
      );
      CREATE TABLE IF NOT EXISTS paper_v12_notifications(
        trade_id INTEGER PRIMARY KEY,
        sent_epoch INTEGER NOT NULL
      );
      CREATE TABLE IF NOT EXISTS paper_v12_open_notifications(
        trade_id INTEGER PRIMARY KEY,
        message TEXT NOT NULL,
        sent_epoch INTEGER,
        attempts INTEGER NOT NULL DEFAULT 0,
        last_attempt_epoch INTEGER
      );
      CREATE TABLE IF NOT EXISTS paper_v12_trades(
        id INTEGER PRIMARY KEY,
        event_key TEXT UNIQUE NOT NULL,
        created_epoch INTEGER NOT NULL,
        sport TEXT NOT NULL,
        event TEXT NOT NULL,
        poly_market TEXT NOT NULL,
        sx_market TEXT NOT NULL,
        poly_side TEXT NOT NULL,
        sx_side TEXT NOT NULL,
        stage TEXT NOT NULL,
        payout_usdc REAL NOT NULL,
        fx_eur_per_usd REAL NOT NULL,
        poly_debit_cents INTEGER NOT NULL,
        sx_debit_cents INTEGER NOT NULL,
        poly_fee_cents INTEGER NOT NULL,
        conditional_payout_cents INTEGER NOT NULL,
        conditional_profit_cents INTEGER NOT NULL,
        status TEXT NOT NULL,
        settled_side TEXT,
        realized_profit_cents INTEGER,
        note TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS paper_v12_settlement_notifications(
        trade_id INTEGER PRIMARY KEY,
        message TEXT NOT NULL,
        sent_epoch INTEGER,
        attempts INTEGER NOT NULL DEFAULT 0,
        last_attempt_epoch INTEGER
      );
      CREATE TABLE IF NOT EXISTS paper_v13_migrations(
        version INTEGER PRIMARY KEY,
        applied_epoch INTEGER NOT NULL,
        backup_path TEXT
      );
        """
        for statement in schema.split(";"):
            if statement.strip():
                conn.execute(statement)
        existing_columns = _trade_column_names(conn)
        for name, kind in TRADE_COLUMNS_V13.items():
            if name not in existing_columns:
                conn.execute(f"ALTER TABLE paper_v12_trades ADD COLUMN {name} {kind}")
        # The old unique fixture index enforced one operation per match.
        # Replace it only inside this backed-up, atomic schema migration.
        conn.execute("DROP INDEX IF EXISTS paper_v16_fixture_once")
        conn.execute("CREATE INDEX IF NOT EXISTS paper_v18_fixture_lookup "
                     "ON paper_v12_trades(fixture_key,created_epoch) "
                     "WHERE fixture_key IS NOT NULL AND status<>'RESET_ARCHIVED'")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS paper_v18_signal_unique "
                     "ON paper_v12_trades(fixture_key,entry_signal_key) "
                     "WHERE fixture_key IS NOT NULL AND entry_signal_key IS NOT NULL "
                     "AND status<>'RESET_ARCHIVED'")
        # Legacy sports had no fixture key; identify them from the frozen
        # sport, game start and participant names. Never rewrite a keyed row.
        for tid, sport, start, event in conn.execute(
                "SELECT id,sport,game_start_epoch,event FROM paper_v12_trades "
                "WHERE fixture_key IS NULL AND status<>'RESET_ARCHIVED'").fetchall():
            key = generic_fixture_key(sport, start, event.split(" vs "))
            if key is not None:
                conn.execute("UPDATE paper_v12_trades SET fixture_key=? WHERE id=?",
                             (key, tid))
        for name in ("poly", "sx"):
            conn.execute(
                "INSERT OR IGNORE INTO paper_v12_wallets(platform, free_cents) VALUES (?,?)",
                (name, INITIAL_CENTS),
            )
        conn.execute(
            "INSERT OR IGNORE INTO paper_v13_migrations(version,applied_epoch,backup_path) VALUES(?,?,?)",
            (SCHEMA_VERSION, int(time.time()), backup_path),
        )
        if before_migration is not None and _migration_snapshot(conn) != before_migration:
            raise RuntimeError(
                "Migração PAPER revertida: saldos ou contagem de operações alterados inesperadamente"
            )
        conn.commit()
        if before_migration is not None:
            LOG.info(
                "PAPER_SCHEMA | versão=%d | carteiras_preservadas=true | operações_preservadas=%d | backup=%s",
                SCHEMA_VERSION, before_migration[1], backup_path,
            )
        return conn
    except Exception:
        conn.rollback()
        conn.close()
        raise


def free_balances(conn):
    return dict(conn.execute(
        "SELECT platform, free_cents FROM paper_v12_wallets"
    ).fetchall())


def allocation_budget(conn, fixture_key=None):
    """Read both wallets and committed cost in one consistent SQL snapshot.

    Open operations and cases awaiting review keep their debits reserved.
    Settled or reset-archived records cannot inflate the new entry budget.
    Accounting equity is cash plus committed cost, never hypothetical profit.
    """
    free_poly, free_sx, reserved_poly, reserved_sx = conn.execute("""
        SELECT
          (SELECT free_cents FROM paper_v12_wallets WHERE platform='poly'),
          (SELECT free_cents FROM paper_v12_wallets WHERE platform='sx'),
          COALESCE(SUM(CASE WHEN status IN ('OPEN_CONDITIONAL','REVIEW_REQUIRED')
                           THEN poly_debit_cents ELSE 0 END),0),
          COALESCE(SUM(CASE WHEN status IN ('OPEN_CONDITIONAL','REVIEW_REQUIRED')
                           THEN sx_debit_cents ELSE 0 END),0)
        FROM paper_v12_trades
    """).fetchone()
    budget = bankroll.budget_for_entry(
        {"poly": free_poly, "sx": free_sx},
        {"poly": reserved_poly, "sx": reserved_sx},
    )
    if fixture_key is None:
        return budget
    game_cap = budget.total_equity_cents * MAX_FIXTURE_EXPOSURE_BPS // 10_000
    game_remaining = max(0, game_cap - fixture_open_exposure(conn, fixture_key))
    return replace(budget, total_cap_cents=min(budget.total_cap_cents, game_remaining))


def contract_fixture_key(pair):
    """Verified event identity shared by propositions of soccer/hockey."""
    sport = pair.get("sx", {}).get("sport")
    if sport not in CONTRACT_SPORTS:
        return None
    if not contracts.validate_pair_contract(pair):
        return None
    value = pair["sx"].get("event_id")
    if type(value) not in (str, int) or isinstance(value, bool):
        return None
    ident = str(value)
    if (not ident or len(ident) > 256 or ident != ident.strip()
            or any(ord(char) < 32 or ord(char) == 127 for char in ident)):
        return None
    return sport + ":sx:" + ident


def event_key(pair):
    poly_id = str(pair["poly"]["id"])
    sx_hash = str(pair["sx"]["hash"])
    return hashlib.sha256(f"{poly_id}|{sx_hash}".encode()).hexdigest()


# Repeated entries are still virtual and bounded per *fixture*, not just per
# market. Defaults are intentionally conservative and independent of price feeds.
MAX_FIXTURE_EXPOSURE_BPS = 3_000  # 30% of total accounting equity
MAX_TRADES_PER_FIXTURE = 3
MIN_FIXTURE_ENTRY_GAP_SECONDS = 90
MIN_REPEAT_PRICE_DELTA = 0.015  # absolute implied probability, not decimal odds


def generic_fixture_key(sport, game_start, teams):
    """Stable identity for ordinary sports, including existing ledger rows."""
    if not isinstance(sport, str) or sport not in ALLOWED_SPORTS:
        return None
    start = _epoch_or_none(game_start)
    if start is None or not isinstance(teams, (tuple, list)) or len(teams) != 2:
        return None
    names = []
    for team in teams:
        if not isinstance(team, str):
            return None
        name = " ".join(team.casefold().split())
        if not name or len(name) > 256:
            return None
        names.append(name)
    if names[0] == names[1]:
        return None
    raw = json.dumps([sport, start, sorted(names)], ensure_ascii=False,
                     separators=(",", ":"))
    return sport + ":fixture:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


def fixture_key_for_pair(pair):
    try:
        if pair["sx"]["sport"] in CONTRACT_SPORTS:
            return contract_fixture_key(pair)
        # A match without an SX event identifier cannot be safely grouped:
        # old standalone fixtures may intentionally reuse names/time.
        ident = pair["sx"].get("event_id")
        if type(ident) not in (str, int) or isinstance(ident, bool) or not str(ident).strip():
            return None
        return generic_fixture_key(pair["sx"]["sport"], pair["sx"]["start"],
                                   pair["sx"]["teams"])
    except (KeyError, TypeError, AttributeError):
        return None


def fixture_open_exposure(conn, fixture_key):
    if not fixture_key:
        return 0
    return int(conn.execute(
        "SELECT COALESCE(SUM(poly_debit_cents+sx_debit_cents),0) "
        "FROM paper_v12_trades WHERE fixture_key=? "
        "AND status IN ('OPEN_CONDITIONAL','REVIEW_REQUIRED')",
        (fixture_key,)).fetchone()[0])


def _implied_prices(opening_odds):
    if not isinstance(opening_odds, (list, tuple)) or len(opening_odds) != 2:
        return None
    result = []
    for value in opening_odds:
        number = _finite_number(value)
        if number is None or number <= 1:
            return None
        result.append(1.0 / number)
    return tuple(result)


def _observed_state(stage, evidence):
    if stage != "LIVE_CONFIRMADO" or not isinstance(evidence, dict):
        return None, None
    def clean(key):
        value = evidence.get(key)
        if not isinstance(value, str):
            return None
        normalized = " ".join(value.casefold().split())[:120]
        return normalized or None
    return clean("score"), clean("period")


def entry_signal_key(pair, stage, opening_odds=None, live_evidence=None):
    """Persistent snapshot identity. The UNIQUE index suppresses exact repeats."""
    prices = _implied_prices(opening_odds)
    score, period = _observed_state(stage, live_evidence)
    payload = (event_key(pair), stage, score, period,
               tuple(round(v * 100) for v in prices) if prices else None)
    return hashlib.sha256(
        json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def fixture_entry_block_reason(conn, fixture_key, now_epoch=None, *,
                               pair=None, stage=None, opening_odds=None,
                               live_evidence=None):
    """Conservative duplicate + cooldown check. Call again under BEGIN IMMEDIATE.

    A second quote on the same market pair must have a proven live state
    change or a meaningful price change. Another proposition may be valid
    after the global fixture cooldown. Never infer a score from the clock.
    """
    if fixture_key is None:
        return None
    rows = conn.execute(
        "SELECT poly_market,sx_market,created_epoch,stage,entry_evidence_json,"
        "entry_poly_price,entry_sx_price FROM paper_v12_trades "
        "WHERE fixture_key=? AND status<>'RESET_ARCHIVED' "
        "ORDER BY created_epoch DESC,id DESC",
        (fixture_key,)).fetchall()
    if not rows:
        return None
    if len(rows) >= MAX_TRADES_PER_FIXTURE:
        return "limite_operacoes_jogo"
    current = int(time.time() if now_epoch is None else now_epoch)
    if current < rows[0][2] + MIN_FIXTURE_ENTRY_GAP_SECONDS:
        return "intervalo_minimo_jogo"
    if pair is None or stage is None:
        return None  # The later, locked check also verifies novelty.
    new_score, new_period = _observed_state(stage, live_evidence)
    new_prices = _implied_prices(opening_odds)
    for poly_id, sx_id, _created, old_stage, raw, p_old, s_old in rows:
        if poly_id != str(pair["poly"]["id"]) or sx_id != str(pair["sx"]["hash"]):
            continue
        try:
            old_evidence = json.loads(raw) if raw else {}
        except (ValueError, TypeError):
            old_evidence = {}
        old_score, old_period = _observed_state(old_stage, old_evidence)
        state_changed = bool(
            (new_score and new_score != old_score)
            or (new_period and old_period and new_period != old_period)
        )
        price_changed = bool(
            new_prices and all(type(v) in (int, float) and math.isfinite(v)
                               for v in (p_old, s_old))
            and (abs(new_prices[0]-p_old) >= MIN_REPEAT_PRICE_DELTA
                 or abs(new_prices[1]-s_old) >= MIN_REPEAT_PRICE_DELTA)
        )
        if not (state_changed or price_changed):
            return "mesma_oportunidade"
    return None


def open_exposure(conn):
    row = conn.execute("""
        SELECT COALESCE(SUM(poly_debit_cents + sx_debit_cents),0)
        FROM paper_v12_trades WHERE status IN ('OPEN_CONDITIONAL','REVIEW_REQUIRED')
    """).fetchone()
    return int(row[0])


def _epoch_or_none(value):
    try:
        parsed = float(value)
        return int(parsed) if math.isfinite(parsed) and parsed > 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def _portugal_time(value):
    epoch = _epoch_or_none(value)
    if epoch is None:
        return "não disponível"
    try:
        return datetime.fromtimestamp(epoch, ZoneInfo("Europe/Lisbon")).strftime(
            "%d/%m/%Y %H:%M (Portugal)"
        )
    except (ValueError, TypeError, OSError, OverflowError, KeyError):
        try:
            return datetime.fromtimestamp(epoch, timezone.utc).strftime("%d/%m/%Y %H:%M UTC")
        except (ValueError, TypeError, OSError, OverflowError):
            return "não disponível"


def _finite_number(value):
    if type(value) not in (int, float):
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except (ValueError, TypeError, OverflowError):
        return None


def _exact_identifier(value, expected):
    """Identifiers are exact; numeric API IDs may be canonical decimal text."""
    return (isinstance(value, str) and 0 < len(value) <= 512
            and type(expected) in (str, int) and not isinstance(expected, bool)
            and value == str(expected))


def _live_evidence_valid(pair, evidence, valid_until_mono):
    """Validate a coordinator proof, never infer live from scheduled time.

    The price deadline is supplied by the fresh-book coordinator. It must
    also fit within the stricter lifetime of the official phase checks.
    No network call or claimed execution is made by the ledger.
    """
    if not PAPER_LIVE_ENABLED or type(evidence) is not dict:
        return False
    if evidence.get("method") != "official_live_v1":
        return False
    if pair.get("sx", {}).get("sport") in CONTRACT_SPORTS:
        if (not contracts.validate_pair_contract(pair)
                or evidence.get("contract_digest") != pair["settlement_contract"]["digest"]):
            return False
        if (pair["settlement_contract"]["scope"] == "soccer_regulation_90"
                and not contracts.soccer_live_period_is_regulation(evidence.get("period"))):
            return False
    try:
        identities = {
            "pair_key": pair["key"],
            "poly_event_id": pair["poly"]["event_id"],
            "poly_market_id": pair["poly"]["id"],
            "poly_asset_id": pair["poly_asset"],
            "poly_side": pair["poly_label"],
            "sx_event_id": pair["sx"]["event_id"],
            "sx_market_hash": pair["sx"]["hash"],
            "sx_side": pair["sx_label"],
        }
        if any(not _exact_identifier(evidence.get(name), expected)
               for name, expected in identities.items()):
            return False
        target = pair["sx_target"]
        if (type(target) is not int or target not in (0, 1)
                or type(evidence.get("sx_target")) is not int
                or evidence["sx_target"] != target):
            return False
        for field in ("poly_live", "poly_active", "poly_accepting_orders",
                      "sx_live_enabled", "verified_after_delay"):
            if evidence.get(field) is not True:
                return False
        for field in ("poly_ended", "poly_closed", "sx_reported"):
            if evidence.get(field) is not False:
                return False
        if (type(evidence.get("sx_fixture_status")) is not int
                or evidence["sx_fixture_status"] != 2
                or evidence.get("sx_status") != "ACTIVE"):
            return False

        delay_fields = ("sx_delay_ms", "poly_delay_ms", "required_delay_ms",
                        "initial_required_delay_ms")
        if any(type(evidence.get(field)) is not int or evidence[field] < 0
               for field in delay_fields):
            return False
        required_ms = max(evidence["sx_delay_ms"], evidence["poly_delay_ms"])
        if evidence["required_delay_ms"] != required_ms:
            return False
        times = {}
        for field in ("candidate_started_mono", "delay_started_mono",
                      "delay_ready_mono", "checks_started_mono", "checked_mono",
                      "checked_epoch", "valid_until_mono"):
            value = _finite_number(evidence.get(field))
            if value is None:
                return False
            times[field] = value
        quote_deadline = _finite_number(valid_until_mono)
        now_mono, now_epoch = time.monotonic(), time.time()
        if quote_deadline is None or not all(map(math.isfinite, (now_mono, now_epoch))):
            return False
        if not (times["candidate_started_mono"] <= times["delay_started_mono"]
                <= times["delay_ready_mono"] <= times["checks_started_mono"]
                <= times["checked_mono"] <= now_mono
                <= quote_deadline <= times["valid_until_mono"]):
            return False
        if not math.isclose(
                times["valid_until_mono"],
                times["checks_started_mono"] + MAX_LIVE_EVIDENCE_SECONDS,
                rel_tol=0, abs_tol=1e-6):
            return False
        # checked_epoch may be stored as whole seconds; the monotonic bound
        # above remains exact and is never enlarged by that rounding.
        if not (times["checked_epoch"] > 0
                and 0 <= now_epoch - times["checked_epoch"] <= MAX_LIVE_EVIDENCE_SECONDS + 1):
            return False
        delay_seconds = max(required_ms, evidence["initial_required_delay_ms"]) / 1000
        if not math.isfinite(delay_seconds):
            return False
        if times["delay_ready_mono"] - times["delay_started_mono"] + 1e-6 < delay_seconds:
            return False
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    return True


def _freeze_live_evidence(evidence):
    """Persist exactly the bounded proof used by the in-transaction guards."""
    if type(evidence) is not dict:
        return None, None
    try:
        encoded = json.dumps(evidence, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), allow_nan=False)
        if len(encoded.encode("utf-8")) > MAX_ENTRY_EVIDENCE_BYTES:
            return None, None
        return json.loads(encoded), encoded
    except (TypeError, ValueError, OverflowError, RecursionError):
        return None, None


def _entry_guard_valid(pair, stage, valid_until_mono, live_evidence=None):
    """A guarded observation must remain fresh until its virtual commit.

    ``None`` preserves pre-game legacy/manual fixtures. Confirmed live always
    requires official evidence and a monotonic final-book deadline.
    """
    if (pair.get("sx", {}).get("sport") in CONTRACT_SPORTS
            and not contracts.validate_pair_contract(pair)):
        return False
    if stage == "LIVE_CONFIRMADO":
        return _live_evidence_valid(pair, live_evidence, valid_until_mono)
    if stage != "PRE_JOGO":
        return False
    if valid_until_mono is None:
        return True
    if isinstance(valid_until_mono, (str, bytes, bool)):
        return False
    try:
        deadline = float(valid_until_mono)
        if not math.isfinite(deadline) or time.monotonic() > deadline:
            return False
        if stage == "PRE_JOGO":
            start = float(pair["sx"]["start"])
            if not math.isfinite(start) or start <= time.time():
                return False
    except (KeyError, TypeError, ValueError, OverflowError):
        return False
    return True


def _valid_shadow_amounts(quote):
    """A direct ledger caller cannot bypass positive, consistent cent amounts."""
    if not isinstance(quote, ShadowQuote):
        return False
    monetary = (quote.poly_debit_cents, quote.sx_debit_cents,
                quote.poly_fee_cents, quote.total_cents, quote.payout_eur_cents,
                quote.conditional_profit_cents)
    if any(type(value) is not int or value < 0 for value in monetary):
        return False
    if (min(quote.poly_debit_cents, quote.sx_debit_cents) <= 0
            or quote.total_cents < MIN_TRADE_CENTS
            or quote.total_cents != quote.poly_debit_cents + quote.sx_debit_cents
            or quote.conditional_profit_cents != quote.payout_eur_cents - quote.total_cents
            or quote.poly_fee_cents > quote.poly_debit_cents):
        return False
    try:
        gross_payout = cents_down(quote.payout_usdc * quote.fx_eur_per_usd)
        if quote.fee_context is None:
            if (quote.payout_eur_cents != gross_payout
                    or quote.poly_net_payout_cents is not None
                    or quote.sx_net_payout_cents is not None
                    or quote.sx_payout_fee_cents != 0):
                return False
        else:
            if not isinstance(quote.fee_context, FeeContext) or not quote.fee_context.valid():
                return False
            payouts = (quote.poly_net_payout_cents, quote.sx_net_payout_cents,
                       quote.sx_payout_fee_cents)
            if (any(type(value) is not int or value < 0 for value in payouts)
                    or type(quote.sx_stake_usdc) not in (int, float)
                    or not math.isfinite(quote.sx_stake_usdc)
                    or not 0 < quote.sx_stake_usdc < quote.payout_usdc):
                return False
            expected_fee = cents_up((quote.payout_usdc - quote.sx_stake_usdc)
                                    * quote.fee_context.sx_taker_payout_rate
                                    * quote.fx_eur_per_usd)
            if (quote.poly_net_payout_cents != gross_payout
                    or quote.sx_payout_fee_cents != expected_fee
                    or quote.sx_net_payout_cents != max(0, gross_payout - expected_fee)
                    or quote.payout_eur_cents != min(payouts[:2])
                    or quote.sx_debit_cents != cents_up(quote.sx_stake_usdc
                                * (1 + ADVERSE_PRICE_BUFFER) * quote.fx_eur_per_usd)):
                return False
        return (math.isfinite(quote.roi) and MIN_NET_ROI <= quote.roi < MAX_AUTO_PAPER_ROI
                and math.isclose(quote.roi, quote.conditional_profit_cents / quote.total_cents,
                                 rel_tol=1e-12, abs_tol=1e-12)
                and math.isfinite(quote.payout_usdc) and quote.payout_usdc > 0
                and math.isfinite(quote.fx_eur_per_usd) and 0 < quote.fx_eur_per_usd < 10)
    except (TypeError, ValueError, OverflowError):
        return False


def _fits_allocation(quote, allocation):
    return (quote.total_cents <= allocation.total_cap_cents
            and quote.poly_debit_cents <= allocation.poly_available_cents
            and quote.sx_debit_cents <= allocation.sx_available_cents)


def book_shadow_trade(conn, pair, quote, stage, now_epoch=None,
                      opening_odds=None, *, valid_until_mono=None,
                      live_evidence=None, fee_context=None):
    """Duas pernas virtuais numa única transação SQLite. Nunca faz apostas.

    Uma única simulação por par de mercados, mesmo que a direção mude.
    Não marca como REAL_EXECUTED nem como garantia de arbitragem.
    """
    evidence_json = None
    contract_json = None
    fixture = None
    if pair.get("sx", {}).get("sport") in CONTRACT_SPORTS:
        if not contracts.validate_pair_contract(pair):
            return None
        try:
            contract_json = json.dumps(pair["settlement_contract"], ensure_ascii=False,
                                       sort_keys=True, separators=(",", ":"), allow_nan=False)
            if len(contract_json.encode("utf-8")) > MAX_CONTRACT_EVIDENCE_BYTES:
                return None
            # Freeze the exact certificate used by every in-transaction check.
            pair = {**pair, "settlement_contract": json.loads(contract_json)}
            fixture = contract_fixture_key(pair)
            if fixture is None:
                return None
        except (TypeError, ValueError, OverflowError, RecursionError):
            return None
    if stage == "LIVE_CONFIRMADO":
        live_evidence, evidence_json = _freeze_live_evidence(live_evidence)
    if not _entry_guard_valid(pair, stage, valid_until_mono, live_evidence):
        return None
    if pair["sx"]["sport"] not in ALLOWED_SPORTS:
        return None
    if str(pair["poly"].get("type") or "").lower() != "moneyline":
        return None
    # Uma diferença grande de horário é indício de mercado diferente.
    if abs(float(pair["poly"].get("start", 0)) -
           float(pair["sx"].get("start", 0))) > 1800:
        return None
    if pair["poly"].get("sport") != pair["sx"].get("sport"):
        return None
    if (contract_json is None
            and str(pair["poly_label"]).strip().lower() == str(pair["sx_label"]).strip().lower()):
        return None
    if not _valid_shadow_amounts(quote):
        return None
    if fee_context is None:
        fee_context = quote.fee_context
    if fee_context is not None and (
            fee_context != quote.fee_context
            or not fee_context.valid(poly_market_id=pair["poly"]["id"])):
        return None
    fee_evidence_json = (json.dumps({**fee_context.evidence(),
                                   "sx_stake_usdc": quote.sx_stake_usdc}, sort_keys=True,
                                   separators=(",", ":"), allow_nan=False)
                         if fee_context is not None else None)

    # A fixture may have several distinct opportunities. The ledger row gets
    # a unique ID; the snapshot hash + locked checks enforce deduplication.
    fixture = fixture_key_for_pair(pair)
    signal_key = entry_signal_key(pair, stage, opening_odds, live_evidence) if fixture else None
    signal_prices = _implied_prices(opening_odds)
    eid = uuid.uuid4().hex if fixture else event_key(pair)
    now_epoch = int(time.time() if now_epoch is None else now_epoch)
    game_start = _epoch_or_none(pair["sx"].get("start"))
    poly_token_id = str(pair.get("poly_asset") or "").strip() or None
    sx_target = pair.get("sx_target")
    sx_outcome_one = int(sx_target == 0) if type(sx_target) is int and sx_target in (0, 1) else None
    try:
        conn.execute("BEGIN IMMEDIATE")
        # A busy SQLite writer can outlive an otherwise fresh quote. Check
        # after obtaining the lock, before any debit or outbox insert.
        if (not _entry_guard_valid(pair, stage, valid_until_mono, live_evidence)
                or (fee_context is not None and not fee_context.valid(
                    poly_market_id=pair["poly"]["id"]))):
            conn.rollback()
            return None
        if valid_until_mono is not None:
            now_epoch = int(time.time())
        if fixture is None and conn.execute(
                "SELECT 1 FROM paper_v12_trades WHERE event_key=?", (eid,)).fetchone():
            conn.rollback()
            return None
        if fixture_entry_block_reason(
                conn, fixture, now_epoch, pair=pair, stage=stage,
                opening_odds=opening_odds, live_evidence=live_evidence):
            conn.rollback()
            return None
        # Recompute under the writer lock: a quote selected before another
        # operation/settlement cannot consume the newly protected reserve.
        allocation = allocation_budget(conn, fixture)
        if not _fits_allocation(quote, allocation):
            conn.rollback()
            return None
        free = free_balances(conn)
        bankroll_evidence = json.dumps({
            "method": "bankroll_proportional_v1", "free_before_cents": free,
            "allocation": asdict(allocation),
        }, sort_keys=True, separators=(",", ":"), allow_nan=False)

        conn.execute("UPDATE paper_v12_wallets SET free_cents=free_cents-? WHERE platform='poly'",
                     (quote.poly_debit_cents,))
        conn.execute("UPDATE paper_v12_wallets SET free_cents=free_cents-? WHERE platform='sx'",
                     (quote.sx_debit_cents,))
        result = conn.execute("""
          INSERT INTO paper_v12_trades(
            event_key, created_epoch, sport, event, poly_market, sx_market,
            poly_side, sx_side, stage, payout_usdc, fx_eur_per_usd,
            poly_debit_cents, sx_debit_cents, poly_fee_cents,
            conditional_payout_cents, conditional_profit_cents, status, note,
            game_start_epoch, poly_token_id, sx_outcome_one, entry_evidence_json,
            bankroll_evidence_json, fee_evidence_json, poly_net_payout_cents,
            sx_net_payout_cents, sx_payout_fee_cents, contract_evidence_json, fixture_key,
            entry_signal_key, entry_poly_price, entry_sx_price
          ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'OPEN_CONDITIONAL',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            eid, now_epoch, pair["sx"]["sport"],
            " vs ".join(pair["sx"]["teams"]), str(pair["poly"]["id"]),
            str(pair["sx"]["hash"]), pair["poly_label"], pair["sx_label"],
            stage, quote.payout_usdc, quote.fx_eur_per_usd,
            quote.poly_debit_cents, quote.sx_debit_cents,
            quote.poly_fee_cents, quote.payout_eur_cents,
            quote.conditional_profit_cents,
            "Só simulação; fills presumidos. Lucro apenas se ambos os "
            "mercados resolverem normalmente; exceções exigem revisão.",
            game_start, poly_token_id, sx_outcome_one, evidence_json, bankroll_evidence,
            fee_evidence_json, quote.poly_net_payout_cents, quote.sx_net_payout_cents,
            quote.sx_payout_fee_cents if fee_context is not None else None,
            contract_json, fixture, signal_key,
            signal_prices[0] if signal_prices else None,
            signal_prices[1] if signal_prices else None,
        ))
        trade_id = result.lastrowid
        if opening_odds is not None:
            # A mensagem é persistida NA MESMA transação que os dois débitos
            # fictícios. Se o processo terminar antes de enviar ao Telegram,
            # outro ciclo pode enviá-la sem registar nova operação.
            odds_poly, odds_sx = opening_odds
            frozen_message = format_open_message(
                conn, trade_id, odds_poly=odds_poly, odds_sx=odds_sx,
                game_start=pair["sx"].get("start"),
            )
            conn.execute(
                "INSERT INTO paper_v12_open_notifications(trade_id, message) "
                "VALUES (?,?)", (trade_id, frozen_message),
            )
        # Formatting/writing the operation can also cross the freshness or
        # pre-game boundary. Roll back both wallets, the trade and its notice.
        if (not _entry_guard_valid(pair, stage, valid_until_mono, live_evidence)
                or (fee_context is not None and not fee_context.valid(
                    poly_market_id=pair["poly"]["id"]))):
            conn.rollback()
            return None
        conn.commit()
        return trade_id
    except Exception:
        conn.rollback()
        raise


def paper_summary(conn):
    # Um único statement mantém carteiras e agregados no mesmo snapshot,
    # mesmo quando o worker confirma uma liquidação noutra ligação SQLite.
    poly_free, sx_free, open_count, settled, reviews, exposure, realized = conn.execute("""
        SELECT
          (SELECT free_cents FROM paper_v12_wallets WHERE platform='poly'),
          (SELECT free_cents FROM paper_v12_wallets WHERE platform='sx'),
          COALESCE(SUM(CASE WHEN status='OPEN_CONDITIONAL' THEN 1 ELSE 0 END),0),
          COALESCE(SUM(CASE WHEN status='SETTLED' THEN 1 ELSE 0 END),0),
          COALESCE(SUM(CASE WHEN status='REVIEW_REQUIRED' THEN 1 ELSE 0 END),0),
          COALESCE(SUM(CASE WHEN status IN ('OPEN_CONDITIONAL','REVIEW_REQUIRED')
                            THEN poly_debit_cents+sx_debit_cents ELSE 0 END),0),
          COALESCE(SUM(CASE WHEN status='SETTLED' THEN realized_profit_cents ELSE 0 END),0)
        FROM paper_v12_trades
    """).fetchone()
    return {
        "poly_free_eur": poly_free / 100,
        "sx_free_eur": sx_free / 100,
        "open_trades": open_count,
        "settled": settled,
        "requires_review": reviews,
        "exposure_eur": exposure / 100,
        "realized_eur": realized / 100,
    }



def eur(value_cents):
    """Apresentação portuguesa dos cêntimos de uma carteira virtual."""
    return f"{int(value_cents) / 100:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".") + " €"


def trade_details(conn, trade_id):
    """Linha completa da operação, sem alterar saldos ou estados."""
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT * FROM paper_v12_trades WHERE id=?", (int(trade_id),)
    ).fetchone()
    return row


def format_wallets(conn):
    """Mostra apenas saldo livre; capital aberto continua reservado."""
    balances = free_balances(conn)
    return (
        f"💰 Carteira Polymarket: {eur(balances['poly'])}\n"
        f"💰 Carteira SX Bet: {eur(balances['sx'])}"
    )


def _display_contract(record):
    """Keep official outcome labels unchanged; only enrich their presentation."""
    try:
        data = dict(record)
        raw = data.get("contract_evidence_json")
        if raw and contracts.validate_record_contract(data):
            contract = json.loads(raw)
            return contract if isinstance(contract, dict) else {}
    except (TypeError, ValueError, KeyError):
        pass
    return {}


def _selection_display(record, platform, contract=None):
    contract = _display_contract(record) if contract is None else contract
    raw = record[platform + "_side"]
    display = contract.get(platform + "_display")
    if isinstance(display, str) and display.strip():
        return " ".join(display.split())[:300]
    return " ".join(str(raw).split())[:300]


def _compact_table(headers, rows):
    """Small numeric table; long selection names stay outside the columns."""
    widths = [max(len(row[i]) for row in (headers, *rows))
              for i in range(len(headers))]
    return "\n".join(
        "  ".join(value.ljust(widths[i]) if i == 0 else value.rjust(widths[i])
                  for i, value in enumerate(row)).rstrip()
        for row in (headers, *rows)
    )


def _wallet_table(balances):
    return _compact_table(("Plataforma", "Livre €"), (
        ("Polymarket", eur(balances["poly"])[:-2]),
        ("SX Bet", eur(balances["sx"])[:-2]),
    ))


def _profit_display(profit_cents, total_cents):
    amount = f"{'+' if profit_cents > 0 else ''}{eur(profit_cents)}"
    if total_cents <= 0:
        return amount  # Legacy records cannot invent a percentage without a debit.
    percentage = f"{100 * profit_cents / total_cents:+.2f}".replace(".", ",")
    return f"{amount} ({percentage}%)"


def _game_line(record):
    icon = {"soccer": "⚽", "tennis": "🎾", "basketball": "🏀",
            "hockey": "🏒", "american_football": "🏈", "baseball": "⚾",
            "cricket": "🏏", "esports": "🎮", "combat": "🥊"}.get(record["sport"], "🏟️")
    return f"{icon} {' '.join(record['event'].split())}"


def _phase_line(record):
    if record["stage"] != "LIVE_CONFIRMADO":
        return {"PRE_JOGO": "📌 PRÉ-JOGO",
                "LIVE_NAO_CONFIRMADO": "📌 DIRETO NÃO CONFIRMADO"}.get(
                    record["stage"], f"📌 {record['stage']}")
    parts = ["🔴 EM DIRETO"]
    try:
        evidence = json.loads(record["entry_evidence_json"] or "{}")
    except (TypeError, ValueError):
        evidence = {}
    if isinstance(evidence, dict):
        for field in ("score", "period"):
            value = next((evidence.get(name) for name in (field, "poly_" + field)
                          if evidence.get(name) is not None), None)
            if type(value) in (str, int) and str(value).strip():
                value = " ".join(str(value).split())[:120]
                if field == "period" and record["sport"] == "soccer":
                    value = {"1H": "1.ª parte", "2H": "2.ª parte", "HT": "Intervalo"}.get(value, value)
                parts.append(value)
    return " · ".join(parts)


def format_open_message(conn, trade_id, odds_poly=None, odds_sx=None,
                        demo=False, game_start=None):
    """Mensagem enviada apenas para uma OPERAÇÃO VIRTUAL efetivamente registada."""
    record = trade_details(conn, trade_id)
    if record is None or record["status"] != "OPEN_CONDITIONAL":
        raise ValueError("Operação virtual aberta não encontrada")
    def odds(value):
        number = _finite_number(value)
        return f"{number:.2f}".replace(".", ",") if number is not None and number > 0 else "—"

    total = record["poly_debit_cents"] + record["sx_debit_cents"]
    game_time = _portugal_time(game_start if game_start is not None else record["game_start_epoch"])
    balances = free_balances(conn)
    contract = _display_contract(record)
    contract_lines = []
    if contract:
        scope = {
            "soccer_regulation_90": "90 minutos e compensação · inclui empate",
            "hockey_full_game_ot_so": "Jogo completo, incluindo prolongamento e desempate",
        }.get(contract.get("scope"), "Âmbito guardado na operação")
        contract_lines = [f"📋 {scope}"]
    message = [
        f"🧪 {'DEMONSTRAÇÃO FICTÍCIA' if demo else 'APOSTA VIRTUAL'} #{trade_id}",
        _game_line(record),
        _phase_line(record),
        *([f"🔁 {conn.execute('SELECT COUNT(*) FROM paper_v12_trades WHERE fixture_key=? AND status<>? AND id<=?', (record['fixture_key'], 'RESET_ARCHIVED', trade_id)).fetchone()[0]}.ª entrada neste jogo"]
          if record["fixture_key"] and conn.execute(
              "SELECT COUNT(*) FROM paper_v12_trades WHERE fixture_key=? "
              "AND status<>? AND id<=?", (record["fixture_key"], "RESET_ARCHIVED", trade_id)
          ).fetchone()[0] > 1 else []),
        f"📅 Início: {game_time}",
        *contract_lines,
        "",
        _compact_table(("Plataforma", "Valor €", "Odd"), (
            ("Polymarket", eur(record["poly_debit_cents"])[:-2], odds(odds_poly)),
            ("SX Bet", eur(record["sx_debit_cents"])[:-2], odds(odds_sx)),
        )),
        f"Polymarket: {_selection_display(record, 'poly', contract)}",
        f"SX Bet: {_selection_display(record, 'sx', contract)}",
        "",
        f"💶 Total aplicado: {eur(total)}",
        f"📈 Lucro previsto: {_profit_display(record['conditional_profit_cents'], total)}",
        f"💵 Retorno previsto: {eur(record['conditional_payout_cents'])}",
        "⏳ Aguarda liquidação",
        *(["⚠️ Margem baixa · experimental"]
          if record["conditional_profit_cents"] / total < 0.015 else []),
        "",
        "💰 SALDOS APÓS A ENTRADA",
        _wallet_table(balances),
        "",
        "🔒 Simulação · odds indicativas" +
        (" · taxas incluídas." if record["fee_evidence_json"] else "."),
        "Previsão sujeita à liquidação normal nas duas plataformas.",
    ]
    return "\n".join(message)


def _settlement_message(record, balances_after, balances_before=None, demo=False):
    """Texto do momento do fecho; os saldos congelados vêm da transação."""
    winner_platform = record["settled_side"]
    if winner_platform not in ("poly", "sx", "both", "neither"):
        raise ValueError("Liquidação sem resultados reconhecidos")
    poly_won = bool(record["poly_won"]) if record["poly_won"] is not None else winner_platform in ("poly", "both")
    sx_won = bool(record["sx_won"]) if record["sx_won"] is not None else winner_platform in ("sx", "both")
    payout = int(record["conditional_payout_cents"])
    poly_credit = int(record["poly_credit_cents"]) if record["poly_credit_cents"] is not None else payout if poly_won else 0
    sx_credit = int(record["sx_credit_cents"]) if record["sx_credit_cents"] is not None else payout if sx_won else 0
    net = int(record["realized_profit_cents"])
    total = int(record["poly_debit_cents"]) + int(record["sx_debit_cents"])
    lines = [
        f"🏁 {'RESULTADO DEMONSTRATIVO' if demo else 'RESULTADO VIRTUAL CONFIRMADO'} #{record['id']}",
        _game_line(record),
        f"📅 Jogo: {_portugal_time(record['game_start_epoch'])}",
        f"🕒 Fecho: {_portugal_time(record['settled_epoch'])}",
        "",
    ]
    if winner_platform in ("poly", "sx"):
        winner = _selection_display(record, "poly" if poly_won else "sx")
        platform = "Polymarket" if poly_won else "SX Bet"
        lines.append(f"🏆 {platform}: {winner}")
    else:
        lines.append("ℹ️ As duas seleções venceram." if poly_won else "ℹ️ As duas seleções perderam.")
    lines.extend([
        _compact_table(("Plataforma", "Recebido €"), (
            ("Polymarket", eur(poly_credit)[:-2]),
            ("SX Bet", eur(sx_credit)[:-2]),
        )),
        "",
        f"💶 Total aplicado: {eur(total)}",
        f"💵 Total recebido: {eur(poly_credit + sx_credit)}",
        f"{'✅' if net >= 0 else '🔴'} Resultado líquido: {_profit_display(net, total)}",
        "",
        "💰 SALDOS APÓS O FECHO" if balances_before is not None else
        "💰 SALDOS ATUAIS (saldo no fecho indisponível)",
        _wallet_table(balances_after),
        "",
        "🔒 Simulação · valores líquidos de taxas." if record["fee_evidence_json"] else
        "🔒 Simulação.",
    ])
    return "\n".join(lines)


def format_settlement_message(conn, trade_id, demo=False):
    """Devolve sempre o snapshot persistido; não recalcula saldos passados."""
    record = trade_details(conn, trade_id)
    if record is None or record["status"] != "SETTLED":
        raise ValueError("Operação ainda não liquidada/verificada")
    frozen = conn.execute(
        "SELECT message FROM paper_v12_settlement_notifications WHERE trade_id=?",
        (int(trade_id),),
    ).fetchone()
    if frozen:
        message = frozen[0]
        return message.replace("RESULTADO VIRTUAL CONFIRMADO", "RESULTADO DEMONSTRATIVO", 1) if demo else message
    return _settlement_message(record, free_balances(conn), demo=demo)


def _telegram_table_entities(message):
    """Style only numeric tables; frozen text and arbitrary labels stay literal.

    Telegram counts UTF-16 units, not Python characters. No HTML/Markdown
    parsing is enabled, so older outbox messages retain their exact text.
    """
    pattern = (
        r"(?m)^Plataforma +(?:Valor € +Odd|Livre €|Recebido €)\n"
        r"Polymarket +[0-9.,-]+(?: +(?:[0-9.,]+|—))?\n"
        r"SX Bet +[0-9.,-]+(?: +(?:[0-9.,]+|—))?(?=\n|$)"
    )
    return [{"type": "pre",
             "offset": len(message[:match.start()].encode("utf-16-le")) // 2,
             "length": len(match.group().encode("utf-16-le")) // 2}
            for match in re.finditer(pattern, message)]


def send_telegram_notice(message):
    """Enviar Telegram sem expor token de API em erros ou logs."""
    token = os.getenv("TELEGRAM_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not (token and chat):
        print("ℹ️ Telegram não configurado: só foi gerado texto.")
        return False
    try:
        import requests
        payload = {"chat_id": chat, "text": message, "disable_web_page_preview": True}
        entities = _telegram_table_entities(message)
        if entities:
            payload["entities"] = entities
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json=payload,
            timeout=12,
        )
        return response.status_code == 200 and response.json().get("ok") is True
    except Exception:
        return False


def send_open_once(conn, trade_id, now_epoch=None, retry_seconds=60):
    """Enviar aviso de abertura da outbox. NÃO cria novas operações.

    Timeout HTTP após receção pelo Telegram pode gerar duplicação do aviso
    numa tentativa posterior. Nunca gera um segundo débito.
    """
    now_epoch = int(time.time() if now_epoch is None else now_epoch)
    row = conn.execute("""
        SELECT n.message, n.sent_epoch, n.last_attempt_epoch
        FROM paper_v12_open_notifications n
        JOIN paper_v12_trades t ON t.id=n.trade_id
        WHERE n.trade_id=? AND t.status IN ('OPEN_CONDITIONAL','REVIEW_REQUIRED','SETTLED')
    """, (int(trade_id),)).fetchone()
    if row is None:
        return False  # operação antiga ou teste sem snapshot de odds
    message, sent_epoch, last_attempt = row
    if sent_epoch is not None:
        return True
    if last_attempt is not None and now_epoch - int(last_attempt) < retry_seconds:
        return False
    # Marcar tentativa ANTES do pedido HTTP para evitar tempestades após crash.
    with conn:
        claimed = conn.execute("""
            UPDATE paper_v12_open_notifications
            SET attempts=attempts+1, last_attempt_epoch=?
            WHERE trade_id=? AND sent_epoch IS NULL
              AND (last_attempt_epoch IS NULL OR last_attempt_epoch<=?)
              AND EXISTS(SELECT 1 FROM paper_v12_trades t
                         WHERE t.id=paper_v12_open_notifications.trade_id
                           AND t.status IN ('OPEN_CONDITIONAL','REVIEW_REQUIRED','SETTLED'))
        """, (now_epoch, int(trade_id), now_epoch - retry_seconds)).rowcount
    if claimed != 1:
        return False
    if not send_telegram_notice(message):
        return False
    with conn:
        conn.execute("""
            UPDATE paper_v12_open_notifications
            SET sent_epoch=?
            WHERE trade_id=? AND sent_epoch IS NULL
        """, (int(time.time()), int(trade_id)))
    return True


def retry_pending_open_notices(conn, limit=3):
    """Chamado periodicamente pelo monitor principal; exclui trades legados."""
    pending = conn.execute("""
        SELECT n.trade_id FROM paper_v12_open_notifications n
        JOIN paper_v12_trades t ON t.id=n.trade_id
        WHERE n.sent_epoch IS NULL
          AND t.status IN ('OPEN_CONDITIONAL','REVIEW_REQUIRED','SETTLED')
          AND (n.last_attempt_epoch IS NULL
               OR n.last_attempt_epoch <= ?)
        ORDER BY n.trade_id LIMIT ?
    """, (int(time.time()) - 60, limit)).fetchall()
    delivered = 0
    for (ident,) in pending:
        if send_open_once(conn, ident):
            delivered += 1
    return delivered


def send_settlement_once(conn, trade_id, now_epoch=None, retry_seconds=60):
    """Outbox durável: uma contabilização e entrega pelo menos uma vez.

    Um timeout depois de o Telegram aceitar pode duplicar o aviso numa nova
    tentativa. Não volta a liquidar nem a creditar carteiras.
    """
    now_epoch = int(time.time() if now_epoch is None else now_epoch)
    record = trade_details(conn, trade_id)
    if record is None or record["status"] != "SETTLED":
        raise ValueError("Só é possível notificar uma liquidação confirmada")
    if conn.execute(
        "SELECT 1 FROM paper_v12_notifications WHERE trade_id=?",
        (trade_id,),
    ).fetchone():
        return True
    row = conn.execute(
        "SELECT message,sent_epoch,last_attempt_epoch FROM paper_v12_settlement_notifications WHERE trade_id=?",
        (int(trade_id),),
    ).fetchone()
    if row is None:
        # Compatibilidade com fechos antigos: congela um texto que identifica
        # os saldos como atuais, sem inventar um snapshot do passado.
        message = format_settlement_message(conn, trade_id)
        with conn:
            conn.execute(
                "INSERT OR IGNORE INTO paper_v12_settlement_notifications(trade_id,message) VALUES(?,?)",
                (int(trade_id), message),
            )
        row = conn.execute(
            "SELECT message,sent_epoch,last_attempt_epoch FROM paper_v12_settlement_notifications WHERE trade_id=?",
            (int(trade_id),),
        ).fetchone()
    message, sent_epoch, last_attempt = row
    if sent_epoch is not None:
        return True
    if last_attempt is not None and now_epoch - int(last_attempt) < retry_seconds:
        return False
    if conn.execute(
        "SELECT 1 FROM paper_v12_open_notifications WHERE trade_id=? AND sent_epoch IS NULL",
        (int(trade_id),),
    ).fetchone():
        return False  # a abertura pendente é entregue antes do respetivo fecho
    with conn:
        claimed = conn.execute(
            "UPDATE paper_v12_settlement_notifications SET attempts=attempts+1,last_attempt_epoch=? "
            "WHERE trade_id=? AND sent_epoch IS NULL "
            "AND (last_attempt_epoch IS NULL OR last_attempt_epoch<=?) "
            "AND EXISTS(SELECT 1 FROM paper_v12_trades t "
            "WHERE t.id=paper_v12_settlement_notifications.trade_id AND t.status='SETTLED')",
            (now_epoch, int(trade_id), now_epoch - retry_seconds),
        ).rowcount
    if claimed != 1:
        return False
    if not send_telegram_notice(message):
        return False
    with conn:
        conn.execute(
            "UPDATE paper_v12_settlement_notifications SET sent_epoch=? WHERE trade_id=? AND sent_epoch IS NULL",
            (int(time.time()), int(trade_id)),
        )
        conn.execute(
            "INSERT OR IGNORE INTO paper_v12_notifications(trade_id, sent_epoch) "
            "VALUES(?,?)",
            (trade_id, int(time.time())),
        )
    return True


def retry_pending_settlement_notices(conn, limit=3, now_epoch=None):
    now_epoch = int(time.time() if now_epoch is None else now_epoch)
    pending = conn.execute(
        "SELECT n.trade_id FROM paper_v12_settlement_notifications n "
        "JOIN paper_v12_trades t ON t.id=n.trade_id "
        "WHERE n.sent_epoch IS NULL AND t.status='SETTLED' "
        "AND (n.last_attempt_epoch IS NULL OR n.last_attempt_epoch<=?) "
        "AND NOT EXISTS(SELECT 1 FROM paper_v12_notifications done WHERE done.trade_id=n.trade_id) "
        "ORDER BY n.trade_id LIMIT ?",
        (now_epoch - 60, max(0, int(limit))),
    ).fetchall()
    return sum(bool(send_settlement_once(conn, ident, now_epoch=now_epoch)) for (ident,) in pending)


def _validate_resolution_evidence(record, poly_won, sx_won, evidence, allow_manual=False):
    if type(poly_won) is not bool or type(sx_won) is not bool:
        raise ValueError("Resultados devem ser booleanos explícitos; void e resultados ambíguos exigem revisão")
    if not isinstance(evidence, dict):
        raise ValueError("Prova de liquidação obrigatória")
    if allow_manual and evidence.get("method") == "manual_verified" and evidence.get("verified_both_rules") is True:
        return
    if evidence.get("method") != "official_api":
        raise ValueError("O fecho automático exige resultados confirmados nas duas fontes oficiais")
    if record["sport"] in CONTRACT_SPORTS:
        if not contracts.validate_record_contract(dict(record)):
            raise ValueError("Contrato guardado inválido; revisão necessária")
        contract = json.loads(record["contract_evidence_json"])
        if (evidence.get("contract_digest") != contract["digest"]
                or poly_won == sx_won):
            raise ValueError("Resultados ou prova divergem do contrato normal; revisão necessária")
        fixture = evidence.get("fixture")
        if not isinstance(fixture, dict):
            raise ValueError("Conclusão normal do jogo não confirmada; revisão necessária")
        fixture_url = urlparse(str(fixture.get("source_url") or ""))
        if (type(fixture.get("status")) is not int or fixture["status"] != 3
                or str(fixture.get("event_id")) != str(contract["sx"]["event_id"])
                or fixture_url.scheme != "https" or fixture_url.hostname != "api.sx.bet"
                or fixture_url.path != "/fixture/status"
                or fixture_url.username or fixture_url.password or fixture_url.fragment):
            raise ValueError("Conclusão normal do jogo não confirmada; revisão necessária")
    poly, sx = evidence.get("poly"), evidence.get("sx")
    if not isinstance(poly, dict) or not isinstance(sx, dict):
        raise ValueError("Prova das duas plataformas obrigatória")
    for source, allowed_hosts in (
        (poly, {"gamma-api.polymarket.com", "clob.polymarket.com", "data-api.polymarket.com"}),
        (sx, {"api.sx.bet"}),
    ):
        url = urlparse(str(source.get("source_url") or ""))
        if (url.scheme != "https" or url.hostname not in allowed_hosts
                or url.username or url.password or url.fragment
                or source.get("resolved") is not True):
            raise ValueError("Fonte oficial ou resolução final inválida")
    if poly.get("resolution_status") != "onchain_payout" or sx.get("resolution_status") != "reported":
        raise ValueError("Estado de resolução final não confirmado")
    if (str(poly.get("market_id")) != str(record["poly_market"])
            or not record["poly_token_id"]
            or str(poly.get("token_id")) != str(record["poly_token_id"])
            or str(sx.get("market_hash", "")).lower() != str(record["sx_market"]).lower()
            or record["sx_outcome_one"] not in (0, 1)
            or type(sx.get("outcome_one")) is not bool
            or sx["outcome_one"] is not bool(record["sx_outcome_one"])
            or poly.get("won") is not poly_won or sx.get("won") is not sx_won):
        raise ValueError("A prova não corresponde aos mercados e às seleções guardados na operação")
    total = int(record["poly_debit_cents"]) + int(record["sx_debit_cents"])
    if total <= 0 or int(record["conditional_profit_cents"]) / total >= MAX_AUTO_PAPER_ROI:
        raise ValueError("Operação com margem histórica invulgar exige revisão manual")


def _frozen_net_credits(record):
    """Settlement uses the verified opening contract, never today's fee rates."""
    fields = ("poly_net_payout_cents", "sx_net_payout_cents", "sx_payout_fee_cents")
    values = tuple(record[name] for name in fields)
    if not record["fee_evidence_json"]:
        if any(value is not None for value in values):
            raise ValueError("Custos parciais na operação; revisão necessária")
        payout = int(record["conditional_payout_cents"])
        return payout, payout
    if any(type(value) is not int or value < 0 for value in values):
        raise ValueError("Créditos líquidos inválidos; revisão necessária")
    saved = json.loads(record["fee_evidence_json"])
    if not isinstance(saved, dict) or saved.get("method") != "official_fees_v15":
        raise ValueError("Snapshot de custos inválido")
    context = FeeContext(**{name: saved[name] for name in (
        "poly_market_id", "poly_rate", "poly_exponent", "sx_taker_payout_rate",
        "observed_epoch", "expires_epoch")})
    if not context.valid(context.observed_epoch, record["poly_market"]):
        raise ValueError("Taxas históricas inválidas")
    sx_stake = saved.get("sx_stake_usdc")
    if (type(sx_stake) not in (int, float) or not math.isfinite(sx_stake)
            or not 0 < sx_stake < float(record["payout_usdc"])):
        raise ValueError("Base de comissão SX inválida")
    gross = cents_down(float(record["payout_usdc"]) * float(record["fx_eur_per_usd"]))
    expected_fee = cents_up((float(record["payout_usdc"]) - sx_stake)
                           * context.sx_taker_payout_rate * float(record["fx_eur_per_usd"]))
    poly_net, sx_net, sx_fee = values
    if (poly_net != gross or sx_fee != expected_fee
            or sx_net != max(0, gross - expected_fee)
            or int(record["conditional_payout_cents"]) != min(poly_net, sx_net)):
        raise ValueError("Créditos não correspondem às taxas históricas")
    return poly_net, sx_net


def _settle_outcomes(conn, trade_id, poly_won, sx_won, evidence, now_epoch=None, allow_manual=False):
    """Só movimenta cêntimos virtuais, na mesma transação que a prova e outbox."""
    now_epoch = int(time.time() if now_epoch is None else now_epoch)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = trade_details(conn, trade_id)
        if row is not None and row["status"] == "SETTLED":
            previous_poly = bool(row["poly_won"]) if row["poly_won"] is not None else row["settled_side"] in ("poly", "both")
            previous_sx = bool(row["sx_won"]) if row["sx_won"] is not None else row["settled_side"] in ("sx", "both")
            if type(poly_won) is bool and type(sx_won) is bool and (previous_poly, previous_sx) == (poly_won, sx_won):
                conn.rollback()
                return None
            raise ValueError("Resultados contradizem uma liquidação já registada; nenhum saldo alterado")
        if row is None or row["status"] != "OPEN_CONDITIONAL":
            raise ValueError("Operação inexistente, bloqueada para revisão ou já liquidada")
        _validate_resolution_evidence(row, poly_won, sx_won, evidence, allow_manual=allow_manual)
        evidence_json = json.dumps(evidence, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(evidence_json.encode("utf-8")) > 50_000:
            raise ValueError("Prova de liquidação excessivamente grande")
        payout, poly_debit, sx_debit = (int(row[name]) for name in (
            "conditional_payout_cents", "poly_debit_cents", "sx_debit_cents"
        ))
        if min(payout, poly_debit, sx_debit) < 0:
            raise ValueError("Montantes virtuais inválidos; revisão necessária")
        net_poly, net_sx = _frozen_net_credits(row)
        poly_credit, sx_credit = (net_poly if poly_won else 0), (net_sx if sx_won else 0)
        net = poly_credit + sx_credit - poly_debit - sx_debit
        before = free_balances(conn)
        for platform, credit in (("poly", poly_credit), ("sx", sx_credit)):
            conn.execute("UPDATE paper_v12_wallets SET free_cents=free_cents+? WHERE platform=?", (credit, platform))
        settled_side = "both" if poly_won and sx_won else "poly" if poly_won else "sx" if sx_won else "neither"
        conn.execute("""
          UPDATE paper_v12_trades
          SET status='SETTLED', settled_side=?, realized_profit_cents=?,
              settled_epoch=?, poly_won=?, sx_won=?, poly_credit_cents=?,
              sx_credit_cents=?, resolution_evidence_json=?
          WHERE id=?
        """, (settled_side, net, now_epoch, int(poly_won), int(sx_won),
              poly_credit, sx_credit, evidence_json, int(trade_id)))
        message = _settlement_message(trade_details(conn, trade_id), free_balances(conn), before)
        conn.execute(
            "INSERT INTO paper_v12_settlement_notifications(trade_id,message) VALUES(?,?)",
            (int(trade_id), message),
        )
        conn.commit()
        return net / 100
    except Exception:
        conn.rollback()
        raise


def settle_verified_outcomes(conn, trade_id, poly_won: bool, sx_won: bool,
                             evidence: dict, now_epoch=None):
    """Resultados oficiais independentes. Replay idêntico devolve None.

    O pagamento e câmbio usados são os guardados na simulação; não existe
    qualquer pedido de execução ou de movimentação de dinheiro real.
    """
    return _settle_outcomes(conn, trade_id, poly_won, sx_won, evidence, now_epoch)


def settle_normal(conn, trade_id, winning_platform, verified=False):
    """Compatibilidade: fecho manual após verificar resultado e regras."""
    if not verified:
        raise ValueError("É obrigatório confirmar as regras e o resultado em ambas as plataformas")
    if winning_platform not in ("poly", "sx"):
        raise ValueError("Vencedor deve ser 'poly' ou 'sx'. Exceções exigem revisão.")
    result = _settle_outcomes(
        conn, trade_id, winning_platform == "poly", winning_platform == "sx",
        {"method": "manual_verified", "verified_both_rules": True,
         "note": "Resultado e regras confirmados manualmente nas duas plataformas."},
        allow_manual=True,
    )
    if result is None:
        raise ValueError("Operação já liquidada; nenhum crédito repetido")
    return result


def flag_exception(conn, trade_id, reason):
    """Suspender a liquidação quando há desistência, anulação, adiamento, etc."""
    reason = str(reason).strip()
    if len(reason) < 5:
        raise ValueError("Motivo de revisão obrigatório")
    with conn:
        cursor = conn.execute("""
          UPDATE paper_v12_trades
          SET status='REVIEW_REQUIRED', note=?
          WHERE id=? AND status='OPEN_CONDITIONAL'
        """, (reason[:500], trade_id))
    if cursor.rowcount != 1:
        raise ValueError("Operação não aberta ou inexistente")


def try_paper_entry(conn, pair, poly_levels, sx_levels, fx, stage, skew,
                    *, valid_until_mono=None, live_evidence=None, fee_context=None):
    """Um candidato de paper: NÃO chama nenhuma API de escrita."""
    if not _entry_guard_valid(pair, stage, valid_until_mono, live_evidence):
        return None
    if fee_context is not None and (
            not isinstance(fee_context, FeeContext)
            or not fee_context.valid(poly_market_id=pair["poly"]["id"])):
        return None
    if skew > MAX_SNAPSHOT_GAP_SECONDS:
        return None
    if pair["sx"]["sport"] not in ALLOWED_SPORTS:
        return None
    if fx <= 0 or fx >= 10:
        return None
    fixture = fixture_key_for_pair(pair)
    if fixture is None and conn.execute(
            "SELECT 1 FROM paper_v12_trades WHERE event_key=?",
            (event_key(pair),)).fetchone():
        return None
    if fixture_entry_block_reason(conn, fixture):
        return None
    free = free_balances(conn)
    quote = select_shadow_quote(
        poly_levels, sx_levels, fx, free["poly"], free["sx"],
        allocation=allocation_budget(conn, fixture), fee_context=fee_context,
    )
    if not quote:
        return None
    # Best asks na 2.ª leitura REST: não confundir com odd média garantida
    # de execução do stake. A mensagem explicita essa limitação.
    best_poly = min(price for price, _ in poly_levels)
    best_sx = min(price for price, _ in sx_levels)
    trade_id = book_shadow_trade(
        conn, pair, quote, stage,
        opening_odds=(1.0 / best_poly, 1.0 / best_sx),
        valid_until_mono=valid_until_mono,
        live_evidence=live_evidence, fee_context=fee_context,
    )
    return (trade_id, quote) if trade_id is not None else None


def self_test():
    import tempfile

    # Um livro sintético com ROI entre 0,5 e 1,5% tem de passar SOMENTE
    # no piloto, continuando a aplicar taxa, buffer e orçamento proporcional.
    global MIN_NET_ROI
    saved_min = MIN_NET_ROI
    try:
        MIN_NET_ROI = 0.005
        pilot = select_shadow_quote(
            [(0.45, 300)], [(0.516, 300)], 0.91,
            100_000, 100_000,
        )
        assert pilot is not None and 0.005 <= pilot.roi < 0.015, pilot
        assert pilot.total_cents <= bankroll.budget_for_entry(
            {"poly": 100_000, "sx": 100_000}, {"poly": 0, "sx": 0}
        ).total_cap_cents
        MIN_NET_ROI = 0.015
        assert select_shadow_quote(
            [(0.45, 300)], [(0.516, 300)], 0.91,
            100_000, 100_000,
        ) is None
    finally:
        MIN_NET_ROI = saved_min

    # +47% deve ser rejeitado mesmo com liquidez aparente.
    assert select_shadow_quote(
        [(0.51, 300)], [(0.14625, 300)], 0.91, 100_000, 100_000
    ) is None

    q = select_shadow_quote([(0.43, 300)], [(0.50, 300)], 0.91, 100_000, 100_000)
    assert q and q.total_cents <= 40_000 and q.profit_eur > 0
    assert q.total_eur >= 5 and q.roi >= MIN_NET_ROI
    assert select_shadow_quote([(0.55, 300)], [(0.55, 300)], 0.91, 100_000, 100_000) is None
    assert select_shadow_quote([(0.43, 0.1)], [(0.50, 300)], 0.91, 100_000, 100_000) is None
    assert quote_for_payout([(0.43, 10)], [(0.50, 10)], 10, 0.91).poly_fee_cents > 0
    # Falha da segunda perna, perda de liquidez e spread adverso não podem
    # criar duas apostas fictícias com lucro.
    assert select_shadow_quote([(0.43, 300)], [], 0.91, 100_000, 100_000) is None
    assert select_shadow_quote([(0.43, 300)], [(0.60, 300)],
                               0.91, 100_000, 100_000) is None
    assert select_shadow_quote([(0.43, 300)], [(0.50, 300)],
                               0, 100_000, 100_000) is None
    assert select_shadow_quote([(0.43, 300)], [(0.50, 300)],
                               0.91, 0, 100_000) is None

    sample = {
        "poly": {"id": "poly-1", "type": "moneyline",
                 "sport": "basketball", "start": 1800000000},
        "sx": {"hash": "sx-1", "sport": "basketball",
               "teams": ("Lakers", "Celtics"), "start": 1800000000},
        "poly_label": "Lakers", "sx_label": "Celtics",
    }
    with tempfile.TemporaryDirectory() as temp:
        db = open_database(str(Path(temp) / "paper.sqlite3"))
        ident = book_shadow_trade(
            db, sample, q, "PRE_JOGO", now_epoch=1000,
            opening_odds=(2.33, 2.0),
        )
        assert ident == 1
        assert book_shadow_trade(db, sample, q, "PRE_JOGO") is None
        # Duplicação, modalidade diferente, horário e tipo de mercado
        # nunca podem ser admitidos.
        bad = {**sample, "poly": {**sample["poly"], "type": "spread"}}
        assert book_shadow_trade(db, bad, q, "PRE_JOGO") is None
        bad = {**sample, "poly": {**sample["poly"], "sport": "tennis"}}
        assert book_shadow_trade(db, bad, q, "PRE_JOGO") is None
        bad = {**sample, "poly": {**sample["poly"], "start": 1800004000}}
        assert book_shadow_trade(db, bad, q, "PRE_JOGO") is None
        balances = free_balances(db)
        assert balances["poly"] == INITIAL_CENTS - q.poly_debit_cents
        assert balances["sx"] == INITIAL_CENTS - q.sx_debit_cents
        assert paper_summary(db)["open_trades"] == 1
        opening = format_open_message(db, ident, odds_poly=2.33, odds_sx=2.0)
        assert "Polymarket" in opening and "SX Bet" in opening
        assert "Valor €" in opening and "Aguarda liquidação" in opening
        assert "SALDOS APÓS A ENTRADA" in opening and "Livre €" in opening
        stored = db.execute(
            "SELECT message, sent_epoch, attempts FROM paper_v12_open_notifications "
            "WHERE trade_id=?", (ident,)
        ).fetchone()
        assert stored and "Lakers vs Celtics" in stored[0]
        assert "2,33" in stored[0] and stored[1] is None and stored[2] == 0
        original_send = send_telegram_notice
        attempts = []
        try:
            def mocked_send(msg):
                attempts.append(msg)
                return len(attempts) >= 2
            globals()["send_telegram_notice"] = mocked_send
            assert not send_open_once(db, ident, now_epoch=1001, retry_seconds=0)
            assert db.execute("SELECT COUNT(*) FROM paper_v12_trades").fetchone()[0] == 1
            assert send_open_once(db, ident, now_epoch=1002, retry_seconds=0)
            assert send_open_once(db, ident, now_epoch=1003, retry_seconds=0)
            assert len(attempts) == 2
            assert db.execute(
                "SELECT sent_epoch IS NOT NULL FROM paper_v12_open_notifications "
                "WHERE trade_id=?", (ident,)
            ).fetchone()[0] == 1
            assert retry_pending_open_notices(db) == 0
        finally:
            globals()["send_telegram_notice"] = original_send

        try:
            settle_normal(db, ident, "poly")
        except ValueError:
            pass
        else:
            raise AssertionError("Liquidação sem confirmação devia falhar")
        realized = settle_normal(db, ident, "poly", verified=True)
        assert round(realized * 100) == q.conditional_profit_cents
        assert paper_summary(db)["open_trades"] == 0
        assert paper_summary(db)["settled"] == 1
        assert paper_summary(db)["realized_eur"] == realized
        settling = format_settlement_message(db, ident)
        assert "🏆 Polymarket: Lakers" in settling
        assert "Resultado líquido" in settling
        assert "SALDOS APÓS O FECHO" in settling and "SX Bet" in settling
        assert db.execute("SELECT COUNT(*) FROM paper_v12_trades").fetchone()[0] == 1

        # Outro jogo: desta vez vence a SX Bet; apenas a SX recebe o prémio.
        opposite = {
            **sample,
            "poly": {**sample["poly"], "id": "poly-2"},
            "sx": {**sample["sx"], "hash": "sx-2"},
        }
        ident2 = book_shadow_trade(db, opposite, q, "PRE_JOGO")
        assert ident2 is not None
        before = free_balances(db)
        settle_normal(db, ident2, "sx", verified=True)
        after = free_balances(db)
        assert after["poly"] == before["poly"]
        assert after["sx"] == before["sx"] + q.payout_eur_cents
        text_result = format_settlement_message(db, ident2)
        assert "🏆 SX Bet: Celtics" in text_result
        assert "Recebido €" in text_result
        assert "SALDOS APÓS O FECHO" in text_result
        db.close()
    print("✅ PAPER | matemática, carteiras, banca proporcional, duplicados e liquidação OK")


def cli():
    parser = argparse.ArgumentParser(description="Shadow Paper V12 (sem apostas reais)")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--summary", action="store_true")
    parser.add_argument("--settle-id", type=int)
    parser.add_argument("--winner", choices=["poly", "sx"])
    parser.add_argument("--verified-both-rules", action="store_true")
    parser.add_argument("--notify-open-id", type=int,
                        help="Tentar reenviar aviso de abertura pendente (sem duplicar aposta)")
    parser.add_argument("--pending-open-notices", action="store_true",
                        help="Ver avisos de abertura ainda não confirmados")
    parser.add_argument("--notify-settlement-id", type=int,
                        help="Reenviar notificação pendente (sem duplicações)")
    parser.add_argument("--list-open", action="store_true",
                        help="Listar operações simuladas abertas")
    parser.add_argument("--flag-exception", type=int)
    parser.add_argument("--reason")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return
    conn = open_database()
    try:
        if args.settle_id is not None:
            gain = settle_normal(
                conn, args.settle_id, args.winner,
                verified=args.verified_both_rules
            )
            print(format_settlement_message(conn, args.settle_id))
            if not send_settlement_once(conn, args.settle_id):
                print("⚠️ Telegram não confirmou a mensagem. "
                      "Pode repetir com --notify-settlement-id.")
        elif args.notify_open_id is not None:
            ok = send_open_once(conn, args.notify_open_id, retry_seconds=0)
            print("✅ Aviso enviado ou já confirmado." if ok else
                  "⚠️ Aviso não confirmado. Confirma id e Telegram nos logs.")
        elif args.pending_open_notices:
            pending = conn.execute("""
                SELECT trade_id, attempts, last_attempt_epoch
                FROM paper_v12_open_notifications
                WHERE sent_epoch IS NULL ORDER BY trade_id
            """).fetchall()
            for trade_id, attempts, last in pending:
                print(f"#{trade_id} | tentativas={attempts} | último={last}")
            if not pending:
                print("✅ Sem avisos de abertura pendentes (não inclui trades antigos).")
        elif args.notify_settlement_id is not None:
            if not send_settlement_once(conn, args.notify_settlement_id):
                print("⚠️ Telegram indisponível. O resultado foi preservado no SQLite.")
            else:
                print("✅ Liquidação já notificada ou agora enviada.")
        elif args.list_open:
            for row in conn.execute(
                "SELECT id, event, poly_side, sx_side, status "
                "FROM paper_v12_trades "
                "WHERE status IN ('OPEN_CONDITIONAL','REVIEW_REQUIRED') "
                "ORDER BY id"
            ):
                print(f"#{row[0]} | {row[1]} | Poly={row[2]} | SX={row[3]} | {row[4]}")
        elif args.flag_exception is not None:
            flag_exception(conn, args.flag_exception, args.reason or "")
            print(f"Operação #{args.flag_exception} bloqueada para revisão")
        else:
            print(paper_summary(conn))
    finally:
        conn.close()


if __name__ == "__main__":
    cli()
