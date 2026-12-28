"""Create whatsapp template."""

# Copyright (c) 2022, Shridhar Patil and contributors
# For license information, please see license.txt
import json
import frappe
import requests
from frappe import _, throw
from frappe.model.document import Document
from frappe_whatsapp import template_sync, template_vars, transport
from frappe.model.delete_doc import check_if_doc_is_dynamically_linked, check_if_doc_is_linked

from frappe_whatsapp.utils import get_whatsapp_account


def _mime(content) -> str:
    import magic

    return magic.Magic(mime=True).from_buffer(content)


class WhatsAppTemplates(Document):  # nosemgrep: frappe-modifying-but-not-committing-other-method -- get_settings() sets self._token/_url/_version/_business_id/_app_id/_headers as in-memory scratch for the outbound Meta HTTP call; they are not DocType fields and must not be persisted
    """Create whatsapp template."""

    def is_freeform(self) -> bool:
        """doco: a freeform row never touches Meta."""
        if not self.meta.has_field("channel_scope"):
            return False
        return (self.get("channel_scope") or "") == "freeform"

    def validate(self):
        template_vars.apply_default_mapping(self)
        if self.is_freeform():
            # No account, no language round-trip, no Meta update: a freeform body
            # is rendered locally by the composer and tapped by a human.
            if not self.language_code:
                lang_code = frappe.db.get_value("Language", self.language) or "es"
                self.language_code = lang_code.replace("-", "_")
            return
        self.set_whatsapp_account()
        if not self.language_code or self.has_value_changed("language"):
            lang_code = frappe.db.get_value("Language", self.language) or "en"
            self.language_code = lang_code.replace("-", "_")

        if self.header_type in ["IMAGE", "DOCUMENT"] and self.sample:
            self.get_session_id(self.sample)
            self.get_media_id(self.sample)

        if not self.is_new():
            self.update_template()

    def set_whatsapp_account(self):
        """Set whatsapp account to default if missing"""
        if not self.whatsapp_account:
            default_whatsapp_account = get_whatsapp_account()
            if not default_whatsapp_account:
                throw(_("Please set a default outgoing WhatsApp Account or Select available WhatsApp Account"))
            else:
                self.whatsapp_account = default_whatsapp_account.name

    def get_session_id(self, file):
        """Upload media."""
        self.get_settings()

        # Check if it's a remote file, load data accordingly
        if file.startswith(('http://', 'https://')):
            remote_file_data = self._prepare_remote_file(file)
            file_type = remote_file_data['file_type']
            file_length = remote_file_data['file_size']
        else:
            file_content = self._read_local_file(file)
            file_type = _mime(file_content)
            file_length = len(file_content)

        payload = {
            'file_length': file_length,
            'file_type': file_type,
            'messaging_product': 'whatsapp'
        }

        response = transport.api(
            self.whatsapp_account,
            "POST",
            f"{self._url}/{self._version}/{self._app_id}/uploads",
            headers=self._headers,
            data=json.loads(json.dumps(payload))
        )
        self._session_id = response['id']

    def _prepare_remote_file(self, file_url):
        """Download and return remote file content from URL."""
        try:
            response = requests.get(file_url, timeout=30)
            response.raise_for_status()
            
            file_content = response.content
            file_size = len(file_content)
            
            # Get MIME type from Content-Type header or detect from content
            content_type = response.headers.get('Content-Type', '').split(';')[0].strip()
            if content_type:
                file_type = content_type
            else:
                # Fallback to magic detection from content
                file_type = _mime(file_content)
            
            return {
                'file_content': file_content,
                'file_size': file_size,
                'file_type': file_type
            }
        except Exception as e:
            frappe.throw(f"Failed to download file from URL: {str(e)}")

    def get_media_id(self, file):
        self.get_settings()

        headers = {
                "authorization": f"OAuth {self._token}"
            }
        
        # Check if it's a remote file, load data accordingly
        if file.startswith(('http://', 'https://')):
            remote_file_data = self._prepare_remote_file(file)
            file_content = remote_file_data['file_content']
        else:
            file_content = self._read_local_file(file)

        payload = file_content
        response = transport.api(
            self.whatsapp_account,
            "POST",
            f"{self._url}/{self._version}/{self._session_id}",
            headers=headers,
            data=payload
        )

        self._media_id = response['h']

    def _read_local_file(self, file_url):
        # Routed through File so path resolution stays inside Frappe's
        # vetted file handling — never feed a raw URL to open().
        return frappe.get_doc("File", {"file_url": file_url}).get_content()


    def after_insert(self):  # nosemgrep: frappe-modifying-but-not-committing -- self.actual_name/id/status are persisted via self.db_update() after the Meta round-trip; the static check can't trace through the API call
        if self.is_freeform():
            return
        # actual_name / id / status are persisted via self.db_update() below
        # after the Meta round-trip; the static check can't trace that call.
        if self.template_name:
            self.actual_name = self.template_name.lower().replace(" ", "_")  # nosemgrep: frappe-modifying-but-not-committing

        self.get_settings()
        data = {
            "name": self.actual_name,
            "language": self.language_code,
            "category": self.category,
            "components": self.components(),
        }

        try:
            response = transport.api(
                self.whatsapp_account,
                "POST",
                f"{self._url}/{self._version}/{self._business_id}/message_templates",
                headers=self._headers,
                data=json.dumps(data),
            )
            self.id = response["id"]  # nosemgrep: frappe-modifying-but-not-committing
            self.status = response["status"]  # nosemgrep: frappe-modifying-but-not-committing
            self.status_changed_on = frappe.utils.now_datetime()  # nosemgrep: frappe-modifying-but-not-committing
            self.db_update()
        except transport.NotConfigured:
            # Fail-closed guard fired BEFORE any HTTP, so there is no
            # integration_request flag for the handler below to read — it would
            # raise AttributeError on None and mask the one actionable message
            # the guard exists to produce. Re-raise it intact.
            raise
        except Exception as e:
            res = transport.provider_error()
            error_message = res.get("error_user_msg", res.get("message")) or str(e)
            frappe.throw(
                msg=error_message,
                title=res.get("error_user_title", "Error"),
            )

    def components(self) -> list[dict]:
        """The template as Meta reads it."""
        if self.category == "AUTHENTICATION":
            # Meta writes a code's words itself, in the template's language
            return [
                {"type": "BODY", "add_security_recommendation": True},
                {"type": "BUTTONS", "buttons": [{"type": "OTP", "otp_type": "COPY_CODE"}]},
            ]
        body = {"type": "BODY", "text": self.template}
        if values := template_vars.samples(self.sample_values):
            body["example"] = {"body_text": [values]}
        out = [body]
        if self.header_type:
            out.append(self.get_header())
        if self.footer:
            out.append({"type": "FOOTER", "text": self.footer})
        if self.buttons:
            out.append({"type": "BUTTONS", "buttons": [self._button(btn) for btn in self.buttons]})
        return out

    @staticmethod
    def _button(btn) -> dict:
        b = {"type": btn.button_type, "text": btn.button_label}
        if btn.button_type == "Visit Website":
            b["type"] = "URL"
            b["url"] = btn.website_url
            if btn.url_type == "Dynamic" and btn.example_url:
                b["example"] = btn.example_url.split(",")
        elif btn.button_type == "Call Phone":
            b["type"] = "PHONE_NUMBER"
            b["phone_number"] = btn.phone_number
        elif btn.button_type == "Quick Reply":
            b["type"] = "QUICK_REPLY"
        elif btn.button_type == "Multi-Product Message":
            b["type"] = "MPM"
        elif btn.button_type == "Catalog":
            b["type"] = "CATALOG"
        return b

    def update_template(self):
        """Update template to meta."""
        if self.is_freeform():
            return
        self.get_settings()
        data = {"components": self.components()}

        try:
            # post template to meta for update
            transport.api(
                self.whatsapp_account,
                "POST",
                f"{self._url}/{self._version}/{self.id}",
                headers=self._headers,
                data=json.dumps(data),
            )
        except Exception as e:
            raise e
            # res = frappe.flags.integration_request.json()['error']
            # frappe.throw(
            #     msg=res.get('error_user_msg', res.get("message")),
            #     title=res.get("error_user_title", "Error"),
            # )

    def get_settings(self):
        """Get whatsapp settings."""
        # Underscore-prefixed attributes below are in-memory scratch for the
        # outbound HTTP call — they are not DocType fields and must not be
        # persisted. Semgrep's static check can't tell the difference.
        settings = frappe.get_doc("WhatsApp Account", self.whatsapp_account)
        self._token = settings.get_password("token")  # nosemgrep: frappe-modifying-but-not-committing-other-method
        self._url = settings.url  # nosemgrep: frappe-modifying-but-not-committing-other-method
        self._version = settings.version  # nosemgrep: frappe-modifying-but-not-committing-other-method
        self._business_id = settings.business_id  # nosemgrep: frappe-modifying-but-not-committing-other-method
        self._app_id = settings.app_id  # nosemgrep: frappe-modifying-but-not-committing-other-method

        self._headers = {  # nosemgrep: frappe-modifying-but-not-committing-other-method
            "authorization": f"Bearer {self._token}",
            "content-type": "application/json",
        }

    def on_trash(self):
        if self.is_freeform():
            return
        if not self.flags.force_delete:
            # Meta cannot give a template back, so what still points at it is asked before, not after
            check_if_doc_is_linked(self)
            check_if_doc_is_dynamically_linked(self)
        if self.status == template_sync.MISSING:
            return
        self.get_settings()
        url = f"{self._url}/{self._version}/{self._business_id}/message_templates?name={self.actual_name}"
        if self.id:
            # by its name alone Meta deletes every language of it
            url += f"&hsm_id={self.id}"
        try:
            transport.api(self.whatsapp_account, "DELETE", url, headers=self._headers)
        except transport.NotConfigured:
            # Fail-closed guard fired BEFORE any HTTP, so there is no
            # integration_request flag for the handler below to read — it would
            # raise AttributeError on None and mask the one actionable message
            # the guard exists to produce. Re-raise it intact.
            raise
        except Exception as e:
            res = transport.provider_error()
            if res.get("error_user_title") == "Message Template Not Found":
                frappe.msgprint(
                    "Deleted locally", res.get("error_user_title", "Error"), alert=True
                )
            else:
                frappe.throw(
                    msg=res.get("error_user_msg") or str(e),
                    title=res.get("error_user_title", "Error"),
                )

    def get_header(self):
        """Get header format."""
        header = {"type": "header", "format": self.header_type}
        if self.header_type == "TEXT":
            header["text"] = self.header
            if self.sample:
                samples = self.sample.split(", ")
                header.update({"example": {"header_text": samples}})
        else:
            if not getattr(self, "_media_id", None):
                throw(_("A template with a {0} header needs an example file.").format(self.header_type.lower()))
            header.update({"example": {"header_handle": [self._media_id]}})

        return header

@frappe.whitelist(methods=["POST"])
def fetch():
    """Read the templates of every connected account from Meta."""
    frappe.has_permission("WhatsApp Templates", "write", throw=True)
    report = template_sync.sync()
    if report["failed"]:
        lines = "<br>".join(f"{frappe.utils.escape_html(a)}: {frappe.utils.escape_html(why)}" for a, why in report["failed"].items())
        if not report["read"]:
            frappe.throw(lines, title=_("WhatsApp did not answer"))
        return _("Templates read from Meta, except for these accounts:") + "<br>" + lines
    return "Successfully fetched templates from meta"


def upsert_doc_without_hooks(doc, child_dt, child_field):
    """Insert or update a parent document and its children without hooks."""
    if frappe.db.exists(doc.doctype, doc.name):
        doc.db_update()
        frappe.db.delete(child_dt, {"parent": doc.name, "parenttype": doc.doctype})
    else:
        doc.db_insert()
    for d in doc.get(child_field):
        d.parent = doc.name
        d.parenttype = doc.doctype
        d.parentfield = child_field
        d.db_insert()
