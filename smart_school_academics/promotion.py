from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from .timetable import ref, lock_year


class Promotion(models.Model):
    _name = "school.promotion.batch"
    _inherit = "school.owned"
    _description = "End-of-year promotion batch"
    _rec_name = "section_id"

    section_id = ref("section", string="Source class")
    target_id = ref("section", required=False, string="Default next class")
    exam_id = ref("exam", required=False, string="Published final exam")
    line_ids = fields.One2many("school.promotion.line", "batch_id")
    state = fields.Selection([("draft", "Preview"), ("done", "Confirmed")],
                             default="draft", readonly=True, required=True)
    confirmed_by = fields.Many2one("res.users", readonly=True)
    confirmed_at = fields.Datetime(readonly=True)

    @api.model_create_multi
    def create(self, vals_list):
        batches = super().create([dict(v, line_ids=[], state="draft", confirmed_by=False, confirmed_at=False)
                                  for v in vals_list])
        for r in batches:
            r._preview()
            for e in r._sources():
                self.env["school.promotion.line"].sudo()._issue(
                    batch_id=r.id, source_id=e.id, target_id=r.target_id.id, decision="promote")
        return batches

    def write(self, vals):
        self._preview()
        if set(vals) - {"line_ids"}:
            raise UserError(self.env._("Use a new batch to change the source or exam."))
        return super().write(vals)

    def _sources(self):
        entries = self.env["school.enrollment"].search([
            ("section_id", "=", self.section_id.id), ("state", "=", "active")])
        if not entries:
            raise UserError(self.env._("No active enrollments are available in this section."))
        return entries

    def _preview(self):
        self.ensure_one()
        self.check_access("write")
        if self.company_id != self.env.company or self.state != "draft":
            raise UserError(self.env._("Choose a preview in the active company."))
        lock_year(self.section_id.year_id)
        if self.exam_id and (
            self.exam_id.is_quiz or self.exam_id.section_id != self.section_id or self.exam_id.state != "published"
            or self.env["school.exam"].search_count([("replaces_id", "=", self.exam_id.id), ("state", "=", "published")])
        ):
            raise UserError(self.env._("Select the current published final exam for the source section."))

    def action_confirm(self):
        self.ensure_one()
        self._role("principal")
        self._serialize()
        if self.state == "done":
            return True
        self._preview()
        if set(self.line_ids.source_id.ids) != set(self._sources().ids):
            raise UserError(self.env._("Class enrollment changed. Prepare a fresh preview."))
        with self.env.cr.savepoint():
            for line in self.line_ids.sorted("id"):
                line._confirm()
            super().write({"state": "done", "confirmed_by": self.env.uid, "confirmed_at": fields.Datetime.now()})
        return True


class PromotionLine(models.Model):
    _name = "school.promotion.line"
    _inherit = "school.issued"
    _description = "Student progression decision"
    _rec_name = "source_id"

    batch_id = ref("promotion.batch", readonly=True)
    source_id = ref("enrollment", readonly=True)
    next_id = ref("enrollment", required=False, readonly=True)
    decision = fields.Selection([("promote", "Promote"), ("repeat", "Repeat"), ("graduate", "Graduate")],
                                required=True)
    target_id = ref("section", required=False, string="New class")
    roll_no = fields.Integer(string="New roll (0 auto)")
    reason = fields.Char(string="Reason or exception")
    eligibility = fields.Char(compute="_status")
    dues = fields.Char(compute="_status", string="Outstanding before promotion")
    available = fields.Integer(related="target_id.seats_available")
    confirmed_dues = fields.Char(readonly=True)
    _once = models.Constraint("UNIQUE(batch_id,source_id)", "Pupil already in preview.")

    def _dues(self):
        return self.env._("Fee module unavailable")

    def _result(self):
        return self.env["school.result"].search([
            ("enrollment_id", "=", self.source_id.id), ("exam_id", "=", self.batch_id.exam_id.id)], limit=1)

    def _status(self):
        for r in self:
            result = r._result()
            r.eligibility = (self.env._("Pass") if result.outcome == "pass" else
                             self.env._("Fail") if result else self.env._("No final result"))
            r.dues = r.confirmed_dues or r._dues()

    def write(self, vals):
        self.check_access("write")
        if set(vals) - {"decision", "target_id", "reason", "roll_no"}:
            raise AccessError(self.env._("Only the decision, class, roll and reason can be changed."))
        for batch in self.batch_id:
            batch._preview()
        return self._revise(**vals)

    def _confirm(self):
        src, target = self.source_id, self.target_id
        reason = (self.reason or "").strip()
        if self.decision != "promote" or self._result().outcome != "pass":
            if not reason:
                raise UserError(self.env._("Give a reason for repeat, graduation or a promotion without a pass."))
        if self.decision == "graduate":
            if target or self.roll_no:
                raise ValidationError(self.env._("Clear the class and roll for graduation."))
        else:
            expected = src.grade_id if self.decision == "repeat" else src.grade_id.next_grade_id
            if (not target or target.grade_id != expected
                    or target.year_id.date_start <= src.year_id.date_end):
                raise ValidationError(self.env._("Choose the correct grade in a later year."))
            lock_year(target.year_id)
            target._serialize()
        src.student_id._serialize()
        src._serialize()
        if src.state != "active" or src.section_id != self.batch_id.section_id:
            raise UserError(self.env._("Source enrollment has changed."))
        dues = self._dues()
        successor = self.env["school.enrollment"]
        if target:
            start = target.year_id.date_start
            roll = target._allocate(start, self.roll_no)
            if not roll:
                raise UserError(self.env._("The target class is full."))
            # A renewal has a separate traceable application. This is an internal
            # progression, so it never claims to have checked a fresh set of files.
            app = self.env["school.application"].sudo().with_context(
                {}, allowed_company_ids=[src.company_id.id]).create({
                    "applicant_name": src.student_id.name, "birth_date": src.student_id.birth_date,
                    "existing_student_id": src.student_id.id, "target_section_id": target.id,
                    "start_date": start, "requested_roll": roll,
                    "guardian_partner_id": src.application_id.guardian_partner_id.id,
                    "billing_partner_id": src.billing_partner_id.id,
                })
            successor = self.env["school.enrollment"].sudo()._issue(
                student_id=src.student_id.id, previous_id=src.id, application_id=app.id,
                year_id=target.year_id.id, grade_id=target.grade_id.id, billing_partner_id=src.billing_partner_id.id)
            self.env["school.placement"].sudo()._issue(
                enrollment_id=successor.id, section_id=target.id, roll_no=roll,
                date_from=start, date_to=target.year_id.date_end)
            app._move("enrolled", reason=self.env._("Internal progression from %s", src.year_id.name),
                      enrollment_id=successor.id, approved_by=self.env.uid)
        src.sudo()._revise(state="completed")
        self.env["school.decision"].sudo()._issue(
            application_id=src.application_id.id, enrollment_id=src.id, action=self.decision,
            reason=reason or self.env._("Passed final exam"), actor_id=self.env.uid,
            previous_state=src.section_id.display_name, new_state=target.display_name if target else "Graduated")
        self.sudo()._revise(next_id=successor.id, confirmed_dues=dues, roll_no=successor.roll_no if successor else 0)

