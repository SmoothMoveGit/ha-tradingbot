from datetime import date, datetime, timedelta, timezone

import pytest

from tradingbot.bot import TradingBot
from tradingbot.broker.sim import SimBroker
from tradingbot.config import Config, load_config
from tradingbot.risk import RiskManager
from tradingbot.sentiment import lexicon_score
from tradingbot.storage import Storage


def make_bot(symbols=("AAA",), budget=1000.0):
    cfg = Config(watchlist=list(symbols))
    cfg.news.use_alpaca_news = False
    cfg.risk.start_budget = budget
    broker = SimBroker(budget, list(symbols))
    for s in symbols:  # klarer Aufwärtstrend
        for i in range(40):
            broker.set_price(s, 100 + i)
    return TradingBot(cfg, broker, Storage(":memory:")), broker


def add_news(bot, symbol, headline, hours_ago=0.5):
    item = {"id": headline, "time": datetime.now(timezone.utc) - timedelta(hours=hours_ago), "headline": headline}
    bot.storage.add_news(item, symbol, lexicon_score(headline))


def test_sentiment_direction():
    assert lexicon_score("Apple beats estimates, shares surge") > 0.5
    assert lexicon_score("Bank files for bankruptcy amid fraud probe") < -0.5
    assert lexicon_score("Markets open") == 0


def test_buys_in_uptrend_and_respects_position_size():
    bot, broker = make_bot()
    bot.run_cycle()
    assert "AAA" in broker.holdings
    cost = bot.storage.all_meta()["AAA"]
    assert cost == pytest.approx(1000 * bot.cfg.risk.max_position_pct)


def test_stop_loss_sells():
    bot, broker = make_bot()
    bot.run_cycle()
    broker.set_price("AAA", broker.last_price("AAA") * 0.9)
    bot.run_cycle()
    assert "AAA" not in broker.holdings
    assert bot.storage.realized_pnl() < 0
    assert "Stop-Loss" in bot.storage.recent_trades(1)[0][6]


def test_panic_news_blocks_buy_and_forces_sell():
    bot, broker = make_bot()
    add_news(bot, "AAA", "AAA plunges after fraud investigation and bankruptcy warning")
    bot.run_cycle()
    assert "AAA" not in broker.holdings

    bot2, broker2 = make_bot()
    bot2.run_cycle()
    add_news(bot2, "AAA", "AAA plunges after fraud investigation and bankruptcy warning")
    bot2.run_cycle()
    assert "AAA" not in broker2.holdings


def test_profits_are_reinvested():
    bot, _ = make_bot()
    bot.storage.record_trade("AAA", "sell", 1, 1, "test", pnl=200)
    assert bot.risk.bot_capital() == 1200
    bot.cfg.risk.reinvest_profits = False
    assert bot.risk.bot_capital() == 1000


def test_budget_never_exceeds_cash():
    bot, broker = make_bot(symbols=("A", "B", "C", "D", "E", "F", "G"), budget=1000)
    bot.run_cycle()
    assert broker.cash >= 0
    invested = sum(bot.storage.all_meta().values())
    assert invested <= 1000 * (1 - bot.cfg.risk.min_cash_reserve_pct) + 1e-6
    assert len(broker.holdings) <= bot.cfg.risk.max_positions


def test_daily_loss_and_drawdown_limits():
    cfg = Config()
    risk = RiskManager(cfg, Storage(":memory:"))
    d = date(2026, 1, 5)
    assert risk.check_limits(1000, d) is None
    assert risk.check_limits(960, d) == "day"
    assert risk.check_limits(960, d + timedelta(days=1)) is None
    assert risk.check_limits(700, d + timedelta(days=2)) == "stop"
    assert risk.halted


def test_day_change_starts_from_last_close():
    cfg = Config()
    risk = RiskManager(cfg, Storage(":memory:"))
    d = date(2026, 11, 3)
    risk.check_limits(1100, d)
    risk.remember_close(1090)  # Schluss gestern
    risk.check_limits(1104, d + timedelta(days=1))
    assert float(risk.storage.get("day_start_value")) == 1090
    st = Storage(":memory:")
    st.record_equity(1131.65, 1096.73, 100000)  # nur Verlauf, kein gemerkter Schluss
    r2 = RiskManager(cfg, st)
    cfg.risk.start_budget = 1096.73
    r2.check_limits(1140, d)
    assert float(st.get("day_start_value")) == pytest.approx(1131.65)


def test_live_mode_requires_confirmation(tmp_path, monkeypatch):
    monkeypatch.delenv("CONFIRM_LIVE_TRADING", raising=False)
    f = tmp_path / "c.yaml"
    f.write_text("mode: live\n")
    with pytest.raises(SystemExit):
        load_config(f)
    monkeypatch.setenv("CONFIRM_LIVE_TRADING", "ja-ich-kenne-das-risiko")
    assert load_config(f).mode == "live"


def test_ignores_positions_not_opened_by_bot():
    bot, broker = make_bot()
    broker.holdings["MANUAL"] = (1.0, 50.0)
    broker.history["MANUAL"] = broker.history["AAA"][:]
    broker.set_price("MANUAL", 1.0)  # -98 %, Bot darf trotzdem nicht verkaufen
    bot.run_cycle()
    assert "MANUAL" in broker.holdings


class FakeReporter:
    def __init__(self):
        self.published, self.notes = [], []

    def publish(self, status):
        self.published.append(status)

    def notify(self, title, message):
        self.notes.append(title)


def test_reports_status_and_trades():
    bot, _ = make_bot()
    bot.reporter = FakeReporter()
    bot.run_cycle()
    s = bot.reporter.published[-1]
    assert s["positions"] == ["AAA"] and s["status"] == "handelt" and not s["halted"]
    assert any("gekauft" in n for n in bot.reporter.notes)
    assert s["positions_detail"][0]["symbol"] == "AAA" and s["trade_count"] == 1
    assert s["trades"][0]["art"] == "Kauf" and "AAA" in s["signals"]
    assert s["cash"] == pytest.approx(s["capital"] - s["invested"])


def test_homeassistant_reporter_dashboard_sensors(monkeypatch):
    import json
    from tradingbot import homeassistant as ha
    bot, _ = make_bot()
    bot.reporter = FakeReporter()
    bot.run_cycle()
    calls = []

    class Resp:
        def close(self):
            pass

    monkeypatch.setattr(ha.urllib.request, "urlopen", lambda req, timeout: calls.append(req) or Resp())
    ha.HomeAssistantReporter("http://x/api", "tok").publish(bot.reporter.published[-1])
    states = {c.full_url.rsplit("/", 1)[-1]: json.loads(c.data) for c in calls}
    for e in ("unrealisiert", "bargeld", "rendite", "heute", "drawdown", "marktstimmung", "trades"):
        assert f"sensor.tradingbot_{e}" in states
    assert states["sensor.tradingbot_positionen"]["attributes"]["details"][0]["symbol"] == "AAA"
    assert len(json.dumps(states["sensor.tradingbot_marktstimmung"])) < 16000


def test_env_overrides(monkeypatch):
    monkeypatch.setenv("TRADINGBOT_MODE", "sim")
    monkeypatch.setenv("TRADINGBOT_START_BUDGET", "250")
    cfg = load_config(None)
    assert cfg.mode == "sim" and cfg.risk.start_budget == 250


