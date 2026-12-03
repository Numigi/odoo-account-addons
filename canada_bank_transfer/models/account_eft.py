# © 2017 Savoir-faire Linux
# © 2019 Numigi
# License LGPL-3.0 or later (http://www.gnu.org/licenses/lgpl).

import base64
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError
from ..generate_eft import generate_eft
from ..payment_validation import (
    check_account_number_between_7_and_12_digits,
    check_all_payments_have_same_journal,
    check_bank_account_is_selected_on_payments,
    check_bank_is_selected_on_bank_accounts,
    check_institution_number_is_set_on_banks,
    check_payment_is_not_sent,
    check_payment_method_is_eft,
    check_payment_state_is_posted,
    check_transit_number_is_set_on_bank_accounts,
)


class EFT(models.Model):

    _name = "account.eft"
    _description = "EFT"
    _inherit = "mail.thread"
    _order = "name desc"

    name = fields.Char("Name", compute="_compute_name", store=True, copy=False)
    sequence = fields.Integer(tracking=True, copy=False)

    payment_date = fields.Date(
        "Payment Date",
        required=True,
        default=fields.Date.context_today,
        tracking=True,
    )

    filename = fields.Char("File Name", readonly=True, copy=False)

    content = fields.Text(copy=False)
    content_binary = fields.Binary("File", readonly=True, copy=False)

    payment_ids = fields.Many2many(
        comodel_name="account.payment",
        relation="account_eft_payment_rel",
        column1="eft_id",
        column2="payment_id",
        string="Payments",
        tracking=True,
        copy=False,
    )

    failed_payment_ids = fields.Many2many(
        comodel_name="account.payment",
        relation="account_eft_failed_payment_rel",
        column1="eft_id",
        column2="payment_id",
        string="Failed Payments",
        tracking=True,
        copy=False,
    )

    total = fields.Monetary("Total", compute="_compute_total")

    journal_id = fields.Many2one(
        "account.journal", "Journal", required=True, tracking=True
    )
    currency_id = fields.Many2one(
        "res.currency", "Currency", compute="_compute_currency_id"
    )

    state = fields.Selection(
        [
            ("draft", "Draft"),
            ("ready", "Ready"),
            ("approved", "Approved"),
            ("done", "Done"),
            ("cancelled", "Cancelled"),
        ],
        readonly=True,
        default="draft",
        required=True,
        tracking=True,
        copy=False,
    )

    payment_notices_sent = fields.Boolean(copy=False)

    deposit_account_move_id = fields.Many2one(
        "account.move", string="Deposit Account Move", readonly=1
    )
    use_transit_account = fields.Boolean(
        string="Use a transit Account", related="journal_id.use_transit_account"
    )

    def _compute_name(self):
        for eft in self:
            eft.name = "EFT{0:0>4}".format(eft.id) if eft.id else _("New EFT")

    @api.depends("payment_ids")
    def _compute_total(self):
        for eft in self:
            eft.total = sum(eft.payment_ids.mapped("amount"))

    @api.depends("payment_ids")
    def _compute_journal_id(self):
        for eft in self:
            eft.journal_id = eft.payment_ids[0].journal_id if eft.payment_ids else None

    @api.depends("journal_id")
    def _compute_currency_id(self):
        for eft in self:
            eft.currency_id = (
                eft.journal_id.currency_id or eft.journal_id.company_id.currency_id
            )

    def _get_next_eft_sequence(self):
        sequence = self.journal_id.eft_sequence_id
        number = (
            sequence._next()
            if sequence
            else self.env["ir.sequence"].next_by_code("EFT")
        )
        if not number.isdigit():
            raise ValidationError(
                _(
                    "The sequence number of an EFT must strictly be an integer. "
                    "Got {value}."
                ).format(value=number)
            )
        return int(number)

    @api.onchange("payment_ids")
    def _onchange_payment_ids_assign_bank(self):
        """
        Dynamically assign the bank account in the UI when payments are added.

        This provides immediate visual feedback to the user before saving.
        Note: We modify the records in the NewId cache directly for the UI.
        The actual database write is secured by the create/write methods
        to ensure the skip_account_move_synchronization context is applied.
        """
        for payment in self.payment_ids:
            if not payment.partner_bank_id:
                partner_banks = payment.partner_id.bank_ids
                if len(partner_banks) == 1:
                    payment.partner_bank_id = partner_banks

    def _extract_and_apply_payment_partner_bank(self, vals):
        """Apply partner_bank_id updates from payment_ids ORM commands safely.

        In Odoo 14, editing `partner_bank_id` inline on `payment_ids` sends
        `(1, payment_id, {'partner_bank_id': bank_id})` commands. Without
        `skip_account_move_synchronization=True`, `account.payment.write()`
        calls `_synchronize_to_moves()`, which attempts to delete and recreate
        move lines when `writeoff_lines` (cash discount / write-off) exist on
        a posted payment, raising a UserError.
        """
        if "payment_ids" not in vals or not vals["payment_ids"]:
            return vals

        vals = dict(vals)
        cleaned_commands = []
        payments_Model = self.env["account.payment"].with_context(
            skip_account_move_synchronization=True
        )

        for command in vals["payment_ids"]:
            if (
                isinstance(command, (list, tuple))
                and len(command) == 3
                and command[0] == 1
                and isinstance(command[2], dict)
                and "partner_bank_id" in command[2]
            ):
                payment_id = command[1]
                subvals = dict(command[2])
                bank_id = subvals.pop("partner_bank_id")
                payments_Model.browse(payment_id).write(
                    {"partner_bank_id": bank_id}
                )
                # Keep the (1, id, subvals) command only if other fields were edited
                if subvals:
                    cleaned_commands.append((1, payment_id, subvals))
            else:
                cleaned_commands.append(command)

        vals["payment_ids"] = cleaned_commands
        return vals

    @api.model
    def create(self, vals):
        vals = self._extract_and_apply_payment_partner_bank(vals)
        eft = super().create(vals)
        eft._compute_name()
        if eft.payment_ids:
            auto_assign_bank_account_to_payments(eft.payment_ids)
        return eft

    def write(self, vals):
        """
        Override write to handle new payments linked manually after creation
        and inline partner_bank_id updates on posted payments with write-offs.
        """
        has_payment_ids = "payment_ids" in vals
        vals = self._extract_and_apply_payment_partner_bank(vals)
        res = super().write(vals)
        if has_payment_ids:
            for eft in self:
                if eft.payment_ids:
                    auto_assign_bank_account_to_payments(eft.payment_ids)
        return res

    def unlink(self):
        validated_eft = self.filtered(lambda r: r.state != "draft")
        if validated_eft:
            raise ValidationError(
                _("You may not delete an EFT that is not draft.")
            )
        return super().unlink()

    def action_draft(self):
        if self.deposit_account_move_id:
            self.deposit_account_move_id.button_cancel()
            self.deposit_account_move_id.unlink()
        self.write({"state": "draft"})

    def _check_payment_and_bank_accounts(self):
        check_payment_method_is_eft(self.payment_ids, self._context)
        check_payment_state_is_posted(self.payment_ids, self._context)
        check_payment_is_not_sent(self.payment_ids, self._context)
        check_bank_account_is_selected_on_payments(
            self.payment_ids, self._context
        )
        check_bank_is_selected_on_bank_accounts(
            self.payment_ids, self._context
        )
        check_transit_number_is_set_on_bank_accounts(
            self.payment_ids, self._context
        )
        check_institution_number_is_set_on_banks(
            self.payment_ids, self._context
        )
        check_account_number_between_7_and_12_digits(
            self.payment_ids, self._context
        )

    def validate_payments(self):
        self._check_payment_and_bank_accounts()
        self.write({"state": "ready"})

    def action_approve(self):
        self.write({"state": "approved"})

    def action_cancel(self):
        for rec in self:
            if rec.state == "done":
                rec.payment_ids.write({"state": "posted"})
        self.write({"state": "cancelled"})

    def action_done(self):
        wizard = self.env["account.eft.confirmation.wizard"].create(
            {
                "eft_id": self.id,
            }
        )
        for payment in self.payment_ids:
            wizard.line_ids |= self.env[
                "account.eft.confirmation.line"
            ].create(
                {
                    "payment_id": payment.id,
                }
            )

        res = wizard.get_formview_action()
        res["target"] = "new"
        return res

    @api.model
    def create_eft_from_payments(self, payments):
        check_payment_method_is_eft(payments, self._context)
        check_all_payments_have_same_journal(payments, self._context)
        check_payment_state_is_posted(payments, self._context)
        check_payment_is_not_sent(payments, self._context)
        eft = self.create(
            {
                "state": "draft",
                "journal_id": payments[0].journal_id.id,
                "payment_ids": [(6, 0, payments.ids)],
            }
        )
        return {
            "type": "ir.actions.act_window",
            "res_model": "account.eft",
            "view_mode": "form",
            "target": "current",
            "res_id": eft.id,
        }

    def generate_eft_file(self):
        self._check_payment_and_bank_accounts()

        if not self.sequence:
            self.sequence = self._get_next_eft_sequence()

        content = generate_eft(
            self.journal_id, self.payment_ids, self.sequence
        )
        self.write(
            {
                "filename": "{}-{}.txt".format(self.name, self.sequence),
                "content": content,
                "content_binary": base64.encodestring(content.encode("utf-8")),
            }
        )
        return True

    def open_payment_notice_wizard(self):
        """Open the payment notice wizard.

        This wizard sends a notice to each payment recipient.

        Technical Note
        --------------
        The context variable {'active_id': False} is important.
        Otherwise, the ID of the EFT is passed to the wizard and causes an
        error related to multi-company rules of account.payment.
        """
        self.ensure_one()
        template = self.env.ref(
            "canada_bank_transfer.payment_notice_email_template"
        )
        return {
            "type": "ir.actions.act_window",
            "res_model": "mail.compose.message",
            "view_type": "form",
            "view_mode": "form",
            "target": "new",
            "context": {
                "active_model": "account.payment",
                "active_ids": self.payment_ids.ids,
                "active_id": False,  # See technical note in docstring
                "default_composition_mode": "mass_mail",
                "default_template_id": template.id,
                "default_use_template": True,
                "default_is_eft_payment_notice": True,
                "default_eft_id": self.id,
            },
        }


def auto_assign_bank_account_to_payments(payments):
    """Automatically assign a bank account to the given payments.

    If the partner on the payment has one bank account, then
    assign that account.

    Otherwise, do nothing. We let the user decide what destination
    bank account to use.
    """
    unassigned_payments = payments.filtered(lambda p: not p.partner_bank_id)

    for payment in unassigned_payments:
        partner_account = payment.partner_id.bank_ids
        if len(partner_account) == 1:
            payment.with_context(
                skip_account_move_synchronization=True
            ).partner_bank_id = partner_account
