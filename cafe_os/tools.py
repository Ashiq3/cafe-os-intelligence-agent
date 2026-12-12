import uuid
import datetime
import json
from decimal import Decimal
from typing import Dict, List, Any, Optional
from cafe_os import kds_bus
from cafe_os.db import get_connection


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def new_order_id() -> str:
    return f"ord-{_now_iso().replace(':','').replace('.','').replace('+','')}-{uuid.uuid4().hex[:8]}"


async def _begin_immediate(conn) -> None:
    """Start an IMMEDIATE transaction on a fresh connection (best effort).

    aiosqlite's default isolation level opens an implicit transaction only
    on DML, so issuing BEGIN IMMEDIATE as the first statement on a fresh
    connection is safe and takes the write lock up-front, serialising
    concurrent writers. Callers additionally use conditional UPDATEs, so
    correctness does not depend on this succeeding.
    """
    try:
        await conn.execute("BEGIN IMMEDIATE")
    except Exception:
        pass


def canonicalize_modifier(value: Any) -> str:
    """Canonical modifier form: casefolded, trimmed, whitespace-collapsed."""
    return " ".join(str(value).casefold().split())


def canonicalize_modifiers(values) -> List[str]:
    """Canonicalise and de-duplicate modifier keywords, preserving order."""
    seen = set()
    result: List[str] = []
    for value in values or []:
        canonical = canonicalize_modifier(value)
        if canonical and canonical not in seen:
            seen.add(canonical)
            result.append(canonical)
    return result


async def create_order(counter_number: str, table_number: Optional[str] = None, customer_id: Optional[str] = None, order_id: Optional[str] = None) -> Dict[str, Any]:
    order_id = order_id or new_order_id()
    async with get_connection() as conn:
        await conn.execute(
            "INSERT INTO orders (id, counter_number, table_number, customer_id, created_at) VALUES (?, ?, ?, ?, ?)",
            (order_id, counter_number, table_number, customer_id, _now_iso()),
        )
        await conn.commit()
    return {"order_id": order_id}


async def add_order_item(order_id: str, menu_item_id: str, quantity: int, unit_price: Decimal, modifiers: List[str] = None, special_instructions: str = "") -> Dict[str, Any]:
    item_id = f"item-{uuid.uuid4().hex[:8]}"
    modifiers = modifiers if modifiers is not None else []
    async with get_connection() as conn:
        cursor = await conn.execute(
            "INSERT INTO order_items (id, order_id, menu_item_id, quantity, unit_price, modifiers_json, special_instructions) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (item_id, order_id, menu_item_id, quantity, float(unit_price), json.dumps(modifiers), special_instructions),
        )
        await conn.commit()
    return {"item_id": item_id}


async def lookup_modifiers(keywords: List[str]) -> Dict[str, Any]:
    # Canonicalise + de-duplicate so case/whitespace variants of the same
    # modifier are charged (and deducted) exactly once.
    keywords = canonicalize_modifiers(keywords)
    if not keywords:
        return {"matched": [], "unmatched": []}
    matched = []
    unmatched = []
    async with get_connection() as conn:
        for keyword in keywords:
            cursor = await conn.execute(
                "SELECT id, keyword, ingredient_id, unit_qty, unit, price_delta FROM modifiers WHERE lower(keyword) = lower(?)",
                (keyword,),
            )
            row = await cursor.fetchone()
            if row:
                matched.append({
                    "id": row["id"],
                    "keyword": canonicalize_modifier(row["keyword"]),
                    "ingredient_id": row["ingredient_id"],
                    "unit_qty": Decimal(str(row["unit_qty"])),
                    "unit": row["unit"],
                    "price_delta": Decimal(str(row["price_delta"])),
                })
            else:
                unmatched.append(keyword)
    return {"matched": matched, "unmatched": unmatched}


async def get_all_modifier_keywords() -> List[str]:
    async with get_connection() as conn:
        cursor = await conn.execute("SELECT keyword FROM modifiers")
        rows = await cursor.fetchall()
    return [row["keyword"] for row in rows]


async def extract_modifier_keywords(text: str) -> List[str]:
    keywords = await get_all_modifier_keywords()
    text_folded = (text or "").casefold()
    return canonicalize_modifiers(
        [kw for kw in keywords if kw.casefold() in text_folded]
    )