def test_homeassistant_reporter_requests(monkeypatch):
    import json
    from tradingbot import homeassistant as ha
    calls = []

    class Resp:
        def close(self):
            pass

    monkeypatch.setattr(ha.urllib.request, "urlopen", lambda req, timeout: calls.append(req) or Resp())
    r = ha.HomeAssistantReporter("http://supervisor/core/api", "tok", "notify.mobile_app_handy")
    r.publish({"value": 301.5, "capital": 300, "realized_pnl": 0, "positions": ["AAPL"], "status": "handelt",
               "mode": "paper", "halted": False})
    r.notify("Titel", "Text")
    urls = [c.full_url for c in calls]
    assert "http://supervisor/core/api/states/sensor.tradingbot_wert" in urls
    assert urls[-1] == "http://supervisor/core/api/services/notify/mobile_app_handy"
    assert json.loads(calls[0].data)["state"] == 301.5
    assert calls[0].headers["Authorization"] == "Bearer tok"


def test_addon_reads_options(tmp_path, monkeypatch):
    import json
    from tradingbot import addon
    opts = tmp_path / "options.json"
    opts.write_text(json.dumps({"alpaca_api_key": "k", "alpaca_secret_key": "s", "mode": "paper",
                                "start_budget": 250, "live_confirmation": "nein"}))
    monkeypatch.setattr(addon, "OPTIONS", opts)
    monkeypatch.setattr(addon, "CONFIG", tmp_path / "cfg" / "config.yaml")
    for k in ("CONFIRM_LIVE_TRADING", "ALPACA_API_KEY", "TRADINGBOT_START_BUDGET"):
        monkeypatch.delenv(k, raising=False)
    calls = []
    import tradingbot.__main__ as cli
    monkeypatch.setattr(cli, "main", lambda argv: calls.append(argv[0]) or 0)
    addon.main()
    addon.main()  # zweiter Start: Backtest nur einmal pro Version
    import os
    assert os.environ["ALPACA_API_KEY"] == "k" and os.environ["TRADINGBOT_START_BUDGET"] == "250"
    assert "CONFIRM_LIVE_TRADING" not in os.environ
    assert (tmp_path / "cfg" / "config.yaml").exists()
    assert calls == ["backtest", "run", "run"]


def test_backtest_on_history():
    import math
    from datetime import datetime, timedelta, timezone
    from tradingbot.backtest import format_result, run_backtest
    from tradingbot.broker.base import Bar
    t0 = datetime(2023, 1, 2, tzinfo=timezone.utc)

    def series(f):
        return [Bar(t0 + timedelta(days=i), f(i), f(i), f(i), f(i), 1e6) for i in range(300)]

    bars = {
        "UP": series(lambda i: 100 * math.exp(0.004 * i)),
        "DOWN": series(lambda i: 100 * math.exp(-0.004 * i)),
        "URTH": series(lambda i: 400 * math.exp(0.001 * i)),
    }
    cfg = Config(watchlist=["UP", "DOWN"])
    cfg.risk.start_budget = 300
    r = run_backtest(cfg, bars)
    assert r["final"] > 300 and r["trades"] >= 1 and r["max_drawdown_pct"] < 0.1
    assert abs(r["benchmark_return_pct"] - (math.exp(0.001 * (299 - 35)) - 1)) < 1e-6
    assert "Vergleich URTH" in format_result(r)[-1]


def test_historical_broker_has_no_lookahead():
    from datetime import date, datetime, timezone
    from tradingbot.backtest import HistoricalBroker
    from tradingbot.broker.base import Bar
    bars = {"A": [Bar(datetime(2024, 1, d, tzinfo=timezone.utc), d, d, d, d, 1) for d in range(1, 11)]}
    b = HistoricalBroker(100, bars)
    b.set_date(date(2024, 1, 5))
    assert b.last_price("A") == 5 and len(b.daily_bars("A", 100)) == 5


def test_benchmark_and_broker_stop():
    bot, broker = make_bot(symbols=("AAA", "URTH"))
    stops = []
    broker.ensure_stop = lambda sym, qty, price: stops.append((sym, round(price, 2)))
    bot.reporter = FakeReporter()
    bot.run_cycle()
    s = bot.reporter.published[-1]
    assert s["benchmark_value"] == pytest.approx(bot.cfg.risk.start_budget)
    assert stops and stops[0][0] in ("AAA", "URTH")
    entry = broker.holdings[stops[0][0]][1]
    assert stops[0][1] == round(entry * (1 - bot.cfg.risk.stop_loss_pct), 2)


def test_sell_by_broker_stop_is_recorded():
    from tradingbot.broker.base import Fill
    bot, broker = make_bot()
    bot.run_cycle()
    qty, _ = broker.holdings.pop("AAA")  # Stop-Order beim Broker hat verkauft
    broker.last_sell_fill = lambda sym, since=None: Fill(sym, "sell", qty, 100.0)
    bot.run_cycle()
    t = bot.storage.recent_trades(5)
    assert any(x[2] == "sell" and "Broker" in x[6] for x in t)
    assert bot.storage.realized_pnl() < 0


def test_variants_compare_two_periods():
    import math
    from datetime import date, datetime, timedelta, timezone
    from tradingbot.backtest import LEVERAGED, VARIANTS, format_variants, run_variants
    from tradingbot.broker.base import Bar
    t0 = datetime(2023, 1, 2, tzinfo=timezone.utc)
    bars = {s: [Bar(t0 + timedelta(days=i), p, p, p, p, 1) for i in range(700)
                for p in [100 * math.exp(k * i)]] for s, k in (("UP", 0.002), ("URTH", 0.001))}
    cfg = Config(watchlist=["UP"])
    res = run_variants(cfg, bars, date(2023, 10, 1), date(2024, 6, 1), date(2024, 12, 1))
    assert [r["name"] for r in res] == [n for n, _ in VARIANTS] + [n for n, _, _ in LEVERAGED]
    assert all(r["train"]["end"] <= date(2024, 6, 1) <= r["test"]["start"] for r in res)
    assert cfg.strategy.sma_slow == 30  # Varianten ändern die echte Konfiguration nicht
    assert len(format_variants(res)) == 3 + len(VARIANTS) + len(LEVERAGED)


def test_monthly_deposits(tmp_path):
    from datetime import date
    from tradingbot.config import Config
    from tradingbot.risk import RiskManager
    from tradingbot.storage import Storage
    cfg = Config()
    cfg.risk.monthly_deposit = 55
    st = Storage(str(tmp_path / "t.db"))
    rm = RiskManager(cfg, st)
    assert rm.apply_deposits(date(2026, 10, 24)) == 0  # erster Monat: nur merken
    assert rm.apply_deposits(date(2026, 10, 30)) == 0
    assert rm.apply_deposits(date(2026, 12, 1)) == 110
    assert rm.bot_capital() == cfg.risk.start_budget + 110


def test_extra_deposits_booked_once(tmp_path):
    from tradingbot.config import Config
    from tradingbot.risk import RiskManager
    from tradingbot.storage import Storage
    cfg = Config()
    cfg.risk.extra_deposits = 735
    st = Storage(str(tmp_path / "t.db"))
    rm = RiskManager(cfg, st)
    assert rm.apply_extra_deposits() == 735
    assert rm.apply_extra_deposits() == 0  # Neustart bucht nicht doppelt
    cfg.risk.extra_deposits = 1000
    assert rm.apply_extra_deposits() == 265
    cfg.risk.extra_deposits = 500  # Senken bucht nichts
    assert rm.apply_extra_deposits() == 0
    assert rm.bot_capital() == cfg.risk.start_budget + 1000


