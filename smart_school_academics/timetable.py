from datetime import timedelta
from math import isfinite

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

DAYS = [(str(i), day) for i, day in enumerate(
    ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
)]


def ref(model, **kw):
    return fields.Many2one("school." + model, **({"required": True, "ondelete": "restrict",
                                                  "check_company": True} | kw))


def lock_year(year):
    year.sudo()._serialize()
    if year.state != "open":
        raise UserError(year.env._("This action needs an open school year."))


class Teacher(models.Model):
    _name = "school.teacher"
    _description = "School teacher"
    _inherit = "school.owned"
    _rec_name = "user_id"

    user_id = fields.Many2one("res.users", required=True, check_company=True, ondelete="restrict",
                              domain=[("share", "=", False)])
    staff_no = fields.Char(required=True)
    _single = models.Constraint("UNIQUE(company_id, user_id)", "Teacher already registered.")
    _code = models.Constraint("UNIQUE(company_id, staff_no)", "Staff number already in use.")

    @api.constrains("user_id")
    def _check_user(self):
        for r in self:
            if r.user_id.share or not r.user_id.sudo().has_group("smart_school_academics.group_teacher"):
                raise ValidationError(self.env._("Assign Teacher access to the internal user first."))

    def write(self, vals):
        if "user_id" in vals:
            raise UserError(self.env._("Create a separate profile for a different teacher."))
        return super().write(vals)


class Subject(models.Model):
    _name = "school.subject"
    _description = "Subject"
    _inherit = "school.owned"

    name = fields.Char(required=True)
    code = fields.Char(required=True)
    _code = models.Constraint("UNIQUE(company_id, code)", "Subject code already in use.")

    def write(self, vals):
        if self.env["school.teaching.assignment"].sudo().search_count([("subject_id", "in", self.ids)]):
            raise UserError(self.env._("Subjects in use cannot be renamed."))
        return super().write(vals)


class Teaching(models.Model):
    _name = "school.teaching.assignment"
    _description = "Class teaching assignment"
    _inherit = "school.owned"
    _rec_names_search = ["subject_id.name", "teacher_id.user_id.name", "section_id.name"]

    section_id = ref("section")
    subject_id = ref("subject")
    teacher_id = ref("teacher")
    date_from = fields.Date(required=True)
    date_to = fields.Date(required=True)
    slot_ids = fields.One2many("school.slot", "assignment_id")

    @api.onchange("section_id")
    def _dates(self):
        if self.section_id:
            self.date_from = self.section_id.year_id.date_start
            self.date_to = self.section_id.year_id.date_end

    @api.depends("subject_id.name", "teacher_id.user_id.name", "section_id.display_name")
    def _compute_display_name(self):
        for r in self:
            r.display_name = f"{r.section_id.display_name} · {r.subject_id.name} · {r.teacher_id.user_id.name}"

    @api.constrains("section_id", "date_from", "date_to", "subject_id")
    def _validate(self):
        for r in self:
            y = r.section_id.year_id
            y._serialize()
            if y.state == "closed" or not y.date_start <= r.date_from <= r.date_to <= y.date_end:
                raise ValidationError(self.env._("Choose a valid teaching period in a non-closed year."))
            if self.sudo().search_count([
                ("id", "!=", r.id), ("section_id", "=", r.section_id.id),
                ("subject_id", "=", r.subject_id.id), ("date_from", "<=", r.date_to),
                ("date_to", ">=", r.date_from),
            ]):
                raise ValidationError(self.env._("This class already has a teacher for that subject and period."))

    def write(self, vals):
        if set(vals) - {"slot_ids"}:
            for r in self:
                if (r.slot_ids or self.env["school.exam.subject"].sudo().search_count([("assignment_id", "=", r.id)])
                        or self.env["school.register"].sudo().search_count([("assignment_id", "=", r.id)])):
                    raise UserError(self.env._("This assignment is in use. Use a new teaching period."))
        return super().write(vals)


class Slot(models.Model):
    _name = "school.slot"
    _description = "Weekly timetable period"
    _inherit = "school.owned"
    _order = "weekday, start_time"
    _rec_name = "assignment_id"

    assignment_id = ref("teaching.assignment")
    section_id = fields.Many2one(related="assignment_id.section_id", store=True)
    teacher_id = fields.Many2one(related="assignment_id.teacher_id", store=True)
    weekday = fields.Selection(DAYS, required=True)
    start_time = fields.Float(required=True, default=9)
    end_time = fields.Float(required=True, default=10)
    room = fields.Char(required=True)

    @api.constrains("assignment_id", "weekday", "start_time", "end_time", "room")
    def _check(self):
        for r in self:
            a = r.assignment_id
            # All grades and overlapping academic years share a school's rooms and teachers.
            r.sudo().env.cr.execute("UPDATE res_company SET write_date=write_date WHERE id=%s",
                                    (r.company_id.id,), log_exceptions=False)
            if a.section_id.year_id.state == "closed" or not r.room.strip() or not (
                isfinite(r.start_time) and isfinite(r.end_time) and 0 <= r.start_time < r.end_time <= 24
            ):
                raise ValidationError(self.env._("Check the room, school year and start/end times."))
            def occurs(left, right):
                return left + timedelta(days=(int(r.weekday) - left.weekday()) % 7) <= right
            if not occurs(a.date_from, a.date_to):
                raise ValidationError(self.env._("This weekday never occurs during the assignment."))
            for other in self.sudo().search([
                ("id", "!=", r.id), ("company_id", "=", r.company_id.id), ("weekday", "=", r.weekday),
                ("start_time", "<", r.end_time), ("end_time", ">", r.start_time),
            ]):
                b = other.assignment_id
                if occurs(max(a.date_from, b.date_from), min(a.date_to, b.date_to)) and (
                    a.teacher_id == b.teacher_id or a.section_id == b.section_id
                    or r.room.strip().casefold() == other.room.strip().casefold()
                ):
                    raise ValidationError(self.env._("Teacher, class or room already booked during this period."))

    def _guard(self):
        self.check_access("write")
        for r in self:
            if r.section_id.year_id.state == "closed" or self.env["school.register"].sudo().search_count([
                ("section_id", "=", r.section_id.id), ("state", "=", "confirmed")]):
                raise UserError(self.env._("Timetable history is frozen for this section."))

    def write(self, vals):
        self._guard()
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _guard_removal(self):
        self._guard()


class TeachingSections(models.Model):
    _inherit = "school.section"

    teaching_ids = fields.One2many("school.teaching.assignment", "section_id", readonly=True)