async def calculate_totals(subtotal: Decimal, tax_rate: Decimal = Decimal("0.10"), discount: Decimal = Decimal("0")) -> Dict[str, Any]:
    tax = (subtotal * tax_rate).quantize(Decimal("0.01"))
    total = (subtotal + tax - discount).quantize(Decimal("0.01"))
    return {
        "subtotal": float(subtotal),
        "tax": float(tax),
        "total": float(total),
    }


async def dispatch_kds(order_id: str) -> Dict[str, Any]:
    async with get_connection() as conn:
        cursor = await conn.execute(
            "SELECT id, menu_item_id, quantity, modifiers_json, special_instructions FROM order_items WHERE order_id = ?",
            (order_id,),
        )
        order_items = await cursor.fetchall()
    items_json = []
    for item in order_items:
        async with get_connection() as conn:
            cursor = await conn.execute(
                "SELECT name FROM menu_items WHERE id = ?",
                (item["menu_item_id"],),
            )
            menu_row = await cursor.fetchone()
        if not menu_row:
            raise ValueError(f"Menu item not found: {item['menu_item_id']}")
        items_json.append({
            "menu_item_id": item["menu_item_id"],
            "name": menu_row["name"],
            "quantity": item["quantity"],
            "modifiers": json.loads(item["modifiers_json"] or "[]"),
            "special_instructions": item["special_instructions"],
        })
    kds_id = f"kds-{uuid.uuid4().hex[:8]}"
    dispatched_at = _now_iso()
    async with get_connection() as conn:
        await conn.execute(
            "INSERT INTO kds_orders (id, order_id, items_json, status, dispatched_at) VALUES (?, ?, ?, ?, ?)",
            (kds_id, order_id, json.dumps(items_json), "dispatched", dispatched_at),
        )
        await conn.commit()
    await kds_bus.publish({
        "type": "order_dispatched",
        "kds_id": kds_id,
        "order_id": order_id,
        "items": items_json,
        "dispatched_at": dispatched_at,
    })
    return {"kds_id": kds_id, "order_id": order_id, "status": "dispatched", "items": items_json}


async def deduct_inventory(order_id: str) -> Dict[str, Any]:
    """Deduct all BOM + modifier ingredients in ONE transaction.

    Previously each ingredient was read/updated/committed on its own
    connection, so a failure mid-way left partially deducted stock. Now a
    single connection, a single BEGIN IMMEDIATE transaction, atomic
    ``current_stock - delta`` decrements, and one commit at the end (any
    failure rolls the whole deduction back).
    """
    alerts: List[str] = []
    ingredient_deltas: Dict[str, Decimal] = {}
    async with get_connection() as conn:
        try:
            await _begin_immediate(conn)
            cursor = await conn.execute(
                "SELECT id, menu_item_id, quantity, modifiers_json FROM order_items WHERE order_id = ?",
                (order_id,),
            )
            order_items = await cursor.fetchall()
            if not order_items:
                raise ValueError(f"No order items found for order_id: {order_id}")

            for item in order_items:
                qty = Decimal(str(item["quantity"]))
                cursor = await conn.execute(
                    "SELECT ingredient_id, unit_qty FROM recipe_bom WHERE menu_item_id = ?",
                    (item["menu_item_id"],),
                )
                for bom in await cursor.fetchall():
                    ing_id = bom["ingredient_id"]
                    ingredient_deltas[ing_id] = ingredient_deltas.get(ing_id, Decimal("0")) + Decimal(str(bom["unit_qty"])) * qty
                # Canonical de-dupe: case/whitespace variants charged once.
                for keyword in canonicalize_modifiers(json.loads(item["modifiers_json"] or "[]")):
                    cursor = await conn.execute(
                        "SELECT ingredient_id, unit_qty FROM modifiers WHERE lower(keyword) = lower(?)",
                        (keyword,),
                    )
                    mod_row = await cursor.fetchone()
                    if mod_row:
                        ing_id = mod_row["ingredient_id"]
                        ingredient_deltas[ing_id] = ingredient_deltas.get(ing_id, Decimal("0")) + Decimal(str(mod_row["unit_qty"])) * qty

            for ing_id, delta in ingredient_deltas.items():
                cursor = await conn.execute(
                    "SELECT current_stock, reorder_threshold FROM inventory WHERE id = ?",
                    (ing_id,),
                )
                inv_row = await cursor.fetchone()
                if not inv_row:
                    raise ValueError(f"Inventory item not found: {ing_id}")
                cursor = await conn.execute(
                    "UPDATE inventory SET current_stock = current_stock - ? WHERE id = ?",
                    (float(delta), ing_id),
                )
                if cursor.rowcount != 1:
                    raise ValueError(f"Inventory item not found: {ing_id}")
                # Re-read on the same connection/transaction for the alert
                # check (act on the post-decrement stock actually written).
                cursor = await conn.execute(
                    "SELECT current_stock, reorder_threshold FROM inventory WHERE id = ?",
                    (ing_id,),
                )
                after = await cursor.fetchone()
                if Decimal(str(after["current_stock"])) < Decimal(str(after["reorder_threshold"])):
                    alerts.append(f"Low stock: {ing_id}")
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
    return {
        "deltas": {k: float(v) for k, v in ingredient_deltas.items()},
        "alerts": alerts,
    }


