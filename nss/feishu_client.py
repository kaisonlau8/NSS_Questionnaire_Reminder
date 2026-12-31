"""飞书 HeroClaw：tenant token、私聊与群聊文本。"""

from __future__ import annotations

import json
import os
import time

import requests
from dotenv import load_dotenv

from nss.jsonutil import load_json, save_json
from nss.links import (
    current_dispatch_buttons,
    current_dispatch_link,
    ensure_card_with_action_button,
    ensure_text_with_action_link,
    send_via_heroclaw,
)
from nss.paths import DATA_DIR, ROOT
from nss.time_utils import beijing_strftime, ensure_beijing_tz

ensure_beijing_tz()
load_dotenv(ROOT / ".env")

BASE_URL = "https://open.feishu.cn/open-apis"
_token_cache: dict = {"token": None, "expires_at": 0}


def _get_app_credentials() -> tuple[str, str]:
    app_id = os.getenv("APP_ID", "").strip()
    app_secret = os.getenv("APP_SECRET", "").strip()
    if not app_id or not app_secret:
        raise RuntimeError("缺少 APP_ID 或 APP_SECRET，请在 .env 中配置")
    return app_id, app_secret


def get_tenant_token() -> str:
    if _token_cache["token"] and time.time() < _token_cache["expires_at"]:
        return _token_cache["token"]
    app_id, app_secret = _get_app_credentials()
    resp = requests.post(
        f"{BASE_URL}/auth/v3/tenant_access_token/internal",
        json={"app_id": app_id, "app_secret": app_secret},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"获取 token 失败: {data.get('msg') or data}")
    _token_cache["token"] = data["tenant_access_token"]
    _token_cache["expires_at"] = time.time() + data.get("expire", 7200) - 300
    return _token_cache["token"]


def auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {get_tenant_token()}"}


def _heroclaw():
    try:
        from mhero_auth.heroclaw import HeroClawClient, is_heroclaw_enabled

        if is_heroclaw_enabled():
            return HeroClawClient("nss")
    except Exception:  # noqa: BLE001
        return None
    return None


