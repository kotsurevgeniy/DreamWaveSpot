import os
import csv
import json
import sqlite3
import datetime as dt

from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, executor, types
from aiogram.types import ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.utils.callback_data import CallbackData
import pytz

# ---------- ENV ----------
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN не задан в .env")
ADMIN_IDS = [int(x.strip()) for x in os.getenv("ADMIN_IDS","").split(",") if x.strip().isdigit()]
SPOT_NAME = os.getenv("SPOT_NAME","Dream Wave Spot")
SPOT_MAP_URL = os.getenv("SPOT_MAP_URL","https://maps.google.com/")
SPOT_PHONE = os.getenv("SPOT_PHONE","+7-900-000-00-00")
TZ = pytz.timezone(os.getenv("TIMEZONE","Europe/Moscow"))

bot = Bot(token=BOT_TOKEN, parse_mode="HTML")
dp = Dispatcher(bot)

DB = os.getenv("DB_PATH","bot.db")
CSV_PATH = os.getenv("CSV_PATH","bookings.csv")
LIST_WINDOW_DAYS = 90

RENT_PRICES = {
    "tour_single": 1000,
    "tour_tandem": 1800,
    "race_infl":  1500,
    "race_rigid": 2500
}
RIDES = {"sunrise": 3000, "sunset": 2000}
TRAINING_PRICE = 2500

BOARD_LABELS = {
    "tour_single": "Прогулочная 1-местная",
    "tour_tandem": "Прогулочная 2-местная (Тандем)",
    "race_infl": "Гоночная надувная",
    "race_rigid": "Гоночная жёсткая карбоновая",
}

# ---------- DB ----------
def db():
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    return con

def init_db():
    con = db(); cur = con.cursor()
    cur.execute("""CREATE TABLE IF NOT EXISTS users(
        id INTEGER PRIMARY KEY,
        tg_id INTEGER UNIQUE,
        name TEXT,
        phone TEXT
    )""")
    cur.execute("""CREATE TABLE IF NOT EXISTS inventory(
        code TEXT PRIMARY KEY,
        title TEXT,
        qty INTEGER
    )""")
    for code, title in BOARD_LABELS.items():
        cur.execute("INSERT OR IGNORE INTO inventory(code,title,qty) VALUES(?,?,?)", (code,title,0))
    for code, qty in {"tour_single":20,"tour_tandem":2,"race_infl":6,"race_rigid":2}.items():
        cur.execute("UPDATE inventory SET qty=? WHERE code=?", (qty, code))

    cur.execute("""CREATE TABLE IF NOT EXISTS events(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        etype TEXT,          -- 'ride' | 'training'
        title TEXT,          -- для тренировок
        subkind TEXT,        -- 'sunrise' | 'sunset' для прогулок
        dt_utc TEXT,
        capacity INTEGER,
        booked INTEGER DEFAULT 0
    )""")
    cur.execute("""CREATE TABLE IF NOT EXISTS bookings(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tg_id INTEGER,
        kind TEXT,           -- 'rent' | 'ride' | 'training'
        details TEXT,        -- JSON
        created_utc TEXT,
        status TEXT          -- 'active' | 'cancelled'
    )""")
    con.commit(); con.close()

def init_csv():
    need_header = not os.path.exists(CSV_PATH)
    with open(CSV_PATH, "a", newline="", encoding="utf-8") as f:
        w = csv.writer(f, delimiter=";")
        if need_header:
            w.writerow(["id","created_utc","tg_id","name","username","phone","kind","info","price"])

def log_csv(bid, created_iso, tg_id, kind, info, price):
    # подтянем контактные данные из БД
    con=db(); cur=con.cursor()
    cur.execute("SELECT name, username, phone FROM users WHERE tg_id=?", (tg_id,))
    row = cur.fetchone(); con.close()
    name = (row["name"] if row and row["name"] else "")
    username = (row["username"] if row and row["username"] else "")
    phone = (row["phone"] if row and row["phone"] else "")
    with open(CSV_PATH, "a", newline="", encoding="utf-8") as f:
        csv.writer(f, delimiter=";").writerow([bid, created_iso, tg_id, name, username, phone, kind, info, price])

init_db()
init_csv()

# ---------- Keyboards / CallbackData ----------
def main_kb():
    kb = ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add("Аренда досок")
    kb.add("Прогулки 🌅/🌇","Тренировки")
    kb.add("Мои брони")
    return kb

contact_btn = KeyboardButton("📞 Отправить телефон", request_contact=True)