async def get_menu_item(menu_item_id: str) -> Dict[str, Any]:
    async with get_connection() as conn:
        cursor = await conn.execute(
            "SELECT id, name, category, selling_price, packaging_cost, active FROM menu_items WHERE id = ?",
            (menu_item_id,),
        )
        menu_row = await cursor.fetchone()
    if not menu_row:
        raise ValueError(f"Menu item not found: {menu_item_id}")
    async with get_connection() as conn:
        cursor = await conn.execute(
            "SELECT id, menu_item_id, ingredient_id, unit_qty, unit FROM recipe_bom WHERE menu_item_id = ?",
            (menu_item_id,),
        )
        bom_rows = await cursor.fetchall()
    return {
        "menu_item": dict(menu_row),
        "bom": [dict(bom) for bom in bom_rows],
    }


async def reconcile_shift(shift_id: str, actual_cash: float) -> Dict[str, Any]:
    expected_cash = Decimal("0")
    actual_cash_dec = Decimal(str(actual_cash))
    cash_difference = Decimal("0")
    async with get_connection() as conn:
        try:
            await _begin_immediate(conn)
            cursor = await conn.execute(
                "SELECT id, cashier_id, started_at, expected_cash, status FROM shifts WHERE id = ?",
                (shift_id,),
            )
            shift_row = await cursor.fetchone()
            if not shift_row:
                raise LookupError(f"Shift not found: {shift_id}")
            if shift_row["status"] != "open":
                raise ValueError(f"Shift {shift_id} is already closed")

            expected_cash = Decimal(str(shift_row["expected_cash"] or 0))
            cash_difference = (actual_cash_dec - expected_cash).quantize(Decimal("0.01"))

            # Conditional close: only an OPEN shift can be reconciled, so a
            # concurrent double-reconcile loses the race and fails cleanly.
            cursor = await conn.execute(
                "UPDATE shifts SET actual_cash = ?, cash_difference = ?, ended_at = ?, status = 'closed' WHERE id = ? AND status = 'open'",
                (float(actual_cash_dec), float(cash_difference), _now_iso(), shift_id),
            )
            if cursor.rowcount != 1:
                cursor = await conn.execute(
                    "SELECT status FROM shifts WHERE id = ?", (shift_id,)
                )
                if not await cursor.fetchone():
                    raise LookupError(f"Shift not found: {shift_id}")
                raise ValueError(f"Shift {shift_id} is already closed")
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise

    discrepancy_threshold = Decimal("10.00")
    flagged = abs(cash_difference) > discrepancy_threshold

    return {
        "shift_id": shift_id,
        "expected_cash": float(expected_cash),
        "actual_cash": float(actual_cash_dec),
        "cash_difference": float(cash_difference),
        "flagged_for_review": flagged,
        "status": "closed",
    }


async def open_shift(cashier_id: str, opening_cash: float = 0) -> Dict[str, Any]:
    """Open a cashier shift; expected_cash starts at the opening float."""
    shift_id = f"shift-{uuid.uuid4().hex[:8]}"
    opening = Decimal(str(opening_cash)).quantize(Decimal("0.01"))
    started_at = _now_iso()
    async with get_connection() as conn:
        await conn.execute(
            "INSERT INTO shifts (id, cashier_id, started_at, expected_cash, status) VALUES (?, ?, ?, ?, 'open')",
            (shift_id, cashier_id, started_at, float(opening)),
        )
        await conn.commit()
    return {
        "id": shift_id,
        "cashier_id": cashier_id,
        "started_at": started_at,
        "ended_at": None,
        "expected_cash": float(opening),
        "actual_cash": None,
        "cash_difference": None,
        "status": "open",
    }


