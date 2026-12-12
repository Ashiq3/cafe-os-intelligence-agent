"""
FastAPI application for Cafe OS Intelligence Agent POS endpoints.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import date as _date_type
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from pydantic import BaseModel, Field

import cafe_os.db as db
from cafe_os import kds_bus
from cafe_os.db import db_lifespan, get_connection
from cafe_os.graph import OPENROUTER_API_KEY, OrderItemIn, run_order, set_checkpointer
from cafe_os.tools import (
    delete_order,
    new_order_id,
    get_branch_comparison,
    get_branches,
    get_branch_sales,
    get_daily_sales_report,
    get_forecast,
    get_kds_orders,
    get_menu_engineering,
    get_shifts,
    get_waste_analytics,
    open_shift,
    record_payment,
    record_waste,
    reconcile_shift,
    update_kds_status,
)


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    _warn_api_key_configuration()
    async with db_lifespan(app):
        # Persist LangGraph order state to SQLite so it survives restarts.
        async with AsyncSqliteSaver.from_conn_string(db.DB_PATH) as checkpointer:
            await checkpointer.setup()
            set_checkpointer(checkpointer)
            app.state.checkpointer = checkpointer
            try:
                yield
            finally:
                set_checkpointer(None)


app = FastAPI(
    title="Cafe OS Intelligence Agent",
    description="POS backend with order intelligence, kitchen display, payments and reports",
    version="0.1.0",
    lifespan=lifespan,
)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """Log server-side, return a generic 500 (never leak ``str(exc)``)."""
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


# ---------------------------------------------------------------------------
# API key authentication
#
# Disabled when API_KEY is unset (local development). When set, every
# /api/v1 route and the KDS WebSocket require the key, supplied either as
# the X-API-Key header or as an ?api_key= query parameter (browsers cannot
# set headers on WebSocket handshakes).
# ---------------------------------------------------------------------------

API_KEY_HEADER = "X-API-Key"


def _configured_api_key() -> str:
    return (os.environ.get("API_KEY") or "").strip()


def _key_matches(provided: Optional[str]) -> bool:
    expected = _configured_api_key()
    if not expected:
        return True
    if not provided:
        return False
    return hmac.compare_digest(provided, expected)


def _extract_key(request: Request) -> Optional[str]:
    return request.headers.get(API_KEY_HEADER) or request.query_params.get("api_key")


_PLATFORM_ENV_MARKERS = ("RENDER", "RAILWAY_ENVIRONMENT", "VERCEL")


def _warn_api_key_configuration() -> None:
    """Loudly warn (never fail startup) about unsafe API-key config.

    Missing key on a deployed platform means the data API is wide open;
    a very short key is easily brute-forced.
    """
    key = _configured_api_key()
    if not key:
        deployed_on = [m for m in _PLATFORM_ENV_MARKERS if os.environ.get(m)]
        if deployed_on:
            logger.warning(
                "API_KEY is NOT set but a deployment platform marker is present "
                "(%s): API authentication is DISABLED on this deployment. "
                "Set a strong API_KEY (>= 16 chars) immediately.",
                ", ".join(deployed_on),
            )
    elif len(key) < 16:
        logger.warning(
            "API_KEY is set but shorter than 16 characters (%d): use a "
            "longer, random API key.",
            len(key),
        )


_warn_api_key_configuration()


SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}


@app.middleware("http")
async def security_headers_guard(request: Request, call_next):
    response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers[name] = value
    return response


@app.middleware("http")
async def api_key_guard(request: Request, call_next):
    """Reject unauthenticated calls to the data API when API_KEY is set.

    Ordering matters for cold starts:
    - /healthz (liveness) answers immediately WITHOUT touching the DB.
    - /api/v1 auth failure returns 401 BEFORE any DB initialisation.
    - Only then do we lazily initialise the DB (lock-guarded, setting the
      same ``_db_ready`` flag the lifespan path sets) for serverless
      runtimes that may not run the lifespan hook.
    """
    path = request.url.path
    if path == "/healthz":
        return await call_next(request)
    if path.startswith("/api/v1") and not _key_matches(_extract_key(request)):
        return JSONResponse(
            status_code=401,
            content={"detail": f"Missing or invalid API key — send it as the {API_KEY_HEADER} header"},
            headers=SECURITY_HEADERS,
        )
    await db.ensure_initialized(request.app)
    return await call_next(request)


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard():
    """Serve the web dashboard."""
    import os as _os
    path = _os.path.join(_os.path.dirname(__file__), "static", "dashboard.html")
    return FileResponse(path, media_type="text/html")


@app.get("/healthz")
async def healthz():
    """Liveness probe for the platform health check (no auth required)."""
    return {"status": "ok", "service": "cafe-os"}


@app.get("/", response_class=HTMLResponse)
async def index():
    """Serve the SaaS landing page."""
    import os as _os
    path = _os.path.join(_os.path.dirname(__file__), "static", "landing.html")
    return FileResponse(path, media_type="text/html")


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

# OrderItemIn is defined in cafe_os.graph (shared with LLM-output
# validation) and re-exported here: quantity 1..1000, <=20 modifiers
# (<=64 chars each), special_instructions <=500 chars.

class OrderIn(BaseModel):
    counter_number: str = Field(..., max_length=64)
    table_number: Optional[str] = Field(default=None, max_length=64)
    customer_id: Optional[str] = Field(default=None, max_length=64)
    items: List[OrderItemIn] = Field(default_factory=list, max_length=100)
    payment_method: Optional[str] = Field(default=None, max_length=64)
    raw_order_text: Optional[str] = None


class OrderOut(BaseModel):
    order_id: str
    counter_number: str
    items: List[dict]
    subtotal: float
    tax: float
    total: float
    payment_status: str
    kds_status: str
    inventory_alerts: List[str]
    customer: Optional[dict] = None
    loyalty_discount: Optional[float] = None
    error: Optional[str] = None


class MenuItemOut(BaseModel):
    id: str
    name: str
    category: str
    selling_price: float
    packaging_cost: float
    active: bool


class LowStockOut(BaseModel):
    id: str
    name: str
    unit: str
    current_stock: float
    reorder_threshold: float


class CustomerOut(BaseModel):
    id: str
    name: Optional[str] = None
    phone: Optional[str] = None
    reward_points: Optional[int] = None
    preferences: Optional[str] = None


class ReconcileShiftIn(BaseModel):
    actual_cash: float = Field(..., ge=0)


class ReconcileShiftOut(BaseModel):
    shift_id: str
    expected_cash: float
    actual_cash: float
    cash_difference: float
    flagged_for_review: bool
    status: str


class OpenShiftIn(BaseModel):
    cashier_id: str = Field(..., max_length=64)
    opening_cash: float = Field(default=0, ge=0)


class ShiftOut(BaseModel):
    id: str
    cashier_id: Optional[str] = None
    started_at: Optional[str] = None
    ended_at: Optional[str] = None
    expected_cash: float = 0
    actual_cash: Optional[float] = None
    cash_difference: Optional[float] = None
    status: str


class DailySalesOut(BaseModel):
    date: str
    gross_revenue: float
    net_revenue: float
    tax_collected: float
    total_orders: int
    avg_basket_size: float
    cash_revenue: float
    card_revenue: float
    mobile_revenue: float
    top_item_id: Optional[str] = None
    top_item_quantity: int = 0


class MenuEngineeringOut(BaseModel):
    matrix: dict
    summary: dict


class WasteRecordIn(BaseModel):
    ingredient_id: str = Field(..., max_length=64)
    quantity: float = Field(..., gt=0)
    unit: str = Field(..., max_length=32)
    reason: str = Field(..., max_length=500)
    recorded_by: str = Field(..., max_length=64)


class WasteRecordOut(BaseModel):
    waste_id: str
    ingredient_id: str
    quantity: float
    unit: str


class WasteAnalyticsOut(BaseModel):
    waste_by_ingredient: dict
    theoretical_consumption: dict
    variance: dict
    high_variance_items: List[str]


class BranchOut(BaseModel):
    id: str
    name: str
    location: str
    manager_id: str
    status: str


class BranchSalesOut(BaseModel):
    branch_id: str
    days: int
    sales: List[dict]


class BranchComparisonOut(BaseModel):
    comparison: List[dict]


class ForecastOut(BaseModel):
    forecast: List[dict]
    method: str
    based_on_days: int
    avg_daily_revenue: float
    avg_daily_orders: float


class KdsOrderOut(BaseModel):
    kds_id: str
    order_id: str
    items: List[dict]
    status: str
    dispatched_at: str


class PayOrderIn(BaseModel):
    payment_method: str = Field(..., max_length=64)
    shift_id: Optional[str] = Field(default=None, max_length=64)


class PaymentOut(BaseModel):
    order_id: str
    payment_status: str
    payment_method: str
    total: float
    points_earned: int
    customer_reward_points: Optional[int] = None
    shift_id: Optional[str] = None


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@app.post("/api/v1/orders", response_model=OrderOut)
async def create_order_endpoint(payload: OrderIn):
    """Accept a new order, invoke LangGraph, return structured response.

    A graph-level failure (e.g. unknown menu_item_id) cleans up the
    partially-created order row and returns 400 instead of a 500.
    """
    order_payload = payload.model_dump(by_alias=False)
    # Mint the order_id up-front so a partial order can be cleaned up even
    # if run_order raises instead of returning an error result.
    generated_order_id = new_order_id()
    order_payload["order_id"] = generated_order_id
    use_llm = bool(payload.raw_order_text and not payload.items)
    if not payload.items and not payload.raw_order_text:
        raise HTTPException(status_code=400, detail="items or raw_order_text is required")
    if use_llm and not OPENROUTER_API_KEY:
        raise HTTPException(
            status_code=400,
            detail="raw_order_text ordering requires OPENROUTER_API_KEY; send structured items instead",
        )
    try:
        result = await run_order(order_payload, use_llm=use_llm)
    except Exception:
        logger.exception("run_order raised for order %s; cleaning up partial order", generated_order_id)
        try:
            await delete_order(generated_order_id)
        except Exception:
            logger.exception("Failed to clean up partial order %s", generated_order_id)
        raise HTTPException(status_code=500, detail="Internal server error")
    if result.get("error"):
        if result.get("order_id"):
            await delete_order(result["order_id"])
        raise HTTPException(status_code=400, detail=result["error"])
    return OrderOut(**result)


@app.post("/api/v1/demo/seed", status_code=201)
async def seed_demo_endpoint():
    """Generate demo orders with KDS tickets for dashboard display."""
    import uuid, datetime, json
    demos = [
        ("C1", "T1", "cust-001", [("latte-001", 2, ["oat milk"], "extra shot"), ("muffin-001", 1, [], "")]),
        ("C2", "T3", None, [("cappuccino-001", 1, [], "no whip"), ("espresso-001", 2, ["extra shot"], "")]),
        ("C3", None, "cust-002", [("latte-001", 1, [], ""), ("muffin-001", 2, [], "warm")]),
        ("C1", "T2", None, [("espresso-001", 3, [], ""), ("cappuccino-001", 1, ["oat milk"], "")]),
        ("C4", "T5", None, [("muffin-001", 1, [], ""), ("latte-001", 1, ["oat milk", "extra shot"], "decaf")]),
    ]
    created = []
    async with get_connection() as conn:
        for counter, table, cust, items in demos:
            order_id = f"ord-demo-{uuid.uuid4().hex[:8]}"
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            await conn.execute(
                "INSERT INTO orders (id, counter_number, table_number, customer_id, subtotal, tax, total, payment_status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (order_id, counter, table, cust, 0, 0, 0, "pending", now),
            )
            subtotal = 0.0
            items_json = []
            for menu_id, qty, mods, special in items:
                cursor = await conn.execute("SELECT name, selling_price FROM menu_items WHERE id = ?", (menu_id,))
                mrow = await cursor.fetchone()
                if not mrow:
                    continue
                unit_price = mrow["selling_price"]
                item_total = unit_price * qty
                for mod_kw in mods:
                    mcur = await conn.execute("SELECT price_delta FROM modifiers WHERE lower(keyword) = lower(?)", (mod_kw,))
                    mrow2 = await mcur.fetchone()
                    if mrow2:
                        item_total += mrow2["price_delta"] * qty
                subtotal += item_total
                item_id = f"item-{uuid.uuid4().hex[:8]}"
                await conn.execute(
                    "INSERT INTO order_items (id, order_id, menu_item_id, quantity, unit_price, modifiers_json, special_instructions) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (item_id, order_id, menu_id, qty, unit_price, json.dumps(mods), special),
                )
                items_json.append({
                    "menu_item_id": menu_id, "name": mrow["name"], "quantity": qty,
                    "modifiers": mods, "special_instructions": special,
                })
            tax = round(subtotal * 0.10, 2)
            total = round(subtotal + tax, 2)
            await conn.execute("UPDATE orders SET subtotal = ?, tax = ?, total = ? WHERE id = ?", (subtotal, tax, total, order_id))
            kds_id = f"kds-{uuid.uuid4().hex[:8]}"
            await conn.execute(
                "INSERT INTO kds_orders (id, order_id, items_json, status, dispatched_at) VALUES (?, ?, ?, ?, ?)",
                (kds_id, order_id, json.dumps(items_json), "dispatched", now),
            )
            created.append(order_id)
        await conn.commit()
    return {"created": len(created), "order_ids": created}
@app.post("/api/v1/demo/full", status_code=201)
async def full_demo_endpoint():
    """Run a fully end-to-end demo: shift, orders, KDS, payments, waste, reconciliation."""
    from cafe_os.tools import (
        record_payment, open_shift, reconcile_shift, record_waste, update_kds_status,
    )

    results = {"shifts": [], "orders": [], "payments": [], "kds_updates": [], "waste": []}

    # 1. Open a shift
    shift = await open_shift("cashier-demo", 200.0)
    results["shifts"].append(shift)

    # 2. Demo orders
    demos = [
        ("C1", "T1", "cust-001", [("latte-001", 2, ["oat milk"], "extra shot"), ("muffin-001", 1, [], "")], "cash"),
        ("C2", "T3", None, [("cappuccino-001", 1, [], "no whip"), ("espresso-001", 2, ["extra shot"], "")], "card"),
        ("C3", None, "cust-002", [("latte-001", 1, [], ""), ("muffin-001", 2, [], "warm")], "mobile"),
        ("C1", "T2", None, [("espresso-001", 3, [], ""), ("cappuccino-001", 1, ["oat milk"], "")], "cash"),
        ("C4", "T5", None, [("muffin-001", 1, [], ""), ("latte-001", 1, ["oat milk", "extra shot"], "decaf")], "card"),
        ("C2", "T4", "cust-001", [("latte-001", 1, [], "iced"), ("espresso-001", 1, [], "")], "cash"),
    ]

    kds_ids = []
    order_ids = []
    for counter, table, cust, items, pay_method in demos:
        # Single order path: the same LangGraph flow as POST /orders
        # (modifiers, totals + loyalty discount, KDS dispatch, inventory).
        result = await run_order({
            "counter_number": counter,
            "table_number": table,
            "customer_id": cust,
            "items": [
                {"menu_item_id": menu_id, "quantity": qty, "modifiers": mods,
                 "special_instructions": special}
                for menu_id, qty, mods, special in items
            ],
        })
        if result.get("error"):
            raise RuntimeError(f"demo order failed: {result['error']}")
        order_id = result["order_id"]
        order_ids.append(order_id)

        async with get_connection() as conn:
            cursor = await conn.execute(
                "SELECT id FROM kds_orders WHERE order_id = ? ORDER BY dispatched_at DESC LIMIT 1",
                (order_id,),
            )
            kds_row = await cursor.fetchone()
        kds_id = kds_row["id"] if kds_row else None
        kds_ids.append(kds_id)

        results["orders"].append({"order_id": order_id, "total": result["total"], "kds_id": kds_id})

    # 3. Update KDS statuses (various states). Transitions must walk
    # dispatched -> acknowledged -> in_progress -> completed one step at a
    # time, so jump straight to each target via its intermediate steps.
    statuses = ["acknowledged", "in_progress", "completed", "acknowledged", "in_progress", "dispatched"]
    kds_flow = ["dispatched", "acknowledged", "in_progress", "completed"]
    for kds_id, status in zip(kds_ids, statuses):
        if status != "dispatched":
            for step in kds_flow[1:kds_flow.index(status) + 1]:
                await update_kds_status(kds_id, step)
            results["kds_updates"].append({"kds_id": kds_id, "status": status})

    # 4. Pay orders (first 4)
    pay_methods = ["cash", "card", "mobile", "cash"]
    for i, (order_id, method) in enumerate(zip(order_ids[:4], pay_methods)):
        try:
            pay = await record_payment(order_id, method, shift["id"])
            results["payments"].append(pay)
        except Exception as e:
            results["payments"].append({"order_id": order_id, "error": str(e)})

    # 5. Record waste
    waste_items = [
        ("ing-001", 500.0, "ml", "spoilage"),
        ("ing-006", 100.0, "ml", "overproduction"),
        ("ing-005", 5.0, "pcs", "expired"),
    ]
    for ing_id, qty, unit, reason in waste_items:
        w = await record_waste(ing_id, qty, unit, reason, "demo-staff")
        results["waste"].append(w)

    # 6. Reconcile shift with its actual expected cash (clean demo close)
    async with get_connection() as conn:
        cursor = await conn.execute(
            "SELECT expected_cash FROM shifts WHERE id = ?", (shift["id"],)
        )
        shift_row = await cursor.fetchone()
    recon = await reconcile_shift(shift["id"], float(shift_row["expected_cash"]))
    results["shifts"].append({"reconciled": recon})

    return {
        "status": "demo complete",
        "orders_created": len(order_ids),
        "payments_processed": len(results["payments"]),
        "kds_tickets": len(kds_ids),
        "waste_records": len(results["waste"]),
        "shift_reconciled": True,
        "details": results,
    }


@app.post("/api/v1/orders/{order_id}/pay", response_model=PaymentOut)
async def pay_order_endpoint(order_id: str, payload: PayOrderIn):
    """Record payment for a pending order.

    Marks the order paid, accrues loyalty points (1 pt per whole currency
    unit of total), and banks cash totals onto the open shift's
    expected_cash — the given shift_id, or the single open shift.
    """
    try:
        result = await record_payment(
            order_id,
            payment_method=payload.payment_method,
            shift_id=payload.shift_id,
        )
        return PaymentOut(**result)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


async def _order_to_out(order_row) -> OrderOut:
    """Assemble an OrderOut from an orders row (shared by GET single/list)."""
    async with get_connection() as db:
        cursor = await db.execute(
            "SELECT * FROM order_items WHERE order_id = ?", (order_row["id"],)
        )
        item_rows = await cursor.fetchall()

    async with get_connection() as db:
        cursor = await db.execute(
            "SELECT status FROM kds_orders WHERE order_id = ? ORDER BY dispatched_at DESC LIMIT 1",
            (order_row["id"],),
        )
        kds_row = await cursor.fetchone()

    items = [
        {
            "order_item_id": row["id"],
            "menu_item_id": row["menu_item_id"],
            "quantity": row["quantity"],
            "unit_price": row["unit_price"],
            "modifiers": json.loads(row["modifiers_json"] or "[]"),
            "special_instructions": row["special_instructions"],
        }
        for row in item_rows
    ]

    # Real customer + persisted loyalty discount, and current low-stock alerts.
    customer = None
    if order_row["customer_id"]:
        async with get_connection() as db:
            cursor = await db.execute(
                "SELECT id, name, phone, reward_points, preferences FROM customers WHERE id = ?",
                (order_row["customer_id"],),
            )
            cust_row = await cursor.fetchone()
            customer = dict(cust_row) if cust_row else None

    async with get_connection() as db:
        cursor = await db.execute(
            "SELECT id FROM inventory WHERE current_stock < reorder_threshold ORDER BY id"
        )
        inventory_alerts = [f"Low stock: {r['id']}" for r in await cursor.fetchall()]

    return OrderOut(
        order_id=order_row["id"],
        counter_number=order_row["counter_number"],
        items=items,
        subtotal=order_row["subtotal"] or 0,
        tax=order_row["tax"] or 0,
        total=order_row["total"] or 0,
        payment_status=order_row["payment_status"],
        kds_status=kds_row["status"] if kds_row else "unknown",
        inventory_alerts=inventory_alerts,
        customer=customer,
        loyalty_discount=float(order_row["discount"] or 0),
        error=None,
    )


@app.get("/api/v1/orders", response_model=List[OrderOut])
async def list_orders_endpoint(limit: int = 20):
    """List recent orders newest-first (dashboard recent-orders panel)."""
    limit = max(1, min(limit, 100))
    async with get_connection() as db:
        cursor = await db.execute(
            "SELECT * FROM orders ORDER BY created_at DESC, id DESC LIMIT ?",
            (limit,),
        )
        order_rows = await cursor.fetchall()
    return [await _order_to_out(row) for row in order_rows]


@app.get("/api/v1/orders/{order_id}", response_model=OrderOut)
async def get_order_endpoint(order_id: str):
    """Fetch order status, items, and KDS status by order_id."""
    async with get_connection() as db:
        cursor = await db.execute(
            "SELECT * FROM orders WHERE id = ?", (order_id,)
        )
        order_row = await cursor.fetchone()

    if not order_row:
        raise HTTPException(status_code=404, detail="Order not found")

    return await _order_to_out(order_row)

@app.get("/api/v1/menu", response_model=List[MenuItemOut])
async def list_menu():
    """List all active menu items."""
    async with get_connection() as db:
        cursor = await db.execute(
            "SELECT id, name, category, selling_price, packaging_cost, active FROM menu_items WHERE active = 1"
        )
        rows = await cursor.fetchall()

    return [
        MenuItemOut(
            id=row["id"],
            name=row["name"],
            category=row["category"],
            selling_price=row["selling_price"],
            packaging_cost=row["packaging_cost"],
            active=bool(row["active"]),
        )
        for row in rows
    ]


@app.get("/api/v1/inventory/low-stock", response_model=List[LowStockOut])
async def low_stock():
    """List inventory items below reorder threshold (strictly <, matching
    the deduct_inventory alert semantics)."""
    async with get_connection() as db:
        cursor = await db.execute(
            "SELECT id, name, unit, current_stock, reorder_threshold FROM inventory WHERE current_stock < reorder_threshold"
        )
        rows = await cursor.fetchall()

    return [
        LowStockOut(
            id=row["id"],
            name=row["name"],
            unit=row["unit"],
            current_stock=row["current_stock"],
            reorder_threshold=row["reorder_threshold"],
        )
        for row in rows
    ]


@app.get("/api/v1/customers/{customer_id}", response_model=Optional[CustomerOut])
async def get_customer(customer_id: str):
    """Look up customer by ID for CRM personalization (stub for MVP)."""
    try:
        async with get_connection() as db:
            cursor = await db.execute(
                "SELECT id, name, phone, reward_points, preferences FROM customers WHERE id = ?",
                (customer_id,),
            )
            row = await cursor.fetchone()

        if row:
            return CustomerOut(
                id=row["id"],
                name=row["name"],
                phone=row["phone"],
                reward_points=row["reward_points"],
                preferences=row["preferences"],
            )
        raise HTTPException(status_code=404, detail="Customer not found")
    except HTTPException:
        raise
    except Exception as exc:
        if "no such table" in str(exc).lower():
            raise HTTPException(status_code=404, detail="CRM not initialized")
        logger.exception("Customer lookup failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@app.post("/api/v1/shifts", response_model=ShiftOut, status_code=201)
async def open_shift_endpoint(payload: OpenShiftIn):
    """Open a cashier shift; expected_cash starts at the opening float."""
    result = await open_shift(payload.cashier_id, payload.opening_cash)
    return ShiftOut(**result)


@app.get("/api/v1/shifts", response_model=List[ShiftOut])
async def list_shifts_endpoint(status: Optional[str] = None):
    """List shifts newest-first; pass ?status=open or ?status=closed to filter."""
    return [ShiftOut(**row) for row in await get_shifts(status)]


@app.post("/api/v1/shifts/{shift_id}/reconcile", response_model=ReconcileShiftOut)
async def reconcile_shift_endpoint(shift_id: str, payload: ReconcileShiftIn):
    """Cash drawer reconciliation: compare actual cash vs expected for a shift.

    Reconciling is what closes a shift — it records the counted drawer,
    stamps ended_at, and sets status to 'closed'.
    """
    try:
        result = await reconcile_shift(shift_id, payload.actual_cash)
        return ReconcileShiftOut(**result)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        logger.exception("Shift reconciliation failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@app.get("/api/v1/reports/daily-sales/{date}", response_model=DailySalesOut)
async def daily_sales_report_endpoint(date: _date_type):
    """Get daily sales report for a given date (YYYY-MM-DD).

    The typed ``date`` parameter makes FastAPI reject bogus dates with
    422 before the handler (and any DB write) runs.
    """
    try:
        result = await get_daily_sales_report(date.isoformat())
        return DailySalesOut(**result)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        logger.exception("Daily sales report failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@app.get("/api/v1/reports/menu-engineering", response_model=MenuEngineeringOut)
async def menu_engineering_endpoint():
    """Get menu engineering matrix: Stars, Puzzles, Plowhorses, Dogs."""
    try:
        result = await get_menu_engineering()
        return MenuEngineeringOut(**result)
    except Exception:
        logger.exception("Menu engineering report failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@app.post("/api/v1/inventory/waste", response_model=WasteRecordOut)
async def record_waste_endpoint(payload: WasteRecordIn):
    """Record actual waste/spoilage for an ingredient."""
    try:
        result = await record_waste(
            ingredient_id=payload.ingredient_id,
            quantity=payload.quantity,
            unit=payload.unit,
            reason=payload.reason,
            recorded_by=payload.recorded_by,
        )
        return WasteRecordOut(**result)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception:
        logger.exception("Recording waste failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@app.get("/api/v1/reports/waste", response_model=WasteAnalyticsOut)
async def waste_analytics_endpoint(date: Optional[str] = None):
    """Get waste analytics: actual vs theoretical consumption variance."""
    try:
        result = await get_waste_analytics(date=date)
        return WasteAnalyticsOut(**result)
    except Exception:
        logger.exception("Waste analytics failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@app.get("/api/v1/branches", response_model=List[BranchOut])
async def list_branches():
    """List all branches."""
    try:
        result = await get_branches()
        return [BranchOut(**b) for b in result["branches"]]
    except Exception:
        logger.exception("Listing branches failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@app.get("/api/v1/branches/{branch_id}/sales", response_model=BranchSalesOut)
async def branch_sales(branch_id: str, days: int = Query(7, ge=1, le=90)):
    """Get sales for a specific branch over the last N days."""
    try:
        result = await get_branch_sales(branch_id, days=days)
        return BranchSalesOut(**result)
    except Exception:
        logger.exception("Branch sales failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@app.get("/api/v1/branches/compare", response_model=BranchComparisonOut)
async def compare_branches():
    """Compare performance metrics across all branches."""
    try:
        result = await get_branch_comparison()
        return BranchComparisonOut(**result)
    except Exception:
        logger.exception("Branch comparison failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@app.get("/api/v1/reports/forecast", response_model=ForecastOut)
async def forecast_endpoint(days: int = Query(7, ge=1, le=90)):
    """Get sales forecast for the next N days based on historical data."""
    try:
        result = await get_forecast(days=days)
        return ForecastOut(**result)
    except Exception:
        logger.exception("Forecast failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@app.get("/api/v1/kds/orders", response_model=List[KdsOrderOut])
async def list_kds_orders(status: Optional[str] = None, include_completed: bool = False):
    """List kitchen display tickets. Defaults to active (non-completed) ones."""
    try:
        result = await get_kds_orders(status=status, include_completed=include_completed)
        return [KdsOrderOut(**order) for order in result["orders"]]
    except Exception:
        logger.exception("Listing KDS orders failed")
        raise HTTPException(status_code=500, detail="Internal server error")


@app.patch("/api/v1/kds/orders/{kds_id}")
async def patch_kds_order_status(kds_id: str, status: str):
    """REST fallback for clients/environments without WebSocket support."""
    try:
        return await update_kds_status(kds_id, status)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.websocket("/ws/kds")
async def kds_websocket(websocket: WebSocket):
    """Kitchen display channel: live order pushes plus station status updates.

    On connect, sends {"type": "snapshot", "orders": [...]} with all active
    tickets. Every new dispatch pushes {"type": "order_dispatched", ...}.
    Clients send {"type": "status_update", "kds_id": ..., "status": ...} with
    status in acknowledged|in_progress|completed; updates are rebroadcast to
    all connected displays. {"type": "ping"} gets a {"type": "pong"}.
    """
    if not _key_matches(
        websocket.headers.get(API_KEY_HEADER) or websocket.query_params.get("api_key")
    ):
        await websocket.close(code=1008)
        return

    # Auth first, DB initialisation second (same rule as the HTTP guard);
    # needed for serverless runtimes where the lifespan may not have run.
    await db.ensure_initialized(websocket.app)

    await websocket.accept()
    queue = kds_bus.subscribe()
    sender: Optional[asyncio.Task] = None
    # Serialise ALL outbound sends: the forwarder task and the receive loop
    # (pong/error replies) must never call send_json concurrently.
    send_lock = asyncio.Lock()

    async def _send(payload) -> None:
        async with send_lock:
            await websocket.send_json(payload)

    try:
        backlog = await get_kds_orders()
        await _send({"type": "snapshot", "orders": backlog["orders"]})

        async def _forward_events() -> None:
            while True:
                event = await queue.get()
                await _send(event)

        sender = asyncio.create_task(_forward_events())

        while True:
            try:
                message = await websocket.receive_json()
            except WebSocketDisconnect:
                raise
            except Exception:
                # Malformed JSON etc.: reply per-message and stay connected
                # instead of silently dying.
                await _send({"type": "error", "detail": "Invalid message: expected a JSON object"})
                continue
            if not isinstance(message, dict):
                await _send({"type": "error", "detail": "Invalid message: expected a JSON object"})
                continue
            msg_type = message.get("type")
            if msg_type == "status_update":
                kds_id = message.get("kds_id")
                status = message.get("status")
                if not kds_id or not status:
                    await _send({"type": "error", "detail": "status_update requires kds_id and status"})
                    continue
                try:
                    await update_kds_status(str(kds_id), str(status))
                except (LookupError, ValueError) as exc:
                    await _send({"type": "error", "detail": str(exc)})
            elif msg_type == "ping":
                await _send({"type": "pong"})
            else:
                await _send({"type": "error", "detail": f"Unknown message type: {msg_type!r}"})
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("KDS websocket failed")
    finally:
        if sender is not None:
            sender.cancel()
        kds_bus.unsubscribe(queue)
