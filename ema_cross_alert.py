"""
EMA Cross alert — UZSE aksiyalari (GoInvest ochiq API) -> Telegram + veb-sahifa uchun docs/data.json

Ishlatish:
    pip install requests
    export TG_TOKEN="..." ; export TG_CHAT_ID="..."
    python ema_cross_alert.py --inspect KVTS     # bitta aksiyani tekshirish
    python ema_cross_alert.py --once             # bir marta tekshiradi (GitHub Actions)
"""
import argparse, datetime, json, os, re, sys, time
import requests

# ---------------- SOZLAMALAR ----------------
TICKERS = [
    "UZINP", "SQBN", "BRBN", "UZTLP", "ALKB", "HMKB", "UZMKP", "UZNF",
    "KVTS", "IPKY", "SQBNP", "KFSK", "UNVB", "ALKBP", "KFSKP", "PLST",
    "URTS", "IPTB", "UZMK", "HMKBP", "UZMT", "KASU", "CBSK", "UZTL",
    "IPTBP", "UZGFP", "UZNGP", "KASUP", "BNGP", "TNBN", "BIOK", "BRBNP",
    "AGBA", "TRSB", "UZAL", "UPOS", "QATT", "QZSM", "BECM", "TMYS",
    "ALSM", "UZIR", "MCBA", "UZIRP", "MCBAP", "BNGPP", "NGQS", "UVGT",
    "AGBAP", "OHDN", "UTGAP", "DORI", "GRBK", "AGMKP",
]   # asosiy ro'yxat; GoInvest'dan topilgan boshqa aksiyalar avtomatik qo'shiladi
MAX_AGE = 10                         # oxirgi savdo shundan eski bo'lsa (kun), signal yuborilmaydi
SHORT, LONG = 9, 26                  # EMA Cross sozlamasi
LIMIT = 350                          # nechta kunlik sham olinadi
SERIES_N = 120                       # veb-grafik uchun oxirgi shamlar soni
CHECK_EVERY = 24 * 3600              # faqat doimiy rejim uchun
STATE_FILE = "ema_state.json"        # takroriy alertni oldini olish
META_FILE = "ticker_meta.json"       # tiker -> {id, name, sector}
OVERRIDES_FILE = "ticker_overrides.json"  # qo'lda ID: {"UZINP": 57}
DATA_FILE = "docs/data.json"         # veb-sahifa o'qiydigan fayl
SUB_FILE = "subscribers.json"        # botga Start bosganlar: {"offset": N, "chats": [id, ...]}
API = "https://api.goinvest.uz/api"
MAX_ID = 1000
PAUSE = 0.7
TRIES = 4
DASH_URL = os.getenv("DASH_URL", "https://sardor9.github.io/ema-cross-alert/")   # dashboard manzili
TG_TOKEN = os.getenv("TG_TOKEN", "")
TG_CHAT_ID = os.getenv("TG_CHAT_ID", "")
# --------------------------------------------

SESSION = requests.Session()
SESSION.headers["User-Agent"] = "ema-cross-alert/3.0"


def get_json(url, params=None):
    last = None
    for i in range(TRIES):
        try:
            r = SESSION.get(url, params=params, timeout=(10, 45))
            r.raise_for_status()
            return r.json()
        except requests.RequestException as e:
            last = e
            if i < TRIES - 1:
                time.sleep(5 * (i + 1))
    raise last


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data, **kw):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, sort_keys=True, **kw)


def discover_ids(wanted, meta, full=False):
    """Stock/{id}/ ni aylanib, tiker -> {id, name, sector} jadvalini to'ldiradi."""
    missing = set(wanted) - set(meta)
    known = {v["id"] for v in meta.values() if isinstance(v, dict) and "id" in v}
    misses, stats, last_ok = 0, {}, 0
    for i in range(1, MAX_ID + 1):
        if not missing and not full:
            break
        if i in known:
            misses = 0
            continue
        r = None
        for a in range(3):                          # 429/5xx bo'lsa qayta uriniladi
            try:
                r = SESSION.get(f"{API}/webapp/v1/stock/Stock/{i}/", timeout=(10, 30))
            except requests.RequestException:
                r = None
                time.sleep(3)
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(4 * (a + 1))
                continue
            break
        code = r.status_code if r is not None else "xato"
        stats[code] = stats.get(code, 0) + 1
        if code != 200:
            time.sleep(0.2)
            if code == 404:
                misses += 1
                if not full and misses >= 150 and i > 100:       # ketma-ket 150 ta bo'sh ID — tugadi
                    break
            continue
        try:
            d = r.json()
        except ValueError:
            continue
        misses, last_ok = 0, i
        tk = d.get("ticker")
        if tk:
            meta[tk] = {"id": d["id"],
                        "name": d.get("short_title") or d.get("title") or tk,
                        "sector": d.get("category") or ""}
            missing.discard(tk)
            print(f"  ID {i}: {tk}")
        time.sleep(0.4)
    print(f"ID qidirish tugadi: oxirgi topilgan ID {last_ok}, status kodlar {stats}")
    if missing:
        print("Topilmadi:", ", ".join(sorted(missing)))
    return meta