async def get_shifts(status: Optional[str] = None) -> List[Dict[str, Any]]:
    """List shifts newest-first; pass status='open'/'closed' to filter."""
    query = (
        "SELECT id, cashier_id, started_at, ended_at, expected_cash, actual_cash,"
        " cash_difference, status FROM shifts"
    )
    params: tuple = ()
    if status:
        query += " WHERE status = ?"
        params = (status,)
    query += " ORDER BY started_at DESC"
    async with get_connection() as conn:
        cursor = await conn.execute(query, params)
        rows = await cursor.fetchall()
    return [dict(row) for row in rows]


async def get_daily_sales_report(date: str) -> Dict[str, Any]:
    """Daily sales from PAID orders.

    A cached snapshot row is only trusted for past dates (e.g. the seeded
    historical day). For today the report is always recomputed from live
    orders and upserted, so payments made during the day show up immediately.
    ``net_revenue`` is subtotal minus loyalty discount (pre-tax earnings).
    """
    # Validate strictly BEFORE any read/write so a bogus date can never
    # persist a row via this GET. Normalise to ISO YYYY-MM-DD.
    try:
        date = datetime.date.fromisoformat(str(date)).isoformat()
    except (ValueError, TypeError):
        raise ValueError(f"Invalid date: {date}")
    today = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    async with get_connection() as conn:
        cursor = await conn.execute(
            "SELECT * FROM daily_sales WHERE date = ?",
            (date,),
        )
        row = await cursor.fetchone()
        if row and date != today:
            return dict(row)

        cursor = await conn.execute(
            "SELECT SUM(total) as gross, SUM(subtotal - COALESCE(discount, 0)) as net, SUM(tax) as tax, COUNT(*) as orders, AVG(total) as avg_basket FROM orders WHERE date(created_at) = ? AND payment_status = 'paid'",
            (date,),
        )
        agg = await cursor.fetchone()

        cursor = await conn.execute(
            "SELECT SUM(total) as cash FROM orders WHERE date(created_at) = ? AND payment_status = 'paid' AND payment_method = 'cash'",
            (date,),
        )
        cash = await cursor.fetchone()

        cursor = await conn.execute(
            "SELECT SUM(total) as card FROM orders WHERE date(created_at) = ? AND payment_status = 'paid' AND payment_method = 'card'",
            (date,),
        )
        card = await cursor.fetchone()

        cursor = await conn.execute(
            "SELECT SUM(total) as mobile FROM orders WHERE date(created_at) = ? AND payment_status = 'paid' AND payment_method = 'mobile'",
            (date,),
        )
        mobile = await cursor.fetchone()

        cursor = await conn.execute(
            "SELECT oi.menu_item_id, SUM(oi.quantity) as qty FROM order_items oi JOIN orders o ON oi.order_id = o.id WHERE date(o.created_at) = ? AND o.payment_status = 'paid' GROUP BY oi.menu_item_id ORDER BY qty DESC LIMIT 1",
            (date,),
        )
        top = await cursor.fetchone()

        gross = float(agg["gross"] or 0)
        net = float(agg["net"] or 0)
        tax = float(agg["tax"] or 0)
        orders = int(agg["orders"] or 0)
        avg_basket = float(agg["avg_basket"] or 0)

        report = {
            "date": date,
            "gross_revenue": round(gross, 2),
            "net_revenue": round(net, 2),
            "tax_collected": round(tax, 2),
            "total_orders": orders,
            "avg_basket_size": round(avg_basket, 2),
            "cash_revenue": round(float(cash["cash"] or 0), 2),
            "card_revenue": round(float(card["card"] or 0), 2),
            "mobile_revenue": round(float(mobile["mobile"] or 0), 2),
            "top_item_id": top["menu_item_id"] if top else None,
            "top_item_quantity": int(top["qty"] or 0) if top else 0,
        }

        # Cache only today/past snapshots. Future dates are computed live
        # and returned WITHOUT persisting a (bogus) zero row on a GET.
        if date <= today:
            await conn.execute(
                "INSERT OR REPLACE INTO daily_sales (id, date, gross_revenue, net_revenue, tax_collected, total_orders, avg_basket_size, cash_revenue, card_revenue, mobile_revenue, top_item_id, top_item_quantity, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"sales-{date}",
                    date,
                    report["gross_revenue"],
                    report["net_revenue"],
                    report["tax_collected"],
                    report["total_orders"],
                    report["avg_basket_size"],
                    report["cash_revenue"],
                    report["card_revenue"],
                    report["mobile_revenue"],
                    report["top_item_id"],
                    report["top_item_quantity"],
                    _now_iso(),
                ),
            )
            await conn.commit()

    return report

