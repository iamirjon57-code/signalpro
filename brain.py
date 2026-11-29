"""Miya — botning o'rganuvchi "miyasi" (faqat qog'oz/demo rejimda sozlaydi).

1) Haftada bir: internetdan eng kuchli treyderlarning OCHIQ aytilgan qoidalarini o'rganadi
   va saqlaydi (AI javoblariga qo'shiladi).
2) Har kuni: yopilgan DEX savdolar natijasini tahlil qiladi va DEX_SL/TP/... ni
   CHEKLANGAN doirada (±25%) o'zgartiradi. O'zgarishlar bazada saqlanadi va Telegram'ga yoziladi.
Foyda kafolati yo'q: bu zararni kamaytirish uchun o'rganish, haqiqiy pulga tegmaydi.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timezone

import ai
import config

log = logging.getLogger("brain")

# parametr: (min, max)
BOUNDS = {
    "DEX_SL_PCT": (5.0, 20.0),
    "DEX_TP_PCT": (10.0, 60.0),
    "DEX_MIN_SCORE": (80.0, 95.0),
    "DEX_MAX_HOLD_H": (12.0, 72.0),
}
MAX_STEP = 0.25          # bir o'zgarishda ko'pi bilan ±25%
MIN_TRADES = 20          # tahlil uchun kamida shuncha yopilgan savdo
REVIEW_GAP_H = 48        # tahlillar orasidagi minimal vaqt
LESSON_GAP_D = 7         # yangi bilim olish oralig'i


def _kv_get(k: str) -> str | None:
    import research
    return research.kv_get(k)


def _kv_set(k: str, v: str):
    import research
    research.kv_set(k, v)


def lessons() -> str:
    return _kv_get("brain_lessons") or ""


def params() -> dict:
    try:
        return json.loads(_kv_get("brain_params") or "{}")
    except ValueError:
        return {}


def apply_saved():
    """Qayta ishga tushganda saqlangan sozlamalarni qo'llaydi."""
    for k, v in params().items():
        if k in BOUNDS:
            setattr(config, k, float(v))
    if params():
        log.info("Miya sozlamalari qo'llandi: %s", params())


def _log_add(line: str):
    try:
        items = json.loads(_kv_get("brain_log") or "[]")
    except ValueError:
        items = []
    items.append(f"{datetime.now(timezone.utc):%Y-%m-%d} {line}")
    _kv_set("brain_log", json.dumps(items[-20:], ensure_ascii=False))


# ---------------- 1) Treyderlardan o'rganish ----------------

def learn_traders() -> str:
    prompt = (
        "Internetdan qidirib, dunyodagi eng kuchli kripto va savdo treyderlari hamda kvant fondlarining "
        "OCHIQ aytilgan, manbasi bor qoidalarini o'rgan: trend bo'ylab savdo, xavfni boshqarish, "
        "pozitsiya hajmi, zararni kesish, 'smart money'/kitlarni kuzatish, funding va ochiq qiziqish. "
        "Ro'yxat: ko'pi bilan 8 ta qoida, har biri 1 gap. Oxirida 'Bizning botga mos' degan 2 gap: "
        "kichik demo-bot (kripto 1 soatlik va DEX) uchun qaysi qoidalar foydali. "
        "Sirli yoki tasdiqlanmagan 'bashorat'larni yozma. Foyda kafolati yo'qligini ayt."
    )
    txt = ai._call(prompt, max_tokens=900, search=True).strip()
    if not txt:
        raise RuntimeError("bo'sh javob")
    _kv_set("brain_lessons", txt)
    _kv_set("brain_lessons_ts", str(time.time()))
    _log_add("yangi bilim olindi")
    return txt


# ---------------- 2) Natijalardan o'rganish ----------------

def _stats(rows: list[dict]) -> dict:
    out: dict = {"jami": 0, "foydali": 0, "pnl": 0.0, "sabablar": {}}
    for r in rows:
        if r.get("side") != "sell" or r.get("pnl") is None:
            continue
        pnl = float(r["pnl"])
        note = (r.get("note") or "boshqa").split("(")[0].strip()[:20] or "boshqa"
        out["jami"] += 1
        out["foydali"] += pnl > 0
        out["pnl"] += pnl
        s = out["sabablar"].setdefault(note, {"n": 0, "pnl": 0.0})
        s["n"] += 1
        s["pnl"] = round(s["pnl"] + pnl, 2)
    out["pnl"] = round(out["pnl"], 2)
    return out


def _clamp(key: str, cur: float, new: float) -> float:
    lo, hi = BOUNDS[key]
    new = max(cur * (1 - MAX_STEP), min(cur * (1 + MAX_STEP), new))
    return round(max(lo, min(hi, new)), 2)


