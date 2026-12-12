"""Regression tests for the audit fixes (Batch 1 backend + Batch 2 atomicity).

Covers: atomic check-and-pay (no double loyalty/shift banking), atomic
inventory deduction, empty-history forecast shape, days/date/quantity
input bounds, modifier canonicalisation + de-dupe charging, waste
validation, KDS transition map, shift not-found/double-close semantics,
security headers, /healthz without DB readiness, and LLM output
validation via OrderItemIn.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import uuid
from types import SimpleNamespace

import aiosqlite
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient


@pytest.fixture(scope="session")
def temp_db_path():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    yield path
    os.remove(path)


@pytest_asyncio.fixture(scope="session", autouse=True)
async def patched_db(temp_db_path):
    """Monkeypatch DB_PATH before any cafe_os modules are imported."""
    import cafe_os.db as db_module
    import cafe_os.tools as tools_module
    import cafe_os.graph as graph_module
    import importlib

    importlib.reload(db_module)
    importlib.reload(tools_module)
    importlib.reload(graph_module)

    db_module.DB_PATH = temp_db_path

    await db_module.init_db()
    await db_module.seed_sample_data()

    yield temp_db_path


@pytest_asyncio.fixture
async def client(patched_db):
    from cafe_os.main import app

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


async def _db_connect():
    import cafe_os.db as db_module

    conn = await aiosqlite.connect(db_module.DB_PATH)
    conn.row_factory = aiosqlite.Row
    return conn


async def _insert_customer(customer_id: str, points: int) -> None:
    conn = await _db_connect()
    try:
        await conn.execute(
            "INSERT OR REPLACE INTO customers (id, name, phone, reward_points, preferences) VALUES (?, ?, ?, ?, ?)",
            (customer_id, "Audit Tester", "+15550000000", points, ""),
        )
        await conn.commit()
    finally:
        await conn.close()


async def _customer_points(customer_id: str) -> int:
    conn = await _db_connect()
    try:
        cursor = await conn.execute(
            "SELECT reward_points FROM customers WHERE id = ?", (customer_id,)
        )
        row = await cursor.fetchone()
        return row["reward_points"]
    finally:
        await conn.close()


async def _create_order(client: AsyncClient, counter: str, **kwargs):
    payload = {
        "counter_number": counter,
        "items": [
            {"menu_item_id": "espresso-001", "quantity": 1, "modifiers": [], "special_instructions": ""}
        ],
    }
    payload.update(kwargs)
    resp = await client.post("/api/v1/orders", json=payload)
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# 1. Atomic check-and-pay: no double points / banking
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_double_pay_no_double_points(client: AsyncClient):
    cust = "cust-audit-seq"
    await _insert_customer(cust, 10)
    order = await _create_order(client, "AUD-P1", customer_id=cust)
    order_id = order["order_id"]
    expected_points = int(order["total"])

    first = await client.post(f"/api/v1/orders/{order_id}/pay", json={"payment_method": "card"})
    assert first.status_code == 200, first.text
    assert await _customer_points(cust) == 10 + expected_points

    second = await client.post(f"/api/v1/orders/{order_id}/pay", json={"payment_method": "card"})
    assert second.status_code == 400
    assert "already paid" in second.json()["detail"]
    # The losing payment must not bank points a second time.
    assert await _customer_points(cust) == 10 + expected_points


@pytest.mark.asyncio
async def test_concurrent_double_pay_credits_points_once(client: AsyncClient):
    cust = "cust-audit-conc"
    await _insert_customer(cust, 100)
    order = await _create_order(client, "AUD-P2", customer_id=cust)
    order_id = order["order_id"]
    expected_points = int(order["total"])

    results = await asyncio.gather(
        client.post(f"/api/v1/orders/{order_id}/pay", json={"payment_method": "card"}),
        client.post(f"/api/v1/orders/{order_id}/pay", json={"payment_method": "card"}),
    )
    assert sorted(r.status_code for r in results) == [200, 400]
    assert await _customer_points(cust) == 100 + expected_points


# ---------------------------------------------------------------------------
# 2. Atomic inventory deduction (all-or-nothing)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_deduct_inventory_rolls_back_all_on_missing_ingredient():
    import cafe_os.tools as tools_module

    conn = await _db_connect()
    try:
        cursor = await conn.execute("SELECT current_stock FROM inventory WHERE id = 'ing-001'")
        stock_before = (await cursor.fetchone())["current_stock"]
        suffix = uuid.uuid4().hex[:8]
        order_id = f"ord-audit-deduct-{suffix}"
        menu_id = f"menu-audit-{suffix}"
        now = "2026-08-04T00:00:00Z"
        await conn.execute(
            "INSERT INTO orders (id, counter_number, table_number, customer_id, subtotal, tax, total, payment_status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (order_id, "AUD-D1", None, None, 0, 0, 0, "pending", now),
        )
        await conn.execute(
            "INSERT INTO order_items (id, order_id, menu_item_id, quantity, unit_price, modifiers_json, special_instructions) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (f"item-audit-{suffix}", order_id, menu_id, 1, 1.0, "[]", ""),
        )
        # BOM: one valid ingredient (would deduct) + one that does not exist.
        await conn.execute(
            "INSERT INTO recipe_bom (id, menu_item_id, ingredient_id, unit_qty, unit) VALUES (?, ?, ?, ?, ?)",
            (f"bom-audit-{suffix}-ok", menu_id, "ing-001", 10.0, "ml"),
        )
        await conn.execute(
            "INSERT INTO recipe_bom (id, menu_item_id, ingredient_id, unit_qty, unit) VALUES (?, ?, ?, ?, ?)",
            (f"bom-audit-{suffix}-bad", menu_id, "ing-audit-missing", 5.0, "ml"),
        )
        await conn.commit()
    finally:
        await conn.close()

    with pytest.raises(ValueError):
        await tools_module.deduct_inventory(order_id)

    conn = await _db_connect()
    try:
        cursor = await conn.execute("SELECT current_stock FROM inventory WHERE id = 'ing-001'")
        stock_after = (await cursor.fetchone())["current_stock"]
    finally:
        await conn.close()
    # No partial deduction: the valid ingredient is untouched.
    assert stock_after == pytest.approx(stock_before)


# ---------------------------------------------------------------------------
# 3. Input bounds
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_days_bounds_422(client: AsyncClient):
    assert (await client.get("/api/v1/reports/forecast?days=0")).status_code == 422
    assert (await client.get("/api/v1/reports/forecast?days=91")).status_code == 422
    assert (await client.get("/api/v1/reports/forecast?days=90")).status_code == 200
    assert (await client.get("/api/v1/branches/branch-001/sales?days=0")).status_code == 422
    assert (await client.get("/api/v1/branches/branch-001/sales?days=91")).status_code == 422
    assert (await client.get("/api/v1/branches/branch-001/sales?days=90")).status_code == 200


@pytest.mark.asyncio
async def test_order_input_bounds_422(client: AsyncClient):
    base_item = {"menu_item_id": "espresso-001", "quantity": 1, "modifiers": [], "special_instructions": ""}

    def payload(**over):
        body = {"counter_number": "AUD-B1", "items": [dict(base_item)]}
        body.update(over)
        return body

    # quantity bounds
    resp = await client.post("/api/v1/orders", json=payload(items=[{**base_item, "quantity": 0}]))
    assert resp.status_code == 422
    resp = await client.post("/api/v1/orders", json=payload(items=[{**base_item, "quantity": 1001}]))
    assert resp.status_code == 422
    # counter_number length
    resp = await client.post("/api/v1/orders", json=payload(counter_number="X" * 65))
    assert resp.status_code == 422
    # items count
    resp = await client.post("/api/v1/orders", json=payload(items=[dict(base_item) for _ in range(101)]))
    assert resp.status_code == 422
    # modifiers count / lengths, special_instructions length
    resp = await client.post("/api/v1/orders", json=payload(items=[{**base_item, "modifiers": ["oat milk"] * 21}]))
    assert resp.status_code == 422
    resp = await client.post("/api/v1/orders", json=payload(items=[{**base_item, "special_instructions": "x" * 501}]))
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_daily_sales_bogus_date_422_and_no_row_persisted(client: AsyncClient):
    assert (await client.get("/api/v1/reports/daily-sales/bogus")).status_code == 422
    assert (await client.get("/api/v1/reports/daily-sales/2026-13-40")).status_code == 422

    # A valid future date is answered (zeros) but must not persist a row on GET.
    resp = await client.get("/api/v1/reports/daily-sales/2099-02-02")
    assert resp.status_code == 200, resp.text
    assert resp.json()["total_orders"] == 0

    conn = await _db_connect()
    try:
        cursor = await conn.execute(
            "SELECT COUNT(*) AS n FROM daily_sales WHERE date IN ('bogus', '2026-13-40', '2099-02-02')"
        )
        assert (await cursor.fetchone())["n"] == 0
    finally:
        await conn.close()

    # Tools layer also validates strictly (defence in depth).
    import cafe_os.tools as tools_module

    with pytest.raises(ValueError):
        await tools_module.get_daily_sales_report("not-a-date")


# ---------------------------------------------------------------------------
# 4. Empty-history forecast returns the full ForecastOut shape
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_empty_history_forecast_shape(client: AsyncClient):
    conn = await _db_connect()
    try:
        await conn.execute("DELETE FROM historical_sales")
        await conn.commit()
    finally:
        await conn.close()

    resp = await client.get("/api/v1/reports/forecast?days=3")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["method"] == "no_data"
    assert data["based_on_days"] == 0
    assert data["avg_daily_revenue"] == 0
    assert data["avg_daily_orders"] == 0
    assert len(data["forecast"]) == 3
    assert all(f["predicted_revenue"] == 0 for f in data["forecast"])


# ---------------------------------------------------------------------------
# 5. Modifier canonicalisation: case/whitespace variants charged once
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_modifier_case_dedupe_totals(client: AsyncClient):
    resp = await client.post("/api/v1/orders", json={
        "counter_number": "AUD-M1",
        "items": [{
            "menu_item_id": "latte-001",
            "quantity": 1,
            "modifiers": ["Oat Milk", " oat milk ", "OAT MILK", "Extra Shot", "extra shot"],
            "special_instructions": "Extra Shot please",
        }],
    })
    assert resp.status_code == 200, resp.text
    data = resp.json()
    # Charged once each: 4.50 + 0.50 (oat milk) + 0.75 (extra shot) = 5.75.
    # (Charging every variant would give 7.50+.)
    assert data["subtotal"] == pytest.approx(5.75)
    assert data["items"][0]["modifiers"] == ["oat milk", "extra shot"]

    got = await client.get(f"/api/v1/orders/{data['order_id']}")
    assert got.status_code == 200
    assert got.json()["items"][0]["modifiers"] == ["oat milk", "extra shot"]


# ---------------------------------------------------------------------------
# 6. Waste validation: over-stock, unit mismatch, non-positive quantity
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_waste_over_stock_and_unit_mismatch_rejected(client: AsyncClient):
    conn = await _db_connect()
    try:
        await conn.execute("UPDATE inventory SET current_stock = 50.0 WHERE id = 'ing-005'")
        await conn.commit()
    finally:
        await conn.close()

    over = await client.post("/api/v1/inventory/waste", json={
        "ingredient_id": "ing-005", "quantity": 9999.0, "unit": "pcs",
        "reason": "audit", "recorded_by": "audit-test",
    })
    assert over.status_code == 400, over.text

    wrong_unit = await client.post("/api/v1/inventory/waste", json={
        "ingredient_id": "ing-005", "quantity": 1.0, "unit": "kg",
        "reason": "audit", "recorded_by": "audit-test",
    })
    assert wrong_unit.status_code == 400, wrong_unit.text

    zero_qty = await client.post("/api/v1/inventory/waste", json={
        "ingredient_id": "ing-005", "quantity": 0, "unit": "pcs",
        "reason": "audit", "recorded_by": "audit-test",
    })
    assert zero_qty.status_code == 422

    conn = await _db_connect()
    try:
        cursor = await conn.execute("SELECT current_stock FROM inventory WHERE id = 'ing-005'")
        # Rejected waste must not have deducted anything.
        assert (await cursor.fetchone())["current_stock"] == pytest.approx(50.0)
    finally:
        await conn.close()

    # A valid waste (matching unit, within stock) still succeeds.
    ok = await client.post("/api/v1/inventory/waste", json={
        "ingredient_id": "ing-005", "quantity": 5.0, "unit": "PCS",
        "reason": "audit", "recorded_by": "audit-test",
    })
    assert ok.status_code == 200, ok.text


# ---------------------------------------------------------------------------
# 7. KDS transition map + not-found semantics
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_kds_transition_map(client: AsyncClient):
    order = await _create_order(client, "AUD-K1")
    tickets = (await client.get("/api/v1/kds/orders")).json()
    ticket = next(t for t in tickets if t["order_id"] == order["order_id"])
    kds_id = ticket["kds_id"]
    url = f"/api/v1/kds/orders/{kds_id}"

    # dispatched -> completed (skipping stages) is rejected.
    assert (await client.patch(url, params={"status": "completed"})).status_code == 400
    # dispatched -> acknowledged is the one legal forward step.
    assert (await client.patch(url, params={"status": "acknowledged"})).status_code == 200
    # Same-state is idempotent.
    assert (await client.patch(url, params={"status": "acknowledged"})).status_code == 200
    # acknowledged -> completed skips in_progress: rejected.
    assert (await client.patch(url, params={"status": "completed"})).status_code == 400

    assert (await client.patch(url, params={"status": "in_progress"})).status_code == 200
    # Backwards is rejected.
    assert (await client.patch(url, params={"status": "acknowledged"})).status_code == 400

    assert (await client.patch(url, params={"status": "completed"})).status_code == 200
    # Completed is terminal (except idempotent same-state).
    assert (await client.patch(url, params={"status": "in_progress"})).status_code == 400
    assert (await client.patch(url, params={"status": "completed"})).status_code == 200

    # Unknown ticket -> 404, unknown status -> 400.
    assert (await client.patch("/api/v1/kds/orders/kds-audit-nope", params={"status": "acknowledged"})).status_code == 404
    assert (await client.patch(url, params={"status": "bogus"})).status_code == 400


# ---------------------------------------------------------------------------
# 8. Shift reconcile: missing -> 404, double-close -> 400
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_reconcile_missing_404_and_double_close_400(client: AsyncClient):
    missing = await client.post("/api/v1/shifts/shift-audit-nope/reconcile", json={"actual_cash": 0})
    assert missing.status_code == 404

    opened = await client.post("/api/v1/shifts", json={"cashier_id": "cashier-audit", "opening_cash": 10})
    assert opened.status_code == 201, opened.text
    shift_id = opened.json()["id"]

    first = await client.post(f"/api/v1/shifts/{shift_id}/reconcile", json={"actual_cash": 10})
    assert first.status_code == 200, first.text

    second = await client.post(f"/api/v1/shifts/{shift_id}/reconcile", json={"actual_cash": 10})
    assert second.status_code == 400
    assert "already closed" in second.json()["detail"]


# ---------------------------------------------------------------------------
# 9. Cold-start: /healthz without DB readiness; security headers
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_healthz_without_db_ready(client: AsyncClient, monkeypatch):
    import cafe_os.db as db_module
    from cafe_os.main import app

    async def _boom():
        raise AssertionError("init_db must not be called for /healthz")

    monkeypatch.setattr(db_module, "init_db", _boom)
    app.state._db_ready = False
    try:
        resp = await client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
    finally:
        app.state._db_ready = True


@pytest.mark.asyncio
async def test_security_headers_present(client: AsyncClient, monkeypatch):
    resp = await client.get("/healthz")
    assert resp.status_code == 200
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"
    assert resp.headers["referrer-policy"] == "no-referrer"

    dash = await client.get("/dashboard")
    assert dash.status_code == 200
    assert dash.headers["x-content-type-options"] == "nosniff"
    assert dash.headers["x-frame-options"] == "DENY"

    # Even the 401 auth rejection carries the headers (and proves auth is
    # evaluated before DB init on /api/v1 paths).
    monkeypatch.setenv("API_KEY", "audit-test-key-123456")
    denied = await client.get("/api/v1/menu")
    assert denied.status_code == 401
    assert denied.headers["x-content-type-options"] == "nosniff"
    assert denied.headers["x-frame-options"] == "DENY"


# ---------------------------------------------------------------------------
# 10. LLM output validation via OrderItemIn
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_llm_items_validated_with_order_item_model(monkeypatch):
    import cafe_os.graph as graph_module
    from langchain_core.runnables import RunnableLambda

    def fake_llm(content: str):
        return RunnableLambda(lambda _input: SimpleNamespace(content=content))

    # quantity below the ge=1 bound -> error result, not silent bad data.
    monkeypatch.setattr(
        graph_module, "_get_llm",
        lambda: fake_llm('{"items": [{"menu_item_id": "latte-001", "quantity": 0, "modifiers": [], "special_instructions": ""}]}'),
    )
    state = {"error": None, "raw_order_text": "two lattes", "items": []}
    state = await graph_module.llm_parse_order_node(state)
    assert state["error"] is not None
    assert "llm_parse_failed" in state["error"]

    # Non-numeric quantity type -> also rejected.
    monkeypatch.setattr(
        graph_module, "_get_llm",
        lambda: fake_llm('{"items": [{"menu_item_id": "latte-001", "quantity": "many", "modifiers": [], "special_instructions": ""}]}'),
    )
    state = {"error": None, "raw_order_text": "some lattes", "items": []}
    state = await graph_module.llm_parse_order_node(state)
    assert state["error"] is not None

    # Well-formed output is validated/normalised into clean dicts.
    monkeypatch.setattr(
        graph_module, "_get_llm",
        lambda: fake_llm('{"items": [{"menu_item_id": "latte-001", "quantity": 2, "modifiers": ["oat milk"], "special_instructions": "hot"}]}'),
    )
    state = {"error": None, "raw_order_text": "two oat lattes", "items": []}
    state = await graph_module.llm_parse_order_node(state)
    assert state["error"] is None
    assert state["items"] == [
        {"menu_item_id": "latte-001", "quantity": 2, "modifiers": ["oat milk"], "special_instructions": "hot"}
    ]


# ---------------------------------------------------------------------------
# 11. run_order raising still yields a cleanable error (order_id carried)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_run_order_exception_returns_error_with_order_id(monkeypatch):
    import cafe_os.graph as graph_module

    original = graph_module.get_graph

    class _ExplodingGraph:
        async def ainvoke(self, state, config=None):
            raise RuntimeError("boom")

    monkeypatch.setattr(graph_module, "get_graph", lambda use_llm=False: _ExplodingGraph())
    try:
        result = await graph_module.run_order(
            {"counter_number": "AUD-X1", "items": [], "order_id": "ord-audit-explode-1"}
        )
    finally:
        monkeypatch.setattr(graph_module, "get_graph", original)

    assert result["order_id"] == "ord-audit-explode-1"
    assert result["error"] is not None
    # Payload is JSON-serialisable (parsed items are plain dicts).
    assert json.loads(json.dumps(result))["order_id"] == "ord-audit-explode-1"
