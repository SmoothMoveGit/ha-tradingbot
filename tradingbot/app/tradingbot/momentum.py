"""Momentum-Rotation als Vergleich zur aktuellen Strategie (nur Backtest, handelt nicht).

Idee aus der Forschung zu Aktien-Momentum (Jegadeesh/Titman, "12-1"-Momentum) und Dual Momentum (Antonacci):
einmal im Monat die Aktien mit der besten Rendite der letzten 12 Monate (ohne den letzten Monat) kaufen,
gleich gewichtet. Optional nur Aktien über ihrem 200-Tage-Schnitt und ein Marktfilter: liegt der
Gesamtmarkt (SPY) unter seinem 200-Tage-Schnitt, bleibt das Geld in bar.
Jeder Tag sieht nur Kurse bis zu diesem Tag.
"""
from __future__ import annotations

import copy
from datetime import date

from .broker.base import Bar

SLIPPAGE = 0.0005  # 0,05 % pro Kauf oder Verkauf


def _closes(bars: list[Bar]) -> tuple[list[date], list[float]]:
    return [b.time.date() for b in bars], [b.close for b in bars]


def run_momentum(bars: dict[str, list[Bar]], symbols: list[str], start: date, end: date, *,
                 budget: float = 300.0, deposit: float = 55.0, top_n: int = 4, lookback: int = 252,
                 skip: int = 21, abs_filter: bool = True, regime: str | None = "SPY",
                 benchmark: str | None = "URTH") -> dict:
    series = {s: _closes(bars[s]) for s in set(symbols) | {regime, benchmark} - {None} if bars.get(s)}
    index = {s: {d: i for i, d in enumerate(ds)} for s, (ds, _) in series.items()}
    ref = benchmark if benchmark in series else regime if regime in series else symbols[0]
    days = [d for d in series[ref][0] if start <= d <= end]

    def price(s: str, d: date) -> float | None:
        i = index[s].get(d)
        return series[s][1][i] if i is not None else None

    def hist(s: str, d: date) -> list[float]:
        i = index[s].get(d)
        return series[s][1][: i + 1] if i is not None else []

    def above_sma(s: str, d: date, n: int = 200) -> bool:
        c = hist(s, d)
        return len(c) >= n and c[-1] > sum(c[-n:]) / n

    cash, held, paid, units = budget, {}, budget, 0.0
    peak, max_dd, month, trades = 1.0, 0.0, None, 0
    year_end: dict[int, float] = {}
    contrib: dict[int, dict[str, float]] = {}  # Gewinn je Aktie und Jahr
    last: dict[str, float] = {}
    for d in days:
        m = d.year * 12 + d.month
        new_month = m != month
        if month is not None and new_month and deposit:
            cash += deposit
            paid += deposit
            if benchmark in series and price(benchmark, d):
                units += deposit / price(benchmark, d)
        if benchmark in series and not units and price(benchmark, d):
            units = budget / price(benchmark, d)
        month = m
        for s, q in held.items():
            if p := price(s, d):
                by = contrib.setdefault(d.year, {})
                by[s] = by.get(s, 0.0) + q * (p - last.get(s, p))
        last = {s: price(s, d) or last.get(s, 0.0) for s in symbols if s in series}
        if new_month:
            pick: list[str] = []
            slots = min(top_n, sum(1 for s in symbols if s in series and len(hist(s, d)) > lookback)) or top_n
            if not regime or regime not in series or above_sma(regime, d):
                scores = []
                for s in symbols:
                    c = hist(s, d)
                    if s not in series or len(c) < lookback + 1:
                        continue
                    score = c[-1 - skip] / c[-1 - lookback] - 1
                    if abs_filter and (score <= 0 or not above_sma(s, d)):
                        continue
                    scores.append((score, s))
                pick = [s for _, s in sorted(scores, reverse=True)[:top_n]]
            value = cash + sum(q * (price(s, d) or 0) for s, q in held.items())
            for s in list(held):  # verkaufen, was nicht mehr dabei ist
                if s not in pick and price(s, d):
                    cash += held.pop(s) * price(s, d) * (1 - SLIPPAGE)
                    trades += 1
            target = value / slots if pick else 0.0
            for s in pick:  # auf gleiche Gewichte bringen
                p = price(s, d)
                if not p:
                    continue
                diff = target - held.get(s, 0.0) * p
                if diff < -1:
                    q = -diff / p
                    held[s] -= q
                    cash += q * p * (1 - SLIPPAGE)
                    trades += 1
                elif diff > 1:
                    amount = min(diff, cash)
                    held[s] = held.get(s, 0.0) + amount * (1 - SLIPPAGE) / p
                    cash -= amount
                    trades += 1
        equity = cash + sum(q * (price(s, d) or hist(s, d)[-1]) for s, q in held.items())
        ratio = equity / paid
        peak = max(peak, ratio)
        max_dd = max(max_dd, 1 - ratio / peak)
        year_end[d.year] = equity
    final = cash + sum(q * hist(s, days[-1])[-1] for s, q in held.items())
    bench_final = units * price(benchmark, days[-1]) if benchmark in series else None
    return {"start": days[0], "end": days[-1], "paid_in": paid, "final": final, "return_pct": final / paid - 1,
            "max_drawdown_pct": max_dd, "trades": trades, "year_end": year_end, "contrib": contrib,
            "benchmark_return_pct": bench_final / paid - 1 if bench_final else None}


