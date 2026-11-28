import hashlib
import hmac
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl
from urllib.request import Request, urlopen

import firebase_admin
from fastapi import Body, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from firebase_admin import credentials, firestore
from pydantic import BaseModel, Field

BOT_TOKEN = os.environ.get("BOT_TOKEN", "9022361491:AAEz6y0zvihhwkcZQOhm-1UXS_Q91Hmufzc")
BOT_USERNAME = os.environ.get("BOT_USERNAME", "MarketZOO_bot").lstrip("@")
WEBAPP_URL = os.environ.get("WEBAPP_URL", "").strip()
SUPPORT_ADMIN_ID = "8286892848"
VIP_FREE_BOOST_USER_IDS = {"8286892848"}

FIREBASE_CREDENTIALS_JSON = os.environ.get("FIREBASE_CREDENTIALS_JSON", "").strip()
FIREBASE_CRED_PATH = os.environ.get(
    "FIREBASE_CRED_PATH", "zoomarket-121d2-firebase-adminsdk-fbsvc-ac9a0145b5.json"
)

if not BOT_TOKEN:
    raise RuntimeError("Не задана переменная окружения BOT_TOKEN")

if not firebase_admin._apps:
    if FIREBASE_CREDENTIALS_JSON:
        cred_dict = json.loads(FIREBASE_CREDENTIALS_JSON)
        cred = credentials.Certificate(cred_dict)
    else:
        cred = credentials.Certificate(FIREBASE_CRED_PATH)
    firebase_admin.initialize_app(cred)

