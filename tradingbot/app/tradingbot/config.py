"""Konfiguration aus YAML-Datei plus Umgebungsvariablen (Secrets nur per .env)."""
from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass
class RiskConfig:
    start_budget: float = 300.0           # Guthaben, mit dem der Bot startet (USD)
    reinvest_profits: bool = True         # realisierte Gewinne dürfen wieder eingesetzt werden
    max_position_pct: float = 0.20        # max. Anteil des Bot-Kapitals pro Aktie
    max_positions: int = 4
    min_cash_reserve_pct: float = 0.10    # immer so viel Cash zurückhalten
    stop_loss_pct: float = 0.05
    take_profit_pct: float = 0.12
    trailing_stop_pct: float = 0.06       # Verkauf, wenn Kurs so weit vom Hoch seit Kauf fällt
    daily_loss_limit_pct: float = 0.03    # Not-Aus für den Tag
    max_drawdown_pct: float = 0.25        # Not-Aus dauerhaft (manuell zurücksetzen)
    min_order_value: float = 10.0
    top_up_min_gap_pct: float = 0.25     # Nachkauf erst, wenn Position so weit unter Zielgröße liegt
    rebuy_cooldown_days: int = 2          # nach Verkauf diese Aktie so lange nicht wieder kaufen
    monthly_deposit: float = 0.0          # Einzahlung pro Monat (USD), erhöht das Kapital des Bots
    extra_deposits: float = 0.0           # Sonderzahlungen insgesamt (USD), neuer Teil wird einmal gebucht
    broker_stops: bool = True             # Stop-Order zusätzlich beim Broker hinterlegen


@dataclass
class StrategyConfig:
    sma_fast: int = 10
    sma_slow: int = 30
    trend_weight: float = 0.6
    news_weight: float = 0.4
    buy_threshold: float = 0.35
    sell_threshold: float = -0.25
    panic_news_threshold: float = -0.6    # sehr schlechte Nachricht -> sofort verkaufen
    panic_needs_confirmation: bool = False  # nur verkaufen, wenn die Nachrichtenlage insgesamt schlecht ist ...
    panic_confirm_score: float = -0.3     # ... (Durchschnitt der Nachrichten) ...
    panic_severe_threshold: float = -0.85  # ... oder die Nachricht wirklich verheerend ist
    news_lookback_hours: int = 24
    news_half_life_hours: float = 6.0
    market_news_weight: float = 0.3       # Einfluss allgemeiner Weltnachrichten
    rotation: bool = False                # Momentum-Rotation statt Trend-Signal (Profil "momentum")
    rotation_top_n: int = 4               # so viele der stärksten Aktien halten
    rotation_lookback: int = 252          # Rendite über ca. 12 Monate ...
    rotation_skip: int = 21               # ... ohne den letzten Monat


@dataclass
class NewsConfig:
    use_alpaca_news: bool = True
    rss_feeds: list[str] = field(default_factory=list)
    sentiment_engine: str = "lexicon"     # "lexicon" oder "claude"
    claude_model: str = "claude-haiku-5-5"
    max_alpaca_news: int = 500            # pro Abruf (Alpaca liefert seitenweise zu je 50)
    related_weight: float = 0.5           # Lexikon: Nachricht über Partnerfirma zählt halb
    earnings_guard_days: int = 2          # so viele Tage vor Quartalszahlen keine neuen Käufe
    sec_user_agent: str = ""              # Name und E-Mail für die SEC; leer = keine SEC-Meldungen


DEFAULT_RELATED: dict[str, list[str]] = {
    "AAPL": ["TSM", "QCOM", "AVGO", "SWKS", "GOOGL"],
    "MSFT": ["NVDA", "AMD", "ORCL", "CRM"],
    "NVDA": ["TSM", "ASML", "MU", "AMD", "SMCI"],
    "AMZN": ["WMT", "UPS", "FDX", "SHOP"],
    "GOOGL": ["META", "MSFT", "TSM"],
    "META": ["GOOGL", "SNAP", "PINS"],
    "JPM": ["BAC", "C", "WFC", "GS"],
    "V": ["MA", "PYPL", "AXP"],
    "KO": ["PEP", "KDP"],
    "JNJ": ["PFE", "MRK", "ABBV"],
    "AMD": ["NVDA", "INTC", "TSM"], "AVGO": ["TSM", "AAPL"], "TSLA": ["RIVN", "GM", "F"], "NFLX": ["DIS", "WBD"],
    "ORCL": ["MSFT", "CRM"], "CRM": ["NOW", "ORCL"], "COST": ["WMT", "TGT"], "WMT": ["COST", "TGT", "AMZN"],
    "XOM": ["CVX", "COP"], "UNH": ["CVS", "CI", "HUM"], "MA": ["V", "PYPL", "AXP"], "HD": ["LOW"],
    "PG": ["CL", "KMB"], "LLY": ["NVO", "PFE"], "BAC": ["JPM", "C", "WFC"], "PLTR": ["SNOW"],
    "UBER": ["LYFT", "DASH"], "MU": ["NVDA", "WDC"], "QCOM": ["AAPL", "ARM"], "ADBE": ["CRM", "FIG"],
    "INTC": ["AMD", "TSM"], "PYPL": ["SQ", "V", "MA"], "PEP": ["KO", "KDP"], "CSCO": ["ANET"], "DIS": ["NFLX", "CMCSA"],
}

