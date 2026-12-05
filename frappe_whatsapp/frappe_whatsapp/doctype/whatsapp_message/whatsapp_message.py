# Copyright (c) 2022, Shridhar Patil and contributors
# For license information, please see license.txt
import json
import re
from urllib.parse import urlparse

import frappe
from frappe import _, throw
from frappe.model.document import Document

from frappe_whatsapp import template_vars, transport
from frappe_whatsapp.template_transport import document_source, quick_reply_payloads
from frappe_whatsapp.utils import get_whatsapp_account, format_number

# pages of this site that answer a logged-out visitor with the login page
SIGNED_IN_PATHS = ("/app", "/desk", "/crm", "/printview", "/private/", "/api/")
_URL = re.compile(r"https?://[^\s<>«»\"'()]+")


def wants_link_preview(body):
    """False when every link in `body` is a signed-in page of this site. WhatsApp builds a
    link's preview as a logged-out visitor, so a Desk or Muelle link read «Login»."""
    urls = _URL.findall(body or "")
    if not urls:
        return True
    host = (urlparse(frappe.utils.get_url()).hostname or "").lower()
    for url in urls:
        parts = urlparse(url)
        if (parts.hostname or "").lower() != host:
            return True
        path = parts.path or "/"
        if not any(path == p.rstrip("/") or path.startswith(p.rstrip("/") + "/") for p in SIGNED_IN_PATHS):
            return True
    return False


