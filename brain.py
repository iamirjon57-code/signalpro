"""Miya v2 — Signal Pro'ning o'rganuvchi miyasi (faqat demo / qog'oz rejim).

1) Treyderlardan o'rganadi: haftada bir internetdan (Claude web qidiruvi yoki Gemini Google)
   kuchli treyderlar va fondlarning OCHIQ qoidalarini yig'adi. AI tekshiruvlari ularni hisobga oladi.
2) Tajriba qiladi (DEX): natijaga qarab 1-2 sozlamani o'zgartiradi. O'zgarishdan KEYIN ochilgan
   EXP_N ta savdo natijasi oldingisidan yomon bo'lsa — o'zi qaytaradi. Tajribalar eslab qolinadi.
3) Kripto signal filtri: jonli natijasi yomon signallarni (yo'nalish yoki tanga+yo'nalish)
   Telegram'ga yubormaydi, lekin ular "soya"da baholanishda davom etadi; tuzalsa qayta yoqadi.
4) Himoya: DEX demo balansi cho'qqidan DD_LIMIT % tushsa — yangi xaridlar to'xtaydi (/miya davom).
Foyda kafolati yo'q.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone

import ai
import config

log = logging.getLogger("brain")

BOUNDS = {  # Miya o'zgartira oladigan sozlamalar: (min, max)
    "DEX_SL_PCT": (5.0, 20.0),
    "DEX_TP_PCT": (10.0, 60.0),
    "DEX_MIN_SCORE": (80.0, 95.0),
    "DEX_MAX_HOLD_H": (12.0, 72.0),
}
NAMES = {"DEX_SL_PCT": "Stop-loss %", "DEX_TP_PCT": "Take-profit %",
         "DEX_MIN_SCORE": "Min xavfsizlik", "DEX_MAX_HOLD_H": "Max ushlash soat"}
MAX_STEP = 0.25        # bir o'zgarishda ko'pi bilan ±25%
MIN_TRADES = 20        # tahlil uchun kamida shuncha yopilgan savdo
EXP_N = 15             # tajriba shuncha yangi savdodan keyin baholanadi
REVIEW_GAP_H = 48      # tahlillar orasidagi minimal vaqt
LESSON_GAP_D = 7       # yangi bilim olish oralig'i
DD_LIMIT = 15.0        # DEX demo balansi cho'qqidan shuncha % tushsa — xarid to'xtaydi
GATE_MIN = 6           # signal filtri uchun kamida shuncha hal bo'lgan (TP yoki SL) signal
GATE_DAYS = 60
MUTE_WR, UNMUTE_WR = 35.0, 45.0
TICK_SEC = 300


# ---------------- Saqlash ----------------

def _kv_get(k: str) -> str | None:
    import research
    return research.kv_get(k)


def _kv_set(k: str, v: str):
    import research
    research.kv_set(k, v)


def _jget(k: str, default):
    raw = _kv_get(k)
    if not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


def _jset(k: str, v):
    _kv_set(k, json.dumps(v, ensure_ascii=False))


def _log_add(line: str):
    items = _jget("brain_log", [])
    now = datetime.now(timezone.utc) + timedelta(hours=float(getattr(config, "TZ_OFFSET_H", 5)))
    items.append(f"{now:%m-%d %H:%M} {line}")
    _jset("brain_log", items[-30:])


def lessons() -> str:
    return _kv_get("brain_lessons") or ""


def params() -> dict:
    return _jget("brain_params", {})


def apply_saved():
    """Qayta ishga tushganda Miya sozlamalarini qo'llaydi."""
    p = params()
    for k, v in p.items():
        if k in BOUNDS:
            setattr(config, k, float(v))
    if p:
        log.info("Miya sozlamalari qo'llandi: %s", p)
    try:
        import daily
        daily.add_gold()
    except Exception as e:  # noqa: BLE001
        log.warning("oltin: %s", e)


# ---------------- 1) Treyderlardan o'rganish ----------------

