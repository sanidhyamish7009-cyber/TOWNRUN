"""TownRun pilot: two customer-facing gates, one private operator manifest.

Run with: uvicorn app:app --reload
All times and service dates use Asia/Kolkata. This is an MVP, not a payment system.
"""

from __future__ import annotations

import base64
import asyncio
import hashlib
import io
import os
import secrets
import sqlite3
from contextlib import asynccontextmanager, contextmanager
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from PIL import Image, UnidentifiedImageError


BASE = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("TOWNRUN_DB", str(BASE / "data" / "townrun.db"))).resolve()
UPLOAD_DIR = Path(os.getenv("TOWNRUN_UPLOAD_DIR", str(BASE / "data" / "bills"))).resolve()
IST = ZoneInfo("Asia/Kolkata")
MAX_DAILY = int(os.getenv("TOWNRUN_MAX_DAILY_DELIVERIES", "20"))
DEFAULT_GROCERY_CUTOFF = "17:00"
DEFAULT_FOOD_CUTOFF = "18:00"
COOKIE_SECURE = os.getenv("TOWNRUN_SECURE_COOKIE", "0") == "1"
if MAX_DAILY < 1:
    raise RuntimeError("TOWNRUN_MAX_DAILY_DELIVERIES must be positive")

@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    _app.state.loop = asyncio.get_running_loop()
    _app.state.vendor_sockets = set()
    yield


app = FastAPI(title="TownRun pilot", docs_url=None, redoc_url=None, lifespan=lifespan)


def current_time() -> datetime:
    clock = getattr(app.state, "clock", None)
    return clock() if clock else datetime.now(IST)


def local_now() -> datetime:
    return current_time().astimezone(IST)


@contextmanager
def db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA busy_timeout=15000")
    try:
        yield con
    finally:
        con.close()


def init_db():
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    with db() as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.executescript("""
        CREATE TABLE IF NOT EXISTS shops (
          id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
          kind TEXT NOT NULL CHECK(kind IN ('grocery','restaurant')),
          active INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS users (
          id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL UNIQUE,
          phone TEXT NOT NULL, password_hash TEXT NOT NULL,
          role TEXT NOT NULL CHECK(role IN ('student','vendor','operator')),
          shop_id INTEGER REFERENCES shops(id)
        );
        CREATE TABLE IF NOT EXISTS sessions (
          token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
          expires_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS deliveries (
          id INTEGER PRIMARY KEY, student_id INTEGER NOT NULL REFERENCES users(id),
          kind TEXT NOT NULL CHECK(kind IN ('grocery','food')),
          service_date TEXT NOT NULL, meeting_spot TEXT NOT NULL,
          state TEXT NOT NULL DEFAULT 'booked', created_at TEXT NOT NULL,
          completed_at TEXT
        );
        CREATE INDEX IF NOT EXISTS ix_deliveries_date ON deliveries(service_date, kind);
        CREATE TABLE IF NOT EXISTS grocery_items (
          id INTEGER PRIMARY KEY, delivery_id INTEGER NOT NULL REFERENCES deliveries(id),
          item_name TEXT NOT NULL, quantity TEXT NOT NULL,
          estimated_grams INTEGER NOT NULL,
          preferred_shop_id INTEGER REFERENCES shops(id),
          claimed_shop_id INTEGER REFERENCES shops(id),
          price_paise INTEGER, actual_grams INTEGER,
          claimed_at TEXT
        );
        CREATE INDEX IF NOT EXISTS ix_items_open ON grocery_items(claimed_shop_id, preferred_shop_id);
        CREATE TABLE IF NOT EXISTS food_bills (
          id INTEGER PRIMARY KEY, delivery_id INTEGER NOT NULL REFERENCES deliveries(id),
          shop_id INTEGER NOT NULL REFERENCES shops(id),
          order_ref TEXT NOT NULL, image_name TEXT NOT NULL,
          estimated_grams INTEGER NOT NULL, actual_grams INTEGER,
          confirmed_at TEXT, uploaded_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_bills_shop ON food_bills(shop_id, confirmed_at);
        CREATE TABLE IF NOT EXISTS operating_days (
          service_date TEXT PRIMARY KEY,
          grocery_cutoff TEXT NOT NULL, food_cutoff TEXT NOT NULL,
          capacity INTEGER NOT NULL, updated_at TEXT NOT NULL,
          updated_by INTEGER NOT NULL REFERENCES users(id)
        );
        CREATE TABLE IF NOT EXISTS audit_events (
          id INTEGER PRIMARY KEY, created_at TEXT NOT NULL,
          actor_id INTEGER NOT NULL REFERENCES users(id),
          action TEXT NOT NULL, target TEXT NOT NULL, detail TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS money_events (
          id INTEGER PRIMARY KEY, delivery_id INTEGER NOT NULL REFERENCES deliveries(id),
          kind TEXT NOT NULL CHECK(kind IN ('shop_paid','student_collected')),
          amount_paise INTEGER NOT NULL CHECK(amount_paise>0),
          note TEXT NOT NULL, actor_id INTEGER NOT NULL REFERENCES users(id),
          created_at TEXT NOT NULL
        );
        """)
        email = os.getenv("TOWNRUN_ADMIN_EMAIL", "").strip().lower()
        password = os.getenv("TOWNRUN_ADMIN_PASSWORD", "")
        if email and password and not con.execute("SELECT 1 FROM users WHERE role='operator'").fetchone():
            if len(password) < 12:
                raise RuntimeError("Admin password must be at least 12 characters")
            con.execute("INSERT INTO users(name,email,phone,password_hash,role) VALUES(?,?,?,?,?)",
                        ("TownRun operator", email, "operator", hash_password(password), "operator"))


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return salt.hex() + ":" + dk.hex()