def test_top_up_after_deposit():
    bot, broker = make_bot()
    bot.run_cycle()
    pct = bot.cfg.risk.max_position_pct
    assert bot.storage.all_meta()["AAA"] == pytest.approx(1000 * pct)
    bot.run_cycle()  # ohne neues Geld kein Nachkauf
    assert len(bot.storage.recent_trades(10)) == 1
    bot.cfg.risk.extra_deposits = 1000
    broker.cash += 1000
    bot.run_cycle()
    assert bot.storage.all_meta()["AAA"] == pytest.approx(2000 * pct)
    assert "Nachkauf" in bot.storage.recent_trades(1)[0][6]


def test_leveraged_series_doubles_daily_moves():
    from datetime import datetime, timedelta, timezone
    from tradingbot.backtest import leveraged
    from tradingbot.broker.base import Bar
    t0 = datetime(2024, 1, 2, tzinfo=timezone.utc)
    closes = [100, 100, 110, 99]
    out = leveraged([Bar(t0 + timedelta(days=i), c, c, c, c, 0) for i, c in enumerate(closes)], 2.0, 0.0)
    assert abs(out[1].close / out[0].close - 1.2) < 1e-9
    assert abs(out[2].close / out[1].close - 0.8) < 1e-9


def test_strategy_profile_from_env(monkeypatch):
    from tradingbot.config import load_config
    monkeypatch.setenv("TRADINGBOT_PROFILE", "aggressiv")
    cfg = load_config(None)
    assert cfg.risk.max_positions == 4 and cfg.risk.max_drawdown_pct == 0.5 and cfg.strategy.sma_slow == 200


def test_trend_profile_needs_confirmed_bad_news():
    bot, _ = make_bot()
    bot.cfg.strategy.panic_needs_confirmation = True
    cases = [(-0.7, 0.1, False), (-0.7, -0.4, True), (-0.9, 0.1, True), (-0.3, -0.9, False)]
    for shock, avg, expected in cases:
        bot.news.latest_shock = lambda sym, s=shock: s
        bot.news.score = lambda sym, a=avg: a
        assert bot._news_panic("AAA") is expected
    bot.cfg.strategy.panic_needs_confirmation = False
    bot.news.latest_shock, bot.news.score = (lambda sym: -0.7), (lambda sym: 0.1)
    assert bot._news_panic("AAA") is True


def test_partner_news_counts_for_watchlist_stock():
    from tradingbot.news import MARKET, related_symbols
    bot, _ = make_bot(symbols=("AAPL",))
    bot.cfg.related = {"AAPL": ["TSM"]}
    bot.cfg.news.use_alpaca_news = True
    item = {"id": "x", "time": datetime.now(timezone.utc), "headline": "TSMC plunges after fraud probe",
            "summary": "", "symbols": ["TSM"]}
    assert related_symbols(item, ["AAPL"], bot.cfg.related) == ["AAPL"]
    bot.broker.fetch_news = lambda syms, since, limit=500: [item] if "TSM" in syms else []
    bot.news.refresh()
    rows = bot.storage.news_scores("AAPL", datetime.now(timezone.utc) - timedelta(hours=1))
    assert rows and rows[0][1] < 0 and rows[0][1] > lexicon_score(item["headline"])  # abgeschwächt
    assert not bot.storage.news_scores(MARKET, datetime.now(timezone.utc) - timedelta(hours=1))


def test_claude_impacts_are_stored_per_stock():
    from tradingbot.news import MARKET
    bot, _ = make_bot(symbols=("AAPL", "KO"))
    bot.cfg.news.use_alpaca_news = True
    item = {"id": "y", "time": datetime.now(timezone.utc), "headline": "Chip shortage hits suppliers",
            "summary": "", "symbols": []}
    bot.broker.fetch_news = lambda syms, since, limit=500: [item]
    bot.news.engine.impacts_many = lambda texts, c, r, m: [{"AAPL": -0.4, MARKET: -0.6}]
    bot.news.refresh()
    since = datetime.now(timezone.utc) - timedelta(hours=1)
    assert bot.storage.news_scores("AAPL", since)[0][1] == -0.4
    assert bot.storage.news_scores(MARKET, since)[0][1] == -0.6  # großes Ereignis zählt auch für den Markt
    assert not bot.storage.news_scores("KO", since)


def test_earnings_calendar_caches_and_survives_errors():
    from datetime import date
    from tradingbot.earnings import EarningsCalendar
    calls = []
    def fetch(d):
        calls.append(d)
        return ["AAPL", "XYZ"] if d == date(2026, 11, 4) else []
    cal = EarningsCalendar(Storage(":memory:"), fetch)
    assert cal.upcoming(["AAPL", "KO"], date(2026, 11, 3), 2) == {"AAPL": date(2026, 11, 4)}
    assert cal.upcoming(["AAPL", "KO"], date(2026, 11, 3), 2) == {"AAPL": date(2026, 11, 4)}
    assert len(calls) == 3  # zweiter Aufruf aus dem Zwischenspeicher
    def broken(d):
        raise OSError("kein Netz")
    tries = []
    def broken(d):
        tries.append(d)
        raise OSError("kein Netz")
    cal2 = EarningsCalendar(Storage(":memory:"), broken)
    assert cal2.upcoming(["AAPL"], date(2026, 11, 3), 2) == {}
    assert cal2.upcoming(["AAPL"], date(2026, 11, 3), 2) == {}
    assert len(tries) == 1  # nach Fehler eine Stunde Pause


def test_irrelevant_and_duplicate_news_are_skipped():
    from tradingbot.news import is_relevant
    wl, al, rel = ["AAPL"], {"AAPL": ["Apple"]}, {"AAPL": ["TSM"]}
    news = lambda h, syms=(): {"id": h, "headline": h, "summary": "", "symbols": list(syms)}
    assert not is_relevant(news("Football: Arsenal win derby"), wl, al, rel)
    assert is_relevant(news("Fed raises rates again"), wl, al, rel)
    assert is_relevant(news("Apple unveils new iPhone"), wl, al, rel)
    assert is_relevant(news("Quiet day", ["TSM"]), wl, al, rel)
    bot, _ = make_bot(symbols=("AAPL",))
    bot.cfg.news.use_alpaca_news = True
    t = datetime.now(timezone.utc)
    items = [dict(news("Apple shares surge", ["AAPL"]), id="a", time=t),
             dict(news("Apple shares surge!", ["AAPL"]), id="b", time=t),
             dict(news("Arsenal win derby"), id="c", time=t)]
    bot.broker.fetch_news = lambda syms, since, limit=500: items
    assert bot.news.refresh() == 1


def test_claude_results_matched_by_number():
    from tradingbot.sentiment import SentimentEngine
    eng = SentimentEngine("lexicon")
    eng.engine = "claude"
    class Msg:
        content = [type("B", (), {"type": "text", "text": '{"ergebnisse": [{"nr": 1, "markt": 0, "aktien": {"AAPL": -0.5}}]}'})()]
    eng._client = type("C", (), {"messages": type("M", (), {"create": staticmethod(lambda **kw: Msg())})()})()
    out = eng.impacts_many(["a", "b"], {"AAPL": "Apple"}, {}, "_M")
    assert out == [None, {"AAPL": -0.5, "_M": 0.0}]


