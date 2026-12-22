# Copyright 2019 ACSONE SA/NV
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

import base64
import json
import operator

from dateutil.relativedelta import relativedelta
from markupsafe import Markup

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.http import request
from odoo.tools import osutil
from odoo.tools.constants import PREFETCH_MAX
from odoo.tools.misc import format_date, split_every

from odoo.addons.web.controllers.export import CSVExport, ExcelExport


class DelayExport(models.Model):
    _name = "delay.export"
    _inherit = ["mail.thread"]
    _description = "Asynchronous Export"
    _rec_name = "model_description"

    user_ids = fields.Many2many("res.users", string="Users", index=True)
    model_description = fields.Char()
    url = fields.Char()
    expiration_date = fields.Date()

    @api.model
    def delay_export(self, data):
        """Delay the export, called from js"""
        params = json.loads(data.get("data"))
        if not self.env.user.email:
            raise UserError(self.env._("You must set an email address to your user."))
        # The file goes to the user who exports: recipients sent by the client
        # would let anyone send a download link to other users.
        params["user_ids"] = self.env.user.ids
        self.with_delay().export(params)

    @api.model
    def _get_file_content(self, params):
        export_format = params.get("format")

        items = operator.itemgetter(
            "model", "fields", "ids", "domain", "import_compat", "context", "user_ids"
        )(params)
        (model_name, fields_name, ids, domain, import_compat, context, user_ids) = items

        model = self.env[model_name].with_context(
            import_compat=import_compat, **context
        )
        records = model.browse(ids) if ids else model.search(domain)

        if not model._is_an_ordinary_table():
            fields_name = [field for field in fields_name if field["name"] != "id"]

        field_names = [f["name"] for f in fields_name]
        # Export in batches and empty the whole cache after each one: computed
        # fields (e.g. stock valuation) load related records that would
        # otherwise stay in the cache until the end of a large export.
        import_data = []
        for batch in split_every(PREFETCH_MAX, records.ids, model.browse):
            import_data.extend(batch.export_data(field_names).get("datas", []))
            self.env.invalidate_all()

        if import_compat:
            columns_headers = field_names
        else:
            columns_headers = [val["label"].strip() for val in fields_name]

        if export_format == "csv":
            csv = CSVExport()
            return csv.from_data(field_names, columns_headers, import_data).encode(
                "utf-8"
            )
        else:
            xls = ExcelExport()
            return xls.from_data(fields_name, columns_headers, import_data)

    @api.private
    @api.model
    def export(self, params):
        """Delayed export of a file sent by email

        The ``params`` is a dict of parameters, contains:

        * format: csv/excel
        * model: model to export
        * fields: list of fields to export, a list of dict:
          [{'label': '', 'name': ''}]
        * ids: list of ids to export
        * domain: domain for the export
        * context: context for the export (language, ...)
        * import_compat: if the export is export/import compatible (boolean)
        * user_ids: optional list of user ids who receive the file
        """

        # `ExportXlsxWriter` gets the environment from `request.env`
        if request:
            request.update_env(user=self.env.user)
        content = self._get_file_content(params)

        items = operator.itemgetter("model", "context", "format", "user_ids")(params)
        model_name, context, export_format, user_ids = items
        users = self.env["res.users"].browse(user_ids)

        export_record = (
            self.sudo()
            .with_context(mail_create_nolog=True, mail_create_nosubscribe=True)
            .create({"user_ids": [(6, 0, users.ids)]})
        )

        # Same file name and model description as the standard export
        model_description = self.env["ir.model"]._get(model_name).name
        name = osutil.clean_filename(
            f"{model_description} ({model_name}).{export_format}"
        )
        attachment = (
            self.env["ir.attachment"]
            .sudo()
            .create(
                {
                    "name": name,
                    "datas": base64.b64encode(content),
                    "type": "binary",
                    "res_model": self._name,
                    "res_id": export_record.id,
                }
            )
        )

        url = "{}/web/content/{}?download=true".format(
            self.env["ir.config_parameter"].sudo().get_param("web.base.url"),
            attachment.id,
        )

        if any(user.has_group("base.group_portal") for user in users):
            attachment.generate_access_token()
            url += f"&access_token={attachment.access_token}"

        time_to_live = (
            self.env["ir.config_parameter"].sudo().get_param("attachment.ttl", 7)
        )
        date_today = fields.Date.today()
        expiration_date = fields.Date.to_string(
            date_today + relativedelta(days=+int(time_to_live))
        )

        odoo_bot = self.sudo().env.ref("base.partner_root")
        email_from = odoo_bot.email
        export_record.write(
            {
                "url": url,
                "expiration_date": expiration_date,
                "model_description": model_description,
            }
        )

        self.env.ref("base_export_async.delay_export_mail_template").send_mail(
            export_record.id,
            email_values={
                "email_from": email_from,
                "reply_to": email_from,
                "recipient_ids": [(6, 0, users.mapped("partner_id").ids)],
            },
        )
        export_record._notify_export_ready(
            attachment, users.filtered(lambda u: not u.share)
        )

    def _notify_export_ready(self, attachment, users):
        """Notify internal users in their Discuss inbox that the file is ready"""
        self.ensure_one()
        if not users:
            return
        link = Markup('<a href="%s" target="_blank">%s</a>') % (
            self.url,
            attachment.name,
        )
        body = Markup("<p>%s %s</p><p>%s</p>") % (
            self.env._("Your export of %s is ready:", self.model_description),
            link,
            self.env._(
                "It will be automatically deleted on %s.",
                format_date(self.env, self.expiration_date),
            ),
        )
        self.message_notify(
            partner_ids=users.partner_id.ids,
            author_id=self.env.ref("base.partner_root").id,
            subject=self.env._("Export %s", self.model_description),
            body=body,
        )

    def _notify_get_recipients(self, message, msg_vals=False, **kwargs):
        # The file is also sent by email with the mail template: notify internal
        # users in their inbox even when they handle notifications by email.
        recipients = super()._notify_get_recipients(
            message, msg_vals=msg_vals, **kwargs
        )
        for recipient in recipients:
            if (
                recipient["notif"] == "email"
                and recipient["uid"]
                and not recipient["ushare"]
            ):
                recipient["notif"] = "inbox"
        return recipients

    @api.model
    def cron_delete(self):
        time_to_live = (
            self.env["ir.config_parameter"].sudo().get_param("attachment.ttl", 7)
        )
        date_today = fields.Date.today()
        date_to_delete = date_today + relativedelta(days=-int(time_to_live))
        self.search([("create_date", "<=", date_to_delete)]).unlink()