def all_tickers(meta):
    """Asosiy ro'yxat + GoInvest'dan topilgan barcha aksiyalar (obligatsiyalarsiz)."""
    extra = [t for t, v in meta.items()
             if t not in TICKERS and re.fullmatch(r"[A-Z]{4,5}", t)
             and "obligat" not in v.get("name", "").lower()]
    return TICKERS + sorted(extra)


def apply_overrides(meta):
    """ticker_overrides.json dagi qo'lda berilgan ID'larni qo'shadi."""
    for t, i in load_json(OVERRIDES_FILE, {}).items():
        if t in meta and meta[t].get("id") == i:
            continue
        name = t
        try:
            d = get_json(f"{API}/webapp/v1/stock/Stock/{i}/")
            name = d.get("short_title") or d.get("title") or t
        except Exception:
            pass
        meta[t] = {"id": int(i), "name": name, "sector": ""}
    return meta


class ShortHistory(Exception):
    pass


def get_rows(stock_id):
    """Kunlik shamlar (eskidan yangiga): sana, OHLC, hajm."""
    j = get_json(f"{API}/app/v1/stock/StockGraphData/",
                 {"stock": stock_id, "limit": LIMIT, "date": "d"})
    rows = [r for r in j["results"] if r.get("closing_price") is not None]
    traded = [r for r in rows if r.get("volume")]      # savdosiz (volume yo'q) shamlar, masalan bugungi bo'sh sham
    if len(traded) >= LONG + 2:
        rows = traded
    rows.sort(key=lambda r: r["date_"])
    return rows


def ema(values, n):
    k = 2 / (n + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def analyze(t, m, rows):
    closes = [float(r["closing_price"]) for r in rows]
    dates = [r["date_"] for r in rows]
    num = lambda r, k: float(r[k]) if r.get(k) is not None else float(r["closing_price"])
    s, l = ema(closes, SHORT), ema(closes, LONG)
    n = len(closes) - 1
    last = None
    for i in range(n, LONG - 1, -1):               # isinish davridan oldingi soxta cross'larni o'tkazib yuboramiz
        if s[i - 1] <= l[i - 1] and s[i] > l[i]:
            last = ("up", i); break
        if s[i - 1] >= l[i - 1] and s[i] < l[i]:
            last = ("down", i); break
    prev = closes[-2]
    r = lambda arr: [round(x, 2) for x in arr[-SERIES_N:]]
    return {
        "t": t, "name": m.get("name", t), "sector": m.get("sector", ""),
        "last": round(closes[-1], 2), "chg": round((closes[-1] / prev - 1) * 100, 2) if prev else 0,
        "ema_s": round(s[-1], 2), "ema_l": round(l[-1], 2), "above": s[-1] > l[-1],
        "cross": last[0] if last else None,
        "cross_date": dates[last[1]] if last else None,
        "ago": (n - last[1]) if last else None,
        "date": dates[-1], "bars": len(closes),
        "dates": dates[-SERIES_N:], "c": r(closes), "s": r(s), "l": r(l),
        "o": r([num(x, "opening_price") for x in rows]),
        "hi": r([num(x, "highest_price") for x in rows]),
        "lw": r([num(x, "lowest_price") for x in rows]),
        "v": [int(x.get("volume") or 0) for x in rows[-SERIES_N:]],
    }


def tg_api(method, **params):
    r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", json=params, timeout=30)
    return r.json()


def send_one(c, text, ticker=None):
    url = DASH_URL + (f"#{ticker}" if ticker else "")
    btn = {"text": "📊 Dashboard'ni ochish"}
    btn.update({"url": url} if str(c).startswith("-") else {"web_app": {"url": url}})   # shaxsiy chatda Mini App, guruhda havola
    try:
        r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                          json={"chat_id": c, "text": text, "reply_markup": {"inline_keyboard": [[btn]]}}, timeout=20)
        if not r.ok:                               # masalan: "chat not found" yoki "bot was blocked"
            print(f"Telegram xato ({c}): {r.status_code} {r.text[:150]}", file=sys.stderr)
    except requests.RequestException as e:
        print(f"Telegram xato ({c}): {e}", file=sys.stderr)


