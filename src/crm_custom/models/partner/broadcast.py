import json
import logging
from datetime import date, datetime, timedelta, timezone

from dateutil import parser as dateutil_parser
from dateutil.relativedelta import relativedelta

from odoo import api, fields, models
from odoo.exceptions import ValidationError

from .flex_bubble import (
    apply_default_reward_cta,
    build_reward_highlight,
    bubble_config_to_flex_payload,
    extract_alt_text,
)
from .line_messaging import LINE_MULTICAST_MAX_RECIPIENTS, LineRateLimited

_logger = logging.getLogger(__name__)

BROADCAST_RECIPIENT_CHUNK = LINE_MULTICAST_MAX_RECIPIENTS
BROADCAST_MAX_CHUNKS_PER_RUN = 10
SCHEDULE_MIN_LEAD = timedelta(minutes=1)
SCHEDULE_MAX_BATCH = 50
# Portal "status" filter aliases → model state value(s).
# A string means one state; a tuple means OR across those states.
PORTAL_STATUS_TO_STATE = {
    "scheduled": "scheduled",
    "pending": "pending",
    "running": "running",
    "sending": "running",
    "processing": "pending",
    "active": ("pending", "running"),
    "sent": "done",
    "done": "done",
    "completed": "done",
    "complete": "done",
    "failed": "failed",
    "cancelled": "cancelled",
    "canceled": "cancelled",
}

_ANY = "any"
_GENDER_SELECTION = [(_ANY, "ทั้งหมด"), ("M", "ชาย"), ("F", "หญิง"), ("O", "อื่นๆ")]
_VERIFIED_SELECTION = [(_ANY, "ทั้งหมด"), ("yes", "ยืนยันแล้ว"), ("no", "ยังไม่ยืนยัน")]

# Last-active definition used by audience filters (documented for Portal consumers):
# greatest of crm.user.write_date, latest crm.user.point.given_date, and
# latest crm.user.coupon.acquired_date for that member. This approximates real
# engagement without requiring a separate activity log table.
LAST_ACTIVE_DEFINITION = (
    "max(write_date, latest point given_date, latest coupon acquired_date)"
)