def compare_momentum(cfg, bars: dict[str, list[Bar]], start: date, cut: date, end: date,
                     sets: list[tuple[str, list[str]]]) -> list[str]:
    small, big = sets[0][1], sets[-2][1]  # aktuelle Watchlist und "Aktien ohne ETFs"
    variants = [
        (f"Top 4 aus {len(small)}, ohne Filter", small, dict(top_n=4, abs_filter=False, regime=None)),
        (f"Top 4 aus {len(small)} + Filter", small, dict(top_n=4)),
        (f"Top 4 aus {len(big)} + Filter", big, dict(top_n=4)),
        (f"Top 6 aus {len(big)} + Filter", big, dict(top_n=6)),
        (f"Top 4 aus {len(big)}, 6 Monate", big, dict(top_n=4, lookback=126)),
    ]
    base = dict(budget=cfg.risk.start_budget, deposit=cfg.risk.monthly_deposit, benchmark=cfg.benchmark)
    lines = ["MOMENTUM-ROTATION (monatlich die stärksten Aktien der letzten 12 Monate ohne letzten Monat, "
             "Filter = Aktie und Markt über 200-Tage-Schnitt)"]
    for name, syms, kw in variants:
        full = run_momentum(bars, syms, start, end, **base, **kw)
        a = run_momentum(bars, syms, start, cut, **base, **kw)
        b = run_momentum(bars, syms, cut, end, **base, **kw)
        lines.append(f"  {name:26} 3 J {full['return_pct']:+7.1%} (Rückg. {full['max_drawdown_pct']:4.0%}, "
                     f"{full['trades']:3d} Tr.) | A {a['return_pct']:+7.1%} (Rückg. {a['max_drawdown_pct']:4.0%}) "
                     f"| B {b['return_pct']:+7.1%} (Rückg. {b['max_drawdown_pct']:4.0%})")
    try:  # dieselbe Regel mit der echten Bot-Logik (Profil "momentum"), zur Kontrolle der Umsetzung
        from .backtest import _merge, run_backtest
        from .config import PROFILES
        mcfg = _merge(copy.deepcopy(cfg), PROFILES["momentum"])
        mcfg.watchlist = list(small)
        r = run_backtest(mcfg, bars, start, end)
        lines.append(f"  {'Bot-Profil momentum':26} 3 J {r['return_pct']:+7.1%} (Rückg. {r['max_drawdown_pct']:4.0%}, "
                     f"{r['trades']:3d} Tr.)")
    except Exception as e:
        lines.append(f"  Bot-Profil momentum: nicht berechenbar ({e})")
    lines += large_capital(cfg, bars, start, cut, end, small)
    return lines