db = firestore.client()
app = FastAPI(title="ZooMarket API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return now_utc().isoformat()


def parse_iso_dt(val: Any) -> Optional[datetime]:
    if not val:
        return None
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    if isinstance(val, (int, float)):
        ts = float(val)
        if ts > 1e12:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def verify_telegram_init_data(init_data: str, bot_token: str) -> dict:
    if not init_data:
        raise HTTPException(status_code=401, detail="Missing initData")

    parsed = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        raise HTTPException(status_code=401, detail="Missing hash in initData")

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    calculated_hash = hmac.new(
        secret_key, data_check_string.encode(), hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(calculated_hash, received_hash):
        raise HTTPException(status_code=403, detail="Invalid initData signature")

    user_raw = parsed.get("user")
    return json.loads(user_raw) if user_raw else {}


def optional_tg_user(x_telegram_init_data: str = "") -> Optional[dict]:
    if not x_telegram_init_data:
        return None
    try:
        return verify_telegram_init_data(x_telegram_init_data, BOT_TOKEN)
    except HTTPException:
        return None


def tg_api_call(method: str, payload: Dict[str, Any], timeout: int = 10) -> Dict[str, Any]:
    if not BOT_TOKEN:
        return {"ok": False}
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    try:
        req = Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return {"ok": False}


def send_telegram_message(chat_id: str, text: str, reply_markup: Optional[dict] = None) -> bool:
    clean_chat = str(chat_id or "").strip()
    if not clean_chat or not BOT_TOKEN:
        return False
    payload: Dict[str, Any] = {
        "chat_id": clean_chat,
        "text": text,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup

    body = tg_api_call("sendMessage", payload, timeout=8)
    return bool(body.get("ok"))


def resolve_telegram_chat_id(
    user_id: Optional[str] = None,
    username: Optional[str] = None,
) -> Optional[str]:
    clean_id = str(user_id or "").strip()
    if clean_id.isdigit():
        return clean_id

    clean_user = str(username or "").lstrip("@").strip().lower()
    if not clean_user:
        return None

    try:
        pref_snap = db.collection("notification_preferences").document(f"user_{clean_user}").get()
        if pref_snap.exists:
            pdata = pref_snap.to_dict() or {}
            uid = str(pdata.get("user_id") or "").strip()
            if uid.isdigit():
                return uid
    except Exception:
        pass

    try:
        for col in ("ads", "shop_orders", "grooming_bookings", "vet_appointments", "user_profiles"):
            for doc in db.collection(col).limit(200).stream():
                d = doc.to_dict() or {}
                for id_key, u_key in (
                    ("user_id", "username"),
                    ("owner_id", "owner_username"),
                    ("seller_id", "seller_username"),
                    ("author_id", "author_username"),
                    ("groomer_id", "groomer_username"),
                    ("vet_id", "vet_username"),
                    ("buyer_id", "buyer_username"),
                    ("client_id", "client_username"),
                ):
                    u_val = str(d.get(u_key) or "").lstrip("@").strip().lower()
                    i_val = str(d.get(id_key) or "").strip()
                    if u_val == clean_user and i_val.isdigit():
                        return i_val
    except Exception:
        pass

    return None


def parse_price_number(price_val: Any) -> float:
    cleaned = "".join(ch for ch in str(price_val or "") if ch.isdigit() or ch in ".,").replace(",", ".")
    try:
        return float(cleaned) if cleaned else 0.0
    except ValueError:
        return 0.0


def format_price_string(price_val: Optional[str], currency_val: Optional[str]) -> str:
    p = (price_val or "").strip()
    c = (currency_val or "").strip()
    if p and c and c.lower() not in p.lower():
        return f"{p} {c}".strip()
    return p or c


def is_user_verified(user_id: Optional[str]) -> bool:
    clean_id = str(user_id or "").strip()
    if not clean_id:
        return False
    try:
        snap = db.collection("user_profiles").document(clean_id).get()
        if not snap.exists:
            return False
        pdata = snap.to_dict() or {}
        if not pdata.get("is_verified"):
            return False
        until_dt = parse_iso_dt(pdata.get("verified_until"))
        if until_dt and until_dt <= now_utc():
            return False
        return True
    except Exception:
        return False


def get_user_referral_bonus_hours(user_id: Optional[str]) -> int:
    clean_id = str(user_id or "").strip()
    if not clean_id:
        return 0
    try:
        snap = db.collection("referrals").document(clean_id).get()
        if snap.exists:
            return max(0, int((snap.to_dict() or {}).get("bonus_boost_hours") or 0))
    except Exception:
        pass
    return 0


def award_referral_activation(user_id: str, username: str = "", full_name: str = "") -> None:
    clean_id = str(user_id or "").strip()
    if not clean_id:
        return
    try:
        user_ref = db.collection("referrals").document(clean_id)
        snap = user_ref.get()
        if not snap.exists:
            return
        udata = snap.to_dict() or {}
        referrer_id = str(udata.get("referred_by") or "").strip()
        if not referrer_id or referrer_id == clean_id or udata.get("activation_rewarded"):
            return

        user_ref.set(
            {
                "activation_rewarded": True,
                "activated_at": iso_now(),
                "username": username or udata.get("username") or "",
                "full_name": full_name or udata.get("full_name") or "",
            },
            merge=True,
        )

        ref_doc = db.collection("referrals").document(referrer_id)
        ref_snap = ref_doc.get()
        rdata = ref_snap.to_dict() or {}
        invited_list = rdata.get("invited_users") or []
        updated_invited = []
        found = False
        for item in invited_list:
            if str(item.get("user_id")) == clean_id:
                item["is_active"] = True
                item["activated_at"] = iso_now()
                found = True
            updated_invited.append(item)
        if not found:
            updated_invited.append(
                {
                    "user_id": clean_id,
                    "username": username,
                    "full_name": full_name or f"ID {clean_id}",
                    "joined_at": iso_now(),
                    "is_active": True,
                }
            )

        active_count = sum(1 for x in updated_invited if x.get("is_active"))
        bonus_hours = int(rdata.get("bonus_boost_hours") or 0) + 24
        ref_doc.set(
            {
                "user_id": referrer_id,
                "invited_users": updated_invited[-100:],
                "invited_count": len(updated_invited),
                "active_count": active_count,
                "bonus_boost_hours": bonus_hours,
                "updated_at": iso_now(),
            },
            merge=True,
        )
        send_telegram_message(
            referrer_id,
            f"🎁 Ваш приглашённый друг проявил активность в ЗооМаркете!\n"
            f"Вам начислено +24 часа бесплатного поднятия в топ (доступно: {bonus_hours} ч.).",
        )
    except Exception:
        pass


# --- Pydantic Models ---

class AdCreate(BaseModel):
    kind: str
    title: str
    category: str
    price: str = ""
    currency: str = "руб."
    stock: Optional[int] = 1
    low_stock_threshold: Optional[int] = 2
    city: str = ""
    description: str = ""
    phone: str = ""
    contact: str = "Telegram"
    photos: List[str] = Field(default_factory=list)
    is_urgent: bool = False
    urgent_type: Optional[str] = ""
    is_lost_found: bool = False
    lost_found_status: Optional[str] = ""
    lost_found_area: Optional[str] = ""
    lost_found_marks: Optional[str] = ""
    is_shop: bool = False
    shop_id: Optional[str] = None
    shop_name: Optional[str] = None
    is_grooming: bool = False
    grooming_dates: List[str] = Field(default_factory=list)
    grooming_times: List[str] = Field(default_factory=list)
    grooming_schedule_by_date: Dict[str, List[str]] = Field(default_factory=dict)
    is_vet: bool = False
    vet_dates: List[str] = Field(default_factory=list)
    vet_times: List[str] = Field(default_factory=list)
    vet_schedule_by_date: Dict[str, List[str]] = Field(default_factory=dict)
    is_zoo: bool = False
    zoo_name: Optional[str] = None
    zoo_animals: Optional[str] = None
    zoo_hours: Optional[str] = None
    zoo_ticket_price: Optional[str] = None
    owner_id: Optional[str] = None
    owner_username: Optional[str] = None
    seller_id: Optional[str] = None
    seller_name: Optional[str] = None
    seller_username: Optional[str] = None


class AdUpdate(BaseModel):
    kind: Optional[str] = None
    title: Optional[str] = None
    category: Optional[str] = None
    price: Optional[str] = None
    currency: Optional[str] = None
    stock: Optional[int] = None
    low_stock_threshold: Optional[int] = None
    city: Optional[str] = None
    description: Optional[str] = None
    phone: Optional[str] = None
    contact: Optional[str] = None
    photos: Optional[List[str]] = None
    is_hidden: Optional[bool] = None
    status: Optional[str] = None
    is_urgent: Optional[bool] = None
    urgent_type: Optional[str] = None
    is_lost_found: Optional[bool] = None
    lost_found_status: Optional[str] = None
    lost_found_area: Optional[str] = None
    lost_found_marks: Optional[str] = None
    is_shop: Optional[bool] = None
    is_grooming: Optional[bool] = None
    grooming_dates: Optional[List[str]] = None
    grooming_times: Optional[List[str]] = None
    grooming_schedule_by_date: Optional[Dict[str, List[str]]] = None
    is_vet: Optional[bool] = None
    vet_dates: Optional[List[str]] = None
    vet_times: Optional[List[str]] = None
    vet_schedule_by_date: Optional[Dict[str, List[str]]] = None
    is_zoo: Optional[bool] = None
    zoo_name: Optional[str] = None
    zoo_animals: Optional[str] = None
    zoo_hours: Optional[str] = None
    zoo_ticket_price: Optional[str] = None


STAR_BOOST_PLANS: Dict[str, Dict[str, Any]] = {
    "paid_24h": {"label": "24 часа (общий топ)", "hours": 24, "stars": 5, "scope": "global"},
    "paid_72h": {"label": "3 дня (общий топ)", "hours": 72, "stars": 15, "scope": "global"},
    "paid_168h": {"label": "7 дней (общий топ)", "hours": 168, "stars": 45, "scope": "global"},
    "paid_336h": {"label": "14 дней (общий топ)", "hours": 336, "stars": 100, "scope": "global"},
    "cat_72h": {"label": "3 дня (топ в категории)", "hours": 72, "stars": 10, "scope": "category"},
    "city_72h": {"label": "3 дня (топ в городе)", "hours": 72, "stars": 10, "scope": "city"},
    "vip_24h": {"label": "VIP-витрина / Товар дня (24 ч)", "hours": 24, "stars": 25, "scope": "vip"},
    "vip_72h": {"label": "VIP-витрина / Товар дня (3 дня)", "hours": 72, "stars": 60, "scope": "vip"},
}

VERIFIED_BADGE_STARS = 35
VERIFIED_BADGE_DAYS = 30

BANNER_PLANS: Dict[str, Dict[str, Any]] = {
    "banner_1d": {"label": "Баннер на 1 сутки", "days": 1, "stars": 20},
    "banner_7d": {"label": "Баннер на 7 дней", "days": 7, "stars": 50},
    "banner_14d": {"label": "Баннер на 14 дней", "days": 14, "stars": 70},
    "banner_30d": {"label": "Баннер на 30 дней", "days": 30, "stars": 100},
}

BANNER_ALLOWED_ROLES = {"vet", "grooming", "shop", "zoo", "admin"}


class BannerCreate(BaseModel):
    title: str
    subtitle: str = ""
    badge_text: str = ""
    cta_text: str = "Подробнее"
    link_url: str = ""
    target_category: str = ""
    target_ad_id: str = ""
    image_url: str = ""
    plan_id: str = "banner_1d"
    account_type: str = "shop"
    stars_payment_charge_id: Optional[str] = None


class BoostRequest(BaseModel):
    hours: int = 24
    is_paid: bool = False
    plan_id: Optional[str] = None
    boost_scope: Optional[str] = "global"
    auto_renew: bool = False
    use_referral_bonus: bool = False
    stars_payment_charge_id: Optional[str] = None
    boosted_at: Optional[str] = None
    boosted_until: Optional[str] = None


class StarsInvoiceRequest(BaseModel):
    plan_id: str


class SupportMessageRequest(BaseModel):
    message: str
    section: Optional[str] = ""
    user_id: Optional[str] = None
    username: Optional[str] = None
    full_name: Optional[str] = None


class ReferralRegisterRequest(BaseModel):
    referrer_id: str
    user_id: Optional[str] = None
    username: Optional[str] = None
    full_name: Optional[str] = None


def create_stars_invoice_link(
    title: str,
    description: str,
    payload: str,
    stars_amount: int,
) -> str:
    body = {
        "title": title[:32],
        "description": description[:255],
        "payload": payload[:128],
        "provider_token": "",
        "currency": "XTR",
        "prices": [{"label": title[:32], "amount": int(stars_amount)}],
    }
    data = tg_api_call("createInvoiceLink", body, timeout=10)
    if not data.get("ok") or not data.get("result"):
        raise HTTPException(
            status_code=502,
            detail=f"Не удалось создать счёт в Telegram Stars: {data.get('description', 'unknown error')}",
        )
    return str(data["result"])


class ReviewCreate(BaseModel):
    rating: int = Field(ge=1, le=5)
    text: str
    author_name: Optional[str] = None


class OrderItemModel(BaseModel):
    ad_id: Optional[str] = None
    shop_id: Optional[str] = None
    shop_name: Optional[str] = None
    owner_id: Optional[str] = None
    owner_username: Optional[str] = None
    title: str
    price: Optional[str] = "0"
    unit_price: Optional[float] = 0.0
    category: Optional[str] = ""
    max_stock: Optional[int] = None
    qty: int = Field(ge=1)


class ShopOrderCreate(BaseModel):
    shop_id: Optional[str] = None
    shop_name: Optional[str] = "Магазин"
    owner_id: Optional[str] = None
    owner_username: Optional[str] = None
    buyer_id: Optional[str] = None
    buyer_username: Optional[str] = None
    buyer_name: str
    buyer_phone: str
    delivery_type: str = "Самовывоз"
    delivery_address: str = ""
    comment: str = ""
    items: List[OrderItemModel]


class GroomingBookingCreate(BaseModel):
    ad_id: Optional[str] = None
    groomer_id: Optional[str] = None
    groomer_name: Optional[str] = "Мастер"
    groomer_phone: Optional[str] = ""
    groomer_username: Optional[str] = None
    owner_id: Optional[str] = None
    owner_username: Optional[str] = None
    service_title: Optional[str] = "Груминг"
    date: str
    time: str
    pet_breed: Optional[str] = ""
    duration: Optional[str] = "90 мин"
    pet_and_tasks: str
    client_id: Optional[str] = None
    client_username: Optional[str] = None
    client_name: str
    client_phone: str


class GroomingCancelBody(BaseModel):
    cancelled_by: Optional[str] = None


class VetAppointmentCreate(BaseModel):
    ad_id: Optional[str] = None
    vet_id: Optional[str] = None
    vet_name: Optional[str] = "Ветеринар"
    vet_phone: Optional[str] = ""
    vet_username: Optional[str] = None
    owner_id: Optional[str] = None
    owner_username: Optional[str] = None
    service_title: Optional[str] = "Приём ветеринара"
    date: str
    time: str
    pet_species: str
    pet_weight: Optional[str] = ""
    problem: str
    client_id: Optional[str] = None
    client_username: Optional[str] = None
    client_name: str
    client_phone: str


class StatusUpdateBody(BaseModel):
    status: str


class NotificationPreferencesBody(BaseModel):
    user_id: Optional[str] = None
    username: Optional[str] = None
    preferences: Dict[str, bool] = Field(default_factory=dict)


class NotificationDispatchBody(BaseModel):
    event: str
    target_user_id: Optional[str] = None
    target_username: Optional[str] = None
    actor_id: Optional[str] = None
    actor_username: Optional[str] = None
    actor_name: Optional[str] = None
    preferences: Dict[str, bool] = Field(default_factory=dict)
    data: Dict[str, Any] = Field(default_factory=dict)


# --- Routes ---

def _handle_bot_message(msg: Dict[str, Any]) -> None:
    chat = msg.get("chat") or {}
    chat_id = str(chat.get("id") or "").strip()
    from_u = msg.get("from") or {}
    user_id = str(from_u.get("id") or chat_id).strip()
    username = str(from_u.get("username") or "").lstrip("@").strip()
    full_name = " ".join(
        p for p in [from_u.get("first_name"), from_u.get("last_name")] if p
    ).strip() or "Пользователь"
    text = str(msg.get("text") or "").strip()
    if not chat_id or not text:
        return

    # 1. Ответ техподдержки (админ 8286892848 отвечает reply на сообщение пользователя)
    if chat_id == SUPPORT_ADMIN_ID and msg.get("reply_to_message"):
        replied = msg["reply_to_message"]
        replied_text = str(replied.get("text") or "")
        target_uid = ""
        for line in replied_text.splitlines():
            if line.startswith("ID:"):
                candidate = line.replace("ID:", "").strip().split()[0]
                if candidate.isdigit():
                    target_uid = candidate
                    break
        if target_uid:
            sent = send_telegram_message(
                target_uid,
                f"🛠 Ответ техподдержки ЗооМаркета:\n\n{text}",
            )
            if sent:
                send_telegram_message(SUPPORT_ADMIN_ID, f"✅ Ответ доставлен пользователю (ID: {target_uid}).")
            else:
                send_telegram_message(SUPPORT_ADMIN_ID, f"⚠️ Не удалось доставить ответ пользователю {target_uid}.")
            return

    # 2. Если пользователь в режиме ожидания вопроса в техподдержку
    if chat_id != SUPPORT_ADMIN_ID and not text.startswith("/"):
        try:
            state_ref = db.collection("support_states").document(user_id)
            state_snap = state_ref.get()
            if state_snap.exists and (state_snap.to_dict() or {}).get("awaiting_message"):
                state_ref.set({"awaiting_message": False, "updated_at": iso_now()}, merge=True)
                uname_part = f" (@{username})" if username else ""
                admin_msg = (
                    f"🆘 Обращение в техподдержку ЗооМаркета\n"
                    f"От: {full_name}{uname_part}\n"
                    f"ID: {user_id}\n\n"
                    f"Сообщение:\n{text}\n\n"
                    f"↩️ Ответьте (Reply) на это сообщение, чтобы отправить ответ пользователю."
                )
                send_telegram_message(SUPPORT_ADMIN_ID, admin_msg)
                send_telegram_message(
                    chat_id,
                    "✅ Ваше сообщение передано в техподдержку! Мы ответим вам прямо в этом чате.",
                )
                return
        except Exception:
            pass

    # 3. Команды бота: /start, /my, /help, /support
    cmd_parts = text.split(maxsplit=1)
    cmd = cmd_parts[0].lower().split("@")[0]
    arg = cmd_parts[1].strip() if len(cmd_parts) > 1 else ""

    def build_app_markup(start_param: str = "") -> Optional[dict]:
        rows: List[List[dict]] = []
        if WEBAPP_URL:
            sep = "&" if "?" in WEBAPP_URL else "?"
            url = f"{WEBAPP_URL}{sep}startapp={start_param}" if start_param else WEBAPP_URL
            rows.append([{"text": "🐾 Открыть ЗооМаркет", "web_app": {"url": url}}])
        elif BOT_USERNAME:
            url = f"https://t.me/{BOT_USERNAME}?startapp={start_param}" if start_param else f"https://t.me/{BOT_USERNAME}"
            rows.append([{"text": "🐾 Открыть ЗооМаркет", "url": url}])
        rows.append([{"text": "🆘 Связаться с техподдержкой", "callback_data": "support_start"}])
        return {"inline_keyboard": rows} if rows else None

    if cmd == "/start":
        if arg.startswith("ref_"):
            ref_id = arg.replace("ref_", "", 1).strip()
            if ref_id.isdigit() and ref_id != user_id:
                try:
                    u_ref = db.collection("referrals").document(user_id)
                    if not u_ref.get().exists:
                        u_ref.set(
                            {
                                "user_id": user_id,
                                "username": username,
                                "full_name": full_name,
                                "referred_by": ref_id,
                                "activation_rewarded": False,
                                "created_at": iso_now(),
                            }
                        )
                        r_doc = db.collection("referrals").document(ref_id)
                        r_data = r_doc.get().to_dict() or {}
                        invited = r_data.get("invited_users") or []
                        if not any(str(x.get("user_id")) == user_id for x in invited):
                            invited.append(
                                {
                                    "user_id": user_id,
                                    "username": username,
                                    "full_name": full_name,
                                    "joined_at": iso_now(),
                                    "is_active": False,
                                }
                            )
                            r_doc.set(
                                {
                                    "user_id": ref_id,
                                    "invited_users": invited[-100:],
                                    "invited_count": len(invited),
                                    "updated_at": iso_now(),
                                },
                                merge=True,
                            )
                except Exception:
                    pass

        welcome = (
            "🐾 Добро пожаловать в ЗооМаркет!\n\n"
            "Здесь можно купить или отдать питомца, заказать зоотовары, записаться к грумеру или ветеринару, "
            "а также разместить срочное объявление о помощи или поиске питомца.\n\n"
            "Быстрые команды:\n"
            "• /my — мои объявления, заказы и записи\n"
            "• /help — подсказки по публикации, оплате и поддержке"
        )
        send_telegram_message(chat_id, welcome, reply_markup=build_app_markup())
        return

    if cmd == "/my":
        my_ads_cnt = 0
        try:
            for doc in db.collection("ads").stream():
                d = doc.to_dict() or {}
                if user_id in {
                    str(d.get("author_id") or ""),
                    str(d.get("owner_id") or ""),
                    str(d.get("seller_id") or ""),
                }:
                    my_ads_cnt += 1
        except Exception:
            pass
        send_telegram_message(
            chat_id,
            f"📋 Ваш кабинет в ЗооМаркете\n"
            f"Активных/созданных объявлений: {my_ads_cnt}\n\n"
            f"Нажмите кнопку ниже, чтобы перейти сразу в раздел «Мои объявления, заказы и записи»:",
            reply_markup=build_app_markup("my"),
        )
        return

    if cmd == "/id":
        send_telegram_message(
            chat_id,
            f"🆔 Ваш Telegram ID: {user_id}\n"
            f"Имя: {full_name}" + (f"\nUsername: @{username}" if username else ""),
        )
        return

    if cmd in ("/help", "/support"):
        help_text = (
            "ℹ️ Справка по ЗооМаркету:\n\n"
            "1. Размещение: откройте мини-приложение → вкладка «Разместить». Доступны режимы магазина, груминга, ветеринара, срочной помощи и поиска питомцев.\n"
            "2. Продвижение в топ: бесплатно 1 раз в 30 дней на 24 ч, либо за Telegram Stars (общий топ, категория, город или VIP-витрина).\n"
            "3. Рефералы: приглашайте друзей по ссылке из раздела «Профиль» и получайте +24 часа бесплатного поднятия в топ за каждого активного участника.\n\n"
            "Если возник вопрос или нужна помощь — нажмите кнопку «Связаться с техподдержкой» ниже:"
        )
        send_telegram_message(chat_id, help_text, reply_markup=build_app_markup())


@app.post("/api/telegram/webhook")
async def telegram_bot_webhook(update: Dict[str, Any] = Body(default_factory=dict)):
    pre_checkout = update.get("pre_checkout_query")
    if pre_checkout and pre_checkout.get("id"):
        tg_api_call(
            "answerPreCheckoutQuery",
            {"pre_checkout_query_id": pre_checkout["id"], "ok": True},
            timeout=8,
        )

    callback = update.get("callback_query")
    if callback:
        cb_id = callback.get("id")
        cb_data = str(callback.get("data") or "")
        from_u = callback.get("from") or {}
        uid = str(from_u.get("id") or "").strip()
        if cb_id:
            tg_api_call("answerCallbackQuery", {"callback_query_id": cb_id}, timeout=5)
        if cb_data == "support_start" and uid:
            db.collection("support_states").document(uid).set(
                {"awaiting_message": True, "updated_at": iso_now()},
                merge=True,
            )
            send_telegram_message(
                uid,
                "🆘 Напишите ваш вопрос или опишите проблему одним сообщением — оно сразу уйдёт в техподдержку ЗооМаркета.",
            )

    msg = update.get("message")
    if msg:
        _handle_bot_message(msg)

    return {"ok": True}


@app.get("/")
def root():
    return {"status": "ok", "service": "ZooMarket API", "bot_username": BOT_USERNAME}


@app.get("/api/health")
def health_check():
    return {
        "status": "ok",
        "service": "ZooMarket API",
        "timestamp": iso_now(),
        "bot_username": BOT_USERNAME,
    }


@app.get("/api/config")
def get_public_config():
    return {
        "bot_username": BOT_USERNAME,
        "boost_plans": STAR_BOOST_PLANS,
        "banner_plans": BANNER_PLANS,
        "verified_badge_stars": VERIFIED_BADGE_STARS,
        "verified_badge_days": VERIFIED_BADGE_DAYS,
    }


def infer_is_shop(data: Dict[str, Any]) -> bool:
    if data.get("is_shop") is True or data.get("shop") is True or data.get("shop_mode") is True:
        return True
    if str(data.get("is_shop") or "").strip().lower() in ("true", "1", "yes", "да", "shop", "store", "магазин"):
        return True
    if str(data.get("shop_name") or "").strip() or str(data.get("shop_id") or "").strip():
        return True
    seller_blob = f"{data.get('seller_name', '')} {data.get('author_name', '')} {data.get('seller_type', '')}".lower()
    if any(w in seller_blob for w in ("магазин", "зоомагазин", "shop", "store")):
        return True
    text_blob = f"{data.get('title', '')} {data.get('description', '')}".lower()
    if any(w in text_blob for w in ("[🏪 магазин]", "это магазин", "зоомагазин")):
        return True
    if str(data.get("category") or "").strip().lower() == "товары" and (
        "режим: предлагаю / продаю" in text_blob or str(data.get("kind") or "").strip().lower() == "зоотовар"
    ):
        return True
    return False


@app.get("/api/ads")
def get_ads(
    category: Optional[str] = None,
    q: Optional[str] = Query(default=None),
):
    verified_cache: Dict[str, bool] = {}
    docs = []
    for doc in db.collection("ads").stream():
        item = doc.to_dict() | {"id": doc.id}
        status_val = str(item.get("status") or "").strip().lower()
        if item.get("is_hidden") or status_val in ("hidden", "rejected", "deleted", "archived"):
            continue
        if not item.get("status"):
            item["status"] = "approved"
        if not item.get("is_shop") and infer_is_shop(item):
            item["is_shop"] = True
        owner_uid = str(item.get("owner_id") or item.get("seller_id") or item.get("author_id") or "").strip()
        if owner_uid:
            if owner_uid not in verified_cache:
                verified_cache[owner_uid] = is_user_verified(owner_uid)
            item["is_verified"] = verified_cache[owner_uid]
        docs.append(item)

    if category and category != "Все":
        docs = [x for x in docs if x.get("category") == category]

    if q:
        q_low = q.lower().strip()
        docs = [
            x
            for x in docs
            if q_low
            in f"{x.get('title', '')} {x.get('description', '')} {x.get('city', '')}".lower()
        ]

    return {"items": docs}


@app.post("/api/ads")
def create_ad(ad: AdCreate, x_telegram_init_data: str = Header(default="")):
    tg_user = verify_telegram_init_data(x_telegram_init_data, BOT_TOKEN)
    title = ad.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Title is required")

    tg_uid = str(tg_user.get("id") or "")
    tg_uname = str(tg_user.get("username") or "").lstrip("@")
    full_name = " ".join(
        part for part in [tg_user.get("first_name"), tg_user.get("last_name")] if part
    ).strip()

    stock_val = max(0, int(ad.stock)) if ad.stock is not None else 1
    threshold_val = max(0, int(ad.low_stock_threshold)) if ad.low_stock_threshold is not None else 2
    owner_id = (ad.owner_id or ad.seller_id or tg_uid).strip() or tg_uid
    owner_username = (ad.owner_username or ad.seller_username or tg_uname).lstrip("@").strip()
    seller_name = (ad.seller_name or ad.shop_name or full_name or "Мастер / Продавец").strip()
    resolved_is_shop = bool(ad.is_shop) or infer_is_shop({
        "is_shop": ad.is_shop,
        "shop_id": ad.shop_id,
        "shop_name": ad.shop_name,
        "seller_name": seller_name,
        "author_name": full_name,
        "title": title,
        "description": ad.description,
        "category": ad.category,
        "kind": ad.kind,
    })

    doc_data: Dict[str, Any] = {
        "kind": ad.kind,
        "title": title,
        "category": ad.category,
        "price": format_price_string(ad.price, ad.currency),
        "currency": ad.currency,
        "stock": stock_val,
        "low_stock_threshold": threshold_val,
        "city": ad.city.strip(),
        "description": ad.description.strip(),
        "phone": ad.phone.strip(),
        "contact": ad.contact,
        "photos": (ad.photos or [])[:3],
        "is_urgent": bool(ad.is_urgent),
        "urgent_type": (ad.urgent_type or "").strip(),
        "is_lost_found": bool(ad.is_lost_found),
        "lost_found_status": (ad.lost_found_status or "").strip(),
        "lost_found_area": (ad.lost_found_area or "").strip(),
        "lost_found_marks": (ad.lost_found_marks or "").strip(),
        "is_shop": resolved_is_shop,
        "shop_id": (ad.shop_id or (tg_uid if resolved_is_shop else "")),
        "shop_name": (ad.shop_name or seller_name) if resolved_is_shop else "",
        "is_grooming": bool(ad.is_grooming),
        "grooming_dates": ad.grooming_dates or [],
        "grooming_times": ad.grooming_times or [],
        "grooming_schedule_by_date": ad.grooming_schedule_by_date or {},
        "is_vet": bool(ad.is_vet),
        "vet_dates": ad.vet_dates or [],
        "vet_times": ad.vet_times or [],
        "vet_schedule_by_date": ad.vet_schedule_by_date or {},
        "is_zoo": bool(ad.is_zoo) or ("зоопарк" in f"{ad.category} {ad.kind} {title}".lower()),
        "zoo_name": (ad.zoo_name or seller_name).strip(),
        "zoo_animals": (ad.zoo_animals or "").strip(),
        "zoo_hours": (ad.zoo_hours or "").strip(),
        "zoo_ticket_price": (ad.zoo_ticket_price or "").strip(),
        "owner_id": owner_id,
        "owner_username": owner_username,
        "seller_id": (ad.seller_id or tg_uid),
        "seller_name": seller_name,
        "seller_username": owner_username,
        "author_id": tg_user.get("id"),
        "author_name": full_name,
        "author_username": tg_uname,
        "is_verified": is_user_verified(owner_id),
        "is_hidden": False,
        "status": "approved",
        "created_at": iso_now(),
    }

    _, ref = db.collection("ads").add(doc_data)
    award_referral_activation(tg_uid, tg_uname, full_name)
    created = doc_data | {"id": ref.id}
    return {"id": ref.id, "status": "approved", "item": created}


@app.patch("/api/ads/{ad_id}")
def update_ad(
    ad_id: str,
    payload: AdUpdate = Body(...),
    x_telegram_init_data: str = Header(default=""),
):
    tg_user = verify_telegram_init_data(x_telegram_init_data, BOT_TOKEN)
    user_id = tg_user.get("id")

    doc_ref = db.collection("ads").document(ad_id)
    snap = doc_ref.get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="Ad not found")

    data = snap.to_dict() or {}
    uname = str(tg_user.get("username") or "").lstrip("@").strip().lower()
    owner_ids = {
        str(data.get("author_id") or "").strip(),
        str(data.get("owner_id") or "").strip(),
        str(data.get("seller_id") or "").strip(),
        str(data.get("user_id") or "").strip(),
    }
    owner_unames = {
        str(data.get("author_username") or "").lstrip("@").strip().lower(),
        str(data.get("owner_username") or "").lstrip("@").strip().lower(),
        str(data.get("seller_username") or "").lstrip("@").strip().lower(),
    }
    if str(user_id) not in owner_ids and (not uname or uname not in owner_unames):
        raise HTTPException(status_code=403, detail="Forbidden: not the author")

    updates: Dict[str, Any] = {}
    if payload.kind is not None:
        updates["kind"] = payload.kind
    if payload.title is not None:
        clean_title = payload.title.strip()
        if not clean_title:
            raise HTTPException(status_code=400, detail="Title is required")
        updates["title"] = clean_title
    if payload.category is not None:
        updates["category"] = payload.category
    if payload.currency is not None:
        updates["currency"] = payload.currency
    if payload.stock is not None:
        updates["stock"] = max(0, int(payload.stock))
    if payload.low_stock_threshold is not None:
        updates["low_stock_threshold"] = max(0, int(payload.low_stock_threshold))
    if payload.city is not None:
        updates["city"] = payload.city.strip()
    if payload.description is not None:
        updates["description"] = payload.description.strip()
    if payload.phone is not None:
        updates["phone"] = payload.phone.strip()
    if payload.contact is not None:
        updates["contact"] = payload.contact
    if payload.photos is not None:
        updates["photos"] = payload.photos[:3]
    if payload.is_urgent is not None:
        updates["is_urgent"] = bool(payload.is_urgent)
    if payload.urgent_type is not None:
        updates["urgent_type"] = payload.urgent_type.strip()
    if payload.is_lost_found is not None:
        updates["is_lost_found"] = bool(payload.is_lost_found)
    if payload.lost_found_status is not None:
        updates["lost_found_status"] = payload.lost_found_status.strip()
    if payload.lost_found_area is not None:
        updates["lost_found_area"] = payload.lost_found_area.strip()
    if payload.lost_found_marks is not None:
        updates["lost_found_marks"] = payload.lost_found_marks.strip()
    if payload.is_hidden is not None:
        updates["is_hidden"] = bool(payload.is_hidden)
        if payload.status is None:
            updates["status"] = "hidden" if payload.is_hidden else "approved"
    if payload.status is not None:
        updates["status"] = payload.status
        if payload.is_hidden is None:
            updates["is_hidden"] = payload.status == "hidden"
    if payload.is_shop is not None:
        updates["is_shop"] = bool(payload.is_shop)
    if payload.is_grooming is not None:
        updates["is_grooming"] = bool(payload.is_grooming)
    if payload.grooming_dates is not None:
        updates["grooming_dates"] = payload.grooming_dates
    if payload.grooming_times is not None:
        updates["grooming_times"] = payload.grooming_times
    if payload.grooming_schedule_by_date is not None:
        updates["grooming_schedule_by_date"] = payload.grooming_schedule_by_date
    if payload.is_vet is not None:
        updates["is_vet"] = bool(payload.is_vet)
    if payload.vet_dates is not None:
        updates["vet_dates"] = payload.vet_dates
    if payload.vet_times is not None:
        updates["vet_times"] = payload.vet_times
    if payload.vet_schedule_by_date is not None:
        updates["vet_schedule_by_date"] = payload.vet_schedule_by_date
    if payload.is_zoo is not None:
        updates["is_zoo"] = bool(payload.is_zoo)
    if payload.zoo_name is not None:
        updates["zoo_name"] = payload.zoo_name.strip()
    if payload.zoo_animals is not None:
        updates["zoo_animals"] = payload.zoo_animals.strip()
    if payload.zoo_hours is not None:
        updates["zoo_hours"] = payload.zoo_hours.strip()
    if payload.zoo_ticket_price is not None:
        updates["zoo_ticket_price"] = payload.zoo_ticket_price.strip()
    if payload.price is not None:
        p = payload.price.strip()
        curr = (payload.currency or data.get("currency") or "").strip()
        updates["price"] = format_price_string(p, curr)

    if updates:
        updates["updated_at"] = iso_now()
        doc_ref.update(updates)

    updated = doc_ref.get().to_dict() or {}
    return {"id": ad_id, "item": updated | {"id": ad_id}}


@app.post("/api/ads/{ad_id}/stars-invoice")
def create_boost_stars_invoice(
    ad_id: str,
    req_data: StarsInvoiceRequest,
    x_telegram_init_data: str = Header(default=""),
):
    tg_user = verify_telegram_init_data(x_telegram_init_data, BOT_TOKEN)
    user_id = str(tg_user.get("id") or "")
    uname = str(tg_user.get("username") or "").lstrip("@").strip().lower()

    plan = STAR_BOOST_PLANS.get(req_data.plan_id)
    if not plan:
        raise HTTPException(status_code=400, detail="Неизвестный тариф поднятия")

    doc_ref = db.collection("ads").document(ad_id)
    snap = doc_ref.get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="Ad not found")

    ad_data = snap.to_dict() or {}
    owner_ids = {
        str(ad_data.get("author_id") or "").strip(),
        str(ad_data.get("owner_id") or "").strip(),
        str(ad_data.get("seller_id") or "").strip(),
        str(ad_data.get("user_id") or "").strip(),
    }
    owner_unames = {
        str(ad_data.get("author_username") or "").lstrip("@").strip().lower(),
        str(ad_data.get("owner_username") or "").lstrip("@").strip().lower(),
        str(ad_data.get("seller_username") or "").lstrip("@").strip().lower(),
    }
    if user_id not in owner_ids and (not uname or uname not in owner_unames):
        raise HTTPException(status_code=403, detail="Forbidden: not the author")

    invoice_payload = f"boost:{ad_id}:{req_data.plan_id}:{user_id}:{int(now_utc().timestamp())}"
    invoice_link = create_stars_invoice_link(
        title=f"Топ: {plan['label']}",
        description=f"Продвижение «{ad_data.get('title', 'Объявление')}» ({plan['label']})",
        payload=invoice_payload,
        stars_amount=int(plan["stars"]),
    )

    return {
        "invoice_link": invoice_link,
        "plan_id": req_data.plan_id,
        "hours": int(plan["hours"]),
        "stars": int(plan["stars"]),
        "scope": plan.get("scope", "global"),
    }


@app.post("/api/ads/{ad_id}/boost")
def boost_ad(
    ad_id: str,
    payload: BoostRequest = Body(default=BoostRequest()),
    x_telegram_init_data: str = Header(default=""),
):
    tg_user = verify_telegram_init_data(x_telegram_init_data, BOT_TOKEN)
    user_id = str(tg_user.get("id") or "")
    uname = str(tg_user.get("username") or "").lstrip("@").strip().lower()

    doc_ref = db.collection("ads").document(ad_id)
    snap = doc_ref.get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="Ad not found")

    data = snap.to_dict() or {}
    owner_ids = {
        str(data.get("author_id") or "").strip(),
        str(data.get("owner_id") or "").strip(),
        str(data.get("seller_id") or "").strip(),
        str(data.get("user_id") or "").strip(),
    }
    owner_unames = {
        str(data.get("author_username") or "").lstrip("@").strip().lower(),
        str(data.get("owner_username") or "").lstrip("@").strip().lower(),
        str(data.get("seller_username") or "").lstrip("@").strip().lower(),
    }
    if user_id not in owner_ids and (not uname or uname not in owner_unames):
        raise HTTPException(status_code=403, detail="Forbidden: not the author")

    current_dt = now_utc()
    is_vip_owner = user_id in VIP_FREE_BOOST_USER_IDS
    plan = STAR_BOOST_PLANS.get(payload.plan_id or "")
    scope = (plan.get("scope") if plan else payload.boost_scope) or "global"
    hours = int(plan["hours"]) if plan else max(1, min(720, int(payload.hours or 24)))
    updates: Dict[str, Any] = {}

    if is_vip_owner and not payload.stars_payment_charge_id:
        current_until = parse_iso_dt(data.get("boosted_until"))
        base_dt = current_until if (current_until and current_until > current_dt) else current_dt
        boosted_until_dt = base_dt + timedelta(hours=hours)
        updates = {
            "boosted_at": current_dt.isoformat(),
            "boosted_until": boosted_until_dt.isoformat(),
            "boost_scope": scope,
            "is_vip_showcase": scope == "vip" or bool(data.get("is_vip_showcase")),
            "auto_renew_boost": bool(payload.auto_renew),
            "auto_renew_plan_id": payload.plan_id if payload.auto_renew else None,
            "last_boost_paid": False,
            "last_boost_plan": payload.plan_id or f"vip_free_{hours}h",
        }
    elif payload.use_referral_bonus:
        bonus_hours = get_user_referral_bonus_hours(user_id)
        if bonus_hours < 24:
            raise HTTPException(status_code=400, detail="Недостаточно реферальных бонусных часов (нужно минимум 24 ч.)")
        db.collection("referrals").document(user_id).set(
            {"bonus_boost_hours": max(0, bonus_hours - 24), "updated_at": iso_now()},
            merge=True,
        )
        current_until = parse_iso_dt(data.get("boosted_until"))
        base_dt = current_until if (current_until and current_until > current_dt) else current_dt
        boosted_until_dt = base_dt + timedelta(hours=24)
        updates = {
            "boosted_at": current_dt.isoformat(),
            "boosted_until": boosted_until_dt.isoformat(),
            "boost_scope": scope,
            "auto_renew_boost": bool(payload.auto_renew),
            "auto_renew_plan_id": payload.plan_id if payload.auto_renew else None,
            "last_boost_paid": False,
            "last_boost_plan": "referral_24h",
        }
    elif payload.is_paid:
        stars_paid = int(plan["stars"]) if plan else 0
        if not payload.stars_payment_charge_id:
            raise HTTPException(status_code=400, detail="Missing stars_payment_charge_id")

        existing_charges = data.get("boost_charges") or []
        if payload.stars_payment_charge_id in existing_charges:
            raise HTTPException(status_code=409, detail="Этот платёж уже был применён")

        current_until = parse_iso_dt(data.get("boosted_until"))
        base_dt = current_until if (current_until and current_until > current_dt) else current_dt
        boosted_until_dt = base_dt + timedelta(hours=hours)

        updates = {
            "boosted_at": current_dt.isoformat(),
            "boosted_until": boosted_until_dt.isoformat(),
            "boost_scope": scope,
            "is_vip_showcase": scope == "vip" or bool(data.get("is_vip_showcase")),
            "auto_renew_boost": bool(payload.auto_renew),
            "auto_renew_plan_id": payload.plan_id if payload.auto_renew else None,
            "last_boost_paid": True,
            "last_boost_plan": payload.plan_id or f"custom_{hours}h",
            "last_boost_stars": stars_paid,
            "boost_charges": (existing_charges + [payload.stars_payment_charge_id])[-50:],
        }
    else:
        last_free_dt = parse_iso_dt(data.get("last_free_boost_at"))
        free_cooldown = timedelta(days=30)
        if last_free_dt and (current_dt - last_free_dt) < free_cooldown:
            remaining = free_cooldown - (current_dt - last_free_dt)
            days_left = remaining.days
            hours_left = remaining.seconds // 3600
            raise HTTPException(
                status_code=429,
                detail=(
                    f"Бесплатное поднятие доступно 1 раз в 30 дней "
                    f"(осталось ~{days_left} дн. {hours_left} ч.). Выберите платный тариф в Stars."
                ),
            )

        hours = 24
        current_until = parse_iso_dt(data.get("boosted_until"))
        base_dt = current_until if (current_until and current_until > current_dt) else current_dt
        boosted_until_dt = base_dt + timedelta(hours=hours)

        updates = {
            "boosted_at": current_dt.isoformat(),
            "boosted_until": boosted_until_dt.isoformat(),
            "boost_scope": scope,
            "last_free_boost_at": current_dt.isoformat(),
            "last_boost_paid": False,
            "last_boost_plan": "free_24h",
        }

    doc_ref.update(updates)
    updated = doc_ref.get().to_dict() or {}
    return {
        "id": ad_id,
        "boosted_at": updates["boosted_at"],
        "boosted_until": updates["boosted_until"],
        "item": updated | {"id": ad_id},
    }