def learn_traders() -> str:
    prompt = (
        "Internetdan qidirib o'rgan: dunyodagi eng kuchli treyderlar, kvant fondlar va taniqli kripto "
        "treyderlarining OCHIQ aytilgan savdo qoidalari. Mavzular: trend bo'ylab savdo, xavfni boshqarish "
        "(bitta savdoda kapitalning kichik qismi), zararni tez kesish va foydani o'stirish, pozitsiya hajmi, "
        "likvidlik va kitlar, funding va ochiq qiziqish, meme-tangalardagi xavflar.\n"
        "Format: 8 tagacha qoida, har biri 1 gap, oxirida qavsda kimniki yoki manba nomi (faqat topilgan "
        "manbalardan). Keyin 'Botga mos:' bo'limida 3 ta aniq qoida — kichik demo-bot (kripto 1 soatlik "
        "signallar va DEX meme-tangalar) xariddan oldin nimani tekshirsin. Tasdiqlanmagan bashorat va "
        "'sirli strategiya' yozma. Oxirida: foyda kafolati yo'q."
    )
    txt = ai._call(prompt, max_tokens=1500, search=True).strip()
    if not txt:
        raise RuntimeError("bo'sh javob")
    src = "internet" if getattr(ai, "last_search_ok", None) else "AI bilimi (internet qidiruvi ishlamadi)"
    _kv_set("brain_lessons", txt)
    _kv_set("brain_lessons_ts", str(time.time()))
    _kv_set("brain_lessons_src", src)
    _log_add(f"yangi bilim olindi ({src})")
    return txt


# ---------------- 2) DEX tajribalari ----------------

def _db():
    import dex
    return dex._db()


def _stats(rows: list[dict]) -> dict:
    out: dict = {"jami": 0, "foydali": 0, "pnl": 0.0, "o'rtacha_foyda": 0.0, "o'rtacha_zarar": 0.0,
                 "sabablar": {}}
    wins, losses = [], []
    for r in rows:
        if r.get("side") != "sell" or r.get("pnl") is None:
            continue
        pnl = float(r["pnl"])
        note = (r.get("note") or "boshqa").split("(")[0].strip()[:20] or "boshqa"
        out["jami"] += 1
        out["pnl"] += pnl
        (wins if pnl > 0 else losses).append(pnl)
        s = out["sabablar"].setdefault(note, {"n": 0, "pnl": 0.0})
        s["n"] += 1
        s["pnl"] = round(s["pnl"] + pnl, 2)
    out["foydali"] = len(wins)
    out["pnl"] = round(out["pnl"], 2)
    out["o'rtacha_foyda"] = round(sum(wins) / len(wins), 2) if wins else 0.0
    out["o'rtacha_zarar"] = round(sum(losses) / len(losses), 2) if losses else 0.0
    return out


def _clamp(key: str, cur: float, new: float) -> float:
    lo, hi = BOUNDS[key]
    new = max(cur * (1 - MAX_STEP), min(cur * (1 + MAX_STEP), new))
    return round(max(lo, min(hi, new)), 2)


def _last_id() -> int:
    r = _db().execute("SELECT COALESCE(MAX(id), 0) AS m FROM dex_trades").fetchone()
    return int(r["m"] or 0)


def _after(start_id: int) -> list[float]:
    """Tajriba boshlangandan KEYIN ochilgan va yopilgan savdolar natijasi."""
    rows = _db().execute(
        "SELECT s.pnl FROM dex_trades s WHERE s.side='sell' AND s.pnl IS NOT NULL AND s.id > ? "
        "AND EXISTS (SELECT 1 FROM dex_trades b WHERE b.side='buy' AND b.address=s.address "
        "AND b.id > ? AND b.id < s.id) ORDER BY s.id", (start_id, start_id)).fetchall()
    return [float(r["pnl"]) for r in rows]


def _changes_text(old: dict, new: dict) -> str:
    return ", ".join(f"{NAMES.get(k, k)} {float(old[k]):g}→{float(v):g}" for k, v in new.items())


def _judge(exp: dict) -> str | None:
    after = _after(int(exp["start_id"]))
    if len(after) < EXP_N:
        return None
    after = after[:EXP_N]
    avg = sum(after) / len(after)
    before = float(exp["before_avg"])
    ch = _changes_text(exp["old"], exp["new"])
    ok = avg >= before
    if ok:
        verdict = "✅ foydali chiqdi — saqlandi"
    else:
        p = params()
        for k, v in exp["old"].items():
            setattr(config, k, float(v))
            p[k] = float(v)
        _jset("brain_params", p)
        verdict = "❌ yordam bermadi — eski sozlama qaytarildi"
    hist = _jget("brain_exps", [])
    hist.append({"o'zgarish": ch, "oldin": round(before, 3), "keyin": round(avg, 3),
                 "natija": "yaxshi" if ok else "yomon"})
    _jset("brain_exps", hist[-10:])
    _kv_set("brain_exp", "")
    _kv_set("brain_review_ts", str(time.time()))
    _log_add(f"tajriba: {ch} — " + ("saqlandi" if ok else "qaytarildi"))
    return (f"🧪 Miya tajribasi yakunlandi: {ch}\n"
            f"Savdo boshiga o'rtacha: oldin {before:+.2f}$, keyin {avg:+.2f}$ ({EXP_N} savdo)\n{verdict}")


