import json
import secrets
from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import ValidationError
from odoo.tests.common import TransactionCase, tagged

from odoo.addons.crm_custom.models.partner.flex_bubble import (
    build_flex_bubble,
    bubble_config_to_flex_payload,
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
        old = fields.Datetime.now() - timedelta(days=40)
        self.env.cr.execute(
            "UPDATE crm_user SET write_date = %s WHERE id = %s",
            [old, self.bob.id],
        )
        self.env.invalidate_all()
        draft = self._draft(seg_inactive_days=30, seg_member_ids=[(6, 0, [self.alice.id, self.bob.id])])
        users = draft._resolve_audience()
        self.assertEqual(users, self.bob)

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
        }, reward_text="🎁 Broadcast Coupon (50 LOGA)")
        self.assertEqual(bubble["type"], "bubble")
        self.assertEqual(bubble["header"]["contents"][0]["text"], "LOGA")
        self.assertEqual(bubble["hero"]["url"], "https://example.com/hero.png")
        self.assertEqual(bubble["footer"]["contents"][0]["action"]["uri"], "https://crm-dev.bopp.digital/loga")

        payload = bubble_config_to_flex_payload({
            "title": "Hi",
            "body": "There",
            "alt_text": "preview",
        })
        messages = self.env["partner"]._build_line_messages("flex", "preview", payload)
        self.assertEqual(messages[0]["type"], "flex")
        self.assertEqual(messages[0]["contents"]["type"], "bubble")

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

    def test_points_granted_only_to_one_on_one_member(self):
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
        self.assertEqual(self.alice.point_ids.filtered(lambda p: p.broadcast_id == broadcast), self.env["crm.user.point"])

        # Retry processing must not double-grant.
        recipient = broadcast.recipient_ids.filtered(lambda r: r.user_id == self.cara)
        self.assertEqual(recipient.point_status, "granted")
        broadcast._grant_points(self.cara, {self.cara.id: recipient})
        self.assertEqual(
            self.env["crm.user.point"].search_count([("broadcast_id", "=", broadcast.id)]),
            1,
        )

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