# безопасный разделитель для callback_data
rent_cb  = CallbackData("rent",  "action", "payload", sep="|")
ride_cb  = CallbackData("ride",  "action", "id",      sep="|")
train_cb = CallbackData("train", "action", "id",      sep="|")
mys_cb   = CallbackData("mys",   "action", "id",      sep="|")

# ---------- Utils ----------
def now_utc(): return dt.datetime.utcnow().replace(tzinfo=dt.timezone.utc)
def to_local(iso):
    return dt.datetime.fromisoformat(iso.replace("Z","")).replace(tzinfo=dt.timezone.utc).astimezone(TZ)
def fmt_dt_local(iso):
    d = to_local(iso); return d.strftime("%d.%m %H:%M")

def ensure_user(message: types.Message):
    con=db(); cur=con.cursor()
    cur.execute("INSERT OR IGNORE INTO users(tg_id,name) VALUES(?,?)", (message.from_user.id, message.from_user.full_name))
    # всегда обновляем актуальные name/username
    cur.execute("UPDATE users SET name=?, username=? WHERE tg_id=?", (
        message.from_user.full_name,
        (message.from_user.username or ""),
        message.from_user.id
    ))
    con.commit(); con.close()

def set_phone(tg_id, phone):
    con=db(); cur=con.cursor()
    cur.execute("UPDATE users SET phone=? WHERE tg_id=?", (phone, tg_id))
    con.commit(); con.close()

def get_phone(tg_id):
    con=db(); cur=con.cursor()
    cur.execute("SELECT phone FROM users WHERE tg_id=?", (tg_id,))
    row=cur.fetchone(); con.close()
    return row["phone"] if row and row["phone"] else None

def quick_rent_slots(limit_count=12):
    now = dt.datetime.now(TZ)
    hours = list(range(9,19))
    slots=[]
    add_day = 0
    while len(slots) < limit_count and add_day < 14:
        day = (now + dt.timedelta(days=add_day)).date()
        for h in hours:
            t = TZ.localize(dt.datetime.combine(day, dt.time(h,0)))
            if t > now:
                slots.append(t.astimezone(dt.timezone.utc).isoformat())
                if len(slots) >= limit_count:
                    break
        add_day += 1
    return slots

def rent_available(board_code, start_iso, hours, want_qty):
    con=db(); cur=con.cursor()
    cur.execute("SELECT qty FROM inventory WHERE code=?", (board_code,))
    inv = cur.fetchone()
    total = inv["qty"] if inv else 0
    if total <= 0: return True
    start = dt.datetime.fromisoformat(start_iso.replace("Z","")).replace(tzinfo=dt.timezone.utc)
    end = start + dt.timedelta(hours=hours)
    cur.execute("""SELECT details FROM bookings WHERE kind='rent' AND status='active'""")
    used = 0
    for r in cur.fetchall():
        d = json.loads(r["details"])
        if d.get("board_type")!=board_code: continue
        s = dt.datetime.fromisoformat(d["start_iso"].replace("Z","")).replace(tzinfo=dt.timezone.utc)
        e = s + dt.timedelta(hours=int(d["hours"]))
        if s < end and start < e:
            used += int(d["qty"])
    con.close()
    return (used + want_qty) <= total

def is_admin(uid:int)->bool:
    return uid in ADMIN_IDS

USER_STATE = {}
def reset_state(tg_id): USER_STATE[tg_id]={}

# ---------- /start ----------
@dp.message_handler(commands=["start"])
async def start(message: types.Message):
    ensure_user(message)
    await message.answer(
        f"Привет! Я бот {SPOT_NAME} 🏄‍♂️\n"
        "• Аренда досок\n"
        "• Прогулки 🌅/🌇\n"
        "• Тренировки\n\n"
        "Выбирай ниже 👇",
        reply_markup=main_kb()
    )

# ---------- CONTACT ----------
@dp.message_handler(content_types=types.ContentType.CONTACT)
async def on_contact(message: types.Message):
    if message.contact and message.contact.phone_number:
        set_phone(message.from_user.id, message.contact.phone_number)
        await message.answer("Телефон сохранён ✅", reply_markup=main_kb())

# ---------- RENT FLOW ----------
@dp.message_handler(lambda m: m.text=="Аренда досок")
async def rent_menu(message: types.Message):
    reset_state(message.from_user.id)
    kb = InlineKeyboardMarkup(row_width=1)
    for code,label in BOARD_LABELS.items():
        price = RENT_PRICES[code]
        kb.add(InlineKeyboardButton(f"{label} — {price} ₽/час", callback_data=rent_cb.new(action="board", payload=code)))
    kb.add(InlineKeyboardButton("⬅️ Назад", callback_data=rent_cb.new(action="back", payload="0")))
    await message.answer("Выбери тип доски:", reply_markup=kb)