def review_results() -> str | None:
    """Yangi xabar matni (o'zgarish bo'lsa) yoki None."""
    last = float(_kv_get("brain_review_ts") or 0)
    if time.time() - last < REVIEW_GAP_H * 3600:
        return None
    import dex
    st = _stats(dex.trades(80))
    if st["jami"] < MIN_TRADES:
        return None
    _kv_set("brain_review_ts", str(time.time()))
    cur = {k: float(getattr(config, k)) for k in BOUNDS}
    prompt = (
        "Sen demo (qog'oz) DEX-savdo botining tahlilchisisan. Oxirgi yopilgan savdolar natijasi:\n"
        f"{json.dumps(st, ensure_ascii=False)}\n"
        f"Hozirgi sozlamalar: {json.dumps(cur)}\n"
        f"Ruxsat etilgan doira: {json.dumps(BOUNDS)}\n"
        "Zararni kamaytirish uchun ko'pi bilan 2 ta sozlamani o'zgartir. Ma'lumot yetarli bo'lmasa "
        "o'zgartirma. FAQAT JSON qaytar: "
        '{"changes": {"KALIT": son}, "why": "sodda o\'zbekcha 1-2 gap"}'
    )
    raw = ai._call(prompt, max_tokens=400)
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except ValueError:
        return None
    saved, lines = params(), []
    for k, v in (data.get("changes") or {}).items():
        if k not in BOUNDS:
            continue
        try:
            new = _clamp(k, cur[k], float(v))
        except (TypeError, ValueError):
            continue
        if abs(new - cur[k]) < 1e-9:
            continue
        setattr(config, k, new)
        saved[k] = new
        lines.append(f"{k}: {cur[k]:g} → {new:g}")
    if not lines:
        _log_add(f"tahlil: o'zgarish kerak emas ({st['jami']} savdo, PnL {st['pnl']}$)")
        return None
    _kv_set("brain_params", json.dumps(saved))
    why = str(data.get("why") or "")[:300]
    _log_add("sozlama: " + "; ".join(lines))
    return ("🧠 Miya DEX sozlamalarini o'zgartirdi (demo rejim)\n"
            f"Tahlil: {st['jami']} savdo, PnL {st['pnl']}$\n" + "\n".join(lines) + f"\nSabab: {why}")


def status_text() -> str:
    les = lessons()
    p = params()
    try:
        log_items = json.loads(_kv_get("brain_log") or "[]")
    except ValueError:
        log_items = []
    ts = float(_kv_get("brain_lessons_ts") or 0)
    parts = ["🧠 Miya", ""]
    if les:
        age = int((time.time() - ts) / 86400)
        parts += [f"O'rganilgan qoidalar ({age} kun oldin):", les[:2200], ""]
    else:
        parts += ["Hali bilim olinmagan. Yozing: /miya yangila", ""]
    parts.append("Sozlamalar (Miya o'zgartirgan): " + (", ".join(f"{k}={v:g}" for k, v in p.items()) or "yo'q"))
    if log_items:
        parts += ["", "So'nggi ishlar:"] + log_items[-5:]
    parts += ["", "Faqat demo rejim. Foyda kafolati yo'q."]
    return "\n".join(parts)[:3900]


def run_now() -> str:
    """Qo'lda ishga tushirish: bilim + tahlil."""
    out = []
    try:
        learn_traders()
        out.append("✅ Yangi bilim olindi")
    except Exception as e:  # noqa: BLE001
        out.append(f"⚠️ Bilim olinmadi: {str(e)[:150]}")
    _kv_set("brain_review_ts", "0")
    try:
        msg = review_results()
        out.append(msg or "Sozlamalarni o'zgartirish kerak emas (yoki savdo yetarli emas)")
    except Exception as e:  # noqa: BLE001
        out.append(f"⚠️ Tahlil xato: {str(e)[:150]}")
    return "\n\n".join(out)


async def loop(broadcast):
    await asyncio.sleep(240)
    while True:
        try:
            if ai.enabled():
                ts = float(_kv_get("brain_lessons_ts") or 0)
                if time.time() - ts > LESSON_GAP_D * 86400:
                    txt = await asyncio.to_thread(learn_traders)
                    await broadcast("🧠 Miya yangi bilim o'rgandi:\n\n" + txt[:3000])
                msg = await asyncio.to_thread(review_results)
                if msg:
                    await broadcast(msg)
        except Exception as e:  # noqa: BLE001
            log.error("brain loop: %s", e)
        await asyncio.sleep(6 * 3600)
