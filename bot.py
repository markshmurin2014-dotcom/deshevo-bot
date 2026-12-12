"""Бот канала «ВБ, Озон и Яндекс маркет Дешево».

Запускается по расписанию в GitHub Actions (каждые ~5 минут), обрабатывает
нажатия кнопок владельца, раз в день собирает скидки из партнёрских фидов,
пишет черновики через LLM и публикует только после одобрения (до 3 в день).
"""
import hashlib
import html
import json
import os
import random
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import requests

MSK = timezone(timedelta(hours=3))


def env(name, default=""):
    value = os.environ.get(name, "").strip()
    return value or default


BOT_TOKEN = env("BOT_TOKEN")
OWNER_ID = int(env("OWNER_ID", "0"))
CHANNEL = env("CHANNEL", "@deshevo_mp_ru")
LLM_API_KEY = env("LLM_API_KEY")
LLM_BASE_URL = env("LLM_BASE_URL").rstrip("/")
LLM_MODEL = env("LLM_MODEL")
FEED_URLS = [u for u in re.split(r"[\s,]+", env("FEED_URLS")) if u]
CATEGORIES = [c.strip().lower() for c in env("CATEGORIES").split(",") if c.strip()]
MIN_DISCOUNT = int(env("MIN_DISCOUNT", "30"))
DIGEST_HOUR = int(env("DIGEST_HOUR", "8"))
SLOTS = sorted(int(h) for h in env("SLOTS", "10,14,19").split(","))
MIN_GAP_MIN = int(env("MIN_GAP_MIN", "90"))
MAX_POSTS_PER_DAY = 3
STATE_PATH = env("STATE_PATH", "data/state.json")
API = f"https://api.telegram.org/bot{BOT_TOKEN}"


# ---------- служебное ----------

def now():
    return datetime.now(MSK)


def esc(s):
    return html.escape(str(s), quote=True)


def money(x):
    return f"{int(round(x)):,}".replace(",", " ")


def to_num(s):
    if s is None:
        return None
    s = re.sub(r"[^\d.,]", "", s).replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def log_err(where, e):
    # В логи (они публичны) пишем только тип ошибки: в тексте могут быть секретные ссылки.
    print(f"[ошибка] {where}: {type(e).__name__}")


def tg(method, **params):
    try:
        r = requests.post(f"{API}/{method}", json=params, timeout=30)
        data = r.json()
    except (requests.RequestException, ValueError):
        raise RuntimeError(f"{method}: сетевая ошибка")
    if not data.get("ok"):
        raise RuntimeError(f"{method}: {data.get('description')}")
    return data["result"]


def notify(text):
    try:
        tg("sendMessage", chat_id=OWNER_ID, text=text[:4000], parse_mode="HTML",
           disable_web_page_preview=True)
    except Exception as e:  # noqa: BLE001
        log_err("notify", e)


# ---------- состояние ----------

def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            s = json.load(f)
    except FileNotFoundError:
        s = {}
    s.setdefault("offset", 0)
    s.setdefault("cands", {})
    s.setdefault("drafts", {})
    s.setdefault("published", [])
    s.setdefault("seen", [])
    s.setdefault("digest_date", "")
    s.setdefault("slots", {"date": "", "done": []})
    s.setdefault("last_pub", 0)
    return s


def save_state(s):
    # не даём файлу расти бесконечно
    for key in ("cands", "drafts"):
        items = list(s[key].items())
        if len(items) > 300:
            s[key] = dict(items[-300:])
    s["seen"] = s["seen"][-5000:]
    s["published"] = s["published"][-200:]
    os.makedirs(os.path.dirname(STATE_PATH) or ".", exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_PATH)


# ---------- товары ----------

def cand_id(url):
    return hashlib.sha1(url.encode()).hexdigest()[:8]


def marketplace(url):
    host = urlparse(url).netloc.lower()
    if "wildberries" in host or host.endswith("wb.ru"):
        return "Wildberries"
    if "ozon" in host:
        return "Ozon"
    if "yandex" in host:
        return "Яндекс Маркете"
    return "маркетплейсе"


def make_cand(url, name, price, old, photo=""):
    return {
        "id": cand_id(url), "url": url, "name": name.strip()[:120],
        "price": price, "old": old, "photo": photo or "",
        "pct": round((old - price) / old * 100),
    }