@dp.callback_query_handler(rent_cb.filter(action="back"))
async def rent_back(call: types.CallbackQuery):
    await call.message.edit_text("Главное меню", reply_markup=None)
    await call.message.answer("Выбирай действие:", reply_markup=main_kb())

@dp.callback_query_handler(rent_cb.filter(action="board"))
async def rent_choose_hours(call: types.CallbackQuery, callback_data: dict):
    code = callback_data["payload"]
    USER_STATE[call.from_user.id]={"rent":{"board_type":code}}
    kb = InlineKeyboardMarkup()
    for h in [1,2,3]:
        kb.add(InlineKeyboardButton(f"{h} ч", callback_data=rent_cb.new(action="hours", payload=str(h))))
    await call.message.edit_text(f"Сколько часов аренды для «{BOARD_LABELS[code]}»?", reply_markup=kb)

@dp.callback_query_handler(rent_cb.filter(action="hours"))
async def rent_choose_time(call: types.CallbackQuery, callback_data: dict):
    hours = int(callback_data["payload"])
    USER_STATE[call.from_user.id]["rent"]["hours"]=hours
    kb = InlineKeyboardMarkup(row_width=2)
    for iso in quick_rent_slots():
        kb.add(InlineKeyboardButton(fmt_dt_local(iso), callback_data=rent_cb.new(action="start", payload=iso)))
    kb.add(InlineKeyboardButton("📅 Другая дата/время", callback_data=rent_cb.new(action="other", payload="0")))
    await call.message.edit_text("Выбери дату и время начала:", reply_markup=kb)

@dp.callback_query_handler(rent_cb.filter(action="other"))
async def rent_other_time(call: types.CallbackQuery):
    USER_STATE[call.from_user.id]["rent"]["ask_other"]=True
    await call.message.answer("Введи дату и время в формате <b>ДД.ММ ГГГГ ЧЧ:ММ</b> (локальное время). Пример: 17.08 2025 09:00")
    await call.answer()

@dp.message_handler(lambda m: USER_STATE.get(m.from_user.id,{}).get("rent",{}).get("ask_other"))
async def rent_parse_other(message: types.Message):
    txt = message.text.strip()
    for fmt in ("%d.%m %Y %H:%M", "%d.%m %H:%M"):
        try:
            local_dt = dt.datetime.strptime(txt, fmt)
            if fmt == "%d.%m %H:%M":
                local_dt = local_dt.replace(year=dt.datetime.now(TZ).year)
            local_dt = TZ.localize(local_dt)
            break
        except Exception:
            local_dt = None
    if not local_dt:
        await message.answer("Не понял дату/время. Пример: 17.08 2025 09:00")
        return
    now_local = dt.datetime.now(TZ) + dt.timedelta(minutes=5)
    if local_dt < now_local:
        await message.answer("Дата/время уже прошло. Укажи будущее время.")
        return
    iso = local_dt.astimezone(dt.timezone.utc).isoformat()
    USER_STATE[message.from_user.id]["rent"]["start_iso"]=iso
    USER_STATE[message.from_user.id]["rent"]["ask_other"]=False
    await ask_rent_qty(message)

@dp.callback_query_handler(rent_cb.filter(action="start"))
async def rent_choose_qty(call: types.CallbackQuery, callback_data: dict):
    iso = callback_data["payload"]
    USER_STATE[call.from_user.id]["rent"]["start_iso"]=iso
    await ask_rent_qty(call.message)
    await call.answer()

async def ask_rent_qty(msg: types.Message):
    kb = InlineKeyboardMarkup()
    for n in [1,2,3,4]:
        kb.add(InlineKeyboardButton(str(n), callback_data=rent_cb.new(action="qty", payload=str(n))))
    await msg.answer("Сколько досок бронируем?", reply_markup=kb)

@dp.callback_query_handler(rent_cb.filter(action="qty"))
async def rent_finish(call: types.CallbackQuery, callback_data: dict):
    qty = int(callback_data["payload"])
    st = USER_STATE.get(call.from_user.id,{}).get("rent",{})
    board = st["board_type"]; hours = st["hours"]; start_iso = st["start_iso"]
    if not rent_available(board, start_iso, hours, qty):
        await call.answer("Недостаточно досок на это время", show_alert=True)
        return
    price = RENT_PRICES[board]*hours*qty
    phone = get_phone(call.from_user.id)
    if not phone:
        kb = ReplyKeyboardMarkup(resize_keyboard=True).add(contact_btn)
        await call.message.answer("Оставь контакт для подтверждения (необязательно):", reply_markup=kb)
    await create_rent_booking(call.message, call.from_user.id, board, hours, start_iso, qty, price)
    await call.answer()

