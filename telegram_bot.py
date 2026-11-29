"""Telegram bot — signallar, tahlil, avto-savdo boshqaruvi (o'zbekcha)."""
from __future__ import annotations

import asyncio
import logging
import re

from telegram import (BotCommand, InlineKeyboardButton, InlineKeyboardMarkup,
                      ReplyKeyboardMarkup, Update)
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

import config
import data
import dex
import engine
import ai
import alerts
import econ
import flows
import perf
import strategies
import market
import research
import investors
import signals
import store
import trader

log = logging.getLogger("bot")

APP: Application | None = None   # webhook uchun (webapp shu orqali yangilanishlarni uzatadi)


def webhook_secret() -> str:
    """Telegram webhook so'rovlarini tekshirish uchun maxfiy kalit (tokendan hosil qilinadi)."""
    import hashlib
    return hashlib.sha256(("signalpro:" + config.TELEGRAM_TOKEN).encode()).hexdigest()[:48]

HELP = """*Signal Pro* — savdo signallari boti

/signal `SYMBOL` — bitta aktivni tahlil qilish (masalan `/signal BTC/USDT`, `/signal AAPL`, `/signal EUR/USD`)
/scan — barcha kuzatilayotgan aktivlarni tekshirish
/top — eng kuchli signallar
/watch `SYMBOL` — kuzatuvga qo'shish
/unwatch `SYMBOL` — kuzatuvdan olib tashlash
/list — kuzatuv ro'yxati
/news `SYMBOL` — aktiv bo'yicha yangiliklar
/investors — Baffet, Ekman, Dalio va b. portfeli (SEC 13F)
/balance — birja balansi
/positions — ochiq pozitsiyalar
/trades — oxirgi savdolar
/mode — avto-savdo rejimi
/market — bozor holati (kayfiyat indeksi, BTC ulushi, funding)
/ai `SYMBOL yoki savol` — AI maslahatchi (Claude)
/global — global kripto va DEX bozori (DefiLlama, CoinGecko, GeckoTerminal)
/ideas — AI investitsiya g'oyalari
/report — kunlik hisobot (hozir)
/stats — signallar statistikasi (necha foizi to'g'ri chiqdi)
/backtest — strategiyalarning tarixiy sinovi
/calendar — iqtisodiy taqvim (Fed, inflyatsiya, NFP)
/whales — kitlar va futures (long/short, ochiq pozitsiyalar)
/alert `BTC 90000` — narx ogohlantirishi
/port `BTC 0.05 60000` — portfelga qo'shish · /port — portfel
/google `savol` — Gemini Google qidiruvi bilan javob
/dex `NOM yoki MANZIL` — DexScreener'dan tangani tekshirish (firibgarlik filtri bilan)
/stop — signallarni to'xtatish
/start — obuna bo'lish"""


# ---------------- Tugmalar ----------------

B_SIGNAL, B_SCAN = "📊 Signal", "🔍 Skaner"
B_TOP, B_NEWS = "🏆 Oxirgi signallar", "📰 Yangiliklar"
B_POS, B_TRADES = "💼 Pozitsiyalar", "📜 Savdolar"
B_BAL, B_MODE = "💰 Balans", "⚙️ Rejim"
B_INV, B_HELP = "🏦 Investorlar", "❓ Yordam"
B_DEX = "🦎 DEX tangalar"
B_MARKET = "🌡 Bozor holati"
B_AI = "🤖 AI maslahatchi"
B_GLOBAL, B_IDEAS = "🌍 Global bozor", "💡 Investitsiya g'oyalari"

B_STATS, B_CAL = "📈 Statistika", "📅 Iqtisodiy taqvim"
B_WHALE, B_ALERT = "🐋 Kitlar va futures", "🔔 Narx ogohlantirish"
B_PORT = "🗂 Portfel"
B_BRAIN = "🧠 Miya"
B_TODAY = "📋 Bugun"

MENU = ReplyKeyboardMarkup(
    [[B_SIGNAL, B_SCAN], [B_TOP, B_STATS], [B_NEWS, B_CAL], [B_GLOBAL, B_IDEAS],
     [B_DEX, B_MARKET], [B_WHALE, B_ALERT], [B_PORT, B_AI], [B_POS, B_TRADES],
     [B_BAL, B_MODE], [B_INV, B_HELP], [B_BRAIN, B_TODAY]],
    resize_keyboard=True,
)

NEWS_TOPICS = [("₿ Kripto", "crypto"), ("📈 Aksiyalar va moliya", "markets"),
               ("🦎 DeFi va DEX", "defi"), ("🥇 Oltin, forex, Fed", "gold")]


def _rows(items, per_row):
    return [items[i:i + per_row] for i in range(0, len(items), per_row)]


def symbol_picker(prefix: str = "sig") -> InlineKeyboardMarkup:
    """Aktiv tanlash tugmalari: kripto, aksiya, forex va qo'shimcha kuzatuv."""
    def btns(symbols):
        return [InlineKeyboardButton(s.replace("/USDT", ""), callback_data=f"{prefix}:{s}") for s in symbols]
    rows = []
    for group, per_row in ((config.CRYPTO_SYMBOLS, 5), (config.STOCK_SYMBOLS, 5),
                           (config.FOREX_SYMBOLS, 4), (store.watchlist(), 4)):
        rows += _rows(btns(group), per_row)
    return InlineKeyboardMarkup(rows)


def signal_actions(sym: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🔄 Yangilash", callback_data=f"sig:{sym}"),
        InlineKeyboardButton("🤖 AI tahlil", callback_data=f"ai:{sym}"),
    ], [InlineKeyboardButton("⬅️ Boshqa aktiv", callback_data="pick")]])


def _admin(update: Update) -> bool:
    return not config.ADMIN_IDS or str(update.effective_user.id) in config.ADMIN_IDS


async def _only_admin(update: Update) -> bool:
    """Admin bo'lmasa xabar beradi va False qaytaradi."""
    if _admin(update):
        return True
    await update.effective_message.reply_text("🔒 Bu bo'lim faqat bot egasi uchun.")
    return False


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    store.add_subscriber(update.effective_chat.id, u.username or u.first_name or "")
    await update.message.reply_text(
        f"Assalomu alaykum, {u.first_name or ''}! Siz signallarga obuna bo'ldingiz.\n\n"
        "Pastdagi tugmalardan foydalaning 👇",
        reply_markup=MENU,
    )


