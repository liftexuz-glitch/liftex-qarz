import asyncio
import html
import io
import json
import logging
import os
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import asyncpg
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from aiohttp import web

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("liftex-qarz")

BOT_TOKEN = os.environ["BOT_TOKEN"]
DATABASE_URL = os.environ["DATABASE_URL"]
ALLOWED_IDS = {int(x) for x in os.environ["ALLOWED_IDS"].replace(" ", "").split(",") if x}
PORT = int(os.environ.get("PORT", "10000"))
TZ = ZoneInfo("Asia/Tashkent")
PAGE_SIZE = 8

pool: asyncpg.Pool = None  # type: ignore

BTN_NEW = "➕ Yangi qarz"
BTN_DEBT = "📝 Qarz yozish"
BTN_PAY = "✅ Qarz so'ndirish"
BTN_LIST = "👥 Mijozlar"
MENU_TEXTS = {BTN_NEW, BTN_DEBT, BTN_PAY, BTN_LIST}

main_kb = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text=BTN_NEW), KeyboardButton(text=BTN_DEBT)],
        [KeyboardButton(text=BTN_PAY), KeyboardButton(text=BTN_LIST)],
    ],
    resize_keyboard=True,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    phone TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS transactions (
    id BIGSERIAL PRIMARY KEY,
    customer_id BIGINT NOT NULL REFERENCES customers(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('debt', 'payment')),
    amount NUMERIC(14,2) NOT NULL CHECK (amount > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_tx_customer ON transactions(customer_id);
"""


# ---------- helpers ----------
def esc(s) -> str:
    return html.escape(str(s))


def money(d) -> str:
    d = Decimal(d)
    s = f"{int(d):,}" if d == d.to_integral_value() else f"{d:,.2f}"
    return s.replace(",", " ") + " $"


def parse_amount(text: str):
    t = text.lower().replace("$", "").replace(" ", "").replace(",", ".")
    try:
        d = Decimal(t)
    except InvalidOperation:
        return None
    if not d.is_finite() or d <= 0 or d > Decimal("1000000000"):
        return None
    return d.quantize(Decimal("0.01"))


def btn(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


cancel_kb = InlineKeyboardMarkup(inline_keyboard=[[btn("❌ Bekor qilish", "cancel")]])


async def safe_edit(msg: Message, text: str, kb=None):
    try:
        await msg.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        pass


async def get_customer(cid: int):
    return await pool.fetchrow(
        """SELECT c.id, c.name, c.phone,
                  COALESCE(SUM(CASE WHEN t.kind='debt' THEN t.amount ELSE -t.amount END), 0) AS bal
           FROM customers c LEFT JOIN transactions t ON t.customer_id = c.id
           WHERE c.id = $1 GROUP BY c.id""",
        cid,
    )


async def card(cid: int):
    c = await get_customer(cid)
    if not c:
        return None, None
    hist = await pool.fetch(
        "SELECT kind, amount, created_at FROM transactions WHERE customer_id=$1 ORDER BY id DESC LIMIT 10",
        cid,
    )
    lines = [
        f"👤 <b>{esc(c['name'])}</b>",
        f"📞 {esc(c['phone'] or '—')}",
        f"💰 Jami qarz: <b>{money(c['bal'])}</b>",
    ]
    if hist:
        lines.append("\n<b>Oxirgi amallar:</b>")
        for h in hist:
            when = h["created_at"].astimezone(TZ).strftime("%d.%m.%Y %H:%M")
            sign = "➕ Qarz" if h["kind"] == "debt" else "✅ To'lov"
            lines.append(f"{when} — {sign} {money(h['amount'])}")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [btn("📝 Qarz yozish", f"c:d:{cid}"), btn("✅ So'ndirish", f"c:p:{cid}")],
            [btn("↩️ Oxirgi amalni bekor qilish", f"u:{cid}")],
            [btn("⬅️ Mijozlar", "pg:v:0")],
        ]
    )
    return "\n".join(lines), kb


async def show_list(target: Message, mode: str, page: int, edit: bool = False):
    rows = await pool.fetch(
        """SELECT c.id, c.name,
                  COALESCE(SUM(CASE WHEN t.kind='debt' THEN t.amount ELSE -t.amount END), 0) AS bal
           FROM customers c LEFT JOIN transactions t ON t.customer_id = c.id
           GROUP BY c.id ORDER BY lower(c.name)"""
    )
    if not rows:
        text = "Hozircha mijozlar yo'q. «➕ Yangi qarz» orqali qo'shing."
        if edit:
            await safe_edit(target, text)
        else:
            await target.answer(text)
        return
    pages = (len(rows) - 1) // PAGE_SIZE + 1
    page = max(0, min(page, pages - 1))
    chunk = rows[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
    titles = {
        "d": "📝 Qaysi mijozga qarz yozasiz?",
        "p": "✅ Qaysi mijoz qarzini so'ndirasiz?",
        "v": "👥 Mijozlar",
    }
    total = sum((r["bal"] for r in rows), Decimal(0))
    text = f"{titles[mode]}\n💰 Umumiy qarz: <b>{money(total)}</b>  ({len(rows)} ta mijoz)"
    kb = [[btn(f"{r['name']} — {money(r['bal'])}", f"c:{mode}:{r['id']}")] for r in chunk]
    nav = []
    if page > 0:
        nav.append(btn("⬅️", f"pg:{mode}:{page - 1}"))
    if pages > 1:
        nav.append(btn(f"{page + 1}/{pages}", "noop"))
    if page < pages - 1:
        nav.append(btn("➡️", f"pg:{mode}:{page + 1}"))
    if nav:
        kb.append(nav)
    markup = InlineKeyboardMarkup(inline_keyboard=kb)
    if edit:
        await safe_edit(target, text, markup)
    else:
        await target.answer(text, reply_markup=markup)


# ---------- backup / restore ----------
async def build_backup() -> bytes:
    async with pool.acquire() as con:
        cs = await con.fetch("SELECT id, name, phone, created_at FROM customers ORDER BY id")
        ts = await con.fetch(
            "SELECT id, customer_id, kind, amount, created_at FROM transactions ORDER BY id"
        )
    data = {
        "version": 1,
        "created_at": datetime.now(TZ).isoformat(),
        "customers": [
            {"id": c["id"], "name": c["name"], "phone": c["phone"], "created_at": c["created_at"].isoformat()}
            for c in cs
        ],
        "transactions": [
            {
                "id": t["id"],
                "customer_id": t["customer_id"],
                "kind": t["kind"],
                "amount": str(t["amount"]),
                "created_at": t["created_at"].isoformat(),
            }
            for t in ts
        ],
    }
    return json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8")


async def send_backup(bot: Bot, caption_prefix: str = "🗄 Backup"):
    raw = await build_backup()
    stamp = datetime.now(TZ).strftime("%Y-%m-%d_%H-%M")
    for uid in ALLOWED_IDS:
        try:
            await bot.send_document(
                uid,
                BufferedInputFile(raw, filename=f"liftex-qarz-backup_{stamp}.json"),
                caption=f"{caption_prefix} — {datetime.now(TZ).strftime('%d.%m.%Y %H:%M')}",
            )
        except Exception:
            log.exception("Backup yuborilmadi: %s", uid)


async def backup_loop(bot: Bot):
    while True:
        now = datetime.now(TZ)
        nxt = now.replace(hour=23, minute=0, second=0, microsecond=0)
        if nxt <= now:
            nxt += timedelta(days=1)
        await asyncio.sleep((nxt - now).total_seconds())
        try:
            await send_backup(bot, "🗄 Kunlik backup")
        except Exception:
            log.exception("Kunlik backup xatosi")
        await asyncio.sleep(60)


async def restore_from_json(raw: bytes):
    data = json.loads(raw.decode("utf-8"))
    cs = [
        (int(c["id"]), str(c["name"]), str(c.get("phone", "")), datetime.fromisoformat(c["created_at"]))
        for c in data["customers"]
    ]
    ts = [
        (
            int(t["id"]),
            int(t["customer_id"]),
            t["kind"],
            Decimal(str(t["amount"])),
            datetime.fromisoformat(t["created_at"]),
        )
        for t in data["transactions"]
    ]
    async with pool.acquire() as con:
        async with con.transaction():
            await con.execute("TRUNCATE transactions, customers RESTART IDENTITY")
            await con.executemany(
                "INSERT INTO customers(id, name, phone, created_at) VALUES($1,$2,$3,$4)", cs
            )
            await con.executemany(
                "INSERT INTO transactions(id, customer_id, kind, amount, created_at) VALUES($1,$2,$3,$4,$5)",
                ts,
            )
            for tbl in ("customers", "transactions"):
                await con.execute(
                    f"SELECT setval(pg_get_serial_sequence('{tbl}','id'), "
                    f"COALESCE((SELECT MAX(id) FROM {tbl}), 0) + 1, false)"
                )
    return len(cs), len(ts)


# ---------- access control ----------
class AllowOnly(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user is None or user.id not in ALLOWED_IDS:
            log.warning("Ruxsatsiz urinish: %s", getattr(user, "id", None))
            return None
        return await handler(event, data)


# ---------- FSM ----------
class NewCust(StatesGroup):
    name = State()
    phone = State()
    amount = State()


class AddDebt(StatesGroup):
    amount = State()


class AddPay(StatesGroup):
    amount = State()


class Restore(StatesGroup):
    file = State()


router = Router()


@router.message(CommandStart())
async def cmd_start(m: Message, state: FSMContext):
    await state.clear()
    await m.answer("👋 <b>LIFTEX Qarz daftari</b>\nKerakli bo'limni tanlang:", reply_markup=main_kb)


@router.message(Command("backup"))
async def cmd_backup(m: Message):
    await send_backup(m.bot, "🗄 Qo'lda backup")


@router.message(Command("restore"))
async def cmd_restore(m: Message, state: FSMContext):
    await state.set_state(Restore.file)
    await m.answer(
        "♻️ Backup <b>.json</b> faylini yuboring.\n"
        "⚠️ Hozirgi barcha ma'lumotlar o'chib, fayldagilar tiklanadi "
        "(avval hozirgi holatning backup'i ham yuboriladi).",
        reply_markup=cancel_kb,
    )


@router.message(Restore.file, F.document)
async def do_restore(m: Message, state: FSMContext):
    buf = io.BytesIO()
    await m.bot.download(m.document, destination=buf)
    try:
        json.loads(buf.getvalue().decode("utf-8"))
    except Exception:
        await m.answer("❗ Bu to'g'ri JSON fayl emas. Qayta yuboring yoki bekor qiling.")
        return
    await send_backup(m.bot, "🛟 Tiklashdan oldingi holat")
    try:
        nc, nt = await restore_from_json(buf.getvalue())
    except Exception as e:
        log.exception("Restore xatosi")
        await m.answer(f"❌ Tiklashda xato: {esc(e)}\nMa'lumotlar o'zgarmadi.", reply_markup=main_kb)
        await state.clear()
        return
    await state.clear()
    await m.answer(f"✅ Tiklandi: {nc} ta mijoz, {nt} ta amal.", reply_markup=main_kb)


# ---- menu buttons (always reset state) ----
@router.message(F.text == BTN_NEW)
async def m_new(m: Message, state: FSMContext):
    await state.set_state(NewCust.name)
    await m.answer("👤 Yangi mijoz ismini kiriting:", reply_markup=cancel_kb)


@router.message(F.text == BTN_DEBT)
async def m_debt(m: Message, state: FSMContext):
    await state.clear()
    await show_list(m, "d", 0)


@router.message(F.text == BTN_PAY)
async def m_pay(m: Message, state: FSMContext):
    await state.clear()
    await show_list(m, "p", 0)


@router.message(F.text == BTN_LIST)
async def m_list(m: Message, state: FSMContext):
    await state.clear()
    await show_list(m, "v", 0)


# ---- new customer flow ----
@router.message(NewCust.name, F.text)
async def nc_name(m: Message, state: FSMContext):
    name = m.text.strip()
    if not name or len(name) > 100:
        await m.answer("❗ Ism noto'g'ri. Qayta kiriting:")
        return
    await state.update_data(name=name)
    await state.set_state(NewCust.phone)
    await m.answer("📞 Telefon raqamini kiriting:", reply_markup=cancel_kb)


@router.message(NewCust.phone, F.text)
async def nc_phone(m: Message, state: FSMContext):
    phone = m.text.strip()
    if not phone or len(phone) > 30:
        await m.answer("❗ Telefon noto'g'ri. Qayta kiriting:")
        return
    await state.update_data(phone=phone)
    await state.set_state(NewCust.amount)
    await m.answer("💵 Necha pul qarz? (masalan: 40)\nQarzsiz qo'shish uchun <b>0</b> yozing.", reply_markup=cancel_kb)


@router.message(NewCust.amount, F.text)
async def nc_amount(m: Message, state: FSMContext):
    txt = m.text.strip()
    amt = None
    if txt not in ("0", "-"):
        amt = parse_amount(txt)
        if amt is None:
            await m.answer("❗ Summani raqam bilan yozing, masalan: 40 (yoki 0)")
            return
    d = await state.get_data()
    async with pool.acquire() as con:
        async with con.transaction():
            cid = await con.fetchval(
                "INSERT INTO customers(name, phone) VALUES($1,$2) RETURNING id", d["name"], d["phone"]
            )
            if amt:
                await con.execute(
                    "INSERT INTO transactions(customer_id, kind, amount) VALUES($1,'debt',$2)", cid, amt
                )
    await state.clear()
    c = await get_customer(cid)
    await m.answer(
        f"✅ Saqlandi\n👤 <b>{esc(c['name'])}</b>\n📞 {esc(c['phone'])}\n💰 Jami qarz: <b>{money(c['bal'])}</b>",
        reply_markup=main_kb,
    )


# ---- debt / payment amount ----
@router.message(AddDebt.amount, F.text)
async def s_debt(m: Message, state: FSMContext):
    amt = parse_amount(m.text)
    if amt is None:
        await m.answer("❗ Summani raqam bilan yozing, masalan: 40")
        return
    cid = (await state.get_data())["cid"]
    if not await get_customer(cid):
        await state.clear()
        await m.answer("Mijoz topilmadi.", reply_markup=main_kb)
        return
    await pool.execute("INSERT INTO transactions(customer_id, kind, amount) VALUES($1,'debt',$2)", cid, amt)
    await state.clear()
    c = await get_customer(cid)
    await m.answer(
        f"✅ Qarz yozildi: <b>+{money(amt)}</b>\n👤 {esc(c['name'])}\n💰 Jami qarz: <b>{money(c['bal'])}</b>",
        reply_markup=main_kb,
    )


@router.message(AddPay.amount, F.text)
async def s_pay(m: Message, state: FSMContext):
    amt = parse_amount(m.text)
    if amt is None:
        await m.answer("❗ Summani raqam bilan yozing, masalan: 40")
        return
    cid = (await state.get_data())["cid"]
    c = await get_customer(cid)
    if not c:
        await state.clear()
        await m.answer("Mijoz topilmadi.", reply_markup=main_kb)
        return
    if amt > c["bal"]:
        await m.answer(f"❗ Summa jami qarzdan ({money(c['bal'])}) ko'p bo'lishi mumkin emas. Qayta kiriting:")
        return
    await pool.execute("INSERT INTO transactions(customer_id, kind, amount) VALUES($1,'payment',$2)", cid, amt)
    await state.clear()
    c = await get_customer(cid)
    await m.answer(
        f"✅ Qarz so'ndirildi: <b>−{money(amt)}</b>\n👤 {esc(c['name'])}\n💰 Qolgan qarz: <b>{money(c['bal'])}</b>",
        reply_markup=main_kb,
    )


# ---------- callbacks ----------
@router.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery):
    await cb.answer()


@router.callback_query(F.data == "cancel")
async def cb_cancel(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await safe_edit(cb.message, "Bekor qilindi.")
    await cb.answer()


@router.callback_query(F.data.startswith("pg:"))
async def cb_page(cb: CallbackQuery):
    _, mode, page = cb.data.split(":")
    await show_list(cb.message, mode, int(page), edit=True)
    await cb.answer()


@router.callback_query(F.data.startswith("c:"))
async def cb_customer(cb: CallbackQuery, state: FSMContext):
    _, mode, cid = cb.data.split(":")
    cid = int(cid)
    c = await get_customer(cid)
    if not c:
        await cb.answer("Mijoz topilmadi", show_alert=True)
        return
    if mode == "v":
        await state.clear()
        text, kb = await card(cid)
        await safe_edit(cb.message, text, kb)
    else:
        await state.set_state(AddDebt.amount if mode == "d" else AddPay.amount)
        await state.update_data(cid=cid)
        q = "Necha pul qarz berdingiz?" if mode == "d" else "Necha pul to'ladi?"
        await cb.message.answer(
            f"👤 <b>{esc(c['name'])}</b>\n💰 Jami qarz: <b>{money(c['bal'])}</b>\n\n{q} (masalan: 40)",
            reply_markup=cancel_kb,
        )
    await cb.answer()


@router.callback_query(F.data.startswith("u:"))
async def cb_undo(cb: CallbackQuery):
    cid = int(cb.data.split(":")[1])
    last = await pool.fetchrow(
        "SELECT kind, amount, created_at FROM transactions WHERE customer_id=$1 ORDER BY id DESC LIMIT 1", cid
    )
    if not last:
        await cb.answer("Amallar yo'q", show_alert=True)
        return
    when = last["created_at"].astimezone(TZ).strftime("%d.%m.%Y %H:%M")
    sign = "Qarz" if last["kind"] == "debt" else "To'lov"
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[btn("🗑 Ha, o'chirish", f"uy:{cid}"), btn("Yo'q", f"c:v:{cid}")]]
    )
    await safe_edit(
        cb.message, f"Oxirgi amal o'chirilsinmi?\n{when} — {sign} {money(last['amount'])}", kb
    )
    await cb.answer()


@router.callback_query(F.data.startswith("uy:"))
async def cb_undo_yes(cb: CallbackQuery):
    cid = int(cb.data.split(":")[1])
    await pool.execute(
        "DELETE FROM transactions WHERE id = (SELECT MAX(id) FROM transactions WHERE customer_id=$1)", cid
    )
    text, kb = await card(cid)
    await safe_edit(cb.message, text, kb)
    await cb.answer("O'chirildi")


# ---------- health server ----------
async def health(_request):
    try:
        async with pool.acquire() as con:
            await con.fetchval("SELECT 1")
        return web.Response(text="ok")
    except Exception:
        log.exception("health: db xato")
        return web.Response(status=500, text="db error")


async def start_web():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()


# ---------- main ----------
async def main():
    global pool
    pool = await asyncpg.create_pool(
        DATABASE_URL, ssl="require", statement_cache_size=0, min_size=1, max_size=5
    )
    async with pool.acquire() as con:
        await con.execute(SCHEMA)

    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.message.outer_middleware(AllowOnly())
    dp.callback_query.outer_middleware(AllowOnly())
    dp.include_router(router)

    await start_web()
    asyncio.create_task(backup_loop(bot))
    await bot.delete_webhook(drop_pending_updates=False)
    log.info("Bot ishga tushdi")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