async def create_rent_booking(msg, tg_id, board, hours, start_iso, qty, price):
    con=db(); cur=con.cursor()
    details = {
        "board_type": board, "board_label": BOARD_LABELS[board],
        "hours": hours, "start_iso": start_iso, "qty": qty,
        "price_total": price
    }
    cur.execute("INSERT INTO bookings(tg_id,kind,details,created_utc,status) VALUES(?,?,?,?,?)",
                (tg_id,"rent",json.dumps(details), now_utc().isoformat(),"active"))
    bid = cur.lastrowid; con.commit(); con.close()

    await send_success_packlist(tg_id,
        title=f"Бронь №{bid} — {BOARD_LABELS[board]}",
        when=fmt_dt_local(start_iso),
        subline=f"{hours} ч, {qty} шт.",
        price=price
    )
    notify_admins(f"🆕 Аренда #{bid}: {BOARD_LABELS[board]}, {fmt_dt_local(start_iso)}, {hours}ч ×{qty}, {price}₽")
    log_csv(bid, now_utc().isoformat(), tg_id, "rent",
            f"{BOARD_LABELS[board]} {fmt_dt_local(start_iso)} {hours}ч x{qty}", price)

# ---------- RIDES ----------
@dp.message_handler(lambda m: m.text=="Прогулки 🌅/🌇")
async def rides_menu(message: types.Message):
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("🌅 Рассвет (3000 ₽/чел)", callback_data=ride_cb.new(action="list", id="sunrise")))
    kb.add(InlineKeyboardButton("🌇 Закат (2000 ₽/чел)", callback_data=ride_cb.new(action="list", id="sunset")))
    await message.answer("Выбери формат прогулки:", reply_markup=kb)

@dp.callback_query_handler(ride_cb.filter(action="list"))
async def rides_list(call: types.CallbackQuery, callback_data: dict):
    subkind = callback_data["id"]
    con=db(); cur=con.cursor()
    now_ = now_utc()
    until = now_ + dt.timedelta(days=LIST_WINDOW_DAYS, hours=23)
    cur.execute("""SELECT * FROM events 
                   WHERE etype='ride' AND subkind=? 
                     AND dt_utc BETWEEN ? AND ? 
                   ORDER BY dt_utc LIMIT 50""",
                (subkind, now_.isoformat(), until.isoformat()))
    rows = cur.fetchall(); con.close()
    if not rows:
        await call.message.edit_text("На ближайшие даты пока нет слотов. Спросите у администратора.")
        return
    kb = InlineKeyboardMarkup(row_width=1)
    for r in rows:
        kb.add(InlineKeyboardButton(f"{fmt_dt_local(r['dt_utc'])}",
                                    callback_data=ride_cb.new(action="pick", id=str(r["id"]))))
    await call.message.edit_text("Доступные даты/время:", reply_markup=kb)

@dp.callback_query_handler(ride_cb.filter(action="pick"))
async def ride_pick(call: types.CallbackQuery, callback_data: dict):
    eid = int(callback_data["id"])
    USER_STATE[call.from_user.id]={"ride":{"eid":eid}}
    kb = InlineKeyboardMarkup()
    for n in [1,2,3,4]:
        kb.add(InlineKeyboardButton(str(n), callback_data=ride_cb.new(action="qty", id=str(n))))
    await call.message.edit_text("Сколько мест бронируем?", reply_markup=kb)

