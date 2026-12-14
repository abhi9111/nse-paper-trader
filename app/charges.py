"""Realistic Indian equity transaction cost model (STT, exchange, SEBI, stamp, GST)."""

from dataclasses import dataclass


@dataclass(frozen=True)
class TradeCharges:
    brokerage: float
    stt: float
    exchange_fee: float
    sebi_fee: float
    stamp_duty: float
    gst: float
    total: float


def calculate_equity_charges(side: str, turnover: float) -> TradeCharges:
    """Compute realistic NSE equity delivery charges for a BUY or SELL order."""
    if turnover <= 0:
        return TradeCharges(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    normalized_side = side.upper()
    brokerage = 0.0  # Zero-brokerage equity delivery model (e.g., Zerodha/Groww style)
    stt = round(turnover * 0.001, 2)  # 0.1% STT on buy & sell for equity delivery
    exchange_fee = round(turnover * 0.0000297, 2)  # NSE txn charge ~0.00297%
    sebi_fee = round(turnover * 0.000001, 2)  # Rs 10 per crore
    stamp_duty = round(turnover * 0.00015, 2) if normalized_side == "BUY" else 0.0
    gst = round((brokerage + exchange_fee + sebi_fee) * 0.18, 2)
    total = round(brokerage + stt + exchange_fee + sebi_fee + stamp_duty + gst, 2)

    return TradeCharges(
        brokerage=brokerage,
        stt=stt,
        exchange_fee=exchange_fee,
        sebi_fee=sebi_fee,
        stamp_duty=stamp_duty,
        gst=gst,
        total=total,
    )
