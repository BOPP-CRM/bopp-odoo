import base64
import io
import json
import os
import secrets
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tests.common import TransactionCase, tagged
from PIL import Image

from odoo.addons.crm_custom.models.partner.flex_bubble import (
    apply_default_reward_cta,
    build_flex_bubble,
    build_reward_highlight,
    bubble_config_to_flex_payload,
)
from odoo.addons.crm_custom.models.partner.line_messaging import (
    DEFAULT_COUPON_CTA_LABEL,
    DEFAULT_POINTS_CTA_LABEL,
)


@tagged("post_install", "-at_install")
class TestPortalBroadcast(TransactionCase):
    def setUp(self):
        super().setUp()
        self.env = self.env(context=dict(self.env.context, broadcast_no_commit=True))
        suffix = secrets.token_hex(4)
        self.partner = self.env["partner"].create({
            "name": "Broadcast Tenant",
            "slug": f"broadcast-tenant-{suffix}",
            "partner_line_channel_access_token": "TEST_CHANNEL_ACCESS_TOKEN_1234",
            "line_messaging_enabled": True,
        })
        self.other_partner = self.env["partner"].create({
            "name": "Other Broadcast Tenant",
            "slug": f"broadcast-other-{suffix}",
        })
        self.base_tier = self.env["partner.tier"].search(
            [("partner_id", "=", self.partner.id)], limit=1
        )
        self.base_tier.max_spending = 999
        self.gold_tier = self.env["partner.tier"].create({
            "name": "Gold",
            "code": "gold",
            "partner_id": self.partner.id,
            "min_spending": 1000,
            "max_spending": 1e9,
        })
        self.currency = self.env["crm.partner.currency"].search(
            [("partner_id", "=", self.partner.id), ("is_default", "=", True)], limit=1
        ) or self.env["crm.partner.currency"].search(
            [("partner_id", "=", self.partner.id)], limit=1
        )
        self.coupon = self.env["partner.coupon"].create({
            "name": "Broadcast Coupon",
            "partner_id": self.partner.id,
            "currency_id": self.currency.id,
            "value": 50,
            "prefix_code": "BC",
        })
        self.coupon.create_generated_codes(20)

        self.alice = self._user("Alice", "F", self.gold_tier, birth_date="1990-07-10")
        self.bob = self._user("Bob", "M", self.base_tier, birth_date="1995-01-20")
        self.cara = self._user("Cara", "F", self.base_tier, birth_date="2000-07-01")

        self.portal_admin = self.env["res.users"].create_partner_portal_user(
            self.partner,
            "Broadcast Admin",
            f"broadcast-admin-{suffix}@example.invalid",
            "broadcast-admin-secret",
            portal_role="admin",
        )

    def _user(self, name, gender, tier, birth_date=None, phone=None):
        suffix = secrets.token_hex(3)
        user = self.env["crm.user"].create({
            "display_name": name,
            "picture_url": "https://example.com/pic.png",
            "line_user_id": f"U{suffix}",
            "partner_id": self.partner.id,
            "gender": gender,
            "birth_date": birth_date,
            "phone": phone or f"08{secrets.randbelow(10**8):08d}",
            "is_phone_verified": True,
        })
        user.tier_id = tier
        return user

    def _draft(self, **vals):
        base = {
            "name": "Test Broadcast",
            "partner_id": self.partner.id,
            "message_type": "text",
            "message_text": "hello",
            "send_line": False,
            "dry_run": True,
        }
        base.update(vals)
        return self.env["partner.broadcast"].new(base)

    # ------------------------------------------------------------------
    # Token gate / partner flags
    # ------------------------------------------------------------------
    def test_partner_broadcast_flags_never_leak_token(self):
        flags = self.partner.serialize_portal_broadcast_flags()
        status = self.partner.serialize_line_messaging_status()
        self.assertTrue(flags["has_line_channel_access_token"])
        self.assertTrue(flags["can_broadcast"])
        self.assertTrue(status["can_broadcast"])
        self.assertNotIn("partner_line_channel_access_token", flags)
        self.assertNotIn("channel_access_token", status)
        self.assertTrue(str(status["token_masked"]).startswith("..."))

        bare = self.other_partner.serialize_portal_broadcast_flags()
        self.assertFalse(bare["can_broadcast"])
        self.assertFalse(bare["has_line_channel_access_token"])

    def test_start_broadcast_requires_channel_access_token(self):
        with self.assertRaises(ValidationError):
            self.env["partner.broadcast"].start_broadcast_for_partner(
                self.other_partner,
                {
                    "name": "No Token",
                    "message_type": "text",
                    "message_text": "x",
                    "send_line": False,
                    "seg_member_ids": [(6, 0, self.alice.ids)],
                },
            )

    def test_token_alone_allows_line_broadcast_without_messaging_toggle(self):
        """Channel Access Token is the source of truth — do not require line_messaging_enabled."""
        self.partner.line_messaging_enabled = False
        self.assertTrue(self.partner.has_line_channel_access_token())
        self.assertTrue(self.partner._is_line_messaging_ready_safe())
        self.assertTrue(self.partner.serialize_portal_broadcast_flags()["can_broadcast"])
        # Ready check must not raise when only the toggle is off.
        self.partner._ensure_line_messaging_ready()

        calls = {"push": 0}

        def fake_push(line_user_id, messages):
            calls["push"] += 1
            self.assertEqual(messages[0]["type"], "flex")
            return True

        with patch.object(type(self.partner), "_line_push", fake_push), \
                patch.object(type(self.partner), "_line_multicast", lambda *a, **k: True):
            broadcast = self.env["partner.broadcast"].start_broadcast_for_partner(
                self.partner,
                {
                    "name": "Token Only LINE",
                    "message_type": "bubble",
                    "bubble_config": json.dumps({
                        "title": "Hello",
                        "body": "Token gate",
                        "alt_text": "Hello",
                    }),
                    "send_line": True,
                    "seg_member_ids": [(6, 0, [self.alice.id])],
                },
            )
        self.assertNotEqual(broadcast.state, "failed")
        self.assertFalse(broadcast.preflight_error)
        self.assertEqual(broadcast.state, "done")
        self.assertEqual(calls["push"], 1)
        self.assertEqual(broadcast.line_sent, 1)

    # ------------------------------------------------------------------
    # Audience filters
    # ------------------------------------------------------------------
    def test_filter_by_tier_and_gender(self):
        draft = self._draft(
            seg_gender="F",
            seg_tier_ids=[(6, 0, self.gold_tier.ids)],
        )
        users = draft._resolve_audience()
        self.assertEqual(users, self.alice)

    def test_filter_by_birth_month(self):
        draft = self._draft(seg_birth_month=7)
        users = draft._resolve_audience()
        self.assertEqual(set(users.ids), {self.alice.id, self.cara.id})

    def test_filter_by_member_ids_one_on_one(self):
        draft = self._draft(seg_member_ids=[(6, 0, [self.bob.id])])
        users = draft._resolve_audience()
        self.assertEqual(users, self.bob)
        preview = draft.preview_audience()
        self.assertEqual(preview["count"], 1)
        self.assertEqual(preview["sample"][0]["id"], self.bob.id)
        self.assertTrue(preview["sample"][0]["phone_masked"])

    def test_filter_by_points_balance(self):
        self.env["crm.user.point"].create({
            "name": "seed",
            "admin_note": "seed",
            "value": 100,
            "type": "earn",
            "given_date": fields.Datetime.now(),
            "currency_id": self.currency.id,
            "user_id": self.alice.id,
        })
        self.env["crm.user.point"].create({
            "name": "seed",
            "admin_note": "seed",
            "value": 10,
            "type": "earn",
            "given_date": fields.Datetime.now(),
            "currency_id": self.currency.id,
            "user_id": self.bob.id,
        })
        draft = self._draft(
            seg_points_currency_id=self.currency.id,
            seg_points_min=50,
        ).with_context(broadcast_points_filter=True)
        users = draft._resolve_audience()
        self.assertEqual(users, self.alice)

    def test_filter_by_last_active_inactive_days(self):
        # Force Bob's activity into the past via write_date SQL update.
        # This path previously 500'd: unbound last_active_from stayed False and
        # PostgreSQL rejected False::timestamp in the last-active SQL.
        old = fields.Datetime.subtract(fields.Datetime.now(), days=40)
        self.env.cr.execute(
            "UPDATE crm_user SET write_date = %s WHERE id = %s",
            [old, self.bob.id],
        )
        self.env.invalidate_all()
        draft = self._draft(seg_inactive_days=30, seg_member_ids=[(6, 0, [self.alice.id, self.bob.id])])
        users = draft._resolve_audience()
        self.assertEqual(users, self.bob)

        # Portal repro: inactive_days=7 with no member_ids / date bounds (full partner audience).
        preview = self._draft(seg_inactive_days=7, send_line=False).preview_audience()
        self.assertEqual(preview["count"], 1)
        self.assertEqual(preview["sample"][0]["id"], self.bob.id)
        self.assertIn("last_active_definition", preview)

    def test_filter_by_last_active_from_and_to_bounds(self):
        """One-sided and two-sided last_active bounds must execute real SQL (no False::timestamp)."""
        now = fields.Datetime.now()
        old = fields.Datetime.subtract(now, days=40)
        recent = fields.Datetime.subtract(now, days=2)
        self.env.cr.execute(
            "UPDATE crm_user SET write_date = %s WHERE id = %s",
            [old, self.bob.id],
        )
        self.env.cr.execute(
            "UPDATE crm_user SET write_date = %s WHERE id = %s",
            [recent, self.alice.id],
        )
        self.env.invalidate_all()
        members = [self.alice.id, self.bob.id]

        only_to = self._draft(
            seg_last_active_to=fields.Datetime.subtract(now, days=7),
            seg_member_ids=[(6, 0, members)],
        )._resolve_audience()
        self.assertEqual(only_to, self.bob)

        only_from = self._draft(
            seg_last_active_from=fields.Datetime.subtract(now, days=7),
            seg_member_ids=[(6, 0, members)],
        )._resolve_audience()
        self.assertEqual(only_from, self.alice)

        both = self._draft(
            seg_last_active_from=fields.Datetime.subtract(now, days=50),
            seg_last_active_to=fields.Datetime.subtract(now, days=7),
            seg_member_ids=[(6, 0, members)],
        )._resolve_audience()
        self.assertEqual(both, self.bob)

    def test_last_active_bounds_sql_params_are_none_not_false(self):
        draft = self._draft(seg_inactive_days=7)
        active_from, active_to = draft._last_active_bounds()
        self.assertIsNone(active_from)
        self.assertIsNotNone(active_to)
        self.assertNotEqual(active_from, False)
        self.assertNotEqual(active_to, False)

    def test_last_active_uses_point_given_date_and_coupon_acquired_date(self):
        """Lock real PostgreSQL column names used by last-active SQL (given_date / acquired_date / user_id)."""
        now = fields.Datetime.now()
        stale = fields.Datetime.subtract(now, days=40)
        # Make Alice look inactive via write_date, then revive her with a recent point grant.
        self.env.cr.execute(
            "UPDATE crm_user SET write_date = %s WHERE id = %s",
            [stale, self.alice.id],
        )
        self.env.invalidate_all()
        self.env["crm.user.point"].create({
            "name": "recent activity",
            "admin_note": "activity",
            "value": 1,
            "type": "earn",
            "given_date": fields.Datetime.subtract(now, days=1),
            "currency_id": self.currency.id,
            "user_id": self.alice.id,
        })
        inactive = self._draft(
            seg_inactive_days=7,
            seg_member_ids=[(6, 0, [self.alice.id])],
        )._resolve_audience()
        self.assertFalse(inactive)

        recent = self._draft(
            seg_last_active_from=fields.Datetime.subtract(now, days=3),
            seg_member_ids=[(6, 0, [self.alice.id])],
        )._resolve_audience()
        self.assertEqual(recent, self.alice)

        # Coupon acquired_date is also a last-active signal (column must exist).
        self.env.cr.execute(
            "UPDATE crm_user SET write_date = %s WHERE id = %s",
            [stale, self.bob.id],
        )
        self.env.invalidate_all()
        self.coupon.grant_to_user(self.bob, "activity probe")
        bob_coupon = self.env["crm.user.coupon"].search([("user_id", "=", self.bob.id)], limit=1)
        self.assertTrue(bob_coupon.acquired_date)
        bob_recent = self._draft(
            seg_last_active_from=fields.Datetime.subtract(now, days=1),
            seg_member_ids=[(6, 0, [self.bob.id])],
        )._resolve_audience()
        self.assertEqual(bob_recent, self.bob)

    def test_preview_audience_with_tier_points_birth_month_and_members(self):
        """Exercise preview + filter SQL together (same path as POST /preview)."""
        self.env["crm.user.point"].create({
            "name": "seed",
            "admin_note": "seed",
            "value": 80,
            "type": "earn",
            "given_date": fields.Datetime.now(),
            "currency_id": self.currency.id,
            "user_id": self.alice.id,
        })
        # Null-safe sample fields: member without phone / birth / tier must not crash.
        bare = self._user("Bare", "O", self.base_tier, birth_date="1999-01-01")
        bare.write({"phone": False, "birth_date": False, "tier_id": False})

        preview = self._draft(
            seg_birth_month=7,
            seg_tier_ids=[(6, 0, self.gold_tier.ids)],
            seg_points_currency_id=self.currency.id,
            seg_points_min=50,
            seg_points_max=100,
            seg_member_ids=[(6, 0, [self.alice.id, self.bob.id, self.cara.id, bare.id])],
        ).with_context(broadcast_points_filter=True).preview_audience()
        self.assertEqual(preview["count"], 1)
        self.assertEqual(preview["sample"][0]["id"], self.alice.id)
        self.assertEqual(preview["sample"][0]["birth_date"], "1990-07-10")
        self.assertEqual(preview["sample"][0]["birthday"], "1990-07-10")
        self.assertEqual(preview["sample"][0]["birthday_month"], 7)
        self.assertEqual(preview["sample"][0]["gender"], "F")
        self.assertEqual(preview["sample"][0]["point_balance"], 80.0)
        self.assertEqual(preview["sample"][0]["points_currency_name"], self.currency.name)
        self.assertTrue(preview["sample"][0]["phone_verified"])
        self.assertFalse(preview["sample"][0]["email_verified"])
        self.assertIsInstance(preview["sample"][0]["age"], int)
        self.assertTrue(preview["sample"][0]["registered_at"].endswith("Z"))
        self.assertEqual(preview["sample"][0]["tier_id"], self.gold_tier.id)
        self.assertIn("last_active", preview["sample"][0])
        self.assertTrue(preview["sample"][0]["last_active"])

        bare_preview = self._draft(
            seg_member_ids=[(6, 0, [bare.id])],
            send_line=False,
            require_line_user_id=False,
        ).preview_audience()
        self.assertEqual(bare_preview["count"], 1)
        self.assertFalse(bare_preview["sample"][0]["birth_date"])
        self.assertIsNone(bare_preview["sample"][0]["birthday"])
        self.assertIsNone(bare_preview["sample"][0]["birthday_month"])
        self.assertIsNone(bare_preview["sample"][0]["age"])
        self.assertFalse(bare_preview["sample"][0]["tier_id"])
        self.assertFalse(bare_preview["sample"][0]["phone_masked"])
        self.assertIn("last_active", bare_preview["sample"][0])
        # Default/first partner currency still yields a numeric balance (0.0).
        self.assertEqual(bare_preview["sample"][0]["point_balance"], 0.0)
        self.assertEqual(bare_preview["sample"][0]["points_currency_name"], self.currency.name)

    def test_preview_sample_filterable_columns_use_balance_helper(self):
        """Sample point_balance must match the shared filter-balance helper."""
        self.env["crm.user.point"].create({
            "name": "earn",
            "admin_note": "earn",
            "value": 120,
            "type": "earn",
            "given_date": fields.Datetime.now(),
            "currency_id": self.currency.id,
            "user_id": self.bob.id,
        })
        self.env["crm.user.point"].create({
            "name": "burn",
            "admin_note": "burn",
            "value": 20,
            "type": "burn",
            "given_date": fields.Datetime.now(),
            "currency_id": self.currency.id,
            "user_id": self.bob.id,
        })
        draft = self._draft(
            seg_member_ids=[(6, 0, [self.bob.id])],
            seg_points_currency_id=self.currency.id,
            send_line=False,
        )
        balances = draft._points_balance_map_for_ids([self.bob.id], self.currency)
        self.assertEqual(balances[self.bob.id], 100.0)
        sample = draft.preview_audience()["sample"][0]
        self.assertEqual(sample["point_balance"], 100.0)
        self.assertEqual(sample["points_currency_name"], self.currency.name)
        self.assertEqual(sample["birthday"], "1995-01-20")
        self.assertEqual(sample["birthday_month"], 1)
        self.assertEqual(sample["gender"], "M")

    def test_preview_sample_includes_last_active_from_write_date_and_activity(self):
        """Preview sample last_active matches filter definition (write_date / point / coupon)."""
        now = fields.Datetime.now()
        stale_write = fields.Datetime.subtract(now, days=40)
        only_write = fields.Datetime.subtract(now, days=10)
        point_given = fields.Datetime.subtract(now, days=2)

        # Alice: stale write_date, revived by newer point given_date.
        self.env.cr.execute(
            "UPDATE crm_user SET write_date = %s WHERE id = %s",
            [stale_write, self.alice.id],
        )
        self.env["crm.user.point"].create({
            "name": "preview last_active point",
            "admin_note": "preview",
            "value": 1,
            "type": "earn",
            "given_date": point_given,
            "currency_id": self.currency.id,
            "user_id": self.alice.id,
        })

        # Bob: only write_date (no points / coupons) drives last_active.
        self.env.cr.execute(
            "UPDATE crm_user SET write_date = %s WHERE id = %s",
            [only_write, self.bob.id],
        )
        self.env.invalidate_all()

        preview = self._draft(
            seg_member_ids=[(6, 0, [self.alice.id, self.bob.id])],
            send_line=False,
        ).preview_audience()
        by_id = {row["id"]: row for row in preview["sample"]}
        self.assertEqual(set(by_id), {self.alice.id, self.bob.id})

        alice_last = by_id[self.alice.id]["last_active"]
        bob_last = by_id[self.bob.id]["last_active"]
        self.assertEqual(alice_last, fields.Datetime.to_string(point_given))
        self.assertEqual(bob_last, fields.Datetime.to_string(only_write))
        self.assertNotEqual(alice_last, fields.Datetime.to_string(stale_write))

        # Batched map helper must agree with sample serialization (no N+1).
        mapped = self._draft()._last_active_map_for_ids([self.alice.id, self.bob.id])
        self.assertEqual(
            fields.Datetime.to_string(mapped[self.alice.id]),
            alice_last,
        )
        self.assertEqual(
            fields.Datetime.to_string(mapped[self.bob.id]),
            bob_last,
        )

    def test_broadcast_vals_datetime_and_inactive_days_from_portal_aliases(self):
        """Controller payload parsing must accept filters.inactive_days and clean empty datetimes."""
        from odoo.addons.crm_custom.controllers.portal.broadcasts import PortalBroadcastsController

        controller = PortalBroadcastsController()
        with patch(
            "odoo.addons.crm_custom.controllers.portal.broadcasts.request"
        ) as mock_request:
            mock_request.env = self.env
            vals, _points = controller._broadcast_vals_from_payload(
                self.partner,
                {
                    "send_line": False,
                    "filters": {
                        "inactive_days": 7,
                        "last_active_from": "",
                        "last_active_to": None,
                        "tier_ids": [self.gold_tier.id],
                        "member_ids": [self.alice.id],
                        "birth_month": 7,
                        "points_min": "",
                        "points_max": None,
                        "signup_from": "",
                        "signup_to": "",
                    },
                },
                require_name=False,
            )
        self.assertEqual(vals["seg_inactive_days"], 7)
        self.assertNotIn("seg_last_active_from", vals)
        self.assertNotIn("seg_last_active_to", vals)
        self.assertNotIn("seg_signup_from", vals)
        self.assertNotIn("seg_points_min", vals)
        self.assertEqual(vals["seg_birth_month"], 7)
        self.assertEqual(vals["seg_tier_ids"], [(6, 0, [self.gold_tier.id])])
        self.assertEqual(vals["seg_member_ids"], [(6, 0, [self.alice.id])])

        draft = self.env["partner.broadcast"].sudo().new(vals)
        preview = draft.preview_audience()
        self.assertIsInstance(preview["count"], int)
        self.assertIn("sample", preview)

    # ------------------------------------------------------------------
    # Flex bubble builder
    # ------------------------------------------------------------------
    def test_flex_bubble_builder_generates_valid_bubble(self):
        bubble = build_flex_bubble({
            "header_text": "LOGA",
            "accent_color": "#E85D04",
            "title": "ของขวัญพิเศษ",
            "body": "รับคูปองสำหรับคุณ",
            "cta_label": "เปิดเลย",
            "cta_url": "https://crm-dev.bopp.digital/loga",
            "hero_image_url": "https://example.com/hero.png",
        }, reward_text="Broadcast Coupon (50 LOGA)")
        self.assertEqual(bubble["type"], "bubble")
        self.assertEqual(bubble["header"]["contents"][0]["text"], "LOGA")
        self.assertEqual(bubble["hero"]["url"], "https://example.com/hero.png")
        self.assertEqual(bubble["footer"]["contents"][0]["action"]["uri"], "https://crm-dev.bopp.digital/loga")
        reward_box = bubble["body"]["contents"][-1]
        self.assertEqual(reward_box["contents"][0]["text"], "Broadcast Coupon (50 LOGA)")
        self.assertNotIn("🎁", reward_box["contents"][0]["text"])

        payload = bubble_config_to_flex_payload({
            "title": "Hi",
            "body": "There",
            "alt_text": "preview",
        })
        messages = self.env["partner"]._build_line_messages("flex", "preview", payload)
        self.assertEqual(messages[0]["type"], "flex")
        self.assertEqual(messages[0]["contents"]["type"], "bubble")

    def test_build_reward_highlight_has_no_gift_emoji(self):
        coupon_text = build_reward_highlight(coupon=self.coupon)
        currency_name = self.coupon.currency_id.name
        self.assertEqual(
            coupon_text,
            f"Broadcast Coupon (50 {currency_name})",
        )
        self.assertNotIn("🎁", coupon_text)
        self.assertNotIn("✨", coupon_text)
        self.assertTrue(coupon_text.startswith("Broadcast Coupon"))

        points_text = build_reward_highlight(
            point_value=100,
            point_currency_name="LOGA Point",
        )
        self.assertEqual(points_text, "+100 LOGA Point")
        self.assertNotIn("🎁", points_text)
        self.assertNotIn("✨", points_text)

    def test_broadcast_compiles_bubble_config(self):
        broadcast = self.env["partner.broadcast"].create({
            "name": "Bubble Job",
            "partner_id": self.partner.id,
            "message_type": "bubble",
            "bubble_config": json.dumps({
                "title": "สวัสดี",
                "body": "ข้อความทดสอบ",
                "accent_color": "#112233",
                "alt_text": "alt",
            }),
            "send_line": False,
            "dry_run": True,
        })
        message_type, message_text, flex_payload, _image = broadcast._prepare_message_content()
        self.assertEqual(message_type, "flex")
        self.assertEqual(message_text, "alt")
        contents = json.loads(flex_payload)
        self.assertEqual(contents["type"], "bubble")
        self.assertEqual(contents["body"]["contents"][0]["text"], "สวัสดี")
        self.assertNotIn("hero", contents)

    def test_broadcast_empty_hero_image_url_never_raises(self):
        """Empty/blank/False hero_image_url must omit hero — never https validation error."""
        for empty_hero in ("", "   ", None, False):
            bubble = build_flex_bubble({
                "title": "ไม่มีรูป",
                "body": "ok",
                "hero_image_url": empty_hero,
            })
            self.assertNotIn("hero", bubble)

        # Create + compile path with explicit empty hero and Odoo-False attach_image_url.
        broadcast = self.env["partner.broadcast"].create({
            "name": "No Hero Broadcast",
            "partner_id": self.partner.id,
            "message_type": "bubble",
            "bubble_config": json.dumps({
                "title": "สวัสดี",
                "body": "ไม่มี hero",
                "hero_image_url": "",
                "alt_text": "alt",
            }),
            "attach_image_url": False,
            "send_line": False,
            "dry_run": True,
        })
        _message_type, _text, flex_payload, _image = broadcast._prepare_message_content()
        contents = json.loads(flex_payload)
        self.assertNotIn("hero", contents)

        # Preview path: whitespace / False hero must not raise ValidationError.
        draft = self._draft(
            message_type="bubble",
            bubble_config=json.dumps({
                "title": "Preview",
                "body": "no hero",
                "hero_image_url": "  ",
            }),
            attach_image_url=False,
            send_line=False,
        )
        resolved = draft._bubble_config_with_reward_cta()
        compiled = bubble_config_to_flex_payload(
            resolved,
            fallback_hero_url=draft.attach_image_url or "",
        )
        self.assertNotIn("hero", json.loads(compiled))

    # ------------------------------------------------------------------
    # Rewards: coupon / points, 1-on-1, idempotency
    # ------------------------------------------------------------------
    def test_coupon_granted_only_to_matched_members(self):
        broadcast = self.env["partner.broadcast"].start_broadcast_for_partner(
            self.partner,
            {
                "name": "Coupon Female Gold",
                "message_type": "text",
                "message_text": "coupon",
                "send_line": False,
                "include_coupon": True,
                "coupon_id": self.coupon.id,
                "seg_gender": "F",
                "seg_tier_ids": [(6, 0, self.gold_tier.ids)],
            },
            portal_user=self.portal_admin,
        )
        self.assertEqual(broadcast.state, "done")
        self.assertEqual(broadcast.total_recipients, 1)
        self.assertEqual(broadcast.coupon_granted, 1)
        holders = self.env["crm.user.coupon"].search([
            ("coupon_id", "=", self.coupon.id),
        ]).mapped("user_id")
        self.assertEqual(holders, self.alice)
        self.assertEqual(broadcast.created_by_portal_user_id, self.portal_admin)

        # Canonical coupon fields visible to LIFF /coupon/my and Portal member coupons.
        user_coupon = self.alice.coupon_ids.filtered(lambda c: c.coupon_id == self.coupon)[:1]
        self.assertTrue(user_coupon)
        self.assertEqual(user_coupon.partner_id, self.partner)
        self.assertEqual(user_coupon.user_id, self.alice)
        self.assertEqual(user_coupon.currency_id, self.currency)
        self.assertEqual(user_coupon.value, self.coupon.value)
        self.assertEqual(user_coupon.state, "redeemed")
        self.assertFalse(user_coupon.is_used)
        self.assertTrue(user_coupon.code)
        self.assertTrue(user_coupon.acquired_date)
        self.assertIn("Broadcast:", user_coupon.admin_note or "")
        recipient = broadcast.recipient_ids.filtered(lambda r: r.user_id == self.alice)
        self.assertEqual(recipient.coupon_status, "granted")
        self.assertEqual(recipient.user_coupon_id, user_coupon)

    def test_points_granted_only_to_one_on_one_member(self):
        balance_before = self.cara._get_currency_balance(self.currency)
        broadcast = self.env["partner.broadcast"].start_broadcast_for_partner(
            self.partner,
            {
                "name": "Points 1:1",
                "message_type": "text",
                "message_text": "points",
                "send_line": False,
                "include_points": True,
                "point_value": 25,
                "point_currency_id": self.currency.id,
                "point_note": "1:1 gift",
                "seg_member_ids": [(6, 0, [self.cara.id])],
            },
            portal_user=self.portal_admin,
        )
        self.assertEqual(broadcast.state, "done")
        self.assertEqual(broadcast.points_granted, 1)
        points = self.env["crm.user.point"].search([("broadcast_id", "=", broadcast.id)])
        self.assertEqual(len(points), 1)
        self.assertEqual(points.user_id, self.cara)
        self.assertEqual(points.value, 25)
        self.assertEqual(points.type, "earn")
        self.assertEqual(points.currency_id, self.currency)
        self.assertTrue(points.name.startswith("Broadcast:"))
        self.assertEqual(
            self.cara._get_currency_balance(self.currency),
            balance_before + 25,
        )
        self.assertEqual(self.alice.point_ids.filtered(lambda p: p.broadcast_id == broadcast), self.env["crm.user.point"])

        # Retry processing must not double-grant.
        recipient = broadcast.recipient_ids.filtered(lambda r: r.user_id == self.cara)
        self.assertEqual(recipient.point_status, "granted")
        broadcast._grant_points(self.cara, {self.cara.id: recipient})
        self.assertEqual(
            self.env["crm.user.point"].search_count([("broadcast_id", "=", broadcast.id)]),
            1,
        )
        self.assertEqual(
            self.cara._get_currency_balance(self.currency),
            balance_before + 25,
        )

    def test_portal_reward_payload_point_alias_grants_balance_and_history(self):
        """Controller must accept reward.type 'point' or 'points' and credit the ledger."""
        from odoo.addons.crm_custom.controllers.portal.broadcasts import PortalBroadcastsController

        controller = PortalBroadcastsController()
        with patch(
            "odoo.addons.crm_custom.controllers.portal.broadcasts.request"
        ) as mock_request:
            mock_request.env = self.env
            for reward_type in ("points", "point"):
                vals, _points_filter = controller._broadcast_vals_from_payload(
                    self.partner,
                    {
                        "name": f"Portal {reward_type}",
                        "send_line": False,
                        "message_type": "text",
                        "message_text": "gift",
                        "filters": {"member_ids": [self.bob.id]},
                        "reward": {
                            "type": reward_type,
                            "value": 100,
                            "currency_id": self.currency.id,
                            "note": "LOGA gift",
                        },
                    },
                    require_name=True,
                )
                self.assertTrue(vals["include_points"], reward_type)
                self.assertFalse(vals["include_coupon"], reward_type)
                self.assertEqual(vals["point_value"], 100)
                self.assertEqual(vals["point_currency_id"], self.currency.id)

        balance_before = self.bob._get_currency_balance(self.currency)
        broadcast = self.env["partner.broadcast"].start_broadcast_for_partner(
            self.partner,
            {
                "name": "Portal Points Credit",
                "message_type": "bubble",
                "bubble_config": json.dumps({
                    "title": "คุณได้รับ Point พิเศษ!",
                    "body": "สะสม Point ได้ทันที",
                    "alt_text": "Point gift",
                }),
                "send_line": False,
                "include_points": True,
                "point_value": 100,
                "point_currency_id": self.currency.id,
                "point_note": "LOGA gift",
                "seg_member_ids": [(6, 0, [self.bob.id])],
            },
            portal_user=self.portal_admin,
        )
        self.assertEqual(broadcast.state, "done")
        self.assertEqual(broadcast.points_granted, 1)
        self.assertEqual(
            self.bob._get_currency_balance(self.currency),
            balance_before + 100,
        )
        history = self.bob.point_ids.filtered(lambda p: p.broadcast_id == broadcast)
        self.assertEqual(len(history), 1)
        self.assertEqual(history.type, "earn")
        self.assertEqual(history.value, 100)
        self.assertEqual(history.currency_id, self.currency)
        # Flex reward highlight uses the same currency name members see.
        self.assertEqual(
            broadcast._auto_reward_text(),
            f"+100 {self.currency.name}",
        )

    def test_dry_run_does_not_grant_points_or_coupons(self):
        balance_before = self.alice._get_currency_balance(self.currency)
        coupons_before = len(self.alice.coupon_ids)
        broadcast = self.env["partner.broadcast"].start_broadcast_for_partner(
            self.partner,
            {
                "name": "Dry Run Points",
                "message_type": "text",
                "message_text": "dry",
                "send_line": False,
                "dry_run": True,
                "include_points": True,
                "point_value": 50,
                "point_currency_id": self.currency.id,
                "seg_member_ids": [(6, 0, [self.alice.id])],
            },
            portal_user=self.portal_admin,
        )
        self.assertEqual(broadcast.state, "done")
        self.assertEqual(broadcast.points_granted, 0)
        self.assertFalse(self.env["crm.user.point"].search([("broadcast_id", "=", broadcast.id)]))
        self.assertEqual(self.alice._get_currency_balance(self.currency), balance_before)
        recipient = broadcast.recipient_ids.filtered(lambda r: r.user_id == self.alice)
        self.assertEqual(recipient.point_status, "skipped")

        coupon_broadcast = self.env["partner.broadcast"].start_broadcast_for_partner(
            self.partner,
            {
                "name": "Dry Run Coupon",
                "message_type": "text",
                "message_text": "dry coupon",
                "send_line": False,
                "dry_run": True,
                "include_coupon": True,
                "coupon_id": self.coupon.id,
                "seg_member_ids": [(6, 0, [self.alice.id])],
            },
            portal_user=self.portal_admin,
        )
        self.assertEqual(coupon_broadcast.coupon_granted, 0)
        self.assertEqual(len(self.alice.coupon_ids), coupons_before)

    def test_cannot_attach_coupon_and_points_together(self):
        with self.assertRaises(ValidationError):
            self.env["partner.broadcast"].start_broadcast_for_partner(
                self.partner,
                {
                    "name": "Both Rewards",
                    "message_type": "text",
                    "message_text": "x",
                    "send_line": False,
                    "include_coupon": True,
                    "coupon_id": self.coupon.id,
                    "include_points": True,
                    "point_value": 1,
                    "point_currency_id": self.currency.id,
                    "seg_member_ids": [(6, 0, [self.alice.id])],
                },
            )

    def test_coupon_pool_shortage_fails_preflight(self):
        small = self.env["partner.coupon"].create({
            "name": "Tiny",
            "partner_id": self.partner.id,
            "currency_id": self.currency.id,
            "value": 1,
            "prefix_code": "TN",
        })
        small.create_generated_codes(1)
        with self.assertRaises(ValidationError):
            self.env["partner.broadcast"].start_broadcast_for_partner(
                self.partner,
                {
                    "name": "Too Many",
                    "message_type": "text",
                    "message_text": "x",
                    "send_line": False,
                    "include_coupon": True,
                    "coupon_id": small.id,
                    "seg_gender": "F",
                },
            )

    def test_line_send_uses_push_for_single_recipient(self):
        calls = {"push": 0, "multicast": 0}

        def fake_push(line_user_id, messages):
            calls["push"] += 1
            return True

        def fake_multicast(line_user_ids, messages):
            calls["multicast"] += 1
            return True

        with patch.object(type(self.partner), "_line_push", fake_push), \
                patch.object(type(self.partner), "_line_multicast", fake_multicast), \
                patch.object(type(self.partner), "_ensure_line_messaging_ready", lambda self: True):
            broadcast = self.env["partner.broadcast"].start_broadcast_for_partner(
                self.partner,
                {
                    "name": "1:1 LINE",
                    "message_type": "bubble",
                    "bubble_config": json.dumps({
                        "title": "Hello",
                        "body": "Just for you",
                        "alt_text": "Hello",
                    }),
                    "send_line": True,
                    "seg_member_ids": [(6, 0, [self.alice.id])],
                },
            )
        self.assertEqual(broadcast.state, "done")
        self.assertEqual(calls["push"], 1)
        self.assertEqual(calls["multicast"], 0)
        self.assertEqual(broadcast.line_sent, 1)

    def test_serialize_includes_filters_and_reward(self):
        broadcast = self.env["partner.broadcast"].start_broadcast_for_partner(
            self.partner,
            {
                "name": "Serialize Me",
                "message_type": "text",
                "message_text": "hi",
                "send_line": False,
                "include_points": True,
                "point_value": 5,
                "point_currency_id": self.currency.id,
                "seg_member_ids": [(6, 0, [self.bob.id])],
                "seg_gender": "M",
            },
            portal_user=self.portal_admin,
        )
        data = broadcast.serialize_for_portal()
        self.assertEqual(data["filters"]["member_ids"], [self.bob.id])
        self.assertEqual(data["filters"]["gender"], "M")
        self.assertEqual(data["reward"]["type"], "points")
        self.assertEqual(data["reward"]["points"]["value"], 5)
        self.assertEqual(data["created_by"]["id"], self.portal_admin.id)
        self.assertIn("last_active_definition", data["filters"])

    # ------------------------------------------------------------------
    # Reward CTA defaults (coupon → /coupon/my, points → /history)
    # Prefer LIFF when partner_line_liff_id is set so CTAs open in LIFF browser.
    # ------------------------------------------------------------------
    def test_default_reward_cta_prefers_liff_when_liff_id_set(self):
        """With liff_id set, CTAs must use liff.line.me even if FRONTEND_PATH is set."""
        liff_id = "1234567-abcdef"
        self.partner.partner_line_liff_id = liff_id
        frontend = "https://crm-dev.bopp.digital"
        expected_coupon = f"https://liff.line.me/{liff_id}/coupon/my"
        expected_points = f"https://liff.line.me/{liff_id}/history"

        with patch.dict("os.environ", {"FRONTEND_PATH": frontend}):
            coupon_cta = self.partner.get_default_reward_cta("coupon", coupon_id=self.coupon.id)
            points_cta = self.partner.get_default_reward_cta("points")
            flags = self.partner.serialize_portal_broadcast_flags()
            default_cta = self._draft(
                include_coupon=True,
                coupon_id=self.coupon.id,
            )._default_reward_cta()

        self.assertEqual(coupon_cta["cta_label"], DEFAULT_COUPON_CTA_LABEL)
        self.assertEqual(coupon_cta["cta_url"], expected_coupon)
        self.assertEqual(points_cta["cta_label"], DEFAULT_POINTS_CTA_LABEL)
        self.assertEqual(points_cta["cta_url"], expected_points)
        self.assertEqual(flags["default_reward_cta"]["coupon"]["cta_url"], expected_coupon)
        self.assertEqual(flags["default_reward_cta"]["points"]["cta_url"], expected_points)
        self.assertEqual(default_cta["cta_url"], expected_coupon)
        # Slug must NOT appear after liff_id (endpoint already includes /{slug}).
        self.assertNotIn(self.partner.slug, expected_coupon)
        self.assertNotIn(frontend, expected_coupon)

    def test_default_reward_cta_falls_back_to_frontend_when_liff_id_unset(self):
        """Without liff_id, CTAs use FRONTEND_PATH/<slug>/... web URLs."""
        self.partner.partner_line_liff_id = False
        frontend = "https://crm-dev.bopp.digital"
        expected_coupon = f"{frontend}/{self.partner.slug}/coupon/my"
        expected_points = f"{frontend}/{self.partner.slug}/history"

        with patch.dict("os.environ", {"FRONTEND_PATH": frontend}):
            coupon_cta = self.partner.get_default_reward_cta("coupon", coupon_id=self.coupon.id)
            points_cta = self.partner.get_default_reward_cta("points")
            flags = self.partner.serialize_portal_broadcast_flags()

        self.assertEqual(coupon_cta["cta_label"], DEFAULT_COUPON_CTA_LABEL)
        self.assertEqual(coupon_cta["cta_url"], expected_coupon)
        self.assertEqual(points_cta["cta_label"], DEFAULT_POINTS_CTA_LABEL)
        self.assertEqual(points_cta["cta_url"], expected_points)
        self.assertEqual(flags["default_reward_cta"]["coupon"]["cta_url"], expected_coupon)
        self.assertEqual(flags["default_reward_cta"]["points"]["cta_url"], expected_points)

    def test_bubble_auto_fills_coupon_cta_url(self):
        liff_id = "1234567-abcdef"
        self.partner.partner_line_liff_id = liff_id
        frontend = "https://crm-dev.bopp.digital"
        expected_url = f"https://liff.line.me/{liff_id}/coupon/my"
        with patch.dict("os.environ", {"FRONTEND_PATH": frontend}):
            broadcast = self.env["partner.broadcast"].create({
                "name": "Coupon CTA Bubble",
                "partner_id": self.partner.id,
                "message_type": "bubble",
                "bubble_config": json.dumps({
                    "title": "รับคูปอง",
                    "body": "ของขวัญสำหรับคุณ",
                    "alt_text": "รับคูปอง",
                }),
                "include_coupon": True,
                "coupon_id": self.coupon.id,
                "send_line": False,
                "dry_run": True,
            })
            _type, _text, flex_payload, _image = broadcast._prepare_message_content()
            default_cta = broadcast._default_reward_cta()

        contents = json.loads(flex_payload)
        action = contents["footer"]["contents"][0]["action"]
        self.assertEqual(action["uri"], expected_url)
        self.assertEqual(action["label"], DEFAULT_COUPON_CTA_LABEL)
        self.assertEqual(default_cta["cta_url"], expected_url)
        self.assertEqual(default_cta["cta_label"], DEFAULT_COUPON_CTA_LABEL)

        # Persisted bubble_config should also carry the auto CTA.
        stored = json.loads(broadcast.bubble_config)
        self.assertEqual(stored["cta_url"], expected_url)
        self.assertEqual(stored["cta_label"], DEFAULT_COUPON_CTA_LABEL)

    def test_bubble_auto_fills_points_cta_url(self):
        liff_id = "1234567-abcdef"
        self.partner.partner_line_liff_id = liff_id
        frontend = "https://crm-dev.bopp.digital"
        expected_url = f"https://liff.line.me/{liff_id}/history"
        with patch.dict("os.environ", {"FRONTEND_PATH": frontend}):
            broadcast = self.env["partner.broadcast"].create({
                "name": "Points CTA Bubble",
                "partner_id": self.partner.id,
                "message_type": "bubble",
                "bubble_config": json.dumps({
                    "title": "รับ Point",
                    "body": "+30 points",
                    "alt_text": "รับ Point",
                }),
                "include_points": True,
                "point_value": 30,
                "point_currency_id": self.currency.id,
                "send_line": False,
                "dry_run": True,
            })
            _type, _text, flex_payload, _image = broadcast._prepare_message_content()

        contents = json.loads(flex_payload)
        action = contents["footer"]["contents"][0]["action"]
        self.assertEqual(action["uri"], expected_url)
        self.assertEqual(action["label"], DEFAULT_POINTS_CTA_LABEL)

    def test_manual_cta_url_is_not_overridden_by_reward_default(self):
        manual = "https://crm-dev.bopp.digital/custom-landing"
        frontend = "https://crm-dev.bopp.digital"
        with patch.dict("os.environ", {"FRONTEND_PATH": frontend}):
            config = apply_default_reward_cta(
                {
                    "title": "Hi",
                    "cta_label": "เปิดเลย",
                    "cta_url": manual,
                },
                self.partner.get_default_reward_cta("points"),
            )
        self.assertEqual(config["cta_url"], manual)
        self.assertEqual(config["cta_label"], "เปิดเลย")

    def test_flex_bubble_omits_header_when_empty(self):
        """Empty/whitespace header_text must omit Flex ``header`` (no partner.name fallback)."""
        no_header = build_flex_bubble({
            "title": "ไม่มี header",
            "body": "ข้อความอย่างเดียว",
        })
        self.assertNotIn("header", no_header)

        empty_string = build_flex_bubble({
            "title": "Header ว่าง",
            "header_text": "",
            "header": "",
        })
        self.assertNotIn("header", empty_string)

        whitespace = build_flex_bubble({
            "title": "Header ช่องว่าง",
            "header_text": "   ",
            "badge_text": "\t",
            "header": "  \n",
        })
        self.assertNotIn("header", whitespace)

        with_header = build_flex_bubble({
            "title": "มี header",
            "header_text": "Brand",
        })
        self.assertIn("header", with_header)
        self.assertEqual(with_header["header"]["contents"][0]["text"], "Brand")

    def test_flex_bubble_omits_hero_when_image_url_empty(self):
        bubble = build_flex_bubble({
            "title": "ไม่มีรูป",
            "body": "ข้อความอย่างเดียว",
        })
        self.assertNotIn("hero", bubble)

        for empty_hero in ("", "   ", None, False):
            omitted = build_flex_bubble({
                "title": "ไม่มีรูป",
                "body": "ข้อความอย่างเดียว",
                "hero_image_url": empty_hero,
            })
            self.assertNotIn("hero", omitted)

        with_hero = build_flex_bubble({
            "title": "มีรูป",
            "hero_image_url": "https://cdn.example.com/hero.png",
        })
        self.assertEqual(with_hero["hero"]["url"], "https://cdn.example.com/hero.png")

        with self.assertRaises(ValidationError):
            build_flex_bubble({
                "title": "bad hero",
                "hero_image_url": "http://insecure.example.com/hero.png",
            })

    def test_upload_broadcast_hero_image_returns_public_https_url(self):
        jpeg = self._tiny_jpeg_base64()
        expected = "https://cdn.example.com/crm/partner/broadcast_hero/abc.jpg"

        with patch.object(
            type(self.partner),
            "_upload_image_field",
            return_value=expected,
        ) as upload_mock:
            url = self.partner.upload_broadcast_hero_image(jpeg)

        self.assertEqual(url, expected)
        upload_mock.assert_called_once()
        args, _kwargs = upload_mock.call_args
        self.assertEqual(args[0], "broadcast_hero")
        self.assertTrue(args[1])  # prepared base64 payload

    def test_upload_broadcast_hero_falls_back_to_attachment_on_s3_failure(self):
        """InvalidAccessKeyId / S3 ValidationError must still yield a public HTTPS URL."""
        jpeg = self._tiny_jpeg_base64()
        backend = "https://odoo-dev.bopp.digital"

        with patch.object(
            type(self.partner),
            "_upload_image_field",
            side_effect=ValidationError(
                "Failed to upload image to S3: An error occurred (InvalidAccessKeyId) "
                "when calling the PutObject operation: The AWS Access Key Id you "
                "provided does not exist in our records."
            ),
        ), patch.dict(os.environ, {"BACKEND_PATH": backend}, clear=False):
            url = self.partner.upload_broadcast_hero_image(jpeg)

        self.assertTrue(url.startswith(f"{backend}/api/portal/broadcasts/images/"))
        token = url.rsplit("/", 1)[-1]
        attachment = self.partner.find_broadcast_hero_attachment(token)
        self.assertTrue(attachment)
        self.assertTrue(attachment.public)
        self.assertEqual(attachment.access_token, token)
        self.assertTrue(attachment.name.startswith(f"broadcast_hero_{token}"))
        Image.open(io.BytesIO(base64.b64decode(attachment.datas))).verify()

        # Public GET helper must resolve the same attachment for LINE fetches.
        from odoo.addons.crm_custom.controllers.portal.broadcasts import (
            PortalBroadcastsController,
        )
        from odoo.http import Response

        controller = PortalBroadcastsController()
        with patch(
            "odoo.addons.crm_custom.controllers.portal.broadcasts.request"
        ) as mock_request:
            mock_request.env = self.env
            response = controller.get_broadcast_hero_image(token)
        self.assertIsInstance(response, Response)
        self.assertEqual(response.status_code, 200)
        self.assertIn("image/", response.headers.get("Content-Type", ""))
        self.assertIn("public", response.headers.get("Cache-Control", ""))

        missing = self.partner.find_broadcast_hero_attachment("0" * 32)
        self.assertFalse(missing)

    def test_upload_broadcast_hero_falls_back_when_s3_returns_non_https(self):
        jpeg = self._tiny_jpeg_base64()
        backend = "https://odoo-dev.bopp.digital"
        with patch.object(
            type(self.partner),
            "_upload_image_field",
            return_value=False,
        ), patch.dict(os.environ, {"BACKEND_PATH": backend}, clear=False):
            url = self.partner.upload_broadcast_hero_image(jpeg)
        self.assertTrue(url.startswith(f"{backend}/api/portal/broadcasts/images/"))

    def test_upload_broadcast_hero_uses_forwarded_request_host_without_backend_path(self):
        """When BACKEND_PATH is unset, prefer X-Forwarded-Proto/Host over http web.base.url."""
        from odoo.addons.util.s3 import get_public_backend_base_url

        class FakeHeaders(dict):
            def get(self, key, default=None):
                return super().get(key, default)

        class FakeRequest:
            scheme = "http"
            url_root = "http://odoo.internal:8069/"
            headers = FakeHeaders({
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "odoo-dev.bopp.digital",
                "Host": "odoo.internal:8069",
            })

        with patch.dict(os.environ, {"BACKEND_PATH": ""}, clear=False):
            base = get_public_backend_base_url(self.env, httprequest=FakeRequest())
        self.assertEqual(base, "https://odoo-dev.bopp.digital")

        jpeg = self._tiny_jpeg_base64()
        with patch.object(
            type(self.partner),
            "_upload_image_field",
            side_effect=ValidationError("S3 down"),
        ), patch.dict(os.environ, {"BACKEND_PATH": ""}, clear=False), patch(
            "odoo.http.request"
        ) as mock_request:
            mock_request.httprequest = FakeRequest()
            url = self.partner.upload_broadcast_hero_image(jpeg)
        self.assertTrue(url.startswith("https://odoo-dev.bopp.digital/api/portal/broadcasts/images/"))

    def test_prepare_broadcast_hero_rejects_oversized_and_bad_type(self):
        from odoo.addons.util.s3 import prepare_broadcast_hero_image

        with self.assertRaises(ValidationError):
            prepare_broadcast_hero_image(base64.b64encode(b"not-an-image"))

        with self.assertRaises(ValidationError):
            prepare_broadcast_hero_image(
                self._tiny_jpeg_base64(),
                max_bytes=10,
            )

        prepared = prepare_broadcast_hero_image(self._tiny_jpeg_base64())
        self.assertTrue(prepared)
        Image.open(io.BytesIO(base64.b64decode(prepared))).verify()

    def test_prepare_broadcast_hero_converts_webp_to_line_safe_format(self):
        from odoo.addons.util.s3 import prepare_broadcast_hero_image

        buf = io.BytesIO()
        Image.new("RGB", (16, 16), color=(10, 20, 30)).save(buf, format="WEBP")
        prepared = prepare_broadcast_hero_image(base64.b64encode(buf.getvalue()))
        converted = Image.open(io.BytesIO(base64.b64decode(prepared)))
        self.assertIn(converted.format, ("JPEG", "PNG"))

    # ------------------------------------------------------------------
    # Multi-schedule Broadcast
    # ------------------------------------------------------------------
    def _future_iso(self, minutes=10, tz_offset="+07:00"):
        when = fields.Datetime.now() + timedelta(minutes=minutes)
        # Emit an aware ISO string in the requested offset for portal-style payloads.
        if tz_offset == "Z":
            return when.strftime("%Y-%m-%dT%H:%M:%SZ")
        # +07:00 wall clock = UTC+7
        local = when + timedelta(hours=7)
        return local.strftime("%Y-%m-%dT%H:%M:%S") + tz_offset

    def _schedule_vals(self, **extra):
        vals = {
            "name": "Scheduled Broadcast",
            "message_type": "text",
            "message_text": "สวัสดีตามเวลา",
            "send_line": False,
            "dry_run": True,
            "seg_member_ids": [(6, 0, [self.alice.id])],
        }
        vals.update(extra)
        return vals

    def test_schedule_single_scheduled_at_creates_scheduled_record(self):
        when = fields.Datetime.now() + timedelta(minutes=15)
        broadcast = self.env["partner.broadcast"].start_broadcast_for_partner(
            self.partner,
            self._schedule_vals(),
            portal_user=self.portal_admin,
            scheduled_at=when,
        )
        self.assertEqual(broadcast.state, "scheduled")
        self.assertEqual(
            fields.Datetime.to_string(broadcast.scheduled_at),
            fields.Datetime.to_string(when),
        )
        self.assertFalse(broadcast.total_recipients)
        data = broadcast.serialize_for_portal()
        self.assertTrue(str(data["scheduled_at"]).endswith("Z"))
        self.assertEqual(data["state"], "scheduled")

    def test_schedule_multi_scheduled_times_batch_create(self):
        times = [
            fields.Datetime.now() + timedelta(minutes=20),
            fields.Datetime.now() + timedelta(minutes=40),
            fields.Datetime.now() + timedelta(hours=2),
        ]
        broadcasts = self.env["partner.broadcast"].schedule_broadcasts_for_partner(
            self.partner,
            self._schedule_vals(name="Batch Schedule"),
            times,
            portal_user=self.portal_admin,
        )
        self.assertEqual(len(broadcasts), 3)
        self.assertTrue(all(b.state == "scheduled" for b in broadcasts))
        self.assertEqual(
            sorted(fields.Datetime.to_string(b.scheduled_at) for b in broadcasts),
            sorted(fields.Datetime.to_string(t) for t in times),
        )

    def test_schedule_rejects_past_datetime(self):
        past = fields.Datetime.now() - timedelta(minutes=5)
        with self.assertRaises(ValidationError) as ctx:
            self.env["partner.broadcast"].start_broadcast_for_partner(
                self.partner,
                self._schedule_vals(),
                scheduled_at=past,
            )
        self.assertIn("อนาคต", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            self.env["partner.broadcast"].normalize_schedule_times(
                scheduled_times=[self._future_iso(minutes=-2, tz_offset="Z")],
            )
        self.assertIn("อนาคต", str(ctx.exception))

    def test_portal_payload_scheduled_at_and_scheduled_times(self):
        from odoo.addons.crm_custom.controllers.portal.broadcasts import PortalBroadcastsController

        controller = PortalBroadcastsController()
        model = self.env["partner.broadcast"].sudo()
        with patch(
            "odoo.addons.crm_custom.controllers.portal.broadcasts.request"
        ) as mock_request:
            mock_request.env = self.env
            vals, _ = controller._broadcast_vals_from_payload(
                self.partner,
                {
                    "name": "Portal Schedule",
                    "message_type": "text",
                    "message_text": "hi",
                    "send_line": False,
                    "member_ids": [self.alice.id],
                },
                require_name=True,
            )
            single = model.normalize_schedule_times(
                scheduled_at=self._future_iso(minutes=30, tz_offset="+07:00"),
            )
            multi = model.normalize_schedule_times(
                scheduled_times=[
                    self._future_iso(minutes=45, tz_offset="Z"),
                    self._future_iso(minutes=90, tz_offset="+07:00"),
                ],
            )
        self.assertEqual(len(single), 1)
        self.assertEqual(len(multi), 2)
        created = model.schedule_broadcasts_for_partner(
            self.partner, vals, multi, portal_user=self.portal_admin
        )
        self.assertEqual(len(created), 2)
        self.assertTrue(all(b.state == "scheduled" for b in created))

    def test_cron_launches_due_scheduled_without_double_send(self):
        Broadcast = self.env["partner.broadcast"]
        when = fields.Datetime.now() + timedelta(minutes=30)
        broadcast = Broadcast.start_broadcast_for_partner(
            self.partner,
            self._schedule_vals(
                name="Due Cron Job",
                dry_run=False,
                send_line=False,
                include_points=True,
                point_value=7,
                point_currency_id=self.currency.id,
            ),
            portal_user=self.portal_admin,
            scheduled_at=when,
        )
        # Backdate so the cron considers it due (API path forbids past times).
        broadcast.write({"scheduled_at": fields.Datetime.now() - timedelta(minutes=1)})

        before_points = self.env["crm.user.point"].search_count([
            ("user_id", "=", self.alice.id),
            ("broadcast_id", "=", broadcast.id),
        ])
        Broadcast._cron_process_pending_jobs()
        self.assertEqual(broadcast.state, "done")
        self.assertEqual(broadcast.points_granted, 1)
        after_first = self.env["crm.user.point"].search_count([
            ("user_id", "=", self.alice.id),
            ("broadcast_id", "=", broadcast.id),
        ])
        self.assertEqual(after_first, before_points + 1)

        # Overlapping cron must not re-grant / re-send.
        Broadcast._cron_process_pending_jobs()
        Broadcast._cron_process_pending_jobs()
        self.assertEqual(broadcast.state, "done")
        self.assertEqual(
            self.env["crm.user.point"].search_count([
                ("user_id", "=", self.alice.id),
                ("broadcast_id", "=", broadcast.id),
            ]),
            after_first,
        )
        self.assertEqual(broadcast.points_granted, 1)

    def test_reschedule_patch_and_cancel_scheduled(self):
        when = fields.Datetime.now() + timedelta(minutes=25)
        broadcast = self.env["partner.broadcast"].start_broadcast_for_partner(
            self.partner,
            self._schedule_vals(name="Reschedule Me"),
            portal_user=self.portal_admin,
            scheduled_at=when,
        )
        new_when = fields.Datetime.now() + timedelta(hours=3)
        broadcast.action_reschedule(new_when)
        self.assertEqual(
            fields.Datetime.to_string(broadcast.scheduled_at),
            fields.Datetime.to_string(new_when),
        )

        with self.assertRaises(ValidationError):
            broadcast.action_reschedule(fields.Datetime.now() - timedelta(minutes=1))

        broadcast.cancel_for_portal()
        self.assertEqual(broadcast.state, "cancelled")
        with self.assertRaises(ValidationError):
            broadcast.cancel_for_portal()
        with self.assertRaises(ValidationError):
            broadcast.action_reschedule(fields.Datetime.now() + timedelta(hours=1))

    def test_list_status_filter_and_status_counts(self):
        Broadcast = self.env["partner.broadcast"]
        soon = fields.Datetime.now() + timedelta(minutes=12)
        later = fields.Datetime.now() + timedelta(minutes=40)
        first = Broadcast.start_broadcast_for_partner(
            self.partner,
            self._schedule_vals(name="Soon"),
            scheduled_at=soon,
        )
        second = Broadcast.start_broadcast_for_partner(
            self.partner,
            self._schedule_vals(name="Later"),
            scheduled_at=later,
        )
        immediate = Broadcast.start_broadcast_for_partner(
            self.partner,
            self._schedule_vals(name="Immediate", dry_run=True, send_line=False),
        )
        self.assertEqual(immediate.state, "done")

        scheduled = Broadcast.search([
            ("partner_id", "=", self.partner.id),
            ("state", "=", "scheduled"),
        ], order="scheduled_at asc, id asc")
        self.assertEqual(scheduled.ids, [first.id, second.id])

        counts = Broadcast.portal_status_counts_for_partner(self.partner)
        self.assertGreaterEqual(counts["scheduled"], 2)
        self.assertGreaterEqual(counts["sent"], 1)
        self.assertEqual(counts["sent"], counts["done"])
        for key in (
            "all",
            "scheduled",
            "sent",
            "cancelled",
            "pending",
            "running",
            "failed",
        ):
            self.assertIn(key, counts)
        self.assertEqual(Broadcast.portal_state_from_status("scheduled"), "scheduled")
        self.assertEqual(Broadcast.portal_state_from_status("sent"), "done")
        self.assertIsNone(Broadcast.portal_state_from_status("all"))
        # Empty / whitespace / omitted-style values must mean "all".
        self.assertIsNone(Broadcast.portal_state_from_status(None))
        self.assertIsNone(Broadcast.portal_state_from_status(""))
        self.assertIsNone(Broadcast.portal_state_from_status("   "))
        self.assertIsNone(Broadcast.portal_state_from_status("undefined"))
        # Common aliases used by portal tabs / clients.
        self.assertEqual(Broadcast.portal_state_from_status("completed"), "done")
        self.assertEqual(Broadcast.portal_state_from_status("canceled"), "cancelled")
        self.assertEqual(Broadcast.portal_state_from_status("sending"), "running")
        self.assertEqual(
            Broadcast.portal_state_from_status("active"),
            ("pending", "running"),
        )
        with self.assertRaises(ValidationError):
            Broadcast.portal_state_from_status("not-a-real-status")

    def _tiny_jpeg_base64(self):
        buf = io.BytesIO()
        Image.new("RGB", (8, 8), color=(255, 128, 0)).save(buf, format="JPEG")
        return base64.b64encode(buf.getvalue())

