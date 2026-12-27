"""Alpaca-Anbindung (Paper oder Live). Unterstützt Bruchteilsaktien über Betragsorders."""
from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timedelta, timezone

from alpaca.common.exceptions import APIError
from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.historical.news import NewsClient
from alpaca.data.requests import NewsRequest, StockBarsRequest, StockLatestTradeRequest
from alpaca.data.timeframe import TimeFrame
from alpaca.trading.client import TradingClient
from alpaca.trading.enums import OrderSide, OrderType, QueryOrderStatus, TimeInForce
from alpaca.trading.requests import GetOrdersRequest, MarketOrderRequest, StopOrderRequest
from requests.adapters import HTTPAdapter

from .base import Account, Bar, Broker, Fill, Position

log = logging.getLogger(__name__)
HTTP_TIMEOUT = (10, 60)  # Sekunden für Verbindung und Antwort
FINAL = ("filled", "canceled", "rejected", "expired")


class _TimeoutAdapter(HTTPAdapter):
    """alpaca-py setzt kein Zeitlimit: ohne diesen Adapter kann eine hängende Verbindung den Bot für immer anhalten."""

    def send(self, request, **kw):
        if kw.get("timeout") is None:
            kw["timeout"] = HTTP_TIMEOUT
        return super().send(request, **kw)


