# Cafe OS Intelligence Agent

A small cafe computer system (a “POS” system) with a dashboard.

In simple words, it helps a cafe do these jobs:

- take orders at the counter,
- show kitchen orders on a kitchen screen,
- take payments (cash, card, or mobile),
- open and close a cashier shift and count the cash,
- see low stock and wasted food,
- see daily sales and simple sales reports.

You can run it on your own computer for a demo. You do **not** need a real
payment account, and you do **not** need any API key just to run the demo.

---

## Start here (about 5 minutes)

### 1. You need

- **Python 3.10 or newer** — check with:
  - Windows: `python --version`
  - Mac/Linux: `python3 --version`

No database software is needed. The app creates its own small SQLite
database file (`cafe_os.db`) automatically when it starts.

### 2. Go into the project folder

```bash
git clone <your-repo-url>
cd cafe-os-intelligence-agent
```

(If you already downloaded the folder, just open a terminal inside it.)

### 3. Create a clean Python home (recommended)

This keeps this project's packages separate from other projects.

Windows (PowerShell):

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

Windows (Command Prompt): use `.\.venv\Scripts\activate.bat` instead.

Mac/Linux:

```bash
python3 -m venv .venv
source .venv/bin/activate
```

### 4. Install the app

```bash
python -m pip install -e ".[dev]"
```

On Mac/Linux, use `python3` instead of `python` in the commands below —
everything else is the same.

### 5. Run it

```bash
uvicorn cafe_os.main:app --reload
```

Leave this terminal open. To stop the app later, press `Ctrl+C`.

### 6. Open these pages in your browser

| Page | Address | What it is |
|---|---|---|
| Home | http://127.0.0.1:8000/ | Landing page |
| Dashboard | http://127.0.0.1:8000/dashboard | Main demo screen |
| API docs | http://127.0.0.1:8000/docs | Try every API call in the browser |
| Health check | http://127.0.0.1:8000/healthz | Shows `{"status": "ok", "service": "cafe-os"}` |

That is it — it is already running.

### Try the demo (easiest way to see everything)

On the dashboard, use the demo buttons, or call these two addresses:

- `POST /api/v1/demo/seed` — creates **5 demo orders** with kitchen tickets.
- `POST /api/v1/demo/full` — runs the **whole cafe day** in one go:
  opens a shift → creates orders → sends them to the kitchen screen →
  updates kitchen status → takes payments → records wasted food →
  closes the shift by counting the cash.

The app saves in-flight orders in the same database file, so orders
survive a restart of the server.

---

## Settings (optional — the demo works without them)

Copy the example settings file and edit it only if you need to:

```powershell
Copy-Item .env.example .env
```

| Setting | Default | What it means |
|---|---|---|
| `API_KEY` | *(empty)* | Password for the API. Empty = no password (fine on your own computer, **not** fine on a public website). |
| `OPENROUTER_API_KEY` | *(empty)* | Only needed if you want to type an order in normal words, e.g. “2 lattes”. |
| `OPENROUTER_MODEL` | `mistralai/mistral-7b-instruct` | Which AI model reads those typed orders. |
| `DB_PATH` | `cafe_os.db` | Where the database file lives. |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | Used by hosting services. Locally, just use `uvicorn ... --port 8001` if port 8000 is busy. |

Local tip: the app does not read `.env` by itself. To use it locally, add
`--env-file .env` to the run command:

```bash
uvicorn cafe_os.main:app --reload --env-file .env
```

> Never share a real `API_KEY` or an OpenRouter key in public. Do not
> upload your real `.env` file to GitHub.

---

## Run the tests

```bash
python -m pytest tests/ -v
```

The tests cover the order flow, kitchen updates, and the API-key
protection. Run them after you change code.

---

## How orders work

Send structured items (no AI needed):

```bash
curl -X POST http://127.0.0.1:8000/api/v1/orders \
  -H "Content-Type: application/json" \
  -d '{
    "counter_number": "C1",
    "table_number": "T1",
    "items": [
      {"menu_item_id": "latte-001", "quantity": 2, "modifiers": ["oat milk"], "special_instructions": "extra shot"},
      {"menu_item_id": "muffin-001", "quantity": 1}
    ]
  }'
```

Rules:

- `counter_number` is required. Send **items**, or `raw_order_text`.
- `raw_order_text` (type the order in words) needs `OPENROUTER_API_KEY`;
  without it the API returns a clear 400 error. Send structured `items`
  instead if you have no key.
- The server calculates subtotal, 10% tax, and total, checks stock, gives a
  loyalty discount if the customer has points, and sends the order to the
  kitchen screen automatically.
- `GET /api/v1/orders` lists recent orders. `GET /api/v1/orders/{id}` shows
  one order.

Other useful addresses:

- `GET /api/v1/menu` — the menu.
- `GET /api/v1/inventory/low-stock` — items that are running low.
- `POST /api/v1/inventory/waste` — record wasted/expired food.
- `GET /api/v1/customers/{customer_id}` — one customer's loyalty points.

---

## Payments and shifts (the simple rules)

**Payment** — `POST /api/v1/orders/{id}/pay`

```json
{"payment_method": "cash"}
```

- `payment_method` must be `cash`, `card`, or `mobile`.
- The customer earns loyalty points: **1 point for every whole 1 unit of
  money paid**.
- Cash payments are added to the open shift's expected cash.
- You cannot pay the same order twice (the second try returns 400).
- If more than one shift is open, send `"shift_id"` too, so the cash goes
  into the right drawer. Without it, the payment is recorded but not added
  to any drawer.

**Shift** — one cashier's work period, and counting the drawer:

- `POST /api/v1/shifts` with `{"cashier_id": "ashiqe", "opening_cash": 200}`
  opens a shift (the money already in the drawer is the *opening cash*).
- `GET /api/v1/shifts` lists shifts. Add `?status=open` or `?status=closed`
  to filter.
- `POST /api/v1/shifts/{id}/reconcile` with `{"actual_cash": 1250}` counts
  the drawer: it records the real cash, the difference from what the system
  expected, and **closes the shift**.

---

## Kitchen screen (KDS)

- `GET /api/v1/kds/orders` — active kitchen tickets
  (`?status=...`, or `?include_completed=true` to also see finished ones).
- `WS /ws/kds` — the live connection. When a kitchen screen connects, the
  server first sends a `snapshot` of active tickets. Every new order sends
  an `order_dispatched` message.
- A kitchen screen can send `{"type": "ping"}` and gets `{"type": "pong"}`.
- To move a ticket, send:

```json
{"type": "status_update", "kds_id": "<ticket-id>", "status": "in_progress"}
```

Ticket status goes: `dispatched` → `acknowledged` → `in_progress` →
`completed`. Every update is sent to all connected kitchen screens.

No WebSocket (e.g. on Vercel, see below)? Use the REST fallback instead:

```bash
curl -X PATCH "http://127.0.0.1:8000/api/v1/kds/orders/<ticket-id>?status=in_progress"
```

The dashboard does this automatically when its WebSocket is closed.

---

## Reports

- `GET /api/v1/reports/daily-sales/{YYYY-MM-DD}` — one day's sales
  (revenue, tax, number of orders, cash/card/mobile totals, top item).
- `GET /api/v1/reports/menu-engineering` — which items are stars, puzzles,
  plowhorses, or dogs (popular/profitable or not).
- `GET /api/v1/reports/waste` — wasted food vs. what the recipes say should
  have been used.
- `GET /api/v1/branches` — list branches.
- `GET /api/v1/branches/{branch_id}/sales?days=7` — one branch's sales.
- `GET /api/v1/branches/compare` — branches compared side by side.
- `GET /api/v1/reports/forecast?days=7` — a simple forecast for the next
  days, based on recent history.

The full, always-up-to-date list is at `/docs` once the app is running.

---

## Password protection (API key)

For local use, leave `API_KEY` empty — no password.

For a **public** deployment, set `API_KEY` to a long random secret. Then
every `/api/v1` address and the kitchen WebSocket need the key, sent as:

- header `X-API-Key: <your-key>`, or
- `?api_key=<your-key>` in the address (needed for WebSockets, because a
  browser cannot send headers when it connects).

`/healthz`, `/docs`, and `/openapi.json` stay public on purpose, so hosting
services can check that the app is alive.

Example:

```bash
curl -H "X-API-Key: $API_KEY" https://<your-url>/api/v1/menu
```

---

## Put it online (deploy) — optional

First push this repo to GitHub. Then pick **one** way:

### Easiest free options