@app.delete("/api/ads/{ad_id}")
def delete_ad(ad_id: str, x_telegram_init_data: str = Header(default="")):
    tg_user = verify_telegram_init_data(x_telegram_init_data, BOT_TOKEN)
    user_id = tg_user.get("id")

    doc_ref = db.collection("ads").document(ad_id)
    snap = doc_ref.get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="Ad not found")

    data = snap.to_dict() or {}
    uname = str(tg_user.get("username") or "").lstrip("@").strip().lower()
    owner_ids = {
        str(data.get("author_id") or "").strip(),
        str(data.get("owner_id") or "").strip(),
        str(data.get("seller_id") or "").strip(),
        str(data.get("user_id") or "").strip(),
    }
    owner_unames = {
        str(data.get("author_username") or "").lstrip("@").strip().lower(),
        str(data.get("owner_username") or "").lstrip("@").strip().lower(),
        str(data.get("seller_username") or "").lstrip("@").strip().lower(),
    }
    if str(user_id) not in owner_ids and (not uname or uname not in owner_unames):
        raise HTTPException(status_code=403, detail="Forbidden: not the author")

    doc_ref.delete()
    return {"status": "deleted", "id": ad_id}


@app.get("/api/my-ads")
def get_my_ads(x_telegram_init_data: str = Header(default="")):
    tg_user = verify_telegram_init_data(x_telegram_init_data, BOT_TOKEN)
    uid = str(tg_user.get("id") or "").strip()
    uname = str(tg_user.get("username") or "").lstrip("@").strip().lower()
    verified_flag = is_user_verified(uid)
    items = []
    for doc in db.collection("ads").stream():
        d = doc.to_dict() | {"id": doc.id}
        candidate_ids = {
            str(d.get("author_id") or "").strip(),
            str(d.get("owner_id") or "").strip(),
            str(d.get("seller_id") or "").strip(),
            str(d.get("user_id") or "").strip(),
        }
        candidate_unames = {
            str(d.get("author_username") or "").lstrip("@").strip().lower(),
            str(d.get("owner_username") or "").lstrip("@").strip().lower(),
            str(d.get("seller_username") or "").lstrip("@").strip().lower(),
            str(d.get("username") or "").lstrip("@").strip().lower(),
        }
        if (uid and uid in candidate_ids) or (uname and uname in candidate_unames):
            if not d.get("is_shop") and infer_is_shop(d):
                d["is_shop"] = True
            d["is_verified"] = verified_flag
            items.append(d)
    items.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    return {"items": items}