def _day_bars(prices, day=(2026, 11, 2)):
    from zoneinfo import ZoneInfo
    from tradingbot.broker.base import Bar
    t0 = datetime(*day, 9, 30, tzinfo=ZoneInfo("America/New_York"))
    return [Bar(t0 + timedelta(minutes=5 * i), p, p * 1.001, p * 0.999, p, 1000) for i, p in enumerate(prices)]


def _pullback_bars(confirm_volume=2500):
    """Drei Tage 15-Minuten-Kerzen: Aufwärtstrend, Rücklauf zur EMA 9, kräftige grüne Kerze."""
    from zoneinfo import ZoneInfo
    from tradingbot.broker.base import Bar
    ny, out, p = ZoneInfo("America/New_York"), [], 100.0
    for d, day in enumerate([3, 4, 5]):
        t0 = datetime(2026, 11, day, 9, 30, tzinfo=ny)
        for i in range(26 if d < 2 else 10):
            step = (0.12 if i % 5 < 3 else -0.1) if d < 2 else (0.12 if i % 2 == 0 else -0.04)
            o, p = p, p + step
            out.append(Bar(t0 + timedelta(minutes=15 * i), o, max(o, p) + 0.03, min(o, p) - 0.03, p, 1000))
    t = out[-1].time
    for _ in range(2):
        o, p, t = p, p - 0.07, t + timedelta(minutes=15)
        out.append(Bar(t, o, o + 0.02, p - 0.05, p, 800))
    o, p, t = p, p + 0.3, t + timedelta(minutes=15)
    out.append(Bar(t, o, p + 0.01, o - 0.02, p, confirm_volume))
    return out


def test_daytrader_pullback_setup():
    from tradingbot.daytrader import DayConfig, pullback_setup
    cfg = DayConfig(watchlist=["AAA"])
    plan = pullback_setup(_pullback_bars(), cfg)
    assert plan and plan["stop"] < plan["trigger"] < plan["target"]
    assert plan["target"] - plan["trigger"] == pytest.approx(2 * (plan["trigger"] - plan["stop"]))
    assert pullback_setup(_pullback_bars(confirm_volume=500), cfg) is None  # Volumen zu schwach


def test_daytrader_aggregates_only_finished_15min_bars():
    from zoneinfo import ZoneInfo
    from tradingbot.daytrader import aggregate
    bars = _day_bars([100, 101, 102, 103, 104])  # 9:30 bis 9:50
    now = datetime(2026, 11, 2, 9, 55, tzinfo=ZoneInfo("America/New_York"))
    agg = aggregate(bars, 15, now)
    assert len(agg) == 1 and agg[0].open == 100 and agg[0].close == 102 and agg[0].volume == 3000


def test_daytrader_breakout_backtest_is_flat_at_close():
    from tradingbot.daytrader import BREAKOUT, DayConfig, backtest
    rise = [100] * 6 + [100 + 0.2 * i for i in range(1, 70)]  # steigt den ganzen Tag
    res = backtest(DayConfig(watchlist=["AAA"], start_budget=1000, **BREAKOUT), {"AAA": _day_bars(rise[:78])})
    assert res["days"] == 1
    assert res["trades"] >= 1
    assert res["end"] > 1000


def test_daytrader_loose_rules_and_filter_stats():
    from tradingbot.daytrader import LOOSE, DayConfig, pullback_setup
    weak = _pullback_bars(confirm_volume=900)  # knapp unter dem Schnitt
    stats = {}
    assert pullback_setup(weak, DayConfig(watchlist=["AAA"]), stats) is None
    assert stats == {"zu wenig Volumen": 1}
    loose = DayConfig(watchlist=["AAA"], **LOOSE)
    plan = pullback_setup(weak, loose, stats)
    assert plan and stats["Signal"] == 1
    # Einstieg bleibt im gelockerten Regelwerk zwei Kerzen gültig
    assert plan["expires"] - weak[-1].time == 3 * timedelta(minutes=15)


def test_intraday_sim_returns_only_past_bars_of_recent_days():
    from tradingbot.daytrader import IntradaySim
    bars = _day_bars([100] * 78, day=(2026, 11, 2)) + _day_bars([101] * 78, day=(2026, 11, 3))
    sim = IntradaySim({"AAA": bars}, 1000)
    now = bars[90].time + timedelta(minutes=5)
    sim.set_time(now)
    assert sim.intraday_bars(["AAA"], now)["AAA"] == bars[78:91]
    assert sim.intraday_bars(["AAA"], now, days=1)["AAA"] == bars[:91]


def test_daytrader_backtest_counts_exit_reasons():
    from tradingbot.daytrader import BREAKOUT, DayConfig, backtest
    rise = [100] * 6 + [100 + 0.2 * i for i in range(1, 70)]
    res = backtest(DayConfig(watchlist=["AAA"], start_budget=1000, **BREAKOUT), {"AAA": _day_bars(rise[:78])})
    assert sum(res["exits"].values()) == res["trades"]


def test_daytrader_moves_stop_to_breakeven():
    from tradingbot.daytrader import DayConfig, DayTrader
    from tradingbot.broker.base import Position
    from tradingbot.storage import Storage
    from zoneinfo import ZoneInfo
    import json as _json

    class B:
        def __init__(self):
            self.price, self.stops = 101.5, []
        def market_open(self): return True
        def positions(self): return {"AAA": Position("AAA", 1.0, 100.0, self.price)}
        def minutes_to_close(self, now): return 300
        def ensure_stop(self, sym, qty, stop): self.stops.append(stop)
        def sell_all(self, sym): return None
        def intraday_bars(self, *a, **k): return {}
        def account(self):
            from tradingbot.broker.base import Account
            return Account(0, 0, 0)

    st = Storage(":memory:")
    now = datetime(2026, 11, 5, 11, 0, tzinfo=ZoneInfo("America/New_York"))
    st.open_meta("AAA", 100.0, 100.0, when=now)
    st.set("plan:AAA", _json.dumps({"stop": 99.0, "target": 103.0, "entry": 100.0}))
    b = B()
    DayTrader(DayConfig(watchlist=["AAA"], breakeven_r=1.0), b, st).cycle(now)
    plan = _json.loads(st.get("plan:AAA"))
    assert plan["stop"] == 100.0 and plan["be"] and b.stops == [100.0]


def test_daytrader_orb_setup_only_first_fresh_breakout():
    from zoneinfo import ZoneInfo
    from tradingbot.daytrader import DayConfig, orb_setup
    ny = ZoneInfo("America/New_York")
    # Spanne 9:30-9:45 bei 100 (Hoch 100,1, Tief 99,9), die 9:55-Kerze schließt bei 100,5
    bars = _day_bars([100, 100, 100, 100, 100, 100.5, 100.6])
    cfg = DayConfig(watchlist=["AAA"], reward_risk=2.0)
    assert orb_setup(bars, cfg, datetime(2026, 11, 2, 9, 59, tzinfo=ny)) is None  # 9:55-Kerze noch offen
    stats = {}
    plan = orb_setup(bars, cfg, datetime(2026, 11, 2, 10, 0, tzinfo=ny), stats)
    assert plan and plan["trigger"] == 100.5 and plan["stop"] == pytest.approx(100.0)
    assert plan["target"] == pytest.approx(101.5) and stats == {"ORB-Signal": 1}
    # eine Kerze später ist der Ausbruch nicht mehr frisch: kein neues Signal am selben Tag
    assert orb_setup(bars, cfg, datetime(2026, 11, 2, 10, 5, tzinfo=ny)) is None


