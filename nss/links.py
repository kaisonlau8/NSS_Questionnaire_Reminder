"""NSS 问卷提醒通知与飞书待办统一页面深链接与卡片交互按钮组装工具。

兼容 `MHERO_PUBLIC_BASE_URL` 环境变量（默认 `https://sso-after-sales.m-hero.com`）：
- 单店回访提醒卡片：
  1. `[查看待回访名单]`（`primary`，`https://sso-after-sales.m-hero.com/nss/stores/<store_code>`；无门店编码时回退 `/nss/?date={day}`）
  2. `[前往 NSS 概览]`（`default`，`https://sso-after-sales.m-hero.com/nss/`）
- 周报 / 汇总提醒卡片：
  1. `[查看回访周报]`（`primary`，`https://sso-after-sales.m-hero.com/nss/weekly-reports`）
  2. `[查看待回访数据]`（`default`，`https://sso-after-sales.m-hero.com/nss/data`）
"""

from __future__ import annotations

from contextlib import contextmanager
import copy
import inspect
import os
import re
import threading
from typing import Any, Sequence
from urllib.parse import quote, urlsplit

DEFAULT_PUBLIC_GATEWAY_URL = "https://sso-after-sales.m-hero.com"
DEFAULT_CARD_FOOTER = "猛士售后智能管理 · NSS 问卷提醒"
REMINDER_ACTION_LABEL = "查看待回访名单"
REMINDER_SECONDARY_LABEL = "前往 NSS 概览"
WEEKLY_REPORT_ACTION_LABEL = "查看回访周报"
WEEKLY_SECONDARY_LABEL = "查看待回访数据"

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


def build_reminder_action_link(
    day: str = "",
    *,
    store_code: str = "",
    configured_base: str = "",
) -> tuple[str, str]:
    """生成回访提醒对应的主跳转深链接与按钮文案（有门店编码直链单店工作台，否则回退概览日期视图）。"""
    base = resolve_nss_public_base(configured_base)
    clean_code = str(store_code or "").strip().upper()
    if clean_code:
        return f"{base}/stores/{quote(clean_code, safe='')}", REMINDER_ACTION_LABEL
    clean_day = str(day or "").strip()[:10]
    if _ISO_DAY_RE.fullmatch(clean_day):
        return f"{base}/?date={clean_day}", REMINDER_ACTION_LABEL
    return f"{base}/", REMINDER_ACTION_LABEL


def build_reminder_buttons(
    store_code: str = "",
    *,
    day: str = "",
    configured_base: str = "",
) -> list[dict[str, str]]:
    """生成单店回访提醒卡片标准双按钮：`[查看待回访名单]`（primary）+ `[前往 NSS 概览]`（default）。"""
    base = resolve_nss_public_base(configured_base)
    primary_url, primary_label = build_reminder_action_link(
        day,
        store_code=store_code,
        configured_base=configured_base,
    )
    return [
        {"label": primary_label, "url": primary_url, "type": "primary"},
        {"label": REMINDER_SECONDARY_LABEL, "url": f"{base}/", "type": "default"},
    ]


def build_weekly_report_action_link(*, configured_base: str = "") -> tuple[str, str]:
    """生成 NSS 周报对应的公网页面深链接与主按钮文案。"""
    base = resolve_nss_public_base(configured_base)
    return f"{base}/weekly-reports", WEEKLY_REPORT_ACTION_LABEL


def build_weekly_report_buttons(*, configured_base: str = "") -> list[dict[str, str]]:
    """生成周报 / 汇总提醒卡片标准双按钮：`[查看回访周报]`（primary）+ `[查看待回访数据]`（default）。"""
    base = resolve_nss_public_base(configured_base)
    return [
        {"label": WEEKLY_REPORT_ACTION_LABEL, "url": f"{base}/weekly-reports", "type": "primary"},
        {"label": WEEKLY_SECONDARY_LABEL, "url": f"{base}/data", "type": "default"},
    ]