# --- Verification Badge (Telegram Stars) ---

@app.get("/api/users/{user_id}/verification")
def get_user_verification(user_id: str):
    clean_id = str(user_id).strip()
    snap = db.collection("user_profiles").document(clean_id).get()
    pdata = snap.to_dict() if snap.exists else {}
    active = is_user_verified(clean_id)
    return {
        "user_id": clean_id,
        "is_verified": active,
        "verified_until": pdata.get("verified_until") if active else None,
        "stars_price": VERIFIED_BADGE_STARS,
        "days": VERIFIED_BADGE_DAYS,
    }


@app.post("/api/users/verify-invoice")
def create_verify_stars_invoice(x_telegram_init_data: str = Header(default="")):
    tg_user = verify_telegram_init_data(x_telegram_init_data, BOT_TOKEN)
    user_id = str(tg_user.get("id") or "")
    invoice_payload = f"verify:{user_id}:{int(now_utc().timestamp())}"
    invoice_link = create_stars_invoice_link(
        title="Значок «Проверен» (30 дн.)",
        description="Статус «Проверенный продавец / магазин / мастер» в ЗооМаркете на 30 дней",
        payload=invoice_payload,
        stars_amount=VERIFIED_BADGE_STARS,
    )
    return {
        "invoice_link": invoice_link,
        "stars": VERIFIED_BADGE_STARS,
        "days": VERIFIED_BADGE_DAYS,
    }


