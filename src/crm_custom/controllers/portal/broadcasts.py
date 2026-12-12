import base64
import json

from odoo import fields, http
from odoo.exceptions import ValidationError
from odoo.http import request

from ....util.portal_auth import get_portal_admin_from_request
from ....util.request import image_bytes_response, json_response

BROADCAST_CONTENT_FIELDS = (
    "name",
    "dry_run",
    "send_line",
    "message_type",
    "message_text",
    "flex_payload",
    "attach_image_url",
    "include_coupon",
    "include_points",
    "point_value",
    "point_note",
    "require_line_user_id",
)
BROADCAST_SEGMENT_FIELDS = (
    "seg_gender",
    "seg_age_min",
    "seg_age_max",
    "seg_signup_from",
    "seg_signup_to",
    "seg_email_verified",
    "seg_phone_verified",
    "seg_birth_month",
    "seg_last_active_from",
    "seg_last_active_to",
    "seg_inactive_days",
    "seg_points_min",
    "seg_points_max",
)
# Friendly filter aliases accepted under payload["filters"] (or top-level).
FILTER_ALIAS_MAP = {
    "gender": "seg_gender",
    "age_min": "seg_age_min",
    "age_max": "seg_age_max",
    "signup_from": "seg_signup_from",
    "signup_to": "seg_signup_to",
    "email_verified": "seg_email_verified",
    "phone_verified": "seg_phone_verified",
    "birth_month": "seg_birth_month",
    "last_active_from": "seg_last_active_from",
    "last_active_to": "seg_last_active_to",
    "inactive_days": "seg_inactive_days",
    "points_min": "seg_points_min",
    "points_max": "seg_points_max",
}
BIRTHDAY_REWARD_FIELDS = (
    "name",
    "min_membership_days",
    "message_type",
    "message_text",
    "flex_payload",
    "active",
)


