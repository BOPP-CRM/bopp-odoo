"""Build LINE Flex Message bubble JSON from admin-friendly structured fields.

Portal admins never need to author raw Flex JSON. The structured `bubble`
config is converted into a valid bubble object that `_build_line_messages`
already accepts.
"""

from __future__ import annotations

import json
import re

from odoo.exceptions import ValidationError

_HEX_COLOR_RE = re.compile(r"^#([0-9a-fA-F]{6})$")
_DEFAULT_ACCENT = "#E85D04"
_DEFAULT_HEADER_BG = "#1F2937"


def _clean(value):
    # Odoo empty Char/Text fields are False; treat like None/blank.
    if value is None or value is False:
        return ""
    return str(value).strip()


def _normalize_color(value, default=_DEFAULT_ACCENT):
    color = _clean(value) or default
    if not _HEX_COLOR_RE.match(color):
        raise ValidationError("สีต้องเป็นรหัส hex เช่น #E85D04")
    return color.upper()


def _normalize_https_url(value, field_label):
    """Return a https URL, or "" when value is empty/blank (no hero / no CTA).

    Empty string, whitespace, None, and Odoo False are valid "omitted" values
    and must never raise. Non-empty non-https values still raise ValidationError.
    """
    url = _clean(value)
    if not url:
        return ""
    if not url.startswith("https://"):
        raise ValidationError(f"{field_label} ต้องเป็น URL แบบ https")
    return url


def build_reward_highlight(coupon=None, point_value=None, point_currency_name=None):
    """Auto reward line shown on the bubble when a coupon/points reward is attached.

    Plain text only — no gift/sparkle emoji prefixes (LINE Flex reward pill).
    """
    if coupon:
        value = coupon.value
        currency = coupon.currency_id.name if coupon.currency_id else ""
        if value:
            suffix = f" ({value:g} {currency})".rstrip() if currency else f" ({value:g})"
            return f"{coupon.name}{suffix}"
        return f"{coupon.name}"

    if point_value:
        currency = _clean(point_currency_name) or "Points"
        try:
            amount = float(point_value)
        except (TypeError, ValueError):
            amount = 0
        if amount > 0:
            return f"+{amount:g} {currency}"
    return ""


def apply_default_reward_cta(config, default_cta):
    """Fill empty cta_url / cta_label from a partner default_cta dict (non-destructive).

    Manual overrides win: if the admin already set cta_url (or button_url), leave both
    CTA fields alone. If only the URL is missing, populate URL and fill label when empty.
    """
    if not isinstance(config, dict):
        return config
    if not isinstance(default_cta, dict):
        return config

    default_url = _clean(default_cta.get("cta_url"))
    default_label = _clean(default_cta.get("cta_label"))
    if not default_url:
        return config

    merged = dict(config)
    existing_url = _clean(merged.get("cta_url") or merged.get("button_url"))
    existing_label = _clean(merged.get("cta_label") or merged.get("button_label"))
    if existing_url:
        return merged

    merged["cta_url"] = default_url
    if not existing_label and default_label:
        merged["cta_label"] = default_label
    return merged


def _resolve_header_text(config):
    """Return explicit header/badge text, or "" when empty/whitespace.

    Accepts ``header_text``, ``badge_text``, or string ``header``. Never invents
    a fallback (e.g. partner.name) — callers must omit the colored Flex
    ``header`` block entirely when this returns empty.
    """
    for key in ("header_text", "badge_text", "header"):
        raw = config.get(key)
        # Ignore nested Flex header objects; only plain text aliases count.
        if raw is None or isinstance(raw, (dict, list, bool)):
            continue
        text = _clean(raw)
        if text:
            return text
    return ""