@app.post("/api/users/verify-confirm")
def confirm_user_verification(
    payload: Dict[str, Any] = Body(default_factory=dict),
    x_telegram_init_data: str = Header(default=""),
):
    tg_user = verify_telegram_init_data(x_telegram_init_data, BOT_TOKEN)
    user_id = str(tg_user.get("id") or "")
    charge_id = str(payload.get("stars_payment_charge_id") or "").strip()
    if not charge_id and user_id not in VIP_FREE_BOOST_USER_IDS:
        raise HTTPException(status_code=400, detail="Missing stars_payment_charge_id")

    prof_ref = db.collection("user_profiles").document(user_id)
    snap = prof_ref.get()
    pdata = snap.to_dict() if snap.exists else {}
    cur_until = parse_iso_dt(pdata.get("verified_until"))
    base_dt = cur_until if (cur_until and cur_until > now_utc()) else now_utc()
    new_until = (base_dt + timedelta(days=VERIFIED_BADGE_DAYS)).isoformat()

    prof_ref.set(
        {
            "user_id": user_id,
            "is_verified": True,
            "verified_until": new_until,
            "updated_at": iso_now(),
        },
        merge=True,
    )
    return {"is_verified": True, "verified_until": new_until}


# --- Referrals & Support ---

@app.post("/api/referrals/register")
def register_referral(
    payload: ReferralRegisterRequest,
    x_telegram_init_data: str = Header(default=""),
):
    tg_user = optional_tg_user(x_telegram_init_data)
    user_id = str((tg_user.get("id") if tg_user else None) or payload.user_id or "").strip()
    referrer_id = str(payload.referrer_id or "").strip()
    if not user_id or not referrer_id or user_id == referrer_id:
        return {"ok": False, "reason": "invalid_referral"}

    username = str((tg_user.get("username") if tg_user else None) or payload.username or "").lstrip("@").strip()
    full_name = (
        " ".join(p for p in [tg_user.get("first_name"), tg_user.get("last_name")] if p).strip()
        if tg_user
        else (payload.full_name or "").strip()
    ) or f"ID {user_id}"

    u_ref = db.collection("referrals").document(user_id)
    if u_ref.get().exists:
        return {"ok": True, "already_registered": True}

    u_ref.set(
        {
            "user_id": user_id,
            "username": username,
            "full_name": full_name,
            "referred_by": referrer_id,
            "activation_rewarded": False,
            "created_at": iso_now(),
        }
    )

    r_doc = db.collection("referrals").document(referrer_id)
    r_data = r_doc.get().to_dict() or {}
    invited = r_data.get("invited_users") or []
    if not any(str(x.get("user_id")) == user_id for x in invited):
        invited.append(
            {
                "user_id": user_id,
                "username": username,
                "full_name": full_name,
                "joined_at": iso_now(),
                "is_active": False,
            }
        )
        r_doc.set(
            {
                "user_id": referrer_id,
                "invited_users": invited[-100:],
                "invited_count": len(invited),
                "updated_at": iso_now(),
            },
            merge=True,
        )
    return {"ok": True, "registered": True}


@app.get("/api/referrals/{user_id}")
def get_referral_stats(user_id: str):
    clean_id = str(user_id).strip()
    snap = db.collection("referrals").document(clean_id).get()
    data = snap.to_dict() if snap.exists else {}
    invited = data.get("invited_users") or []
    active_cnt = sum(1 for x in invited if x.get("is_active"))
    bonus_hours = max(0, int(data.get("bonus_boost_hours") or 0))
    level = "Новичок"
    if active_cnt >= 25:
        level = "Амбассадор ЗооМаркета"
    elif active_cnt >= 10:
        level = "Партнёр"
    elif active_cnt >= 3:
        level = "Активный приглашающий"

    bot_link = f"https://t.me/{BOT_USERNAME}?start=ref_{clean_id}"
    app_link = f"https://t.me/{BOT_USERNAME}?startapp=ref_{clean_id}"
    return {
        "user_id": clean_id,
        "bot_link": bot_link,
        "app_link": app_link,
        "invited_count": len(invited),
        "active_count": active_cnt,
        "bonus_boost_hours": bonus_hours,
        "level": level,
        "invited_users": invited,
    }


@app.post("/api/support/send")
def send_support_request(
    payload: SupportMessageRequest,
    x_telegram_init_data: str = Header(default=""),
):
    tg_user = optional_tg_user(x_telegram_init_data)
    text = (payload.message or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Введите текст обращения")

    uid = str((tg_user.get("id") if tg_user else None) or payload.user_id or "неизвестен").strip()
    uname = str((tg_user.get("username") if tg_user else None) or payload.username or "").lstrip("@").strip()
    full_name = (
        " ".join(p for p in [tg_user.get("first_name"), tg_user.get("last_name")] if p).strip()
        if tg_user
        else (payload.full_name or "").strip()
    ) or "Пользователь ЗооМаркета"

    uname_part = f" (@{uname})" if uname else ""
    sec_part = f"Раздел: {payload.section}\n" if payload.section else ""
    admin_msg = (
        f"🆘 Обращение в техподдержку ЗооМаркета\n"
        f"От: {full_name}{uname_part}\n"
        f"ID: {uid}\n"
        f"{sec_part}\n"
        f"Сообщение:\n{text}\n\n"
        f"↩️ Ответьте (Reply) на это сообщение в чате бота, чтобы отправить ответ пользователю."
    )
    sent = send_telegram_message(SUPPORT_ADMIN_ID, admin_msg)
    return {"ok": True, "sent": sent, "admin_id": SUPPORT_ADMIN_ID}


# --- Advertising Banners (Admin free; Vet / Grooming / Shop / Zoo via Stars) ---


def _infer_user_account_role(user_id: str, requested_role: str = "") -> str:
    clean_uid = str(user_id or "").strip()
    if clean_uid in VIP_FREE_BOOST_USER_IDS:
        return "admin"
    role = str(requested_role or "").strip().lower()
    if role in BANNER_ALLOWED_ROLES:
        return role
    try:
        for doc in db.collection("ads").limit(200).stream():
            d = doc.to_dict() or {}
            uids = {
                str(d.get("author_id") or "").strip(),
                str(d.get("owner_id") or "").strip(),
                str(d.get("seller_id") or "").strip(),
            }
            if clean_uid and clean_uid in uids:
                if d.get("is_vet"):
                    return "vet"
                if d.get("is_grooming"):
                    return "grooming"
                if d.get("is_zoo") or "зоопарк" in f"{d.get('category', '')} {d.get('kind', '')}".lower():
                    return "zoo"
                if d.get("is_shop") or infer_is_shop(d):
                    return "shop"
    except Exception:
        pass
    return "shop"


@app.get("/api/banners")
def get_active_banners():
    now_dt = now_utc()
    items: List[Dict[str, Any]] = []
    try:
        for doc in db.collection("promo_banners").stream():
            d = doc.to_dict() or {}
            if d.get("is_deleted") or d.get("status") == "deleted":
                continue
            exp_dt = parse_iso_dt(d.get("expires_at"))
            if exp_dt and exp_dt <= now_dt:
                continue
            items.append(d | {"id": doc.id})
    except Exception:
        pass
    items.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    return {"items": items, "plans": BANNER_PLANS}


@app.post("/api/banners/invoice")
def create_banner_stars_invoice(
    payload: BannerCreate,
    x_telegram_init_data: str = Header(default=""),
):
    tg_user = verify_telegram_init_data(x_telegram_init_data, BOT_TOKEN)
    user_id = str(tg_user.get("id") or "").strip()
    if user_id in VIP_FREE_BOOST_USER_IDS:
        return {"free": True, "stars": 0}

    role = _infer_user_account_role(user_id, payload.account_type)
    if role not in ("vet", "grooming", "shop", "zoo"):
        raise HTTPException(
            status_code=403,
            detail="Размещать рекламу могут только ветеринары, салоны груминга, магазины и зоопарки.",
        )

    plan = BANNER_PLANS.get(payload.plan_id)
    if not plan:
        raise HTTPException(status_code=400, detail="Выберите срок размещения: 1 день (20 ⭐), 7 дней (50 ⭐), 14 дней (70 ⭐) или 30 дней (100 ⭐).")

    title = (payload.title or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="Введите заголовок баннера")

    invoice_payload = f"banner:{user_id}:{payload.plan_id}:{int(now_utc().timestamp())}"
    invoice_link = create_stars_invoice_link(
        title=plan["label"],
        description=f"Рекламный баннер «{title}» ({plan['label']})",
        payload=invoice_payload,
        stars_amount=int(plan["stars"]),
    )
    return {
        "invoice_link": invoice_link,
        "plan_id": payload.plan_id,
        "days": int(plan["days"]),
        "stars": int(plan["stars"]),
    }


@app.post("/api/banners")
def create_promo_banner(
    payload: BannerCreate,
    x_telegram_init_data: str = Header(default=""),
):
    tg_user = verify_telegram_init_data(x_telegram_init_data, BOT_TOKEN)
    user_id = str(tg_user.get("id") or "").strip()
    uname = str(tg_user.get("username") or "").lstrip("@").strip()

    title = (payload.title or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="Введите заголовок баннера")

    is_admin_free = user_id in VIP_FREE_BOOST_USER_IDS
    role = _infer_user_account_role(user_id, payload.account_type)
    if not is_admin_free and role not in ("vet", "grooming", "shop", "zoo"):
        raise HTTPException(
            status_code=403,
            detail="Публиковать рекламу могут только ветеринары, салоны груминга, магазины и зоопарки.",
        )

    plan = BANNER_PLANS.get(payload.plan_id) or BANNER_PLANS["banner_1d"]
    days = int(plan["days"])
    stars_paid = 0 if is_admin_free else int(plan["stars"])

    if not is_admin_free:
        charge_id = str(payload.stars_payment_charge_id or "").strip()
        if not charge_id:
            raise HTTPException(status_code=400, detail="Требуется оплата в Telegram Stars")

    now_dt = now_utc()
    expires_dt = now_dt + timedelta(days=days)
    doc_data: Dict[str, Any] = {
        "title": title,
        "subtitle": (payload.subtitle or "").strip(),
        "badge_text": (payload.badge_text or ("VIP" if is_admin_free else "Реклама")).strip(),
        "cta_text": (payload.cta_text or "Открыть").strip(),
        "link_url": (payload.link_url or "").strip(),
        "target_category": (payload.target_category or "").strip(),
        "target_ad_id": (payload.target_ad_id or "").strip(),
        "image_url": (payload.image_url or "").strip(),
        "plan_id": payload.plan_id,
        "days": days,
        "stars_paid": stars_paid,
        "is_free_admin": is_admin_free,
        "account_type": role,
        "owner_id": user_id,
        "owner_username": uname,
        "created_at": now_dt.isoformat(),
        "expires_at": expires_dt.isoformat(),
        "status": "active",
    }
    _, ref = db.collection("promo_banners").add(doc_data)
    created = doc_data | {"id": ref.id}
    return {"id": ref.id, "item": created}


@app.delete("/api/banners/{banner_id}")
def delete_promo_banner(
    banner_id: str,
    x_telegram_init_data: str = Header(default=""),
):
    tg_user = verify_telegram_init_data(x_telegram_init_data, BOT_TOKEN)
    user_id = str(tg_user.get("id") or "").strip()
    doc_ref = db.collection("promo_banners").document(banner_id)
    snap = doc_ref.get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="Banner not found")
    data = snap.to_dict() or {}
    owner_id = str(data.get("owner_id") or "").strip()
    if user_id not in VIP_FREE_BOOST_USER_IDS and user_id != owner_id:
        raise HTTPException(status_code=403, detail="Forbidden")
    doc_ref.delete()
    return {"status": "deleted", "id": banner_id}