async def get_menu_engineering() -> Dict[str, Any]:
    menu_items = []
    async with get_connection() as conn:
        cursor = await conn.execute(
            "SELECT id, name, category, selling_price, packaging_cost FROM menu_items WHERE active = 1"
        )
        menu_rows = await cursor.fetchall()
        for row in menu_rows:
            item = dict(row)
            cursor2 = await conn.execute(
                "SELECT ingredient_id, unit_qty FROM recipe_bom WHERE menu_item_id = ?",
                (item["id"],),
            )
            bom_rows = await cursor2.fetchall()
            ingredient_cost = Decimal("0")
            for bom in bom_rows:
                cursor3 = await conn.execute(
                    "SELECT cost_per_unit FROM inventory WHERE id = ?",
                    (bom["ingredient_id"],),
                )
                inv_row = await cursor3.fetchone()
                if inv_row:
                    ingredient_cost += Decimal(str(bom["unit_qty"])) * Decimal(str(inv_row["cost_per_unit"]))
            packaging = Decimal(str(item["packaging_cost"]))
            total_cost = (ingredient_cost + packaging).quantize(Decimal("0.01"))
            selling = Decimal(str(item["selling_price"]))
            profit_margin = (selling - total_cost).quantize(Decimal("0.01"))
            menu_items.append({
                "menu_item_id": item["id"],
                "name": item["name"],
                "category": item["category"],
                "selling_price": float(selling),
                "ingredient_cost": float(ingredient_cost),
                "packaging_cost": float(packaging),
                "total_cost": float(total_cost),
                "profit_margin": float(profit_margin),
                "margin_percent": round((float(profit_margin) / float(selling)) * 100, 1) if selling > 0 else 0.0,
            })

    # Real popularity: total quantity sold per menu item across all orders.
    volumes: Dict[str, int] = {}
    async with get_connection() as conn:
        cursor = await conn.execute(
            "SELECT menu_item_id, SUM(quantity) as qty FROM order_items GROUP BY menu_item_id"
        )
        for row in await cursor.fetchall():
            volumes[row["menu_item_id"]] = int(row["qty"] or 0)

    stars = []
    puzzles = []
    plowhorses = []
    dogs = []

    for item in menu_items:
        volume = volumes.get(item["menu_item_id"], 0)
        if item["profit_margin"] >= 2.0 and volume >= 30:
            stars.append(item)
        elif item["profit_margin"] >= 2.0:
            puzzles.append(item)
        elif volume >= 30:
            plowhorses.append(item)
        else:
            dogs.append(item)

    return {
        "matrix": {
            "stars": stars,
            "puzzles": puzzles,
            "plowhorses": plowhorses,
            "dogs": dogs,
        },
        "summary": {
            "total_items": len(menu_items),
            "avg_margin_percent": round(sum(i["margin_percent"] for i in menu_items) / len(menu_items), 1) if menu_items else 0.0,
        },
    }


async def record_waste(ingredient_id: str, quantity: float, unit: str, reason: str, recorded_by: str) -> Dict[str, Any]:
    waste_id = f"waste-{uuid.uuid4().hex[:8]}"
    qty = Decimal(str(quantity))
    async with get_connection() as conn:
        try:
            await _begin_immediate(conn)
            cursor = await conn.execute(
                "SELECT current_stock, unit FROM inventory WHERE id = ?", (ingredient_id,)
            )
            inv_row = await cursor.fetchone()
            if not inv_row:
                raise LookupError(f"Inventory item not found: {ingredient_id}")
            if qty <= 0:
                raise ValueError(f"Waste quantity must be greater than 0: {quantity}")
            if canonicalize_modifier(unit) != canonicalize_modifier(inv_row["unit"] or ""):
                raise ValueError(
                    f"Waste unit '{unit}' does not match inventory unit '{inv_row['unit']}' for {ingredient_id}"
                )
            if qty > Decimal(str(inv_row["current_stock"] or 0)):
                raise ValueError(
                    f"Waste quantity {quantity} exceeds current stock {inv_row['current_stock']} for {ingredient_id}"
                )
            await conn.execute(
                "INSERT INTO waste_logs (id, ingredient_id, quantity, unit, reason, recorded_by, recorded_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (waste_id, ingredient_id, quantity, unit, reason, recorded_by, _now_iso()),
            )
            # Wasted stock leaves the shelf, not just the log book. The
            # stock guard makes the decrement conditional/atomic.
            cursor = await conn.execute(
                "UPDATE inventory SET current_stock = current_stock - ? WHERE id = ? AND current_stock >= ?",
                (quantity, ingredient_id, quantity),
            )
            if cursor.rowcount != 1:
                raise ValueError(
                    f"Waste quantity {quantity} exceeds current stock for {ingredient_id}"
                )
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise
    return {"waste_id": waste_id, "ingredient_id": ingredient_id, "quantity": quantity, "unit": unit}


