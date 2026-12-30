"""NSS 问卷提醒通知与飞书待办统一页面深链接与卡片按钮组装工具。

兼容 `MHERO_PUBLIC_BASE_URL` 环境变量（默认 `https://sso-after-sales.m-hero.com`）：
- 每日回访提醒通知与待办：`https://sso-after-sales.m-hero.com/nss/`（或带 `?date={day}`），按钮文案「进入 NSS 问卷提醒」；
- NSS 周报推送通知与待办：`https://sso-after-sales.m-hero.com/nss/weekly-reports`，按钮文案「查看 NSS 周报」。
"""

from __future__ import annotations

from contextlib import contextmanager
import copy
import inspect
import os
import re
import threading
from typing import Any
from urllib.parse import urlsplit

DEFAULT_PUBLIC_GATEWAY_URL = "https://sso-after-sales.m-hero.com"
REMINDER_ACTION_LABEL = "进入 NSS 问卷提醒"
WEEKLY_REPORT_ACTION_LABEL = "查看 NSS 周报"

_ISO_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_LOCAL_LINK_CTX = threading.local()


def resolve_nss_public_base(configured_base: str = "") -> str:
    """解析 NSS 公网根地址（形如 `https://sso-after-sales.m-hero.com/nss`），优先遵循 `MHERO_PUBLIC_BASE_URL`。"""
    env_base = (os.getenv("MHERO_PUBLIC_BASE_URL") or "").strip().rstrip("/")
    if env_base:
        return env_base if env_base.endswith("/nss") else f"{env_base}/nss"

    cfg = (configured_base or "").strip().rstrip("/")
    if cfg:
        parsed = urlsplit(cfg)
        # 若仅配置了网关域名根路径（无子路径且无本地开发端口），自动补齐 /nss 前缀
        if parsed.scheme in ("http", "https") and not parsed.path and ":" not in (parsed.netloc or ""):
            return f"{cfg}/nss"
        return cfg

    return f"{DEFAULT_PUBLIC_GATEWAY_URL}/nss"


def build_reminder_action_link(day: str = "", *, configured_base: str = "") -> tuple[str, str]:
    """生成每日回访提醒对应的公网页面深链接与按钮文案。"""
    base = resolve_nss_public_base(configured_base)
    clean_day = str(day or "").strip()[:10]
    if _ISO_DAY_RE.fullmatch(clean_day):
        return f"{base}/?date={clean_day}", REMINDER_ACTION_LABEL
    return f"{base}/", REMINDER_ACTION_LABEL


def build_weekly_report_action_link(*, configured_base: str = "") -> tuple[str, str]:
    """生成 NSS 周报对应的公网页面深链接与按钮文案。"""
    base = resolve_nss_public_base(configured_base)
    return f"{base}/weekly-reports", WEEKLY_REPORT_ACTION_LABEL


@contextmanager
def nss_dispatch_context(
    *,
    action_url: str,
    action_label: str,
    event_type: str = "",
    **meta: Any,
):
    """同时设置本地回退上下文与 `mhero_auth.heroclaw.heroclaw_context`（若可用）。"""
    prev_local = dict(getattr(_LOCAL_LINK_CTX, "meta", None) or {})
    merged_local = {
        **prev_local,
        "action_url": str(action_url or "").strip(),
        "action_label": str(action_label or "").strip(),
        "event_type": str(event_type or "").strip(),
        **{k: v for k, v in meta.items() if v is not None and v != ""},
    }
    _LOCAL_LINK_CTX.meta = merged_local

    hc_cm = None
    try:
        from mhero_auth.heroclaw import heroclaw_context

        hc_cm = heroclaw_context(
            action_url=merged_local["action_url"],
            action_label=merged_local["action_label"],
            event_type=merged_local["event_type"],
            **meta,
        )
    except Exception:  # noqa: BLE001
        hc_cm = None

    if hc_cm is not None:
        hc_cm.__enter__()
    try:
        yield merged_local
    finally:
        if hc_cm is not None:
            hc_cm.__exit__(None, None, None)
        _LOCAL_LINK_CTX.meta = prev_local


def current_dispatch_link() -> tuple[str, str, str]:
    """读取当前发送上下文中的 `(action_url, action_label, event_type)`。"""
    local_meta = dict(getattr(_LOCAL_LINK_CTX, "meta", None) or {})
    hc_meta: dict[str, Any] = {}
    try:
        from mhero_auth.heroclaw import current_heroclaw_context

        hc_meta = current_heroclaw_context()
    except Exception:  # noqa: BLE001
        hc_meta = {}
    url = str(local_meta.get("action_url") or hc_meta.get("action_url") or "").strip()
    label = str(local_meta.get("action_label") or hc_meta.get("action_label") or "").strip()
    ev = str(local_meta.get("event_type") or hc_meta.get("event_type") or "").strip()
    return url, label, ev