class PartnerBroadcast(models.Model):
    _name = "partner.broadcast"
    _description = "Partner Broadcast"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _order = "create_date desc"

    name = fields.Char(string="Name", required=True, tracking=True)
    partner_id = fields.Many2one(
        "partner",
        string="Partner",
        required=True,
        ondelete="cascade",
        index=True,
    )
    created_by_portal_user_id = fields.Many2one(
        "res.users",
        string="Created By Portal User",
        ondelete="set null",
        index=True,
        readonly=True,
    )
    state = fields.Selection(
        [
            ("draft", "Draft"),
            ("scheduled", "Scheduled"),
            ("pending", "Pending"),
            ("running", "Running"),
            ("done", "Done"),
            ("failed", "Failed"),
            ("cancelled", "Cancelled"),
        ],
        string="State",
        default="draft",
        required=True,
        index=True,
        tracking=True,
    )
    scheduled_at = fields.Datetime(
        string="Scheduled At",
        index=True,
        tracking=True,
        help="UTC datetime when a scheduled broadcast should start. Empty for immediate jobs.",
    )
    dry_run = fields.Boolean(string="Dry Run", default=False)
    source = fields.Selection(
        [
            ("manual", "Manual"),
            ("birthday_auto", "Birthday Reminder"),
            ("rule_manual", "Coupon Rule (Manual)"),
            ("rule_auto", "Coupon Rule (Scheduled)"),
        ],
        string="Source",
        default="manual",
        required=True,
        index=True,
    )
    birthday_reward_id = fields.Many2one(
        "partner.birthday.reward",
        string="Birthday Reward",
        ondelete="set null",
        index=True,
    )

    distribution_rule_id = fields.Many2one(
        "partner.coupon.distribution.rule",
        string="Distribution Rule",
        ondelete="set null",
        index=True,
    )
    send_line = fields.Boolean(
        string="Send LINE Message",
        default=True,
        help="ปิดเพื่อแจกคูปอง/พอยต์อย่างเดียวโดยไม่ส่งข้อความ LINE",
    )

    message_type = fields.Selection(
        [("text", "Text"), ("flex", "Flex"), ("bubble", "Bubble Builder")],
        string="Message Type",
        default="text",
        required=True,
    )
    message_text = fields.Text(string="Message Text")
    flex_payload = fields.Text(string="Flex Payload (JSON)")
    bubble_config = fields.Text(
        string="Bubble Config (JSON)",
        help="Structured admin-friendly bubble fields; compiled into flex_payload server-side.",
    )
    attach_image_url = fields.Char(string="Attach Image URL")
    include_coupon = fields.Boolean(string="Grant Coupon", default=False)
    coupon_id = fields.Many2one(
        "partner.coupon",
        string="Coupon",
        ondelete="restrict",
        domain="[('partner_id', '=', partner_id)]",
    )
    include_points = fields.Boolean(string="Grant Points", default=False)
    point_value = fields.Float(string="Point Value", default=0.0)
    point_currency_id = fields.Many2one(
        "crm.partner.currency",
        string="Point Currency",
        ondelete="restrict",
        domain="[('partner_id', '=', partner_id)]",
    )
    point_note = fields.Char(string="Point Note")

    seg_gender = fields.Selection(_GENDER_SELECTION, string="Gender", default=_ANY, required=True)
    seg_age_min = fields.Integer(string="Age Min")
    seg_age_max = fields.Integer(string="Age Max")
    seg_tier_ids = fields.Many2many("partner.tier", string="Tiers")
    seg_signup_from = fields.Datetime(string="Signup From")
    seg_signup_to = fields.Datetime(string="Signup To")
    seg_email_verified = fields.Selection(_VERIFIED_SELECTION, string="Email Verified", default=_ANY, required=True)
    seg_phone_verified = fields.Selection(_VERIFIED_SELECTION, string="Phone Verified", default=_ANY, required=True)
    seg_birth_month = fields.Integer(
        string="Birth Month",
        help="1-12; filter members whose birth_date month matches.",
    )
    seg_last_active_from = fields.Datetime(string="Last Active From")
    seg_last_active_to = fields.Datetime(string="Last Active To")
    seg_inactive_days = fields.Integer(
        string="Inactive Days",
        help="Members whose last activity is older than N days (mutually exclusive with last_active_to).",
    )
    seg_points_currency_id = fields.Many2one(
        "crm.partner.currency",
        string="Points Filter Currency",
        ondelete="set null",
        domain="[('partner_id', '=', partner_id)]",
    )
    seg_points_min = fields.Float(string="Points Balance Min")
    seg_points_max = fields.Float(string="Points Balance Max")
    seg_member_ids = fields.Many2many(
        "crm.user",
        "partner_broadcast_member_filter_rel",
        "broadcast_id",
        "user_id",
        string="Specific Members",
        help="When set, broadcast targets only these members (1-on-1 / explicit list).",
    )
    require_line_user_id = fields.Boolean(
        string="Require LINE User ID",
        default=False,
        help="When true (or when send_line is enabled), only members with a non-empty line_user_id are included.",
    )

    total_recipients = fields.Integer(string="Total", default=0)
    processed = fields.Integer(string="Processed", default=0)
    coupon_granted = fields.Integer(string="Coupons Granted", default=0)
    points_granted = fields.Integer(string="Points Granted", default=0)
    line_sent = fields.Integer(string="LINE Sent", default=0)
    line_failed = fields.Integer(string="LINE Failed", default=0)
    preflight_error = fields.Text(string="Preflight Error")
    last_error = fields.Text(string="Last Error")
    started_at = fields.Datetime(string="Started At")
    finished_at = fields.Datetime(string="Finished At")

    pending_recipient_ids = fields.Many2many(
        "crm.user",
        "partner_broadcast_pending_rel",
        "broadcast_id",
        "user_id",
        string="Pending Recipients",
    )
    recipient_ids = fields.One2many(
        "partner.broadcast.recipient",
        "broadcast_id",
        string="Recipients",
    )

    # ------------------------------------------------------------------
    # Audience
    # ------------------------------------------------------------------
    def _build_audience_domain(self):
        self.ensure_one()
        domain = [("partner_id", "=", self.partner_id.id), ("active", "=", True)]

        if self.seg_member_ids:
            domain.append(("id", "in", self.seg_member_ids.ids))

        if self.seg_gender and self.seg_gender != _ANY:
            domain.append(("gender", "=", self.seg_gender))

        if self.seg_tier_ids:
            domain.append(("tier_id", "in", self.seg_tier_ids.ids))

        if self.seg_signup_from:
            domain.append(("create_date", ">=", self.seg_signup_from))
        if self.seg_signup_to:
            domain.append(("create_date", "<=", self.seg_signup_to))

        if self.seg_email_verified == "yes":
            domain.append(("is_email_verified", "=", True))
        elif self.seg_email_verified == "no":
            domain.append(("is_email_verified", "=", False))

        if self.seg_phone_verified == "yes":
            domain.append(("is_phone_verified", "=", True))
        elif self.seg_phone_verified == "no":
            domain.append(("is_phone_verified", "=", False))

        today = fields.Date.context_today(self)
        if self.seg_age_min and self.seg_age_min > 0:
            domain.append(("birth_date", "<=", today - relativedelta(years=self.seg_age_min)))
        if self.seg_age_max and self.seg_age_max > 0:
            domain.append((
                "birth_date",
                ">=",
                today - relativedelta(years=self.seg_age_max + 1) + relativedelta(days=1),
            ))

        if self.require_line_user_id or self.send_line:
            domain.append(("line_user_id", "!=", False))
            domain.append(("line_user_id", "!=", ""))

        return domain

    def _last_active_bounds(self):
        """Return (from_dt, to_dt) for last-active filtering, or (None, None).

        Unset Odoo Datetime fields are ``False``; callers that bind SQL params
        MUST use ``None`` (NULL) — ``False::timestamp`` raises in PostgreSQL and
        was the cause of HTTP 500 on preview with only ``inactive_days`` set.
        """
        self.ensure_one()
        # Normalize False/""/str → datetime|None so bounds are SQL-safe and comparable.
        active_from = fields.Datetime.to_datetime(self.seg_last_active_from) if self.seg_last_active_from else None
        active_to = fields.Datetime.to_datetime(self.seg_last_active_to) if self.seg_last_active_to else None
        if self.seg_inactive_days and self.seg_inactive_days > 0:
            # Inactive for N+ days means last activity at or before (now - N days).
            cutoff = fields.Datetime.subtract(fields.Datetime.now(), days=self.seg_inactive_days)
            if active_to:
                active_to = min(active_to, cutoff)
            else:
                active_to = cutoff
        return active_from, active_to

    def _last_active_map_for_ids(self, user_ids):
        """Batch-compute derived last_active per user id (same definition as filters).

        last_active = GREATEST(write_date, latest point given_date, latest coupon
        acquired_date). One SQL round-trip; empty input returns {}.
        """
        if not user_ids:
            return {}
        ids = list(user_ids)
        self.env.cr.execute(
            """
            SELECT u.id,
                   CASE
                     WHEN GREATEST(
                            COALESCE(u.write_date, '-infinity'::timestamp),
                            COALESCE(p.last_point_at, '-infinity'::timestamp),
                            COALESCE(c.last_coupon_at, '-infinity'::timestamp)
                          ) = '-infinity'::timestamp THEN NULL
                     ELSE GREATEST(
                            COALESCE(u.write_date, '-infinity'::timestamp),
                            COALESCE(p.last_point_at, '-infinity'::timestamp),
                            COALESCE(c.last_coupon_at, '-infinity'::timestamp)
                          )
                   END AS last_active
            FROM crm_user u
            LEFT JOIN (
                SELECT user_id, MAX(given_date) AS last_point_at
                FROM crm_user_point
                WHERE user_id = ANY(%s)
                GROUP BY user_id
            ) p ON p.user_id = u.id
            LEFT JOIN (
                SELECT user_id, MAX(acquired_date) AS last_coupon_at
                FROM crm_user_coupon
                WHERE user_id = ANY(%s)
                GROUP BY user_id
            ) c ON c.user_id = u.id
            WHERE u.id = ANY(%s)
            """,
            [ids, ids, ids],
        )
        return {row[0]: row[1] for row in self.env.cr.fetchall()}

    def _filter_ids_by_last_active(self, user_ids):
        """Keep only members whose derived last_active falls in [from, to]."""
        self.ensure_one()
        active_from, active_to = self._last_active_bounds()
        if not user_ids or (active_from is None and active_to is None):
            return user_ids

        # Pass None (SQL NULL), never False — see _last_active_bounds docstring.
        self.env.cr.execute(
            """
            SELECT u.id
            FROM crm_user u
            LEFT JOIN (
                SELECT user_id, MAX(given_date) AS last_point_at
                FROM crm_user_point
                WHERE user_id = ANY(%s)
                GROUP BY user_id
            ) p ON p.user_id = u.id
            LEFT JOIN (
                SELECT user_id, MAX(acquired_date) AS last_coupon_at
                FROM crm_user_coupon
                WHERE user_id = ANY(%s)
                GROUP BY user_id
            ) c ON c.user_id = u.id
            WHERE u.id = ANY(%s)
              AND (
                GREATEST(
                    COALESCE(u.write_date, '-infinity'::timestamp),
                    COALESCE(p.last_point_at, '-infinity'::timestamp),
                    COALESCE(c.last_coupon_at, '-infinity'::timestamp)
                )
              ) <> '-infinity'::timestamp
              AND (%s::timestamp IS NULL OR GREATEST(
                    COALESCE(u.write_date, '-infinity'::timestamp),
                    COALESCE(p.last_point_at, '-infinity'::timestamp),
                    COALESCE(c.last_coupon_at, '-infinity'::timestamp)
                ) >= %s::timestamp)
              AND (%s::timestamp IS NULL OR GREATEST(
                    COALESCE(u.write_date, '-infinity'::timestamp),
                    COALESCE(p.last_point_at, '-infinity'::timestamp),
                    COALESCE(c.last_coupon_at, '-infinity'::timestamp)
                ) <= %s::timestamp)
            """,
            [
                list(user_ids),
                list(user_ids),
                list(user_ids),
                active_from,
                active_from,
                active_to,
                active_to,
            ],
        )
        return [row[0] for row in self.env.cr.fetchall()]

    def _filter_ids_by_birth_month(self, user_ids):
        self.ensure_one()
        month = self.seg_birth_month
        if not user_ids or not month:
            return user_ids
        if month < 1 or month > 12:
            raise ValidationError("birth_month ต้องอยู่ระหว่าง 1-12")
        self.env.cr.execute(
            """
            SELECT id
            FROM crm_user
            WHERE id = ANY(%s)
              AND birth_date IS NOT NULL
              AND EXTRACT(MONTH FROM birth_date) = %s
            """,
            [list(user_ids), month],
        )
        return [row[0] for row in self.env.cr.fetchall()]

    def _points_balance_map_for_ids(self, user_ids, currency):
        """Batch-compute point balances with the same formula as the filter query.

        balance = SUM(earn) - SUM(transfer|burn) for ``currency``. Members with no
        point rows get ``0.0`` (matching ``COALESCE(bal.balance, 0)`` in the filter).
        """
        if not user_ids or not currency:
            return {}
        ids = list(user_ids)
        self.env.cr.execute(
            """
            SELECT u.id,
                   COALESCE(bal.balance, 0) AS balance
            FROM crm_user u
            LEFT JOIN (
                SELECT user_id,
                       COALESCE(SUM(CASE WHEN type = 'earn' THEN value ELSE 0 END), 0)
                     - COALESCE(SUM(CASE WHEN type IN ('transfer', 'burn') THEN value ELSE 0 END), 0)
                       AS balance
                FROM crm_user_point
                WHERE currency_id = %s
                  AND user_id = ANY(%s)
                GROUP BY user_id
            ) bal ON bal.user_id = u.id
            WHERE u.id = ANY(%s)
            """,
            [currency.id, ids, ids],
        )
        return {row[0]: float(row[1] or 0) for row in self.env.cr.fetchall()}

    def _filter_ids_by_points_balance(self, user_ids):
        """Filter by computed point balance for seg_points_currency_id.

        Portal payload parsing sets context `broadcast_points_filter` when either
        bound is explicitly sent so that min=0 / max=0 is honored. Without that
        flag, a default 0.0 float field is ignored.
        """
        self.ensure_one()
        currency = self.seg_points_currency_id
        if not user_ids or not currency:
            return user_ids
        if not self.env.context.get("broadcast_points_filter"):
            return user_ids

        points_min = self.seg_points_min
        points_max = self.seg_points_max
        min_sql = points_min if points_min is not False and points_min is not None else None
        max_sql = points_max if points_max is not False and points_max is not None else None
        if min_sql is None and max_sql is None:
            return user_ids

        balance_map = self._points_balance_map_for_ids(user_ids, currency)
        filtered = []
        for user_id in user_ids:
            balance = balance_map.get(user_id, 0.0)
            if min_sql is not None and balance < float(min_sql):
                continue
            if max_sql is not None and balance > float(max_sql):
                continue
            filtered.append(user_id)
        return filtered

    def _preview_points_currency(self):
        """Currency used for preview sample point_balance columns.

        Prefers the filter currency (``seg_points_currency_id`` / requested
        ``points_currency_id``). Falls back to the partner's default currency,
        then the first currency, otherwise empty.
        """
        self.ensure_one()
        if self.seg_points_currency_id:
            return self.seg_points_currency_id
        partner = self.partner_id
        if not partner:
            return self.env["crm.partner.currency"].browse()
        return partner.currency_ids.filtered("is_default")[:1] or partner.currency_ids[:1]

    @staticmethod
    def _age_from_birth_date(birth_date, today=None):
        if not birth_date:
            return None
        if today is None:
            today = date.today()
        if isinstance(birth_date, str):
            birth_date = fields.Date.to_date(birth_date)
        if not birth_date:
            return None
        return relativedelta(today, birth_date).years

    def _resolve_audience_ids(self):
        self.ensure_one()
        domain = self._build_audience_domain()
        user_model = self.env["crm.user"].sudo()
        users = user_model.search(domain, order="id")
        user_ids = users.ids

        user_ids = self._filter_ids_by_birth_month(user_ids)
        user_ids = self._filter_ids_by_last_active(user_ids)
        user_ids = self._filter_ids_by_points_balance(user_ids)
        return user_ids

    def _resolve_audience(self):
        self.ensure_one()
        user_ids = self._resolve_audience_ids()
        if not user_ids:
            return self.env["crm.user"].sudo().browse([])
        return self.env["crm.user"].sudo().browse(user_ids).sorted(key=lambda user: user.id)

    def preview_audience(self, limit=20):
        self.ensure_one()
        user_ids = self._resolve_audience_ids()
        user_model = self.env["crm.user"].sudo()
        count = len(user_ids)
        sample_ids = user_ids[:limit]
        sample = user_model.browse(sample_ids)
        # One batched SQL for sample last_active (same GREATEST definition as filters).
        last_active_map = self._last_active_map_for_ids(sample_ids)
        points_currency = self._preview_points_currency()
        balance_map = self._points_balance_map_for_ids(sample_ids, points_currency)
        points_currency_name = points_currency.name if points_currency else None
        today = fields.Date.context_today(self)
        return {
            "count": count,
            "last_active_definition": LAST_ACTIVE_DEFINITION,
            "sample": [
                self._serialize_preview_sample_row(
                    user,
                    last_active=last_active_map.get(user.id),
                    point_balance=(
                        balance_map.get(user.id, 0.0) if points_currency else None
                    ),
                    points_currency_name=points_currency_name,
                    today=today,
                )
                for user in sample
            ],
        }

    def _serialize_preview_sample_row(
        self,
        user,
        last_active=None,
        point_balance=None,
        points_currency_name=None,
        today=None,
    ):
        """Serialize one preview sample member, including filterable columns."""
        birth_date = user.birth_date or None
        birthday = fields.Date.to_string(birth_date) if birth_date else None
        birthday_month = birth_date.month if birth_date else None
        registered_at = self._datetime_to_iso_z(user.create_date) or None
        return {
            "id": user.id,
            "display_name": user.display_name,
            "name": user.display_name,
            "gender": user.gender or None,
            "birth_date": birthday or False,
            "birthday": birthday,
            "birthday_month": birthday_month,
            "age": self._age_from_birth_date(birth_date, today=today),
            "tier": user.tier_id.name if user.tier_id else False,
            "tier_id": user.tier_id.id if user.tier_id else False,
            "phone_masked": self._mask_phone(user.phone),
            "line_user_id": user.line_user_id or False,
            "last_active": (
                fields.Datetime.to_string(last_active) if last_active else False
            ),
            "point_balance": point_balance,
            "points_currency_name": points_currency_name,
            "registered_at": registered_at,
            "phone_verified": bool(user.is_phone_verified),
            "email_verified": bool(user.is_email_verified),
        }

    @staticmethod
    def _mask_phone(phone):
        raw = (phone or "").strip()
        if not raw:
            return False
        digits = "".join(ch for ch in raw if ch.isdigit())
        if len(digits) < 4:
            return "***"
        return f"{'*' * max(len(digits) - 4, 0)}{digits[-4:]}"

    # ------------------------------------------------------------------
    # Bubble / content
    # ------------------------------------------------------------------
    def _parsed_bubble_config(self):
        self.ensure_one()
        if not self.bubble_config:
            return False
        try:
            data = json.loads(self.bubble_config)
        except (TypeError, ValueError) as error:
            raise ValidationError("bubble_config ไม่ใช่ JSON ที่ถูกต้อง") from error
        if not isinstance(data, dict):
            raise ValidationError("bubble_config ต้องเป็น object")
        return data

    def _auto_reward_text(self):
        self.ensure_one()
        if self.include_coupon and self.coupon_id:
            return build_reward_highlight(coupon=self.coupon_id)
        if self.include_points and self.point_value:
            currency_name = self.point_currency_id.name if self.point_currency_id else "Points"
            return build_reward_highlight(
                point_value=self.point_value,
                point_currency_name=currency_name,
            )
        return ""

    def _default_reward_cta(self):
        """Partner member-app CTA for the attached reward, or False when none/unresolvable."""
        self.ensure_one()
        partner = self.partner_id
        if not partner:
            return False
        if self.include_coupon and self.coupon_id:
            return partner.get_default_reward_cta("coupon", coupon_id=self.coupon_id.id)
        if self.include_points and self.point_value:
            return partner.get_default_reward_cta("points")
        return False

    def _bubble_config_with_reward_cta(self, config=None):
        """Return bubble config with empty CTA filled from the attached reward page."""
        self.ensure_one()
        if config is None:
            config = self._parsed_bubble_config() or {}
        if not isinstance(config, dict):
            return config
        return apply_default_reward_cta(config, self._default_reward_cta())

    def _prepare_message_content(self):
        """Compile bubble builder into flex_payload when needed; return message args."""
        self.ensure_one()
        message_type = self.message_type or "text"
        message_text = self.message_text or ""
        flex_payload = self.flex_payload or ""

        if message_type == "bubble":
            config = self._parsed_bubble_config()
            if not config:
                raise ValidationError("กรุณาระบุ bubble configuration")
            config = self._bubble_config_with_reward_cta(config)
            fallback_hero = ""
            if self.include_coupon and self.coupon_id and self.coupon_id.image:
                fallback_hero = self.coupon_id.image
            # Char fields are False when empty in Odoo — treat as "no hero".
            fallback_hero_url = fallback_hero or self.attach_image_url or ""
            flex_payload = bubble_config_to_flex_payload(
                config,
                reward_text=self._auto_reward_text(),
                fallback_hero_url=fallback_hero_url,
            )
            if not (message_text or "").strip():
                message_text = extract_alt_text(config)
            # Persist compiled payload (incl. auto CTA) for history / retries.
            if self.id and isinstance(self.id, int):
                self.with_context(skip_broadcast_content_prepare=True).write({
                    "bubble_config": json.dumps(config, ensure_ascii=False),
                    "flex_payload": flex_payload,
                    "message_text": message_text,
                })
            message_type = "flex"

        return message_type, message_text, flex_payload, self.attach_image_url

    # ------------------------------------------------------------------
    # Validation / preflight
    # ------------------------------------------------------------------
    def _validate_content(self):
        self.ensure_one()
        message_type, message_text, flex_payload, image_url = self._prepare_message_content()
        self.env["partner"]._build_line_messages(
            message_type,
            message_text,
            flex_payload,
            image_url,
        )

    def _ensure_partner_can_broadcast(self):
        self.ensure_one()
        if not self.partner_id.has_line_channel_access_token():
            raise ValidationError(
                "ยังไม่ได้ตั้งค่า Channel Access Token ของ LINE กรุณาเชื่อมต่อก่อนส่ง Broadcast"
            )

    def _preflight(self, audience_count):
        self.ensure_one()
        if self.send_line:
            self._ensure_partner_can_broadcast()
            self.partner_id._ensure_line_messaging_ready()
            self._validate_content()

        if audience_count <= 0:
            raise ValidationError("ไม่พบสมาชิกที่ตรงกับเงื่อนไขกลุ่มเป้าหมาย")

        if self.include_coupon and self.include_points:
            raise ValidationError("เลือกได้เพียงคูปองหรือพอยต์อย่างใดอย่างหนึ่งต่อ Broadcast")

        if self.include_coupon:
            if not self.coupon_id:
                raise ValidationError("กรุณาเลือกคูปองที่จะแจก")
            if self.coupon_id.partner_id != self.partner_id:
                raise ValidationError("คูปองต้องอยู่ภายใต้ Partner เดียวกัน")
            available = self.coupon_id.available_code_count
            if available < audience_count:
                raise ValidationError(
                    f"โค้ดคูปองในระบบมี {available} ใบ แต่กลุ่มเป้าหมายมี {audience_count} คน "
                    f"กรุณาเพิ่มโค้ดที่หน้าคูปองก่อน"
                )

        if self.include_points:
            if not self.point_currency_id:
                raise ValidationError("กรุณาเลือกสกุลเงินพอยต์")
            if self.point_currency_id.partner_id != self.partner_id:
                raise ValidationError("สกุลเงินพอยต์ต้องอยู่ภายใต้ Partner เดียวกัน")
            if not self.point_value or self.point_value <= 0:
                raise ValidationError("จำนวนพอยต์ต้องมากกว่า 0")

    # ------------------------------------------------------------------
    # Scheduling helpers
    # ------------------------------------------------------------------
    @api.model
    def _datetime_to_iso_z(self, value):
        """Format a naive-UTC Odoo datetime as ISO-8601 with a trailing Z."""
        if not value:
            return False
        if isinstance(value, str):
            value = fields.Datetime.to_datetime(value)
        if not isinstance(value, datetime):
            return False
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value.strftime("%Y-%m-%dT%H:%M:%SZ")

    @api.model
    def parse_schedule_datetime(self, value):
        """Parse ISO-8601 (with optional offset / Z) into naive UTC datetime."""
        if value in (None, False, ""):
            raise ValidationError("กรุณาระบุเวลาที่ต้องการตั้งเวลาส่ง")
        if isinstance(value, datetime):
            parsed = value
        else:
            text = str(value).strip()
            if not text:
                raise ValidationError("กรุณาระบุเวลาที่ต้องการตั้งเวลาส่ง")
            try:
                parsed = dateutil_parser.isoparse(text)
            except (TypeError, ValueError) as error:
                try:
                    parsed = fields.Datetime.to_datetime(text)
                except (TypeError, ValueError) as inner:
                    raise ValidationError(
                        "รูปแบบวันเวลาไม่ถูกต้อง กรุณาใช้ ISO-8601 เช่น 2026-12-20T10:00:00+07:00"
                    ) from inner
                if parsed is None:
                    raise ValidationError(
                        "รูปแบบวันเวลาไม่ถูกต้อง กรุณาใช้ ISO-8601 เช่น 2026-12-20T10:00:00+07:00"
                    ) from error
        if getattr(parsed, "tzinfo", None) is not None:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        return parsed

    @api.model
    def validate_schedule_datetime(self, value, *, require_future=True):
        parsed = self.parse_schedule_datetime(value)
        if require_future:
            earliest = fields.Datetime.now() + SCHEDULE_MIN_LEAD
            if parsed < earliest:
                raise ValidationError(
                    "เวลาที่กำหนดต้องเป็นอนาคตอย่างน้อย 1 นาที"
                )
        return parsed

    @api.model
    def normalize_schedule_times(self, scheduled_at=None, scheduled_times=None):
        """Return a de-duplicated list of future UTC datetimes (max SCHEDULE_MAX_BATCH)."""
        raw_values = []
        if scheduled_times not in (None, False, ""):
            if not isinstance(scheduled_times, (list, tuple)):
                raise ValidationError("scheduled_times ต้องเป็น array ของวันเวลา")
            raw_values.extend(list(scheduled_times))
        if scheduled_at not in (None, False, ""):
            raw_values.append(scheduled_at)
        if not raw_values:
            return []
        if len(raw_values) > SCHEDULE_MAX_BATCH:
            raise ValidationError(
                f"ตั้งเวลาส่งได้สูงสุด {SCHEDULE_MAX_BATCH} รายการต่อครั้ง"
            )
        normalized = []
        seen = set()
        for raw in raw_values:
            parsed = self.validate_schedule_datetime(raw, require_future=True)
            key = fields.Datetime.to_string(parsed)
            if key in seen:
                continue
            seen.add(key)
            normalized.append(parsed)
        return normalized

    def _validate_for_schedule(self):
        """Light validation at schedule-time (full preflight runs when due)."""
        self.ensure_one()
        if self.send_line:
            self._ensure_partner_can_broadcast()
            self._validate_content()
        if self.include_coupon and self.include_points:
            raise ValidationError("เลือกได้เพียงคูปองหรือพอยต์อย่างใดอย่างหนึ่งต่อ Broadcast")
        if self.include_coupon:
            if not self.coupon_id:
                raise ValidationError("กรุณาเลือกคูปองที่จะแจก")
            if self.coupon_id.partner_id != self.partner_id:
                raise ValidationError("คูปองต้องอยู่ภายใต้ Partner เดียวกัน")
        if self.include_points:
            if not self.point_currency_id:
                raise ValidationError("กรุณาเลือกสกุลเงินพอยต์")
            if self.point_currency_id.partner_id != self.partner_id:
                raise ValidationError("สกุลเงินพอยต์ต้องอยู่ภายใต้ Partner เดียวกัน")
            if not self.point_value or self.point_value <= 0:
                raise ValidationError("จำนวนพอยต์ต้องมากกว่า 0")
        if not self.scheduled_at:
            raise ValidationError("กรุณาระบุเวลาที่ต้องการตั้งเวลาส่ง")

    def action_reschedule(self, scheduled_at):
        """Update scheduled_at for a still-scheduled broadcast. Returns self."""
        self.ensure_one()
        if self.state != "scheduled":
            raise ValidationError(
                "ไม่สามารถเลื่อนเวลาได้ เพราะ Broadcast นี้ไม่ได้รอส่งแล้ว "
                f"(สถานะปัจจุบัน: {self.state})"
            )
        parsed = self.validate_schedule_datetime(scheduled_at, require_future=True)
        self.write({"scheduled_at": parsed})
        return self

    # ------------------------------------------------------------------
    # Job lifecycle
    # ------------------------------------------------------------------
    @api.model
    def start_broadcast_for_partner(self, partner, vals, portal_user=None, scheduled_at=None):
        vals = dict(vals or {})
        vals["partner_id"] = partner.id
        vals["source"] = "manual"
        if portal_user:
            vals["created_by_portal_user_id"] = portal_user.id

        if not partner.has_line_channel_access_token():
            raise ValidationError(
                "ยังไม่ได้ตั้งค่า Channel Access Token ของ LINE กรุณาเชื่อมต่อก่อนส่ง Broadcast"
            )

        if scheduled_at:
            parsed = self.validate_schedule_datetime(scheduled_at, require_future=True)
            vals["scheduled_at"] = parsed
            vals["state"] = "scheduled"
            broadcast = self.create(vals)
            try:
                broadcast._validate_for_schedule()
            except ValidationError as error:
                broadcast.write({
                    "state": "failed",
                    "preflight_error": str(error),
                    "finished_at": fields.Datetime.now(),
                })
                raise
            return broadcast

        active = self.search([
            ("partner_id", "=", partner.id),
            ("source", "=", "manual"),
            ("state", "in", ["pending", "running"]),
        ], limit=1)
        if active:
            raise ValidationError("มี Broadcast กำลังทำงานอยู่แล้ว กรุณารอให้เสร็จก่อน")

        broadcast = self.create(vals)
        users = broadcast._resolve_audience()
        broadcast._launch(users)
        return broadcast

    @api.model
    def schedule_broadcasts_for_partner(
        self, partner, vals, scheduled_times, portal_user=None
    ):
        """Create one independent scheduled broadcast per datetime."""
        times = self.normalize_schedule_times(scheduled_times=scheduled_times)
        if not times:
            raise ValidationError("กรุณาระบุเวลาที่ต้องการตั้งเวลาส่ง")
        broadcasts = self.env["partner.broadcast"]
        for when in times:
            broadcasts |= self.start_broadcast_for_partner(
                partner,
                vals,
                portal_user=portal_user,
                scheduled_at=when,
            )
        return broadcasts

    @api.model
    def _create_broadcast_job(
        self, partner, users, content_vals, source="manual", birthday_reward_id=False, distribution_rule_id=False
    ):
        vals = dict(content_vals or {})
        vals.update({
            "partner_id": partner.id,
            "source": source,
            "birthday_reward_id": birthday_reward_id or False,
            "distribution_rule_id": distribution_rule_id or False,
        })
        # Distribution / birthday jobs may grant coupons without LINE; skip token gate
        # unless send_line is enabled (default True on model — callers set send_line).
        broadcast = self.create(vals)
        broadcast._launch(users)
        return broadcast

    def _launch(self, users):
        self.ensure_one()
        try:
            self._preflight(len(users))
        except ValidationError as error:
            self.write({
                "state": "failed",
                "preflight_error": str(error),
                "finished_at": fields.Datetime.now(),
            })
            raise

        recipient_model = self.env["partner.broadcast.recipient"].sudo()
        coupon_status = "pending" if self.include_coupon else "skipped"
        point_status = "pending" if self.include_points else "skipped"
        for chunk_start in range(0, len(users), 1000):
            chunk = users[chunk_start:chunk_start + 1000]
            recipient_model.create([
                {
                    "broadcast_id": self.id,
                    "partner_id": self.partner_id.id,
                    "user_id": user.id,
                    "line_user_id": user.line_user_id,
                    "coupon_status": coupon_status,
                    "point_status": point_status,
                    "line_status": "pending",
                }
                for user in chunk
            ])

        self.write({
            "state": "pending",
            "total_recipients": len(users),
            "pending_recipient_ids": [(6, 0, users.ids)],
        })
        # Persist the job + recipient rows before processing so a later SQL abort
        # / rollback inside `_trigger_processing` cannot erase the broadcast that
        # Portal already treats as created (and so cron can retry).
        if not self.env.context.get("broadcast_no_commit"):
            self.env.cr.commit()
        self._trigger_processing()

    def _trigger_processing(self):
        """Run one immediate batch, then nudge cron only if work remains.

        Cron is triggered *after* the immediate batch to avoid racing the same
        pending recipients in a parallel transaction (which can abort the HTTP
        cursor after LINE has already been called).
        """
        self.ensure_one()
        try:
            self._process_batch(max_chunks=1)
        except Exception:
            _logger.exception("Broadcast %s immediate batch failed", self.id)
            # An aborted SQL transaction must not be left for the HTTP layer to
            # "commit" — that rolls back uncommitted reward rows after LINE sent.
            try:
                self.env.cr.rollback()
            except Exception:  # noqa: BLE001 - best-effort cleanup
                _logger.exception("Broadcast %s rollback after batch failure also failed", self.id)
            return

        if self.state in ("pending", "running") and self.pending_recipient_ids:
            cron = self.env.ref("crm_custom.ir_cron_partner_broadcast", raise_if_not_found=False)
            if cron:
                cron._trigger()

    @api.model
    def _partner_has_active_send_job(self, partner_id, exclude_id=None):
        domain = [
            ("partner_id", "=", partner_id),
            ("source", "=", "manual"),
            ("state", "in", ["pending", "running"]),
        ]
        if exclude_id:
            domain.append(("id", "!=", exclude_id))
        return bool(self.search(domain, limit=1))

    @api.model
    def _cron_claim_due_scheduled_ids(self, limit=20):
        """Lock due scheduled rows so overlapping crons never double-launch."""
        now = fields.Datetime.to_string(fields.Datetime.now())
        self.env.cr.execute(
            """
            SELECT id
              FROM partner_broadcast
             WHERE state = 'scheduled'
               AND scheduled_at IS NOT NULL
               AND scheduled_at <= %s
             ORDER BY scheduled_at ASC, id ASC
             LIMIT %s
             FOR UPDATE SKIP LOCKED
            """,
            (now, limit),
        )
        return [row[0] for row in self.env.cr.fetchall()]

    def _launch_due_scheduled(self):
        """Transition a claimed scheduled job into the normal pending pipeline."""
        self.ensure_one()
        if self.state != "scheduled":
            return False
        if self._partner_has_active_send_job(self.partner_id.id, exclude_id=self.id):
            # Leave scheduled for a later cron tick so we never double-run per partner.
            return False
        users = self._resolve_audience()
        self._launch(users)
        return True

    @api.model
    def _cron_launch_due_scheduled(self, limit=20):
        job_ids = self._cron_claim_due_scheduled_ids(limit=limit)
        for job_id in job_ids:
            job = self.browse(job_id)
            try:
                if not job.exists() or job.state != "scheduled":
                    continue
                job._launch_due_scheduled()
            except ValidationError as error:
                _logger.info(
                    "Broadcast scheduled job %s failed preflight: %s",
                    job_id,
                    error,
                )
                # `_launch` already marks failed for preflight; ensure commit path.
                if not self.env.context.get("broadcast_no_commit"):
                    try:
                        self.env.cr.commit()
                    except Exception:  # noqa: BLE001
                        _logger.exception(
                            "Broadcast scheduled job %s commit after preflight fail",
                            job_id,
                        )
            except Exception:
                _logger.exception("Broadcast scheduled job %s launch failed", job_id)
                try:
                    self.env.cr.rollback()
                except Exception:  # noqa: BLE001
                    _logger.exception(
                        "Broadcast scheduled job %s rollback failed", job_id
                    )
                try:
                    failed = self.browse(job_id)
                    if failed.exists() and failed.state == "scheduled":
                        failed.write({
                            "state": "failed",
                            "finished_at": fields.Datetime.now(),
                            "last_error": "Scheduled broadcast launch failed; see server logs",
                        })
                        if not self.env.context.get("broadcast_no_commit"):
                            self.env.cr.commit()
                except Exception:  # noqa: BLE001
                    _logger.exception(
                        "Broadcast scheduled job %s could not mark failed", job_id
                    )

    @api.model
    def _cron_process_pending_jobs(self):
        # 1) Promote due scheduled jobs (with row locks), then 2) drain pending/running.
        self._cron_launch_due_scheduled()
        jobs = self.search([
            ("state", "in", ["pending", "running"]),
        ], order="create_date asc", limit=10)
        for job in jobs:
            job_id = job.id
            try:
                # Re-check under row lock so overlapping crons never double-process.
                self.env.cr.execute(
                    """
                    SELECT id, state
                      FROM partner_broadcast
                     WHERE id = %s
                       AND state IN ('pending', 'running')
                     FOR UPDATE SKIP LOCKED
                    """,
                    (job_id,),
                )
                locked = self.env.cr.fetchone()
                if not locked:
                    continue
                job = self.browse(job_id)
                job._process_batch()
            except Exception:
                _logger.exception("Broadcast job %s failed", job_id)
                try:
                    self.env.cr.rollback()
                except Exception:  # noqa: BLE001
                    _logger.exception("Broadcast job %s rollback failed", job_id)
                # New transaction: mark failed without relying on the aborted cursor.
                try:
                    self.browse(job_id).write({
                        "state": "failed",
                        "finished_at": fields.Datetime.now(),
                        "last_error": "Broadcast batch failed; see server logs",
                    })
                except Exception:  # noqa: BLE001
                    _logger.exception("Broadcast job %s could not mark failed", job_id)

    def _process_batch(self, max_chunks=None):
        self.ensure_one()
        if self.state not in ("pending", "running"):
            return
        if self.state == "pending":
            self.write({"state": "running", "started_at": fields.Datetime.now()})

        max_chunks = max_chunks or BROADCAST_MAX_CHUNKS_PER_RUN
        for _iteration in range(max_chunks):
            users = self.pending_recipient_ids[:BROADCAST_RECIPIENT_CHUNK]
            if not users:
                self.write({"state": "done", "finished_at": fields.Datetime.now()})
                return

            recipients = self.env["partner.broadcast.recipient"].sudo().search([
                ("broadcast_id", "=", self.id),
                ("user_id", "in", users.ids),
            ])
            recipient_by_user = {r.user_id.id: r for r in recipients}

            if self.dry_run:
                # Portal dry-run must not credit rewards (only simulate LINE skip).
                for recipient in recipient_by_user.values():
                    vals = {}
                    if recipient.coupon_status == "pending":
                        vals["coupon_status"] = "skipped"
                    if recipient.point_status == "pending":
                        vals["point_status"] = "skipped"
                    if vals:
                        recipient.write(vals)
            else:
                if self.include_coupon and not self._grant_coupons(users, recipient_by_user):
                    return
                if self.include_points and not self._grant_points(users, recipient_by_user):
                    return
                # Commit rewards BEFORE the external LINE call. Otherwise a later
                # SQL abort (or swallowed exception leaving an aborted cursor) rolls
                # back crm.user.point / crm.user.coupon while members already got a
                # Flex message promising +N points / a coupon.
                if (
                    (self.include_coupon or self.include_points)
                    and not self.env.context.get("broadcast_no_commit")
                ):
                    self.env.cr.commit()

            if self.send_line:
                if not self._send_line(users, recipient_by_user):
                    return
            else:
                for recipient in recipient_by_user.values():
                    recipient.line_status = "skipped"

            self.write({
                "pending_recipient_ids": [(3, user.id) for user in users],
                "processed": self.processed + len(users),
            })
            if not self.env.context.get("broadcast_no_commit"):
                self.env.cr.commit()

        if not self.pending_recipient_ids:
            self.write({"state": "done", "finished_at": fields.Datetime.now()})

    def _grant_coupons(self, users, recipient_by_user):
        """Grant via partner.coupon.grant_to_user (canonical). Return False if pool empty."""
        self.ensure_one()
        note = f"Broadcast: {self.name}"
        year = fields.Date.context_today(self).year
        granted = 0
        for user in users:
            recipient = recipient_by_user.get(user.id)
            if not recipient or recipient.coupon_status != "pending":
                continue

            if self.birthday_reward_id and self._already_has_birthday_coupon(user, year):
                recipient.coupon_status = "skipped"
                continue

            try:
                user_coupon = self.coupon_id.grant_to_user(user, note)
            except ValidationError as error:
                if "คูปองหมด" in str(error):
                    recipient.coupon_status = "pool_empty"
                    self.write({
                        "state": "failed",
                        "last_error": str(error),
                        "coupon_granted": self.coupon_granted + granted,
                        "finished_at": fields.Datetime.now(),
                    })
                    return False
                _logger.warning(
                    "Broadcast %s coupon grant failed for user %s: %s",
                    self.id,
                    user.id,
                    error,
                )
                recipient.write({"coupon_status": "error", "line_error": str(error)})
                continue

            if self.birthday_reward_id:
                user_coupon.birthday_reward_id = self.birthday_reward_id.id
            if self.distribution_rule_id:
                user_coupon.distribution_rule_id = self.distribution_rule_id.id
            recipient.write({"coupon_status": "granted", "user_coupon_id": user_coupon.id})
            granted += 1

        if granted:
            self.coupon_granted += granted
        return True

    def _grant_points(self, users, recipient_by_user):
        """Grant via crm.user.adjust_point (canonical ledger). Skip already-granted on retries."""
        self.ensure_one()
        note = (self.point_note or "").strip() or f"Broadcast: {self.name}"
        granted = 0
        for user in users:
            recipient = recipient_by_user.get(user.id)
            if not recipient or recipient.point_status != "pending":
                continue
            try:
                point = user.sudo().adjust_point(
                    self.point_value,
                    "earn",
                    self.point_currency_id,
                    note,
                    name=f"Broadcast: {self.name}",
                    broadcast_id=self.id,
                )
            except ValidationError as error:
                _logger.warning(
                    "Broadcast %s point grant failed for user %s: %s",
                    self.id,
                    user.id,
                    error,
                )
                recipient.write({"point_status": "error", "line_error": str(error)})
                continue
            recipient.write({"point_status": "granted", "user_point_id": point.id})
            granted += 1

        if granted:
            self.points_granted += granted
        return True

    def _already_has_birthday_coupon(self, user, year):
        self.ensure_one()
        return bool(self.env["crm.user.coupon"].sudo().search_count([
            ("user_id", "=", user.id),
            ("birthday_reward_id", "=", self.birthday_reward_id.id),
            ("acquired_date", ">=", date(year, 1, 1)),
        ]))

    def _send_line(self, users, recipient_by_user):
        """Return True to continue, False to stop this run (rate limited)."""
        self.ensure_one()
        message_type, message_text, flex_payload, image_url = self._prepare_message_content()
        messages = self.env["partner"]._build_line_messages(
            message_type,
            message_text,
            flex_payload,
            image_url,
        )
        line_user_ids = [user.line_user_id for user in users if user.line_user_id]

        if self.dry_run:
            for recipient in recipient_by_user.values():
                recipient.line_status = "skipped"
            return True

        try:
            if len(line_user_ids) == 1:
                self.partner_id._line_push(line_user_ids[0], messages)
            else:
                self.partner_id._line_multicast(line_user_ids, messages)
        except LineRateLimited:
            _logger.info("Broadcast %s rate limited, will retry", self.id)
            return False
        except ValidationError as error:
            for recipient in recipient_by_user.values():
                recipient.write({"line_status": "failed", "line_error": str(error)})
            self.write({
                "line_failed": self.line_failed + len(recipient_by_user),
                "last_error": str(error),
            })
            return True

        for recipient in recipient_by_user.values():
            recipient.line_status = "sent"
        self.line_sent += len(line_user_ids)
        return True

    def action_cancel(self):
        for record in self:
            if record.state in ("scheduled", "pending", "running"):
                vals = {"state": "cancelled", "finished_at": fields.Datetime.now()}
                record.write(vals)

    def cancel_for_portal(self):
        """Cancel if still cancellable; raise ValidationError with Thai message otherwise."""
        self.ensure_one()
        if self.state == "cancelled":
            raise ValidationError("Broadcast นี้ถูกยกเลิกไปแล้ว")
        if self.state in ("done", "failed"):
            raise ValidationError("ไม่สามารถยกเลิกได้ เพราะ Broadcast นี้ส่งไปแล้วหรือจบการทำงานแล้ว")
        if self.state not in ("scheduled", "pending", "running"):
            raise ValidationError(
                f"ไม่สามารถยกเลิก Broadcast ในสถานะ {self.state} ได้"
            )
        self.action_cancel()
        return self

    # ------------------------------------------------------------------
    # Serialization
    # ------------------------------------------------------------------
    def _serialize_filters(self):
        self.ensure_one()
        return {
            "gender": self.seg_gender,
            "age_min": self.seg_age_min or False,
            "age_max": self.seg_age_max or False,
            "tier_ids": self.seg_tier_ids.ids,
            "tiers": [{"id": tier.id, "name": tier.name} for tier in self.seg_tier_ids],
            "signup_from": fields.Datetime.to_string(self.seg_signup_from) if self.seg_signup_from else False,
            "signup_to": fields.Datetime.to_string(self.seg_signup_to) if self.seg_signup_to else False,
            "email_verified": self.seg_email_verified,
            "phone_verified": self.seg_phone_verified,
            "birth_month": self.seg_birth_month or False,
            "last_active_from": (
                fields.Datetime.to_string(self.seg_last_active_from) if self.seg_last_active_from else False
            ),
            "last_active_to": (
                fields.Datetime.to_string(self.seg_last_active_to) if self.seg_last_active_to else False
            ),
            "inactive_days": self.seg_inactive_days or False,
            "last_active_definition": LAST_ACTIVE_DEFINITION,
            "points_currency_id": self.seg_points_currency_id.id if self.seg_points_currency_id else False,
            "points_min": self.seg_points_min if self.seg_points_min is not False else False,
            "points_max": self.seg_points_max if self.seg_points_max is not False else False,
            "member_ids": self.seg_member_ids.ids,
            "require_line_user_id": bool(self.require_line_user_id or self.send_line),
        }

    def _serialize_bubble(self):
        self.ensure_one()
        try:
            return self._parsed_bubble_config() or False
        except ValidationError:
            return False

    def _serialize_reward(self):
        self.ensure_one()
        if self.include_coupon and self.coupon_id:
            return {
                "type": "coupon",
                "coupon": {
                    "id": self.coupon_id.id,
                    "name": self.coupon_id.name,
                    "value": self.coupon_id.value,
                    "currency": self.coupon_id.currency_id.name if self.coupon_id.currency_id else False,
                    "image": self.coupon_id.image or False,
                },
            }
        if self.include_points:
            return {
                "type": "points",
                "points": {
                    "value": self.point_value,
                    "currency_id": self.point_currency_id.id if self.point_currency_id else False,
                    "currency": self.point_currency_id.name if self.point_currency_id else False,
                    "note": self.point_note or False,
                },
            }
        return False

    def serialize_for_portal(self):
        self.ensure_one()
        created_by = False
        if self.created_by_portal_user_id:
            created_by = {
                "id": self.created_by_portal_user_id.id,
                "name": self.created_by_portal_user_id.name,
                "email": self.created_by_portal_user_id._get_portal_email()
                if hasattr(self.created_by_portal_user_id, "_get_portal_email")
                else self.created_by_portal_user_id.login,
            }
        return {
            "id": self.id,
            "name": self.name,
            "state": self.state,
            "source": self.source,
            "dry_run": self.dry_run,
            "send_line": self.send_line,
            "message_type": self.message_type,
            "message_text": self.message_text or False,
            "bubble": self._serialize_bubble(),
            "flex_payload": self.flex_payload or False,
            "attach_image_url": self.attach_image_url or False,
            "include_coupon": self.include_coupon,
            "include_points": self.include_points,
            "coupon": {"id": self.coupon_id.id, "name": self.coupon_id.name} if self.coupon_id else False,
            "reward": self._serialize_reward(),
            "filters": self._serialize_filters(),
            "total_recipients": self.total_recipients,
            "processed": self.processed,
            "coupon_granted": self.coupon_granted,
            "points_granted": self.points_granted,
            "line_sent": self.line_sent,
            "line_failed": self.line_failed,
            "preflight_error": self.preflight_error or False,
            "last_error": self.last_error or False,
            "scheduled_at": self._datetime_to_iso_z(self.scheduled_at),
            "started_at": self._datetime_to_iso_z(self.started_at),
            "finished_at": self._datetime_to_iso_z(self.finished_at),
            "create_date": self._datetime_to_iso_z(self.create_date),
            "created_by": created_by,
        }

    @api.model
    def get_active_broadcast_for_partner(self, partner):
        job = self.search([
            ("partner_id", "=", partner.id),
            ("source", "=", "manual"),
            ("state", "in", ["pending", "running"]),
        ], order="create_date desc", limit=1)
        return job.serialize_for_portal() if job else False

    @api.model
    def portal_status_counts_for_partner(self, partner, source=None):
        """Tab badge counts across the partner's broadcasts (never status-filtered).

        Always returns keys the portal tabs expect: ``all``, ``scheduled``,
        ``sent`` (covers model state ``done``), ``cancelled``, ``pending``,
        ``running``, ``failed``. ``done`` is kept as an alias equal to ``sent``.
        """
        domain = [("partner_id", "=", partner.id)]
        if source in ("manual", "birthday_auto", "rule_manual", "rule_auto"):
            domain.append(("source", "=", source))
        counts = {
            "all": 0,
            "scheduled": 0,
            "pending": 0,
            "running": 0,
            "sent": 0,
            "done": 0,
            "failed": 0,
            "cancelled": 0,
        }
        grouped = self.read_group(domain, ["__count"], ["state"], lazy=False)
        for group in grouped:
            state = group.get("state")
            count = group.get("__count") or group.get("state_count") or 0
            counts["all"] += count
            if state in counts:
                counts[state] = count
            if state == "done":
                counts["sent"] = count
        # Mirror sent/done so either portal tab key stays accurate.
        counts["sent"] = counts["done"]
        return counts

    @api.model
    def portal_state_from_status(self, status):
        """Map portal status query values to model state(s), or None for all/empty.

        Returns:
            None: no state filter (all / omitted / whitespace)
            str: single model state
            tuple[str, ...]: OR filter across multiple model states (e.g. active)
        """
        if status in (None, False, ""):
            return None
        key = str(status).strip().lower()
        if not key or key in ("all", "*", "undefined", "null", "none"):
            return None
        mapped = PORTAL_STATUS_TO_STATE.get(key)
        if not mapped:
            raise ValidationError(
                "status ไม่ถูกต้อง ใช้ได้: scheduled, pending, running, sent, done, "
                "failed, cancelled, all"
            )
        return mapped

    # ------------------------------------------------------------------
    # Constraints
    # ------------------------------------------------------------------
    @api.constrains("coupon_id", "seg_tier_ids", "partner_id", "point_currency_id", "seg_points_currency_id", "seg_member_ids")
    def _check_partner_consistency(self):
        for record in self:
            if record.coupon_id and record.coupon_id.partner_id != record.partner_id:
                raise ValidationError("คูปองต้องอยู่ภายใต้ Partner เดียวกัน")
            outside = record.seg_tier_ids.filtered(lambda tier: tier.partner_id != record.partner_id)
            if outside:
                raise ValidationError("Tier ที่เลือกต้องอยู่ภายใต้ Partner เดียวกัน")
            if record.point_currency_id and record.point_currency_id.partner_id != record.partner_id:
                raise ValidationError("สกุลเงินพอยต์ต้องอยู่ภายใต้ Partner เดียวกัน")
            if record.seg_points_currency_id and record.seg_points_currency_id.partner_id != record.partner_id:
                raise ValidationError("สกุลเงินที่ใช้กรองพอยต์ต้องอยู่ภายใต้ Partner เดียวกัน")
            outside_members = record.seg_member_ids.filtered(
                lambda user: user.partner_id != record.partner_id
            )
            if outside_members:
                raise ValidationError("สมาชิกที่เลือกต้องอยู่ภายใต้ Partner เดียวกัน")

    @api.constrains("seg_age_min", "seg_age_max")
    def _check_age_range(self):
        for record in self:
            if record.seg_age_min < 0 or record.seg_age_max < 0:
                raise ValidationError("อายุต้องไม่ติดลบ")
            if record.seg_age_min and record.seg_age_max and record.seg_age_min > record.seg_age_max:
                raise ValidationError("อายุขั้นต่ำต้องไม่มากกว่าอายุสูงสุด")

    @api.constrains("seg_birth_month")
    def _check_birth_month(self):
        for record in self:
            if record.seg_birth_month and (record.seg_birth_month < 1 or record.seg_birth_month > 12):
                raise ValidationError("birth_month ต้องอยู่ระหว่าง 1-12")

    @api.constrains("include_coupon", "include_points")
    def _check_single_reward(self):
        for record in self:
            if record.include_coupon and record.include_points:
                raise ValidationError("เลือกได้เพียงคูปองหรือพอยต์อย่างใดอย่างหนึ่งต่อ Broadcast")