async def cmd_stop(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    store.remove_subscriber(update.effective_chat.id)
    await update.message.reply_text("Obuna bekor qilindi. Qayta yoqish: /start")


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP, parse_mode=ParseMode.MARKDOWN, reply_markup=MENU)


async def cmd_signal(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        await update.message.reply_text(
            "Qaysi aktivni tahlil qilay? Tanlang yoki nomini yozing (masalan `DOGE/USDT`, `GOOGL`):",
            parse_mode=ParseMode.MARKDOWN, reply_markup=symbol_picker())
        return
    sym = ctx.args[0].upper()
    m = await update.message.reply_text(f"⏳ `{sym}` tahlil qilinmoqda...", parse_mode=ParseMode.MARKDOWN)
    await _analyze_into(m, sym)


async def _analyze_into(m, sym: str):
    """Aktivni tahlil qilib, natijani berilgan xabarga yozadi (tugmalar bilan)."""
    try:
        sig = await asyncio.to_thread(signals.analyze, sym)
        store.save_signal(sig)
        text, kb = sig.text(), signal_actions(sym)
        try:
            await m.edit_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=kb)
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return  # "Yangilash" bosildi, lekin natija o'zgarmagan
            await m.edit_text(text, reply_markup=kb)
    except Exception as e:  # noqa: BLE001
        await m.edit_text(f"❌ Xato: {e}", reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("⬅️ Boshqa aktiv", callback_data="pick")]]))


