import asyncio
import logging
import os
import json
import sqlite3
import re
import uuid
from datetime import datetime, timedelta, timezone

from aiogram import Bot, Dispatcher, F
from aiogram.enums import ParseMode
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("anime-bot")

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

DB_PATH = os.getenv("DB_PATH", "anime_world.db").strip() or "anime_world.db"
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN Render Environment Variables bo'limida kiritilishi kerak.")

# SQLite asosidagi kichik document-store: loyiha funksiyalarini saqlab qoladi.
def _enc(value):
    if isinstance(value, datetime): return {"__datetime__": value.isoformat()}
    if isinstance(value, dict): return {k: _enc(v) for k, v in value.items()}
    if isinstance(value, list): return [_enc(v) for v in value]
    return value

def _dec(value):
    if isinstance(value, dict) and set(value) == {"__datetime__"}:
        return datetime.fromisoformat(value["__datetime__"])
    if isinstance(value, dict): return {k: _dec(v) for k, v in value.items()}
    if isinstance(value, list): return [_dec(v) for v in value]
    return value

class ObjectId(str):
    pass

class Cursor:
    def __init__(self, collection, query=None, projection=None):
        self.collection, self.query, self.projection = collection, query or {}, projection
        self.limit_n, self.sort_key, self.sort_dir = None, None, 1
    def limit(self, n): self.limit_n=n; return self
    def sort(self, key, direction=1):
        if isinstance(key, list): key, direction = key[0]
        self.sort_key, self.sort_dir = key, direction; return self
    def _rows(self):
        rows=[_dec(json.loads(r[0])) for r in self.collection.conn.execute('SELECT doc FROM docs WHERE collection=?',(self.collection.name,))]
        rows=[x for x in rows if _matches(x,self.query)]
        if self.sort_key: rows.sort(key=lambda x: (x.get(self.sort_key) is None, x.get(self.sort_key)), reverse=self.sort_dir<0)
        if self.limit_n is not None: rows=rows[:self.limit_n]
        if self.projection:
            keys=[k for k,v in self.projection.items() if v]
            rows=[{k:x[k] for k in keys if k in x} for x in rows]
        return rows
    async def to_list(self, length=None):
        rows=self._rows(); return rows if length is None else rows[:length]
    def __aiter__(self): self._iter=iter(self._rows()); return self
    async def __anext__(self):
        try: return next(self._iter)
        except StopIteration: raise StopAsyncIteration

def _matches(doc, query):
    for k,v in query.items():
        actual=doc.get(k)
        if isinstance(v,dict):
            if '$lte' in v:
                a=actual
                if isinstance(a,str):
                    try: a=datetime.fromisoformat(a)
                    except: pass
                if a is None or a>v['$lte']: return False
            elif '$regex' in v:
                if not re.search(v['$regex'], str(actual or ''), re.I if v.get('$options')=='i' else 0): return False
            else:
                if actual != v: return False
        elif actual != v: return False
    return True

class Collection:
    def __init__(self, conn, name): self.conn,self.name=conn,name
    def _save(self, doc):
        self.conn.execute('INSERT OR REPLACE INTO docs(collection, doc_id, doc) VALUES(?,?,?)', (self.name,str(doc['_id']),json.dumps(_enc(doc),ensure_ascii=False)))
        self.conn.commit()
    async def find_one(self, query=None):
        rows=Cursor(self,query)._rows(); return rows[0] if rows else None
    def find(self, query=None, projection=None): return Cursor(self,query,projection)
    async def insert_one(self, doc):
        doc=dict(doc); doc.setdefault('_id',uuid.uuid4().hex); self._save(doc); return type('Result',(),{'inserted_id':doc['_id']})()
    async def update_one(self, query, update, upsert=False):
        doc=await self.find_one(query)
        if doc is None:
            if not upsert: return
            doc={k:v for k,v in query.items() if not isinstance(v,dict)}
            doc.update(update.get('$setOnInsert',{}))
        doc.update(update.get('$set',{}))
        for k,v in update.get('$inc',{}).items(): doc[k]=doc.get(k,0)+v
        self._save(doc)
    async def delete_one(self, query):
        doc=await self.find_one(query)
        if doc: self.conn.execute('DELETE FROM docs WHERE collection=? AND doc_id=?',(self.name,str(doc['_id']))); self.conn.commit()
    async def delete_many(self, query):
        for doc in Cursor(self,query)._rows(): await self.delete_one({'_id':doc['_id']})
    async def count_documents(self, query): return len(Cursor(self,query)._rows())
    async def find_one_and_update(self, query, update, upsert=False, return_document=None):
        await self.update_one(query,update,upsert=upsert); return await self.find_one(query)
    async def create_index(self, *args, **kwargs): return None