@app.post("/api/support")
@app.post("/support")
@app.post("/api/support/ticket")
def send_support_request_alias(
    payload: SupportMessageRequest,
    x_telegram_init_data: str = Header(default=""),
):
    return send_support_request(payload=payload, x_telegram_init_data=x_telegram_init_data)


# --- Sellers & Reviews ---

@app.get("/api/sellers/{seller_id}")
def get_seller_profile(seller_id: str):
    clean_id = str(seller_id).strip()
    reviews_snap = list(db.collection("seller_reviews").where("seller_id", "==", clean_id).stream())
    reviews: List[Dict[str, Any]] = []
    for doc in reviews_snap:
        d = doc.to_dict() or {}
        reviews.append(d | {"id": doc.id})

    reviews.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    count = len(reviews)
    avg = round(sum(float(r.get("rating") or 0) for r in reviews) / count, 1) if count else 0.0

    seller_name = ""
    owner_uid = clean_id if clean_id.isdigit() else ""
    for doc in db.collection("ads").limit(200).stream():
        d = doc.to_dict() or {}
        candidates = [
            str(d.get("seller_id") or ""),
            str(d.get("shop_id") or ""),
            str(d.get("author_id") or ""),
            str(d.get("owner_id") or ""),
            str(d.get("phone") or ""),
            str(doc.id),
        ]
        if clean_id in candidates:
            seller_name = str(d.get("shop_name") or d.get("seller_name") or d.get("author_name") or "").strip()
            if not owner_uid:
                cand_uid = str(d.get("owner_id") or d.get("seller_id") or d.get("author_id") or "").strip()
                if cand_uid.isdigit():
                    owner_uid = cand_uid
            if seller_name:
                break

    return {
        "seller_id": clean_id,
        "seller_name": seller_name or "Мастер / Продавец",
        "is_verified": is_user_verified(owner_uid),
        "rating_avg": avg,
        "reviews_count": count,
        "reviews": reviews,
    }


@app.post("/api/sellers/{seller_id}/reviews")
def create_seller_review(
    seller_id: str,
    payload: ReviewCreate,
    x_telegram_init_data: str = Header(default=""),
):
    tg_user = optional_tg_user(x_telegram_init_data)
    clean_seller = str(seller_id).strip()
    text = (payload.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Review text is required")

    author_name = (payload.author_name or "").strip()
    if not author_name and tg_user:
        author_name = " ".join(
            p for p in [tg_user.get("first_name"), tg_user.get("last_name")] if p
        ).strip() or str(tg_user.get("username") or "Покупатель")
    if not author_name:
        author_name = "Покупатель"

    review_doc = {
        "seller_id": clean_seller,
        "rating": max(1, min(5, int(payload.rating))),
        "text": text,
        "author_name": author_name,
        "author_id": tg_user.get("id") if tg_user else None,
        "created_at": iso_now(),
    }
    _, ref = db.collection("seller_reviews").add(review_doc)

    profile_data = get_seller_profile(clean_seller)
    return {
        "id": ref.id,
        "item": review_doc | {"id": ref.id},
        "rating_avg": profile_data["rating_avg"],
        "reviews_count": profile_data["reviews_count"],
        "reviews": profile_data["reviews"],
    }


# --- Shop Orders ---

@app.post("/api/orders")
def create_shop_order(
    order: ShopOrderCreate,
    x_telegram_init_data: str = Header(default=""),
):
    tg_user = optional_tg_user(x_telegram_init_data)
    if not order.items:
        raise HTTPException(status_code=400, detail="Cart is empty")

    buyer_name = (order.buyer_name or "").strip()
    buyer_phone = (order.buyer_phone or "").strip()
    if not buyer_name or not buyer_phone:
        raise HTTPException(status_code=400, detail="Buyer name and phone are required")

    first_item = order.items[0]
    shop_id = str(order.shop_id or first_item.shop_id or "").strip()
    shop_name = str(order.shop_name or first_item.shop_name or "Магазин").strip()
    owner_id = str(order.owner_id or first_item.owner_id or (shop_id if shop_id.isdigit() else "")).strip()
    owner_username = str(order.owner_username or first_item.owner_username or "").lstrip("@").strip()

    normalized_items: List[Dict[str, Any]] = []
    total_sum = 0.0

    for it in order.items:
        qty = max(1, int(it.qty))
        unit_price = float(it.unit_price) if it.unit_price is not None else parse_price_number(it.price)
        if unit_price <= 0:
            unit_price = parse_price_number(it.price)
        total_sum += unit_price * qty

        if it.ad_id:
            ad_ref = db.collection("ads").document(str(it.ad_id))
            ad_snap = ad_ref.get()
            if ad_snap.exists:
                ad_data = ad_snap.to_dict() or {}
                if not owner_id:
                    owner_id = str(ad_data.get("owner_id") or ad_data.get("seller_id") or ad_data.get("author_id") or "").strip()
                if not owner_username:
                    owner_username = str(ad_data.get("owner_username") or ad_data.get("seller_username") or ad_data.get("author_username") or "").lstrip("@").strip()
                if "stock" in ad_data and ad_data.get("stock") is not None:
                    current_stock = int(ad_data.get("stock") or 0)
                    if current_stock < qty:
                        raise HTTPException(
                            status_code=400,
                            detail=f"Недостаточно товара «{it.title}» (в наличии: {current_stock} шт.)",
                        )
                    new_stock = max(0, current_stock - qty)
                    ad_ref.update({"stock": new_stock, "updated_at": iso_now()})
                    threshold = int(ad_data.get("low_stock_threshold") if ad_data.get("low_stock_threshold") is not None else 2)
                    if new_stock <= threshold:
                        seller_chat = resolve_telegram_chat_id(owner_id, owner_username)
                        if seller_chat:
                            send_telegram_message(
                                seller_chat,
                                f"⚠️ Малый остаток товара в ЗооМаркете!\n"
                                f"Товар: {it.title}\n"
                                f"Осталось: {new_stock} шт. (порог: {threshold} шт.)",
                            )

        normalized_items.append(
            {
                "ad_id": it.ad_id,
                "shop_id": it.shop_id or shop_id,
                "shop_name": it.shop_name or shop_name,
                "title": it.title,
                "price": it.price or str(unit_price),
                "unit_price": unit_price,
                "category": it.category or "",
                "qty": qty,
            }
        )

    buyer_id = str(order.buyer_id or (tg_user.get("id") if tg_user else "") or "").strip()
    buyer_username = str(order.buyer_username or (tg_user.get("username") if tg_user else "") or "").lstrip("@").strip()

    order_doc = {
        "shop_id": shop_id,
        "shop_name": shop_name,
        "owner_id": owner_id,
        "owner_username": owner_username,
        "buyer_id": buyer_id,
        "buyer_username": buyer_username,
        "buyer_name": buyer_name,
        "buyer_phone": buyer_phone,
        "delivery_type": order.delivery_type or "Самовывоз",
        "delivery_address": (order.delivery_address or "").strip(),
        "comment": (order.comment or "").strip(),
        "items": normalized_items,
        "total_sum": round(total_sum, 2),
        "status": "new",
        "created_at": iso_now(),
    }

    _, ref = db.collection("shop_orders").add(order_doc)
    if buyer_id:
        award_referral_activation(buyer_id, buyer_username, buyer_name)
    created = order_doc | {"id": ref.id}
    return {"id": ref.id, "status": "new", "item": created}


@app.get("/api/shop-orders")
def get_shop_orders(
    shop_id: Optional[str] = None,
    buyer_id: Optional[str] = None,
    x_telegram_init_data: str = Header(default=""),
):
    tg_user = optional_tg_user(x_telegram_init_data)
    tg_uid = str(tg_user.get("id") or "") if tg_user else ""
    ids = {x for x in [str(shop_id or "").strip(), str(buyer_id or "").strip(), tg_uid] if x}

    docs = [d.to_dict() | {"id": d.id} for d in db.collection("shop_orders").stream()]
    if ids:
        docs = [
            d
            for d in docs
            if str(d.get("shop_id") or "") in ids
            or str(d.get("buyer_id") or "") in ids
            or str(d.get("owner_id") or "") in ids
        ]
    docs.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    return {"items": docs}


def _transition_order_status(order_id: str, new_status: str, restore_stock: bool = False):
    doc_ref = db.collection("shop_orders").document(order_id)
    snap = doc_ref.get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="Order not found")

    data = snap.to_dict() or {}
    prev_status = data.get("status")

    if restore_stock and prev_status not in ("rejected", "cancelled"):
        for it in data.get("items") or []:
            ad_id = it.get("ad_id")
            qty = int(it.get("qty") or 0)
            if ad_id and qty > 0:
                ad_ref = db.collection("ads").document(str(ad_id))
                ad_snap = ad_ref.get()
                if ad_snap.exists:
                    ad_data = ad_snap.to_dict() or {}
                    if "stock" in ad_data and ad_data.get("stock") is not None:
                        cur_stock = int(ad_data.get("stock") or 0)
                        ad_ref.update({"stock": cur_stock + qty, "updated_at": iso_now()})

    doc_ref.update({"status": new_status, "updated_at": iso_now()})
    updated = doc_ref.get().to_dict() or {}
    return {"id": order_id, "status": new_status, "item": updated | {"id": order_id}}