def ensure_text_with_action_link(text: str, action_url: str, action_label: str) -> str:
    """确保纯文本通知或飞书待办说明中包含清晰可点击的页面链接（幂等不重复追加）。"""
    clean_url = str(action_url or "").strip()
    raw_text = str(text or "")
    if not clean_url:
        return raw_text
    if re.search(rf"{re.escape(clean_url)}(?=$|[\s)）>\]\"'])", raw_text):
        return raw_text
    clean_label = str(action_label or REMINDER_ACTION_LABEL).strip() or REMINDER_ACTION_LABEL
    trimmed = raw_text.rstrip()
    if not trimmed:
        return f"{clean_label}：{clean_url}"
    return f"{trimmed}\n{clean_label}：{clean_url}"


def _card_has_action_button(elements: list[Any]) -> bool:
    for el in elements:
        if not isinstance(el, dict):
            continue
        if el.get("tag") == "action":
            for act in el.get("actions") or []:
                if isinstance(act, dict) and act.get("tag") == "button" and (act.get("url") or act.get("multi_url")):
                    return True
        if el.get("tag") == "column_set":
            for col in el.get("columns") or []:
                if isinstance(col, dict) and _card_has_action_button(col.get("elements") or []):
                    return True
    return False


def ensure_card_with_action_button(
    card: dict[str, Any],
    action_url: str,
    action_label: str,
) -> dict[str, Any]:
    """确保飞书交互卡片底部带有主样式页面跳转按钮（若已有按钮则不覆盖）。"""
    clean_url = str(action_url or "").strip()
    if not isinstance(card, dict) or not clean_url:
        return card
    elements = list(card.get("elements") or [])
    if _card_has_action_button(elements):
        return card
    clean_label = str(action_label or REMINDER_ACTION_LABEL).strip() or REMINDER_ACTION_LABEL
    action_block = {
        "tag": "action",
        "actions": [
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": clean_label},
                "type": "primary",
                "url": clean_url,
            }
        ],
    }
    out = copy.deepcopy(card)
    out_elements = list(out.get("elements") or [])
    if out_elements and isinstance(out_elements[-1], dict) and out_elements[-1].get("tag") == "note":
        out_elements.insert(len(out_elements) - 1, action_block)
    else:
        out_elements.append(action_block)
    out["elements"] = out_elements
    return out


def build_nss_feishu_card(
    title: str,
    body: str,
    *,
    footer: str,
    action_url: str,
    action_label: str,
    template: str = "blue",
) -> dict[str, Any]:
    """构建自带主跳转按钮的飞书交互卡片（兼容共享库与离线标准库兜底）。"""
    clean_url = str(action_url or "").strip()
    clean_label = str(action_label or REMINDER_ACTION_LABEL).strip() or REMINDER_ACTION_LABEL
    try:
        from mhero_auth.heroclaw import build_simple_feishu_card

        card = build_simple_feishu_card(
            title,
            body,
            template=template,
            footer=footer,
            button_text=clean_label,
            button_url=clean_url,
        )
        return ensure_card_with_action_button(card, clean_url, clean_label)
    except Exception:  # noqa: BLE001
        raw_card: dict[str, Any] = {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": str(title or "NSS 问卷提醒")[:120]},
                "template": template or "blue",
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": str(body or "").strip() or "—"}},
            ],
        }
        if footer:
            raw_card["elements"].append(
                {"tag": "note", "elements": [{"tag": "plain_text", "content": str(footer)}]}
            )
        return ensure_card_with_action_button(raw_card, clean_url, clean_label)


def send_via_heroclaw(
    hc_client: Any,
    *,
    action_url: str = "",
    action_label: str = "",
    event_type: str = "",
    **kwargs: Any,
) -> dict[str, Any]:
    """统一通过 `HeroClawClient.send` 投递，自动兼容 `action_url`/`action_label`/`event_type` 参数签名与上下文。"""
    ctx_url, ctx_label, ctx_ev = current_dispatch_link()
    eff_url = str(action_url or ctx_url or "").strip()
    eff_label = str(action_label or ctx_label or "").strip()
    eff_ev = str(event_type or ctx_ev or "").strip()

    send_fn = hc_client.send
    call_kwargs = dict(kwargs)
    try:
        sig = inspect.signature(send_fn)
        params = sig.parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if eff_url and (accepts_var_kw or "action_url" in params):
            call_kwargs["action_url"] = eff_url
        if eff_label and (accepts_var_kw or "action_label" in params):
            call_kwargs["action_label"] = eff_label
        if eff_ev and (accepts_var_kw or "event_type" in params):
            call_kwargs["event_type"] = eff_ev
    except (TypeError, ValueError):
        pass

    with nss_dispatch_context(action_url=eff_url, action_label=eff_label, event_type=eff_ev):
        return send_fn(**call_kwargs)