class Database:
    def __init__(self, path):
        self.conn=sqlite3.connect(path, check_same_thread=False)
        self.conn.execute('CREATE TABLE IF NOT EXISTS docs(collection TEXT NOT NULL, doc_id TEXT NOT NULL, doc TEXT NOT NULL, PRIMARY KEY(collection,doc_id))')
        self.conn.commit(); self._collections={}
    def __getattr__(self,name):
        if name.startswith('_'): raise AttributeError(name)
        if name not in self._collections: self._collections[name]=Collection(self.conn,name)
        return self._collections[name]
    def close(self): self.conn.close()

db = Database(DB_PATH)

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()
scheduler = AsyncIOScheduler(timezone=TIMEZONE_NAME)

# ---------- Keyboards ----------
def main_menu():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="🔎 Anime qidirish"), KeyboardButton(text="🔢 Kod orqali topish")],
            [KeyboardButton(text="❤️ Sevimlilar"), KeyboardButton(text="🎬 Jami animelar")],
        ], resize_keyboard=True
    )

def admin_menu():
    rows = [
        [("➕ Anime qo'shish", "add_anime"), ("➕ Qism qo'shish", "add_episode")],
        [("✏️ Anime tahrirlash", "edit_anime"), ("🗑 Anime o'chirish", "delete_anime")],
        [("📢 Majburiy kanallar", "channels"), ("📤 Post kanallar", "post_channels")],
        [("🗓 Rejali post", "schedule"), ("🔁 Takroriy post", "repeat_post")],
        [("📊 Statistika", "stats"), ("👥 Admin tayinlash", "admins")],
        [("📣 Xabar yuborish", "broadcast"), ("❌ Bekor qilish", "cancel")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=f"adm:{d}") for t, d in row] for row in rows
    ])

def cancel_kb():
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text="❌ Bekor qilish")]],
        resize_keyboard=True
    )

def inline(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows
    ])

# ---------- States ----------
class AddAnime(StatesGroup):
    title = State()
    code = State()
    description = State()
    genre = State()
    year = State()
    language = State()
    cover = State()

class AddEpisode(StatesGroup):
    code = State()
    number = State()
    video = State()

class SearchAnime(StatesGroup):
    query = State()

class AdminInput(StatesGroup):
    channel = State()
    post_channel = State()
    admin_id = State()
    delete_code = State()
    edit_code = State()
    edit_field = State()
    edit_value = State()
    schedule_channel = State()
    schedule_text = State()
    schedule_time = State()
    repeat_minutes = State()
    broadcast_text = State()

# ---------- Helpers ----------
async def is_admin(user_id: int) -> bool:
    return user_id == OWNER_ID or await db.admins.find_one({"user_id": user_id}) is not None

async def get_admin_ids():
    ids = [OWNER_ID] if OWNER_ID else []
    async for row in db.admins.find({}, {"user_id": 1}):
        if row.get("user_id") not in ids:
            ids.append(row["user_id"])
    return ids