def all_chats():
    """Secret'dagi ID'lar (vergul bilan) + botga Start bosganlar."""
    ids = [c.strip() for c in TG_CHAT_ID.replace(";", ",").split(",") if c.strip()]
    ids += [str(c) for c in load_json(SUB_FILE, {}).get("chats", [])]
    return list(dict.fromkeys(ids))


def send_tg(text, ticker=None):
    chats = all_chats()
    if not TG_TOKEN or not chats:
        print("[TG sozlanmagan]", text)
        return
    for c in chats:
        send_one(c, text, ticker)


def fresh_signals_text():
    items = load_json(DATA_FILE, {}).get("items", [])
    fresh = sorted((x for x in items if x.get("cross") and x["ago"] <= 3 and not x.get("old")), key=lambda x: x["ago"])
    if not fresh:
        return "Hozircha yangi cross yo'q."
    return "Oxirgi signallar:\n" + "\n".join(
        f"{'🟢' if x['cross'] == 'up' else '🔴'} {x['t']} — {'yuqoriga' if x['cross'] == 'up' else 'pastga'} "
        f"({'bugun' if x['ago'] == 0 else str(x['ago']) + ' sham oldin'})" for x in fresh[:12])


def sync_subscribers():
    """getUpdates orqali /start, /stop, /signals buyruqlarini qayta ishlaydi."""
    if not TG_TOKEN:
        print("TG_TOKEN yo'q")
        return
    sub = load_json(SUB_FILE, {"offset": 0, "chats": []})
    chats = [int(c) for c in sub.get("chats", [])]
    res = tg_api("getUpdates", offset=sub.get("offset", 0), timeout=0, allowed_updates=["message", "my_chat_member"])
    if not res.get("ok"):
        print("getUpdates xato:", res, file=sys.stderr)
        return
    replies = []
    for u in res["result"]:
        sub["offset"] = u["update_id"] + 1
        m = u.get("message")
        if m and m["chat"]["type"] == "private":
            cid, txt = m["chat"]["id"], (m.get("text") or "").strip().lower()
            if txt.startswith("/start"):
                if cid not in chats:
                    chats.append(cid)
                replies.append((cid, "✅ Obuna boʻldingiz! Har kuni EMA 9/26 cross signallari shu yerga keladi.\n"
                                     "/signals — hozirgi signallar\n/stop — obunani bekor qilish\n\n" + fresh_signals_text()))
            elif txt.startswith("/stop"):
                chats = [c for c in chats if c != cid]
                replies.append((cid, "Obuna bekor qilindi. Qayta yoqish uchun /start bosing."))
            elif txt.startswith("/signals"):
                replies.append((cid, fresh_signals_text()))
        mc = u.get("my_chat_member")
        if mc:
            cid, status = mc["chat"]["id"], mc["new_chat_member"]["status"]
            if status in ("kicked", "left"):
                chats = [c for c in chats if c != cid]
            elif status in ("member", "administrator") and mc["chat"]["type"] != "private" and cid not in chats:
                chats.append(cid)                  # bot guruhga qo'shilsa, guruh ham obunachi
    sub["chats"] = chats
    save_json(SUB_FILE, sub, indent=1)
    for cid, text in replies:
        send_one(cid, text)
    print(f"Obunachilar: {len(chats)}, yangi buyruqlar: {len(replies)}")


def check_one(t, meta, st, crosses, items):
    if t not in meta:
        raise KeyError("GoInvest'da tiker topilmadi")
    rows = get_rows(meta[t]["id"])
    closes = rows
    if len(closes) < LONG + 2:
        raise ShortHistory(f"tarix yetarli emas ({len(closes)} sham)")
    it = analyze(t, meta[t], rows)
    age = (datetime.date.today() - datetime.date.fromisoformat(it["date"][:10])).days
    it["old"] = age > MAX_AGE
    items[t] = it
    sig = it["cross"] if it["ago"] == 0 and not it["old"] else None
    key = f"{sig}:{it['date']}"                    # bir xil sham uchun qayta yubormaslik
    if sig and st.get(t) != key:
        arrow = "🟢 YUQORIGA (EMA9 > EMA26)" if sig == "up" else "🔴 PASTGA (EMA9 < EMA26)"
        send_tg(f"EMA Cross: {t} · {it['name']}\n{arrow}\nNarx: {it['last']:,.2f} ({it['date']})", ticker=t)
        st[t] = key
        crosses.append(f"{t} {'▲' if sig == 'up' else '▼'}")
    print(f"{t}: {sig or 'cross yo‘q'} ({it['date']}, {len(closes)} sham)")