@dp.callback_query_handler(ride_cb.filter(action="qty"))
async def ride_finish(call: types.CallbackQuery, callback_data: dict):
    qty = int(callback_data["id"])
    st = USER_STATE.get(call.from_user.id,{}).get("ride",{})
    eid = st.get("eid")
    con=db(); cur=con.cursor()
    cur.execute("SELECT * FROM events WHERE id=?", (eid,))
    ev = cur.fetchone()
    if not ev:
        await call.answer("Слот не найден", show_alert=True); return
    free = ev["capacity"] - ev["booked"]
    if qty>free:
        await call.answer("Мест меньше, чем выбрано", show_alert=True); return

    phone = get_phone(call.from_user.id)
    if not phone:
        kb = ReplyKeyboardMarkup(resize_keyboard=True).add(contact_btn)
        await call.message.answer("Оставь контакт для подтверждения (необязательно):", reply_markup=kb)

    price = RIDES[ev["subkind"]]*qty
    cur.execute("UPDATE events SET booked=booked+? WHERE id=?", (qty,eid))
    details = {"event_id": eid, "subkind": ev["subkind"], "dt_utc": ev["dt_utc"], "qty": qty, "price_total": price}
    cur.execute("INSERT INTO bookings(tg_id,kind,details,created_utc,status) VALUES(?,?,?,?,?)",
                (call.from_user.id,"ride",json.dumps(details), now_utc().isoformat(),"active"))
    bid = cur.lastrowid; con.commit(); con.close()

    kind_txt = "Рассвет" if ev["subkind"]=="sunrise" else "Закат"
    await send_success_packlist(call.from_user.id,
        title=f"Бронь №{bid} — {kind_txt} прогулка",
        when=fmt_dt_local(ev['dt_utc']),
        subline=f"{qty} чел.",
        price=price
    )
    notify_admins(f"🆕 Прогулка #{bid}: {kind_txt}, {fmt_dt_local(ev['dt_utc'])}, {qty} чел, {price}₽")
    log_csv(bid, now_utc().isoformat(), call.from_user.id, "ride",
            f"{kind_txt} {fmt_dt_local(ev['dt_utc'])} x{qty}", price)
    await call.answer()

# ---------- TRAININGS ----------
@dp.message_handler(lambda m: m.text=="Тренировки")
async def trainings_menu(message: types.Message):
    con=db(); cur=con.cursor()
    now_ = now_utc()
    until = now_ + dt.timedelta(days=LIST_WINDOW_DAYS, hours=23)
    cur.execute("""SELECT * FROM events 
                   WHERE etype='training' 
                     AND dt_utc BETWEEN ? AND ? 
                   ORDER BY dt_utc LIMIT 50""",
                (now_.isoformat(), until.isoformat()))
    rows = cur.fetchall(); con.close()
    if not rows:
        await message.answer("На ближайшие даты тренировок нет — уточните у администратора.")
        return
    kb = InlineKeyboardMarkup(row_width=1)
    for r in rows:
        title = r["title"] or "Спортивная тренировка"
        kb.add(InlineKeyboardButton(f"{fmt_dt_local(r['dt_utc'])} — {title}",
                                    callback_data=train_cb.new(action="pick", id=str(r["id"]))))
    await message.answer("Выбери тренировку:", reply_markup=kb)

@dp.callback_query_handler(train_cb.filter(action="pick"))
async def train_pick(call: types.CallbackQuery, callback_data: dict):
    eid = int(callback_data["id"])
    USER_STATE[call.from_user.id]={"train":{"eid":eid}}
    kb = InlineKeyboardMarkup()
    for n in [1,2,3,4]:
        kb.add(InlineKeyboardButton(str(n), callback_data=train_cb.new(action="qty", id=str(n))))
    await call.message.edit_text("Сколько человек записать?", reply_markup=kb)

@dp.callback_query_handler(train_cb.filter(action="qty"))
async def train_finish(call: types.CallbackQuery, callback_data: dict):
    qty = int(callback_data["id"])
    st = USER_STATE.get(call.from_user.id,{}).get("train",{})
    eid = st.get("eid")
    con=db(); cur=con.cursor()
    cur.execute("SELECT * FROM events WHERE id=?", (eid,))
    ev = cur.fetchone()
    if not ev:
        await call.answer("Слот не найден", show_alert=True); return
    free = ev["capacity"] - ev["booked"]
    if qty>free:
        await call.answer("Мест меньше, чем выбрано", show_alert=True); return

    phone = get_phone(call.from_user.id)
    if not phone:
        kb = ReplyKeyboardMarkup(resize_keyboard=True).add(contact_btn)
        await call.message.answer("Оставь контакт для подтверждения (необязательно):", reply_markup=kb)

    price = TRAINING_PRICE*qty
    cur.execute("UPDATE events SET booked=booked+? WHERE id=?", (qty,eid))
    details = {"event_id": eid, "title": ev["title"] or "Спортивная тренировка", "dt_utc": ev["dt_utc"], "qty": qty, "price_total": price}
    cur.execute("INSERT INTO bookings(tg_id,kind,details,created_utc,status) VALUES(?,?,?,?,?)",
                (call.from_user.id,"training",json.dumps(details), now_utc().isoformat(),"active"))
    bid = cur.lastrowid; con.commit(); con.close()

    await send_success_packlist(call.from_user.id,
        title=f"Бронь №{bid} — {ev['title'] or 'Спортивная тренировка'}",
        when=fmt_dt_local(ev['dt_utc']),
        subline=f"{qty} чел.",
        price=price
    )
    notify_admins(f"🆕 Тренировка #{bid}: {ev['title'] or 'Тренировка'}, {fmt_dt_local(ev['dt_utc'])}, {qty} чел, {price}₽")
    log_csv(bid, now_utc().isoformat(), call.from_user.id, "training",
            f"{ev['title'] or 'Тренировка'} {fmt_dt_local(ev['dt_utc'])} x{qty}", price)
    await call.answer()

