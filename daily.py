"""Kunlik intizom: kechki signal hisoboti, risk hisobi, foyda/zarar nisbati, kunlik stop, oltin.

Railway Variables (ixtiyoriy):
  RISK_USDT=10          bitta savdoda tavakkal qilinadigan summa ($)
  MIN_RR=2              foyda kamida zarardan shuncha baravar katta bo'lmasa — signal yuborilmaydi
  DAILY_MAX_LOSSES=2    bir kunda shuncha savdo zarar bilan yopilsa — o'sha kuni yangi savdo yo'q
  DAILY_BOARD_HOUR=23   kechki hisobot vaqti (Toshkent)
  GOLD_SIGNALS=true     oltin (PAXG/USDT yoki XAUT/USDT) signallari
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import config
import store

log = logging.getLogger("daily")

RISK_USDT = config._f("RISK_USDT", 10.0)
MIN_RR = config._f("MIN_RR", 2.0)
MAX_LOSSES = int(config._f("DAILY_MAX_LOSSES", 2))
BOARD_HOUR = config._f("DAILY_BOARD_HOUR", 23)
GOLD = config._b("GOLD_SIGNALS", "true")
GOLD_SYMBOLS = ("PAXG/USDT", "XAUT/USDT")


def _local_now() -> datetime:
    return datetime.now(timezone.utc) + timedelta(hours=config.TZ_OFFSET_H)


def _parse(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def day_start_utc() -> str:
    """Bugungi (Toshkent vaqti) kun boshi — UTC'da, ISO ko'rinishida."""
    loc = _local_now().replace(hour=0, minute=0, second=0, microsecond=0)
    return (loc - timedelta(hours=config.TZ_OFFSET_H)).isoformat()


# ---------------- Risk va nisbat ----------------

def rr(price: float, tp: float, sl: float) -> float:
    risk = abs(price - sl)
    return abs(tp - price) / risk if risk > 0 else 0.0


def risk_text(price: float, tp: float, sl: float) -> str:
    """Signal ostidagi risk hisobi: RISK_USDT tavakkal qilinsa qancha kirish kerak."""
    try:
        sl_d = abs(price - sl) / price
    except ZeroDivisionError:
        return ""
    if sl_d <= 0:
        return ""
    k = rr(price, tp, sl)
    return (f"💵 Risk {RISK_USDT:g}$: kirish summasi ~{RISK_USDT / sl_d:,.0f}$ · "
            f"SL'da -{RISK_USDT:g}$ · TP'da +{RISK_USDT * k:,.0f}$ (1:{k:.1f})")


def rr_reason(sig) -> str | None:
    """Foyda/zarar nisbati MIN_RR dan past bo'lsa — signal yuborilmaydi."""
    if getattr(sig, "action", "") not in ("BUY", "SELL") or MIN_RR <= 0:
        return None
    k = rr(float(sig.price), float(sig.take_profit), float(sig.stop_loss))
    if k < MIN_RR - 0.05:
        return f"foyda/zarar nisbati 1:{k:.1f} (kerak kamida 1:{MIN_RR:g})"
    return None


# ---------------- Kunlik stop ----------------

def losses_today(kind: str) -> int:
    since = day_start_utc()
    if kind == "dex":
        import dex
        r = dex._db().execute("SELECT COUNT(*) AS n FROM dex_trades WHERE side='sell' AND pnl < 0 "
                              "AND created_at >= ?", (since,)).fetchone()
    else:
        r = store.conn().execute("SELECT COUNT(*) AS n FROM trades WHERE pnl < 0 AND created_at >= ?",
                                 (since,)).fetchone()
    return int(r["n"] or 0)


def stop_reason(kind: str) -> str | None:
    """kind: crypto | dex. Bugun MAX_LOSSES ta zarar bo'lsa — sababi."""
    if MAX_LOSSES <= 0:
        return None
    n = losses_today(kind)
    if n >= MAX_LOSSES:
        return f"kunlik stop: bugun {n} ta savdo zarar bilan yopildi — ertaga davom etadi"
    return None


# ---------------- Oltin ----------------

def add_gold() -> str | None:
    """Birjada oltin tangasi bo'lsa, kripto ro'yxatiga qo'shadi (strategiya testi va Miya ham ishlaydi)."""
    if not GOLD:
        return None
    for s in GOLD_SYMBOLS:
        if s in config.CRYPTO_SYMBOLS:
            return s
    try:
        import data
        ex = data.public_exchange()
        ex.load_markets()
        for s in GOLD_SYMBOLS:
            if s in ex.markets:
                config.CRYPTO_SYMBOLS.append(s)
                log.info("Oltin signallari qo'shildi: %s", s)
                return s
        log.info("Birjada oltin tangasi topilmadi (%s)", ", ".join(GOLD_SYMBOLS))
    except Exception as e:  # noqa: BLE001
        log.warning("Oltin juftligi tekshirilmadi: %s", e)
    return None


# ---------------- Kechki hisobot ----------------

def _today_signals() -> list[dict]:
    rows = [dict(r) for r in store.conn().execute(
        "SELECT * FROM signals WHERE action IN ('BUY','SELL') AND created_at >= ? ORDER BY id",
        (day_start_utc(),)).fetchall()]
    out, last = [], {}
    for r in rows:
        if "Miya yubormadi" in (r.get("reasons") or ""):
            continue   # foydalanuvchiga yuborilmagan
        key, t = (r["symbol"], r["action"]), _parse(r["created_at"])
        prev = last.get(key)
        last[key] = t
        if prev and (t - prev).total_seconds() < config.PERF_DEDUP_HOURS * 3600:
            continue   # takroriy signal — bitta deb sanaladi
        out.append(r)
    return out