def check_password(password: str, stored: str) -> bool:
    try:
        salt_hex, expected = stored.split(":", 1)
        actual = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1)
        return secrets.compare_digest(actual, bytes.fromhex(expected))
    except (ValueError, TypeError):
        return False


def require_user(request: Request, roles: tuple[str, ...] = ()) -> sqlite3.Row:
    raw = request.cookies.get("townrun_session", "")
    if not raw:
        raise HTTPException(401, "Sign in required")
    token_hash = hashlib.sha256(raw.encode()).hexdigest()
    with db() as con:
        user = con.execute("""SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id
                              WHERE s.token_hash=? AND s.expires_at>?""",
                           (token_hash, datetime.now(timezone.utc).isoformat())).fetchone()
    if not user:
        raise HTTPException(401, "Session expired")
    if roles and user["role"] not in roles:
        raise HTTPException(403, "Forbidden")
    return user


def actor(request: Request) -> sqlite3.Row:
    return require_user(request)


def settings_for(con: sqlite3.Connection, day: str) -> dict:
    row = con.execute("SELECT * FROM operating_days WHERE service_date=?", (day,)).fetchone()
    return {"service_date": day, "grocery_cutoff": row["grocery_cutoff"] if row else DEFAULT_GROCERY_CUTOFF,
            "food_cutoff": row["food_cutoff"] if row else DEFAULT_FOOD_CUTOFF,
            "capacity": row["capacity"] if row else MAX_DAILY, "customized": bool(row)}


def clock_time(value: str) -> time:
    return time.fromisoformat(value)


def audit(con: sqlite3.Connection, actor_id: int, action: str, target: str, detail: str):
    con.execute("INSERT INTO audit_events(created_at,actor_id,action,target,detail) VALUES(?,?,?,?,?)",
                (local_now().isoformat(), actor_id, action, target, detail[:500]))


def parse_day(day: str) -> str:
    try:
        return date.fromisoformat(day).isoformat()
    except ValueError:
        raise HTTPException(422, "Use a valid YYYY-MM-DD service date")


class DaySettings(BaseModel):
    grocery_cutoff: str
    food_cutoff: str
    capacity: int = Field(ge=1, le=1000)


@app.get("/api/operator/settings/{day}")
def get_settings(day: str, request: Request):
    require_user(request, ("operator",))
    with db() as con:
        return settings_for(con, parse_day(day))


@app.put("/api/operator/settings/{day}")
def set_settings(day: str, data: DaySettings, request: Request):
    user = require_user(request, ("operator",))
    day = parse_day(day)
    try:
        grocery = datetime.strptime(data.grocery_cutoff, "%H:%M").time()
        food = datetime.strptime(data.food_cutoff, "%H:%M").time()
    except ValueError:
        raise HTTPException(422, "Use 24-hour HH:MM times")
    if not (grocery < food < time(19)) or grocery >= time(18):
        raise HTTPException(422, "Use grocery cutoff before food cutoff, both before their 6/7 PM pickup windows")
    with db() as con:
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("""INSERT INTO operating_days(service_date,grocery_cutoff,food_cutoff,capacity,updated_at,updated_by)
                           VALUES(?,?,?,?,?,?) ON CONFLICT(service_date) DO UPDATE SET
                           grocery_cutoff=excluded.grocery_cutoff,food_cutoff=excluded.food_cutoff,
                           capacity=excluded.capacity,updated_at=excluded.updated_at,updated_by=excluded.updated_by""",
                        (day, grocery.strftime("%H:%M"), food.strftime("%H:%M"),
                         data.capacity, local_now().isoformat(), user["id"]))
            audit(con, user["id"], "settings_updated", day,
                  f"grocery={data.grocery_cutoff}, food={data.food_cutoff}, capacity={data.capacity}")
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
    app.state.loop.call_soon_threadsafe(lambda: asyncio.create_task(notify_vendor_change()))
    return settings_for_read(day)