async def get_waste_analytics(date: Optional[str] = None) -> Dict[str, Any]:
    async with get_connection() as conn:
        if date:
            cursor = await conn.execute(
                "SELECT ingredient_id, SUM(quantity) as total_waste FROM waste_logs WHERE date(recorded_at) = ? GROUP BY ingredient_id",
                (date,),
            )
        else:
            cursor = await conn.execute(
                "SELECT ingredient_id, SUM(quantity) as total_waste FROM waste_logs GROUP BY ingredient_id",
            )
        waste_rows = await cursor.fetchall()

        waste_by_ingredient = {row["ingredient_id"]: float(row["total_waste"] or 0) for row in waste_rows}

        if date:
            cursor = await conn.execute(
                "SELECT oi.menu_item_id, SUM(oi.quantity) as qty FROM order_items oi JOIN orders o ON oi.order_id = o.id WHERE date(o.created_at) = ? GROUP BY oi.menu_item_id",
                (date,),
            )
        else:
            cursor = await conn.execute(
                "SELECT oi.menu_item_id, SUM(oi.quantity) as qty FROM order_items oi JOIN orders o ON oi.order_id = o.id GROUP BY oi.menu_item_id"
            )
        sales_rows = await cursor.fetchall()

        theoretical_consumption = {}
        for row in sales_rows:
            menu_item_id = row["menu_item_id"]
            qty = row["qty"]
            cursor2 = await conn.execute(
                "SELECT ingredient_id, unit_qty FROM recipe_bom WHERE menu_item_id = ?",
                (menu_item_id,),
            )
            bom_rows = await cursor2.fetchall()
            for bom in bom_rows:
                ing_id = bom["ingredient_id"]
                theoretical_consumption[ing_id] = theoretical_consumption.get(ing_id, 0) + float(bom["unit_qty"]) * qty

    # Waste share = wasted / (theoretical use + wasted). Flag ingredients
    # wasting more than 10% of everything that passed through them,
    # including ingredients wasted without any matching sales.
    variance = {}
    for ing_id in set(theoretical_consumption) | set(waste_by_ingredient):
        theoretical = theoretical_consumption.get(ing_id, 0)
        actual = waste_by_ingredient.get(ing_id, 0)
        denom = theoretical + actual
        variance_pct = (actual / denom * 100) if denom > 0 else 0.0
        variance[ing_id] = {
            "theoretical": round(theoretical, 2),
            "actual_waste": round(actual, 2),
            "variance_pct": round(variance_pct, 1),
            "flagged": variance_pct > 10.0,
        }

    return {
        "waste_by_ingredient": waste_by_ingredient,
        "theoretical_consumption": theoretical_consumption,
        "variance": variance,
        "high_variance_items": [k for k, v in variance.items() if v["flagged"]],
    }


async def get_branches() -> Dict[str, Any]:
    async with get_connection() as conn:
        cursor = await conn.execute(
            "SELECT id, name, location, manager_id, status FROM branches"
        )
        rows = await cursor.fetchall()
    return {"branches": [dict(row) for row in rows]}


async def get_branch_sales(branch_id: str, days: int = 7) -> Dict[str, Any]:
    async with get_connection() as conn:
        cursor = await conn.execute(
            "SELECT date, gross_revenue, net_revenue, total_orders, avg_basket_size FROM historical_sales WHERE branch_id = ? ORDER BY date DESC LIMIT ?",
            (branch_id, days),
        )
        rows = await cursor.fetchall()
    return {
        "branch_id": branch_id,
        "days": days,
        "sales": [dict(row) for row in rows],
    }


async def get_branch_comparison() -> Dict[str, Any]:
    async with get_connection() as conn:
        cursor = await conn.execute(
            "SELECT branch_id, SUM(gross_revenue) as total_revenue, SUM(total_orders) as total_orders, AVG(avg_basket_size) as avg_basket FROM historical_sales GROUP BY branch_id"
        )
        rows = await cursor.fetchall()
    comparison = []
    for row in rows:
        comparison.append(dict(row))
    return {"comparison": comparison}