def test_daytrader_orb_backtest_and_trend_filter():
    from tradingbot.daytrader import DayConfig, IntradaySim, backtest
    days = [(2026, 10, d) for d in (5, 6, 7, 8, 9, 12, 13, 14, 15, 16)] + [(2026, 10, 19)]
    falling = [b for i, d in enumerate(days[:-1]) for b in _day_bars([110 - i] * 78, day=d)]
    today = _day_bars([100] * 6 + [100.5 + 0.05 * i for i in range(72)], day=days[-1])
    bars = {"AAA": falling + today}
    res = backtest(DayConfig(watchlist=["AAA"], strategy="orb", start_budget=1000), bars, test_days=1)
    assert res["trades"] == 1 and res["stats"].get("ORB-Signal") == 1
    sim = IntradaySim(bars, 1000)
    sim.set_time(today[10].time)
    assert [b.close for b in sim.daily_bars("AAA", 3)] == [103, 102, 101]
    # Tagesfilter: Vortagesschluss unter dem 5-Tage-Schnitt -> kein Kauf
    res = backtest(DayConfig(watchlist=["AAA"], strategy="orb", start_budget=1000, trend_ma=5), bars, test_days=1)
    assert res["trades"] == 0 and res["stats"].get("unter Tages-Schnitt") == 1


def test_daytrader_time_stop_sells_trade_without_progress():
    from tradingbot.daytrader import DayConfig, DayTrader
    from tradingbot.broker.base import Fill, Position
    from tradingbot.storage import Storage
    from zoneinfo import ZoneInfo
    import json as _json

    class B:
        def __init__(self): self.sold = []
        def market_open(self): return True
        def positions(self): return {"AAA": Position("AAA", 1.0, 100.0, 100.2)}
        def minutes_to_close(self, now): return 200
        def ensure_stop(self, *a): pass
        def sell_all(self, sym):
            self.sold.append(sym)
            return Fill(sym, "sell", 1.0, 100.2)
        def intraday_bars(self, *a, **k): return {}
        def account(self):
            from tradingbot.broker.base import Account
            return Account(0, 0, 0)

    ny = ZoneInfo("America/New_York")
    t0 = datetime(2026, 11, 9, 11, 0, tzinfo=ny)
    def run(minutes):
        st = Storage(":memory:")
        st.open_meta("AAA", 100.0, 100.0, when=t0)
        st.set("plan:AAA", _json.dumps({"stop": 99.0, "target": 101.5, "entry": 100.0, "t": t0.isoformat(), "risk": 1.0}))
        b = B()
        DayTrader(DayConfig(watchlist=["AAA"], time_stop_min=60), b, st).cycle(t0 + timedelta(minutes=minutes))
        return b.sold
    assert run(30) == []          # noch Zeit
    assert run(61) == ["AAA"]     # nach 1 h nur +0,2R: raus


def test_daytrader_daily_setups_from_skill_scanner():
    from tradingbot.daytrader import daily_setup_ok
    flat = [100.0] * 25
    assert daily_setup_ok(flat[:10], "breakout20")            # zu wenig Daten: nicht sperren
    assert not daily_setup_ok(flat, "breakout20")
    assert daily_setup_ok(flat[:-1] + [101.0], "breakout20")
    flag = [100.0] * 10 + [100 + 1.5 * i for i in range(1, 11)] + [115, 116, 115.5, 116, 115.8]
    assert daily_setup_ok(flag, "flag") and not daily_setup_ok(flat, "flag")
    reclaim = [100.0] * 20 + [97, 96, 95, 94, 101]
    assert daily_setup_ok(reclaim, "any") and not daily_setup_ok(flat, "any")


def test_daytrader_skips_symbol_with_sec_filing_today():
    from tradingbot.daytrader import DayConfig, DayTrader
    from tradingbot.storage import Storage
    from zoneinfo import ZoneInfo

    class Sec:
        def fetch(self, symbols, since, now):
            return [{"symbols": ["AAA"], "label": "Delisting-Warnung", "hard": True}]

    class B:
        def __init__(self): self.asked = None
        def market_open(self): return True
        def positions(self): return {}
        def minutes_to_close(self, now): return 200
        def intraday_bars(self, symbols, now, days=0):
            return {}
        def account(self):
            from tradingbot.broker.base import Account
            return Account(1000, 1000, 1000)

    st = Storage(":memory:")
    bot = DayTrader(DayConfig(watchlist=["AAA", "BBB"]), B(), st, sec=Sec())
    bot.cycle(datetime(2026, 11, 9, 11, 0, tzinfo=ZoneInfo("America/New_York")))
    assert bot._sec_today.get("AAA") == "Delisting-Warnung" and "BBB" not in bot._sec_today
    from tradingbot import sec as secmod
    assert secmod.blocked(st, "AAA", date(2026, 11, 20)) == "Delisting-Warnung"  # 30 Tage Sperre


def test_daytrader_extra_deposit_raises_capital_not_profit(monkeypatch):
    from tradingbot.daytrader import DayTrader, config_from_env
    from tradingbot.storage import Storage
    monkeypatch.setenv("DAYTRADER_BUDGET", "1100")
    monkeypatch.setenv("DAYTRADER_EXTRA_DEPOSIT", "230")
    cfg = config_from_env(["AAA"])
    sent = {}

    class R:
        def publish_daytrader(self, s): sent.update(s)

    class B:
        def positions(self): return {}

    bot = DayTrader(cfg, B(), Storage(":memory:"), R())
    assert bot.capital() == 1330
    bot.publish()
    assert sent["start_budget"] == 1330 and sent["value"] == 1330 and sent["realized_pnl"] == 0


def test_make_room_for_new_position_after_switch_to_four():
    bot, broker = make_bot(("AAA", "BBB", "CCC", "DDD"), budget=1000.0)
    r = bot.cfg.risk
    r.max_positions, r.max_position_pct, r.min_cash_reserve_pct = 3, 0.34, 0.0
    for i in range(40):  # DDD erst ohne Trend
        broker.set_price("DDD", 100 - i * 0.5)
    bot.run_cycle()
    assert set(bot.storage.all_meta()) == {"AAA", "BBB", "CCC"}
    assert broker.cash < r.min_order_value
    r.max_positions, r.max_position_pct = 4, 0.25
    for i in range(60):  # jetzt Aufwärtstrend bei DDD
        broker.set_price("DDD", 80 + i)
    bot.run_cycle()
    meta = bot.storage.all_meta()
    assert set(meta) == {"AAA", "BBB", "CCC", "DDD"}
    for sym in ("AAA", "BBB", "CCC"):
        assert broker.positions()[sym].market_value == pytest.approx(250, abs=2)
    assert meta["DDD"] == pytest.approx(250, abs=5)
    reasons = [t[6] for t in bot.storage.recent_trades(10)]
    assert sum("Umschichten" in x for x in reasons) == 3
    bot.run_cycle()  # danach kein weiteres Umschichten
    assert sum("Umschichten" in t[6] for t in bot.storage.recent_trades(20)) == 3