async def check_subscriptions(user_id: int) -> bool:
    async for ch in db.channels.find({"kind": "required"}):
        chat = ch.get("chat_id")
        try:
            member = await bot.get_chat_member(chat_id=chat, user_id=user_id)
            if member.status in ("left", "kicked"):
                return False
        except Exception:
            log.warning("Kanalni tekshirib bo'lmadi: %s", chat)
            return False
    return True

async def subscription_prompt(user_id: int):
    rows = []
    async for ch in db.channels.find({"kind": "required"}):
        rows.append([InlineKeyboardButton(
            text=ch.get("title", "Kanalga obuna bo'lish"),
            url=ch.get("invite_link") or f"https://t.me/{str(ch.get('username','')).lstrip('@')}"
        )])
    rows.append([InlineKeyboardButton(text="✅ Tekshirish", callback_data="check_sub")])
    await bot.send_message(user_id, "Botdan foydalanish uchun quyidagi kanallarga obuna bo'ling:", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))

async def send_anime_card(target, anime):
    text = (
        f"🎌 <b>{anime['title']}</b>\n"
        f"🔢 Kodi: <code>{anime['code']}</code>\n"
        f"🎭 Janr: {anime.get('genre','—')}\n"
        f"📅 Yil: {anime.get('year','—')}\n"
        f"🌐 Til: {anime.get('language','—')}\n\n"
        f"📝 {anime.get('description','')}"
    )
    rows = [[InlineKeyboardButton(text="📺 Qismlar", callback_data=f"episodes:{anime['code']}"),
             InlineKeyboardButton(text="❤️ Sevimlilarga", callback_data=f"fav:{anime['code']}")]]
    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    cover = anime.get("cover")
    if cover:
        await target.answer_photo(cover, caption=text, reply_markup=markup)
    else:
        await target.answer(text, reply_markup=markup)

async def post_anime_to_channels(anime):
    text = (
        f"🎬 <b>Yangi anime: {anime['title']}</b>\n\n"
        f"🔢 Kod: <code>{anime['code']}</code>\n🎭 Janr: {anime.get('genre','—')}\n"
        f"📅 Yil: {anime.get('year','—')}\n🌐 Til: {anime.get('language','—')}\n\n"
        f"{anime.get('description','')}"
    )
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🍿 Animeni ko'rish", url=f"https://t.me/{(await bot.get_me()).username}?start=anime_{anime['code']}")
    ]])
    async for ch in db.channels.find({"kind": "post"}):
        try:
            if anime.get("cover"):
                await bot.send_photo(ch["chat_id"], anime["cover"], caption=text, reply_markup=markup)
            else:
                await bot.send_message(ch["chat_id"], text, reply_markup=markup)
        except Exception:
            log.exception("Anime post yuborilmadi")

async def scheduled_worker():
    now = datetime.now(timezone.utc)
    async for item in db.schedules.find({"enabled": True, "run_at": {"$lte": now}}):
        try:
            if item.get("photo"):
                await bot.send_photo(item["chat_id"], item["photo"], caption=item["text"])
            else:
                await bot.send_message(item["chat_id"], item["text"])
            repeat = int(item.get("repeat_minutes", 0))
            if repeat > 0:
                await db.schedules.update_one({"_id": item["_id"]}, {"$set": {"run_at": now + timedelta(minutes=repeat)}})
            else:
                await db.schedules.update_one({"_id": item["_id"]}, {"$set": {"enabled": False}})
        except Exception:
            log.exception("Rejali post xatosi")
            await db.schedules.update_one({"_id": item["_id"]}, {"$set": {"enabled": False}})

