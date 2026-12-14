"""Risk management, live account risk calculations, and pre-trade guards for Vest Markets."""

from dataclasses import asdict, dataclass
import os
from typing import Any


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    return float(raw) if raw else default


@dataclass
class RiskLimits:
    """Configurable pre-trade risk limits and kill switch."""

    max_order_notional_usd: float = 250.0
    min_drawdown_buffer_usd: float = 150.0
    max_daily_loss_usd: float = 300.0
    max_account_leverage: float = 5.0
    max_symbol_exposure_usd: float = 1500.0
    kill_switch_active: bool = False

    @classmethod
    def from_env(cls) -> "RiskLimits":
        return cls(
            max_order_notional_usd=_float_env("VEST_MAX_ORDER_USD", 250.0),
            min_drawdown_buffer_usd=_float_env("VEST_MIN_DRAWDOWN_BUFFER_USD", 150.0),
            max_daily_loss_usd=_float_env("VEST_MAX_DAILY_LOSS_USD", 300.0),
            max_account_leverage=_float_env("VEST_MAX_ACCOUNT_LEVERAGE", 5.0),
            max_symbol_exposure_usd=_float_env("VEST_MAX_SYMBOL_EXPOSURE_USD", 1500.0),
            kill_switch_active=os.environ.get("VEST_KILL_SWITCH", "").strip().lower() in ("1", "true", "yes"),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _to_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val) if val is not None and val != "" else default
    except (TypeError, ValueError):
        return default


def _extract_mid_and_funding(symbol: str, live_prices: dict[str, Any], live_books: dict[str, Any] | None = None) -> tuple[float | None, float]:
    sym = symbol.upper()
    mid: float | None = None
    funding = 0.0

    if live_books and sym in live_books:
        book_data = (live_books[sym].get("data") or {}).get("data") if isinstance(live_books[sym], dict) else None
        if isinstance(book_data, dict) and book_data.get("mid") is not None:
            mid = _to_float(book_data.get("mid"), 0.0) or None

    if sym in live_prices:
        tk = (live_prices[sym].get("data") or {}).get("data") if isinstance(live_prices[sym], dict) else None
        if isinstance(tk, dict):
            if mid is None:
                mid = _to_float(tk.get("markPrice") or tk.get("indexPrice"), 0.0) or None
            funding = _to_float(tk.get("oneHrFundingRate"), 0.0)

    return mid, funding