def send_text_message(
    open_id: str,
    text: str,
    *,
    action_url: str = "",
    action_label: str = "",
    buttons: list[dict] | None = None,
) -> dict:
    ctx_url, ctx_label, ctx_ev = current_dispatch_link()
    eff_buttons = buttons if buttons is not None else current_dispatch_buttons()
    eff_url = str(action_url or ctx_url or (eff_buttons[0]["url"] if eff_buttons else "")).strip()
    eff_label = str(action_label or ctx_label or (eff_buttons[0]["label"] if eff_buttons else "")).strip()
    hc = _heroclaw()
    if hc is not None:
        res = send_via_heroclaw(
            hc,
            channel="notify",
            sub_type="text",
            open_id=open_id,
            text=text,
            action_url=eff_url,
            action_label=eff_label,
            event_type=ctx_ev,
            buttons=eff_buttons or None,
        )
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "飞书消息发送失败")
        return {"message_id": res.get("external_id") or res.get("message_id") or ""}
    final_text = ensure_text_with_action_link(text, eff_url, eff_label) if eff_url else text
    resp = requests.post(
        f"{BASE_URL}/im/v1/messages?receive_id_type=open_id",
        headers={**auth_headers(), "Content-Type": "application/json"},
        json={"receive_id": open_id, "msg_type": "text", "content": json.dumps({"text": final_text})},
        timeout=20,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(data.get("msg") or f"发送失败: {data}")
    return data.get("data") or {}


def send_card_message(
    open_id: str,
    card: dict,
    *,
    action_url: str = "",
    action_label: str = "",
    buttons: list[dict] | None = None,
) -> dict:
    ctx_url, ctx_label, ctx_ev = current_dispatch_link()
    eff_buttons = buttons if buttons is not None else current_dispatch_buttons()
    eff_url = str(action_url or ctx_url or (eff_buttons[0]["url"] if eff_buttons else "")).strip()
    eff_label = str(action_label or ctx_label or (eff_buttons[0]["label"] if eff_buttons else "")).strip()
    final_card = (
        ensure_card_with_action_button(card, eff_url, eff_label, buttons=eff_buttons or None)
        if (eff_url or eff_buttons)
        else card
    )
    hc = _heroclaw()
    if hc is not None:
        res = send_via_heroclaw(
            hc,
            channel="notify",
            sub_type="interactive",
            open_id=open_id,
            card=final_card,
            action_url=eff_url,
            action_label=eff_label,
            event_type=ctx_ev,
            buttons=eff_buttons or None,
        )
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "飞书卡片发送失败")
        return {"message_id": res.get("external_id") or res.get("message_id") or ""}
    resp = requests.post(
        f"{BASE_URL}/im/v1/messages?receive_id_type=open_id",
        headers={**auth_headers(), "Content-Type": "application/json"},
        json={"receive_id": open_id, "msg_type": "interactive", "content": json.dumps(final_card, ensure_ascii=False)},
        timeout=20,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(data.get("msg") or f"发送失败: {data}")
    return data.get("data") or {}


def send_chat_text(
    chat_id: str,
    text: str,
    *,
    action_url: str = "",
    action_label: str = "",
    buttons: list[dict] | None = None,
) -> dict:
    if not chat_id or not chat_id.strip():
        raise ValueError("缺少飞书群 chat_id")
    ctx_url, ctx_label, ctx_ev = current_dispatch_link()
    eff_buttons = buttons if buttons is not None else current_dispatch_buttons()
    eff_url = str(action_url or ctx_url or (eff_buttons[0]["url"] if eff_buttons else "")).strip()
    eff_label = str(action_label or ctx_label or (eff_buttons[0]["label"] if eff_buttons else "")).strip()
    hc = _heroclaw()
    if hc is not None:
        res = send_via_heroclaw(
            hc,
            channel="notify",
            sub_type="chat_text",
            chat_id=chat_id.strip(),
            recipient_name="飞书群组",
            recipient_role="group",
            text=text,
            action_url=eff_url,
            action_label=eff_label,
            event_type=ctx_ev,
            buttons=eff_buttons or None,
        )
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "群消息发送失败")
        return {"message_id": res.get("external_id") or res.get("message_id") or ""}
    final_text = ensure_text_with_action_link(text, eff_url, eff_label) if eff_url else text
    resp = requests.post(
        f"{BASE_URL}/im/v1/messages?receive_id_type=chat_id",
        headers={**auth_headers(), "Content-Type": "application/json"},
        json={"receive_id": chat_id.strip(), "msg_type": "text", "content": json.dumps({"text": final_text}, ensure_ascii=False)},
        timeout=20,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(data.get("msg") or "群消息发送失败")
    return data.get("data") or {}


def send_chat_card(
    chat_id: str,
    card: dict,
    *,
    action_url: str = "",
    action_label: str = "",
    buttons: list[dict] | None = None,
) -> dict:
    if not chat_id or not chat_id.strip():
        raise ValueError("缺少飞书群 chat_id")
    ctx_url, ctx_label, ctx_ev = current_dispatch_link()
    eff_buttons = buttons if buttons is not None else current_dispatch_buttons()
    eff_url = str(action_url or ctx_url or (eff_buttons[0]["url"] if eff_buttons else "")).strip()
    eff_label = str(action_label or ctx_label or (eff_buttons[0]["label"] if eff_buttons else "")).strip()
    final_card = (
        ensure_card_with_action_button(card, eff_url, eff_label, buttons=eff_buttons or None)
        if (eff_url or eff_buttons)
        else card
    )
    hc = _heroclaw()
    if hc is not None:
        res = send_via_heroclaw(
            hc,
            channel="notify",
            sub_type="chat_card",
            chat_id=chat_id.strip(),
            recipient_name="飞书群组",
            recipient_role="group",
            card=final_card,
            action_url=eff_url,
            action_label=eff_label,
            event_type=ctx_ev,
            buttons=eff_buttons or None,
        )
        if not res.get("ok"):
            raise RuntimeError(res.get("error") or "群卡片发送失败")
        return {"message_id": res.get("external_id") or res.get("message_id") or ""}
    resp = requests.post(
        f"{BASE_URL}/im/v1/messages?receive_id_type=chat_id",
        headers={**auth_headers(), "Content-Type": "application/json"},
        json={"receive_id": chat_id.strip(), "msg_type": "interactive", "content": json.dumps(final_card, ensure_ascii=False)},
        timeout=20,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(data.get("msg") or "群卡片发送失败")
    return data.get("data") or {}


def app_id() -> str:
    return os.getenv("APP_ID", "").strip()


_PHONE_CACHE = DATA_DIR / "phone_open_ids.json"


def _load_phone_cache() -> dict[str, str]:
    data = load_json(_PHONE_CACHE, {})
    return data.get("by_phone") or {}


def _save_phone_cache(cache: dict[str, str]) -> None:
    save_json(
        _PHONE_CACHE,
        {
            "updated_at": beijing_strftime("%Y-%m-%d %H:%M:%S"),
            "by_phone": cache,
        },
    )


def normalize_phone(phone: str) -> str:
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    return digits


def resolve_phone_to_open_id(phone: str) -> str | None:
    phone = normalize_phone(phone)
    if len(phone) != 11:
        return None
    cache = _load_phone_cache()
    if phone in cache:
        return cache[phone]
    hc = _heroclaw()
    if hc is not None:
        resolved = hc.resolve_phones([phone])
        open_id_hc = resolved.get(phone) or ""
        if open_id_hc:
            cache[phone] = open_id_hc
            _save_phone_cache(cache)
            return open_id_hc
        return None
    resp = requests.post(
        f"{BASE_URL}/contact/v3/users/batch_get_id?user_id_type=open_id",
        headers=auth_headers(),
        json={"mobiles": [phone], "emails": [], "include_resigned": False},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        return None
    user_list = data.get("data", {}).get("user_list") or []
    if not user_list:
        return None
    open_id = user_list[0].get("user_id") or user_list[0].get("open_id") or ""
    if open_id:
        cache[phone] = open_id
        _save_phone_cache(cache)
    return open_id or None