# ---------- User commands ----------
@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    await db.users.update_one({"user_id": message.from_user.id}, {"$set": {"user_id": message.from_user.id, "username": message.from_user.username, "last_seen": datetime.now(timezone.utc)}, "$setOnInsert": {"joined_at": datetime.now(timezone.utc)}}, upsert=True)
    if not await check_subscriptions(message.from_user.id):
        await subscription_prompt(message.from_user.id)
        return
    arg = message.text.split(maxsplit=1)
    if len(arg) > 1 and arg[1].startswith("anime_"):
        code = arg[1].replace("anime_", "", 1)
        anime = await db.animes.find_one({"code": code})
        if anime:
            await send_anime_card(message, anime)
            return
    await message.answer("🎌 <b>Anime World botiga xush kelibsiz!</b>\nSevimli animelaringizni toping.", reply_markup=main_menu())
    if await is_admin(message.from_user.id):
        await message.answer("⚙️ Admin panel:", reply_markup=admin_menu())

@dp.callback_query(F.data == "check_sub")
async def check_sub(call: CallbackQuery):
    if await check_subscriptions(call.from_user.id):
        await call.message.answer("✅ Obuna tasdiqlandi!", reply_markup=main_menu())
    else:
        await call.answer("Hali barcha kanallarga obuna bo'lmagansiz.", show_alert=True)

@dp.message(F.text == "🔎 Anime qidirish")
async def search_start(message: Message, state: FSMContext):
    await state.set_state(SearchAnime.query)
    await message.answer("Anime nomini yozing:", reply_markup=cancel_kb())

@dp.message(SearchAnime.query)
async def search_result(message: Message, state: FSMContext):
    if message.text == "❌ Bekor qilish":
        await state.clear(); await message.answer("Bekor qilindi.", reply_markup=main_menu()); return
    cursor = db.animes.find({"title": {"$regex": message.text, "$options": "i"}}).limit(10)
    found = [x async for x in cursor]
    await state.clear()
    if not found:
        await message.answer("😕 Anime topilmadi.", reply_markup=main_menu()); return
    for anime in found:
        await send_anime_card(message, anime)
    await message.answer("Qidiruv tugadi.", reply_markup=main_menu())

@dp.message(F.text == "🔢 Kod orqali topish")
async def code_start(message: Message):
    await message.answer("Anime kodini yuboring:", reply_markup=cancel_kb())

@dp.message(StateFilter(None), F.text.regexp(r"^\d+$"))
async def code_lookup(message: Message):
    anime = await db.animes.find_one({"code": message.text.strip()})
    if anime:
        await send_anime_card(message, anime)
    else:
        await message.answer("Bunday kodli anime topilmadi.", reply_markup=main_menu())

@dp.message(F.text == "🎬 Jami animelar")
async def all_animes(message: Message):
    count = await db.animes.count_documents({})
    if not count:
        await message.answer("Hozircha anime qo'shilmagan."); return
    cursor = db.animes.find({}).sort("title", 1).limit(30)
    for anime in await cursor.to_list(length=30):
        await message.answer(f"🎌 <b>{anime['title']}</b> — kod: <code>{anime['code']}</code>",
            reply_markup=inline([[("Ko'rish", f"view:{anime['code']}")]]))
    await message.answer(f"Jami anime: {count}")

@dp.message(F.text == "❤️ Sevimlilar")
async def favorites(message: Message):
    rows = await db.favorites.find({"user_id": message.from_user.id}).to_list(length=100)
    if not rows:
        await message.answer("❤️ Sevimlilar ro'yxati hozircha bo'sh."); return
    for row in rows:
        anime = await db.animes.find_one({"code": row["code"]})
        if anime:
            await message.answer(f"❤️ {anime['title']} — <code>{anime['code']}</code>",
                reply_markup=inline([[("Ochish", f"view:{anime['code']}"), ("O'chirish", f"unfav:{anime['code']}")]]))

@dp.callback_query(F.data.startswith("view:"))
async def view_anime(call: CallbackQuery):
    if not await check_subscriptions(call.from_user.id):
        await subscription_prompt(call.from_user.id); await call.answer(); return
    anime = await db.animes.find_one({"code": call.data.split(":",1)[1]})
    if anime:
        await send_anime_card(call.message, anime)
    await call.answer()