SEC_FEED = b"""<?xml version="1.0" encoding="ISO-8859-1" ?>
<feed xmlns="http://www.w3.org/2005/Atom">
<entry><category label="form type" term="8-K"/>
<content type="text/xml"><accession-number>0000000000-26-000001</accession-number><filing-type>8-K</filing-type>
<items-desc>items 3.01 and 9.01</items-desc></content>
<link href="https://www.sec.gov/a1"/><updated>2026-11-05T16:30:00-05:00</updated></entry>
<entry><content type="text/xml"><accession-number>0000000000-26-000002</accession-number><filing-type>8-K</filing-type>
<items-desc>items 5.02</items-desc></content>
<link href="https://www.sec.gov/a2"/><updated>2026-11-04T08:00:00-05:00</updated></entry>
<entry><content type="text/xml"><accession-number>0000000000-26-000003</accession-number><filing-type>8-K</filing-type>
<items-desc>items 2.02 and 9.01</items-desc></content>
<link href="https://www.sec.gov/a3"/><updated>2026-11-03T08:00:00-05:00</updated></entry>
</feed>"""


def test_sec_parse_keeps_only_important_items():
    from tradingbot.sec import parse_atom
    out = parse_atom(SEC_FEED, "AAA")
    assert [f["sec_items"] for f in out] == [["3.01"], ["5.02"]]
    assert out[0]["hard"] and not out[1]["hard"]
    assert out[0]["time"] == datetime(2026, 11, 5, 21, 30, tzinfo=timezone.utc)


def test_sec_hard_filing_sells_and_blocks():
    from tradingbot import sec
    from tradingbot.sec import parse_atom
    bot, broker = make_bot()
    bot.run_cycle()
    assert "AAA" in bot.storage.all_meta()

    class FakeSec:
        def fetch(self, symbols, since):
            return [f | {"time": datetime.now(timezone.utc)} for f in parse_atom(SEC_FEED, "AAA")]

    bot.news.sec = FakeSec()
    bot.run_cycle()
    assert "AAA" not in bot.storage.all_meta()
    assert "SEC-Meldung: Delisting-Warnung" in bot.storage.recent_trades(1)[0][6]
    bot.storage.set("sold:AAA", "2000-01-01")  # Cooldown ausschalten: nur die SEC-Sperre soll greifen
    bot.news.sec = None
    bot.run_cycle()
    assert "AAA" not in bot.storage.all_meta()
    assert sec.blocked(bot.storage, "AAA", date.today() + timedelta(days=31)) is None


def test_sec_user_agent_required():
    from tradingbot.sec import valid_user_agent
    assert valid_user_agent("Max Muster max@example.com")
    assert not valid_user_agent("tradingbot")
    assert not valid_user_agent("")


def test_top_up_small_gaps_when_all_slots_full():
    bot, broker = make_bot(("AAA", "BBB"), budget=1000.0)
    r = bot.cfg.risk
    r.max_positions, r.max_position_pct, r.min_cash_reserve_pct = 2, 0.5, 0.0
    bot.run_cycle()
    assert set(bot.storage.all_meta()) == {"AAA", "BBB"}
    bot.cfg.risk.extra_deposits = 200  # Lücke je Position 50 $ = 8 % der Zielgröße
    broker.cash += 200
    bot.run_cycle()
    meta = bot.storage.all_meta()
    assert meta["AAA"] == pytest.approx(600) and meta["BBB"] == pytest.approx(600)


def test_compare_watchlists_runs_on_sim_data():
    from datetime import timedelta as td
    from tradingbot.backtest import compare_watchlists, watchlist_sets
    from tradingbot.broker.base import Bar
    sets = watchlist_sets(["AAA", "BBB"])
    syms = sorted({s for _, wl in sets for s in wl})
    t0 = datetime(2023, 1, 2, tzinfo=timezone.utc)
    bars = {s: [Bar(t0 + td(days=i), 100 + i * (k % 3) * 0.1, 101 + i * 0.1, 99, 100 + i * (k % 3) * 0.1, 1000)
                for i in range(500)] for k, s in enumerate(syms)}
    cfg = load_config()
    cfg.watchlist, cfg.benchmark = ["AAA", "BBB"], None
    lines = compare_watchlists(cfg, bars, (t0 + td(days=260)).date(), (t0 + td(days=380)).date(), (t0 + td(days=499)).date())
    assert len(lines) == 1 + len(sets)
    assert "Daytrader" in lines[-1]


def test_momentum_rotation_picks_strongest_and_respects_market_filter():
    from datetime import timedelta as td
    from tradingbot.broker.base import Bar
    from tradingbot.momentum import run_momentum
    t0 = datetime(2022, 1, 3, tzinfo=timezone.utc)
    n = 700

    def series(f):
        return [Bar(t0 + td(days=i), f(i), f(i), f(i), f(i), 1000) for i in range(n)]

    bars = {"UP": series(lambda i: 100 * 1.002 ** i), "FLAT": series(lambda i: 100.0),
            "DOWN": series(lambda i: 100 * 0.999 ** i), "SPY": series(lambda i: 100 * 1.0005 ** i),
            "URTH": series(lambda i: 100.0)}
    start, end = (t0 + td(days=300)).date(), (t0 + td(days=n - 1)).date()
    r = run_momentum(bars, ["UP", "FLAT", "DOWN"], start, end, top_n=1, deposit=0)
    assert r["return_pct"] > 0.5  # nur UP gehalten
    bars["SPY"] = series(lambda i: 100 * 0.999 ** i)  # Markt im Abwärtstrend -> bar
    r = run_momentum(bars, ["UP", "FLAT", "DOWN"], start, end, top_n=1, deposit=0)
    assert abs(r["return_pct"]) < 1e-9 and r["trades"] == 0


def make_rotation_bot(budget=1000.0):
    from tradingbot.config import PROFILES, _merge
    syms = ("A", "B", "C", "D")
    bot, broker = make_bot(syms, budget)
    _merge(bot.cfg, PROFILES["momentum"])
    st = bot.cfg.strategy
    st.rotation_top_n, st.rotation_lookback, st.rotation_skip = 2, 30, 5
    for k, s in enumerate(syms):  # A stärkste, D schwächste
        for i in range(40):
            broker.set_price(s, 100 * (1 + (0.01 - 0.005 * k)) ** i)
    return bot, broker


def test_rotation_buys_top_n_equal_weight_once_per_month():
    bot, broker = make_rotation_bot()
    bot.run_cycle(today=date(2026, 11, 16))
    meta = bot.storage.all_meta()
    assert set(meta) == {"A", "B"}
    assert meta["A"] == pytest.approx(500, abs=1) and meta["B"] == pytest.approx(500, abs=1)
    for i in range(40):  # D wird stärkste Aktie, A fällt
        broker.set_price("D", broker.last_price("D") * 1.03)
        broker.set_price("A", broker.last_price("A") * 0.995)
    bot.run_cycle(today=date(2026, 11, 20))  # gleicher Monat: keine Umschichtung, keine Stops
    assert set(bot.storage.all_meta()) == {"A", "B"}
    bot.run_cycle(today=date(2026, 12, 1))
    meta = bot.storage.all_meta()
    assert "D" in meta and "A" not in meta
    assert any("Rotation: nicht mehr unter den Top 2" in t[6] for t in bot.storage.recent_trades(10))
    n = len(bot.storage.recent_trades(100))
    bot.run_cycle(today=date(2026, 12, 2))  # danach Ruhe
    assert len(bot.storage.recent_trades(100)) == n