async def on_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Xabar ostidagi tugmalar: aktiv tanlash, yangilash, yangiliklar mavzusi."""
    q = update.callback_query
    d = q.data or ""
    await q.answer()
    if d == "pick":
        await q.edit_message_text("Qaysi aktivni tahlil qilay?", reply_markup=symbol_picker())
    elif d.startswith("sig:"):
        sym = d[4:]
        try:
            await q.edit_message_text(f"⏳ {sym} tahlil qilinmoqda...")
        except BadRequest:
            pass
        await _analyze_into(q.message, sym)
    elif d == "aipick":
        await q.edit_message_text("🤖 Qaysi aktivni AI tahlil qilsin?", reply_markup=symbol_picker("ai"))
    elif d.startswith("ai:"):
        await _ai_analyze(q.message, d[3:], update)
    elif d.startswith("stats:"):
        text = await asyncio.to_thread(perf.summary_text, int(d[6:]))
        await _say(q.message, text, _stats_kb(), edit=True)
    elif d.startswith("miya:"):
        await _miya_do(q.message, update, d[5:])
    elif d == "bt":
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Qayta sinash", callback_data="bt:run")]]) if _admin(update) else None
        await _say(q.message, strategies.report_text(), kb)
    elif d == "bt:run":
        if not await _only_admin(update):
            return
        m = await q.message.reply_text("🧪 Strategiyalar tarixiy ma'lumotda qayta sinalmoqda (1-2 daqiqa)...")
        await asyncio.to_thread(strategies.run_all)
        await _say(m, strategies.report_text(), edit=True)
    elif d.startswith("adel:"):
        ok = await asyncio.to_thread(alerts.delete_alert, update.effective_chat.id, int(d[5:]))
        await q.message.reply_text("🗑 Ogohlantirish o'chirildi." if ok else "Topilmadi.",
                                   reply_markup=_alerts_kb(update.effective_chat.id))
    elif d == "alert:add":
        _await(ctx, "alert")
        await q.message.reply_text("Aktiv va narxni yozing, masalan: BTC 90000")
    elif d == "port:add":
        _await(ctx, "port")
        await q.message.reply_text("Aktiv, miqdor va o'rtacha xarid narxini yozing, masalan:\nBTC 0.05 60000\nAAPL 10 180")
    elif d == "port:show":
        await _show_port(q.message, update.effective_chat.id, edit=True)
    elif d == "port:ai":
        await _port_ai(q.message, update.effective_chat.id, update)
    elif d.startswith("gnews:"):
        await _send_digest(q.message, d[6:])
    elif d == "ideas":
        await _send_ideas(q.message, update)
    elif d.startswith("news:"):
        await _send_news(q.message, d[5:])
    elif d.startswith("dxai:"):
        _, chain, address = d.split(":", 2)
        await _dex_ai(q.message, chain, address, update)
    elif d.startswith("dx:"):
        _, chain, address = d.split(":", 2)
        await _dex_token(q.message, chain, address, edit=True)
    elif d == "dex:trend":
        await _dex_trend(q.message)
    elif d in ("dex:pos", "dex:trades", "dex:cfg"):
        if not await _only_admin(update):
            return
        await {"dex:pos": _dex_positions, "dex:trades": _dex_trades, "dex:cfg": _dex_config}[d](q.message)


async def _send_news(message, query: str):
    items = await asyncio.to_thread(investors.news, query, 6)
    if not items:
        await message.reply_text("Yangilik topilmadi.")
        return
    lines = "\n\n".join(f"• [{i['title'][:110]}]({i['link']})" for i in items)
    try:
        await message.reply_text(f"*{query}* bo'yicha yangiliklar:\n\n" + lines,
                                 parse_mode=ParseMode.MARKDOWN, disable_web_page_preview=True)
    except BadRequest:  # sarlavhada Markdown'ni buzadigan belgi bo'lsa
        plain = "\n\n".join(f"• {i['title'][:110]}\n{i['link']}" for i in items)
        await message.reply_text(f"{query} bo'yicha yangiliklar:\n\n" + plain,
                                 disable_web_page_preview=True)


async def _send_digest(message, topic: str):
    m = await message.reply_text("⏳ Dunyo yangiliklari yig'ilmoqda" + (" va o'zbekchaga o'girilmoqda..." if ai.enabled() else "..."))
    try:
        if ai.enabled():
            text = await asyncio.to_thread(ai.news_digest, topic)
            await m.edit_text(f"📰 {research.TOPIC_NAMES.get(topic, topic)} — dunyo yangiliklari\n\n{text}"[:4000],
                              disable_web_page_preview=True)
        else:
            items = await asyncio.to_thread(research.headlines, topic, 8)
            await m.edit_text(research.plain_news_text(topic, items)[:4000] if items else "Yangilik topilmadi.",
                              disable_web_page_preview=True)
    except Exception as e:  # noqa: BLE001
        await m.edit_text(f"❌ Yangiliklar xatosi: {e}")


async def cmd_global(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = await update.effective_message.reply_text("⏳ Global bozor ma'lumotlari yuklanmoqda (DefiLlama, CoinGecko, GeckoTerminal)...")
    text = await asyncio.to_thread(research.global_text)
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("💡 AI investitsiya g'oyalari", callback_data="ideas")],
                               [InlineKeyboardButton("🦎 DEX trend (filtr bilan)", callback_data="dex:trend")]])
    await _say(m, text, kb, edit=True)


async def _send_ideas(message, update: Update):
    if not await _ai_allowed(update):
        return
    m = await message.reply_text("💡 AI global bozor, yangiliklar va signallarni tahlil qilmoqda (30-60 soniya)...")
    try:
        text = await asyncio.to_thread(ai.invest_ideas)
        await m.edit_text(f"💡 Investitsiya va savdo g'oyalari\n\n{text}\n\n"
                          "ℹ️ Bu moliyaviy maslahat emas. Faqat yo'qotishga tayyor pulni tikib, stop-loss qo'ying."[:4000])
    except Exception as e:  # noqa: BLE001
        await m.edit_text(f"❌ AI xatosi: {e}")


async def cmd_ideas(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await _send_ideas(update.effective_message, update)


async def cmd_report(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await _ai_allowed(update):
        return
    m = await update.effective_message.reply_text("☀️ Hisobot tayyorlanmoqda (30-60 soniya)...")
    try:
        text = await asyncio.to_thread(ai.daily_report)
        await m.edit_text(f"☀️ Investor hisoboti\n\n{text}"[:4000])
    except Exception as e:  # noqa: BLE001
        await m.edit_text(f"❌ AI xatosi: {e}")


async def cmd_scan(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = await update.message.reply_text(
        "⏳ Barcha aktivlar tekshirilmoqda (kripto + aksiya + forex, bir daqiqagacha)...")
    try:
        res = await engine.scan_once(force_notify=False, full=True)
        act = [s for s in res if s.action != "HOLD"]
        if not act:
            by = {}
            for s in res:
                by[s.kind] = by.get(s.kind, 0) + 1
            detail = ", ".join(f"{v} {k}" for k, v in sorted(by.items()))
            await m.edit_text(
                f"Tekshirildi: {len(res)} ta aktiv ({detail}). Hozircha aniq signal yo'q — "
                "barchasi HOLD holatida.")
            return
        txt = "\n\n".join(s.text() for s in act[:8])
        await m.edit_text(txt, parse_mode=ParseMode.MARKDOWN)
    except Exception as e:  # noqa: BLE001
        await m.edit_text(f"❌ Xato: {e}")


async def cmd_top(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    rows = store.recent_signals(15)
    rows = [r for r in rows if r["action"] != "HOLD"][:8]
    if not rows:
        await update.message.reply_text("Hali signal yo'q. «🔍 Skaner» tugmasini bosing.")
        return
    lines = [
        f"{'🟢' if r['action']=='BUY' else '🔴'} `{r['symbol']}` {r['action']} — "
        f"{r['price']:g} ({r['confidence']}%)"
        for r in rows
    ]
    await update.message.reply_text("*Oxirgi signallar*\n" + "\n".join(lines),
                                    parse_mode=ParseMode.MARKDOWN)


async def cmd_watch(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        await update.message.reply_text("Foydalanish: `/watch SOL/USDT`", parse_mode=ParseMode.MARKDOWN)
        return
    s = ctx.args[0].upper()
    store.add_watch(s)
    await update.message.reply_text(f"✅ `{s}` kuzatuvga qo'shildi", parse_mode=ParseMode.MARKDOWN)


async def cmd_unwatch(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        return
    s = ctx.args[0].upper()
    store.remove_watch(s)
    await update.message.reply_text(f"🗑 `{s}` olib tashlandi", parse_mode=ParseMode.MARKDOWN)


async def cmd_list(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    txt = (
        "*Kripto:* " + ", ".join(config.CRYPTO_SYMBOLS) +
        "\n*Aksiya:* " + ", ".join(config.STOCK_SYMBOLS) +
        "\n*Forex/Metall:* " + ", ".join(config.FOREX_SYMBOLS) +
        "\n*Qo'shimcha:* " + (", ".join(store.watchlist()) or "—")
    )
    await update.message.reply_text(txt, parse_mode=ParseMode.MARKDOWN)


async def cmd_news(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        kb = InlineKeyboardMarkup(_rows(
            [InlineKeyboardButton(t, callback_data=f"gnews:{q}") for t, q in NEWS_TOPICS], 2))
        note = ("Dunyo nashrlari (Cointelegraph, CoinDesk, CNBC, MarketWatch, Google News va b.) — "
                + ("AI o'zbekchaga o'girib, bozorga ta'sirini aytadi." if ai.enabled() else "inglizcha sarlavhalar."))
        await update.message.reply_text(f"📰 Qaysi mavzu bo'yicha yangiliklar kerak?\n\n{note}", reply_markup=kb)
        return
    await _send_news(update.message, " ".join(ctx.args))


async def cmd_investors(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = await update.message.reply_text("⏳ SEC 13F hisobotlari yuklanmoqda...")
    funds = await asyncio.to_thread(investors.all_funds)
    if not funds:
        await m.edit_text("Ma'lumot olinmadi.")
        return
    parts = []
    for f in funds[:6]:
        top = ", ".join(f"{h['name'][:18]} ({h['pct']}%)" for h in f["top"][:5])
        parts.append(f"*{f['fund']}*\n_{f['filed']}_ · {f['positions']} pozitsiya\n{top}")
    await m.edit_text("\n\n".join(parts), parse_mode=ParseMode.MARKDOWN)


async def cmd_balance(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await _only_admin(update):
        return
    try:
        b = await asyncio.to_thread(trader.balance)
        assets = ", ".join(f"{k}: {v:g}" for k, v in list(b["assets"].items())[:10]) or "—"
        await update.message.reply_text(
            f"*{config.EXCHANGE.capitalize()} balans* ({trader.mode()})\n{b['quote']} bo'sh: `{b['free']:g}`\n{assets}",
            parse_mode=ParseMode.MARKDOWN)
    except Exception as e:  # noqa: BLE001
        await update.message.reply_text(f"❌ {e}")


async def cmd_positions(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await _only_admin(update):
        return
    pos = trader.positions()
    if not pos:
        await update.message.reply_text("Ochiq pozitsiya yo'q.")
        return
    lines = []
    for s, p in pos.items():
        cur = await asyncio.to_thread(data.last_price, s)
        pnl = (cur - p["entry"]) * p["amount"] if cur else 0
        lines.append(f"`{s}` {p['amount']:g} @ {p['entry']:g} → {cur or '?'} | PnL `{pnl:+.2f}`")
    await update.message.reply_text("*Ochiq pozitsiyalar*\n" + "\n".join(lines),
                                    parse_mode=ParseMode.MARKDOWN)


async def cmd_trades(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not await _only_admin(update):
        return
    rows = store.recent_trades(10)
    if not rows:
        await update.message.reply_text("Savdolar yo'q.")
        return
    lines = [f"{'🟢' if t['side']=='buy' else '🔴'} `{t['symbol']}` {t['side']} "
             f"{t['amount']:g} @ {t['price']:g} ({t['mode']})" for t in rows]
    await update.message.reply_text("*Oxirgi savdolar*\n" + "\n".join(lines),
                                    parse_mode=ParseMode.MARKDOWN)


async def cmd_mode(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = trader.mode()
    warn = "\n\n⚠️ *DIQQAT: real pul bilan savdo yoqilgan!*" if m == "LIVE" else ""
    await update.message.reply_text(
        f"Birja: *{config.EXCHANGE}*\nAvto-savdo rejimi: *{m}*\nSumma: `{config.TRADE_AMOUNT_USDT}` USDT / savdo\n"
        f"TP `{config.TAKE_PROFIT_PCT}%` · SL `{config.STOP_LOSS_PCT}%` · "
        f"max {config.MAX_OPEN_POSITIONS} pozitsiya\n"
        f"Bugungi PnL: `{trader.daily_pnl():+.2f}` USDT (limit -{config.DAILY_LOSS_LIMIT_USDT:g}){warn}",
        parse_mode=ParseMode.MARKDOWN)


# ---------------- DEX (DexScreener) ----------------

async def _say(message, text: str, kb=None, edit: bool = False):
    """Markdown bilan yuboradi; belgilar buzsa — oddiy matn."""
    send = message.edit_text if edit else message.reply_text
    try:
        await send(text, parse_mode=ParseMode.MARKDOWN, reply_markup=kb, disable_web_page_preview=True)
    except BadRequest as e:
        if "not modified" in str(e).lower():
            return
        await send(text.replace("*", "").replace("`", ""), reply_markup=kb, disable_web_page_preview=True)


def _dex_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔥 Trenddagi tangalar", callback_data="dex:trend")],
        [InlineKeyboardButton("💼 DEX pozitsiyalar", callback_data="dex:pos"),
         InlineKeyboardButton("📜 DEX savdolar", callback_data="dex:trades")],
        [InlineKeyboardButton("⚙️ Filtr va rejim", callback_data="dex:cfg")],
    ])


def _dx_button(t: dict, label: str, kind: str = "dx") -> InlineKeyboardButton | None:
    data_ = f"{kind}:{t['chain']}:{t['address']}"
    return InlineKeyboardButton(label, callback_data=data_) if len(data_.encode()) <= 64 else None


async def cmd_dex(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not ctx.args:
        await _say(msg, "*DEX tangalar* (DexScreener)\n\n"
                        "Tangani tekshirish uchun nomini yoki kontrakt manzilini yozing, masalan:\n"
                        "`/dex PEPE` yoki manzilni shunchaki yuboring.\n\n"
                        "Har bir tanga firibgarlik filtridan o'tkaziladi. Filtr kafolat emas.",
                   _dex_menu())
        return
    q = " ".join(ctx.args)
    m = await msg.reply_text("⏳ DexScreener'dan qidirilmoqda...")
    try:
        pairs = await asyncio.to_thread(dex.lookup, q)
    except Exception as e:  # noqa: BLE001
        await m.edit_text(f"❌ DexScreener xatosi: {e}")
        return
    if not pairs:
        await m.edit_text("Hech narsa topilmadi. Nomni yoki manzilni tekshirib ko'ring.")
        return
    if dex.is_address(q) or len(pairs) == 1:
        t = await asyncio.to_thread(dex.evaluate, pairs[0])
        await _dex_show(m, t, edit=True)
        return
    # Bir xil nomli tangalar ko'p bo'ladi (soxta nusxalar) — foydalanuvchi o'zi tanlaydi
    rows = []
    for p in pairs[:6]:
        t = dex.summarize(p)
        b = _dx_button(t, f"{t['symbol']} · {t['chain']} · likv. {dex._money(t['liq'])}")
        if b:
            rows.append([b])
    await _say(m, f"*{len(pairs)} ta tanga topildi.* Bir xil nomli soxta nusxalar ko'p bo'ladi — "
                  "likvidligi eng kattasi odatda asl tanga. Tanlang:",
               InlineKeyboardMarkup(rows), edit=True)


async def _dex_show(message, t: dict, edit: bool = False):
    row = [InlineKeyboardButton("📈 DexScreener", url=t["url"])] if t.get("url") else []
    b = _dx_button(t, "🔄 Yangilash")
    if b:
        row.insert(0, b)
    rows = [row] if row else []
    b = _dx_button(t, "🤖 AI tahlil", "dxai")
    if b:
        rows.append([b])
    await _say(message, dex.report(t), InlineKeyboardMarkup(rows) if rows else None, edit=edit)


async def _dex_ai(message, chain: str, address: str, update: Update):
    if not await _ai_allowed(update):
        return
    m = await message.reply_text("🤖 AI tangani tahlil qilmoqda (xavfsizlik + savdo + yangiliklar)...")
    try:
        t = await asyncio.to_thread(dex.check_token, chain, address)
        if not t:
            await m.edit_text("Bu tanga bo'yicha ma'lumot topilmadi.")
            return
        text = await asyncio.to_thread(ai.analyze_dex, t)
        kb = [[b] for b in [_dx_button(t, "🦎 Filtr natijasi")] if b]
        if t.get("url"):
            kb.append([InlineKeyboardButton("📈 DexScreener", url=t["url"])])
        await m.edit_text(f"🤖 AI tahlil — {t['symbol']} ({t['chain']})\n\n{text}\n\n"
                          "ℹ️ Bu moliyaviy maslahat emas. DEX tangalari juda xavfli."[:4000],
                          reply_markup=InlineKeyboardMarkup(kb) if kb else None)
    except Exception as e:  # noqa: BLE001
        await m.edit_text(f"❌ AI tahlil xatosi: {e}")


async def _dex_token(message, chain: str, address: str, edit: bool = False):
    try:
        t = await asyncio.to_thread(dex.check_token, chain, address)
    except Exception as e:  # noqa: BLE001
        await message.reply_text(f"❌ DexScreener xatosi: {e}")
        return
    if not t:
        await message.reply_text("Bu tanga bo'yicha ma'lumot topilmadi.")
        return
    await _dex_show(message, t, edit=edit)


async def _dex_trend(message):
    m = await message.reply_text("⏳ Trenddagi tangalar filtrdan o'tkazilmoqda (bir daqiqagacha)...")
    try:
        found = await asyncio.to_thread(dex.scan_trending)
    except Exception as e:  # noqa: BLE001
        await m.edit_text(f"❌ DexScreener xatosi: {e}")
        return
    ok = [t for t in found if t["verdict"] == "ok"]
    warn = [t for t in found if t["verdict"] == "warn"]
    bad = len(found) - len(ok) - len(warn)
    lines = [f"*DEX trend*: {len(found)} ta tanga tekshirildi",
             f"✅ {len(ok)} ta filtrdan o'tdi · ⚠️ {len(warn)} ta shubhali · ⛔ {bad} ta xavfli (ko'rsatilmaydi)", ""]
    rows = []
    for t in (ok + warn)[:8]:
        icon = "✅" if t["verdict"] == "ok" else "⚠️"
        lines.append(f"{icon} *{t['symbol']}* ({t['chain']}) — 24s {t['chg24']:+.0f}%, "
                     f"likv. {dex._money(t['liq'])}, baho {t['score']}")
        b = _dx_button(t, f"{icon} {t['symbol']} ({t['chain']})")
        if b:
            rows.append(b)
    if not ok and not warn:
        lines.append("Hozir filtrdan o'tgan tanga yo'q. Bu normal — trenddagi tangalarning ko'pi xavfli.")
    await _say(m, "\n".join(lines), InlineKeyboardMarkup(_rows(rows, 2)) if rows else None, edit=True)


async def _dex_positions(message):
    pos = dex.positions()
    st = dex.stats()
    head = (f"*DEX qog'oz savdo* ({st['mode']})\nBalans: `${st['balance']:.2f}` · "
            f"Jami PnL: `{st['pnl']:+.2f}$` · Bugun: `{st['pnl_today']:+.2f}$`\n"
            f"Yopilgan: {st['closed']} ta ({st['wins']} tasi foydali)\n")
    if not pos:
        await _say(message, head + "\nOchiq pozitsiya yo'q.")
        return
    lines = []
    for p in pos:
        lines.append(f"`{p['symbol']}` ({p['chain']}) ${p['cost']:g} @ {p['entry']:.8g} · "
                     f"TP {p['tp']:.8g} · SL {p['sl']:.8g}")
    await _say(message, head + "\n*Ochiq pozitsiyalar*\n" + "\n".join(lines))


async def _dex_trades(message):
    rows = dex.trades(12)
    if not rows:
        await message.reply_text("DEX savdolari hali yo'q.")
        return
    lines = []
    for t in rows:
        if t["side"] == "buy":
            lines.append(f"🟢 `{t['symbol']}` xarid ${t['cost']:g}")
        else:
            lines.append(f"{'✅' if (t['pnl'] or 0) >= 0 else '🔴'} `{t['symbol']}` sotuv — "
                         f"PnL {t['pnl'] or 0:+.2f}$ ({t['note']})")
    await _say(message, "*DEX savdolar (qog'oz)*\n" + "\n".join(lines))


async def _dex_config(message):
    c = config
    alerts = "yoqiq" if c.DEX_ALERTS else "o'chiq"
    await _say(message,
               f"*DEX sozlamalari*\nXabarlar: *{alerts}* · "
               f"Avto-savdo: *{dex.mode()}*\nTarmoqlar: {', '.join(c.DEX_CHAINS)}\n\n"
               f"*Filtr*\nLikvidlik ≥ ${c.DEX_MIN_LIQUIDITY:,.0f}\nHajm 24s ≥ ${c.DEX_MIN_VOLUME:,.0f}\n"
               f"Yoshi ≥ {c.DEX_MIN_AGE_H:g} soat\nXavfsizlik bahosi ≥ {c.DEX_MIN_SCORE:g}\n"
               "Kontrakt: honeypot, soliq, yashirin egasi, mint (GoPlus / RugCheck)\n\n"
               f"*Savdo (qog'oz)*\n${c.DEX_TRADE_USDT:g} / savdo · max {c.DEX_MAX_POSITIONS} pozitsiya\n"
               f"TP +{c.DEX_TP_PCT:g}% · SL -{c.DEX_SL_PCT:g}% · muddat {c.DEX_MAX_HOLD_H:g} soat\n"
               f"Kunlik zarar limiti ${c.DEX_DAILY_LOSS_LIMIT:g}")


async def cmd_market(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = await update.message.reply_text("⏳ Bozor holati yuklanmoqda...")
    text = await asyncio.to_thread(market.summary_text)
    await _say(m, text, edit=True)


AI_SETUP = ("🤖 AI hali ulanmagan.\n\n"
            "1) console.anthropic.com saytida API kalit oling (Billing'da kredit bo'lishi kerak — "
            "Claude Pro obunasi API'ni o'z ichiga olmaydi)\n"
            "2) Railway → web → Variables → ANTHROPIC_API_KEY = kalitingiz\n"
            "Yoki/va Google Gemini: aistudio.google.com → Get API key → GEMINI_API_KEY\n"
            "Bot o'zi qayta ishga tushadi va AI yoqiladi.\n\n"
            "⚠️ Kalitni hech kimga (chatga ham) yubormang.")


async def _ai_allowed(update: Update) -> bool:
    msg = update.effective_message
    if not ai.enabled():
        await msg.reply_text(AI_SETUP)
        return False
    if config.AI_ADMIN_ONLY and not _admin(update):
        await msg.reply_text("🔒 AI maslahatchi faqat bot egasi uchun.")
        return False
    return True


async def _ai_analyze(message, sym: str, update: Update):
    if not await _ai_allowed(update):
        return
    m = await message.reply_text(f"🤖 {sym} — AI tahlil qilmoqda (texnik + bozor + yangiliklar)...")
    try:
        sig = await asyncio.to_thread(signals.analyze, sym)
        text = await asyncio.to_thread(ai.analyze_signal, sig)
        await m.edit_text(f"🤖 AI tahlil — {sym}\n\n{text}\n\nℹ️ Bu moliyaviy maslahat emas."[:4000],
                          reply_markup=InlineKeyboardMarkup([[
                              InlineKeyboardButton("📊 Texnik signal", callback_data=f"sig:{sym}"),
                              InlineKeyboardButton("⬅️ Boshqa aktiv", callback_data="aipick")]]))
    except Exception as e:  # noqa: BLE001
        await m.edit_text(f"❌ AI tahlil xatosi: {e}")


async def _ai_ask(update: Update, question: str):
    if not await _ai_allowed(update):
        return
    m = await update.effective_message.reply_text("🤖 O'ylayapman...")
    try:
        text = await asyncio.to_thread(ai.ask, question)
        await m.edit_text(text[:4000] or "Javob bo'sh keldi.")
    except Exception as e:  # noqa: BLE001
        await m.edit_text(f"❌ AI xatosi: {e}")


async def cmd_ai(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    arg = " ".join(ctx.args or []).strip()
    if not arg:
        if not await _ai_allowed(update):
            return
        await update.effective_message.reply_text(
            "🤖 AI maslahatchi (Claude)\n\nAktivni tanlang — AI texnik ko'rsatkichlar, bozor kayfiyati va "
            "so'nggi yangiliklarni birga tahlil qiladi.\n\nYoki istalgan savolingizni oddiy matn qilib "
            "yozing (masalan: \"Bugun BTC olsam bo'ladimi?\").\n\n"
            f"Holat: {ai.status()}\nAvto-savdo AI tekshiruvi: {'yoqilgan' if config.AI_TRADE_FILTER else 'o‘chiq'}",
            reply_markup=symbol_picker("ai"))
    elif _SYMBOL_RE.match(arg):
        await _ai_analyze(update.effective_message, arg.upper(), update)
    else:
        await _ai_ask(update, arg)


# ---------------- Statistika, taqvim, kitlar ----------------

async def cmd_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = await update.effective_message.reply_text("⏳ Signallar natijalari hisoblanmoqda...")
    try:
        await asyncio.to_thread(perf.evaluate_pending)
        text = await asyncio.to_thread(perf.summary_text, 30)
    except Exception as e:  # noqa: BLE001
        text = f"❌ Statistika xatosi: {e}"
    await _say(m, text, _stats_kb(), edit=True)


def _stats_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("7 kun", callback_data="stats:7"),
                                  InlineKeyboardButton("30 kun", callback_data="stats:30"),
                                  InlineKeyboardButton("90 kun", callback_data="stats:90")],
                                 [InlineKeyboardButton("🧪 Strategiya testi", callback_data="bt")]])


async def cmd_backtest(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if ctx.args and ctx.args[0].lower() in ("run", "yangila") and _admin(update):
        m = await msg.reply_text("🧪 Strategiyalar tarixiy ma'lumotda qayta sinalmoqda (1-2 daqiqa)...")
        await asyncio.to_thread(strategies.run_all)
        await _say(m, strategies.report_text(), edit=True)
        return
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Qayta sinash", callback_data="bt:run")]]) if _admin(update) else None
    await _say(msg, strategies.report_text(), kb)


async def cmd_calendar(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = await update.effective_message.reply_text("⏳ Iqtisodiy taqvim yuklanmoqda...")
    text = await asyncio.to_thread(econ.week_text)
    pause = await asyncio.to_thread(econ.pause_reason)
    if pause:
        text = f"⏸ *Hozir avto-savdo pauzada:* {pause}\n\n" + text
    await _say(m, text, edit=True)


async def cmd_whales(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = await update.effective_message.reply_text("⏳ Kitlar va futures ma'lumotlari yuklanmoqda (Binance)...")
    if ctx.args:
        sym = alerts.norm_symbol(ctx.args[0])
        await asyncio.to_thread(flows.collect, sym)
        text = await asyncio.to_thread(flows.symbol_text, sym)
    else:
        text = await asyncio.to_thread(flows.overview_text)
    await _say(m, text, edit=True)


# ---------------- Narx ogohlantirishlari ----------------

def _await(ctx, what: str | None):
    ud = getattr(ctx, "user_data", None)
    if ud is not None:
        if what:
            ud["await"] = what
        else:
            ud.pop("await", None)


def _alerts_kb(chat_id) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(f"❌ {a['symbol']} {'≥' if a['op'] == '>=' else '≤'} {a['price']:g}",
                                  callback_data=f"adel:{a['id']}")] for a in alerts.list_alerts(chat_id)[:15]]
    rows.append([InlineKeyboardButton("➕ Yangi ogohlantirish", callback_data="alert:add")])
    return InlineKeyboardMarkup(rows)


async def _add_alert(message, chat_id, text: str) -> bool:
    parsed = alerts.parse_alert(text)
    if not parsed:
        return False
    sym, price = parsed
    try:
        a = await asyncio.to_thread(alerts.add_alert, chat_id, sym, price)
    except Exception as e:  # noqa: BLE001
        await message.reply_text(f"❌ {e}")
        return True
    arrow = "ko'tarilib" if a["op"] == ">=" else "tushib"
    await message.reply_text(f"🔔 Tayyor! `{sym}` narxi {arrow} `{price:g}` ga yetganda xabar beraman.\n"
                             f"Hozirgi narx: `{a['current']:g}`", parse_mode=ParseMode.MARKDOWN,
                             reply_markup=_alerts_kb(chat_id))
    return True


async def cmd_alert(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat_id = update.effective_message, update.effective_chat.id
    if ctx.args:
        if not await _add_alert(msg, chat_id, " ".join(ctx.args)):
            await msg.reply_text("Format: /alert BTC 90000  (yoki ETH 3.5k)")
        return
    _await(ctx, "alert")
    n = len(alerts.list_alerts(chat_id))
    await msg.reply_text(
        "🔔 *Narx ogohlantirishi*\n\nAktiv va narxni yozing, masalan:\n`BTC 90000`\n`ETH 3.5k`\n`SOL 150`\n`AAPL 250`\n\n"
        "Narx hozirgidan yuqori bo'lsa — ko'tarilganda, past bo'lsa — tushganda xabar keladi."
        + (f"\n\nSizda {n} ta faol ogohlantirish bor (o'chirish uchun bosing):" if n else ""),
        parse_mode=ParseMode.MARKDOWN, reply_markup=_alerts_kb(chat_id) if n else None)


# ---------------- Portfel ----------------

def _port_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("➕ Aktiv qo'shish", callback_data="port:add"),
                                  InlineKeyboardButton("🔄 Yangilash", callback_data="port:show")],
                                 [InlineKeyboardButton("🤖 AI portfel tahlili", callback_data="port:ai")]])


async def _show_port(message, chat_id, edit: bool = False):
    text = await asyncio.to_thread(alerts.portfolio_text, chat_id)
    await _say(message, text, _port_kb(), edit=edit)


async def cmd_port(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg, chat_id = update.effective_message, update.effective_chat.id
    args = ctx.args or []
    if args and args[0].lower() in ("del", "o'chir", "ochir", "remove") and len(args) > 1:
        sym = alerts.norm_symbol(args[1])
        ok = await asyncio.to_thread(alerts.remove_holding, chat_id, sym)
        await msg.reply_text(f"{'🗑 O‘chirildi' if ok else 'Topilmadi'}: {sym}")
        return
    if args:
        await _add_holding(msg, chat_id, " ".join(args))
        return
    m = await msg.reply_text("⏳ Portfel hisoblanmoqda...")
    await _show_port(m, chat_id, edit=True)


async def _add_holding(message, chat_id, text: str) -> bool:
    parsed = alerts.parse_holding(text)
    if not parsed:
        await message.reply_text("Format: `BTC 0.05 60000` (aktiv, miqdor, o'rtacha narx) yoki `AAPL 10`",
                                 parse_mode=ParseMode.MARKDOWN)
        return False
    sym, amt, price = parsed
    try:
        h = await asyncio.to_thread(alerts.add_holding, chat_id, sym, amt, price)
    except Exception as e:  # noqa: BLE001
        await message.reply_text(f"❌ {e}")
        return True
    await message.reply_text(f"✅ Portfelga qo'shildi: {sym} — jami {h['amount']:g}, o'rtacha narx {h['avg']:g}")
    m = await message.reply_text("⏳ Portfel hisoblanmoqda...")
    await _show_port(m, chat_id, edit=True)
    return True


async def _port_ai(message, chat_id, update: Update):
    if not await _ai_allowed(update):
        return
    m = await message.reply_text("🤖 AI portfelingizni tahlil qilmoqda (30-60 soniya)...")
    try:
        text = await asyncio.to_thread(ai.portfolio_review, chat_id)
        await m.edit_text(f"🤖 Portfel tahlili\n\n{text}\n\nℹ️ Bu moliyaviy maslahat emas."[:4000])
    except Exception as e:  # noqa: BLE001
        await m.edit_text(f"❌ AI xatosi: {e}")


async def cmd_google(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = " ".join(ctx.args or []).strip()
    if not ai.gemini_enabled():
        await update.effective_message.reply_text(
            "🔎 Gemini ulanmagan.\naistudio.google.com → Get API key → Railway Variables'ga GEMINI_API_KEY qo'shing.")
        return
    if config.AI_ADMIN_ONLY and not _admin(update):
        await update.effective_message.reply_text("🔒 Faqat bot egasi uchun.")
        return
    if not q:
        await update.effective_message.reply_text("Format: /google Bugun bitcoin nega tushdi?")
        return
    m = await update.effective_message.reply_text("🔎 Google'da qidirilmoqda (Gemini)...")
    try:
        text = await asyncio.to_thread(ai.gemini, q, 900, ai.SYSTEM, True)
        await m.edit_text(f"🔎 Gemini + Google\n\n{text}"[:4000], disable_web_page_preview=True)
    except Exception as e:  # noqa: BLE001
        await m.edit_text(f"❌ {e}")


_SYMBOL_RE = re.compile(r"^[A-Za-z0-9]{2,10}(/[A-Za-z]{3,5})?$")


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Pastki menyu tugmalari va oddiy matn (aktiv nomi) uchun."""
    text = (update.message.text or "").strip()
    routes = {
        B_SIGNAL: cmd_signal, B_SCAN: cmd_scan, B_TOP: cmd_top, B_NEWS: cmd_news,
        B_POS: cmd_positions, B_TRADES: cmd_trades, B_BAL: cmd_balance, B_MODE: cmd_mode,
        B_INV: cmd_investors, B_HELP: cmd_help, B_DEX: cmd_dex, B_MARKET: cmd_market, B_AI: cmd_ai,
        B_GLOBAL: cmd_global, B_IDEAS: cmd_ideas, B_STATS: cmd_stats, B_CAL: cmd_calendar,
        B_WHALE: cmd_whales, B_ALERT: cmd_alert, B_PORT: cmd_port, B_BRAIN: cmd_miya, B_TODAY: cmd_bugun,
    }
    fn = routes.get(text)
    ud = getattr(ctx, "user_data", None) or {}
    waiting = ud.get("await")
    if fn:
        _await(ctx, None)
        ctx.args = []
        await fn(update, ctx)
    elif waiting == "alert" and alerts.parse_alert(text):
        _await(ctx, None)
        await _add_alert(update.message, update.effective_chat.id, text)
    elif waiting == "port" and alerts.parse_holding(text):
        _await(ctx, None)
        await _add_holding(update.message, update.effective_chat.id, text)
    elif dex.is_address(text):
        ctx.args = [text]
        await cmd_dex(update, ctx)
    elif _SYMBOL_RE.match(text):
        ctx.args = [text]
        await cmd_signal(update, ctx)
    elif ai.enabled() and len(text) > 3 and (_admin(update) or not config.AI_ADMIN_ONLY):
        await _ai_ask(update, text)   # oddiy savol — AI javob beradi
    else:
        await update.message.reply_text("Pastdagi tugmalardan birini tanlang 👇", reply_markup=MENU)


