from math import isfinite

from odoo import api, fields, models, Command
from odoo.exceptions import AccessError, UserError, ValidationError

from .timetable import ref, lock_year


class Exam(models.Model):
    _name = "school.exam"
    _description = "Class examination"
    _inherit = "school.owned"
    _order = "day desc, version desc, id desc"

    name = fields.Char(required=True)
    is_quiz = fields.Boolean(string="Quiz", default=False,
                             help="Short assessment using the same marks and approval workflow as exams.")
    section_id = ref("section")
    day = fields.Date(required=True)
    subject_ids = fields.One2many("school.exam.subject", "exam_id")
    mark_ids = fields.One2many("school.mark", "exam_id", readonly=True)
    result_ids = fields.One2many("school.result", "exam_id", readonly=True)
    state = fields.Selection([("draft", "Draft"), ("entry", "Mark entry"),
                              ("approved", "Approved"), ("published", "Published")],
                             default="draft", readonly=True, required=True)
    approved_by = fields.Many2one("res.users", readonly=True)
    published_at = fields.Datetime(readonly=True)
    replaces_id = ref("exam", required=False, readonly=True)
    version = fields.Integer(required=True, readonly=True, default=1)
    reason = fields.Char(string="Reason for correction")
    _once = models.Constraint("UNIQUE(replaces_id)", "This version already has a replacement.")
    _series = models.Constraint("UNIQUE(section_id, name, version)", "This exam version already exists.")

    @api.model_create_multi
    def create(self, vals_list):
        rows = super().create([dict(v, state="draft", approved_by=False, published_at=False,
                                    replaces_id=False, version=1, result_ids=[], mark_ids=[]) for v in vals_list])
        for r in rows:
            r._draft()
        return rows

    def _draft(self):
        self.check_access("write")
        for r in self:
            lock_year(r.section_id.year_id)
            if r.state != "draft" or not r.section_id.year_id.date_start <= r.day <= r.section_id.year_id.date_end:
                raise UserError(self.env._("Edit only a draft exam within its school year."))

    def write(self, vals):
        self._draft()
        if set(vals) - {"name", "section_id", "day", "subject_ids", "reason", "is_quiz"}:
            raise AccessError(self.env._("Use the exam workflow."))
        if self.replaces_id and set(vals) - {"reason"}:
            raise UserError(self.env._("Correction versions retain the original assessment."))
        result = super().write(vals)
        self._draft()
        return result

    def _roster(self):
        return self.env["school.placement"].sudo().search([
            ("section_id", "=", self.section_id.id), ("date_from", "<=", self.day), ("date_to", ">=", self.day)])

    def action_prepare(self):
        self.ensure_one()
        self._draft()
        if self.env.company != self.company_id:
            raise AccessError(self.env._("Switch to the school first."))
        pupils = self._roster()
        if not self.subject_ids or not pupils:
            raise UserError(self.env._("Choose subjects and a date with enrolled students."))
        if self.replaces_id and not (self.reason or "").strip():
            raise UserError(self.env._("Supply a reason for this replacement."))
        for subject in self.subject_ids:
            subject._validate()
            for p in pupils:
                self.env["school.mark"].sudo()._issue(
                    exam_id=self.id, subject_id=subject.id, enrollment_id=p.enrollment_id.id,
                    placement_id=p.id, pupil=f"{p.roll_no} · {p.student_id.display_name}",
                )
        return super().write({"state": "entry"})

    def _principal(self, state):
        self.ensure_one()
        self._role("principal")
        lock_year(self.section_id.year_id)
        if self.state != state:
            raise UserError(self.env._("Refresh the examination and check its status."))

    def _complete(self):
        marks = self.mark_ids
        if set(self._roster().ids) != set(marks.placement_id.ids):
            raise UserError(self.env._("The roster changed. Refresh the entries."))
        for subject in self.subject_ids:
            rows = marks.filtered(lambda m: m.subject_id == subject)
            if len(rows) != len(marks.placement_id) or any(not m.submitted for m in rows):
                raise UserError(self.env._("Missing submitted marks for %s.", subject.assignment_id.subject_id.name))

    def action_refresh(self):
        self._principal("entry")
        roster = self._roster()
        for subject in self.subject_ids:
            done = self.mark_ids.filtered(lambda m: m.subject_id == subject).placement_id
            for p in roster - done:
                self.env["school.mark"].sudo()._issue(
                    exam_id=self.id, subject_id=subject.id, enrollment_id=p.enrollment_id.id,
                    placement_id=p.id, pupil=f"{p.roll_no} · {p.student_id.display_name}",
                )
        return True

    def action_approve(self):
        self._principal("entry")
        self._complete()
        if self.env.user in self.mark_ids.submitted_by:
            raise UserError(self.env._("A different principal must approve marks they entered."))
        return super().write({"state": "approved", "approved_by": self.env.uid})

    def action_publish(self):
        self._principal("approved")
        self._complete()
        stamp = fields.Datetime.now()
        for p in self.mark_ids.placement_id:
            lines = []
            for m in self.mark_ids.filtered(lambda x: x.placement_id == p):
                lines.append({"name": m.subject_id.assignment_id.subject_id.name, "max": m.maximum,
                              "pass": m.subject_id.pass_mark, "score": m.score, "absent": m.absent})
            possible = sum(r["max"] for r in lines)
            total = sum(r["score"] for r in lines)
            passed = all(not r["absent"] and r["score"] >= r["pass"] for r in lines)
            self.env["school.result"].sudo()._issue(
                exam_id=self.id, enrollment_id=p.enrollment_id.id, published_at=stamp,
                published_by=self.env.uid, version=self.version, pupil=p.student_id.display_name,
                class_label=p.section_id.display_name, roll_no=p.roll_no, breakdown=lines,
                total=total, maximum=possible, percentage=round(100 * total / possible, 2),
                outcome="pass" if passed else "fail",
            )
        return super().write({"state": "published", "published_at": stamp})

    def action_replace(self):
        self._principal("published")
        child = self.search([("replaces_id", "=", self.id)], limit=1)
        if not child:
            child = super(Exam, self.sudo().with_context({}, allowed_company_ids=[self.company_id.id])).create({
                "name": self.name, "section_id": self.section_id.id, "day": self.day, "is_quiz": self.is_quiz,
                "replaces_id": self.id, "version": self.version + 1,
                "subject_ids": [Command.create({"assignment_id": s.assignment_id.id,
                    "maximum": s.maximum, "pass_mark": s.pass_mark}) for s in self.subject_ids],
            })
        return {"type": "ir.actions.act_window", "res_model": self._name, "res_id": child.id, "view_mode": "form"}