class PortalBroadcastsController(http.Controller):
    # ------------------------------------------------------------------
    # LINE Messaging config
    # ------------------------------------------------------------------
    @http.route("/api/portal/line-messaging", type="http", auth="public", methods=["GET"], csrf=False, cors="*")
    def get_line_messaging(self, **kwargs):
        portal_user, auth_error = get_portal_admin_from_request()
        if auth_error:
            return auth_error
        partner = portal_user.crm_partner_id.sudo()
        return json_response({"line_messaging": partner.serialize_line_messaging_status()})

    @http.route("/api/portal/line-messaging/connect", type="http", auth="public", methods=["POST"], csrf=False, cors="*")
    def connect_line_messaging(self, **kwargs):
        portal_user, auth_error = get_portal_admin_from_request()
        if auth_error:
            return auth_error
        payload = self._parse_json_payload()
        partner = portal_user.crm_partner_id.sudo()
        try:
            status = partner.connect_line_messaging_for_api(payload.get("channel_access_token"))
        except ValidationError as error:
            request.env.cr.rollback()
            return json_response({"error": "validation_error", "message": str(error)}, status=400)
        return json_response({"line_messaging": status, "message": "เชื่อมต่อ LINE Messaging API สำเร็จ"}, status=201)

    @http.route("/api/portal/line-messaging/disable", type="http", auth="public", methods=["POST"], csrf=False, cors="*")
    def disable_line_messaging(self, **kwargs):
        portal_user, auth_error = get_portal_admin_from_request()
        if auth_error:
            return auth_error
        partner = portal_user.crm_partner_id.sudo()
        return json_response({"line_messaging": partner.disable_line_messaging_for_api()})

    @http.route("/api/portal/line-messaging/test", type="http", auth="public", methods=["POST"], csrf=False, cors="*")
    def test_line_messaging(self, **kwargs):
        portal_user, auth_error = get_portal_admin_from_request()
        if auth_error:
            return auth_error
        payload = self._parse_json_payload()
        partner = portal_user.crm_partner_id.sudo()
        try:
            result = partner.send_line_test_message_for_api(
                payload.get("line_user_id"),
                payload.get("text"),
            )
        except ValidationError as error:
            request.env.cr.rollback()
            return json_response({"error": "validation_error", "message": str(error)}, status=400)
        return json_response(result)

    # ------------------------------------------------------------------
    # Broadcast
    # ------------------------------------------------------------------
    @http.route("/api/portal/broadcasts/preview", type="http", auth="public", methods=["POST"], csrf=False, cors="*")
    def preview_broadcast(self, **kwargs):
        portal_user, auth_error = get_portal_admin_from_request()
        if auth_error:
            return auth_error
        partner = portal_user.crm_partner_id.sudo()
        gate_error = self._broadcast_token_gate(partner)
        if gate_error:
            return gate_error

        payload = self._parse_json_payload()
        try:
            vals, points_filter = self._broadcast_vals_from_payload(partner, payload, require_name=False)
            broadcast_model = request.env["partner.broadcast"].sudo()
            if points_filter:
                broadcast_model = broadcast_model.with_context(broadcast_points_filter=True)
            draft = broadcast_model.new(vals)
            preview = draft.preview_audience()

            coupon_pool = False
            if payload.get("include_coupon") and vals.get("coupon_id"):
                coupon = request.env["partner.coupon"].sudo().browse(vals["coupon_id"])
                coupon_pool = {
                    "available": coupon.available_code_count,
                    "sufficient": coupon.available_code_count >= preview["count"],
                }

            default_cta = draft._default_reward_cta() or False
            bubble_preview = False
            if vals.get("bubble_config") or (vals.get("message_type") == "bubble"):
                try:
                    resolved_bubble = draft._bubble_config_with_reward_cta()
                    if resolved_bubble:
                        bubble_preview = resolved_bubble
                except ValidationError:
                    bubble_preview = False
        except ValidationError as error:
            request.env.cr.rollback()
            return json_response({"error": "validation_error", "message": str(error)}, status=400)

        return json_response({
            "count": preview["count"],
            "sample": preview["sample"],
            "coupon_pool": coupon_pool,
            "last_active_definition": preview.get("last_active_definition"),
            "can_broadcast": True,
            "default_cta": default_cta,
            "default_reward_cta": partner.serialize_default_reward_cta_urls(),
            "bubble": bubble_preview,
        })

    @http.route("/api/portal/broadcasts", type="http", auth="public", methods=["POST"], csrf=False, cors="*")
    def create_broadcast(self, **kwargs):
        portal_user, auth_error = get_portal_admin_from_request()
        if auth_error:
            return auth_error
        partner = portal_user.crm_partner_id.sudo()
        gate_error = self._broadcast_token_gate(partner)
        if gate_error:
            return gate_error

        payload = self._parse_json_payload()
        try:
            vals, points_filter = self._broadcast_vals_from_payload(partner, payload, require_name=True)
            broadcast_model = request.env["partner.broadcast"].sudo()
            if points_filter:
                broadcast_model = broadcast_model.with_context(broadcast_points_filter=True)

            schedule_times = broadcast_model.normalize_schedule_times(
                scheduled_at=payload.get("scheduled_at"),
                scheduled_times=payload.get("scheduled_times"),
            )
            if schedule_times:
                broadcasts = broadcast_model.schedule_broadcasts_for_partner(
                    partner,
                    vals,
                    schedule_times,
                    portal_user=portal_user,
                )
                serialized = [b.serialize_for_portal() for b in broadcasts]
                return json_response(
                    {
                        "broadcast": serialized[0],
                        "broadcasts": serialized,
                        "scheduled_count": len(serialized),
                    },
                    status=201,
                )

            broadcast = broadcast_model.start_broadcast_for_partner(
                partner, vals, portal_user=portal_user
            )
        except ValidationError as error:
            request.env.cr.rollback()
            return json_response({"error": "validation_error", "message": str(error)}, status=400)

        return json_response({"broadcast": broadcast.serialize_for_portal()}, status=201)

    @http.route(
        "/api/portal/broadcasts/upload-image",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
        cors="*",
    )
    def upload_broadcast_image(self, **kwargs):
        """Upload a public HTTPS hero image for Broadcast Flex bubbles.

        Accepts multipart/form-data (``file`` or ``image``) or JSON
        (``image_base64`` / ``image``). Gated by portal admin auth + Channel
        Access Token (``can_broadcast``). Returns ``{"url": "https://..."}``.
        """
        portal_user, auth_error = get_portal_admin_from_request()
        if auth_error:
            return auth_error
        partner = portal_user.crm_partner_id.sudo()
        gate_error = self._broadcast_token_gate(partner)
        if gate_error:
            return gate_error

        image_data, input_error = self._read_broadcast_image_input()
        if input_error:
            return input_error

        try:
            url = partner.upload_broadcast_hero_image(image_data)
        except ValidationError as error:
            request.env.cr.rollback()
            return json_response({"error": "validation_error", "message": str(error)}, status=400)
        except Exception:  # noqa: BLE001 - surface storage failures as 400
            request.env.cr.rollback()
            return json_response(
                {"error": "upload_failed", "message": "อัปโหลดรูปภาพไม่สำเร็จ"},
                status=400,
            )

        if not url or not str(url).startswith("https://"):
            return json_response(
                {"error": "upload_failed", "message": "อัปโหลดรูปภาพไม่สำเร็จ"},
                status=400,
            )

        return json_response({"url": url}, status=201)

    @http.route(
        "/api/portal/broadcasts/images/<string:token>",
        type="http",
        auth="public",
        methods=["GET"],
        csrf=False,
        cors="*",
    )
    def get_broadcast_hero_image(self, token, **kwargs):
        """Serve a locally stored broadcast hero image (S3 fallback).

        Unauthenticated on purpose: LINE's servers fetch Flex hero ``url``
        values directly with no cookies or portal tokens. Uses ``sudo()`` so
        multi-db / public auth never hides the attachment behind ACLs.
        """
        attachment = request.env["partner"].sudo().find_broadcast_hero_attachment(token)
        if not attachment or not attachment.datas:
            return request.not_found()
        raw = base64.b64decode(attachment.datas)
        content_type = (attachment.mimetype or "").strip() or "image/jpeg"
        if not content_type.startswith("image/"):
            content_type = "image/jpeg"
        return image_bytes_response(raw, content_type=content_type)

    @http.route("/api/portal/broadcasts", type="http", auth="public", methods=["GET"], csrf=False, cors="*")
    def list_broadcasts(self, **kwargs):
        portal_user, auth_error = get_portal_admin_from_request()
        if auth_error:
            return auth_error
        partner = portal_user.crm_partner_id.sudo()

        domain = [("partner_id", "=", partner.id)]
        source = (kwargs.get("source") or "").strip()
        if source in ("manual", "birthday_auto", "rule_manual", "rule_auto"):
            domain.append(("source", "=", source))

        model = request.env["partner.broadcast"].sudo()
        # Prefer explicit status/state query params; treat blank/whitespace as all.
        status_raw = kwargs.get("status")
        if status_raw in (None, False, ""):
            status_raw = kwargs.get("state")
        try:
            state_filter = model.portal_state_from_status(status_raw)
        except ValidationError as error:
            return json_response({"error": "validation_error", "message": str(error)}, status=400)
        if isinstance(state_filter, (list, tuple)):
            domain.append(("state", "in", list(state_filter)))
        elif state_filter:
            domain.append(("state", "=", state_filter))

        limit = self._parse_int(kwargs.get("limit")) or 20
        offset = self._parse_int(kwargs.get("offset")) or 0
        if state_filter == "scheduled" or state_filter == ("scheduled",):
            order = "scheduled_at asc, id asc"
        else:
            order = "create_date desc, id desc"

        # status_counts is intentionally computed without the tab status filter so
        # badge numbers stay correct on every tab.
        status_counts = model.portal_status_counts_for_partner(
            partner, source=source or None
        )
        broadcasts = model.search(domain, limit=limit, offset=offset, order=order)
        return json_response({
            "broadcasts": [b.serialize_for_portal() for b in broadcasts],
            "total": model.search_count(domain),
            "status_counts": status_counts,
            "can_broadcast": partner.has_line_channel_access_token(),
        })

    @http.route("/api/portal/broadcasts/active", type="http", auth="public", methods=["GET"], csrf=False, cors="*")
    def get_active_broadcast(self, **kwargs):
        portal_user, auth_error = get_portal_admin_from_request()
        if auth_error:
            return auth_error
        partner = portal_user.crm_partner_id.sudo()
        return json_response({
            "broadcast": request.env["partner.broadcast"].sudo().get_active_broadcast_for_partner(partner),
            "can_broadcast": partner.has_line_channel_access_token(),
        })

    @http.route("/api/portal/broadcasts/<int:broadcast_id>", type="http", auth="public", methods=["GET"], csrf=False, cors="*")
    def get_broadcast(self, broadcast_id, **kwargs):
        portal_user, auth_error = get_portal_admin_from_request()
        if auth_error:
            return auth_error
        partner = portal_user.crm_partner_id.sudo()
        broadcast = request.env["partner.broadcast"].sudo().search([
            ("id", "=", broadcast_id),
            ("partner_id", "=", partner.id),
        ], limit=1)
        if not broadcast:
            return json_response({"error": "not_found", "message": "ไม่พบ Broadcast ดังกล่าว"}, status=404)

        data = broadcast.serialize_for_portal()
        if str(kwargs.get("recipients") or "").lower() in ("1", "true", "yes"):
            limit = self._parse_int(kwargs.get("limit")) or 50
            offset = self._parse_int(kwargs.get("offset")) or 0
            recipient_model = request.env["partner.broadcast.recipient"].sudo()
            rdomain = [("broadcast_id", "=", broadcast.id)]
            recipients = recipient_model.search(rdomain, limit=limit, offset=offset, order="id")
            data["recipients"] = [r.serialize_for_portal() for r in recipients]
            data["recipients_total"] = recipient_model.search_count(rdomain)
        return json_response({"broadcast": data})

    @http.route(
        "/api/portal/broadcasts/<int:broadcast_id>",
        type="http",
        auth="public",
        methods=["PATCH", "PUT"],
        csrf=False,
        cors="*",
    )
    def update_broadcast(self, broadcast_id, **kwargs):
        portal_user, auth_error = get_portal_admin_from_request()
        if auth_error:
            return auth_error
        partner = portal_user.crm_partner_id.sudo()
        broadcast = request.env["partner.broadcast"].sudo().search([
            ("id", "=", broadcast_id),
            ("partner_id", "=", partner.id),
        ], limit=1)
        if not broadcast:
            return json_response({"error": "not_found", "message": "ไม่พบ Broadcast ดังกล่าว"}, status=404)

        payload = self._parse_json_payload()
        if "scheduled_at" not in payload:
            return json_response(
                {
                    "error": "validation_error",
                    "message": "กรุณาระบุ scheduled_at เพื่อเลื่อนเวลาส่ง",
                },
                status=400,
            )
        if broadcast.state != "scheduled":
            return json_response(
                {
                    "error": "conflict",
                    "message": "ไม่สามารถเลื่อนเวลาได้ เพราะ Broadcast นี้ไม่ได้รอส่งแล้ว "
                    f"(สถานะปัจจุบัน: {broadcast.state})",
                },
                status=409,
            )
        try:
            broadcast.action_reschedule(payload.get("scheduled_at"))
        except ValidationError as error:
            request.env.cr.rollback()
            message = str(error)
            status = 409 if "ไม่ได้รอส่ง" in message else 400
            return json_response({"error": "validation_error", "message": message}, status=status)
        return json_response({"broadcast": broadcast.serialize_for_portal()})

    @http.route("/api/portal/broadcasts/<int:broadcast_id>/cancel", type="http", auth="public", methods=["POST"], csrf=False, cors="*")
    def cancel_broadcast(self, broadcast_id, **kwargs):
        portal_user, auth_error = get_portal_admin_from_request()
        if auth_error:
            return auth_error
        partner = portal_user.crm_partner_id.sudo()
        broadcast = request.env["partner.broadcast"].sudo().search([
            ("id", "=", broadcast_id),
            ("partner_id", "=", partner.id),
        ], limit=1)
        if not broadcast:
            return json_response({"error": "not_found", "message": "ไม่พบ Broadcast ดังกล่าว"}, status=404)
        try:
            broadcast.cancel_for_portal()
        except ValidationError as error:
            request.env.cr.rollback()
            return json_response(
                {"error": "conflict", "message": str(error)},
                status=409,
            )
        return json_response({"broadcast": broadcast.serialize_for_portal()})

    # ------------------------------------------------------------------
    # Birthday reward config
    # ------------------------------------------------------------------
    @http.route("/api/portal/birthday-reward", type="http", auth="public", methods=["GET"], csrf=False, cors="*")
    def get_birthday_reward(self, **kwargs):
        portal_user, auth_error = get_portal_admin_from_request()
        if auth_error:
            return auth_error
        partner = portal_user.crm_partner_id.sudo()
        rule = request.env["partner.birthday.reward"].sudo().with_context(active_test=False).search([
            ("partner_id", "=", partner.id),
        ], order="active desc, create_date desc", limit=1)
        return json_response({"birthday_reward": rule.serialize_for_portal() if rule else False})

    @http.route("/api/portal/birthday-reward", type="http", auth="public", methods=["POST"], csrf=False, cors="*")
    def upsert_birthday_reward(self, **kwargs):
        portal_user, auth_error = get_portal_admin_from_request()
        if auth_error:
            return auth_error
        payload = self._parse_json_payload()
        partner = portal_user.crm_partner_id.sudo()

        vals = {field: payload[field] for field in BIRTHDAY_REWARD_FIELDS if field in payload}
        if "active" in vals:
            vals["active"] = bool(vals["active"])
        if vals.get("min_membership_days") not in (None, ""):
            parsed = self._parse_int(vals["min_membership_days"])
            if parsed is None:
                return json_response(
                    {"error": "validation_error", "message": "min_membership_days ต้องเป็นตัวเลข"},
                    status=400,
                )
            vals["min_membership_days"] = parsed
        else:
            vals.pop("min_membership_days", None)

        coupon_id = payload.get("coupon_id")
        if coupon_id is not None:
            coupon = request.env["partner.coupon"].sudo().search([
                ("id", "=", self._parse_int(coupon_id)),
                ("partner_id", "=", partner.id),
            ], limit=1)
            if not coupon:
                return json_response({"error": "coupon_not_found", "message": "ไม่พบคูปองดังกล่าว"}, status=404)
            vals["coupon_id"] = coupon.id

        model = request.env["partner.birthday.reward"].sudo().with_context(active_test=False)
        rule = model.search([("partner_id", "=", partner.id)], order="active desc, create_date desc", limit=1)
        try:
            if rule:
                rule.write(vals)
            else:
                vals["partner_id"] = partner.id
                vals.setdefault("name", "Birthday Reward")
                rule = model.create(vals)
        except ValidationError as error:
            request.env.cr.rollback()
            return json_response({"error": "validation_error", "message": str(error)}, status=400)

        return json_response({"birthday_reward": rule.serialize_for_portal()}, status=201)

    @http.route("/api/portal/birthday-reward/disable", type="http", auth="public", methods=["POST"], csrf=False, cors="*")
    def disable_birthday_reward(self, **kwargs):
        portal_user, auth_error = get_portal_admin_from_request()
        if auth_error:
            return auth_error
        partner = portal_user.crm_partner_id.sudo()
        rule = request.env["partner.birthday.reward"].sudo().search([
            ("partner_id", "=", partner.id),
            ("active", "=", True),
        ], limit=1)
        if rule:
            rule.active = False
        return json_response({"birthday_reward": rule.serialize_for_portal() if rule else False})

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _broadcast_token_gate(self, partner):
        if partner.has_line_channel_access_token():
            return None
        return json_response(
            {
                "error": "line_channel_access_token_required",
                "message": "ยังไม่ได้ตั้งค่า Channel Access Token ของ LINE กรุณาเชื่อมต่อก่อนใช้ Broadcast",
                "can_broadcast": False,
                "has_line_channel_access_token": False,
            },
            status=403,
        )

    def _read_broadcast_image_input(self):
        """Return ``(image_base64_or_bytes, error_response)`` for hero upload.

        Accepts multipart/form-data (``file`` / ``image``) or JSON
        (``image_base64`` / ``image`` data-URI or raw base64).
        """
        files = request.httprequest.files
        if files:
            upload = files.get("file") or files.get("image")
            if not upload:
                return None, json_response(
                    {
                        "error": "invalid_request",
                        "message": "กรุณาแนบไฟล์รูปภาพ (field: file หรือ image)",
                    },
                    status=400,
                )
            raw = upload.read()
            if not raw:
                return None, json_response(
                    {"error": "invalid_request", "message": "ไฟล์รูปภาพว่างเปล่า"},
                    status=400,
                )
            content_type = (getattr(upload, "content_type", None) or "").lower()
            if content_type and content_type not in (
                "image/jpeg",
                "image/jpg",
                "image/png",
                "image/webp",
                "application/octet-stream",
            ):
                return None, json_response(
                    {
                        "error": "validation_error",
                        "message": "รองรับเฉพาะไฟล์ JPEG, PNG หรือ WEBP",
                    },
                    status=400,
                )
            return base64.b64encode(raw), None

        payload = self._parse_json_payload()
        data = payload.get("image_base64") or payload.get("image")
        if not data or not str(data).strip():
            return None, json_response(
                {
                    "error": "invalid_request",
                    "message": "กรุณาส่ง image_base64 หรือแนบไฟล์รูปภาพ (multipart field: file)",
                },
                status=400,
            )
        return data, None

    def _broadcast_vals_from_payload(self, partner, payload, require_name):
        payload = dict(payload or {})
        filters = payload.get("filters") if isinstance(payload.get("filters"), dict) else {}

        # Merge friendly filter aliases into seg_* fields (filters object wins over top-level).
        for alias, field_name in FILTER_ALIAS_MAP.items():
            if alias in filters:
                payload[field_name] = filters[alias]
            elif alias in payload and field_name not in payload:
                payload[field_name] = payload[alias]

        # tier_ids / member_ids aliases
        if "tier_ids" in filters:
            payload["seg_tier_ids"] = filters["tier_ids"]
        elif "tier_ids" in payload and "seg_tier_ids" not in payload:
            payload["seg_tier_ids"] = payload["tier_ids"]

        if "member_ids" in filters:
            payload["member_ids"] = filters["member_ids"]
        if "member_id" in filters and "member_ids" not in payload and "member_ids" not in filters:
            payload["member_ids"] = [filters["member_id"]]
        if "member_id" in payload and "member_ids" not in payload:
            payload["member_ids"] = [payload["member_id"]]

        # Filter currency lives under filters.points_currency_id (not the reward point_currency_id).
        if "points_currency_id" in filters:
            payload["points_filter_currency_id"] = filters["points_currency_id"]
        if "points_filter_currency_id" in filters:
            payload["points_filter_currency_id"] = filters["points_filter_currency_id"]

        vals = {field: payload[field] for field in BROADCAST_CONTENT_FIELDS if field in payload}
        vals.update({field: payload[field] for field in BROADCAST_SEGMENT_FIELDS if field in payload})
        vals["partner_id"] = partner.id

        for bool_field in ("include_coupon", "include_points", "dry_run", "send_line", "require_line_user_id"):
            if bool_field in vals:
                vals[bool_field] = bool(vals[bool_field])

        for int_field in (
            "seg_age_min",
            "seg_age_max",
            "seg_birth_month",
            "seg_inactive_days",
        ):
            if vals.get(int_field) in (None, ""):
                vals.pop(int_field, None)
            elif int_field in vals:
                parsed = self._parse_int(vals[int_field])
                if parsed is None:
                    raise ValidationError(f"{int_field} ต้องเป็นตัวเลข")
                vals[int_field] = parsed

        for float_field in ("point_value", "seg_points_min", "seg_points_max"):
            if vals.get(float_field) in (None, ""):
                vals.pop(float_field, None)
            elif float_field in vals:
                try:
                    vals[float_field] = float(vals[float_field])
                except (TypeError, ValueError) as error:
                    raise ValidationError(f"{float_field} ต้องเป็นตัวเลข") from error

        for dt_field in (
            "seg_signup_from",
            "seg_signup_to",
            "seg_last_active_from",
            "seg_last_active_to",
        ):
            if vals.get(dt_field) in (None, ""):
                vals.pop(dt_field, None)
            elif dt_field in vals:
                parsed_dt = self._parse_datetime(vals[dt_field])
                if parsed_dt is None:
                    raise ValidationError(f"{dt_field} ต้องเป็นวันที่/เวลาที่ถูกต้อง")
                vals[dt_field] = parsed_dt

        points_filter = (
            "seg_points_min" in vals
            or "seg_points_max" in vals
            or "points_filter_currency_id" in payload
            or ("points_currency_id" in filters)
        )

        if require_name and not (vals.get("name") or "").strip():
            raise ValidationError("กรุณาระบุชื่อ Broadcast")

        # Default message_type for portal: bubble builder when bubble config is provided.
        bubble = payload.get("bubble")
        if bubble is not None:
            if not isinstance(bubble, dict):
                raise ValidationError("bubble ต้องเป็น object")
            vals["bubble_config"] = json.dumps(bubble, ensure_ascii=False)
            vals.setdefault("message_type", "bubble")
            if not vals.get("message_text") and bubble.get("alt_text"):
                vals["message_text"] = bubble.get("alt_text")

        message_type = (vals.get("message_type") or payload.get("message_type") or "text").strip()
        if message_type not in ("text", "flex", "bubble"):
            raise ValidationError("message_type ต้องเป็น text, flex หรือ bubble")
        vals["message_type"] = message_type

        if payload.get("coupon_id"):
            coupon = request.env["partner.coupon"].sudo().search([
                ("id", "=", self._parse_int(payload.get("coupon_id"))),
                ("partner_id", "=", partner.id),
            ], limit=1)
            if not coupon:
                raise ValidationError("ไม่พบคูปองดังกล่าว")
            vals["coupon_id"] = coupon.id
            vals.setdefault("include_coupon", True)

        reward = payload.get("reward") if isinstance(payload.get("reward"), dict) else {}
        reward_type = (reward.get("type") or "").strip().lower()
        # Accept both "points" (portal Broadcast) and "point" (member-reward naming).
        if reward_type == "coupon":
            vals["include_coupon"] = True
            vals["include_points"] = False
            coupon_id = reward.get("coupon_id") or payload.get("coupon_id")
            coupon = request.env["partner.coupon"].sudo().search([
                ("id", "=", self._parse_int(coupon_id)),
                ("partner_id", "=", partner.id),
            ], limit=1)
            if not coupon:
                raise ValidationError("ไม่พบคูปองดังกล่าว")
            vals["coupon_id"] = coupon.id
        elif reward_type in ("points", "point"):
            vals["include_points"] = True
            vals["include_coupon"] = False
            vals["point_value"] = float(reward.get("value") or reward.get("point_value") or vals.get("point_value") or 0)
            vals["point_note"] = reward.get("note") or vals.get("point_note") or False
            currency_id = reward.get("currency_id") or payload.get("point_currency_id")
            currency = request.env["crm.partner.currency"].sudo().search([
                ("id", "=", self._parse_int(currency_id)),
                ("partner_id", "=", partner.id),
            ], limit=1)
            if not currency:
                raise ValidationError("ไม่พบสกุลเงินพอยต์ดังกล่าว")
            vals["point_currency_id"] = currency.id

        if payload.get("point_currency_id") and vals.get("include_points"):
            currency = request.env["crm.partner.currency"].sudo().search([
                ("id", "=", self._parse_int(payload.get("point_currency_id"))),
                ("partner_id", "=", partner.id),
            ], limit=1)
            if not currency:
                raise ValidationError("ไม่พบสกุลเงินพอยต์ดังกล่าว")
            vals["point_currency_id"] = currency.id

        if payload.get("points_filter_currency_id"):
            currency = request.env["crm.partner.currency"].sudo().search([
                ("id", "=", self._parse_int(payload.get("points_filter_currency_id"))),
                ("partner_id", "=", partner.id),
            ], limit=1)
            if not currency:
                raise ValidationError("ไม่พบสกุลเงินที่ใช้กรองพอยต์")
            vals["seg_points_currency_id"] = currency.id
            points_filter = True

        tier_ids = payload.get("seg_tier_ids")
        if tier_ids:
            if not isinstance(tier_ids, list):
                raise ValidationError("seg_tier_ids / tier_ids ต้องเป็น array")
            parsed_tier_ids = [self._parse_int(t) for t in tier_ids]
            if any(t is None for t in parsed_tier_ids):
                raise ValidationError("tier_ids ต้องเป็นตัวเลข")
            tiers = request.env["partner.tier"].sudo().search([
                ("id", "in", parsed_tier_ids),
                ("partner_id", "=", partner.id),
            ])
            if len(tiers) != len(set(parsed_tier_ids)):
                raise ValidationError("มี Tier ที่ไม่อยู่ภายใต้ Partner นี้")
            vals["seg_tier_ids"] = [(6, 0, tiers.ids)]

        member_ids = payload.get("member_ids")
        if member_ids is not None:
            if not isinstance(member_ids, list):
                raise ValidationError("member_ids ต้องเป็น array")
            parsed_member_ids = [self._parse_int(m) for m in member_ids]
            if any(m is None for m in parsed_member_ids):
                raise ValidationError("member_ids ต้องเป็นตัวเลข")
            members = request.env["crm.user"].sudo().search([
                ("id", "in", parsed_member_ids),
                ("partner_id", "=", partner.id),
                ("active", "=", True),
            ])
            if len(members) != len(set(parsed_member_ids)):
                raise ValidationError("มีสมาชิกที่ไม่อยู่ภายใต้ Partner นี้หรือไม่ Active")
            vals["seg_member_ids"] = [(6, 0, members.ids)]

        return vals, points_filter

    def _parse_json_payload(self):
        try:
            payload = json.loads(request.httprequest.get_data(as_text=True) or "{}")
        except (TypeError, ValueError):
            payload = {}
        return payload if isinstance(payload, dict) else {}

    def _parse_int(self, value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def _parse_datetime(self, value):
        """Parse portal datetime payloads into naive UTC datetimes, or None if empty."""
        if value in (None, False, ""):
            return None
        if isinstance(value, str) and not value.strip():
            return None
        try:
            parsed = fields.Datetime.to_datetime(value)
        except (TypeError, ValueError) as error:
            raise ValidationError("รูปแบบวันที่/เวลาไม่ถูกต้อง") from error
        return parsed
