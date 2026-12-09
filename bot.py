import asyncio
import os
import re
import json
from pathlib import Path
from datetime import datetime, timedelta, timezone
from collections import Counter
from aiogram import Bot, Dispatcher, F
from aiogram.types import Message, ChatJoinRequest, ChatMemberUpdated, BufferedInputFile
from aiogram.filters import Command, ChatMemberUpdatedFilter
from aiogram.exceptions import TelegramRetryAfter, TelegramBadRequest
from aiohttp import web

# Импорты для уникализатора
from PIL import Image, ImageEnhance
import piexif
import random
import io
import zipfile

# --- НАСТРОЙКИ ---
TOKEN = os.getenv("BOT_TOKEN")
PORT = int(os.getenv("PORT", 8080)) 
SOURCE_CHANNEL_ID = -1004306238403 
STORAGE_CHANNEL_ID = -1003721670958
# ВСТАВЬ СЮДА СВОЙ ID, ЧТОБЫ ПОЛУЧАТЬ ОТЧЕТ В 07:00
ADMIN_ID = 8720671692 

bot = Bot(token=TOKEN)
dp = Dispatcher()

data_dir = Path("/app/data")
data_dir.mkdir(parents=True, exist_ok=True)

STATS_FILE = data_dir / "stats.json"
LINKS_FILE = data_dir / "links.json"
MESSAGES_FILE = data_dir / "messages.json"
REQUESTS_LOG_FILE = data_dir / "requests_log.json"
SETTINGS_FILE = data_dir / "settings.json"
DAILY_SUBS_FILE = data_dir / "daily_subs.json"

# --- ЗАГРУЗКА ФАЙЛОВ ---
def load_json(file: Path):
    if file.exists():
        with open(file, "r", encoding="utf-8") as f: return json.load(f)
    return {}

def save_json(file: Path, data):
    with open(file, "w", encoding="utf-8") as f: json.dump(data, f, ensure_ascii=False, indent=2)

def load_stats():
    stats = load_json(STATS_FILE)
    for link, data in stats.items():
        if isinstance(data.get("requests"), int): data["requests"] = [f"old_{i}" for i in range(data["requests"])]
        if isinstance(data.get("joins"), int): data["joins"] = [f"old_{i}" for i in range(data["joins"])]
    return stats

def load_links(): return load_json(LINKS_FILE)
def save_links(links): save_json(LINKS_FILE, links)
def load_messages(): return load_json(MESSAGES_FILE)
def save_messages(messages): save_json(MESSAGES_FILE, messages)

def load_settings():
    s = load_json(SETTINGS_FILE)
    return {"auto_approve": s.get("auto_approve", False), "delay_seconds": s.get("delay_seconds", 0)}

def save_settings(settings): save_json(SETTINGS_FILE, settings)

# --- ЛОГИКА СУТОЧНОЙ СТАТИСТИКИ (ИЗ BOT 4.PY) ---
TZ = timezone(timedelta(hours=3)) # Твой часовой пояс
DAILY_REPORT_HOUR = 7

def get_today_7am(now: datetime | None = None) -> datetime:
    cur = now or datetime.now(TZ)
    anchor = cur.replace(hour=DAILY_REPORT_HOUR, minute=0, second=0, microsecond=0)
    if cur < anchor: anchor -= timedelta(days=1)
    return anchor

def load_daily_subs() -> dict:
    raw = load_json(DAILY_SUBS_FILE)
    anchor_ts = get_today_7am().timestamp()
    stored_anchor = raw.get("anchor_ts")

    if not isinstance(stored_anchor, (int, float)) or stored_anchor < anchor_ts:
        fresh = {"anchor_ts": anchor_ts, "joined": {}, "left_from_today": [], "all_left_today": []}
        save_json(DAILY_SUBS_FILE, fresh)
        return fresh
    
    raw.setdefault("joined", {})
    raw.setdefault("left_from_today", [])
    raw.setdefault("all_left_today", [])
    return raw

def record_channel_join(user_id: int):
    d = load_daily_subs()
    uid = str(user_id)
    d["joined"][uid] = datetime.now(TZ).timestamp()
    if uid in d["left_from_today"]: d["left_from_today"].remove(uid)
    save_json(DAILY_SUBS_FILE, d)

def record_channel_leave(user_id: int):
    d = load_daily_subs()
    uid = str(user_id)
    if uid not in d["all_left_today"]: d["all_left_today"].append(uid)
    if uid in d["joined"] and uid not in d["left_from_today"]: d["left_from_today"].append(uid)
    save_json(DAILY_SUBS_FILE, d)