# ---------- MY BOOKINGS ----------
@dp.message_handler(lambda m: m.text=="Мои брони")
@dp.message_handler(commands=["myschedule"])
async def my_bookings(message: types.Message):
    con=db(); cur=con.cursor()
    cur.execute("SELECT * FROM bookings WHERE tg_id=? AND status='active' ORDER BY id DESC LIMIT 20", (message.from_user.id,))
    rows = cur.fetchall(); con.close()
    if not rows:
        await message.answer("Активных броней нет.")
        return
    for r in rows:
        d = json.loads(r["details"])
        if r["kind"]=="rent":
            txt = f"#{r['id']} • Аренда: {d['board_label']}, {fmt_dt_local(d['start_iso'])}, {d['hours']}ч ×{d['qty']} — {d['price_total']} ₽"
        elif r["kind"]=="ride":
            kind_txt = "Рассвет" if d["subkind"]=="sunrise" else "Закат"
            txt = f"#{r['id']} • Прогулка: {kind_txt}, {fmt_dt_local(d['dt_utc'])}, {d['qty']} чел — {d['price_total']} ₽"
        else:
            txt = f"#{r['id']} • Тренировка: {d.get('title','')}, {fmt_dt_local(d['dt_utc'])}, {d['qty']} чел — {d['price_total']} ₽"
        kb = InlineKeyboardMarkup().add(InlineKeyboardButton("Отменить", callback_data=mys_cb.new(action="cancel", id=str(r["id"]))))
        await message.answer(txt, reply_markup=kb)

@dp.callback_query_handler(mys_cb.filter(action="cancel"))
async def cancel_booking(call: types.CallbackQuery, callback_data: dict):
    bid = int(callback_data["id"])
    con=db(); cur=con.cursor()
    cur.execute("SELECT * FROM bookings WHERE id=? AND tg_id=? AND status='active'", (bid, call.from_user.id))
    r = cur.fetchone()
    if not r:
        await call.answer("Бронь не найдена", show_alert=True); return
    d = json.loads(r["details"])
    if r["kind"] in ("ride","training"):
        ev_id = d["event_id"]
        cur.execute("UPDATE events SET booked=booked-? WHERE id=?", (int(d["qty"]), ev_id))
    cur.execute("UPDATE bookings SET status='cancelled' WHERE id=?", (bid,))
    con.commit(); con.close()
    await call.message.edit_text(f"Бронь #{bid} отменена. Ждём тебя в следующий раз!")
    notify_admins(f"❌ Отмена брони #{bid}")
    await call.answer()

# ---------- Admin helpers ----------
def notify_admins(text):
    for a in ADMIN_IDS:
        try: bot.loop.create_task(bot.send_message(a, text))
        except: pass

@dp.message_handler(commands=["admin"])
async def admin_panel(message: types.Message):
    if not is_admin(message.from_user.id): return
    kb = ReplyKeyboardMarkup(resize_keyboard=True)
    kb.add("/list_rides","/list_trainings")
    kb.add("/add_ride","/add_training")
    kb.add("/del_event","/export_bookings")
    kb.add("/export_clients","/set_inventory")
    kb.add("/start")
    await message.answer("Админ-панель:", reply_markup=kb)

@dp.message_handler(commands=["set_inventory"])
async def set_inventory(message: types.Message):
    if not is_admin(message.from_user.id): return
    await message.answer(
        "Пришли остатки в формате JSON, например:\n"
        '{"tour_single":20,"tour_tandem":2,"race_infl":6,"race_rigid":2}'
    )

@dp.message_handler(lambda m: m.text.startswith("{") and is_admin(m.from_user.id))
async def set_inventory_json(message: types.Message):
    try:
        data = json.loads(message.text)
        con=db(); cur=con.cursor()
        for code, qty in data.items():
            cur.execute("UPDATE inventory SET qty=? WHERE code=?", (int(qty), code))
        con.commit(); con.close()
        await message.answer("Остатки обновлены ✅")
    except Exception as e:
        await message.answer(f"Не понял JSON: {e}")