def long_term(bars: dict[str, list[Bar]], small: list[str], big: list[str], benchmark: str | None) -> list[str]:
    """Langzeitvergleich ohne Einzahlungen, mit Ergebnis je Jahr.

    Wichtig ist die Zeile "alle ... gleich": Die Watchlist besteht aus heutigen Gewinnern. Was die Rotation
    wirklich beiträgt, ist nur der Abstand zu dieser Zeile, nicht der Abstand zum ETF.
    """
    first = max((b[0].time.date() for s in small if (b := bars.get(s))), default=None)
    if first is None:
        return ["LANGZEIT: keine Kursdaten"]
    start = date(first.year + 1, first.month, 1)  # 12 Monate Vorlauf für die erste Rotation
    start = date(start.year + (start.month == 12), start.month % 12 + 1, 1)
    end = max(b[-1].time.date() for s in small if (b := bars.get(s)))
    raw = dict(abs_filter=False, regime=None)
    variants = [
        (f"Top 4 aus {len(small)}", small, dict(top_n=4, **raw)),
        (f"Top 4 aus {len(small)} + Filter", small, dict(top_n=4)),
        (f"alle {len(small)} gleich", small, dict(top_n=len(small), **raw)),
        (f"Top 4 aus {len(big)}", big, dict(top_n=4, **raw)),
        (f"Top 10 aus {len(big)}", big, dict(top_n=10, **raw)),
        (f"Top 10 aus {len(big)} + Filter", big, dict(top_n=10)),
        (f"alle {len(big)} gleich", big, dict(top_n=len(big), **raw)),
    ]
    variants += [(f"{s} halten", [s], dict(top_n=1, lookback=1, skip=0, **raw))
                 for s in dict.fromkeys(("SPY", benchmark)) if s and bars.get(s)]
    lines = [f"LANGZEIT {start} bis {end} (ohne Einzahlungen, Watchlist aus heutiger Sicht gewählt = zu schön)"]
    for name, syms, kw in variants:
        r = run_momentum(bars, syms, start, end, budget=10_000.0, deposit=0.0, benchmark=benchmark, **kw)
        years = max((r["end"] - r["start"]).days / 365.25, 0.1)
        prev, per_year = 10_000.0, []
        for y, v in sorted(r["year_end"].items()):
            per_year.append(f"{y % 100:02d} {v / prev - 1:+.0%}")
            prev = v
        lines.append(f"  {name:24} {(1 + r['return_pct']) ** (1 / years) - 1:+6.1%} pro Jahr, Rückg. "
                     f"{r['max_drawdown_pct']:4.0%}, {r['trades']:4d} Tr. | {' '.join(per_year)}")
        if len(syms) == len(big) and kw["top_n"] == 10 and kw.get("regime", "") is None:
            y = r["end"].year
            begin = r["year_end"].get(y - 1, 10_000.0)
            best = sorted(r["contrib"].get(y, {}).items(), key=lambda kv: -kv[1])
            lines.append(f"  Beiträge {y} zu {name}: " + ", ".join(f"{s} {v / begin:+.1%}" for s, v in best))
    # Tagessprünge über 30 % können Datenfehler sein (z.B. ein nicht bereinigter Split)
    jumps = [f"{s} {b.time.date()} {b.close / a.close - 1:+.0%}" for s in big for a, b in zip(bars.get(s, []), bars.get(s, [])[1:])
             if a.close and abs(b.close / a.close - 1) > 0.30]
    lines.append("  Tagessprünge über 30 %: " + (", ".join(jumps) or "keine"))
    return lines


BIG_BUDGET = 23_000.0  # ca. 20.000 € (Kurs 1,15), ohne monatliche Einzahlung


def large_capital(cfg, bars, start: date, cut: date, end: date, symbols: list[str],
                  budget: float = BIG_BUDGET) -> list[str]:
    """Bot-Profil momentum mit großem Startkapital, Ergebnis und größter Rückgang auch in Dollar."""
    from .backtest import _merge, run_backtest
    from .config import PROFILES
    lines = [f"GROSSES KAPITAL (Bot-Profil momentum, Start {budget:,.0f} $, keine Einzahlungen, gegen "
             f"{cfg.benchmark} mit gleichem Startbetrag)"]
    try:
        mcfg = _merge(copy.deepcopy(cfg), PROFILES["momentum"])
        mcfg.watchlist = list(symbols)
        mcfg.risk.start_budget, mcfg.risk.monthly_deposit, mcfg.risk.extra_deposits = budget, 0.0, 0.0
        for name, a, b in (("3 J", start, end), ("A", start, cut), ("B", cut, end)):
            r = run_backtest(mcfg, bars, a, b)
            bench = (f" | {cfg.benchmark} {r['benchmark_final']:,.0f} $ ({r['benchmark_return_pct']:+.1%}, "
                     f"größter Rückgang {r['benchmark_drawdown_abs']:,.0f} $)") if r.get("benchmark_final") else ""
            lines.append(f"  {name:3} {r['start']}..{r['end']}: Bot {r['final']:,.0f} $ ({r['return_pct']:+.1%}, "
                         f"größter Rückgang {r['max_drawdown_pct']:.0%} = {r['max_drawdown_abs']:,.0f} $, "
                         f"{r['trades']} Tr.){bench}")
    except Exception as e:
        lines.append(f"  nicht berechenbar ({e})")
    return lines