async def cmd_bugun(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Bugungi signallar: ✅/❌, 10$ risk bilan hisob, DEX va kunlik stop."""
    import daily
    m = await update.message.reply_text("⏳ Bugungi signallar tekshirilmoqda...")
    text = await asyncio.to_thread(daily.board_text)
    await m.edit_text(text[:3900], disable_web_page_preview=True)


def _miya_kb(update: Update):
    import brain
    if not _admin(update):
        return None
    rows = [[InlineKeyboardButton("🔄 Hozir o'rgansin", callback_data="miya:run")]]
    if brain.paused():
        rows.append([InlineKeyboardButton("▶️ DEX xaridni qayta yoqish", callback_data="miya:resume")])
    return InlineKeyboardMarkup(rows)


async def cmd_miya(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Miya: o'rganilgan qoidalar, tajribalar, signal filtri, himoya. /miya yangila | /miya davom."""
    import brain
    args = getattr(ctx, "args", None) or []
    sub = args[0].lower() if args else ""
    if sub.startswith(("yangi", "davom")):
        await _miya_do(update.effective_message, update, "run" if sub.startswith("yangi") else "resume")
        return
    await update.message.reply_text(brain.status_text(), reply_markup=_miya_kb(update),
                                    disable_web_page_preview=True)


async def _miya_do(msg, update: Update, action: str):
    import brain
    if not await _only_admin(update):
        return
    if action == "resume":
        await msg.reply_text(brain.resume())
        return
    m = await msg.reply_text("⏳ Miya o'rganyapti (1-3 daqiqa)...")
    text = await asyncio.to_thread(brain.run_now)
    await m.edit_text(text[:3900])


def build_app() -> Application:
    app = Application.builder().token(config.TELEGRAM_TOKEN).build()
    handlers = {
        "start": cmd_start, "help": cmd_help, "stop": cmd_stop, "signal": cmd_signal,
        "scan": cmd_scan, "top": cmd_top, "watch": cmd_watch, "unwatch": cmd_unwatch,
        "list": cmd_list, "news": cmd_news, "investors": cmd_investors,
        "balance": cmd_balance, "positions": cmd_positions, "trades": cmd_trades,
        "mode": cmd_mode, "dex": cmd_dex, "market": cmd_market, "ai": cmd_ai,
        "global": cmd_global, "ideas": cmd_ideas, "report": cmd_report,
        "stats": cmd_stats, "calendar": cmd_calendar, "whales": cmd_whales, "alert": cmd_alert,
        "alerts": cmd_alert, "port": cmd_port, "portfolio": cmd_port, "google": cmd_google,
        "backtest": cmd_backtest, "miya": cmd_miya, "bugun": cmd_bugun,
    }
    for name, fn in handlers.items():
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_error_handler(_on_error)
    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, on_text))

    async def _notify(text: str):
        for chat_id in store.subscribers():
            try:
                await app.bot.send_message(chat_id, text, parse_mode=ParseMode.MARKDOWN,
                                           disable_web_page_preview=True)
            except BadRequest:
                # Markdown buzilgan bo'lsa (`_`, `*` belgilar) — oddiy matn sifatida
                try:
                    await app.bot.send_message(chat_id, text, disable_web_page_preview=True)
                except Exception as e:  # noqa: BLE001
                    log.warning("send(%s): %s", chat_id, e)
            except Exception as e:  # noqa: BLE001
                log.warning("send(%s): %s", chat_id, e)

    engine.notifier = _notify

    async def _direct(chat_id, text: str):
        try:
            await app.bot.send_message(chat_id, text, parse_mode=ParseMode.MARKDOWN, disable_web_page_preview=True)
        except BadRequest:
            await app.bot.send_message(chat_id, text.replace("*", "").replace("`", ""), disable_web_page_preview=True)

    engine.direct = _direct

    async def _post_init(a: Application):
        await a.bot.set_my_commands([
            BotCommand("signal", "Bitta aktivni tahlil qilish"),
            BotCommand("scan", "Barchasini tekshirish"),
            BotCommand("top", "Oxirgi signallar"),
            BotCommand("investors", "Yirik investorlar portfeli"),
            BotCommand("ai", "AI maslahatchi (Claude)"),
            BotCommand("ideas", "AI investitsiya g'oyalari"),
            BotCommand("global", "Global kripto va DEX bozori"),
            BotCommand("report", "Kunlik hisobot"),
            BotCommand("market", "Bozor holati"),
            BotCommand("dex", "DEX tangalar"),
            BotCommand("news", "Yangiliklar"),
            BotCommand("positions", "Ochiq pozitsiyalar"),
            BotCommand("balance", "Birja balansi"),
            BotCommand("mode", "Avto-savdo rejimi"),
            BotCommand("stats", "Signallar statistikasi"),
            BotCommand("calendar", "Iqtisodiy taqvim"),
            BotCommand("whales", "Kitlar va futures"),
            BotCommand("miya", "Miya: o'rganuvchi miya"),
            BotCommand("bugun", "Bugungi signallar hisoboti"),
            BotCommand("alert", "Narx ogohlantirishi"),
            BotCommand("port", "Investitsiya portfeli"),
            BotCommand("google", "Google qidiruvi bilan savol (Gemini)"),
            BotCommand("help", "Yordam"),
        ])

    app.post_init = _post_init
    global APP
    APP = app
    return app


async def _on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    """Tugma yoki buyruq xato bersa — jim qolmasdan foydalanuvchiga aytadi va logga yozadi."""
    log.error("Bot handler xatosi: %s", context.error, exc_info=context.error)
    msg = update.effective_message if isinstance(update, Update) else None
    if msg is None:
        return
    try:
        await msg.reply_text(f"❌ Xatolik yuz berdi: {str(context.error)[:200]}\nQayta urinib ko'ring.")
    except Exception:  # noqa: BLE001
        pass