def test_rotation_invests_deposit_and_sells_on_sec_filing():
    from tradingbot.sec import parse_atom
    bot, broker = make_rotation_bot()  # alles am heutigen Tag: SEC-Sperre gilt ab heute, kein Monatswechsel
    bot.run_cycle(today=date.today())
    n = len(bot.storage.recent_trades(100))
    bot.cfg.risk.extra_deposits = 200
    broker.cash += 200
    bot.run_cycle(today=date.today())
    meta = bot.storage.all_meta()
    assert meta["A"] == pytest.approx(600, abs=2) and meta["B"] == pytest.approx(600, abs=2)
    assert len(bot.storage.recent_trades(100)) == n + 2

    class FakeSec:
        def fetch(self, symbols, since):
            return [f | {"time": datetime.now(timezone.utc)} for f in parse_atom(SEC_FEED, "A")]

    bot.news.sec = FakeSec()
    bot.run_cycle(today=date.today())
    assert "A" not in bot.storage.all_meta()
    assert "SEC-Meldung" in bot.storage.recent_trades(1)[0][6]
    bot.news.sec = None
    bot.run_cycle(today=date.today())  # gesperrt: kein Rückkauf im selben Monat
    assert "A" not in bot.storage.all_meta()


def test_daytrader_sim_fee_in_pnl():
    from datetime import datetime, timezone
    from tradingbot.daytrader import IntradaySim
    from tradingbot.broker.base import Bar
    t = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)
    sim = IntradaySim({"X": [Bar(t, 100, 100, 100, 100, 1000)]}, 1000.0, slippage=0.0, fee=1.0)
    sim.idx["X"] = 1
    buy = sim.buy_notional("X", 500.0)
    sell = sim.sell_all("X")
    pnl = (sell.price - buy.price) * buy.qty
    assert abs(pnl - (-2.0)) < 1e-6
    assert abs(sim.cash - 998.0) < 1e-6


def test_daytrader_sim_intrabar_stop_and_half_day():
    from datetime import datetime, timezone, timedelta
    from tradingbot.daytrader import IntradaySim
    from tradingbot.broker.base import Bar
    t0 = datetime(2026, 11, 27, 15, 0, tzinfo=timezone.utc)  # 10:00 NY, verkürzter Tag
    bars = [Bar(t0, 100, 100, 100, 100, 1000),
            Bar(t0 + timedelta(minutes=5), 100, 100.5, 97.0, 99.5, 1000),   # Tief unter Stop, Schluss darüber
            Bar(datetime(2026, 11, 27, 17, 55, tzinfo=timezone.utc), 99, 99, 99, 99, 1000),  # letzte Kerze 12:55 NY
            Bar(datetime(2026, 11, 27, 21, 0, tzinfo=timezone.utc), 99, 99, 99, 99, 10)]     # Nachbörse 16:00 NY
    sim = IntradaySim({"X": bars}, 1000.0, slippage=0.0, realistic=True)
    sim.set_time(t0 + timedelta(minutes=5))
    sim.buy_notional("X", 500.0)
    sim.ensure_stop("X", 5.0, 98.0)
    sim.set_time(t0 + timedelta(minutes=10))
    assert "X" not in sim.holdings
    fill = sim.last_sell_fill("X")
    assert fill and abs(fill.price - 98.0) < 1e-9
    assert abs(sim.minutes_to_close(t0) - 180) < 1e-9   # Schluss 13:00 NY
    old = IntradaySim({"X": bars}, 1000.0, slippage=0.0, realistic=False)
    assert abs(old.minutes_to_close(t0) - 360) < 1e-9


def test_rsi_buckets_summary():
    from tradingbot.__main__ import rsi_buckets
    trades = [("t", "A", "buy", 1, 0, "Pullback RSI 73, Vol 1.0x"), ("t", "A", "sell", 1, -2.0, "Stop"),
              ("t", "B", "buy", 1, 0, "Pullback RSI 62, Vol 1.0x"), ("t", "B", "sell", 1, 3.0, "Kursziel")]
    out = rsi_buckets(trades)
    assert "RSI 72-75: 1 Trades -2.00 $ (0 Gewinner)" in out
    assert "RSI 60-65: 1 Trades +3.00 $ (1 Gewinner)" in out


def test_rotation_waits_when_price_data_missing():
    bot, broker = make_rotation_bot()
    bot.run_cycle(today=date(2026, 11, 16))
    n = len(bot.storage.recent_trades(100))
    real = broker.daily_bars

    def down(symbol, days):
        raise ConnectionError("Kursdienst weg")

    broker.daily_bars = down
    for d in (1, 2, 8):  # auch nach Tagen ganz ohne Daten: nichts verkaufen
        bot.run_cycle(today=date(2026, 12, d))
    assert set(bot.storage.all_meta()) == {"A", "B"} and len(bot.storage.recent_trades(100)) == n
    assert bot.storage.get("rotation_month") == "2026-11"
    broker.daily_bars = lambda s, days: down(s, days) if s == "D" else real(s, days)
    bot.run_cycle(today=date(2026, 12, 9))  # nur eine Aktie fehlt, Wartezeit vorbei
    assert bot.storage.get("rotation_month") == "2026-12"
    bot.run_cycle(today=date(2027, 1, 4))  # neuer Monat, eine Aktie fehlt: erst warten
    assert bot.storage.get("rotation_month") == "2026-12"
    broker.daily_bars = real
    bot.run_cycle(today=date(2027, 1, 4))
    assert bot.storage.get("rotation_month") == "2027-01"


def test_rotation_does_not_rebuy_right_after_emergency_sale():
    bot, _ = make_rotation_bot()
    bot.run_cycle(today=date(2026, 11, 16))
    bot._news_panic = lambda sym: sym == "A"
    bot.run_cycle(today=date(2026, 11, 17))
    assert "A" not in bot.storage.all_meta()
    bot._news_panic = lambda sym: False
    bot.run_cycle(today=date(2026, 11, 18))
    assert "A" not in bot.storage.all_meta()
    bot.run_cycle(today=date(2026, 11, 19))
    assert "A" in bot.storage.all_meta()


def test_partial_sale_and_failed_emergency_stop_are_finished_later():
    from tradingbot.broker.base import Fill
    bot, broker = make_rotation_bot()
    bot.run_cycle(today=date(2026, 11, 16))
    real, cost = broker.sell_all, bot.storage.all_meta()["A"]

    def half(symbol):
        qty = broker.holdings[symbol][0]
        f = broker.sell_qty(symbol, qty / 2)
        return Fill(symbol, "sell", f.qty, f.price, qty - f.qty)

    broker.sell_all = half
    meta = bot.storage.all_meta()
    bot._sell("A", "Test", meta, date(2026, 11, 17))
    assert bot.storage.all_meta()["A"] == pytest.approx(cost / 2)
    assert bot.storage.realized_pnl() == pytest.approx(0, abs=0.01)  # Kurs unverändert: kein Scheinverlust
    broker.sell_all = lambda s: None
    bot.storage.set("peak_value", 1e6)
    bot.run_cycle(today=date(2026, 11, 17))
    assert bot.risk.halted and bot.storage.all_meta()
    broker.sell_all = real
    bot.run_cycle(today=date(2026, 11, 17))
    assert not bot.storage.all_meta() and not broker.holdings


def test_deposit_does_not_hide_drawdown():
    bot, _ = make_bot()
    bot.storage.set("peak_value", 1100)
    bot.cfg.risk.extra_deposits = 200
    bot.risk.apply_extra_deposits()
    assert float(bot.storage.get("peak_value")) == 1300