async def get_forecast(days: int = 7) -> Dict[str, Any]:
    async with get_connection() as conn:
        cursor = await conn.execute(
            "SELECT date, SUM(gross_revenue) as daily_revenue, SUM(total_orders) as daily_orders FROM historical_sales GROUP BY date ORDER BY date DESC LIMIT 30"
        )
        rows = await cursor.fetchall()
    
    if not rows:
        # Full zero-shaped payload matching ForecastOut (previously this
        # returned only {forecast, method} and 500'd on validation).
        return {
            "forecast": [
                {"date_offset": i + 1, "predicted_revenue": 0.0, "predicted_orders": 0.0}
                for i in range(days)
            ],
            "method": "no_data",
            "based_on_days": 0,
            "avg_daily_revenue": 0.0,
            "avg_daily_orders": 0.0,
        }
    
    revenues = [float(row["daily_revenue"] or 0) for row in rows]
    orders = [float(row["daily_orders"] or 0) for row in rows]
    
    avg_revenue = sum(revenues) / len(revenues) if revenues else 0
    avg_orders = sum(orders) / len(orders) if orders else 0
    
    forecast = []
    for i in range(days):
        forecast.append({
            "date_offset": i + 1,
            "predicted_revenue": round(avg_revenue, 2),
            "predicted_orders": round(avg_orders, 0),
        })
    
    return {
        "forecast": forecast,
        "method": "rolling_avg_30d",
        "based_on_days": len(revenues),
        "avg_daily_revenue": round(avg_revenue, 2),
        "avg_daily_orders": round(avg_orders, 0),
    }


PAYMENT_METHODS = ("cash", "card", "mobile")


async def record_payment(order_id: str, payment_method: str, shift_id: Optional[str] = None) -> Dict[str, Any]:
    """Mark an order as paid, accrue loyalty points, and bank cash to a shift.

    Loyalty: customers earn 1 point per whole currency unit of order total.
    Cash payments add the order total to the open shift's expected_cash —
    the given shift_id, or the only open shift when there is exactly one.
    """
    if payment_method not in PAYMENT_METHODS:
        raise ValueError(f"Invalid payment method: {payment_method}")

    total = Decimal("0")
    points_earned = 0
    reward_points = None
    banked_shift_id = None
    async with get_connection() as conn:
        try:
            await _begin_immediate(conn)
            cursor = await conn.execute(
                "SELECT id, customer_id, total, payment_status FROM orders WHERE id = ?",
                (order_id,),
            )
            order = await cursor.fetchone()
            if not order:
                raise LookupError(f"Order not found: {order_id}")
            if order["payment_status"] == "paid":
                raise ValueError(f"Order {order_id} is already paid")

            total = Decimal(str(order["total"] or 0))
            customer_id = order["customer_id"]

            # Resolve the cash drawer BEFORE mutating anything, so a bad
            # shift_id fails cleanly with the order still pending.
            if payment_method == "cash":
                if shift_id:
                    cursor = await conn.execute(
                        "SELECT id FROM shifts WHERE id = ? AND status = 'open'",
                        (shift_id,),
                    )
                    shift_row = await cursor.fetchone()
                    if not shift_row:
                        raise LookupError(f"Open shift not found: {shift_id}")
                    banked_shift_id = shift_id
                else:
                    cursor = await conn.execute(
                        "SELECT id FROM shifts WHERE status = 'open'"
                    )
                    open_shifts = await cursor.fetchall()
                    if len(open_shifts) == 1:
                        banked_shift_id = open_shifts[0]["id"]
                    # With zero or several open shifts we do not guess a drawer:
                    # the payment is recorded but banked nowhere (shift_id=None).

            # Atomic check-and-pay: the conditional UPDATE only succeeds for
            # the caller that flips the order out of its unpaid state. A
            # concurrent double-pay loses (rowcount 0) and fails cleanly
            # BEFORE any points/shift banking below can happen.
            cursor = await conn.execute(
                "UPDATE orders SET payment_status = 'paid', payment_method = ? "
                "WHERE id = ? AND COALESCE(payment_status, '') <> 'paid'",
                (payment_method, order_id),
            )
            if cursor.rowcount != 1:
                cursor = await conn.execute(
                    "SELECT payment_status FROM orders WHERE id = ?", (order_id,)
                )
                current = await cursor.fetchone()
                if not current:
                    raise LookupError(f"Order not found: {order_id}")
                raise ValueError(f"Order {order_id} is already paid")

            if customer_id:
                points_earned = int(total)
                await conn.execute(
                    "UPDATE customers SET reward_points = reward_points + ? WHERE id = ?",
                    (points_earned, customer_id),
                )
                cursor = await conn.execute(
                    "SELECT reward_points FROM customers WHERE id = ?",
                    (customer_id,),
                )
                row = await cursor.fetchone()
                reward_points = row["reward_points"] if row else None

            if banked_shift_id:
                await conn.execute(
                    "UPDATE shifts SET expected_cash = expected_cash + ? WHERE id = ?",
                    (float(total), banked_shift_id),
                )

            await conn.commit()
        except Exception:
            await conn.rollback()
            raise

    return {
        "order_id": order_id,
        "payment_status": "paid",
        "payment_method": payment_method,
        "total": float(total),
        "points_earned": points_earned,
        "customer_reward_points": reward_points,
        "shift_id": banked_shift_id,
    }