@dp.callback_query(F.data.startswith("fav:"))
async def add_favorite(call: CallbackQuery):
    code = call.data.split(":",1)[1]
    await db.favorites.update_one({"user_id": call.from_user.id, "code": code},
        {"$setOnInsert": {"user_id": call.from_user.id, "code": code}}, upsert=True)
    await call.answer("❤️ Sevimlilarga qo'shildi!")

@dp.callback_query(F.data.startswith("unfav:"))
async def remove_favorite(call: CallbackQuery):
    code = call.data.split(":",1)[1]
    await db.favorites.delete_one({"user_id": call.from_user.id, "code": code})
    await call.message.edit_text("Sevimlilardan o'chirildi.")
    await call.answer()

@dp.callback_query(F.data.startswith("episodes:"))
async def show_episodes(call: CallbackQuery):
    if not await check_subscriptions(call.from_user.id):
        await subscription_prompt(call.from_user.id); await call.answer(); return
    code = call.data.split(":",1)[1]
    eps = await db.episodes.find({"code": code}).sort("number", 1).to_list(length=100)
    if not eps:
        await call.answer("Hali qismlar qo'shilmagan.", show_alert=True); return
    for ep in eps:
        await call.message.answer(f"▶️ {ep['number']}-qism", reply_markup=inline([[("Ko'rish", f"episode:{ep['_id']}")]]))
    await call.answer()

@dp.callback_query(F.data.startswith("episode:"))
async def send_episode(call: CallbackQuery):
    if not await check_subscriptions(call.from_user.id):
        await subscription_prompt(call.from_user.id); await call.answer(); return
    ep = await db.episodes.find_one({"_id": ObjectId(call.data.split(":",1)[1])})
    if ep:
        await bot.copy_message(call.from_user.id, ep["from_chat_id"], ep["message_id"])
    await call.answer()

# ---------- Admin entry ----------
@dp.message(Command("admin"))
async def admin_command(message: Message):
    if await is_admin(message.from_user.id):
        await message.answer("⚙️ Admin panel", reply_markup=admin_menu())
    else:
        await message.answer("Sizda admin huquqi yo'q.")

@dp.callback_query(F.data.startswith("adm:"))
async def admin_action(call: CallbackQuery, state: FSMContext):
    if not await is_admin(call.from_user.id):
        await call.answer("Ruxsat yo'q.", show_alert=True); return
    action = call.data.split(":",1)[1]
    await state.clear()
    if action == "cancel":
        await call.message.answer("Joriy buyruq bekor qilindi.", reply_markup=main_menu())
    elif action == "add_anime":
        await state.set_state(AddAnime.title); await call.message.answer("Anime nomini yuboring:", reply_markup=cancel_kb())
    elif action == "add_episode":
        await state.set_state(AddEpisode.code); await call.message.answer("Anime kodini yuboring:", reply_markup=cancel_kb())
    elif action == "channels":
        await call.message.answer("Majburiy kanal qo'shish uchun kanal ID yoki @username yuboring. O'chirish: /channels")
        await state.set_state(AdminInput.channel)
    elif action == "post_channels":
        await call.message.answer("Post kanali ID yoki @username yuboring:")
        await state.set_state(AdminInput.post_channel)
    elif action == "stats":
        users = await db.users.count_documents({})
        animes = await db.animes.count_documents({})
        eps = await db.episodes.count_documents({})
        favs = await db.favorites.count_documents({})
        await call.message.answer(f"📊 <b>Statistika</b>\n👥 Foydalanuvchilar: {users}\n🎬 Animelar: {animes}\n📺 Qismlar: {eps}\n❤️ Sevimlilar: {favs}")
    elif action == "admins":
        await state.set_state(AdminInput.admin_id); await call.message.answer("Yangi adminning Telegram ID raqamini yuboring:")
    elif action == "delete_anime":
        await state.set_state(AdminInput.delete_code); await call.message.answer("O'chiriladigan anime kodini yuboring:")
    elif action == "edit_anime":
        await state.set_state(AdminInput.edit_code); await call.message.answer("Tahrirlanadigan anime kodini yuboring:")
    elif action in ("schedule", "repeat_post"):
        await state.update_data(repeat=(action == "repeat_post"))
        await state.set_state(AdminInput.schedule_channel)
        await call.message.answer("Post yuboriladigan kanal ID yoki @username:")
    elif action == "broadcast":
        await state.set_state(AdminInput.broadcast_text); await call.message.answer("Yuboriladigan xabar matnini yuboring:")
    await call.answer()