class ExamSubject(models.Model):
    _name = "school.exam.subject"
    _description = "Required exam subject"
    _inherit = "school.owned"
    _rec_name = "assignment_id"

    exam_id = ref("exam", ondelete="cascade")
    assignment_id = ref("teaching.assignment")
    maximum = fields.Float(required=True, default=100)
    pass_mark = fields.Float(required=True, default=35)
    _once = models.Constraint("UNIQUE(exam_id,assignment_id)", "Subject already set up.")

    @api.model_create_multi
    def create(self, vals_list):
        for v in vals_list:
            exam = self.env["school.exam"].browse(v.get("exam_id") or self.env.context.get("default_exam_id"))
            if exam and exam.replaces_id and not self.env.su:
                raise AccessError(self.env._("The replacement retains its original subjects."))
        return super().create(vals_list)

    @api.constrains("exam_id", "assignment_id", "pass_mark", "maximum")
    def _validate(self):
        for s in self:
            s.exam_id._draft()
            a, e = s.assignment_id, s.exam_id
            if (a.section_id != e.section_id or not a.date_from <= e.day <= a.date_to
                    or not isfinite(s.maximum) or not 0 <= s.pass_mark <= s.maximum or s.maximum <= 0):
                raise ValidationError(self.env._("Check subject, teaching dates, maximum and pass mark."))

    def write(self, vals):
        self.exam_id._draft()
        if "exam_id" in vals or self.exam_id.replaces_id:
            raise AccessError(self.env._("The exam and replacement criteria are fixed."))
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _before_delete(self):
        self.exam_id._draft()
        if self.exam_id.replaces_id:
            raise UserError(self.env._("A correction retains the original criteria."))