**Render:** [render.com](https://render.com) → sign up → **New + → Web
Service** → connect this repo → Render reads `render.yaml` automatically →
**Create Web Service**. It will ask you to type the `API_KEY` value (that is
on purpose — the key is never stored in the repo), and it creates a small
persistent disk (`cafe-data`, mounted at `/var/data`) with
`DB_PATH=/var/data/cafe_os.db`. Your address will look like
`https://<your-service>.onrender.com`.

**Railway:** [railway.app](https://railway.app) → sign up → **New Project →
Deploy from GitHub repo** → select this repo → Railway reads
`railway.json` automatically. Then, in your project's **Variables** settings,
set `API_KEY` — and add a **Volume** with its mount path in
`DB_PATH` (for example volume at `/var/data`, `DB_PATH=/var/data/cafe_os.db`).
Your address will look like `https://<your-service>.up.railway.app`.

**Vercel:** the root `main.py` file re-exports the app, so Vercel's Python
detection works with no extra setup — but read the warning below first, and
set `API_KEY` in the project's **Environment Variables** settings if the site
is public.

Genuinely, **set `API_KEY` on the hosting platform** (Render env vars /
Railway Variables / Vercel Environment Variables / `docker run -e API_KEY=...`)
whenever the site is public — an empty key means anyone can call the API.
On your own computer for a demo, leave it empty.

> **Warning — your data only survives a restart if the database file is on
> persistent storage.** The app keeps everything (orders, stock, shifts) in
> one SQLite file.
>
> - **Render:** covered by the disk in `render.yaml` above.
> - **Railway:** only if you added the Volume + `DB_PATH` described above.
> - **Docker:** mount a volume, e.g.
>   `docker run -p 8000:8000 -e DB_PATH=/var/data/cafe_os.db -v cafe-data:/var/data cafe-os`.
> - **Vercel:** **no persistent storage** — the database lives in `/tmp` and
>   is wiped whenever the server restarts or goes idle. Treat Vercel as an
>   ephemeral demo only. Also, the live kitchen WebSocket does not work
>   serverless there; use the REST fallback
>   `PATCH /api/v1/kds/orders/{id}?status=...` instead (see the kitchen
>   screen section above).

### Docker (any server)

```bash
docker build -t cafe-os .
docker run -p 8000:8000 cafe-os
# public use: docker run -p 8000:8000 -e API_KEY=<your-secret-long-key> cafe-os
```

### Temporary public address, no account (advanced)

These helper scripts are Bash (Mac/Linux/Windows with Git Bash or WSL).
They run the app on your computer and give it a temporary
`https://*.trycloudflare.com` address. The address changes every time the
tunnel restarts.

```bash
API_KEY=$(openssl rand -hex 16) ./scripts/run_public_tunnel.sh
./scripts/public_url.sh   # prints the current address and API key
```

On a bare server with nothing installed, `./scripts/bootstrap_deploy.sh`
installs everything, seeds the database on first run, starts the app and
the tunnel, and prints the public API, docs, and kitchen WebSocket
addresses. The current address is saved in `.deploy/public-url.txt` and
the generated key in `.deploy/api-key.txt` (a reconnect can take about a
minute while Cloudflare creates a new address).

---

## Project map (which file does what)

```text
cafe-os-intelligence-agent/
├── cafe_os/
│   ├── main.py        ← the web app and all addresses (API, pages, KDS)
│   ├── db.py          ← database tables and sample data
│   ├── graph.py       ← order processing steps (the "brain" of an order)
│   ├── tools.py       ← payments, shifts, reports, kitchen helpers
│   ├── kds_bus.py     ← sends kitchen updates to all screens live
│   └── static/        ← landing page (/) and dashboard (/dashboard)
├── scripts/
│   ├── seed_db.py               ← create/seed a database file by hand
│   ├── run_public_tunnel.sh     ← temporary public address (advanced)
│   ├── bootstrap_deploy.sh      ← install everything + go online (advanced)
│   └── public_url.sh            ← show the current public address/key
├── tests/             ← automatic checks (run: python -m pytest tests/ -v)
├── main.py            ← root shortcut for Vercel (points to cafe_os.main)
├── pyproject.toml     ← project settings and package list
├── requirements.txt   ← runtime packages only (same list as pyproject's dependencies); test tools (pytest, httpx) live in pyproject's [dev] extra, used by `pip install -e ".[dev]"`
├── .env.example       ← example settings (copy to .env, never share secrets)
├── Dockerfile / render.yaml / railway.json / vercel.json  ← hosting files
└── README.md          ← you are here
```

Create a database file by hand (only if needed; the app also does this on
startup):

```bash
python scripts/seed_db.py --db cafe_os.db
```

---

## Problems and easy fixes

| Problem | Fix |
|---|---|
| “Port already in use” (8000) | Run with another port: `uvicorn cafe_os.main:app --reload --port 8001` |
| `ModuleNotFoundError` / `No module named cafe_os` | Activate `.venv`, then run `python -m pip install -e ".[dev]"` again |
| Typed order (`raw_order_text`) returns 400 | Set `OPENROUTER_API_KEY`, or send structured `items` instead |
| API returns 401 | You set `API_KEY`: send it as the `X-API-Key` header (see above) |
| Paying an order returns 400 | It is already paid — an order can be paid only once |
| Cash is missing from a shift total | Several shifts were open and no `shift_id` was sent with the payment |
| Reset everything to fresh demo data | Stop the server, delete `cafe_os.db`, start again — sample data is recreated (this deletes all current orders) |

---

## Built with

Python 3.10+ · FastAPI · Uvicorn · LangGraph (with a SQLite checkpointer) ·
SQLite (via aiosqlite) · Pydantic · optional OpenRouter AI for typed orders.

## License

MIT — see the `LICENSE` file in the repository root.