@dp.message_handler(commands=["list_rides"])
async def list_rides(message: types.Message):
    if not is_admin(message.from_user.id): return
    con=db(); cur=con.cursor()
    now_ = now_utc().isoformat()
    cur.execute("""SELECT id, subkind, dt_utc, capacity, booked
                   FROM events
                   WHERE etype='ride' AND dt_utc >= ?
                   ORDER BY dt_utc
                   LIMIT 200""", (now_,))
    rows = cur.fetchall(); con.close()
    if not rows:
        await message.answer("Ближайших прогулок нет.")
        return
    txt = "🌅/🌇 Ближайшие прогулки:\n"
    for r in rows:
        kind = "Рассвет" if r["subkind"]=="sunrise" else "Закат"
        txt += f"ID {r['id']}: {kind} — {fmt_dt_local(r['dt_utc'])} (мест {r['booked']}/{r['capacity']})\n"
    await message.answer(txt)

@dp.message_handler(commands=["list_trainings"])
async def list_trainings(message: types.Message):
    if not is_admin(message.from_user.id): return
    con=db(); cur=con.cursor()
    now_ = now_utc().isoformat()
    cur.execute("""SELECT id, title, dt_utc, capacity, booked
                   FROM events
                   WHERE etype='training' AND dt_utc >= ?
                   ORDER BY dt_utc
                   LIMIT 200""", (now_,))
    rows = cur.fetchall(); con.close()
    if not rows:
        await message.answer("Ближайших тренировок нет.")
        return
    txt = "🏋️ Ближайшие тренировки:\n"
    for r in rows:
        title = r["title"] or "Спортивная тренировка"
        txt += f"ID {r['id']}: {title} — {fmt_dt_local(r['dt_utc'])} (мест {r['booked']}/{r['capacity']})\n"
    await message.answer(txt)

@dp.message_handler(commands=["del_event"])
async def del_event(message: types.Message):
    if not is_admin(message.from_user.id): return
    args = message.get_args().strip()
    if not args or not args.isdigit():
        await message.answer("Формат: /del_event ID\nID смотри в /list_rides или /list_trainings")
        return
    eid = int(args)
    con=db(); cur=con.cursor()
    cur.execute("""SELECT COUNT(1) c
                   FROM bookings
                   WHERE kind IN ('ride','training')
                     AND status='active'
                     AND json_extract(details,'$.event_id')=?""", (eid,))
    has_active = cur.fetchone()[0] > 0
    if has_active:
        con.close()
        await message.answer("Нельзя удалить: на этот слот есть активные брони. Сначала отмените их.")
        return
    cur.execute("DELETE FROM events WHERE id=?", (eid,))
    con.commit(); con.close()
    await message.answer(f"✅ Слот ID {eid} удалён.")

@dp.message_handler(commands=["add_ride"])
async def add_ride_inline(message: types.Message):
    if not is_admin(message.from_user.id): return
    args = message.get_args()
    if not args:
        await message.answer("Формат: /add_ride sunrise 20.09 07:00 12")
        return
    try:
        parts = args.split()
        if len(parts) < 4:
            raise ValueError("мало параметров")
        subkind, date_s, time_s, cap_s = parts[0], parts[1], parts[2], parts[3]
        if subkind not in ("sunrise","sunset"):
            raise ValueError("первый параметр должен быть sunrise или sunset")
        local_dt = TZ.localize(dt.datetime.strptime(f"{date_s} {time_s}", "%d.%m %H:%M"))
        iso = local_dt.astimezone(dt.timezone.utc).isoformat()
        cap = int(cap_s)
        con=db(); cur=con.cursor()
        cur.execute("INSERT INTO events(etype,title,subkind,dt_utc,capacity,booked) VALUES(?,?,?,?,?,0)",
                    ("ride", None, subkind, iso, cap))
        con.commit(); con.close()
        nice = "Рассвет" if subkind=="sunrise" else "Закат"
        await message.answer(f"✅ {nice} добавлен на {fmt_dt_local(iso)} (лимит {cap})")
    except Exception as e:
        await message.answer(f"❌ Ошибка: {e}\nПример: /add_ride sunrise 20.09 07:00 12")