class Mark(models.Model):
    _name = "school.mark"
    _description = "Individual mark"
    _inherit = "school.issued"
    _rec_name = "pupil"

    pupil = fields.Char(required=True, readonly=True)
    exam_id = ref("exam", readonly=True)
    exam_name = fields.Char(related="exam_id.name", store=True)
    day = fields.Date(related="exam_id.day", store=True)
    version = fields.Integer(related="exam_id.version", store=True)
    placement_id = ref("placement", readonly=True)
    enrollment_id = ref("enrollment", readonly=True)
    subject_id = ref("exam.subject", readonly=True)
    assignment_id = fields.Many2one(related="subject_id.assignment_id", store=True)
    maximum = fields.Float(related="subject_id.maximum", store=True)
    entry = fields.Char(string="Score or A", help="Use A for absent. Enter 0 for a genuine zero.")
    score = fields.Float(readonly=True)
    absent = fields.Boolean(readonly=True)
    submitted = fields.Boolean(readonly=True)
    submitted_by = fields.Many2one("res.users", readonly=True)
    _once = models.Constraint("UNIQUE(subject_id,enrollment_id)", "Already marked.")

    def _check_open(self):
        self.check_access("write")
        for m in self:
            if m.company_id != self.env.company or m.assignment_id.teacher_id.user_id != self.env.user:
                raise AccessError(self.env._("Only the assigned teacher may submit this mark."))
            e = m.sudo().exam_id
            lock_year(e.section_id.year_id)
            if e.state != "entry":
                raise UserError(self.env._("This exam is no longer open for marks."))

    def write(self, vals):
        if set(vals) != {"entry"}:
            raise AccessError(self.env._("Only the mark entry is editable."))
        self._check_open()
        entry = (vals.get("entry") or "").strip().upper()
        try:
            value = 0 if entry in ("", "A") else float(entry)
        except ValueError as exc:
            raise ValidationError(self.env._("Enter a number or A.")) from exc
        if any(m.submitted or not 0 <= value <= m.maximum for m in self):
            raise ValidationError(self.env._("Check the score range or reopen your submission."))
        return self.sudo()._revise(entry=entry, score=value, absent=entry == "A")

    def action_submit(self):
        self._check_open()
        if any(not m.entry for m in self):
            raise UserError(self.env._("Enter a score or A before submitting."))
        return self.sudo()._revise(submitted=True, submitted_by=self.env.uid)

    def action_reopen(self):
        self._check_open()
        return self.sudo()._revise(submitted=False, submitted_by=False)


class Result(models.Model):
    _name = "school.result"
    _inherit = "school.issued"
    _description = "Published report card"
    _rec_name = "pupil"
    _order = "published_at desc, id desc"

    exam_id = ref("exam")
    enrollment_id = ref("enrollment", index=True)
    published_at = fields.Datetime(required=True)
    published_by = fields.Many2one("res.users", required=True)
    version = fields.Integer(required=True)
    pupil = fields.Char(required=True)
    class_label = fields.Char(required=True)
    roll_no = fields.Integer(required=True)
    breakdown = fields.Json(required=True)
    total = fields.Float()
    maximum = fields.Float()
    percentage = fields.Float()
    outcome = fields.Selection([("pass", "Pass"), ("fail", "Fail")], required=True)
    _once = models.Constraint("UNIQUE(exam_id,enrollment_id)", "Report already issued.")