class AlpacaBroker(Broker):
    def __init__(self, key: str | None, secret: str | None, paper: bool = True):
        if not key or not secret:
            raise SystemExit("Alpaca-Schlüssel fehlen: in der Add-on-Konfiguration bzw. in .env eintragen.")
        self.paper = paper
        self.trading = TradingClient(key, secret, paper=paper)
        self.data = StockHistoricalDataClient(key, secret)
        self.news = NewsClient(key, secret)
        for client in (self.trading, self.data, self.news):
            client._session.mount("https://", _TimeoutAdapter())

    def account(self) -> Account:
        a = self.trading.get_account()
        return Account(cash=float(a.cash), equity=float(a.equity), buying_power=float(a.buying_power))

    def positions(self) -> dict[str, Position]:
        return {
            p.symbol: Position(p.symbol, float(p.qty), float(p.avg_entry_price), float(p.current_price))
            for p in self.trading.get_all_positions()
        }

    def daily_bars(self, symbol: str, days: int) -> list[Bar]:
        req = StockBarsRequest(
            symbol_or_symbols=symbol,
            timeframe=TimeFrame.Day,
            start=datetime.now(timezone.utc) - timedelta(days=int(days * 1.6) + 5),
            feed=DataFeed.IEX,  # kostenloser Datenfeed
            adjustment=Adjustment.ALL,  # wie im Backtest: sonst sieht ein Aktiensplit wie ein Kurssturz aus
        )
        bars = self.data.get_stock_bars(req).data.get(symbol, [])
        return [Bar(b.timestamp, b.open, b.high, b.low, b.close, b.volume) for b in bars][-days:]

    def history(self, symbols: list[str], start: datetime, feed: DataFeed = DataFeed.IEX) -> dict[str, list[Bar]]:
        """Tageskurse seit start, um Splits und Dividenden bereinigt (für den Backtest).

        DataFeed.SIP (alle US-Börsen) reicht bis 2016 zurück und ist kostenlos, solange die letzten 15 min fehlen.
        """
        end = datetime.now(timezone.utc) - timedelta(minutes=20) if feed == DataFeed.SIP else None
        out: dict[str, list[Bar]] = {}
        for k in range(0, len(symbols), 10):  # in Paketen, damit der Speicher auf dem Pi reicht
            chunk = symbols[k:k + 10]
            req = StockBarsRequest(symbol_or_symbols=chunk, timeframe=TimeFrame.Day, start=start, end=end,
                                   feed=feed, adjustment=Adjustment.ALL)
            data = self.data.get_stock_bars(req).data
            for s in chunk:
                out[s] = [Bar(b.timestamp, b.open, b.high, b.low, b.close, b.volume) for b in data.get(s, [])]
        return out

    def last_price(self, symbol: str) -> float:
        req = StockLatestTradeRequest(symbol_or_symbols=symbol, feed=DataFeed.IEX)
        return float(self.data.get_stock_latest_trade(req)[symbol].price)

    def market_open(self) -> bool:
        return bool(self.trading.get_clock().is_open)

    def minutes_to_close(self, now: datetime | None = None) -> float:
        clock = self.trading.get_clock()
        return (clock.next_close - (now or clock.timestamp)).total_seconds() / 60

    def intraday_bars(self, symbols: list[str], now: datetime | None = None, days: int = 0) -> dict[str, list[Bar]]:
        """5-Minuten-Kerzen ab Handelsbeginn heute (bzw. der letzten `days` Tage für den Backtest)."""
        from zoneinfo import ZoneInfo
        from alpaca.data.timeframe import TimeFrameUnit
        ny = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York"))
        start = ny.replace(hour=9, minute=30, second=0, microsecond=0) - timedelta(days=days)
        out: dict[str, list[Bar]] = {}
        # in Paketen abrufen, damit bei vielen Werten (Backtest) nicht alles auf einmal im Speicher liegt
        for k in range(0, len(symbols), 20):
            chunk = symbols[k:k + 20]
            req = StockBarsRequest(symbol_or_symbols=chunk, timeframe=TimeFrame(5, TimeFrameUnit.Minute),
                                   start=start, feed=DataFeed.IEX, adjustment=Adjustment.SPLIT)
            data = self.data.get_stock_bars(req).data
            for s in chunk:
                out[s] = [Bar(b.timestamp, b.open, b.high, b.low, b.close, b.volume) for b in data.get(s, [])]
            del data
        return out

    def _submit(self, req):
        """Order senden. Bricht die Verbindung dabei ab, nachsehen, ob sie trotzdem angekommen ist.

        Sonst würde der Bot eine ausgeführte Order nicht verbuchen und im nächsten Zyklus noch einmal kaufen.
        """
        req.client_order_id = f"tb-{uuid.uuid4().hex}"
        try:
            return self.trading.submit_order(req)
        except APIError:
            raise
        except Exception as e:
            log.warning("Verbindung beim Senden der Order %s abgebrochen (%s), prüfe Status", req.symbol, e)
            for _ in range(5):
                time.sleep(2)
                try:
                    return self.trading.get_order_by_client_id(req.client_order_id)
                except APIError as err:
                    not_found = err.status_code == 404
                except Exception:
                    not_found = False
            if not_found:  # Alpaca kennt die Order nicht: sie ist nie angekommen
                log.warning("Order %s nicht angekommen, neuer Versuch im nächsten Zyklus", req.symbol)
                return None
            raise

    def _poll(self, order_id, timeout: float):
        """Order bis zum Endzustand beobachten. Einzelne Verbindungsfehler werden überbrückt."""
        deadline, o = time.time() + timeout, None
        while time.time() < deadline:
            try:
                o = self.trading.get_order_by_id(order_id)
                if o.status in FINAL:
                    return o
            except Exception as e:
                log.warning("Orderstatus nicht abrufbar (%s), versuche es weiter", e)
            time.sleep(1)
        return o

    def _wait_fill(self, order_id, timeout: float = 30.0):
        """Wartet auf die Ausführung. Ein nicht ausgeführter Rest wird storniert, damit er nicht unbemerkt nachläuft."""
        o = self._poll(order_id, timeout)
        if o is not None and o.status in FINAL:
            return o
        try:
            self.trading.cancel_order_by_id(order_id)
        except Exception as e:  # z.B. gerade doch noch ausgeführt
            log.warning("Order %s nicht stornierbar: %s", order_id, e)
        o = self._poll(order_id, 60) or o
        if o is None:
            raise ConnectionError(f"Status der Order {order_id} unbekannt")
        return o

    def _execute(self, req, what: str):
        """Order senden und abwarten. None, wenn nichts ausgeführt wurde."""
        try:
            sent = self._submit(req)
            o = self._wait_fill(sent.id) if sent is not None else None
        except APIError as e:
            log.error("%s %s abgelehnt: %s", what, req.symbol, e)
            return None
        if o is None or not o.filled_qty or float(o.filled_qty) == 0:
            log.warning("%s %s nicht ausgeführt (Status %s)", what, req.symbol, o.status if o else "nicht angekommen")
            return None
        return o

    def buy_notional(self, symbol: str, amount: float) -> Fill | None:
        # Alpaca lehnt Käufe ab, solange eine Verkaufs-Stop-Order offen ist ("wash trade").
        # Beim Nachkauf daher erst den Stop entfernen, der Bot setzt ihn danach neu.
        if any(o.side == OrderSide.SELL for o in self._open_orders(symbol)):
            self._cancel_open(symbol)
        req = MarketOrderRequest(
            symbol=symbol, notional=round(amount, 2), side=OrderSide.BUY, time_in_force=TimeInForce.DAY
        )
        o = self._execute(req, "Kauf")
        return Fill(symbol, "buy", float(o.filled_qty), float(o.filled_avg_price)) if o else None

    def _open_orders(self, symbol: str):
        return self.trading.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol]))

    def _cancel_open(self, symbol: str) -> None:
        for o in self._open_orders(symbol):
            try:
                self.trading.cancel_order_by_id(o.id)
            except APIError as e:
                log.warning("Order %s für %s nicht stornierbar: %s", o.id, symbol, e)
        # Alpaca gibt die Stückzahl erst frei, wenn die Stornierung durch ist (dauert manchmal mehrere Sekunden)
        for _ in range(10):
            time.sleep(1)
            if not self._open_orders(symbol):
                return
        log.warning("Offene Orders für %s nach 10 s noch nicht storniert", symbol)

    def cancel_orders(self, symbol: str) -> None:
        self._cancel_open(symbol)

    def ensure_stop(self, symbol: str, qty: float, stop_price: float) -> None:
        """Hält genau eine Stop-Order beim Broker aktuell. Gültig bis Handelsschluss, wird täglich erneuert."""
        stop_price = round(stop_price, 2)
        stops = [o for o in self._open_orders(symbol) if o.type == OrderType.STOP]
        same_qty = stops and any(abs(float(stops[0].qty or 0) - q) < 1e-6 for q in (round(qty, 9), float(int(qty))))
        if stops and same_qty and abs(float(stops[0].stop_price) - stop_price) / stop_price < 0.005:
            return
        if stops:
            self._cancel_open(symbol)
        for q in (round(qty, 9), float(int(qty))):  # Bruchteile, sonst nur ganze Stücke
            if q <= 0:
                continue
            req = StopOrderRequest(symbol=symbol, qty=q, side=OrderSide.SELL,
                                   time_in_force=TimeInForce.DAY, stop_price=stop_price)
            try:
                self.trading.submit_order(req)
                log.info("Stop-Order bei Alpaca: %s %.4f Stück, Stopp bei %.2f", symbol, q, stop_price)
                return
            except APIError as e:
                log.warning("Stop-Order %s (%.4f Stück) abgelehnt: %s", symbol, q, e)
        log.warning("Kein Stop beim Broker für %s, der Bot überwacht selbst", symbol)

    def last_sell_fill(self, symbol: str, since: datetime | None = None) -> Fill | None:
        orders = self.trading.get_orders(GetOrdersRequest(
            status=QueryOrderStatus.CLOSED, symbols=[symbol], side=OrderSide.SELL, limit=5, after=since))
        filled = [o for o in orders if o.filled_qty and float(o.filled_qty) > 0]
        if not filled:
            return None
        o = filled[0]
        return Fill(symbol, "sell", float(o.filled_qty), float(o.filled_avg_price))

    def sell_qty(self, symbol: str, qty: float) -> Fill | None:
        self._cancel_open(symbol)  # Stop-Order blockiert sonst die Stückzahl
        req = MarketOrderRequest(
            symbol=symbol, qty=round(qty, 6), side=OrderSide.SELL, time_in_force=TimeInForce.DAY
        )
        o = self._execute(req, "Teilverkauf")
        return Fill(symbol, "sell", float(o.filled_qty), float(o.filled_avg_price)) if o else None

    def sell_all(self, symbol: str) -> Fill | None:
        self._cancel_open(symbol)
        try:
            qty = float(self.trading.get_open_position(symbol).qty)
        except APIError as e:
            log.error("Verkauf %s fehlgeschlagen: %s", symbol, e)
            return None
        o = self._execute(MarketOrderRequest(symbol=symbol, qty=qty, side=OrderSide.SELL,
                                             time_in_force=TimeInForce.DAY), "Verkauf")
        if not o:
            return None
        filled = float(o.filled_qty)
        return Fill(symbol, "sell", filled, float(o.filled_avg_price), max(0.0, qty - filled))

    def fetch_news(self, symbols: list[str], since: datetime, limit: int = 500) -> list[dict]:
        try:
            res = self.news.get_news(NewsRequest(symbols=",".join(symbols), start=since, limit=limit))
        except APIError as e:
            log.warning("Alpaca-News nicht abrufbar: %s", e)
            return []
        return [
            {
                "id": f"alpaca-{n.id}",
                "time": n.created_at,
                "headline": n.headline,
                "summary": n.summary or "",
                "source": n.source,
                "url": n.url,
                "symbols": list(n.symbols),
            }
            for n in res.data.get("news", [])
        ]