def settings_for_read(day: str) -> dict:
    with db() as con:
        return settings_for(con, day)


@app.get("/api/schedule")
def public_schedule():
    today = local_now().date().isoformat()
    return settings_for_read(today)


@app.websocket("/ws/vendor")
async def vendor_updates(socket: WebSocket):
    try:
        require_user(socket, ("vendor",))
    except HTTPException:
        await socket.close(code=1008)
        return
    await socket.accept()
    app.state.vendor_sockets.add(socket)
    try:
        while True:
            await socket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        app.state.vendor_sockets.discard(socket)


async def notify_vendor_change():
    for socket in tuple(app.state.vendor_sockets):
        try:
            await socket.send_json({"event": "queue_changed"})
        except Exception:
            app.state.vendor_sockets.discard(socket)


@app.middleware("http")
async def origin_and_headers(request: Request, call_next):
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        origin = request.headers.get("origin")
        if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
            return Response("Cross-origin request rejected", status_code=403)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store" if request.url.path.startswith("/api/") else "public, max-age=300"
    return response


class Credentials(BaseModel):
    email: str
    password: str


class Registration(Credentials):
    name: str = Field(min_length=2, max_length=80)
    phone: str = Field(min_length=7, max_length=20)


@app.post("/api/register")
def register(data: Registration):
    email = data.email.strip().lower()
    if "@" not in email or len(data.password) < 10:
        raise HTTPException(422, "Use a valid email and password of at least 10 characters")
    try:
        with db() as con:
            con.execute("INSERT INTO users(name,email,phone,password_hash,role) VALUES(?,?,?,?,?)",
                        (data.name.strip(), email, data.phone.strip(), hash_password(data.password), "student"))
    except sqlite3.IntegrityError:
        raise HTTPException(409, "Email already registered")
    return {"ok": True}


@app.post("/api/login")
def login(data: Credentials, response: Response):
    with db() as con:
        user = con.execute("SELECT * FROM users WHERE email=?", (data.email.strip().lower(),)).fetchone()
        if not user or not check_password(data.password, user["password_hash"]):
            raise HTTPException(401, "Incorrect email or password")
        token = secrets.token_urlsafe(32)
        expires = datetime.now(timezone.utc) + timedelta(days=7)
        con.execute("INSERT INTO sessions(token_hash,user_id,expires_at) VALUES(?,?,?)",
                    (hashlib.sha256(token.encode()).hexdigest(), user["id"], expires.isoformat()))
    response.set_cookie("townrun_session", token, httponly=True, secure=COOKIE_SECURE,
                        samesite="strict", max_age=7 * 86400, path="/")
    return {"role": user["role"], "name": user["name"]}


@app.post("/api/logout")
def logout(request: Request, response: Response):
    raw = request.cookies.get("townrun_session", "")
    with db() as con:
        con.execute("DELETE FROM sessions WHERE token_hash=?", (hashlib.sha256(raw.encode()).hexdigest(),))
    response.delete_cookie("townrun_session", path="/")
    return {"ok": True}


@app.get("/api/me")
def me(user=Depends(actor)):
    return {"id": user["id"], "name": user["name"], "role": user["role"], "shop_id": user["shop_id"]}


@app.get("/api/shops")
def shops(user=Depends(actor)):
    with db() as con:
        return [dict(r) for r in con.execute("SELECT id,name,kind FROM shops WHERE active=1 ORDER BY name")]


class ShopInput(BaseModel):
    name: str = Field(min_length=2, max_length=100)
    kind: Literal["grocery", "restaurant"]
    vendor_name: str = Field(min_length=2, max_length=80)
    vendor_email: str
    vendor_phone: str = Field(min_length=7, max_length=20)
    vendor_password: str = Field(min_length=10)