# ---------- Universal cancel: button interrupts any FSM ----------
@dp.message(F.text == "❌ Bekor qilish")
async def cancel_any(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("❌ Buyruq bekor qilindi. Menyu:", reply_markup=main_menu())
    if await is_admin(message.from_user.id):
        await message.answer("Admin panel:", reply_markup=admin_menu())

# ---------- Anime creation FSM ----------
@dp.message(AddAnime.title)
async def add_title(message: Message, state: FSMContext):
    await state.update_data(title=message.text.strip())
    await state.set_state(AddAnime.code)
    await message.answer("Anime kodi yuboring yoki avtomatik kod uchun - yuboring:")

@dp.message(AddAnime.code)
async def add_code(message: Message, state: FSMContext):
    code = message.text.strip()
    if code in ("-", "auto", "avto"):
        code = str((await db.counters.find_one_and_update({"_id":"anime_code"}, {"$inc":{"value":1}}, upsert=True, return_document=True))["value"])
    if await db.animes.find_one({"code": code}):
        await message.answer("Bu kod band. Boshqa kod yuboring:"); return
    await state.update_data(code=code); await state.set_state(AddAnime.description)
    await message.answer("Anime tavsifini yuboring:")

@dp.message(AddAnime.description)
async def add_desc(message: Message, state: FSMContext):
    await state.update_data(description=message.text); await state.set_state(AddAnime.genre)
    await message.answer("Janrini yuboring:")

@dp.message(AddAnime.genre)
async def add_genre(message: Message, state: FSMContext):
    await state.update_data(genre=message.text); await state.set_state(AddAnime.year)
    await message.answer("Chiqqan yilini yuboring:")

@dp.message(AddAnime.year)
async def add_year(message: Message, state: FSMContext):
    await state.update_data(year=message.text); await state.set_state(AddAnime.language)
    await message.answer("Tilini yuboring:")

@dp.message(AddAnime.language)
async def add_language(message: Message, state: FSMContext):
    await state.update_data(language=message.text); await state.set_state(AddAnime.cover)
    await message.answer("Muqova rasmini yuboring (yoki - yuboring):")

@dp.message(AddAnime.cover)
async def add_cover(message: Message, state: FSMContext):
    data = await state.get_data()
    cover = message.photo[-1].file_id if message.photo else (None if message.text == "-" else None)
    data["cover"] = cover
    data["created_at"] = datetime.now(timezone.utc)
    await db.animes.insert_one(data)
    await state.clear()
    anime = await db.animes.find_one({"code": data["code"]})
    await message.answer(f"✅ Anime saqlandi. Kodi: <code>{data['code']}</code>", reply_markup=admin_menu())
    await post_anime_to_channels(anime)

# ---------- Episode creation ----------
@dp.message(AddEpisode.code)
async def episode_code(message: Message, state: FSMContext):
    code = message.text.strip()
    if not await db.animes.find_one({"code": code}):
        await message.answer("Bunday anime kodi yo'q. Qayta yuboring:"); return
    await state.update_data(code=code); await state.set_state(AddEpisode.number)
    await message.answer("Qism raqamini yuboring:")

@dp.message(AddEpisode.number)
async def episode_number(message: Message, state: FSMContext):
    if not message.text.isdigit():
        await message.answer("Qism raqami son bo'lishi kerak."); return
    await state.update_data(number=int(message.text)); await state.set_state(AddEpisode.video)
    await message.answer("Video yoki Telegram postini forward qiling:")

@dp.message(AddEpisode.video)
async def episode_video(message: Message, state: FSMContext):
    data = await state.get_data()
    await db.episodes.insert_one({
        "code": data["code"], "number": data["number"],
        "from_chat_id": message.chat.id, "message_id": message.message_id,
        "added_at": datetime.now(timezone.utc)
    })
    await state.clear()
    await message.answer(f"✅ {data['number']}-qism saqlandi!", reply_markup=admin_menu())

# ---------- Other admin FSM actions ----------
@dp.message(AdminInput.channel)
async def save_required_channel(message: Message, state: FSMContext):
    value = message.text.strip()
    try:
        chat = await bot.get_chat(value)
        link = chat.invite_link or (f"https://t.me/{chat.username}" if chat.username else None)
        await db.channels.update_one({"chat_id": chat.id, "kind":"required"},
            {"$set":{"chat_id":chat.id,"kind":"required","title":chat.title or str(value),"username":chat.username,"invite_link":link}}, upsert=True)
        await message.answer("✅ Majburiy kanal saqlandi. Bot kanal a'zolarini tekshirishi uchun botni kanalga admin qiling.")
    except Exception as e:
        await message.answer("Kanal topilmadi. Botni kanalga qo'shib, kanal ID yoki @username ni qayta yuboring.")
        return
    await state.clear()

@dp.message(AdminInput.post_channel)
async def save_post_channel(message: Message, state: FSMContext):
    try:
        chat = await bot.get_chat(message.text.strip())
        await db.channels.update_one({"chat_id":chat.id,"kind":"post"},
            {"$set":{"chat_id":chat.id,"kind":"post","title":chat.title or str(message.text)}},upsert=True)
        await message.answer("✅ Post kanali saqlandi. Botga kanalda post yuborish huquqini bering.")
        await state.clear()
    except Exception:
        await message.answer("Kanal aniqlanmadi. Botni kanalga admin qilib, ID yoki @username yuboring.")

@dp.message(AdminInput.admin_id)
async def assign_admin(message: Message, state: FSMContext):
    if not message.text.isdigit():
        await message.answer("Faqat raqamli Telegram ID yuboring."); return
    uid = int(message.text)
    await db.admins.update_one({"user_id":uid},{"$set":{"user_id":uid,"added_by":message.from_user.id}},upsert=True)
    await state.clear(); await message.answer(f"✅ {uid} admin qilindi.", reply_markup=admin_menu())

@dp.message(AdminInput.delete_code)
async def delete_anime(message: Message, state: FSMContext):
    code = message.text.strip()
    await db.animes.delete_one({"code":code})
    await db.episodes.delete_many({"code":code})
    await db.favorites.delete_many({"code":code})
    await state.clear(); await message.answer("Anime va unga tegishli qismlar o'chirildi.", reply_markup=admin_menu())

@dp.message(AdminInput.edit_code)
async def edit_code(message: Message, state: FSMContext):
    code = message.text.strip()
    if not await db.animes.find_one({"code":code}):
        await message.answer("Anime topilmadi."); await state.clear(); return
    await state.update_data(code=code); await state.set_state(AdminInput.edit_field)
    await message.answer("Qaysi maydonni o'zgartirasiz? title / description / genre / year / language")

@dp.message(AdminInput.edit_field)
async def edit_field(message: Message, state: FSMContext):
    field = message.text.strip().lower()
    if field not in {"title","description","genre","year","language"}:
        await message.answer("Maydon noto'g'ri. title, description, genre, year yoki language yuboring."); return
    await state.update_data(field=field); await state.set_state(AdminInput.edit_value)
    await message.answer("Yangi qiymatni yuboring:")

@dp.message(AdminInput.edit_value)
async def edit_value(message: Message, state: FSMContext):
    data = await state.get_data()
    await db.animes.update_one({"code":data["code"]},{"$set":{data["field"]:message.text}})
    await state.clear(); await message.answer("✅ Anime yangilandi.", reply_markup=admin_menu())

@dp.message(AdminInput.schedule_channel)
async def schedule_channel(message: Message, state: FSMContext):
    try:
        chat = await bot.get_chat(message.text.strip())
        await state.update_data(chat_id=chat.id)
        await state.set_state(AdminInput.schedule_text)
        await message.answer("Post matnini yuboring:")
    except Exception:
        await message.answer("Kanal topilmadi. Botni kanalga admin qiling va qayta yuboring.")

@dp.message(AdminInput.schedule_text)
async def schedule_text(message: Message, state: FSMContext):
    await state.update_data(text=message.text)
    await state.set_state(AdminInput.schedule_time)
    await message.answer("Yuborish vaqtini UTC formatda yuboring: YYYY-MM-DD HH:MM")

@dp.message(AdminInput.schedule_time)
async def schedule_time(message: Message, state: FSMContext):
    try:
        dt = datetime.strptime(message.text.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        if dt <= datetime.now(timezone.utc):
            await message.answer("Kelajakdagi vaqtni kiriting."); return
        await state.update_data(run_at=dt)
        data = await state.get_data()
        if data.get("repeat"):
            await state.set_state(AdminInput.repeat_minutes)
            await message.answer("Takrorlash oralig'i (daqiqada). Masalan: 1440 — har 24 soatda. 0 — takrorlanmasin.")
        else:
            await db.schedules.insert_one({"chat_id":data["chat_id"],"text":data["text"],"run_at":dt,"repeat_minutes":0,"enabled":True})
            await state.clear(); await message.answer("✅ Rejali post yaratildi.", reply_markup=admin_menu())
    except ValueError:
        await message.answer("Vaqt formati noto'g'ri. Masalan: 2026-12-05 18:30")

@dp.message(AdminInput.repeat_minutes)
async def repeat_minutes(message: Message, state: FSMContext):
    if not message.text.isdigit():
        await message.answer("Daqiqani son bilan yuboring."); return
    data = await state.get_data()
    await db.schedules.insert_one({"chat_id":data["chat_id"],"text":data["text"],"run_at":data["run_at"],"repeat_minutes":int(message.text),"enabled":True})
    await state.clear(); await message.answer("✅ Takroriy post saqlandi.", reply_markup=admin_menu())

@dp.message(AdminInput.broadcast_text)
async def broadcast(message: Message, state: FSMContext):
    count = 0
    async for user in db.users.find({}, {"user_id":1}):
        try:
            await bot.send_message(user["user_id"], message.text)
            count += 1
        except Exception:
            pass
    await state.clear(); await message.answer(f"📣 Xabar {count} ta foydalanuvchiga yuborildi.", reply_markup=admin_menu())

# Save user activity and enforce subscription for menu usage
@dp.message()
async def track_user(message: Message):
    if message.from_user:
        await db.users.update_one({"user_id":message.from_user.id},
            {"$set":{"user_id":message.from_user.id,"username":message.from_user.username,"last_seen":datetime.now(timezone.utc)},
             "$setOnInsert":{"joined_at":datetime.now(timezone.utc)}},upsert=True)

async def main():
    await db.users.create_index("user_id", unique=True)
    await db.animes.create_index("code", unique=True)
    await db.favorites.create_index([("user_id",1),("code",1)], unique=True)
    scheduler.add_job(scheduled_worker, IntervalTrigger(seconds=30), id="scheduled_posts", replace_existing=True)
    scheduler.start()
    try:
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        db.close()
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
