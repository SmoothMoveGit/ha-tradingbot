"""Kommandozeile: python -m tradingbot [run|once|status|sim|reset-halt]"""
from __future__ import annotations

import argparse
import logging
import socket
import sys

from .broker import make_broker
from .config import load_config, load_env_file
from .storage import Storage


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="tradingbot", description="Autonomer Aktien-Tradingbot")
    p.add_argument("command", choices=["run", "once", "status", "sim", "backtest", "reset-halt", "daytrade"])
    p.add_argument("-c", "--config", default="config.yaml")
    p.add_argument("--days", type=int, default=90, help="Tage für 'sim'")
    p.add_argument("--years", type=float, default=3, help="Jahre für 'backtest'")
    p.add_argument("--variants", action="store_true", help="'backtest': mehrere Einstellungen vergleichen")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    socket.setdefaulttimeout(30)  # RSS-Abruf hat sonst kein Zeitlimit und könnte den Bot anhalten
    load_env_file()
    cfg = load_config(args.config)

    if args.command == "status":
        return status(cfg)
    if args.command == "reset-halt":
        from .risk import RiskManager
        RiskManager(cfg, Storage(cfg.db_path)).reset_halt()
        print("Not-Aus zurückgesetzt.")
        return 0
    if args.command == "sim":
        return simulate(cfg, args.days)
    if args.command == "backtest":
        return backtest(cfg, args.years, args.variants)
    if args.command == "daytrade":
        return daytrade(cfg)

    from .bot import TradingBot
    if cfg.mode == "live":
        logging.warning("ACHTUNG: LIVE-MODUS MIT ECHTEM GELD")
    from .homeassistant import HomeAssistantReporter
    bot = TradingBot(cfg, make_broker(cfg), reporter=HomeAssistantReporter.from_env())
    if args.command == "once":
        bot.run_cycle()
    else:
        bot.run_forever()
    return 0


def status(cfg) -> int:
    from .risk import RiskManager
    st = Storage(cfg.db_path)
    risk = RiskManager(cfg, st)
    print(f"Modus: {cfg.mode} | Startbudget: {cfg.risk.start_budget:.2f} | Kapital jetzt: {risk.bot_capital():.2f}")
    print(f"Realisierter Gewinn/Verlust: {st.realized_pnl():+.2f} | Not-Aus aktiv: {'ja' if risk.halted else 'nein'}")
    print("Offene Positionen (Einstand):", st.all_meta() or "keine")
    print("\nLetzte Trades:")
    for t, sym, side, qty, price, pnl, reason in st.recent_trades():
        print(f"  {t[:16]} {side:4} {sym:6} {qty:9.4f} @ {price:8.2f}  G/V {pnl:+8.2f}  {reason}")
    print("\nLetzte Nachrichten:")
    for t, sym, score, headline in st.recent_news():
        print(f"  {t[:16]} {sym:8} {score:+.2f}  {headline[:90]}")
    return 0


def backtest(cfg, years: float, variants: bool = False) -> int:
    """Regeln gegen echte Alpaca-Tageskurse der letzten Jahre testen."""
    import copy
    from datetime import datetime, timedelta, timezone

    from .config import BROAD_WATCHLIST, PROFILES, _merge
    from .backtest import (WARMUP_DAYS, compare_watchlists, format_result, format_variants, run_backtest,
                           run_variants, watchlist_sets)
    from .broker.alpaca import AlpacaBroker
    broker = AlpacaBroker(cfg.alpaca_key, cfg.alpaca_secret, paper=True)
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=int(365 * years))
    symbols = list(dict.fromkeys(cfg.watchlist + ([cfg.benchmark] if cfg.benchmark else [])))
    logging.getLogger(__name__).info("Backtest: lade Tageskurse für %d Werte seit %s", len(symbols), start.date())
    bars = broker.history(symbols, start - timedelta(days=WARMUP_DAYS * 1.5))
    out = logging.getLogger("tradingbot.backtest")
    for line in format_result(run_backtest(cfg, bars, start.date())):
        out.info(line)
    if variants:
        if cfg.watchlist == BROAD_WATCHLIST:  # Vergleiche weiter auf den 10 Grundwerten, "breit" steht daneben
            cfg = _merge(copy.deepcopy(cfg), {**copy.deepcopy(PROFILES["momentum"]), "watchlist": BROAD_WATCHLIST[:10]})
        cut = (end - timedelta(days=365)).date()
        for line in format_variants(run_variants(cfg, bars, start.date(), cut, end.date())):
            out.info(line)
        try:  # größere Watchlist zum Vergleich, der Live-Bot handelt weiter mit seiner eigenen
            extra = [s for _, wl in watchlist_sets(cfg.watchlist) for s in wl if s not in bars]
            bars.update(broker.history(list(dict.fromkeys(extra)), start - timedelta(days=WARMUP_DAYS * 1.5)))
            for line in compare_watchlists(cfg, bars, start.date(), cut, end.date()):
                out.info(line)
        except Exception:
            logging.getLogger(__name__).exception("Watchlist-Vergleich fehlgeschlagen")
        try:  # Momentum-Rotation braucht 12 Monate Vorlauf, daher eigene, längere Kurshistorie
            from .momentum import compare_momentum
            sets = watchlist_sets(cfg.watchlist)
            syms = list(dict.fromkeys([s for _, wl in sets for s in wl] + ["SPY", cfg.benchmark]))
            long_bars = broker.history([s for s in syms if s], start - timedelta(days=420))
            for line in compare_momentum(cfg, long_bars, start.date(), cut, end.date(), sets):
                out.info(line)
        except Exception:
            logging.getLogger(__name__).exception("Momentum-Vergleich fehlgeschlagen")
        try:  # über 10 Jahre mit Crash 2020 und Bärenmarkt 2022, statt nur die letzten 3 guten Jahre
            from alpaca.data.enums import DataFeed

            from .momentum import long_term
            bars.clear()
            sip = broker.history([s for s in syms if s], datetime(2016, 1, 1, tzinfo=timezone.utc), feed=DataFeed.SIP)
            for line in long_term(sip, sets[0][1], sets[-2][1], cfg.benchmark):
                out.info(line)
        except Exception:
            logging.getLogger(__name__).exception("Langzeit-Vergleich fehlgeschlagen")
    return 0