@app.post("/api/operator/shops")
def add_shop(data: ShopInput, request: Request):
    require_user(request, ("operator",))
    with db() as con:
        try:
            con.execute("BEGIN IMMEDIATE")
            shop_id = con.execute("INSERT INTO shops(name,kind) VALUES(?,?)",
                                  (data.name.strip(), data.kind)).lastrowid
            con.execute("""INSERT INTO users(name,email,phone,password_hash,role,shop_id)
                           VALUES(?,?,?,?,?,?)""",
                        (data.vendor_name.strip(), data.vendor_email.strip().lower(),
                         data.vendor_phone.strip(), hash_password(data.vendor_password), "vendor", shop_id))
            con.execute("COMMIT")
        except sqlite3.IntegrityError:
            con.execute("ROLLBACK")
            raise HTTPException(409, "Shop or vendor email already exists")
    return {"shop_id": shop_id}


def service_day(con: sqlite3.Connection, kind: str, now: datetime) -> str:
    settings = settings_for(con, now.date().isoformat())
    cutoff = clock_time(settings["grocery_cutoff"] if kind == "grocery" else settings["food_cutoff"])
    return (now.date() + (timedelta(days=1) if now.time() >= cutoff else timedelta())).isoformat()


def ensure_before_cutoff(con: sqlite3.Connection, kind: str, service_date: str, now: datetime):
    target = date.fromisoformat(service_date)
    settings = settings_for(con, service_date)
    cutoff = clock_time(settings["grocery_cutoff"] if kind == "grocery" else settings["food_cutoff"])
    if target < now.date() or (target == now.date() and now.time() >= cutoff):
        raise HTTPException(409, "This day's cutoff has passed")


class GroceryLine(BaseModel):
    item_name: str = Field(min_length=2, max_length=120)
    quantity: str = Field(min_length=1, max_length=50)
    estimated_grams: int = Field(ge=1, le=100_000)
    preferred_shop_id: int | None = None


class GroceryRequest(BaseModel):
    meeting_spot: str = Field(min_length=3, max_length=180)
    items: list[GroceryLine] = Field(min_length=1, max_length=30)


class FoodRequest(BaseModel):
    meeting_spot: str = Field(min_length=3, max_length=180)


def reserve(con: sqlite3.Connection, student_id: int, kind: str, spot: str, now: datetime) -> tuple[int, str]:
    day = service_day(con, kind, now)
    settings = settings_for(con, day)
    count = con.execute("SELECT COUNT(*) FROM deliveries WHERE service_date=? AND state!='cancelled'", (day,)).fetchone()[0]
    if count >= settings["capacity"]:
        raise HTTPException(409, "The single route is full for this day")
    delivery_id = con.execute("""INSERT INTO deliveries(student_id,kind,service_date,meeting_spot,created_at)
                                 VALUES(?,?,?,?,?)""",
                              (student_id, kind, day, spot.strip(), now.isoformat())).lastrowid
    return delivery_id, day


@app.post("/api/student/groceries")
def create_grocery(data: GroceryRequest, request: Request):
    user = require_user(request, ("student",))
    now = local_now()
    with db() as con:
        try:
            con.execute("BEGIN IMMEDIATE")
            for line in data.items:
                if line.preferred_shop_id is not None and not con.execute(
                    "SELECT 1 FROM shops WHERE id=? AND kind='grocery' AND active=1", (line.preferred_shop_id,)
                ).fetchone():
                    raise HTTPException(422, "Select an active grocery partner")
            did, day = reserve(con, user["id"], "grocery", data.meeting_spot, now)
            con.executemany("""INSERT INTO grocery_items(delivery_id,item_name,quantity,estimated_grams,preferred_shop_id)
                               VALUES(?,?,?,?,?)""",
                            [(did, x.item_name.strip(), x.quantity.strip(), x.estimated_grams, x.preferred_shop_id)
                             for x in data.items])
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
    return {"delivery_id": did, "service_date": day, "message": "Grocery basket saved"}


@app.post("/api/student/food")
def create_food(data: FoodRequest, request: Request):
    user = require_user(request, ("student",))
    now = local_now()
    with db() as con:
        try:
            con.execute("BEGIN IMMEDIATE")
            did, day = reserve(con, user["id"], "food", data.meeting_spot, now)
            cutoff = settings_for(con, day)["food_cutoff"]
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
    return {"delivery_id": did, "service_date": day,
            "message": f"Slot reserved for {day}. Pay restaurants directly, then upload every bill before {cutoff} IST."}