class WhatsAppMessage(Document):
    def onload(self):
        # The form decides read receipts from this; reading WhatsApp Account
        # from the browser is refused for most staff, a dialog on every open.
        auto = bool(self.whatsapp_account) and frappe.db.get_value(
            "WhatsApp Account", self.whatsapp_account, "allow_auto_read_receipt"
        )
        self.set_onload("auto_read_receipt", 1 if auto else 0)

    def validate(self):
        from frappe_whatsapp.coexistence import reject_external_mutation
        reject_external_mutation(self)
        self.set_whatsapp_account()
        self.stamp_demo_flag()

    def stamp_demo_flag(self):
        """Mark the row when its account is in Demo mode.

        Here rather than in notify() so INBOUND simulated messages are marked
        too — notify() only runs on the outbound path, which would have left
        simulated conversations looking real from the receiving side.

        Set-only, never cleared: if an account is later flipped Demo -> Live,
        messages that never reached Meta must keep saying so. Clearing on
        re-save would launder demo traffic into the real conversation history.
        """
        if transport.is_demo(self.whatsapp_account):
            self.is_demo = 1

    def on_update(self):
        self.update_profile_name()

    def update_profile_name(self):
        number = self.get("from")
        if not number:
            return
        from_number = format_number(number)

        if (
            self.has_value_changed("profile_name")
            and self.profile_name
            and from_number
            and frappe.db.exists("WhatsApp Profiles", {"number": from_number})
        ):
            profile_id = frappe.get_value("WhatsApp Profiles", {"number": from_number}, "name")
            frappe.db.set_value("WhatsApp Profiles", profile_id, "profile_name", self.profile_name)

    def create_whatsapp_profile(self):
        number = format_number(self.get("from") or self.to)
        if not frappe.db.exists("WhatsApp Profiles", {"number": number}):
            frappe.get_doc({
                "doctype": "WhatsApp Profiles",
                "profile_name": self.profile_name,
                "number": number,
                "whatsapp_account": self.whatsapp_account
            }).insert(ignore_permissions=True)

    def set_whatsapp_account(self):
        """Set whatsapp account to default if missing"""
        if not self.whatsapp_account:
            account_type = 'outgoing' if self.type == 'Outgoing' else 'incoming'
            default_whatsapp_account = get_whatsapp_account(account_type=account_type)
            if not default_whatsapp_account:
                throw(_("Please set a default outgoing WhatsApp Account or Select available WhatsApp Account"))
            else:
                self.whatsapp_account = default_whatsapp_account.name

    """Send whats app messages."""
    def before_insert(self):
        """Send message."""
        from frappe_whatsapp.coexistence import reject_external_mutation
        reject_external_mutation(self)
        self.set_whatsapp_account()
        # Route to template path when a template is selected,
        # since message_type is read_only and cannot be set from the UI.
        if self.template:
            self.message_type = "Template"
        self.send_outgoing()
        self.create_whatsapp_profile()

    def after_insert(self):
        """A send deferred to CRM's native outbox is queued once the row has its name.
        A refusal removes the row with everything this insert did, then raises, so
        no caller can keep a queued transcript that nothing will ever send."""
        pending = self.flags.pop("native_transcript", None)
        if not pending:
            return
        account, data, point = pending
        try:
            from crm.api.outbox_bridge import queue_transcript
            queue_transcript(self, frappe.get_doc("WhatsApp Account", account), data)
        except Exception as error:
            try:
                frappe.db.rollback(save_point=point)
            except Exception:
                # A deadlock or lock timeout already ended the transaction and its
                # savepoints; the original error is the one the caller must see.
                pass
            raise error
        frappe.db.release_savepoint(point)

    def _insert_external_projection(self, token):
        """Private exact-document seam: no sends, hooks, profile or CRM routing."""
        from frappe_whatsapp.coexistence import assert_projection_insert
        assert_projection_insert(self, token)
        self.db_insert()

    def before_rename(self, *args, **kwargs):
        from frappe_whatsapp.coexistence import reject_external_mutation
        reject_external_mutation(self)

    def send_outgoing(self):
        """Dispatch an Outgoing message to Meta.

        Called from `before_insert` for first-time sends and from bulk
        retry for re-sending Failed messages. No-op for non-Outgoing docs.
        On non-template sends, raises and sets status to Failed on error;
        on template sends, `send_template` -> `notify` raises on error.
        """
        if self.type != "Outgoing":
            return

        from frappe_whatsapp.coexistence import assert_sendable
        assert_sendable(self)
        self._assert_native_route()
        self._run_send_guards()

        if self.message_type != "Template":
            if self.attach and not self.attach.startswith("http"):
                link = frappe.utils.get_url() + self.attach if self.attach.startswith("/") else frappe.utils.get_url() + "/" + self.attach
            else:
                link = self.attach

            data = {
                "messaging_product": "whatsapp",
                "to": format_number(self.to),
                "type": self.content_type,
            }
            if self.is_reply and self.reply_to_message_id:
                data["context"] = {"message_id": self.reply_to_message_id}
            if self.content_type in ["document", "image", "video"]:
                # SITE-HOSTED media goes up as a Meta media object and is sent
                # by id — Meta's fetchers can't reliably pull our links through
                # Cloudflare (videos were accepted then async-failed with the
                # file itself passing Meta's upload validation, doco
                # 2026-07-11). Oversized media mirrors the phone app: videos
                # >16MB transcode to 720p when ffmpeg exists; still-too-big (or
                # images >5MB) fall back to a document send (100MB cap).
                # External URLs (signed B2 etc.) keep the link path; a public
                # file's upload failure falls back to the old link send. A
                # private file never becomes a link: its send fails instead.
                media_id, sent_as = self._upload_local_media()
                caption = self._caption()
                if media_id:
                    if sent_as != self.content_type:
                        self.content_type = sent_as
                        data["type"] = sent_as
                    payload = {"id": media_id, **caption}
                    if sent_as == "document" and self.attach:
                        payload["filename"] = self._document_filename()
                    data[sent_as] = payload
                elif self._private_attach():
                    frappe.throw(_("No se pudo cargar el archivo privado a WhatsApp. Vuelve a intentar el envío; el archivo sigue guardado."))
                else:
                    data[self.content_type.lower()] = {"link": link, **caption}
            elif self.content_type == "reaction":
                data["reaction"] = {
                    "message_id": self.reply_to_message_id,
                    "emoji": self.message,
                }
            elif self.content_type == "text":
                data["text"] = {"preview_url": wants_link_preview(self.message), "body": self.message}

            elif self.content_type == "audio":
                data["audio"] = {"link": link}

            elif self.content_type == "interactive":
                # Interactive message (buttons or list)
                data["type"] = "interactive"
                buttons_data = json.loads(self.buttons) if isinstance(self.buttons, str) else self.buttons

                if isinstance(buttons_data, list) and len(buttons_data) > 3:
                    # Use list message for more than 3 options (max 10)
                    data["interactive"] = {
                        "type": "list",
                        "body": {"text": self.message},
                        "action": {
                            "button": _("Select Option")[:20],
                            "sections": [{
                                "title": _("Options")[:24],
                                "rows": [
                                    {"id": btn["id"], "title": btn["title"], "description": btn.get("description", "")}
                                    for btn in buttons_data[:10]
                                ]
                            }]
                        }
                    }
                else:
                    # Use button message for 3 or fewer options
                    data["interactive"] = {
                        "type": "button",
                        "body": {"text": self.message},
                        "action": {
                            "buttons": [
                                {
                                    "type": "reply",
                                    "reply": {"id": btn["id"], "title": btn["title"]}
                                }
                                for btn in buttons_data[:3]
                            ]
                        }
                    }

            elif self.content_type == "flow":
                # WhatsApp Flow message
                if not self.flow:
                    frappe.throw(_("WhatsApp Flow is required for flow content type"))

                flow_doc = frappe.get_doc("WhatsApp Flow", self.flow)

                if not flow_doc.flow_id:
                    frappe.throw(_("Flow must be created on WhatsApp before sending"))

                # Determine flow mode - draft flows can be tested with mode: "draft"
                flow_mode = None
                if flow_doc.status != "Published":
                    flow_mode = "draft"
                    frappe.msgprint(_("Sending flow in draft mode (for testing only)"), indicator="orange")

                # Get first screen if not specified
                flow_screen = self.flow_screen
                if not flow_screen and flow_doc.screens:
                    flow_screen = flow_doc.screens[0].screen_id

                data["type"] = "interactive"
                data["interactive"] = {
                    "type": "flow",
                    "body": {"text": self.message or "Please fill out the form"},
                    "action": {
                        "name": "flow",
                        "parameters": {
                            "flow_message_version": "3",
                            "flow_id": flow_doc.flow_id,
                            "flow_cta": self.flow_cta or flow_doc.flow_cta or "Open",
                            "flow_action": "navigate",
                            "flow_action_payload": {
                                "screen": flow_screen
                            }
                        }
                    }
                }

                # Add draft mode for testing unpublished flows
                if flow_mode:
                    data["interactive"]["action"]["parameters"]["mode"] = flow_mode

                # Add flow token - generate one if not provided (required by WhatsApp). It stays on
                # the message: the Flows endpoint answers only tokens this site sent.
                if not self.flow_token:
                    self.flow_token = frappe.generate_hash(length=16)
                data["interactive"]["action"]["parameters"]["flow_token"] = self.flow_token

            try:
                self.notify(data)
                if not self.flags.get("native_deferred"):
                    self.status = "Success"
            except Exception as e:
                if getattr(e, "native_refusal", False):
                    raise  # already says what to do; not a transport failure
                self.status = "Failed"
                frappe.throw(f"Failed to send message {str(e)}")
        elif not self.message_id:
            self.send_template()

    def send_template(self):
        """Send template."""
        template = frappe.get_doc("WhatsApp Templates", self.template)
        data = {
            "messaging_product": "whatsapp",
            "to": format_number(self.to),
            "type": "template",
            "template": {
                "name": template.actual_name or template.template_name,
                "language": {"code": template.language_code},
                "components": [],
            },
        }

        parameters = []
        template_parameters = []
        if template.template and not self.flags.custom_ref_doc:
            # One contract with the manual (wa.me) path: explicit values (body_param,
            # e.g. campaign steps) win and are checked; otherwise the template's
            # mapping is resolved against the reference. A body without {{n}} sends
            # zero parameters. A missing value blocks the send; sample values are
            # never sent. Only a name-only row (no local body) keeps the legacy path.
            if self.body_param:
                result = template_vars.check_values(template.name, json.loads(self.body_param))
            else:
                ref_doc = None
                if self.reference_doctype and self.reference_name:
                    ref_doc = frappe.get_doc(self.reference_doctype, self.reference_name)
                result = template_vars.resolve(template.name, ref_doc)
            if not result.ok:
                frappe.throw(result.reason(), title=_("WhatsApp template not sent"))
            for key in template_vars.numeric_keys(result.values):
                parameters.append({"type": "text", "text": result.values[key]})
                template_parameters.append(result.values[key])
            self.template_parameters = json.dumps(template_parameters)
        elif template.sample_values:
            field_names = template.field_names.split(",") if template.field_names else template.sample_values.split(",")

            if self.body_param is not None:
                params = list(json.loads(self.body_param).values())
                for param in params:
                    parameters.append({"type": "text", "text": param})
                    template_parameters.append(param)
            elif self.flags.custom_ref_doc:
                custom_values = self.flags.custom_ref_doc
                for field_name in field_names:
                    value = custom_values.get(field_name.strip())
                    parameters.append({"type": "text", "text": value})
                    template_parameters.append(value)                    

            else:
                ref_doc = frappe.get_doc(self.reference_doctype, self.reference_name)
                for field_name in field_names:
                    value = ref_doc.get_formatted(field_name.strip())
                    parameters.append({"type": "text", "text": value})
                    template_parameters.append(value)

            self.template_parameters = json.dumps(template_parameters)

        # Always add the body component, even if parameters list is empty
        data["template"]["components"].append({
            "type": "body",
            "parameters": parameters,
        })

        # Validate payload overrides before uploading anything or handing it to CRM.
        has_mpm = False
        catalog_data = None
        if self.product_catalog_json:
            try:
                catalog_data = json.loads(self.product_catalog_json)
                has_mpm = True
            except Exception as e:
                frappe.log_error(f"Failed to parse Product Catalog JSON: {str(e)}", "WhatsApp MPM Error")
        payloads = quick_reply_payloads(self.get("buttons"), template.buttons or [], offset=int(has_mpm))

        if template.header_type == 'DOCUMENT':
            source = document_source(self.attach, self.get("attach_filename"), self.MAX_DOCUMENT_BYTES)
            media_id = None
            if source.local_attach:
                media_id, _sent_as = self._upload_local_media(
                    send_as="document", attach=source.local_attach, mime_type="application/pdf"
                )
            if not media_id and source.private:
                frappe.throw(_("No se pudo cargar el PDF privado a WhatsApp. Vuelve a intentar Enviar; si continúa, adjunta de nuevo el PDF."))
            document = {"id": media_id} if media_id else {"link": source.link}
            document["filename"] = source.filename
            data['template']['components'].append({
                "type": "header",
                "parameters": [{"type": "document", "document": document}],
            })
        elif template.header_type:
            if self.attach:
                if self.attach.startswith("http"):
                    url = f'{self.attach}'
                else:
                    url = f'{frappe.utils.get_url()}{self.attach}'
                if template.header_type == 'IMAGE':
                    data['template']['components'].append({
                        "type": "header",
                        "parameters": [{
                            "type": "image",
                            "image": {
                                "link": url
                            }
                        }]
                    })

            elif template.sample:
                if template.header_type == 'IMAGE':
                    if template.sample.startswith("http"):
                        url = f'{template.sample}'
                    else:
                        url = f'{frappe.utils.get_url()}{template.sample}'
                    data['template']['components'].append({
                        "type": "header",
                        "parameters": [{
                            "type": "image",
                            "image": {
                                "link": url
                            }
                        }]
                    })

        # We check this before standard buttons because MPM is an interactive action
        if has_mpm:
            data['template']['components'].append({
                "type": "button",
                "sub_type": "mpm",
                "index": "0",
                "parameters": [{"type": "action", "action": catalog_data}],
            })

        if template.buttons:
            # Only buttons with *runtime* parameters go into components.
            # Static Call Phone and static Visit Website buttons are applied
            # by Meta from the approved template — sending them here yields
            # "sub_type must be one of {...}" errors since Meta no longer
            # accepts `phone_number`. See issue #188.
            button_parameters = []
            for idx, btn in enumerate(template.buttons):
                # Shift index if MPM was added at index 0
                current_idx = str(idx + 1) if has_mpm else str(idx)

                if btn.button_type == "Quick Reply":
                    button_parameters.append({
                        "type": "button",
                        "sub_type": "quick_reply",
                        "index": current_idx,
                        "parameters": [{"type": "payload", "payload": payloads.get(current_idx, btn.button_label)}]
                    })
                elif btn.button_type == "Visit Website" and btn.url_type == "Dynamic":
                    ref_doc = frappe.get_doc(self.reference_doctype, self.reference_name)
                    url = ref_doc.get_formatted(btn.website_url)
                    button_parameters.append({
                        "type": "button",
                        "sub_type": "url",
                        "index": current_idx,
                        "parameters": [{"type": "text", "text": url}]
                    })

            if button_parameters:
                data['template']['components'].extend(button_parameters)

        self.notify(data)

    def _caption(self):
        """The media message's caption, or none. A send without text stores the
        attachment's own address as its message (CRM composer); that address
        never reaches the customer."""
        text = (self.message or "").strip()
        if not text or text == (self.attach or "").strip():
            return {}
        return {"caption": self.message}

    def _private_attach(self):
        """A site-private file: it may only reach Meta as an uploaded media id."""
        attach = (self.attach or "").strip()
        site_url = frappe.utils.get_url()
        if attach.startswith(site_url):
            attach = attach[len(site_url):]
        return attach.lstrip("/").startswith("private/")

    def _document_filename(self):
        """The name the customer sees: explicit, else the File row's, else the URL's."""
        from pathlib import PurePosixPath
        from urllib.parse import unquote, urlsplit

        explicit = (self.get("attach_filename") or "").strip()
        if explicit and len(explicit) <= 255 and not any(c in explicit for c in "/\\"):
            return explicit
        stored = frappe.db.get_value("File", {"file_url": self.attach}, "file_name")
        return stored or PurePosixPath(unquote(urlsplit(self.attach).path)).name

    # Cloud API hard caps (Meta rejects bigger uploads outright).
    MAX_VIDEO_BYTES = 16 * 1024 * 1024
    MAX_IMAGE_BYTES = 5 * 1024 * 1024
    MAX_DOCUMENT_BYTES = 100 * 1024 * 1024
    # In-request transcode budget: bigger sources would blow the web timeout —
    # they go straight to the document escape hatch.
    TRANSCODE_SOURCE_CAP = 100 * 1024 * 1024
    TRANSCODE_TIMEOUT_SECS = 90

    def _upload_local_media(self, send_as=None, attach=None, mime_type=None):
        """Upload a SITE-HOSTED attachment to Meta's media endpoint.

        Returns (media_id, send_type). send_type may differ from
        self.content_type: oversized media degrades the way the phone app
        does — video >16MB transcodes to 720p H.264 when ffmpeg exists, and
        anything that still exceeds its cap ships as a document (≤100MB).
        (None, content_type) for external URLs (B2 signed links keep the link
        send) and on any failure (caller falls back to the link send). Handles
        public /files, private /private/files, and absolute same-site URLs.
        Optional overrides let a validated PDF template upload as document
        without changing the transcript's content_type or attachment.
        """
        import mimetypes
        import os

        import requests

        send_as = send_as or self.content_type
        original_send_as = send_as
        attach = self.attach if attach is None else attach
        attach = attach or ""
        if not attach:
            return None, send_as
        site_url = frappe.utils.get_url()
        if attach.startswith(site_url):
            attach = attach[len(site_url):]
        if attach.startswith("http"):
            return None, send_as  # genuinely external — keep the link path

        path = self._site_file("/" + attach.lstrip("/"))
        if not path:
            return None, send_as

        mime = mime_type or mimetypes.guess_type(path)[0] or "application/octet-stream"
        cleanup = None
        try:
            send_as, path, mime, cleanup = self._fit_media_to_caps(send_as, path, mime)
            account = frappe.get_doc("WhatsApp Account", self.whatsapp_account)
            token = account.get_password("token")
            with open(path, "rb") as fh:
                r = transport.raw(
                    account,
                    "POST",
                    f"{account.url}/{account.version}/{account.phone_id}/media",
                    headers={"authorization": f"Bearer {token}"},
                    files={"file": (os.path.basename(path), fh, mime)},
                    data={"messaging_product": "whatsapp", "type": mime},
                    timeout=120,
                )
            r.raise_for_status()
            return r.json().get("id"), send_as
        except frappe.ValidationError:
            raise  # over the 100MB document cap — surface it, don't "fall back"
        except Exception:
            # never leak the token (raise_for_status text is ours to control
            # here — the URL carries no token) and never block the send: the
            # caller falls back to the legacy link payload.
            frappe.log_error(
                title="WhatsApp media upload failed — falling back to link send",
                message=frappe.get_traceback(),
            )
            return None, original_send_as
        finally:
            if cleanup and os.path.exists(cleanup):
                os.unlink(cleanup)

    def _fit_media_to_caps(self, send_as, path, mime):
        """Mirror the phone app: compress to fit the cap, document as the
        escape hatch. Returns (send_type, path, mime, temp_to_cleanup)."""
        import os

        size = os.path.getsize(path)
        if send_as == "video" and size > self.MAX_VIDEO_BYTES:
            if size <= self.TRANSCODE_SOURCE_CAP:
                out = self._transcode_720p(path)
                if out and os.path.getsize(out) <= self.MAX_VIDEO_BYTES:
                    return "video", out, "video/mp4", out
                if out:
                    os.unlink(out)  # transcoded but still over the cap
            send_as = "document"
        elif send_as == "image" and size > self.MAX_IMAGE_BYTES:
            send_as = "document"

        if send_as == "document" and size > self.MAX_DOCUMENT_BYTES:
            frappe.throw(
                _("El archivo pesa {0} MB — el máximo de WhatsApp es 100 MB incluso como documento.").format(
                    round(size / (1024 * 1024))
                )
            )
        return send_as, path, mime, None

    # Server-wide (MySQL GET_LOCK is server-scoped, not per-DB): at most ONE
    # transcode per database host at a time, across every tenant — the host's
    # CPU budget, not the site's.
    TRANSCODE_LOCK_KEY = "wa_video_transcode"

    def _transcode_720p(self, path):
        """4K/NVR clip → 720p H.264/AAC mp4 (what the WhatsApp app itself does
        before sending). None when the platform toggle is off, ffmpeg is
        missing, another transcode is running, or the encode fails/times out —
        callers degrade to the document path.

        Platform-gated via site_config `wa_video_transcode` (bench set-config),
        NOT a tenant-editable Single: transcoding burns host CPU, so on the
        SaaS it's a plan feature the platform grants — a tenant must not be
        able to self-enable it (can't-weaken posture, inverted).
        """
        import os
        import shutil
        import subprocess
        import tempfile

        if not frappe.conf.get("wa_video_transcode"):
            return None
        if not shutil.which("ffmpeg"):
            return None
        # dispatch-runner lock idiom: non-blocking; a concurrent send degrades
        # to a document instead of queueing behind another encode.
        locked = frappe.db.sql("SELECT GET_LOCK(%s, 0)", self.TRANSCODE_LOCK_KEY)[0][0]
        if not locked:
            return None
        fd, out = tempfile.mkstemp(suffix=".mp4")
        os.close(fd)
        cmd = [
            "ffmpeg", "-y", "-i", path,
            "-vf", "scale=-2:'min(720,ih)'",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "28",
            # cap encoder threads — x264 grabs every core by default and would
            # starve gunicorn/MariaDB during the encode
            "-threads", "2",
            "-c:a", "aac", "-b:a", "96k",
            "-movflags", "+faststart",
            out,
        ]
        try:
            subprocess.run(
                cmd, check=True, capture_output=True, timeout=self.TRANSCODE_TIMEOUT_SECS
            )
            return out
        except Exception:
            try:
                os.unlink(out)
            except OSError:
                pass
            frappe.log_error(
                title="WhatsApp video transcode failed — degrading to document send",
                message=frappe.get_traceback(),
            )
            return None
        finally:
            frappe.db.sql("SELECT RELEASE_LOCK(%s)", self.TRANSCODE_LOCK_KEY)

    def notify(self, data):
        """Notify."""
        whatsapp_account = frappe.get_doc(
            "WhatsApp Account",
            self.whatsapp_account,
        )
        if self._defer_to_native(whatsapp_account, data):
            return
        self._assert_native_route(deferred=False)
        token = whatsapp_account.get_password("token")

        headers = {
            "authorization": f"Bearer {token}",
            "content-type": "application/json",
        }
        try:
            response = transport.api(
                whatsapp_account,
                "POST",
                f"{whatsapp_account.url}/{whatsapp_account.version}/{whatsapp_account.phone_id}/messages",
                headers=headers,
                data=json.dumps(data),
            )
            self.message_id = response["messages"][0]["id"]
            # is_demo is stamped in validate() for both directions — see
            # stamp_demo_flag(). transport also hands back a wamid.demo-* id.

        except transport.NotConfigured:
            # Fail-closed guard fired BEFORE any HTTP, so there is no
            # integration_request flag for the handler below to read — it would
            # raise AttributeError on None and mask the one actionable message
            # the guard exists to produce. Re-raise it intact.
            raise
        except Exception as e:
            res = frappe.flags.integration_request.json().get("error", {})
            error_message = res.get("Error", res.get("message"))
            frappe.get_doc(
                {
                    "doctype": "WhatsApp Notification Log",
                    "template": "Text Message",
                    "meta_data": frappe.flags.integration_request.json(),
                }
            ).insert(ignore_permissions=True)

            frappe.throw(msg=error_message, title=res.get("error_user_title", "Error"))

    def _run_send_guards(self):
        """The business apps' sender policy at the one pre-effect boundary every
        outgoing send crosses (API insert, CRM composer, templates, bulk retry):
        before any upload, queueing or Meta request. Ordinary chat passes; apps
        decide which documents need which authority."""
        for path in frappe.get_hooks("whatsapp_document_send_guard") or []:
            frappe.get_attr(path)(
                message=self,
                reference_doctype=self.get("reference_doctype"),
                reference_name=self.get("reference_name"),
                template=self.get("template") if self.get("message_type") == "Template" else None,
                attach=self.get("attach"),
                whatsapp_account=self.get("whatsapp_account"),
            )

    def _site_file(self, attach):
        """The confined on-disk path of a site file this sender may read.

        None for a public path that does not exist (legacy link fallback) or a
        non-file URL. A private file needs its exact File row and read permission
        on it (which follows the document it is attached to); a path that leaves
        the site's files directory is refused. Nothing is opened before this.
        """
        from pathlib import Path
        from urllib.parse import unquote, urlsplit

        url = unquote(urlsplit(attach).path)
        if url.startswith("/private/files/"):
            private, prefix = True, "/private/files/"
        elif url.startswith("/files/"):
            private, prefix = False, "/files/"
        else:
            return None
        base = Path(frappe.get_site_path("private" if private else "public", "files")).resolve()
        path = (base / url[len(prefix):]).resolve()
        if not path.is_relative_to(base):
            frappe.throw(_("Ese archivo no es un adjunto del sistema. Adjunta el documento de nuevo."))
        # An alias (./, //, x/.., an encoded separator) is refused, never resolved:
        # the business guard judged the File of the URL as written.
        canonical = prefix + str(path.relative_to(base))
        if canonical != url:
            frappe.throw(
                _("Ese archivo no tiene una dirección válida del sistema. Adjunta el documento de nuevo."),
                frappe.PermissionError,
            )
        if not private:
            return str(path) if path.is_file() else None
        name = frappe.db.get_value("File", {"file_url": canonical, "is_private": 1}, "name")
        if not name or not frappe.has_permission("File", "read", doc=name):
            frappe.throw(
                _("No puedes enviar ese archivo: no existe en el sistema o no tienes acceso al documento al que pertenece."),
                frappe.PermissionError,
            )
        if not path.is_file():
            frappe.throw(_("El archivo ya no está disponible. Adjunta el documento de nuevo."))
        return str(path)

    def _assert_native_route(self, deferred=None):
        """A producer that promised a durable send (`flags.require_native`) never
        falls back to a synchronous legacy POST: before any upload it needs a
        governing native conversation, and at notify time the send must defer."""
        if not self.flags.get("require_native"):
            return
        if deferred is False:
            governed = False
        else:
            governed = "crm" in frappe.get_installed_apps()
            if governed:
                try:
                    from crm.api.outbox_bridge import governing_conversation
                except ImportError:
                    governed = False
                else:
                    account = frappe.get_doc("WhatsApp Account", self.whatsapp_account)
                    governed = bool(governing_conversation(account, format_number(self.to)))
        if not governed:
            frappe.throw(
                _("La conversación de este cliente ya no está conectada a esta cuenta. No se envió nada; vuelve a abrir Enviar para elegir otra opción."),
                title=_("Mensaje no enviado"),
            )

    def _defer_to_native(self, account, data):
        """Hand this send to CRM's native outbox when a native conversation governs
        the recipient; the row stays as the transcript and shows the intent's state.
        Without CRM, or for any other recipient, the send continues unchanged."""
        if "crm" not in frappe.get_installed_apps():
            return False
        try:
            from crm.api.outbox_bridge import governing_conversation, queue_transcript
        except ImportError:
            return False
        if not governing_conversation(account, data.get("to")):
            return False
        self.status, self.message_id, self.failure_reason = "Queued", None, None
        # Delivery receipts match the row by the exact recipient Meta answers for.
        self.to = data.get("to")
        self.flags.native_deferred = True
        if self.is_new():
            point = "native_transcript_" + frappe.generate_hash(length=12)
            frappe.db.savepoint(point)
            self.flags.native_transcript = (account.name, data, point)
        else:
            # A re-send of an existing row requeues its own intent, never a second one.
            from crm.api.outbox_bridge import requeue_transcript
            if not requeue_transcript(self):
                queue_transcript(self, account, data)
        return True

    def format_number(self, number):
        """Format number."""
        if number.startswith("+"):
            number = number[1 : len(number)]

        return number

    @frappe.whitelist()
    def send_read_receipt(self):
        data = {
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": self.message_id
        }

        settings = frappe.get_doc(
            "WhatsApp Account",
            self.whatsapp_account,
        )

        token = settings.get_password("token")

        headers = {
            "authorization": f"Bearer {token}",
            "content-type": "application/json",
        }
        try:
            response = transport.api(
                settings,
                "POST",
                f"{settings.url}/{settings.version}/{settings.phone_id}/messages",
                headers=headers,
                data=json.dumps(data),
            )

            if response.get("success"):
                self.status = "marked as read"
                self.save()
                return response.get("success")

        except transport.NotConfigured:
            # Fail-closed guard fired BEFORE any HTTP, so there is no
            # integration_request flag for the handler below to read — it would
            # raise AttributeError on None and mask the one actionable message
            # the guard exists to produce. Re-raise it intact.
            raise
        except Exception as e:
            res = frappe.flags.integration_request.json().get("error", {})
            error_message = res.get("Error", res.get("message"))
            frappe.log_error("WhatsApp API Error", f"{error_message}\n{res}")