@app.post("/api/orders/{order_id}/confirm")
def confirm_shop_order(order_id: str):
    return _transition_order_status(order_id, "confirmed", restore_stock=False)


@app.post("/api/orders/{order_id}/complete")
def complete_shop_order(order_id: str):
    return _transition_order_status(order_id, "completed", restore_stock=False)


@app.post("/api/orders/{order_id}/cancel")
def cancel_shop_order(order_id: str):
    return _transition_order_status(order_id, "rejected", restore_stock=True)


# --- Grooming Bookings ---

@app.get("/api/grooming/booked-slots")
def get_grooming_booked_slots(
    groomer_id: Optional[str] = None,
    ad_id: Optional[str] = None,
):
    docs = [d.to_dict() for d in db.collection("grooming_bookings").stream()]
    taken = []
    for d in docs:
        if d.get("status") in ("rejected", "cancelled"):
            continue
        if ad_id and d.get("ad_id") and str(d.get("ad_id")) == str(ad_id):
            taken.append({"date": d.get("date"), "time": d.get("time")})
        elif groomer_id and str(d.get("groomer_id") or "") == str(groomer_id):
            taken.append({"date": d.get("date"), "time": d.get("time")})
    return {"taken_slots": taken}


@app.post("/api/grooming/bookings")
def create_grooming_booking(
    booking: GroomingBookingCreate,
    x_telegram_init_data: str = Header(default=""),
):
    tg_user = optional_tg_user(x_telegram_init_data)
    date_str = (booking.date or "").strip()
    time_str = (booking.time or "").strip()
    pet_and_tasks = (booking.pet_and_tasks or "").strip()
    client_name = (booking.client_name or "").strip()
    client_phone = (booking.client_phone or "").strip()

    if not date_str or not time_str:
        raise HTTPException(status_code=400, detail="Date and time are required")
    if not pet_and_tasks or not client_name or not client_phone:
        raise HTTPException(status_code=400, detail="Pet description, name and phone are required")

    groomer_id = str(booking.groomer_id or booking.owner_id or "").strip()
    owner_id = str(booking.owner_id or groomer_id).strip()
    owner_username = str(booking.owner_username or booking.groomer_username or "").lstrip("@").strip()

    if booking.ad_id:
        ad_snap = db.collection("ads").document(str(booking.ad_id)).get()
        if ad_snap.exists:
            ad_data = ad_snap.to_dict() or {}
            if not owner_id:
                owner_id = str(ad_data.get("owner_id") or ad_data.get("seller_id") or ad_data.get("author_id") or "").strip()
            if not owner_username:
                owner_username = str(ad_data.get("owner_username") or ad_data.get("seller_username") or ad_data.get("author_username") or "").lstrip("@").strip()

    existing_docs = [d.to_dict() for d in db.collection("grooming_bookings").stream()]
    for ex in existing_docs:
        if ex.get("status") in ("rejected", "cancelled"):
            continue
        same_target = (booking.ad_id and str(ex.get("ad_id") or "") == str(booking.ad_id)) or (
            groomer_id and str(ex.get("groomer_id") or "") == groomer_id
        )
        if same_target and str(ex.get("date")) == date_str and str(ex.get("time")) == time_str:
            raise HTTPException(status_code=409, detail="Этот слот уже занят")

    client_id = str(booking.client_id or (tg_user.get("id") if tg_user else "") or "").strip()
    client_username = str(booking.client_username or (tg_user.get("username") if tg_user else "") or "").lstrip("@").strip()

    doc_data = {
        "ad_id": booking.ad_id,
        "groomer_id": groomer_id,
        "groomer_name": (booking.groomer_name or "Мастер").strip(),
        "groomer_phone": (booking.groomer_phone or "").strip(),
        "groomer_username": owner_username,
        "owner_id": owner_id,
        "owner_username": owner_username,
        "service_title": (booking.service_title or "Груминг").strip(),
        "date": date_str,
        "time": time_str,
        "pet_breed": (booking.pet_breed or "").strip(),
        "duration": (booking.duration or "90 мин").strip(),
        "pet_and_tasks": pet_and_tasks,
        "client_id": client_id,
        "client_username": client_username,
        "client_name": client_name,
        "client_phone": client_phone,
        "status": "pending",
        "reminder_sent": False,
        "created_at": iso_now(),
    }

    _, ref = db.collection("grooming_bookings").add(doc_data)
    if client_id:
        award_referral_activation(client_id, client_username, client_name)
    created = doc_data | {"id": ref.id}
    return {"id": ref.id, "status": "pending", "item": created}


@app.get("/api/grooming/bookings")
def get_grooming_bookings(
    user_id: Optional[str] = None,
    groomer_id: Optional[str] = None,
    x_telegram_init_data: str = Header(default=""),
):
    tg_user = optional_tg_user(x_telegram_init_data)
    tg_uid = str(tg_user.get("id") or "") if tg_user else ""
    ids = {x for x in [str(user_id or "").strip(), str(groomer_id or "").strip(), tg_uid] if x}

    docs = [d.to_dict() | {"id": d.id} for d in db.collection("grooming_bookings").stream()]
    if ids:
        docs = [
            d
            for d in docs
            if str(d.get("groomer_id") or "") in ids
            or str(d.get("client_id") or "") in ids
            or str(d.get("owner_id") or "") in ids
        ]
    docs.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    return {"items": docs}


@app.post("/api/grooming/bookings/{booking_id}/confirm")
def confirm_grooming_booking(booking_id: str):
    doc_ref = db.collection("grooming_bookings").document(booking_id)
    snap = doc_ref.get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="Booking not found")
    doc_ref.update({"status": "confirmed", "updated_at": iso_now()})
    updated = doc_ref.get().to_dict() or {}
    return {"id": booking_id, "status": "confirmed", "item": updated | {"id": booking_id}}


@app.post("/api/grooming/bookings/{booking_id}/complete")
def complete_grooming_booking(booking_id: str):
    doc_ref = db.collection("grooming_bookings").document(booking_id)
    snap = doc_ref.get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="Booking not found")
    doc_ref.update({"status": "completed", "updated_at": iso_now()})
    updated = doc_ref.get().to_dict() or {}
    return {"id": booking_id, "status": "completed", "item": updated | {"id": booking_id}}


@app.post("/api/grooming/bookings/{booking_id}/cancel")
def cancel_grooming_booking(booking_id: str, payload: GroomingCancelBody = Body(default=GroomingCancelBody())):
    doc_ref = db.collection("grooming_bookings").document(booking_id)
    snap = doc_ref.get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="Booking not found")
    updates: Dict[str, Any] = {"status": "rejected", "updated_at": iso_now()}
    if payload.cancelled_by:
        updates["cancelled_by"] = payload.cancelled_by
    doc_ref.update(updates)
    updated = doc_ref.get().to_dict() or {}
    return {"id": booking_id, "status": "rejected", "item": updated | {"id": booking_id}}


# --- Vet Appointments ---

@app.get("/api/vet/booked-slots")
@app.get("/api/vet/booked-slots/")
@app.get("/vet/booked-slots")
def get_vet_booked_slots(
    vet_id: Optional[str] = None,
    ad_id: Optional[str] = None,
):
    docs = [d.to_dict() for d in db.collection("vet_appointments").stream()]
    taken = []
    for d in docs:
        if d.get("status") in ("rejected", "cancelled"):
            continue
        if ad_id and d.get("ad_id") and str(d.get("ad_id")) == str(ad_id):
            taken.append({"date": d.get("date"), "time": d.get("time")})
        elif vet_id and str(d.get("vet_id") or "") == str(vet_id):
            taken.append({"date": d.get("date"), "time": d.get("time")})
    return {"taken_slots": taken}


@app.post("/api/vet/appointments")
@app.post("/api/vet/appointments/")
@app.post("/vet/appointments")
@app.post("/vet/appointments/")
@app.post("/api/vet/book")
@app.post("/api/vet/book/")
def create_vet_appointment(
    appt: VetAppointmentCreate,
    x_telegram_init_data: str = Header(default=""),
):
    tg_user = optional_tg_user(x_telegram_init_data)
    date_str = (appt.date or "").strip()
    time_str = (appt.time or "").strip()
    pet_species = (appt.pet_species or "").strip()
    problem = (appt.problem or "").strip()
    client_name = (appt.client_name or "").strip()
    client_phone = (appt.client_phone or "").strip()

    if not date_str or not time_str:
        raise HTTPException(status_code=400, detail="Date and time are required")
    if not pet_species or not problem or not client_name or not client_phone:
        raise HTTPException(status_code=400, detail="Pet info, problem, name and phone are required")

    vet_id = str(appt.vet_id or appt.owner_id or "").strip()
    owner_id = str(appt.owner_id or vet_id).strip()
    owner_username = str(appt.owner_username or appt.vet_username or "").lstrip("@").strip()

    if appt.ad_id:
        ad_snap = db.collection("ads").document(str(appt.ad_id)).get()
        if ad_snap.exists:
            ad_data = ad_snap.to_dict() or {}
            if not owner_id:
                owner_id = str(ad_data.get("owner_id") or ad_data.get("seller_id") or ad_data.get("author_id") or "").strip()
            if not owner_username:
                owner_username = str(ad_data.get("owner_username") or ad_data.get("seller_username") or ad_data.get("author_username") or "").lstrip("@").strip()

    existing_docs = [d.to_dict() for d in db.collection("vet_appointments").stream()]
    for ex in existing_docs:
        if ex.get("status") in ("rejected", "cancelled"):
            continue
        same_target = (appt.ad_id and str(ex.get("ad_id") or "") == str(appt.ad_id)) or (
            vet_id and str(ex.get("vet_id") or "") == vet_id
        )
        if same_target and str(ex.get("date")) == date_str and str(ex.get("time")) == time_str:
            raise HTTPException(status_code=409, detail="Это время приёма уже занято")

    client_id = str(appt.client_id or (tg_user.get("id") if tg_user else "") or "").strip()
    client_username = str(appt.client_username or (tg_user.get("username") if tg_user else "") or "").lstrip("@").strip()

    doc_data = {
        "ad_id": appt.ad_id,
        "vet_id": vet_id,
        "vet_name": (appt.vet_name or "Ветеринар").strip(),
        "vet_phone": (appt.vet_phone or "").strip(),
        "vet_username": owner_username,
        "owner_id": owner_id,
        "owner_username": owner_username,
        "service_title": (appt.service_title or "Приём ветеринара").strip(),
        "date": date_str,
        "time": time_str,
        "pet_species": pet_species,
        "pet_weight": (appt.pet_weight or "").strip(),
        "problem": problem,
        "client_id": client_id,
        "client_username": client_username,
        "client_name": client_name,
        "client_phone": client_phone,
        "status": "pending",
        "reminder_sent": False,
        "created_at": iso_now(),
    }

    _, ref = db.collection("vet_appointments").add(doc_data)
    if client_id:
        award_referral_activation(client_id, client_username, client_name)
    created = doc_data | {"id": ref.id}
    return {"id": ref.id, "status": "pending", "item": created}