def review_results(force: bool = False) -> str | None:
    """Tajribani baholaydi yoki yangisini boshlaydi. Xabar matni yoki None."""
    exp = _jget("brain_exp", None)
    if exp:
        return _judge(exp)
    last = float(_kv_get("brain_review_ts") or 0)
    if not force and time.time() - last < REVIEW_GAP_H * 3600:
        return None
    import dex
    st = _stats(dex.trades(80))
    if st["jami"] < MIN_TRADES:
        return None
    _kv_set("brain_review_ts", str(time.time()))
    cur = {k: float(getattr(config, k)) for k in BOUNDS}
    prompt = (
        "Sen demo (qog'oz) DEX meme-tanga savdo botining tahlilchisisan. Maqsad: savdo boshiga o'rtacha "
        "natijani oshirish va katta zararlarni kamaytirish.\n"
        f"Oxirgi yopilgan savdolar: {json.dumps(st, ensure_ascii=False)}\n"
        f"Hozirgi sozlamalar: {json.dumps(cur)}\n"
        f"Ruxsat etilgan doira: {json.dumps(BOUNDS)} (bir qadamda ko'pi bilan ±25%)\n"
        f"Oldingi tajribalar: {json.dumps(_jget('brain_exps', [])[-6:], ensure_ascii=False)}\n"
        "Yomon chiqqan o'zgarishni takrorlama. Ko'pi bilan 2 ta sozlamani o'zgartir; ishonching bo'lmasa "
        "hech narsani o'zgartirma. FAQAT JSON qaytar: "
        '{"changes": {"KALIT": son}, "why": "sodda o\'zbekcha 1-2 gap"}'
    )
    raw = ai._call(prompt, max_tokens=500)
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except ValueError:
        return None
    old, new = {}, {}
    for k, v in list((data.get("changes") or {}).items())[:2]:
        if k not in BOUNDS:
            continue
        try:
            val = _clamp(k, cur[k], float(v))
        except (TypeError, ValueError):
            continue
        if abs(val - cur[k]) > 1e-9:
            old[k], new[k] = cur[k], val
    if not new:
        _log_add(f"tahlil: o'zgarish kerak emas ({st['jami']} savdo, {st['pnl']:+.2f}$)")
        return None
    p = params()
    for k, v in new.items():
        setattr(config, k, v)
        p[k] = v
    _jset("brain_params", p)
    why = str(data.get("why") or "")[:300]
    _jset("brain_exp", {"start_id": _last_id(), "before_avg": st["pnl"] / st["jami"],
                        "old": old, "new": new, "why": why, "ts": time.time()})
    ch = _changes_text(old, new)
    _log_add("tajriba boshlandi: " + ch)
    return (f"🧪 Miya yangi tajriba boshladi (demo): {ch}\n"
            f"Asos: {st['jami']} savdo, jami {st['pnl']:+.2f}$\nSabab: {why}\n"
            f"Keyingi {EXP_N} ta savdodan keyin tekshiriladi: yomonlashsa o'zi qaytaradi.")


# ---------------- 3) Kripto signal filtri ----------------

def _label(key: str) -> str:
    return key.replace(":", " ") if ":" in key else f"barcha {key}"


def _gate_groups() -> dict:
    import perf
    since = (datetime.now(timezone.utc) - timedelta(days=GATE_DAYS)).isoformat()
    ss = perf.strategy_since()
    if ss and ss > since:
        since = ss
    rows = perf._db().execute(
        "SELECT symbol, action, outcome, ret_pct FROM signal_results "
        "WHERE outcome IN ('win','loss','flat') AND created_at >= ?", (since,)).fetchall()
    g: dict = {}
    for r in rows:
        for key in (r["action"], f"{r['symbol']}:{r['action']}"):
            a = g.setdefault(key, {"w": 0, "l": 0, "n": 0, "sum": 0.0})
            a["n"] += 1
            a["sum"] += float(r["ret_pct"] or 0)
            if r["outcome"] == "win":
                a["w"] += 1
            elif r["outcome"] == "loss":
                a["l"] += 1
    return g