def _alpaca(monkeypatch, trading):
    from tradingbot.broker import alpaca as mod
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    b = mod.AlpacaBroker("k", "s")
    b.trading = trading
    return b, mod


class _Order:
    def __init__(self, status, qty=0.0, price=10.0):
        self.id, self.status, self.filled_qty, self.filled_avg_price = "1", status, qty, price


def test_alpaca_requests_have_timeout(monkeypatch):
    from requests.adapters import HTTPAdapter
    b, mod = _alpaca(monkeypatch, None)
    seen = {}
    monkeypatch.setattr(HTTPAdapter, "send", lambda self, r, **kw: seen.update(kw))
    b.data._session.get_adapter("https://data.alpaca.markets").send(None, timeout=None)
    assert seen["timeout"] == mod.HTTP_TIMEOUT


def test_alpaca_buy_survives_lost_connection_without_double_order(monkeypatch):
    class T:
        sent = []
        def get_orders(self, r): return []
        def submit_order(self, r):
            self.sent.append(r.client_order_id)
            raise ConnectionError("weg")  # Order kam trotzdem an
        def get_order_by_client_id(self, cid):
            assert cid == self.sent[0]
            return _Order("new")
        polls = 0
        def get_order_by_id(self, oid):
            self.polls += 1
            if self.polls == 1:
                raise ConnectionError("weg")
            return _Order("filled", 5.0)

    t = T()
    b, _ = _alpaca(monkeypatch, t)
    fill = b.buy_notional("AAA", 50)
    assert fill.qty == 5.0 and len(t.sent) == 1


def test_alpaca_order_that_never_arrived_is_not_booked(monkeypatch):
    from alpaca.common.exceptions import APIError

    class Err(APIError):
        def __init__(self): pass
        def __str__(self): return "order not found"
        status_code = 404

    class T:
        def get_orders(self, r): return []
        def submit_order(self, r): raise ConnectionError("weg")
        def get_order_by_client_id(self, cid): raise Err()

    b, _ = _alpaca(monkeypatch, T())
    assert b.buy_notional("AAA", 50) is None


def test_alpaca_unfilled_rest_is_canceled_and_reported(monkeypatch):
    class T:
        canceled = False
        def get_orders(self, r): return []
        def get_open_position(self, s): return type("P", (), {"qty": "10"})()
        def submit_order(self, r): return _Order("new")
        def cancel_order_by_id(self, oid): self.canceled = True
        def get_order_by_id(self, oid): return _Order("canceled" if self.canceled else "partially_filled", 4.0)

    t = T()
    b, mod = _alpaca(monkeypatch, t)
    clock = iter(range(0, 100000, 5))
    monkeypatch.setattr(mod.time, "time", lambda: next(clock))
    fill = b.sell_all("AAA")
    assert t.canceled and fill.qty == 4.0 and fill.remaining == 6.0


def test_daytrader_sec_check_covers_previous_evening():
    from zoneinfo import ZoneInfo
    from tradingbot.daytrader import DayConfig, DayTrader
    asked = []

    class Sec:
        def fetch(self, symbols, since, now):
            asked.append(since)
            return []

    ny = ZoneInfo("America/New_York")
    bot = DayTrader(DayConfig(watchlist=["AAA"]), None, Storage(":memory:"), sec=Sec())
    bot._check_sec(datetime(2026, 11, 10, 11, tzinfo=ny))  # Dienstag
    bot._check_sec(datetime(2026, 11, 9, 11, tzinfo=ny))   # Montag: seit Freitagabend
    assert asked == [datetime(2026, 11, 9, 16, tzinfo=ny), datetime(2026, 11, 6, 16, tzinfo=ny)]


def test_long_term_report_has_equal_weight_control():
    from tradingbot.broker.base import Bar
    from tradingbot.momentum import long_term
    t0 = datetime(2016, 1, 4, tzinfo=timezone.utc)
    days = [t0 + timedelta(days=i) for i in range(1100) if (t0 + timedelta(days=i)).weekday() < 5]
    bars = {s: [Bar(t, p, p, p, p, 1) for i, t in enumerate(days) for p in [100 * (1 + g) ** i]]
            for s, g in (("A", 0.001), ("B", 0.0), ("SPY", 0.0005))}
    lines = long_term(bars, ["A", "B"], ["A", "B"], None)
    assert "2017-02-01" in lines[0]
    assert any("alle 2 gleich" in x and "18 " in x for x in lines) and any("SPY halten" in x for x in lines)


def test_broad_momentum_profile(monkeypatch, tmp_path):
    from tradingbot.backtest import watchlist_sets
    from tradingbot.config import BROAD_ALIASES, BROAD_WATCHLIST
    p = tmp_path / "c.yaml"
    p.write_text("watchlist: [AAPL]\naliases: {AAPL: [MeinApfel]}\n")
    monkeypatch.setenv("TRADINGBOT_PROFILE", "momentum_breit")
    cfg = load_config(p)
    assert cfg.watchlist == BROAD_WATCHLIST and len(set(cfg.watchlist)) == 35
    assert set(BROAD_WATCHLIST) == set(watchlist_sets(BROAD_WATCHLIST[:10])[-2][1])  # wie im Backtest geprüft
    assert set(BROAD_ALIASES) == set(BROAD_WATCHLIST)
    assert cfg.aliases["AAPL"] == ["MeinApfel"] and cfg.aliases["TSLA"] == ["Tesla"]
    assert cfg.strategy.rotation and cfg.strategy.rotation_top_n == 10 and cfg.risk.max_position_pct == 0.10
    monkeypatch.setenv("TRADINGBOT_PROFILE", "momentum")
    assert load_config(p).strategy.rotation_top_n == 4 and load_config(p).watchlist == ["AAPL"]


def test_switch_to_broad_rotation_waits_for_next_month():
    from tradingbot.config import PROFILES, _merge
    syms = [f"S{i}" for i in range(14)]
    bot, broker = make_bot(syms, 1000.0)
    _merge(bot.cfg, PROFILES["momentum"])
    bot.cfg.strategy.rotation_lookback, bot.cfg.strategy.rotation_skip = 30, 5
    for k, s in enumerate(syms):
        for i in range(40):
            broker.set_price(s, 100 * (1 + 0.01 - 0.001 * k) ** i)
    bot.run_cycle(today=date(2026, 12, 1))
    assert len(bot.storage.all_meta()) == 4
    n = bot.storage.trade_count()
    _merge(bot.cfg, {k: v for k, v in PROFILES["momentum_breit"].items() if k == "risk"})
    bot.cfg.strategy.rotation_top_n = 10
    bot.run_cycle(today=date(2026, 12, 28))  # Umstellung mitten im Monat: noch nichts handeln
    assert bot.storage.trade_count() == n
    bot.run_cycle(today=date(2027, 1, 4))
    meta = bot.storage.all_meta()
    assert set(meta) == set(syms[:10])
    assert all(p.market_value == pytest.approx(100, abs=2) for p in broker.positions().values())


def test_ticker_matching_needs_whole_words():
    from tradingbot.news import MARKET, tag_symbols
    al = {"V": ["Visa"], "MA": ["Mastercard"], "AAPL": ["Apple"]}
    wl = ["V", "KO", "MA", "AAPL"]
    assert tag_symbols({"headline": "Korea market very weak"}, wl, al) == [MARKET]
    assert tag_symbols({"headline": "Apple's iPhone sales, KO dividend"}, wl, al) == ["KO", "AAPL"]