def build_today_subs_report() -> str:
    anchor = get_today_7am()
    d = load_daily_subs()
    joined_today = d.get("joined", {})
    left_from_today = [uid for uid in d.get("left_from_today", []) if uid in joined_today]
    all_left_today = d.get("all_left_today", [])

    total_joined = len(joined_today)
    left_today_cnt = len(left_from_today)
    stayed_today = max(0, total_joined - left_today_cnt)
    all_left_cnt = len(all_left_today)
    churn_pct = (left_today_cnt / total_joined * 100) if total_joined > 0 else 0.0

    return (
        f"📅 <b>Подписки и отписки (с {anchor.strftime('%d.%m %H:%M')})</b>\n\n"
        f"➕ Зашло сегодня: <b>{total_joined}</b>\n"
        f"🚪 Вышло из сегодняшних: <b>{left_today_cnt}</b> ({churn_pct:.1f}%)\n"
        f"✅ Осталось из сегодняшних: <b>{stayed_today}</b>\n"
        f"📉 Всего отписок с 07:00: <b>{all_left_cnt}</b>"
    )

# --- ЕЖЕДНЕВНЫЙ ОТЧЕТ В 07:00 ---
async def daily_7am_reporter():
    while True:
        try:
            now = datetime.now(TZ)
            target = now.replace(hour=DAILY_REPORT_HOUR, minute=0, second=0, microsecond=0)
            if now >= target: target += timedelta(days=1)
            sleep_sec = max(1.0, (target - now).total_seconds())
            await asyncio.sleep(sleep_sec)
            
            report_text = build_today_subs_report()
            await bot.send_message(ADMIN_ID, report_text, parse_mode="HTML")
            
            # Сброс на новый день
            new_anchor = get_today_7am(datetime.now(TZ) + timedelta(seconds=2))
            save_json(DAILY_SUBS_FILE, {"anchor_ts": new_anchor.timestamp(), "joined": {}, "left_from_today": [], "all_left_today": []})
        except asyncio.CancelledError: break
        except Exception as e: 
            print(f"Ошибка отчета: {e}")
            await asyncio.sleep(30)

# --- ОБРАБОТКА ЗАЯВОК И ВЫХОДОВ ---
@dp.chat_join_request()
async def handle_join_request(update: ChatJoinRequest):
    if update.chat.id != SOURCE_CHANNEL_ID: return
    link_name = update.invite_link.name if update.invite_link else "Unknown"
    user_id = update.from_user.id
    
    # Сохраняем заявку в статистику ссылок
    stats = load_stats()
    if link_name not in stats: stats[link_name] = {"requests": [], "joins": []}
    if user_id not in stats[link_name]["requests"]:
        stats[link_name]["requests"].append(user_id)
        save_json(STATS_FILE, stats)
        
        log_data = []
        if REQUESTS_LOG_FILE.exists():
            with open(REQUESTS_LOG_FILE, "r", encoding="utf-8") as f: log_data = json.load(f)
        log_data.append({"link": link_name, "user_id": user_id, "timestamp": int(datetime.now(timezone.utc).timestamp())})
        with open(REQUESTS_LOG_FILE, "w", encoding="utf-8") as f: json.dump(log_data, f)

    # Автоприем с задержкой
    settings = load_settings()
    if settings.get("auto_approve"):
        try:
            delay = settings.get("delay_seconds", 0)
            if delay > 0: await asyncio.sleep(delay)
            await bot.approve_chat_join_request(chat_id=update.chat.id, user_id=user_id)
        except Exception as e: print(f"Ошибка автоприема: {e}")

# Этот обработчик ловит ВХОДЫ и ВЫХОДЫ (мгновенно!)
@dp.chat_member()
async def handle_chat_member_changes(update: ChatMemberUpdated):
    if update.chat.id != SOURCE_CHANNEL_ID: return

    old_status = update.old_chat_member.status
    new_status = update.new_chat_member.status
    user = update.new_chat_member.user

    active_statuses = {"member", "restricted"}
    left_statuses = {"left", "kicked"}

    if old_status not in active_statuses and new_status in active_statuses:
        record_channel_join(user.id)
        print(f"Канал: зашёл user={user.id}")
        # Обновляем статистику ссылки
        link_name = update.invite_link.name if update.invite_link else "Unknown"
        stats = load_stats()
        if link_name in stats and user.id not in stats[link_name]["joins"]:
            stats[link_name]["joins"].append(user.id)
            save_json(STATS_FILE, stats)
            
    elif old_status in active_statuses and new_status in left_statuses:
        record_channel_leave(user.id)
        print(f"Канал: вышел user={user.id}")