async def delete_order(order_id: str) -> None:
    """Remove an order and its dependent rows (used to clean up failed orders)."""
    async with get_connection() as conn:
        await conn.execute("DELETE FROM kds_orders WHERE order_id = ?", (order_id,))
        await conn.execute("DELETE FROM order_items WHERE order_id = ?", (order_id,))
        await conn.execute("DELETE FROM orders WHERE id = ?", (order_id,))
        await conn.commit()


KDS_ACTIVE_STATUSES = ("dispatched", "acknowledged", "in_progress")
KDS_STATUSES = KDS_ACTIVE_STATUSES + ("completed",)

# Legal forward flow: dispatched -> acknowledged -> in_progress -> completed.
# Same-state transitions are idempotent (always allowed); anything else
# (skipping a stage or going backwards) is rejected.
KDS_TRANSITIONS: Dict[str, Any] = {
    "pending": {"pending", "dispatched"},
    "dispatched": {"dispatched", "acknowledged"},
    "acknowledged": {"acknowledged", "in_progress"},
    "in_progress": {"in_progress", "completed"},
    "completed": {"completed"},
}


async def get_kds_orders(status: Optional[str] = None, include_completed: bool = False) -> Dict[str, Any]:
    query = "SELECT id, order_id, items_json, status, dispatched_at FROM kds_orders"
    params: List[Any] = []
    if status:
        query += " WHERE status = ?"
        params.append(status)
    elif not include_completed:
        placeholders = ", ".join("?" for _ in KDS_ACTIVE_STATUSES)
        query += f" WHERE status IN ({placeholders})"
        params.extend(KDS_ACTIVE_STATUSES)
    query += " ORDER BY dispatched_at ASC"

    async with get_connection() as conn:
        cursor = await conn.execute(query, params)
        rows = await cursor.fetchall()

    orders = [
        {
            "kds_id": row["id"],
            "order_id": row["order_id"],
            "items": json.loads(row["items_json"] or "[]"),
            "status": row["status"],
            "dispatched_at": row["dispatched_at"],
        }
        for row in rows
    ]
    return {"orders": orders}


async def update_kds_status(kds_id: str, status: str) -> Dict[str, Any]:
    if status not in KDS_STATUSES:
        raise ValueError(f"Invalid KDS status: {status}")

    async with get_connection() as conn:
        try:
            await _begin_immediate(conn)
            cursor = await conn.execute("SELECT status FROM kds_orders WHERE id = ?", (kds_id,))
            row = await cursor.fetchone()
            if not row:
                raise LookupError(f"KDS order not found: {kds_id}")
            current = row["status"]
            if status not in KDS_TRANSITIONS.get(current, set()):
                raise ValueError(
                    f"Invalid KDS status transition: {current} -> {status}"
                )
            # Conditional on the observed current status (race-safe).
            cursor = await conn.execute(
                "UPDATE kds_orders SET status = ? WHERE id = ? AND status = ?",
                (status, kds_id, current),
            )
            if cursor.rowcount != 1:
                raise ValueError(
                    f"Invalid KDS status transition: {current} -> {status}"
                )
            await conn.commit()
        except Exception:
            await conn.rollback()
            raise

    await kds_bus.publish({"type": "status_changed", "kds_id": kds_id, "status": status})
    return {"kds_id": kds_id, "status": status}