def _judge(r: dict, df) -> tuple[str, float]:
    """(natija, R) — win: +nisbat, loss: -1, open: hozirgi holat R da."""
    entry, tp, sl = float(r["price"]), float(r["take_profit"]), float(r["stop_loss"])
    buy = r["action"] == "BUY"
    risk = abs(entry - sl)
    if risk <= 0:
        return "skip", 0.0
    win = df[df["time"] > _parse(r["created_at"])]
    for _, c in win.iterrows():
        if (c["low"] <= sl) if buy else (c["high"] >= sl):
            return "loss", -1.0
        if (c["high"] >= tp) if buy else (c["low"] <= tp):
            return "win", abs(tp - entry) / risk
    last = float(win["close"].iloc[-1]) if len(win) else entry
    return "open", ((last - entry) if buy else (entry - last)) / risk


def board_text() -> str:
    import data
    sigs = _today_signals()
    loc = _local_now()
    lines = [f"📊 Bugun ({loc:%d.%m}): {len(sigs)} ta signal"]
    if not sigs:
        lines += ["", "Bugun yuborilgan signal yo'q (Miya yomon signallarni to'xtatgan bo'lishi mumkin)."]
    else:
        cache: dict = {}
        res = []
        for r in sigs:
            st, rm = "skip", 0.0
            if r["kind"] == "crypto":
                try:
                    if r["symbol"] not in cache:
                        cache[r["symbol"]] = data.fetch(r["symbol"], "5m", 300)
                    st, rm = _judge(r, cache[r["symbol"]])
                except Exception as e:  # noqa: BLE001
                    log.info("hisobot %s: %s", r["symbol"], e)
            res.append((r, st, rm))
        icon = {"win": "✅", "loss": "❌", "open": "⏳", "skip": "➖"}
        lines += [" ".join(icon[s] for _, s, _ in res), ""]
        for r, st, rm in res[:12]:
            t = (_parse(r["created_at"]) + timedelta(hours=config.TZ_OFFSET_H)).strftime("%H:%M")
            tail = {"win": f"TP +{rm:.1f}R", "loss": "SL -1R", "open": f"ochiq, hozir {rm:+.1f}R",
                    "skip": "baholanmaydi"}[st]
            lines.append(f"{icon[st]} {t} {r['action']} {r['symbol']} — {tail}")
        w = [rm for _, s, rm in res if s == "win"]
        lo = [rm for _, s, rm in res if s == "loss"]
        op = [rm for _, s, rm in res if s == "open"]
        total = (sum(w) + sum(lo)) * RISK_USDT
        lines += ["", f"🧮 Hisob (har savdoda {RISK_USDT:g}$ risk):"]
        if w:
            lines.append(f"{len(w)} ta foyda = +{sum(w) * RISK_USDT:,.0f}$")
        if lo:
            lines.append(f"{len(lo)} ta zarar = -{len(lo) * RISK_USDT:,.0f}$")
        lines.append(f"Natija: {total:+,.0f}$" + (" ✅" if total > 0 else " ❌" if total < 0 else ""))
        if op:
            lines.append(f"Ochiq: {len(op)} ta (hozir {sum(op) * RISK_USDT:+,.0f}$)")
    since = day_start_utc()
    try:
        import dex
        rows = dex._db().execute("SELECT pnl FROM dex_trades WHERE side='sell' AND pnl IS NOT NULL "
                                 "AND created_at >= ?", (since,)).fetchall()
        if rows:
            lines.append(f"🦎 DEX demo bugun: {len(rows)} savdo, {sum(float(x['pnl']) for x in rows):+.2f}$")
    except Exception as e:  # noqa: BLE001
        log.info("hisobot DEX: %s", e)
    try:
        rows = store.conn().execute("SELECT pnl FROM trades WHERE pnl IS NOT NULL AND created_at >= ?",
                                    (since,)).fetchall()
        if rows:
            lines.append(f"🤖 Kripto demo savdo bugun: {len(rows)} ta, {sum(float(x['pnl']) for x in rows):+.2f}$")
    except Exception as e:  # noqa: BLE001
        log.info("hisobot savdo: %s", e)
    for kind in ("crypto", "dex"):
        try:
            why = stop_reason(kind)
            if why:
                lines.append(f"⛔ {'DEX' if kind == 'dex' else 'Kripto'} {why}")
        except Exception:  # noqa: BLE001
            pass
    lines += ["", "Bu bir kunlik natija. Umumiy natija — 📈 Statistika tugmasida. Foyda kafolati yo'q."]
    return "\n".join(lines)


async def maybe_send(broadcast):
    """Har kuni BOARD_HOUR da (Toshkent) bir marta kechki hisobot yuboradi."""
    import research
    loc = _local_now()
    today = loc.date().isoformat()
    if loc.hour + loc.minute / 60 < BOARD_HOUR or research.kv_get("daily_board_sent") == today:
        return
    research.kv_set("daily_board_sent", today)
    await broadcast(await asyncio.to_thread(board_text))