def offer_to_cand(el):
    if el.get("available") == "false":
        return None
    price = to_num(el.findtext("price"))
    old = to_num(el.findtext("oldprice"))
    url = (el.findtext("url") or "").strip()
    name = (el.findtext("name")
            or " ".join(filter(None, [el.findtext("vendor"), el.findtext("model")]))).strip()
    if not (price and old and url and name) or old <= price:
        return None
    pct = round((old - price) / old * 100)
    if pct < MIN_DISCOUNT or pct > 90:  # >90% почти всегда ошибка или фейк
        return None
    if CATEGORIES and not any(k in name.lower() for k in CATEGORIES):
        return None
    return make_cand(url, name, price, old, (el.findtext("picture") or "").strip())


def feed_candidates(url, limit=60, max_seconds=100):
    out, deadline = [], time.time() + max_seconds
    with requests.get(url, stream=True, timeout=60) as r:
        r.raise_for_status()
        r.raw.decode_content = True
        for _, el in ET.iterparse(r.raw, events=("end",)):
            if el.tag != "offer":
                continue
            c = offer_to_cand(el)
            el.clear()
            if c:
                out.append(c)
            if len(out) >= limit or time.time() > deadline:
                break
    return out


# ---------- тексты ----------

def llm_body(c):
    if LLM_API_KEY and LLM_BASE_URL and LLM_MODEL:
        facts = {"товар": c["name"], "цена": c["price"], "старая_цена": c["old"],
                 "скидка_процентов": c["pct"]}
        try:
            r = requests.post(
                f"{LLM_BASE_URL}/chat/completions",
                headers={"Authorization": f"Bearer {LLM_API_KEY}"},
                json={
                    "model": LLM_MODEL, "temperature": 0.8, "max_tokens": 400,
                    "messages": [
                        {"role": "system", "content": (
                            "Ты редактор Telegram-канала о выгодных покупках на маркетплейсах. "
                            "Пиши по-русски, живо и коротко: 2–3 предложения, до 350 символов, "
                            "1–2 эмодзи. Используй ТОЛЬКО переданные факты. Не выдумывай "
                            "характеристики, отзывы, рейтинг и сроки акции. Не пиши цену, "
                            "ссылку и слово «Реклама» — их добавит система. Верни только текст.")},
                        {"role": "user", "content": json.dumps(facts, ensure_ascii=False)},
                    ],
                },
                timeout=90,
            )
            r.raise_for_status()
            text = r.json()["choices"][0]["message"]["content"].strip()
            if text:
                return text
        except Exception as e:  # noqa: BLE001
            log_err("LLM", e)
    return f"Скидка {c['pct']}% — хорошая цена на этот товар. Успейте забрать, пока не подорожало."


def compose(c, body):
    name = esc(c["name"][:100])
    head = f"🔥 <b>{name}</b>"
    price = f"💰 <b>{money(c['price'])} ₽</b> <s>{money(c['old'])} ₽</s> (−{c['pct']}%)"
    link = f'🛒 <a href="{esc(c["url"])}">Купить на {marketplace(c["url"])}</a>'
    footer = "<i>Реклама</i>"
    body = body.strip()
    while True:
        post = "\n\n".join([head, esc(body), price, link, footer])
        if len(post) <= 1000 or len(body) < 20:
            return post
        body = body[:-20]


def new_draft(c):
    return {"text": compose(c, llm_body(c)), "photo": c["photo"], "status": "draft",
            "queued_at": 0}


# ---------- отправка карточек ----------

def send_card(photo, text, buttons):
    markup = {"inline_keyboard": [buttons]}
    if photo:
        try:
            return tg("sendPhoto", chat_id=OWNER_ID, photo=photo, caption=text[:1024],
                      parse_mode="HTML", reply_markup=markup)
        except RuntimeError:
            pass  # битая ссылка на фото — отправим без него
    return tg("sendMessage", chat_id=OWNER_ID, text=text[:4096], parse_mode="HTML",
              reply_markup=markup, disable_web_page_preview=True)