# --- API ДЛЯ MINI APP ---
async def handle_get_dashboard(request):
    stats = load_stats()
    total = sum(len(v.get("requests", [])) for v in stats.values())
    cycles = get_cycles()
    
    now_kyiv = datetime.now(timezone.utc) + timedelta(hours=3)
    if now_kyiv.hour < 7: current_date = (now_kyiv - timedelta(days=1)).strftime("%Y-%m-%d")
    else: current_date = now_kyiv.strftime("%Y-%m-%d")
    
    today_requests = len(cycles.get(current_date, set()))
    
    try: current_subs = await bot.get_chat_member_count(chat_id=SOURCE_CHANNEL_ID)
    except: current_subs = 0

    # Берем данные из новой системы (bot 4 logic)
    d = load_daily_subs()
    joined_today = d.get("joined", {})
    left_from_today = [uid for uid in d.get("left_from_today", []) if uid in joined_today]
    left_old_today = [uid for uid in d.get("all_left_today", []) if uid not in joined_today]

    return web.json_response({
        "total_requests": total, 
        "today_requests": today_requests, 
        "current_subs": current_subs,
        "leaves_today_new": len(left_from_today),
        "leaves_today_old": len(left_old_today)
    }, headers={"Access-Control-Allow-Origin": "*"})

# Функция для подсчета циклов заявок (оставил как было)
def get_cycles():
    if not REQUESTS_LOG_FILE.exists(): return {}
    with open(REQUESTS_LOG_FILE, "r", encoding="utf-8") as f: log_data = json.load(f)
    cycles = {}
    for entry in log_data:
        uid = entry.get("user_id", str(entry["timestamp"]))
        dt_utc = datetime.fromtimestamp(entry["timestamp"], timezone.utc)
        dt_kyiv = dt_utc + timedelta(hours=3)
        if dt_kyiv.hour < 7: dt_kyiv -= timedelta(days=1)
        cycle_key = dt_kyiv.strftime("%Y-%m-%d")
        if cycle_key not in cycles: cycles[cycle_key] = set()
        cycles[cycle_key].add((uid, entry["link"]))
    return cycles

async def handle_get_settings(request): return web.json_response(load_settings(), headers={"Access-Control-Allow-Origin": "*"})

async def handle_save_settings(request):
    headers = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "POST, OPTIONS", "Access-Control-Allow-Headers": "Content-Type"}
    if request.method == 'OPTIONS': return web.Response(status=200, headers=headers)
    data = await request.json()
    settings = load_settings()
    settings["auto_approve"] = data.get("auto_approve", False)
    settings["delay_seconds"] = int(data.get("delay_seconds", 0))
    save_settings(settings)
    return web.json_response({"status": "ok"}, headers=headers)

async def handle_get_stats(request):
    stats, links = load_stats(), load_links()
    result = []
    for name, url in links.items():
        reqs = len(stats.get(name, {}).get("requests", []))
        joins = len(stats.get(name, {}).get("joins", []))
        result.append({"name": name, "requests": reqs, "joins": joins, "url": url})
    return web.json_response(result, headers={"Access-Control-Allow-Origin": "*"})

# Остальные функции (создание ссылок, фото, отчеты) оставляем без изменений
# ... (скопируй сюда остальные функции из моего предыдущего ответа: handle_get_daily_report, handle_create_single, handle_delete_links, cmd_delete, cmd_start, handle_text_list, handle_unique_photo) ...

# ВАЖНО: В функции main() не забудь запустить задачу отчета
async def main():
    app = web.Application()
    app.router.add_get('/api/stats', handle_get_stats)
    app.router.add_get('/api/dashboard', handle_get_dashboard)
    app.router.add_get('/api/settings', handle_get_settings)
    app.router.add_post('/api/settings', handle_save_settings)
    app.router.add_options('/api/settings', handle_save_settings)
    
    # ... (роуты для создания/удаления ссылок) ...

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', PORT)
    await site.start()
    
    asyncio.create_task(daily_7am_reporter()) # <--- ЗАПУСК ОТЧЕТА В 07:00
    
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())