def _normalize_buttons(buttons: Sequence[dict[str, Any]] | None) -> list[dict[str, str]]:
    if not buttons:
        return []
    out: list[dict[str, str]] = []
    for item in buttons:
        if not isinstance(item, dict):
            continue
        lbl = str(item.get("label") or item.get("text") or "").strip()[:40]
        url = str(item.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        raw_t = str(item.get("type") or "default").strip().lower()
        b_type = "danger" if raw_t in ("danger", "red") else ("primary" if raw_t == "primary" else "default")
        out.append({"label": lbl or "查看详情", "url": url, "type": b_type})
    return out


@contextmanager
def nss_dispatch_context(
    *,
    action_url: str,
    action_label: str,
    event_type: str = "",
    buttons: Sequence[dict[str, Any]] | None = None,
    **meta: Any,
):
    """同时设置本地回退上下文与 `mhero_auth.heroclaw.heroclaw_context`（若可用）。"""
    prev_local = dict(getattr(_LOCAL_LINK_CTX, "meta", None) or {})
    norm_btns = _normalize_buttons(buttons)
    merged_local: dict[str, Any] = {
        **prev_local,
        "action_url": str(action_url or "").strip(),
        "action_label": str(action_label or "").strip(),
        "event_type": str(event_type or "").strip(),
        **{k: v for k, v in meta.items() if v is not None and v != ""},
    }
    if norm_btns:
        merged_local["buttons"] = norm_btns
    _LOCAL_LINK_CTX.meta = merged_local

    hc_cm = None
    try:
        from mhero_auth.heroclaw import heroclaw_context

        hc_kwargs = dict(meta)
        if norm_btns:
            hc_kwargs["buttons"] = norm_btns
        hc_cm = heroclaw_context(
            action_url=merged_local["action_url"],
            action_label=merged_local["action_label"],
            event_type=merged_local["event_type"],
            **hc_kwargs,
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


def current_dispatch_buttons() -> list[dict[str, str]]:
    """读取当前发送上下文中的结构化卡片按钮列表。"""
    local_meta = dict(getattr(_LOCAL_LINK_CTX, "meta", None) or {})
    if isinstance(local_meta.get("buttons"), list) and local_meta["buttons"]:
        return _normalize_buttons(local_meta["buttons"])
    try:
        from mhero_auth.heroclaw import current_heroclaw_context

        hc_meta = current_heroclaw_context()
        if isinstance(hc_meta.get("buttons"), list):
            return _normalize_buttons(hc_meta["buttons"])
    except Exception:  # noqa: BLE001
        pass
    return []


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


def _build_stdlib_action_blocks(buttons: Sequence[dict[str, str]]) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    for i in range(0, len(buttons), 3):
        row = buttons[i : i + 3]
        actions = []
        for btn in row:
            u = btn["url"]
            actions.append(
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": btn["label"]},
                    "type": btn["type"],
                    "url": u,
                    "multi_url": {"url": u, "pc_url": u, "android_url": u, "ios_url": u},
                }
            )
        blocks.append({"tag": "action", "actions": actions})
    return blocks


def ensure_card_with_action_button(
    card: dict[str, Any],
    action_url: str,
    action_label: str,
    *,
    buttons: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """确保飞书交互卡片底部带有结构化交互按钮（若已有按钮则不覆盖）。"""
    if not isinstance(card, dict):
        return card
    elements = list(card.get("elements") or [])
    if _card_has_action_button(elements):
        return card
    norm_btns = _normalize_buttons(buttons)
    clean_url = str(action_url or "").strip()
    clean_label = str(action_label or REMINDER_ACTION_LABEL).strip() or REMINDER_ACTION_LABEL
    if not norm_btns and clean_url:
        norm_btns = [{"label": clean_label, "url": clean_url, "type": "primary"}]
    if not norm_btns:
        return card
    action_blocks = _build_stdlib_action_blocks(norm_btns)
    out = copy.deepcopy(card)
    out_elements = list(out.get("elements") or [])
    insert_at = len(out_elements) - 1 if (out_elements and isinstance(out_elements[-1], dict) and out_elements[-1].get("tag") == "note") else len(out_elements)
    out_elements[insert_at:insert_at] = action_blocks
    out["elements"] = out_elements
    return out


def build_nss_feishu_card(
    title: str,
    body: str,
    *,
    footer: str = DEFAULT_CARD_FOOTER,
    action_url: str = "",
    action_label: str = "",
    buttons: Sequence[dict[str, Any]] | None = None,
    template: str = "blue",
) -> dict[str, Any]:
    """构建自带结构化交互按钮的飞书交互卡片（兼容共享库与离线标准库兜底）。"""
    norm_btns = _normalize_buttons(buttons)
    clean_url = str(action_url or (norm_btns[0]["url"] if norm_btns else "")).strip()
    clean_label = str(action_label or (norm_btns[0]["label"] if norm_btns else REMINDER_ACTION_LABEL)).strip() or REMINDER_ACTION_LABEL
    eff_footer = str(footer or DEFAULT_CARD_FOOTER)
    try:
        from mhero_auth.heroclaw import build_simple_feishu_card

        card = build_simple_feishu_card(
            title,
            body,
            template=template,
            footer=eff_footer,
            action_url=clean_url,
            action_label=clean_label,
            buttons=norm_btns or None,
        )
        return ensure_card_with_action_button(card, clean_url, clean_label, buttons=norm_btns)
    except Exception:  # noqa: BLE001
        raw_card: dict[str, Any] = {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": str(title or "NSS 问卷提醒")[:120]},
                "template": template or "blue",
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": str(body or "").strip() or "-"}},
            ],
        }
        if eff_footer:
            raw_card["elements"].append(
                {"tag": "note", "elements": [{"tag": "plain_text", "content": eff_footer}]}
            )
        return ensure_card_with_action_button(raw_card, clean_url, clean_label, buttons=norm_btns)


def send_via_heroclaw(
    hc_client: Any,
    *,
    action_url: str = "",
    action_label: str = "",
    event_type: str = "",
    buttons: Sequence[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """统一通过 `HeroClawClient.send` 投递，原生透传 `buttons`、`action_url`、`action_label` 与 `event_type`。"""
    ctx_url, ctx_label, ctx_ev = current_dispatch_link()
    eff_buttons = _normalize_buttons(buttons) or current_dispatch_buttons()
    eff_url = str(action_url or ctx_url or (eff_buttons[0]["url"] if eff_buttons else "")).strip()
    eff_label = str(action_label or ctx_label or (eff_buttons[0]["label"] if eff_buttons else "")).strip()
    eff_ev = str(event_type or ctx_ev or "").strip()

    send_fn = hc_client.send
    call_kwargs = dict(kwargs)
    try:
        sig = inspect.signature(send_fn)
        params = sig.parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if eff_buttons and (accepts_var_kw or "buttons" in params):
            call_kwargs["buttons"] = eff_buttons
        if eff_url and (accepts_var_kw or "action_url" in params):
            call_kwargs["action_url"] = eff_url
        if eff_label and (accepts_var_kw or "action_label" in params):
            call_kwargs["action_label"] = eff_label
        if eff_ev and (accepts_var_kw or "event_type" in params):
            call_kwargs["event_type"] = eff_ev
    except (TypeError, ValueError):
        pass

    with nss_dispatch_context(
        action_url=eff_url,
        action_label=eff_label,
        event_type=eff_ev,
        buttons=eff_buttons or None,
    ):
        return send_fn(**call_kwargs)