def update_gate() -> list[str]:
    """Signallarning jonli natijasiga qarab yashiradi yoki qayta yoqadi. Telegram xabarlari ro'yxati."""
    muted = _jget("brain_muted", {})
    msgs = []
    for key, a in _gate_groups().items():
        dec = a["w"] + a["l"]
        if dec < GATE_MIN:
            continue
        wr, avg = 100.0 * a["w"] / dec, a["sum"] / a["n"]
        if key not in muted and wr < MUTE_WR and avg <= 0:
            muted[key] = f"aniqlik {wr:.0f}%, o'rtacha {avg:+.2f}%, {a['n']} signal"
            msgs.append(f"🔇 Miya: {_label(key)} signallari endi yuborilmaydi — jonli natija yomon "
                        f"({muted[key]}). Ular yashirincha baholanishda davom etadi.")
        elif key in muted and wr >= UNMUTE_WR and avg > 0:
            muted.pop(key)
            msgs.append(f"🔊 Miya: {_label(key)} signallari qayta yoqildi — natija tuzaldi "
                        f"(aniqlik {wr:.0f}%, o'rtacha {avg:+.2f}%)")
    if msgs:
        _jset("brain_muted", muted)
        for m in msgs:
            _log_add(m[:90])
    return msgs


def muted_reason(sig) -> str | None:
    """Signal yashirilishi kerak bo'lsa — sababi."""
    if getattr(sig, "kind", "") != "crypto":
        return None
    m = _jget("brain_muted", {})
    return m.get(f"{sig.symbol}:{sig.action}") or m.get(sig.action)


# ---------------- 4) Himoya ----------------

def _equity() -> float:
    import dex
    return float(config.DEX_PAPER_BALANCE) + dex.realized_pnl()


def paused() -> bool:
    return bool(_jget("brain_pause", None))


def dex_block() -> str | None:
    """DEX xaridi to'xtatilgan bo'lsa — sababi (cho'qqidan tushish himoyasi)."""
    p = _jget("brain_pause", None)
    if p:
        return p.get("why") or "Miya to'xtatgan"
    eq = _equity()
    peak = float(_kv_get("brain_dex_peak") or 0) or max(float(config.DEX_PAPER_BALANCE), eq)
    if eq > peak or not _kv_get("brain_dex_peak"):
        peak = max(peak, eq)
        _kv_set("brain_dex_peak", str(peak))
    dd = (peak - eq) / peak * 100 if peak > 0 else 0.0
    if dd >= DD_LIMIT:
        why = f"demo balans cho'qqidan {dd:.1f}% tushdi (chegara {DD_LIMIT:g}%)"
        _jset("brain_pause", {"why": why, "ts": time.time(), "notified": False})
        _log_add("himoya: DEX xaridlar to'xtatildi — " + why)
        return why
    import daily
    return daily.stop_reason("dex")


def resume() -> str:
    _kv_set("brain_pause", "")
    eq = _equity()
    _kv_set("brain_dex_peak", str(eq))
    _log_add("himoya: DEX xaridlar qayta yoqildi")
    return f"▶️ DEX demo xaridlar qayta yoqildi. Himoya yangi cho'qqidan hisoblanadi: {eq:.2f}$"


# ---------------- Holat va ishga tushirish ----------------