# Feste Liste für das Profil "momentum_breit": die 10 Grundwerte plus 25 weitere große US-Aktien
BROAD_WATCHLIST: list[str] = [
    "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "JPM", "V", "KO", "JNJ",
    "AMD", "AVGO", "TSLA", "NFLX", "ORCL", "CRM", "COST", "WMT", "XOM", "UNH", "MA", "HD", "PG", "LLY", "BAC",
    "PLTR", "UBER", "MU", "QCOM", "ADBE", "INTC", "PYPL", "PEP", "CSCO", "DIS",
]
BROAD_ALIASES: dict[str, list[str]] = {
    "AAPL": ["Apple", "iPhone"], "MSFT": ["Microsoft"], "NVDA": ["Nvidia"], "AMZN": ["Amazon"],
    "GOOGL": ["Google", "Alphabet"], "META": ["Meta", "Facebook", "Instagram"], "JPM": ["JPMorgan"], "V": ["Visa"],
    "KO": ["Coca-Cola"], "JNJ": ["Johnson & Johnson"], "AMD": ["Advanced Micro Devices"], "AVGO": ["Broadcom"],
    "TSLA": ["Tesla"], "NFLX": ["Netflix"], "ORCL": ["Oracle"], "CRM": ["Salesforce"], "COST": ["Costco"],
    "WMT": ["Walmart"], "XOM": ["Exxon", "ExxonMobil"], "UNH": ["UnitedHealth"], "MA": ["Mastercard"],
    "HD": ["Home Depot"], "PG": ["Procter & Gamble"], "LLY": ["Eli Lilly"], "BAC": ["Bank of America"],
    "PLTR": ["Palantir"], "UBER": ["Uber"], "MU": ["Micron"], "QCOM": ["Qualcomm"], "ADBE": ["Adobe"],
    "INTC": ["Intel"], "PYPL": ["PayPal"], "PEP": ["PepsiCo", "Pepsi"], "CSCO": ["Cisco"], "DIS": ["Disney"],
}