class BillInput(BaseModel):
    shop_id: int
    order_ref: str = Field(min_length=2, max_length=100)
    estimated_grams: int = Field(ge=1, le=100_000)
    image_data: str


@app.post("/api/student/food/{delivery_id}/bills")
def add_bill(delivery_id: int, data: BillInput, request: Request):
    user = require_user(request, ("student",))
    now = local_now()
    with db() as con:
        delivery = con.execute("SELECT * FROM deliveries WHERE id=? AND student_id=? AND kind='food'",
                               (delivery_id, user["id"])).fetchone()
        if not delivery:
            raise HTTPException(404, "Food delivery not found")
        ensure_before_cutoff(con, "food", delivery["service_date"], now)
        if not con.execute("SELECT 1 FROM shops WHERE id=? AND kind='restaurant' AND active=1", (data.shop_id,)).fetchone():
            raise HTTPException(422, "Select an onboarded restaurant")
        if con.execute("SELECT COUNT(*) FROM food_bills WHERE delivery_id=?", (delivery_id,)).fetchone()[0] >= 8:
            raise HTTPException(422, "Maximum eight restaurant bills per delivery")
        try:
            encoded = data.image_data.split(",", 1)[-1]
            raw = base64.b64decode(encoded, validate=True)
            if len(raw) > 2_000_000 or len(raw) < 16:
                raise ValueError("size")
            with Image.open(io.BytesIO(raw)) as img:
                img.verify()
            with Image.open(io.BytesIO(raw)) as img:
                fmt = img.format
            if fmt not in ("JPEG", "PNG", "WEBP"):
                raise ValueError("type")
        except (ValueError, UnidentifiedImageError, OSError):
            raise HTTPException(422, "Upload a valid JPG, PNG or WebP image under 2 MB")
        suffix = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}[fmt]
        name = secrets.token_hex(24) + suffix
        (UPLOAD_DIR / name).write_bytes(raw)
        try:
            con.execute("""INSERT INTO food_bills(delivery_id,shop_id,order_ref,image_name,estimated_grams,uploaded_at)
                           VALUES(?,?,?,?,?,?)""",
                        (delivery_id, data.shop_id, data.order_ref.strip(), name,
                         data.estimated_grams, now.isoformat()))
        except Exception:
            (UPLOAD_DIR / name).unlink(missing_ok=True)
            raise
    return {"ok": True}