def cand_card(c):
    text = (f"<b>{esc(c['name'])}</b>\n💰 {money(c['price'])} ₽ (было {money(c['old'])} ₽, "
            f"−{c['pct']}%)\n{esc(c['url'])}")
    send_card(c["photo"], text, [
        {"text": "✅ В пост", "callback_data": f"ok:{c['id']}"},
        {"text": "❌ Пропустить", "callback_data": f"no:{c['id']}"},
    ])


def draft_card(cid, d):
    send_card(d["photo"], d["text"], [
        {"text": "📤 В очередь", "callback_data": f"q:{cid}"},
        {"text": "🔄 Переписать", "callback_data": f"re:{cid}"},
        {"text": "🗑 Отклонить", "callback_data": f"x:{cid}"},
    ])


def strip_buttons(q):
    try:
        tg("editMessageReplyMarkup", chat_id=q["message"]["chat"]["id"],
           message_id=q["message"]["message_id"], reply_markup={"inline_keyboard": []})
    except Exception:  # noqa: BLE001
        pass


# ---------- подборка ----------

def build_digest(state):
    if not FEED_URLS:
        notify("Фиды товаров не подключены. Пока добавляйте товары вручную:\n"
               "<code>/add ссылка | название | цена | старая цена | ссылка на фото</code>")
        return
    found = []
    for url in FEED_URLS:
        try:
            found += feed_candidates(url)
        except Exception as e:  # noqa: BLE001
            log_err("фид", e)
    seen = set(state["seen"])
    fresh = [c for c in found if c["id"] not in seen]
    random.shuffle(fresh)
    picked = fresh[:6]
    if not picked:
        notify("Новых подходящих товаров не нашлось. Проверьте категории и фиды или "
               "добавьте товар вручную через /add.")
        return
    notify(f"☀️ Подборка на сегодня: {len(picked)} шт. Нажмите «✅ В пост» на нужных.")
    for c in picked:
        state["cands"][c["id"]] = c
        state["seen"].append(c["id"])
        cand_card(c)


# ---------- публикация ----------

def published_today(state):
    today = now().strftime("%Y-%m-%d")
    return sum(1 for p in state["published"] if p.startswith(today))


def queued(state):
    items = [(d["queued_at"], i) for i, d in state["drafts"].items() if d["status"] == "queued"]
    return [i for _, i in sorted(items)]


def publish_one(state):
    if published_today(state) >= MAX_POSTS_PER_DAY:
        return False
    queue = queued(state)
    if not queue:
        return False
    cid = queue[0]
    d = state["drafts"][cid]
    try:
        if d["photo"]:
            try:
                tg("sendPhoto", chat_id=CHANNEL, photo=d["photo"], caption=d["text"][:1024],
                   parse_mode="HTML")
            except RuntimeError:
                tg("sendMessage", chat_id=CHANNEL, text=d["text"], parse_mode="HTML",
                   disable_web_page_preview=False)
        else:
            tg("sendMessage", chat_id=CHANNEL, text=d["text"], parse_mode="HTML",
               disable_web_page_preview=False)
    except Exception as e:  # noqa: BLE001
        log_err("публикация", e)
        d["status"] = "failed"
        notify(f"Не удалось опубликовать пост {cid}: {e}. Проверьте /checkchannel.")
        return False
    d["status"] = "published"
    state["published"].append(now().strftime("%Y-%m-%d %H:%M"))
    state["last_pub"] = time.time()
    notify(f"✅ Опубликовано в {CHANNEL} ({published_today(state)}/{MAX_POSTS_PER_DAY} сегодня).")
    return True


def maybe_publish(state):
    n = now()
    today = n.strftime("%Y-%m-%d")
    if state["slots"]["date"] != today:
        state["slots"] = {"date": today, "done": []}
    if not queued(state):
        return
    if time.time() - state["last_pub"] < MIN_GAP_MIN * 60:
        return
    for h in SLOTS:
        if h <= n.hour and h not in state["slots"]["done"]:
            if publish_one(state):
                state["slots"]["done"].append(h)
            return


# ---------- команды и кнопки ----------

HELP = (
    "Команды:\n"
    "/collect — собрать подборку сейчас\n"
    "/add ссылка | название | цена | старая цена | ссылка на фото — добавить товар вручную\n"
    "/status — состояние\n"
    "/checkchannel — проверить права бота в канале"
)


