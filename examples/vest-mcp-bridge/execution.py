"""Execution engine with idempotent order tracking, reconciliation, and TWAP Market / TWAP Limit."""

import asyncio
from dataclasses import asdict, dataclass, field
import time
from typing import Any, Awaitable, Callable
import uuid

from risk import RiskLimits, evaluate_pre_trade_risk


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class OrderRecord:
    client_order_id: str
    symbol: str
    side: str
    order_type: str
    size: float
    price: float
    reduce_only: bool
    dry_run: bool
    status: str = "pending"
    created_at_ms: int = field(default_factory=_now_ms)
    updated_at_ms: int = field(default_factory=_now_ms)
    tp_price: float | None = None
    sl_price: float | None = None
    result: dict[str, Any] | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TwapPlan:
    twap_id: str
    symbol: str
    side: str
    mode: str  # "twap_limit" | "twap_market"
    total_size: float
    slices: int
    interval_seconds: float
    limit_price: float | None = None
    price_offset_bps: float = 0.0
    max_slippage_bps: float = 15.0
    reduce_only: bool = False
    dry_run: bool = True
    status: str = "running"
    created_at_ms: int = field(default_factory=_now_ms)
    updated_at_ms: int = field(default_factory=_now_ms)
    slices_executed: int = 0
    filled_size: float = 0.0
    slice_results: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ExecutionEngine:
    """Manages pre-trade risk-checked orders, idempotency, reconciliation, and TWAP schedules."""

    def __init__(self, limits: RiskLimits | None = None) -> None:
        self.limits = limits or RiskLimits.from_env()
        self.orders: dict[str, OrderRecord] = {}
        self.twaps: dict[str, TwapPlan] = {}
        self._twap_tasks: dict[str, asyncio.Task] = {}

    def update_limits(self, **kwargs: Any) -> dict[str, Any]:
        for k, v in kwargs.items():
            if v is not None and hasattr(self.limits, k):
                setattr(self.limits, k, v)
        return self.limits.to_dict()

    async def submit_order(
        self,
        *,
        symbol: str,
        side: str,
        size: float,
        price: float,
        place_fn: Callable[..., Awaitable[dict[str, Any]]],
        account_risk: dict[str, Any] | None = None,
        order_type: str = "limit",
        reduce_only: bool = False,
        dry_run: bool = True,
        client_order_id: str | None = None,
        tp_price: float | None = None,
        sl_price: float | None = None,
    ) -> dict[str, Any]:
        cid = client_order_id or f"vest-{uuid.uuid4().hex[:12]}"
        if cid in self.orders:
            return {"deduplicated": True, "order": self.orders[cid].to_dict()}

        rec = OrderRecord(
            client_order_id=cid,
            symbol=symbol.strip().upper(),
            side=side.strip().lower(),
            order_type=order_type,
            size=size,
            price=price,
            reduce_only=reduce_only,
            dry_run=dry_run,
            tp_price=tp_price,
            sl_price=sl_price,
        )
        self.orders[cid] = rec

        check = evaluate_pre_trade_risk(
            self.limits, account_risk, rec.symbol, rec.side, size, price, reduce_only=reduce_only
        )
        if not check["allowed"]:
            rec.status = "rejected"
            rec.error = "; ".join(check["reasons"])
            rec.updated_at_ms = _now_ms()
            return {"error": rec.error, "risk_check": check, "order": rec.to_dict()}

        try:
            res = await place_fn(
                symbol=rec.symbol,
                side=rec.side,
                size=size,
                price=price,
                reduce_only=reduce_only,
                dry_run=dry_run,
            )
            rec.result = res
            if isinstance(res, dict) and res.get("error"):
                rec.status = "failed"
                rec.error = str(res["error"])
            else:
                rec.status = "dry_run" if dry_run else "submitted"
            rec.updated_at_ms = _now_ms()
            return {"risk_check": check, "order": rec.to_dict(), "execution": res}
        except Exception as exc:
            rec.status = "failed"
            rec.error = str(exc)
            rec.updated_at_ms = _now_ms()
            return {"error": str(exc), "risk_check": check, "order": rec.to_dict()}

    def reconcile_orders(self, open_orders: list[dict[str, Any]]) -> dict[str, Any]:
        """Reconcile tracked submitted orders against live open orders from Vest."""
        live_symbols = {str(o.get("symbol") or "").upper() for o in open_orders}
        updated = 0
        for rec in self.orders.values():
            if rec.status == "submitted" and rec.symbol not in live_symbols:
                rec.status = "filled_or_closed"
                rec.updated_at_ms = _now_ms()
                updated += 1
        return {"reconciled": updated, "tracked_orders": len(self.orders)}

    def list_orders(self, status: str | None = None) -> list[dict[str, Any]]:
        out = [r.to_dict() for r in self.orders.values()]
        if status:
            want = status.strip().lower()
            out = [r for r in out if r["status"] == want]
        return out

    def _compute_slice_price(self, plan: TwapPlan, ref_price: float) -> float | None:
        if plan.mode == "twap_market":
            bps = abs(plan.max_slippage_bps) / 10000.0
            px = ref_price * (1.0 + bps) if plan.side == "buy" else ref_price * (1.0 - bps)
        else:
            bps = plan.price_offset_bps / 10000.0
            px = ref_price * (1.0 + bps)

        if plan.limit_price is not None:
            if plan.side == "buy" and px > plan.limit_price:
                if plan.mode == "twap_market":
                    return None
                px = plan.limit_price
            elif plan.side == "sell" and px < plan.limit_price:
                if plan.mode == "twap_market":
                    return None
                px = plan.limit_price
        return round(px, 6)

    def start_twap(
        self,
        *,
        symbol: str,
        side: str,
        total_size: float,
        slices: int,
        interval_seconds: float,
        mode: str,
        price_fn: Callable[[str], float | None],
        place_fn: Callable[..., Awaitable[dict[str, Any]]],
        risk_fn: Callable[[], dict[str, Any] | None],
        limit_price: float | None = None,
        price_offset_bps: float = 0.0,
        max_slippage_bps: float = 15.0,
        reduce_only: bool = False,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        mode_norm = mode.strip().lower()
        if mode_norm not in ("twap_limit", "twap_market"):
            return {"error": f"Invalid mode {mode!r}; must be 'twap_limit' or 'twap_market'."}
        side_norm = side.strip().lower()
        if side_norm not in ("buy", "sell"):
            return {"error": f"Invalid side {side!r}; must be 'buy' or 'sell'."}
        if total_size <= 0 or slices < 1 or interval_seconds < 0:
            return {"error": "total_size must be > 0, slices >= 1, and interval_seconds >= 0."}

        twap_id = f"twap-{uuid.uuid4().hex[:10]}"
        plan = TwapPlan(
            twap_id=twap_id,
            symbol=symbol.strip().upper(),
            side=side_norm,
            mode=mode_norm,
            total_size=total_size,
            slices=slices,
            interval_seconds=interval_seconds,
            limit_price=limit_price,
            price_offset_bps=price_offset_bps,
            max_slippage_bps=max_slippage_bps,
            reduce_only=reduce_only,
            dry_run=dry_run,
        )
        self.twaps[twap_id] = plan

        async def _runner() -> None:
            slice_size = round(plan.total_size / plan.slices, 6)
            try:
                for idx in range(plan.slices):
                    if plan.status != "running":
                        break
                    if self.limits.kill_switch_active and not plan.reduce_only:
                        plan.status = "stopped_risk"
                        plan.error = "Stopped by kill switch."
                        break

                    ref_px = price_fn(plan.symbol) or plan.limit_price
                    if ref_px is None or ref_px <= 0:
                        plan.slice_results.append({"slice": idx + 1, "status": "skipped_no_price"})
                    else:
                        exec_px = self._compute_slice_price(plan, ref_px)
                        if exec_px is None:
                            plan.slice_results.append(
                                {"slice": idx + 1, "status": "skipped_limit_bound", "ref_price": ref_px}
                            )
                        else:
                            res = await self.submit_order(
                                symbol=plan.symbol,
                                side=plan.side,
                                size=slice_size,
                                price=exec_px,
                                place_fn=place_fn,
                                account_risk=risk_fn(),
                                order_type=plan.mode,
                                reduce_only=plan.reduce_only,
                                dry_run=plan.dry_run,
                                client_order_id=f"{plan.twap_id}-s{idx + 1}",
                            )
                            plan.slice_results.append({"slice": idx + 1, "price": exec_px, "size": slice_size, "result": res})
                            if res.get("error"):
                                plan.status = "stopped_risk"
                                plan.error = str(res["error"])
                                break
                            plan.slices_executed += 1
                            plan.filled_size = round(plan.filled_size + slice_size, 6)

                    plan.updated_at_ms = _now_ms()
                    if idx + 1 < plan.slices and plan.interval_seconds > 0:
                        await asyncio.sleep(plan.interval_seconds)

                if plan.status == "running":
                    plan.status = "completed"
                    plan.updated_at_ms = _now_ms()
            except asyncio.CancelledError:
                plan.status = "cancelled"
                plan.updated_at_ms = _now_ms()
                raise
            except Exception as exc:
                plan.status = "failed"
                plan.error = str(exc)
                plan.updated_at_ms = _now_ms()

        task = asyncio.create_task(_runner())
        self._twap_tasks[twap_id] = task
        return plan.to_dict()

    def cancel_twap(self, twap_id: str) -> dict[str, Any]:
        plan = self.twaps.get(twap_id)
        if not plan:
            return {"error": f"Unknown twap_id {twap_id!r}."}
        task = self._twap_tasks.get(twap_id)
        if task and not task.done():
            task.cancel()
        plan.status = "cancelled"
        plan.updated_at_ms = _now_ms()
        return plan.to_dict()

    def get_twap_status(self, twap_id: str | None = None) -> dict[str, Any]:
        if twap_id:
            plan = self.twaps.get(twap_id)
            return plan.to_dict() if plan else {"error": f"Unknown twap_id {twap_id!r}."}
        return {"count": len(self.twaps), "twaps": {k: v.to_dict() for k, v in self.twaps.items()}}