def run_pass(tickers, meta, st, crosses, items):
    """Ketma-ket 6 ta xatodan keyin to'xtaydi (server o'chiq bo'lsa vaqt ketmasligi uchun)."""
    failed, streak = [], 0
    for idx, t in enumerate(tickers):
        try:
            check_one(t, meta, st, crosses, items)
            streak = 0
        except ShortHistory as e:
            streak = 0
            print(f"{t}: {e}")
        except KeyError as e:
            failed.append(t)
            print(f"{t}: {e}", file=sys.stderr)
        except Exception as e:
            failed.append(t)
            streak += 1
            print(f"{t}: xato — {e}", file=sys.stderr)
            if streak >= 6:
                failed += tickers[idx + 1:]
                print("Ketma-ket 6 ta xato — to'xtatildi", file=sys.stderr)
                break
        time.sleep(PAUSE)
    return failed


def write_data(tickers, items, failed):
    old = {x["t"]: x for x in load_json(DATA_FILE, {}).get("items", [])}
    out = []
    for t in tickers:
        if t in items:
            out.append(items[t])
        elif t in old:                              # olinmagan tikerning eski ma'lumoti saqlanadi
            old[t]["stale"] = True
            out.append(old[t])
    save_json(DATA_FILE, {
        "updated": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "short": SHORT, "long": LONG, "items": out, "failed": failed,
    }, separators=(",", ":"))


def check_all():
    st = load_json(STATE_FILE, {})
    meta = load_json(META_FILE, {})
    meta = {k: v for k, v in meta.items() if isinstance(v, dict)}   # eski formatni tashlab yuboradi
    scan = meta.pop("_scan", {})
    meta = apply_overrides(meta)
    today = datetime.date.today()
    try:
        age = (today - datetime.date.fromisoformat(scan.get("full", "2000-01-01"))).days
    except ValueError:
        age = 999
    if age >= 7:                                   # yangi aksiyalar uchun haftasiga bir marta
        print("Barcha ID'lar skanerlanmoqda…")
        meta = discover_ids(TICKERS, meta, full=True)
        scan = {"full": today.isoformat()}
    tickers = all_tickers(meta)
    print(f"Tekshiriladi: {len(tickers)} ta aksiya")
    save_json(META_FILE, {**meta, "_scan": scan}, indent=1)
    crosses, items = [], {}
    failed = run_pass(tickers, meta, st, crosses, items)
    if failed and len(failed) < len(tickers):
        retry = [t for t in failed if t in meta]
        if retry:
            print(f"Qayta urinish: {len(retry)} ta tiker", file=sys.stderr)
            time.sleep(30)
            again = run_pass(retry, meta, st, crosses, items)
            failed = [t for t in failed if t not in retry] + again
    latest = max((it["date"] for it in items.values()), default="")
    send_sum = bool(crosses) or st.get("_summary") != latest or os.getenv("FORCE_SUMMARY") == "1"
    st["_summary"] = latest                        # bir kunlik maʼlumot uchun xulosa faqat bir marta yuboriladi
    save_json(STATE_FILE, st)
    write_data(tickers, items, failed)
    ok = len(items)
    summary = f"✅ EMA tekshiruvi tugadi: {ok}/{len(tickers)} aksiya tekshirildi."
    summary += f"\nCross: {', '.join(crosses)}" if crosses else "\nYangi cross yo'q."
    short = len(tickers) - len(items) - len(failed)
    if short > 0:
        summary += f"\nTarixi yetarli emas: {short} ta."
    if failed:
        summary += f"\n⚠️ Olinmadi: {', '.join(failed)}"
    if send_sum:
        send_tg(summary)
    if len(failed) == len(tickers):
        sys.exit(1)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--inspect", metavar="TICKER")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--subscribe", action="store_true")
    a = ap.parse_args()
    if a.inspect:
        meta = discover_ids([a.inspect], load_json(META_FILE, {}))
        m = meta.get(a.inspect)
        print("Meta:", m)
        if m:
            it = analyze(a.inspect, m, get_rows(m["id"]))
            print({k: v for k, v in it.items() if not isinstance(v, list)})
    elif a.subscribe:
        sync_subscribers()
    elif a.once:
        check_all()
    else:
        while True:
            check_all()
            time.sleep(CHECK_EVERY)