def handle_message(m, state):
    text = (m.get("text") or "").strip()
    cmd, _, arg = text.partition(" ")
    cmd = cmd.split("@")[0].lower()
    if cmd in ("/start", "/help"):
        notify(HELP)
    elif cmd == "/status":
        notify(f"Сегодня опубликовано: {published_today(state)}/{MAX_POSTS_PER_DAY}\n"
               f"В очереди: {len(queued(state))}\n"
               f"Слоты: {', '.join(f'{h}:00' for h in SLOTS)} (МСК)")
    elif cmd == "/collect":
        build_digest(state)
    elif cmd == "/checkchannel":
        me = tg("getMe")["id"]
        mem = tg("getChatMember", chat_id=CHANNEL, user_id=me)
        ok = mem["status"] == "creator" or (
            mem["status"] == "administrator" and mem.get("can_post_messages"))
        notify(f"Бот может публиковать в {CHANNEL}." if ok else
               f"Бот не может публиковать в {CHANNEL}: сделайте его админом с правом публикации.")
    elif cmd == "/add":
        parts = [p.strip() for p in arg.split("|")]
        price = to_num(parts[2]) if len(parts) > 2 else None
        old = to_num(parts[3]) if len(parts) > 3 else None
        if len(parts) < 4 or not parts[0].startswith("http") or not price or not old or old <= price:
            notify("Формат: <code>/add ссылка | название | цена | старая цена | фото (необязательно)</code>\n"
                   "Старая цена должна быть больше новой.")
            return
        c = make_cand(parts[0], parts[1], price, old, parts[4] if len(parts) > 4 else "")
        state["cands"][c["id"]] = c
        cand_card(c)
    else:
        notify(HELP)


def handle_callback(q, state):
    try:
        tg("answerCallbackQuery", callback_query_id=q["id"])
    except Exception:  # noqa: BLE001
        pass
    action, _, cid = (q.get("data") or "").partition(":")
    c = state["cands"].get(cid)
    d = state["drafts"].get(cid)
    if action == "ok":
        strip_buttons(q)
        if not c:
            notify("Товар не найден, запустите /collect заново.")
        elif d:
            notify("Черновик по этому товару уже есть.")
        else:
            state["drafts"][cid] = new_draft(c)
            draft_card(cid, state["drafts"][cid])
    elif action == "no":
        strip_buttons(q)
    elif action == "re" and c:
        strip_buttons(q)
        state["drafts"][cid] = new_draft(c)
        draft_card(cid, state["drafts"][cid])
    elif action == "q" and d and d["status"] == "draft":
        strip_buttons(q)
        d["status"] = "queued"
        d["queued_at"] = time.time()
        notify(f"В очереди: {len(queued(state))}. Выйдет в ближайший слот "
               f"({', '.join(f'{h}:00' for h in SLOTS)} МСК).")
    elif action == "x" and d:
        strip_buttons(q)
        d["status"] = "rejected"


def poll(state):
    updates = tg("getUpdates", offset=state["offset"], timeout=0,
                 allowed_updates=["message", "callback_query"])
    for u in updates:
        state["offset"] = u["update_id"] + 1
        try:
            if "callback_query" in u:
                q = u["callback_query"]
                if q["from"]["id"] == OWNER_ID:
                    handle_callback(q, state)
            elif "message" in u:
                m = u["message"]
                if m.get("from", {}).get("id") == OWNER_ID and m["chat"]["type"] == "private":
                    handle_message(m, state)
            # всё остальное молча игнорируем: управлять ботом может только владелец
        except Exception as e:  # noqa: BLE001
            log_err("обработка обновления", e)
            notify(f"Ошибка: {type(e).__name__}. Попробуйте ещё раз.")


def scheduled(state):
    n = now()
    today = n.strftime("%Y-%m-%d")
    if n.hour >= DIGEST_HOUR and state["digest_date"] != today:
        state["digest_date"] = today
        build_digest(state)
    maybe_publish(state)


def main():
    if not BOT_TOKEN or not OWNER_ID:
        raise SystemExit("Не заданы BOT_TOKEN или OWNER_ID")
    state = load_state()
    try:
        poll(state)
        scheduled(state)
    finally:
        save_state(state)


if __name__ == "__main__":
    main()