def status_text() -> str:
    parts = ["🧠 Miya — o'rganuvchi miya (faqat demo)", ""]
    les = lessons()
    if les:
        age = int((time.time() - float(_kv_get("brain_lessons_ts") or 0)) / 86400)
        src = _kv_get("brain_lessons_src") or "?"
        parts += [f"📚 Treyderlardan o'rganilgan ({age} kun oldin, manba: {src}):", les[:1600], ""]
    else:
        parts += ["📚 Hali bilim olinmagan — pastdagi tugmani bosing", ""]
    exp = _jget("brain_exp", None)
    if exp:
        n = len(_after(int(exp["start_id"])))
        parts.append(f"🧪 Tajriba: {_changes_text(exp['old'], exp['new'])} — {n}/{EXP_N} savdo")
    hist = _jget("brain_exps", [])
    if hist:
        good = sum(h.get("natija") == "yaxshi" for h in hist)
        parts.append(f"🧪 Tugagan tajribalar: {len(hist)} ta, {good} tasi foydali")
    parts.append("⚙️ DEX: " + ", ".join(f"{NAMES[k]} {float(getattr(config, k)):g}" for k in BOUNDS))
    muted = _jget("brain_muted", {})
    parts.append("🔇 Yashirilgan signallar: "
                 + ("; ".join(f"{_label(k)} ({v})" for k, v in muted.items()) if muted else "yo'q"))
    eq = _equity()
    peak = float(_kv_get("brain_dex_peak") or 0) or max(float(config.DEX_PAPER_BALANCE), eq)
    dd = max(0.0, (peak - eq) / peak * 100) if peak > 0 else 0.0
    pz = _jget("brain_pause", None)
    parts.append(f"🛡 Himoya: DEX demo {eq:.2f}$ (cho'qqi {peak:.2f}$, -{dd:.1f}%, chegara {DD_LIMIT:g}%) — "
                 + (f"TO'XTATILGAN: {pz.get('why')}" if pz else "ishlayapti"))
    parts.append("🧊 Zarar bergan DEX tanga 7 kun qayta olinmaydi")
    try:
        import daily
        parts.append(f"💵 Risk: {daily.RISK_USDT:g}$ / savdo · foyda kamida 1:{daily.MIN_RR:g} · kunlik stop: "
                     f"{daily.MAX_LOSSES} ta zarar (bugun kripto {daily.losses_today('crypto')}, "
                     f"DEX {daily.losses_today('dex')})")
        gold = next((s for s in daily.GOLD_SYMBOLS if s in config.CRYPTO_SYMBOLS), None)
        parts.append(f"🥇 Oltin signallari: {gold or 'birjada topilmadi'}")
    except Exception as e:  # noqa: BLE001
        log.info("status daily: %s", e)
    logs = _jget("brain_log", [])
    if logs:
        parts += ["", "📝 So'nggi ishlar:"] + logs[-6:]
    parts += ["", "Foyda kafolati yo'q. Haqiqiy pulga o'tishdan oldin demo kamida 100 savdoda foyda ko'rsatsin."]
    return "\n".join(parts)[:3900]


def run_now() -> str:
    """Qo'lda: bilim + signal filtri + tajriba."""
    out = []
    try:
        learn_traders()
        out.append(f"✅ Yangi bilim olindi (manba: {_kv_get('brain_lessons_src') or '?'})")
    except Exception as e:  # noqa: BLE001
        out.append(f"⚠️ Bilim olinmadi: {str(e)[:150]}")
    try:
        out += update_gate() or ["🔎 Kripto signal filtri: o'zgarish yo'q"]
    except Exception as e:  # noqa: BLE001
        out.append(f"⚠️ Signal filtri xato: {str(e)[:150]}")
    try:
        msg = review_results(force=True)
        exp = _jget("brain_exp", None)
        if not msg and exp:
            msg = f"🧪 Tajriba davom etyapti: {len(_after(int(exp['start_id'])))}/{EXP_N} savdo"
        out.append(msg or "🧪 DEX: hozir o'zgartirish kerak emas (yoki savdo yetarli emas)")
    except Exception as e:  # noqa: BLE001
        out.append(f"⚠️ Tahlil xato: {str(e)[:150]}")
    return "\n\n".join(out)


async def loop(broadcast):
    await asyncio.sleep(240)
    while True:
        try:
            for m in await asyncio.to_thread(update_gate):
                await broadcast(m)
        except Exception as e:  # noqa: BLE001
            log.error("brain gate: %s", e)
        try:
            await asyncio.to_thread(dex_block)
            p = _jget("brain_pause", None)
            if p and not p.get("notified"):
                p["notified"] = True
                _jset("brain_pause", p)
                await broadcast(f"🛡 Miya himoyasi: DEX demo xaridlar to'xtatildi — {p.get('why')}\n"
                                "Qayta yoqish: /miya davom")
        except Exception as e:  # noqa: BLE001
            log.error("brain guard: %s", e)
        try:
            import daily
            await daily.maybe_send(broadcast)
        except Exception as e:  # noqa: BLE001
            log.error("kechki hisobot: %s", e)
        if ai.enabled():
            try:
                now = time.time()
                if (now - float(_kv_get("brain_lessons_ts") or 0) > LESSON_GAP_D * 86400
                        and now - float(_kv_get("brain_lessons_try") or 0) > 6 * 3600):
                    _kv_set("brain_lessons_try", str(now))
                    txt = await asyncio.to_thread(learn_traders)
                    await broadcast("🧠 Miya yangi bilim o'rgandi:\n\n" + txt[:3000])
            except Exception as e:  # noqa: BLE001
                log.error("brain learn: %s", e)
            try:
                msg = await asyncio.to_thread(review_results)
                if msg:
                    await broadcast(msg)
            except Exception as e:  # noqa: BLE001
                log.error("brain review: %s", e)
        await asyncio.sleep(TICK_SEC)