@dataclass
class Config:
    mode: str = "paper"                   # "paper", "live" oder "sim"
    interval_minutes: int = 15
    watchlist: list[str] = field(default_factory=lambda: ["AAPL", "MSFT", "NVDA", "AMZN", "GOOGL"])
    aliases: dict[str, list[str]] = field(default_factory=dict)
    # Zulieferer, Kunden, Konkurrenten: deren Nachrichten werden mitgeholt und für die Aktie mitbewertet
    related: dict[str, list[str]] = field(default_factory=lambda: dict(DEFAULT_RELATED))
    db_path: str = "data/tradingbot.db"
    benchmark: str = "URTH"               # Vergleich: einfach einen MSCI-World-ETF halten
    risk: RiskConfig = field(default_factory=RiskConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    news: NewsConfig = field(default_factory=NewsConfig)

    # Secrets kommen ausschließlich aus der Umgebung
    @property
    def alpaca_key(self) -> str | None:
        return os.getenv("ALPACA_API_KEY")

    @property
    def alpaca_secret(self) -> str | None:
        return os.getenv("ALPACA_SECRET_KEY")

    @property
    def live_confirmed(self) -> bool:
        return os.getenv("CONFIRM_LIVE_TRADING", "").lower() == "ja-ich-kenne-das-risiko"


def _merge(dc, data: dict):
    for key, value in (data or {}).items():
        if not hasattr(dc, key):
            raise ValueError(f"Unbekannter Konfigurationsschlüssel: {key}")
        current = getattr(dc, key)
        if hasattr(current, "__dataclass_fields__"):
            _merge(current, value)
        else:
            setattr(dc, key, value)
    return dc


def load_env_file(path: str | Path = ".env") -> None:
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


# Fertige Strategie-Profile (Add-on-Option "Strategie"). Getestet im Backtest, siehe backtest.VARIANTS.
_TREND_STRATEGY = {"sma_fast": 50, "sma_slow": 200, "sell_threshold": -0.1, "panic_needs_confirmation": True}
_TREND_STOPS = {"stop_loss_pct": 0.15, "trailing_stop_pct": 0.15, "take_profit_pct": 10.0}
PROFILES: dict[str, dict] = {
    "standard": {},
    "trendfolger": {"strategy": _TREND_STRATEGY,
                    "risk": {**_TREND_STOPS, "max_positions": 4, "max_position_pct": 0.20, "min_cash_reserve_pct": 0.10,
                             "daily_loss_limit_pct": 0.03, "max_drawdown_pct": 0.25}},
    # alles investiert, 4 Positionen à 25 % (bis 0.7.9: 3 à 34 %), Not-Aus erst bei 50 % Rückgang
    "aggressiv": {"strategy": _TREND_STRATEGY,
                  "risk": {**_TREND_STOPS, "max_positions": 4, "max_position_pct": 0.25, "min_cash_reserve_pct": 0.0,
                           "daily_loss_limit_pct": 0.10, "max_drawdown_pct": 0.50}},
    # Momentum-Rotation: monatlich die 4 Aktien mit der besten 12-Monats-Rendite (ohne letzten Monat), je 25 %.
    # Keine Stops (im Backtest besser), Notbremse bleiben SEC-Meldungen, sehr schlechte Nachrichten und Not-Aus.
    "momentum": {"strategy": {**_TREND_STRATEGY, "rotation": True, "rotation_top_n": 4},
                 "risk": {"stop_loss_pct": 1.0, "trailing_stop_pct": 1.0, "take_profit_pct": 100.0,
                          "broker_stops": False, "max_positions": 4, "max_position_pct": 0.25,
                          "min_cash_reserve_pct": 0.0, "daily_loss_limit_pct": 0.10, "max_drawdown_pct": 0.50}},
}
# Wie momentum, aber breiter gestreut: Top 10 aus 35 Aktien, je 10 %. Die Liste ist Teil des Profils.
PROFILES["momentum_breit"] = {
    "watchlist": BROAD_WATCHLIST,
    "strategy": {**PROFILES["momentum"]["strategy"], "rotation_top_n": 10},
    "risk": {**PROFILES["momentum"]["risk"], "max_positions": 10, "max_position_pct": 0.10},
}


def load_config(path: str | Path | None = None) -> Config:
    cfg = Config()
    if path and Path(path).exists():
        _merge(cfg, yaml.safe_load(Path(path).read_text()) or {})
    # Umgebungsvariablen haben Vorrang (z.B. aus der Home-Assistant-Add-on-Oberfläche)
    if profile := os.getenv("TRADINGBOT_PROFILE"):
        if profile not in PROFILES:
            raise ValueError(f"Strategie muss eine von {', '.join(PROFILES)} sein")
        _merge(cfg, copy.deepcopy(PROFILES[profile]))
        for sym, names in BROAD_ALIASES.items():  # eigene Namen aus der Konfiguration haben Vorrang
            if sym in cfg.watchlist:
                cfg.aliases.setdefault(sym, list(names))
    if os.getenv("TRADINGBOT_MODE"):
        cfg.mode = os.environ["TRADINGBOT_MODE"]
    if os.getenv("TRADINGBOT_START_BUDGET"):
        cfg.risk.start_budget = float(os.environ["TRADINGBOT_START_BUDGET"])
    if os.getenv("TRADINGBOT_MONTHLY_DEPOSIT"):
        cfg.risk.monthly_deposit = float(os.environ["TRADINGBOT_MONTHLY_DEPOSIT"])
    if os.getenv("TRADINGBOT_EXTRA_DEPOSIT"):
        cfg.risk.extra_deposits = float(os.environ["TRADINGBOT_EXTRA_DEPOSIT"])
    if os.getenv("TRADINGBOT_SEC_USER_AGENT"):
        cfg.news.sec_user_agent = os.environ["TRADINGBOT_SEC_USER_AGENT"]
    if os.getenv("TRADINGBOT_DB_PATH"):
        cfg.db_path = os.environ["TRADINGBOT_DB_PATH"]
    if os.getenv("ANTHROPIC_API_KEY") and os.getenv("TRADINGBOT_SENTIMENT"):
        cfg.news.sentiment_engine = os.environ["TRADINGBOT_SENTIMENT"]
    if cfg.mode not in ("paper", "live", "sim"):
        raise ValueError("mode muss 'paper', 'live' oder 'sim' sein")
    if cfg.mode == "live" and not cfg.live_confirmed:
        raise SystemExit(
            "Live-Modus verweigert: setze CONFIRM_LIVE_TRADING=ja-ich-kenne-das-risiko in .env, "
            "wenn du wirklich mit echtem Geld handeln willst."
        )
    return cfg