def on_doctype_update():
    frappe.db.add_index("WhatsApp Message", ["reference_doctype", "reference_name"])


@frappe.whitelist()
def send_template(to, reference_doctype, reference_name, template, attach=None,
                  attach_filename=None, buttons=None, whatsapp_account=None):
    """Legacy form entry point; optional transport inputs also support document templates."""
    reference = frappe.get_doc(reference_doctype, reference_name)
    reference.check_permission("read")
    if attach:
        _check_attach_access(attach, reference)
    # Business sender policy runs in send_outgoing for this and every other path.
    doc = frappe.get_doc({
        "doctype": "WhatsApp Message",
        "to": to,
        "type": "Outgoing",
        "message_type": "Template",
        "reference_doctype": reference_doctype,
        "reference_name": reference_name,
        "content_type": "text",
        "template": template,
        "attach": attach,
        "attach_filename": attach_filename,
        "buttons": buttons,
        "whatsapp_account": whatsapp_account,
    })
    doc.save()
    return {"name": doc.name, "status": doc.status}


def _check_attach_access(attach, reference):
    """A caller may only send a site file it can read that belongs to the reference.

    Without this a reference-readable user could name any private file on the
    site (another customer's invoice) and have it uploaded to Meta.
    """
    from urllib.parse import unquote, urlsplit

    site = urlsplit(frappe.utils.get_url())
    parts = urlsplit(attach)
    if parts.scheme and parts.netloc != site.netloc:
        return  # an external link: nothing of ours is uploaded
    path = unquote(parts.path)
    if not (path.startswith("/files/") or path.startswith("/private/files/")):
        return  # signed print endpoints carry their own authorization
    rows = frappe.get_all(
        "File",
        filters={"file_url": path, "attached_to_doctype": reference.doctype, "attached_to_name": reference.name},
        pluck="name",
        limit=1,
    )
    if not rows or not frappe.has_permission("File", "read", doc=rows[0]):
        frappe.throw(
            _("Ese archivo no pertenece a este documento o no puedes leerlo. Adjunta el PDF desde el documento y vuelve a enviar."),
            frappe.PermissionError,
        )