def build_flex_bubble(config, reward_text=None, fallback_hero_url=None):
    """Return a LINE Flex bubble dict from structured admin fields.

    Supported config keys:
      - header_text / badge_text / header (string; omit Flex header when empty)
      - accent_color / header_color
      - hero_image_url
      - title
      - body / description
      - reward_text (optional override; otherwise use reward_text arg)
      - cta_label / button_label
      - cta_url / button_url
      - alt_text (consumed by caller for the outer flex message)

    When header text is empty/whitespace, the ``header`` key is omitted from the
    bubble JSON so LINE does not render a colored header bar.
    """
    if not isinstance(config, dict):
        raise ValidationError("bubble ต้องเป็น object")

    header_text = _resolve_header_text(config)
    title = _clean(config.get("title"))
    body = _clean(config.get("body") or config.get("description"))
    accent = _normalize_color(
        config.get("accent_color") or config.get("header_color"),
        default=_DEFAULT_ACCENT,
    )
    hero_url = _normalize_https_url(
        config.get("hero_image_url") or fallback_hero_url,
        "รูป Hero",
    )
    reward = _clean(config.get("reward_text") or reward_text)
    cta_label = _clean(config.get("cta_label") or config.get("button_label"))
    cta_url = _normalize_https_url(
        config.get("cta_url") or config.get("button_url"),
        "ปุ่ม CTA",
    )

    if not title and not body and not reward and not hero_url and not header_text:
        raise ValidationError("กรุณาระบุเนื้อหา bubble อย่างน้อย title, body หรือรูปภาพ")

    if cta_label and not cta_url:
        raise ValidationError("กรุณาระบุ cta_url เมื่อมีปุ่ม CTA")
    if cta_url and not cta_label:
        cta_label = "ดูรายละเอียด"

    bubble = {"type": "bubble"}

    # Only render the colored header bar when the admin provided text.
    if header_text:
        bubble["header"] = {
            "type": "box",
            "layout": "vertical",
            "paddingAll": "12px",
            "backgroundColor": accent,
            "contents": [
                {
                    "type": "text",
                    "text": header_text[:40],
                    "color": "#FFFFFF",
                    "weight": "bold",
                    "size": "sm",
                    "wrap": True,
                }
            ],
        }

    if hero_url:
        bubble["hero"] = {
            "type": "image",
            "url": hero_url,
            "size": "full",
            "aspectRatio": "20:13",
            "aspectMode": "cover",
        }

    body_contents = []
    if title:
        body_contents.append({
            "type": "text",
            "text": title[:100],
            "weight": "bold",
            "size": "lg",
            "wrap": True,
            "color": _DEFAULT_HEADER_BG,
        })
    if body:
        body_contents.append({
            "type": "text",
            "text": body[:500],
            "size": "sm",
            "wrap": True,
            "color": "#4B5563",
            "margin": "md" if title else "none",
        })
    if reward:
        body_contents.append({
            "type": "box",
            "layout": "vertical",
            "margin": "lg",
            "paddingAll": "10px",
            "backgroundColor": "#FFF7ED",
            "cornerRadius": "8px",
            "contents": [
                {
                    "type": "text",
                    "text": reward[:120],
                    "size": "sm",
                    "weight": "bold",
                    "color": accent,
                    "wrap": True,
                }
            ],
        })

    if not body_contents:
        body_contents.append({
            "type": "text",
            "text": header_text or "ข้อความจากร้านค้า",
            "wrap": True,
            "size": "sm",
        })

    bubble["body"] = {
        "type": "box",
        "layout": "vertical",
        "contents": body_contents,
        "paddingAll": "16px",
    }

    if cta_label and cta_url:
        bubble["footer"] = {
            "type": "box",
            "layout": "vertical",
            "spacing": "sm",
            "contents": [
                {
                    "type": "button",
                    "style": "primary",
                    "color": accent,
                    "height": "sm",
                    "action": {
                        "type": "uri",
                        "label": cta_label[:40],
                        "uri": cta_url,
                    },
                }
            ],
            "paddingAll": "12px",
        }

    return bubble


def bubble_config_to_flex_payload(config, reward_text=None, fallback_hero_url=None):
    """Serialize a structured bubble config into the flex_payload JSON string."""
    bubble = build_flex_bubble(config, reward_text=reward_text, fallback_hero_url=fallback_hero_url)
    return json.dumps(bubble, ensure_ascii=False)


def extract_alt_text(config, fallback="ข้อความจากร้านค้า"):
    if not isinstance(config, dict):
        return fallback
    return _clean(config.get("alt_text")) or _clean(config.get("title")) or fallback