@app.get("/api/vet/appointments")
@app.get("/api/vet/appointments/")
@app.get("/vet/appointments")
def get_vet_appointments(
    user_id: Optional[str] = None,
    vet_id: Optional[str] = None,
    username: Optional[str] = None,
    x_telegram_init_data: str = Header(default=""),
):
    tg_user = optional_tg_user(x_telegram_init_data)
    tg_uid = str(tg_user.get("id") or "") if tg_user else ""
    tg_uname = str(tg_user.get("username") or "").lstrip("@").strip().lower() if tg_user else ""
    q_uname = str(username or "").lstrip("@").strip().lower()
    unames = {u for u in [tg_uname, q_uname] if u}
    ids = {x for x in [str(user_id or "").strip(), str(vet_id or "").strip(), tg_uid] if x}

    docs = [d.to_dict() | {"id": d.id} for d in db.collection("vet_appointments").stream()]
    if ids or unames:
        docs = [
            d
            for d in docs
            if str(d.get("vet_id") or "") in ids
            or str(d.get("client_id") or "") in ids
            or str(d.get("owner_id") or "") in ids
            or str(d.get("vet_username") or "").lstrip("@").strip().lower() in unames
            or str(d.get("owner_username") or "").lstrip("@").strip().lower() in unames
            or str(d.get("client_username") or "").lstrip("@").strip().lower() in unames
        ]
    docs.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    return {"items": docs}


@app.post("/api/vet/appointments/{appointment_id}/status")
def update_vet_appointment_status(appointment_id: str, payload: StatusUpdateBody):
    new_status = (payload.status or "").strip()
    if new_status not in ("pending", "confirmed", "completed", "cancelled", "rejected"):
        raise HTTPException(status_code=400, detail="Invalid status")

    doc_ref = db.collection("vet_appointments").document(appointment_id)
    snap = doc_ref.get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="Appointment not found")

    doc_ref.update({"status": new_status, "updated_at": iso_now()})
    updated = doc_ref.get().to_dict() or {}
    return {"id": appointment_id, "status": new_status, "item": updated | {"id": appointment_id}}


# --- Notifications & Background Reminders ---

@app.post("/api/notifications/preferences")
def save_notification_preferences(
    payload: NotificationPreferencesBody,
    x_telegram_init_data: str = Header(default=""),
):
    tg_user = optional_tg_user(x_telegram_init_data)
    uid = str(payload.user_id or (tg_user.get("id") if tg_user else "") or "").strip()
    uname = str(payload.username or (tg_user.get("username") if tg_user else "") or "").lstrip("@").strip().lower()

    doc_id = f"uid_{uid}" if uid else (f"user_{uname}" if uname else "anonymous")
    doc_data = {
        "user_id": uid,
        "username": uname,
        "preferences": payload.preferences or {},
        "updated_at": iso_now(),
    }
    db.collection("notification_preferences").document(doc_id).set(doc_data, merge=True)
    return {"status": "ok", "id": doc_id}


@app.post("/api/notifications/dispatch")
def dispatch_notification(payload: NotificationDispatchBody):
    event = (payload.event or "").strip()
    data = payload.data or {}
    prefs = payload.preferences or {}

    if event == "ad_published" and not prefs.get("new_ads", True):
        return {"sent": False, "reason": "disabled_by_preference"}
    if event in ("order_created", "order_status", "grooming_created", "grooming_status", "vet_appointment_created", "vet_appointment_status") and not prefs.get("orders_and_grooming", True):
        return {"sent": False, "reason": "disabled_by_preference"}
    if event in ("low_stock", "ad_boosted") and not prefs.get("stock_and_boost", True):
        return {"sent": False, "reason": "disabled_by_preference"}

    target_chat = resolve_telegram_chat_id(
        payload.target_user_id or data.get("owner_id") or data.get("seller_id") or data.get("groomer_id") or data.get("vet_id") or data.get("buyer_id") or data.get("client_id"),
        payload.target_username or data.get("owner_username") or data.get("seller_username") or data.get("groomer_username") or data.get("vet_username") or data.get("buyer_username") or data.get("client_username"),
    )

    lines: List[str] = []
    if event == "ad_published":
        urgent_prefix = "🚨 СРОЧНОЕ ОБЪЯВЛЕНИЕ: " if data.get("is_urgent") else "📣 Новое объявление в ЗооМаркете!"
        lines = [
            urgent_prefix,
            f"Название: {data.get('title', '')}",
            f"Категория: {data.get('category', '')} · {data.get('price', '')}",
            f"Город: {data.get('city', 'не указан')}",
        ]
    elif event == "ad_boosted":
        stars_txt = f" ({data.get('stars')} ⭐)" if data.get("stars") else " (бесплатно)"
        lines = [
            "🚀 Объявление поднято в топ!",
            f"Объявление: {data.get('title', '')}",
            f"Срок закрепления: {data.get('hours', 24)} ч.{stars_txt}",
        ]
    elif event == "low_stock":
        lines = [
            "⚠️ Малый остаток товара в магазине!",
            f"Товар: {data.get('title', '')}",
            f"Осталось: {data.get('stock', 0)} шт.",
        ]
    elif event == "order_created":
        items_str = ", ".join(
            f"{it.get('title', '')} × {it.get('qty', 1)}" for it in (data.get("items") or [])
        )
        lines = [
            "🛒 Новый заказ в магазине ЗооМаркет!",
            f"Покупатель: {data.get('buyer_name', '')} ({data.get('buyer_phone', '')})",
            f"Получение: {data.get('delivery_type', 'Самовывоз')}",
            f"Состав: {items_str}",
            f"Итого: {data.get('total_sum', 0)}",
        ]
    elif event == "order_status":
        lines = [
            "📦 Обновлён статус заказа в ЗооМаркете",
            f"Заказ: #{str(data.get('order_id', ''))[:8]}",
            f"Статус: {data.get('status', '')}",
            f"Сумма: {data.get('total_sum', 0)}",
        ]
    elif event == "grooming_created":
        lines = [
            "✂️ Новая заявка на груминг!",
            f"Дата и время: {data.get('date', '')} в {data.get('time', '')}",
            f"Клиент: {data.get('client_name', '')} ({data.get('client_phone', '')})",
            f"Питомец и задачи: {data.get('pet_and_tasks', '')}",
        ]
    elif event == "grooming_status":
        lines = [
            "✂️ Обновлён статус записи на груминг",
            f"Мастер: {data.get('groomer_name', 'Мастер')}",
            f"Дата и время: {data.get('date', '')} в {data.get('time', '')}",
            f"Статус: {data.get('status', '')}",
        ]
    elif event == "vet_appointment_created":
        lines = [
            "🩺 Новая запись на приём к ветеринару!",
            f"Дата и время: {data.get('date', '')} в {data.get('time', '')}",
            f"Врач: {data.get('vet_name', 'Ветеринар')}",
            f"Клиент: {data.get('client_name', '')} ({data.get('client_phone', '')})",
            f"Питомец: {data.get('pet_species', '')}",
            f"Проблема: {data.get('problem', '')}",
        ]
    elif event == "vet_appointment_status":
        lines = [
            "🩺 Обновлён статус приёма у ветеринара",
            f"Врач: {data.get('vet_name', 'Ветеринар')}",
            f"Дата и время: {data.get('date', '')} в {data.get('time', '')}",
            f"Статус: {data.get('status', '')}",
        ]

    message_text = "\n".join(line for line in lines if line.strip())
    sent = False
    if target_chat and message_text:
        sent = send_telegram_message(target_chat, message_text)

    return {
        "ok": True,
        "sent": sent,
        "target_chat": target_chat,
        "event": event,
    }


def _check_reminders_and_autorenew() -> None:
    now_dt = now_utc()
    # 1. Напоминания о записях к грумеру и ветеринару за ~2 часа
    for col_name, kind_label in (
        ("grooming_bookings", "груминг"),
        ("vet_appointments", "приём к ветеринару"),
    ):
        try:
            for doc in db.collection(col_name).where("status", "==", "confirmed").stream():
                d = doc.to_dict() or {}
                if d.get("reminder_sent"):
                    continue
                date_str = str(d.get("date") or "").strip()
                time_str = str(d.get("time") or "").strip()
                if not date_str or not time_str:
                    continue
                try:
                    appt_dt = datetime.fromisoformat(f"{date_str}T{time_str}:00+02:00").astimezone(timezone.utc)
                except Exception:
                    continue
                diff_sec = (appt_dt - now_dt).total_seconds()
                if 0 < diff_sec <= 7500:
                    client_chat = resolve_telegram_chat_id(d.get("client_id"), d.get("client_username"))
                    spec_chat = resolve_telegram_chat_id(
                        d.get("groomer_id") or d.get("vet_id") or d.get("owner_id"),
                        d.get("groomer_username") or d.get("vet_username") or d.get("owner_username"),
                    )
                    if client_chat:
                        send_telegram_message(
                            client_chat,
                            f"⏰ Напоминание о записи ({kind_label})!\n"
                            f"Сегодня ({date_str}) в {time_str}.",
                        )
                    if spec_chat:
                        send_telegram_message(
                            spec_chat,
                            f"⏰ Напоминание специалисту ({kind_label})!\n"
                            f"Сегодня ({date_str}) в {time_str} · Клиент: {d.get('client_name', '')} ({d.get('client_phone', '')}).",
                        )
                    db.collection(col_name).document(doc.id).update({"reminder_sent": True})
        except Exception:
            pass

    # 2. Автопродление / уведомление об окончании топа
    try:
        for doc in db.collection("ads").stream():
            d = doc.to_dict() or {}
            if not d.get("auto_renew_boost"):
                continue
            until_dt = parse_iso_dt(d.get("boosted_until"))
            if not until_dt:
                continue
            left_sec = (until_dt - now_dt).total_seconds()
            if 0 < left_sec <= 3600 and not d.get("auto_renew_notified"):
                owner_uid = str(d.get("owner_id") or d.get("seller_id") or d.get("author_id") or "").strip()
                plan_id = str(d.get("auto_renew_plan_id") or "paid_24h")
                plan = STAR_BOOST_PLANS.get(plan_id) or STAR_BOOST_PLANS["paid_24h"]
                if owner_uid in VIP_FREE_BOOST_USER_IDS:
                    new_until = (until_dt + timedelta(hours=int(plan["hours"]))).isoformat()
                    db.collection("ads").document(doc.id).update(
                        {"boosted_until": new_until, "auto_renew_notified": False}
                    )
                elif owner_uid:
                    send_telegram_message(
                        owner_uid,
                        f"🔄 Срок поднятия в топ для объявления «{d.get('title', '')}» скоро истекает.\n"
                        f"Выбрано автопродление: {plan['label']} ({plan['stars']} ⭐). Откройте «Мои объявления», чтобы подтвердить продление.",
                    )
                    db.collection("ads").document(doc.id).update({"auto_renew_notified": True})
    except Exception:
        pass


def _background_scheduler_loop() -> None:
    while True:
        time.sleep(300)
        _check_reminders_and_autorenew()


@app.on_event("startup")
def start_background_tasks() -> None:
    t = threading.Thread(target=_background_scheduler_loop, daemon=True)
    t.start()