@dp.message_handler(commands=["add_training"])
async def add_training_inline(message: types.Message):
    if not is_admin(message.from_user.id): return
    args = message.get_args()
    if not args:
        await message.answer("Формат: /add_training Название; ДД.ММ ЧЧ:ММ; лимит")
        return
    try:
        title, datepart, cap_s = [x.strip() for x in args.split(";")]
        local_dt = TZ.localize(dt.datetime.strptime(datepart, "%d.%m %H:%M"))
        iso = local_dt.astimezone(dt.timezone.utc).isoformat()
        cap = int(cap_s)
        con=db(); cur=con.cursor()
        cur.execute("INSERT INTO events(etype,title,subkind,dt_utc,capacity,booked) VALUES(?,?,?,?,?,0)",
                    ("training", title, None, iso, cap))
        con.commit(); con.close()
        await message.answer(f"✅ Тренировка добавлена на {fmt_dt_local(iso)} (лимит {cap})")
    except Exception as e:
        await message.answer(f"❌ Ошибка: {e}\nПример: /add_training Спортивная тренировка; 22.09 09:30; 12")

@dp.message_handler(commands=["export_bookings"])
async def export_bookings(message: types.Message):
    if not is_admin(message.from_user.id): return
    out = "bookings_export.csv"
    con=db(); cur=con.cursor()
    cur.execute("""SELECT b.id, b.kind, b.created_utc, b.details, u.tg_id, u.name, u.phone
                   FROM bookings b
                   LEFT JOIN users u ON u.tg_id=b.tg_id
                   ORDER BY b.id DESC
                   LIMIT 2000""")
    rows = cur.fetchall(); con.close()
    with open(out, "w", newline="", encoding="utf-8") as f:
        w=csv.writer(f, delimiter=";")
        w.writerow(["booking_id","created_utc","kind","date_time_local","title","qty","price","client_name","tg_id","phone"])
        for r in rows:
            d = json.loads(r["details"])
            if r["kind"]=="rent":
                when = fmt_dt_local(d["start_iso"])
                title = f"АРЕНДА: {d.get('board_label','')}"
                qty = d.get("qty",1)
                price = d.get("price_total",0)
            else:
                when = fmt_dt_local(d.get("dt_utc") or d.get("start_iso"))
                if r["kind"]=="ride":
                    title = "Прогулка: " + ("Рассвет" if d.get("subkind")=="sunrise" else "Закат")
                else:
                    title = d.get("title","Тренировка")
                qty = d.get("qty",1)
                price = d.get("price_total",0)
            w.writerow([r["id"], r["created_utc"], r["kind"], when, title, qty, price, r["name"] or "", r["tg_id"] or "", r["phone"] or ""])
    await message.answer("✅ Экспорт готов: bookings_export.csv (в папке бота).")

@dp.message_handler(commands=["export_clients"])
async def export_clients(message: types.Message):
    if not is_admin(message.from_user.id): return
    out = "clients_export.csv"
    con=db(); cur=con.cursor()
    cur.execute("""SELECT u.tg_id, u.name, u.phone, COUNT(b.id) as cnt
                   FROM users u
                   LEFT JOIN bookings b ON b.tg_id=u.tg_id AND b.status='active'
                   GROUP BY u.tg_id, u.name, u.phone
                   ORDER BY cnt DESC""")
    rows = cur.fetchall(); con.close()
    with open(out, "w", newline="", encoding="utf-8") as f:
        w=csv.writer(f, delimiter=";")
        w.writerow(["tg_id","name","phone","active_bookings_count"])
        for r in rows:
            w.writerow([r["tg_id"] or "", r["name"] or "", r["phone"] or "", r["cnt"] or 0])
    await message.answer("✅ Экспорт готов: clients_export.csv (в папке бота).")

# ---------- Красивое подтверждение + чек-лист ----------
async def send_success_packlist(tg_id, title, when, subline, price):
    text = (
        f"✅ <b>{title}</b>\n"
        f"🕒 Когда: <b>{when}</b>\n"
        f"👥 {subline}\n"
        f"💳 К оплате: <b>{price} ₽</b> (на месте)\n\n"
        f"📍 <a href='{SPOT_MAP_URL}'>{SPOT_NAME}</a>\n\n"
        "🎒 <b>Что взять с собой:</b>\n"
        "• вода/термос\n"
        "• солнцезащитный крем\n"
        "• лёгкая сменная одежда\n"
        "• полотенце\n"
        "• головной убор\n"
        "• очки с креплением (по желанию)\n"
    )
    await bot.send_message(tg_id, text, disable_web_page_preview=False, reply_markup=main_kb())

if __name__ == "__main__":
    executor.start_polling(dp, skip_updates=True)