def rsi_buckets(trades) -> str:
    """Ergebnis der Backtest-Trades nach RSI beim Kauf (aus dem Kaufgrund 'Pullback RSI 67, ...')."""
    import re
    open_rsi: dict[str, float] = {}
    buckets: dict[str, list[float]] = {}
    for _t, sym, side, _price, pnl, reason in trades:
        if side == "buy":
            m = re.search(r"RSI (\d+)", reason or "")
            if m:
                open_rsi[sym] = float(m.group(1))
        elif sym in open_rsi:
            rsi = open_rsi.pop(sym)
            key = "<60" if rsi < 60 else "60-65" if rsi < 65 else "65-70" if rsi < 70 else "70-72" if rsi < 72 else "72-75"
            buckets.setdefault(key, []).append(pnl or 0.0)
    order = ["<60", "60-65", "65-70", "70-72", "72-75"]
    return ", ".join(f"RSI {k}: {len(buckets[k])} Trades {sum(buckets[k]):+.2f} $ "
                     f"({sum(1 for p in buckets[k] if p > 0)} Gewinner)" for k in order if k in buckets)


def daytrade(cfg) -> int:
    """Zweiter Bot (nur Spielgeld): erst Backtest der letzten Wochen, dann Daytrading."""
    from .broker.alpaca import AlpacaBroker
    import threading
    from .daytrader import (DAY_BASE, EXTRA_SYMBOLS, LOOSE, MORE_SYMBOLS, TEST_SYMBOLS_60,
                            DayTrader, backtest as day_backtest, config_from_env)
    from .earnings import EarningsCalendar
    from .homeassistant import HomeAssistantReporter
    # Seit 0.8.6: gelockertes Regelwerk auf 40 Werten, Ziel 1,5R, Einstand-Stop ab 1R, keine Käufe in den letzten
    # 150 min (40-Tage-Vergleich vom 09.11.: +2,5 % bei 76 Trades statt +2,1 % bei 89; späte Käufe verloren live),
    # seit 0.8.7 bis zu 5 Trades pro Tag (im Test gleiches Ergebnis, Michi wünscht mehr Spielraum),
    # seit 0.8.14 60 statt 40 Werte (Vergleich 13.11.: 60 Werte +3,9 %/95 Trades, 40 Werte +3,1 %/81,
    # 100 Werte nur +2,0 %; Michis Wahl per Entscheidungskarte)
    wide = list(dict.fromkeys(DAY_BASE + EXTRA_SYMBOLS))
    wider = list(dict.fromkeys(wide + MORE_SYMBOLS))
    w60 = list(dict.fromkeys(wider + TEST_SYMBOLS_60))
    exit_b = {"reward_risk": 1.5, "breakeven_r": 1.0, "no_entry_last_min": 150, "max_trades_per_day": 5}
    dcfg = config_from_env(w60, **LOOSE, **exit_b)
    broker = AlpacaBroker(cfg.alpaca_key, cfg.alpaca_secret, paper=True)  # Daytrader nie mit echtem Geld
    log = logging.getLogger("tradingbot.daytrader")
    def compare() -> None:
        try:
            bars = broker.intraday_bars(w60, days=90)  # ~60 Handelstage: 40 Testtage + Vorlauf für den 20-Tage-Schnitt
            log.info("DAYTRADER-DATEN %d von %d Werten mit Kursdaten", sum(1 for s in w60 if bars.get(s)), len(w60))
            base = {**LOOSE, "watchlist": w60, **exit_b}
            # 0.8.14: aktiv 60 Werte, zum Vergleich die 40 Werte bis 0.8.13 (wöchentlich prüfen)
            # 0.8.19/0.8.20: Live lief schwächer als der Backtest. Gleicher Zeitraum wie live (ab 24.11.) mit
            # Kapital 1330 $ und jedem einzelnen Trade im Log, damit man Live und Backtest Trade für Trade
            # vergleichen kann (andere Signale oder gleiche Signale mit schlechterem Ausgang?)
            from datetime import date as _date
            try:
                lp = config_from_env(w60, **{k: v for k, v in base.items() if k != "watchlist"})
                lp.start_budget = 1330.0
                r = day_backtest(lp, {s: bars.get(s, []) for s in w60}, from_date=_date(2026, 11, 24))
                log.info("DAYTRADER-LIVEZEIT Backtest ab 24.11., %d Handelstage: %.2f $ -> %.2f $ (%+.2f $), %d Trades, "
                         "%.0f%% Gewinner, Ausstiege %s", r["days"], r["start"], r["end"], r["end"] - r["start"],
                         r["trades"], r["win_rate"] * 100, ", ".join(f"{k} {v}" for k, v in r["exits"].items()))
                for t, sym, side, price, pnl, reason in r["log"]:
                    log.info("DAYTRADER-BTTRADE %s %s %s %.2f %+.2f %s", t[:16], sym, side, price, pnl or 0.0,
                             (reason or "")[:60])
            except Exception as e:
                log.warning("Livezeit-Backtest fehlgeschlagen: %s", e)
            # 0.8.20: Backtest rechnet Stops jetzt wie echte Stop-Orders (Kerzentief) und kennt verkürzte
            # Handelstage. Zum Vergleich die alte Rechnung (Stop erst beim Schlusskurs, Schluss immer 16 Uhr).
            # 0.8.22: Live-Stops kamen oft bei Käufen mit RSI 72-75. Vergleich der RSI-Obergrenze (aktiv 75).
            variants = [
                (f"aktiv: {len(w60)} Werte, RSI bis 75", base),
                ("RSI bis 72", {**base, "rsi_max": 72.0}),
                ("RSI bis 70", {**base, "rsi_max": 70.0}),
            ]
            for name, over in variants:
                over = dict(over)
                c = config_from_env(over.pop("watchlist", cfg.watchlist), **over)
                r = day_backtest(c, {s: bars.get(s, []) for s in c.watchlist}, test_days=40)
                log.info("DAYTRADER-BACKTEST %s, %d Handelstage: %.2f $ -> %.2f $ (%+.1f%%), %d Trades, %.0f%% Gewinner, "
                         "Schnitt Gewinn %+.2f $ / Verlust %+.2f $", name, r["days"], r["start"], r["end"],
                         (r["end"] / r["start"] - 1) * 100, r["trades"], r["win_rate"] * 100, r["avg_win"], r["avg_loss"])
                log.info("DAYTRADER-AUSSTIEGE %s: %s", name, ", ".join(f"{k} {v}" for k, v in r["exits"].items()))
                log.info("DAYTRADER-RSI %s: %s", name, rsi_buckets(r.get("log", [])))
                if r["stats"]:
                    log.info("DAYTRADER-FILTER %s: %s", name,
                             ", ".join(f"{k} {v}" for k, v in sorted(r["stats"].items(), key=lambda kv: -kv[1])))
        except Exception as e:
            log.warning("Daytrader-Backtest fehlgeschlagen: %s", e)

    # Vergleich im Hintergrund, damit der Daytrader sofort handelt (dauert auf dem Pi einige Minuten)
    threading.Thread(target=compare, name="daytrader-backtest", daemon=True).start()
    storage = Storage(cfg.db_path)
    from . import sec as secmod
    ua = cfg.news.sec_user_agent
    filings = secmod.SecFilings(ua, storage) if secmod.valid_user_agent(ua) else None
    DayTrader(dcfg, broker, storage, HomeAssistantReporter.from_env(), EarningsCalendar(storage), filings).run_forever()
    return 0


def simulate(cfg, days: int) -> int:
    """Trockenlauf ohne Internet mit simulierten Kursen."""
    from .bot import TradingBot
    from .broker.sim import SimBroker
    cfg.news.use_alpaca_news = False
    cfg.news.rss_feeds = []
    broker = SimBroker(cfg.risk.start_budget, cfg.watchlist)
    bot = TradingBot(cfg, broker, Storage(":memory:"))
    logging.getLogger("tradingbot.bot").setLevel(logging.WARNING)
    from datetime import date, timedelta
    day = date.today()
    for i in range(days):
        broker.step(1)
        bot.run_cycle(today=day + timedelta(days=i))
    acct = broker.account()
    print(f"Simulation über {days} Tage: Startbudget {cfg.risk.start_budget:.2f} -> Depotwert {acct.equity:.2f} "
          f"({acct.equity / cfg.risk.start_budget - 1:+.1%}), {len(bot.storage.recent_trades(10_000))} Trades")
    print("Hinweis: Zufallskurse, sagt nichts über echte Gewinne aus.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
