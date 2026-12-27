"""Broker-Schnittstelle: so kann Alpaca später z.B. durch Interactive Brokers ersetzt werden."""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime


@dataclass
class Account:
    cash: float
    equity: float
    buying_power: float


@dataclass
class Position:
    symbol: str
    qty: float
    avg_entry_price: float
    current_price: float

    @property
    def market_value(self) -> float:
        return self.qty * self.current_price

    @property
    def pnl_pct(self) -> float:
        return self.current_price / self.avg_entry_price - 1 if self.avg_entry_price else 0.0


@dataclass
class Bar:
    time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass
class Fill:
    symbol: str
    side: str
    qty: float
    price: float
    remaining: float = 0.0  # Verkauf nur teilweise ausgeführt: so viele Stück liegen noch im Depot

    @property
    def sold_fraction(self) -> float:
        return self.qty / (self.qty + self.remaining) if self.remaining > 1e-6 else 1.0


class Broker(ABC):
    @abstractmethod
    def account(self) -> Account: ...

    @abstractmethod
    def positions(self) -> dict[str, Position]: ...

    @abstractmethod
    def daily_bars(self, symbol: str, days: int) -> list[Bar]: ...

    @abstractmethod
    def last_price(self, symbol: str) -> float: ...

    @abstractmethod
    def market_open(self) -> bool: ...

    @abstractmethod
    def buy_notional(self, symbol: str, amount: float) -> Fill | None: ...

    @abstractmethod
    def sell_all(self, symbol: str) -> Fill | None: ...

    def sell_qty(self, symbol: str, qty: float) -> Fill | None:
        """Teilverkauf. Broker ohne Teilverkauf geben None zurück."""
        return None

    def fetch_news(self, symbols: list[str], since: datetime, limit: int = 500) -> list[dict]:
        return []

    # Schutz beim Broker (greift auch, wenn der Bot nicht läuft). Standard: nicht unterstützt.
    def ensure_stop(self, symbol: str, qty: float, stop_price: float) -> None:
        pass

    def cancel_orders(self, symbol: str) -> None:
        """Offene Orders (z.B. alte Stop-Orders) stornieren. Standard: nichts zu tun."""

    def last_sell_fill(self, symbol: str, since: datetime | None = None) -> Fill | None:
        """Letzter ausgeführter Verkauf, z.B. durch eine Stop-Order beim Broker."""
        return None