def fee(kind: str, grams: int) -> int:
    base = 2000 if kind == "food" else 1000
    step = 2000 if kind == "food" else 1000
    cap = 80 if kind == "food" else 150
    extra = max(0, grams - base)
    return min(cap, 30 + 10 * ((extra + step - 1) // step))


def delivery_view(con: sqlite3.Connection, row: sqlite3.Row):
    d = dict(row)
    settings = settings_for(con, d["service_date"])
    d["order_cutoff"] = settings["grocery_cutoff"] if d["kind"] == "grocery" else settings["food_cutoff"]
    if d["kind"] == "grocery":
        items = [dict(x) for x in con.execute("""SELECT id,item_name,quantity,estimated_grams,
                            preferred_shop_id,claimed_shop_id,price_paise,actual_grams,claimed_at
                            FROM grocery_items WHERE delivery_id=? ORDER BY id""", (d["id"],))]
        grams = sum(x["actual_grams"] or x["estimated_grams"] for x in items)
        d["items"] = items
        d["shop_total_paise"] = sum(x["price_paise"] or 0 for x in items)
        d["weight_is_final"] = all(x["actual_grams"] is not None for x in items)
    else:
        bills = [dict(x) for x in con.execute("""SELECT id,shop_id,order_ref,estimated_grams,
                            actual_grams,confirmed_at,uploaded_at FROM food_bills
                            WHERE delivery_id=? ORDER BY id""", (d["id"],))]
        grams = sum(x["actual_grams"] or x["estimated_grams"] for x in bills)
        d["bills"] = bills
        d["weight_is_final"] = bool(bills) and all(x["actual_grams"] is not None for x in bills)
    d["total_grams"] = grams
    d["delivery_fee_rupees"] = fee(d["kind"], grams) if grams else 30
    return d


@app.get("/api/student/deliveries")
def my_deliveries(request: Request):
    user = require_user(request, ("student",))
    with db() as con:
        return [delivery_view(con, r) for r in con.execute(
            "SELECT * FROM deliveries WHERE student_id=? ORDER BY id DESC LIMIT 50", (user["id"],))]


@app.get("/api/vendor/queue")
def vendor_queue(request: Request):
    user = require_user(request, ("vendor",))
    now = local_now()
    today = now.date().isoformat()
    with db() as con:
        shop = con.execute("SELECT kind,name FROM shops WHERE id=? AND active=1", (user["shop_id"],)).fetchone()
        if not shop:
            raise HTTPException(403, "Shop inactive")
        if shop["kind"] == "grocery":
            settings = settings_for(con, today)
            visible = []
            if clock_time(settings["grocery_cutoff"]) <= now.time() < time(18):
                visible = [dict(x) for x in con.execute("""SELECT gi.id,gi.item_name,gi.quantity,gi.estimated_grams,
                          gi.preferred_shop_id,d.id AS delivery_id FROM grocery_items gi
                          JOIN deliveries d ON d.id=gi.delivery_id
                          WHERE d.service_date=? AND d.state='booked' AND gi.claimed_shop_id IS NULL
                          AND (gi.preferred_shop_id IS NULL OR gi.preferred_shop_id=?) ORDER BY gi.id""",
                          (today, user["shop_id"]))]
            mine = [dict(x) for x in con.execute("""SELECT gi.id,gi.item_name,gi.quantity,gi.actual_grams,
                      gi.price_paise,gi.claimed_at,d.id AS delivery_id,d.state AS delivery_state FROM grocery_items gi
                      JOIN deliveries d ON d.id=gi.delivery_id
                      WHERE d.service_date=? AND gi.claimed_shop_id=? ORDER BY gi.id""", (today, user["shop_id"]))]
            return {"shop": shop["name"], "kind": "grocery", "open": visible, "mine": mine,
                    "claim_start": settings["grocery_cutoff"], "claim_end": "18:00"}
        bills = [dict(x) for x in con.execute("""SELECT b.id,b.order_ref,b.estimated_grams,b.actual_grams,
                   b.confirmed_at,d.id AS delivery_id FROM food_bills b
                   JOIN deliveries d ON d.id=b.delivery_id
                   WHERE d.service_date=? AND d.state='booked' AND b.shop_id=? ORDER BY b.id""", (today, user["shop_id"]))]
        return {"shop": shop["name"], "kind": "restaurant", "bills": bills}


class ClaimInput(BaseModel):
    price_rupees: float = Field(ge=0, le=100_000)
    actual_grams: int = Field(ge=1, le=100_000)


@app.post("/api/vendor/items/{item_id}/claim")
def claim_item(item_id: int, data: ClaimInput, request: Request):
    user = require_user(request, ("vendor",))
    now = local_now()
    with db() as con:
        shop = con.execute("SELECT 1 FROM shops WHERE id=? AND kind='grocery' AND active=1", (user["shop_id"],)).fetchone()
        if not shop:
            raise HTTPException(403, "Grocery partner required")
        try:
            con.execute("BEGIN IMMEDIATE")
            settings = settings_for(con, now.date().isoformat())
            if not (clock_time(settings["grocery_cutoff"]) <= now.time() < time(18)):
                raise HTTPException(409, f"Claim window is {settings['grocery_cutoff']}–18:00 IST")
            changed = con.execute("""UPDATE grocery_items SET claimed_shop_id=?, price_paise=?,
                      actual_grams=?, claimed_at=? WHERE id=? AND claimed_shop_id IS NULL
                      AND (preferred_shop_id IS NULL OR preferred_shop_id=?)
                      AND EXISTS (SELECT 1 FROM deliveries d WHERE d.id=grocery_items.delivery_id
                                  AND d.service_date=? AND d.state='booked')""",
                    (user["shop_id"], round(data.price_rupees * 100), data.actual_grams,
                     now.isoformat(), item_id, user["shop_id"], now.date().isoformat())).rowcount
            if changed:
                audit(con, user["id"], "grocery_claimed", f"item:{item_id}",
                      f"shop={user['shop_id']}, price_paise={round(data.price_rupees*100)}, grams={data.actual_grams}")
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
    if changed != 1:
        # A competing vendor gets no item detail, including whether it existed.
        raise HTTPException(404, "Item unavailable")
    app.state.loop.call_soon_threadsafe(lambda: asyncio.create_task(notify_vendor_change()))
    return {"ok": True, "item_id": item_id, "locked_to_shop_id": user["shop_id"]}


class ConfirmFood(BaseModel):
    actual_grams: int = Field(ge=1, le=100_000)


@app.post("/api/vendor/bills/{bill_id}/confirm")
def confirm_bill(bill_id: int, data: ConfirmFood, request: Request):
    user = require_user(request, ("vendor",))
    now = local_now()
    if now.time() >= time(19):
        raise HTTPException(409, "Food readiness must be confirmed before 7 PM IST")
    with db() as con:
        changed = con.execute("""UPDATE food_bills SET confirmed_at=?,actual_grams=? WHERE id=?
                     AND shop_id=? AND confirmed_at IS NULL
                     AND EXISTS(SELECT 1 FROM deliveries d WHERE d.id=food_bills.delivery_id
                                AND d.service_date=? AND d.state='booked')""",
                    (now.isoformat(), data.actual_grams, bill_id, user["shop_id"],
                     now.date().isoformat())).rowcount
        if changed:
            audit(con, user["id"], "food_confirmed", f"bill:{bill_id}",
                  f"shop={user['shop_id']}, grams={data.actual_grams}")
    if not changed:
        raise HTTPException(404, "Bill unavailable")
    return {"ok": True}


@app.get("/api/bills/{bill_id}/image")
def bill_image(bill_id: int, request: Request):
    user = require_user(request)
    with db() as con:
        row = con.execute("""SELECT b.image_name,b.shop_id,d.student_id FROM food_bills b
                             JOIN deliveries d ON d.id=b.delivery_id WHERE b.id=?""", (bill_id,)).fetchone()
    if not row or not (user["role"] == "operator" or
                       (user["role"] == "student" and row["student_id"] == user["id"]) or
                       (user["role"] == "vendor" and row["shop_id"] == user["shop_id"])):
        raise HTTPException(404, "Bill unavailable")
    return FileResponse(UPLOAD_DIR / row["image_name"], headers={"Cache-Control": "no-store"})


@app.get("/api/operator/manifest")
def manifest(request: Request, day: str | None = None):
    require_user(request, ("operator",))
    day = parse_day(day or local_now().date().isoformat())
    with db() as con:
        rows = con.execute("""SELECT d.*,u.name AS student_name,u.phone AS student_phone
                              FROM deliveries d JOIN users u ON u.id=d.student_id
                              WHERE d.service_date=? ORDER BY d.id""", (day,)).fetchall()
        deliveries = [delivery_view(con, r) for r in rows]
        shop_names = {x["id"]: x["name"] for x in con.execute("SELECT id,name FROM shops")}
        for d in deliveries:
            payments = con.execute("""SELECT kind,COALESCE(SUM(amount_paise),0) AS total
                FROM money_events WHERE delivery_id=? GROUP BY kind""", (d["id"],)).fetchall()
            totals = {r["kind"]: r["total"] for r in payments}
            d["shop_paid_paise"] = totals.get("shop_paid", 0)
            d["student_collected_paise"] = totals.get("student_collected", 0)
        settings = settings_for(con, day)
        unclaimed = sum(1 for d in deliveries if d["kind"] == "grocery"
                        for i in d["items"] if i["claimed_shop_id"] is None and d["state"] == "booked")
        unconfirmed = sum(1 for d in deliveries if d["kind"] == "food"
                          for b in d["bills"] if b["confirmed_at"] is None and d["state"] == "booked")
    return {"date": day, "capacity": settings["capacity"], "settings": settings,
            "deliveries": deliveries, "shops": shop_names,
            "summary": {"booked": sum(d["state"] == "booked" for d in deliveries),
                        "delivered": sum(d["state"] == "delivered" for d in deliveries),
                        "cancelled": sum(d["state"] == "cancelled" for d in deliveries),
                        "unclaimed_items": unclaimed, "unconfirmed_bills": unconfirmed,
                        "shop_paid_paise": sum(d["shop_paid_paise"] for d in deliveries),
                        "student_collected_paise": sum(d["student_collected_paise"] for d in deliveries)}}


@app.post("/api/operator/deliveries/{delivery_id}/complete")
def complete(delivery_id: int, request: Request):
    user = require_user(request, ("operator",))
    with db() as con:
        changed = con.execute("UPDATE deliveries SET state='delivered', completed_at=? WHERE id=? AND state='booked'",
                              (local_now().isoformat(), delivery_id)).rowcount
        if changed:
            audit(con, user["id"], "delivered", f"delivery:{delivery_id}", "Operator marked complete")
    if not changed:
        raise HTTPException(404, "Open delivery not found")
    return {"ok": True}


class AdminReason(BaseModel):
    reason: str = Field(min_length=5, max_length=300)


@app.post("/api/operator/deliveries/{delivery_id}/cancel")
def cancel_delivery(delivery_id: int, data: AdminReason, request: Request):
    user = require_user(request, ("operator",))
    with db() as con:
        try:
            con.execute("BEGIN IMMEDIATE")
            changed = con.execute("UPDATE deliveries SET state='cancelled' WHERE id=? AND state='booked'",
                                  (delivery_id,)).rowcount
            if changed:
                audit(con, user["id"], "cancelled", f"delivery:{delivery_id}", data.reason)
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
    if not changed:
        raise HTTPException(404, "Booked delivery not found")
    app.state.loop.call_soon_threadsafe(lambda: asyncio.create_task(notify_vendor_change()))
    return {"ok": True}


class ItemOverride(AdminReason):
    shop_id: int | None = None
    price_rupees: float | None = Field(default=None, ge=0, le=100_000)
    actual_grams: int | None = Field(default=None, ge=1, le=100_000)


@app.post("/api/operator/items/{item_id}/override")
def override_item(item_id: int, data: ItemOverride, request: Request):
    user = require_user(request, ("operator",))
    with db() as con:
        try:
            con.execute("BEGIN IMMEDIATE")
            item = con.execute("""SELECT gi.id,d.state FROM grocery_items gi
                                  JOIN deliveries d ON d.id=gi.delivery_id WHERE gi.id=?""", (item_id,)).fetchone()
            if not item or item["state"] != "booked":
                raise HTTPException(404, "Booked item not found")
            if data.shop_id is not None:
                if not con.execute("SELECT 1 FROM shops WHERE id=? AND kind='grocery' AND active=1",
                                   (data.shop_id,)).fetchone():
                    raise HTTPException(422, "Choose an active grocery shop")
                if data.price_rupees is None or data.actual_grams is None:
                    raise HTTPException(422, "Price and actual grams are required when assigning a shop")
            con.execute("""UPDATE grocery_items SET claimed_shop_id=?,price_paise=?,actual_grams=?,claimed_at=?
                           WHERE id=?""", (data.shop_id,
                    round(data.price_rupees * 100) if data.shop_id is not None else None,
                    data.actual_grams if data.shop_id is not None else None,
                    local_now().isoformat() if data.shop_id is not None else None, item_id))
            audit(con, user["id"], "claim_override", f"item:{item_id}",
                  f"shop={data.shop_id}; reason={data.reason}")
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
    app.state.loop.call_soon_threadsafe(lambda: asyncio.create_task(notify_vendor_change()))
    return {"ok": True}


class MoneyInput(BaseModel):
    kind: Literal["shop_paid", "student_collected"]
    amount_rupees: float = Field(gt=0, le=1_000_000)
    note: str = Field(min_length=3, max_length=200)


@app.post("/api/operator/deliveries/{delivery_id}/money")
def record_money(delivery_id: int, data: MoneyInput, request: Request):
    user = require_user(request, ("operator",))
    with db() as con:
        delivery = con.execute("SELECT kind FROM deliveries WHERE id=?", (delivery_id,)).fetchone()
        if not delivery:
            raise HTTPException(404, "Delivery not found")
        if data.kind == "shop_paid" and delivery["kind"] != "grocery":
            raise HTTPException(422, "Restaurant bills are paid directly by students")
        paise = round(data.amount_rupees * 100)
        if paise < 1:
            raise HTTPException(422, "Amount must be at least one paisa")
        con.execute("""INSERT INTO money_events(delivery_id,kind,amount_paise,note,actor_id,created_at)
                       VALUES(?,?,?,?,?,?)""", (delivery_id,data.kind,paise,data.note.strip(),
                           user["id"],local_now().isoformat()))
        audit(con, user["id"], "money_recorded", f"delivery:{delivery_id}",
              f"{data.kind}={paise} paise; {data.note}")
    return {"ok": True}


@app.get("/api/operator/activity")
def activity(request: Request):
    require_user(request, ("operator",))
    with db() as con:
        return [dict(r) for r in con.execute("""SELECT a.id,a.created_at,a.action,a.target,a.detail,u.name AS actor
                   FROM audit_events a JOIN users u ON u.id=a.actor_id ORDER BY a.id DESC LIMIT 100""")]


app.mount("/", StaticFiles(directory=BASE / "static", html=True), name="static")