def compute_account_risk(
    account_bundle: dict[str, Any],
    live_prices: dict[str, Any] | None = None,
    live_books: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute live Vest equity, drawdown buffer, account health, leverage, funding, and fail prices."""
    prices = live_prices or {}
    books = live_books or {}

    bal_info = account_bundle.get("account_balance") or {}
    ws_data = ((account_bundle.get("live_ws_state") or {}).get("data") or {}).get("data") or {}
    cap_plan = account_bundle.get("capital_plan") or (
        ((account_bundle.get("live_capital_ws") or {}).get("data") or {}).get("data") or {}
    )

    free_balance = _to_float(
        (ws_data.get("final_balance") or {}).get("amount") if isinstance(ws_data.get("final_balance"), dict) else None,
        _to_float(bal_info.get("amount"), 0.0),
    )
    open_positions = account_bundle.get("open_positions") or ws_data.get("positions") or []

    pos_collateral = _to_float(ws_data.get("positions_collateral"), 0.0)
    if pos_collateral == 0.0 and open_positions:
        pos_collateral = sum(_to_float(p.get("collateral"), 0.0) for p in open_positions)
    ord_collateral = _to_float(ws_data.get("orders_collateral"), 0.0)
    equity_before_pnl = free_balance + pos_collateral + ord_collateral

    initial_capital = _to_float(cap_plan.get("initial_capital"), 0.0)
    max_dd_limit = _to_float(cap_plan.get("max_drawdown_limit"), 0.0)

    total_unr_pnl = 0.0
    total_notional = 0.0
    total_hourly_funding = 0.0
    exposure_by_symbol: dict[str, float] = {}
    positions_risk: list[dict[str, Any]] = []

    for pos in open_positions:
        sym = str(pos.get("symbol") or "").upper()
        side = str(pos.get("side") or "").lower()
        qty = _to_float(pos.get("quantity"), 0.0)
        open_px = _to_float(pos.get("openPrice") or pos.get("open_price"), 0.0)
        collat = _to_float(pos.get("collateral"), 0.0)
        mid, one_hr_funding = _extract_mid_and_funding(sym, prices, books)
        ref_px = mid if mid is not None else open_px

        if side == "short":
            unr_pnl = (open_px - ref_px) * qty
            hourly_funding = (qty * ref_px) * one_hr_funding
        else:
            unr_pnl = (ref_px - open_px) * qty
            hourly_funding = -(qty * ref_px) * one_hr_funding

        notional = qty * ref_px
        total_unr_pnl += unr_pnl
        total_notional += notional
        total_hourly_funding += hourly_funding
        exposure_by_symbol[sym] = round(exposure_by_symbol.get(sym, 0.0) + notional, 2)

        fail_price: float | None = None
        if max_dd_limit > 0 and qty > 0:
            buffer_at_open = equity_before_pnl - max_dd_limit
            if side == "short":
                fail_price = round(open_px + (buffer_at_open / qty), 4)
            else:
                fail_price = round(max(0.0, open_px - (buffer_at_open / qty)), 4)

        positions_risk.append(
            {
                "symbol": sym,
                "side": side,
                "quantity": qty,
                "open_price": open_px,
                "mark_or_mid_price": ref_px,
                "notional_usd": round(notional, 2),
                "unrealized_pnl_usd": round(unr_pnl, 2),
                "pnl_pct": round((unr_pnl / collat) * 100, 2) if collat > 0 else None,
                "est_hourly_funding_usd": round(hourly_funding, 4),
                "fail_price": fail_price,
            }
        )

    account_value = equity_before_pnl + total_unr_pnl
    max_dd_left = (account_value - max_dd_limit) if max_dd_limit > 0 else None
    dd_budget = (initial_capital - max_dd_limit) if (initial_capital > 0 and max_dd_limit > 0) else None
    account_health_pct = (
        round((max_dd_left / dd_budget) * 100, 1)
        if (max_dd_left is not None and dd_budget and dd_budget > 0)
        else None
    )
    account_leverage = round(total_notional / account_value, 2) if account_value > 0 else None

    return {
        "account_id": account_bundle.get("account_id"),
        "name": account_bundle.get("name"),
        "free_balance_usd": round(free_balance, 2),
        "positions_collateral_usd": round(pos_collateral, 2),
        "orders_collateral_usd": round(ord_collateral, 2),
        "unrealized_pnl_usd": round(total_unr_pnl, 2),
        "account_value_usd": round(account_value, 2),
        "initial_capital_usd": round(initial_capital, 2) if initial_capital > 0 else None,
        "max_drawdown_limit_usd": round(max_dd_limit, 2) if max_dd_limit > 0 else None,
        "max_drawdown_left_usd": round(max_dd_left, 2) if max_dd_left is not None else None,
        "account_health_pct": account_health_pct,
        "total_notional_usd": round(total_notional, 2),
        "account_leverage": account_leverage,
        "est_hourly_funding_usd": round(total_hourly_funding, 4),
        "exposure_by_symbol_usd": exposure_by_symbol,
        "positions_risk": positions_risk,
    }


def evaluate_pre_trade_risk(
    limits: RiskLimits,
    account_risk: dict[str, Any] | None,
    symbol: str,
    side: str,
    size: float,
    price: float,
    reduce_only: bool = False,
) -> dict[str, Any]:
    """Check an order against RiskLimits; reduce_only orders bypass risk-increasing blocks."""
    reasons: list[str] = []
    side_norm = side.strip().lower()
    if side_norm not in ("buy", "sell"):
        reasons.append(f"Invalid side {side!r}; must be 'buy' or 'sell'.")
    if price <= 0 or size <= 0:
        reasons.append("price and size must be positive numbers.")

    notional = round(price * size, 2)
    sym = symbol.strip().upper()
    risk = account_risk or {}
    acct_val = _to_float(risk.get("account_value_usd"), 0.0)
    cur_notional = _to_float(risk.get("total_notional_usd"), 0.0)
    cur_sym_exp = _to_float((risk.get("exposure_by_symbol_usd") or {}).get(sym), 0.0)
    projected_notional = cur_notional + notional
    projected_sym_exp = round(cur_sym_exp + notional, 2)
    projected_lev = round(projected_notional / acct_val, 2) if acct_val > 0 else None

    if not reduce_only and not reasons:
        if limits.kill_switch_active:
            reasons.append("Kill switch is active; new non-reduce-only orders are blocked.")
        if notional > limits.max_order_notional_usd:
            reasons.append(
                f"Order notional ${notional:.2f} exceeds max_order_notional_usd ${limits.max_order_notional_usd:.2f}."
            )
        dd_left = risk.get("max_drawdown_left_usd")
        if dd_left is not None and _to_float(dd_left) < limits.min_drawdown_buffer_usd:
            reasons.append(
                f"Drawdown buffer ${_to_float(dd_left):.2f} is below min_drawdown_buffer_usd ${limits.min_drawdown_buffer_usd:.2f}."
            )
        unr_pnl = _to_float(risk.get("unrealized_pnl_usd"), 0.0)
        if unr_pnl < 0 and abs(unr_pnl) >= limits.max_daily_loss_usd:
            reasons.append(
                f"Unrealized loss ${abs(unr_pnl):.2f} exceeds max_daily_loss_usd ${limits.max_daily_loss_usd:.2f}."
            )
        if projected_lev is not None and projected_lev > limits.max_account_leverage:
            reasons.append(
                f"Projected leverage {projected_lev:.2f}x exceeds max_account_leverage {limits.max_account_leverage:.2f}x."
            )
        if projected_sym_exp > limits.max_symbol_exposure_usd:
            reasons.append(
                f"Projected {sym} exposure ${projected_sym_exp:.2f} exceeds max_symbol_exposure_usd ${limits.max_symbol_exposure_usd:.2f}."
            )

    return {
        "allowed": len(reasons) == 0,
        "reasons": reasons,
        "order_notional_usd": notional,
        "projected_leverage": projected_lev,
        "projected_symbol_exposure_usd": projected_sym_exp,
    }
