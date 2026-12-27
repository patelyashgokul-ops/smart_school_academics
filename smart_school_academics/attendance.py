from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError

from .timetable import ref, lock_year

STATES = [("present", "Present"), ("absent", "Absent"), ("leave", "Excused")]


class Register(models.Model):
    _name = "school.register"
    _inherit = "school.owned"
    _description = "Daily class attendance"
    _rec_name = "day"
    _order = "day desc, id desc"

    assignment_id = ref("teaching.assignment")
    section_id = fields.Many2one(related="assignment_id.section_id", store=True)
    day = fields.Date(required=True, default=fields.Date.context_today)
    state = fields.Selection([("draft", "Draft"), ("confirmed", "Confirmed")],
                             required=True, readonly=True, default="draft")
    line_ids = fields.One2many("school.attendance", "register_id")
    confirmed_by = fields.Many2one("res.users", readonly=True)
    _daily = models.Constraint("UNIQUE(section_id, day)", "This class already has a register for this day.")

    def _roster(self):
        self.ensure_one()
        self.check_access("write")
        a = self.assignment_id
        a.check_access("read")
        if self.company_id != self.env.company or self.state != "draft":
            raise UserError(self.env._("Open a draft in the active school."))
        if not (self.env.su or self.env.user.has_group("smart_school_core.group_principal")
                or self.env.user.has_group("smart_school_core.group_manager")
                or a.teacher_id.user_id == self.env.user):
            raise AccessError(self.env._("Use your own teaching assignment."))
        lock_year(self.section_id.sudo().year_id)
        if not a.date_from <= self.day <= a.date_to or not self.env["school.slot"].sudo().search_count([
            ("section_id", "=", self.section_id.id), ("weekday", "=", str(self.day.weekday())),
            ("assignment_id.date_from", "<=", self.day), ("assignment_id.date_to", ">=", self.day),
        ]):
            raise UserError(self.env._("Choose a scheduled school day during the assignment."))
        return self.env["school.placement"].sudo().search([
            ("section_id", "=", self.section_id.id), ("date_from", "<=", self.day),
            ("date_to", ">=", self.day),
        ], order="roll_no")

    @api.model_create_multi
    def create(self, vals_list):
        self.check_access("create")
        used = set()
        defaults = self.default_get(["assignment_id", "day"])
        for v in vals_list:
            data = defaults | v
            a = self.env["school.teaching.assignment"].browse(data.get("assignment_id"))
            a.check_access("read")
            if not a or a.company_id != self.env.company:
                raise UserError(self.env._("Choose a teaching assignment at the current school."))
            lock_year(a.section_id.sudo().year_id)
            key = a.section_id.id, fields.Date.to_date(data.get("day"))
            if key in used or self.sudo().search_count([("section_id", "=", key[0]), ("day", "=", key[1])]):
                raise ValidationError(self.env._("Open the existing register for this class and day."))
            used.add(key)
        rows = super().create([dict(v, state="draft", line_ids=[], confirmed_by=False) for v in vals_list])
        for r in rows:
            r.action_load()
        return rows

    def write(self, vals):
        if set(vals) - {"line_ids"}:
            raise AccessError(self.env._("Use a new register to change the day or assignment."))
        return super().write(vals)

    def action_load(self):
        roster = self._roster()
        if not roster:
            raise UserError(self.env._("No students are assigned to this section on this date."))
        lines = self.sudo().line_ids
        (lines.filtered(lambda l: l.placement_id not in roster)).unlink()
        for p in roster - self.sudo().line_ids.placement_id:
            self.env["school.attendance"].sudo()._issue(
                register_id=self.id, placement_id=p.id, enrollment_id=p.enrollment_id.id,
                pupil=f"{p.roll_no} · {p.student_id.display_name}",
            )
        return True

    def action_confirm(self):
        roster = self._roster()
        lines = self.sudo().line_ids
        if not roster or set(roster.ids) != set(lines.placement_id.ids):
            raise UserError(self.env._("The roster changed. Refresh it before confirming."))
        if any(not l.status for l in lines):
            raise UserError(self.env._("Mark every pupil before confirming."))
        super().write({"state": "confirmed", "confirmed_by": self.env.uid})
        return True


class Attendance(models.Model):
    _name = "school.attendance"
    _inherit = "school.issued"
    _description = "Daily attendance line"
    _rec_name = "pupil"

    register_id = ref("register", ondelete="cascade")
    placement_id = ref("placement", readonly=True)
    enrollment_id = ref("enrollment", readonly=True, index=True)
    day = fields.Date(related="register_id.day", store=True)
    state = fields.Selection(related="register_id.state", store=True)
    pupil = fields.Char(readonly=True, required=True)

    @api.depends("pupil", "day")
    def _compute_display_name(self):
        for r in self:
            r.display_name = f"{r.day} · {r.pupil}"

    status = fields.Selection(STATES)
    _one = models.Constraint("UNIQUE(enrollment_id, day)", "Daily attendance already exists for this pupil.")

    def write(self, vals):
        self.check_access("write")
        if set(vals) != {"status"}:
            raise AccessError(self.env._("Only the attendance status can be changed."))
        for reg in self.register_id:
            reg._roster()
        return self.sudo()._revise(**vals)


class Correction(models.Model):
    _name = "school.attendance.correction"
    _inherit = "school.owned"
    _description = "Recorded attendance correction"
    _rec_name = "line_id"

    line_id = ref("attendance")
    previous = fields.Selection(STATES, readonly=True)
    status = fields.Selection(STATES, required=True, string="Corrected status")
    reason = fields.Char(required=True)

    @api.model_create_multi
    def create(self, vals_list):
        self._role("principal")
        made = self.browse()
        for v in vals_list:
            l = self.env["school.attendance"].browse(v["line_id"])
            l._role("principal")
            lock_year(l.register_id.section_id.year_id)
            if l.state != "confirmed" or l.status == v["status"] or not v.get("reason", "").strip():
                raise UserError(self.env._("Choose a confirmed line, a different status and give a reason."))
            made |= super().create([dict(v, company_id=l.company_id.id, previous=l.status)])
            l.sudo()._revise(status=v["status"])
        return made


class Enrollment(models.Model):
    _inherit = "school.enrollment"

    daily_attendance_ids = fields.One2many("school.attendance", "enrollment_id", readonly=True,
        groups="smart_school_core.group_manager,smart_school_core.group_principal")
    attendance_summary = fields.Char(compute="_attendance_summary", groups="smart_school_core.group_principal,smart_school_core.group_manager")

    def _attendance_data(self):
        self.ensure_one()
        lines = self.env["school.attendance"].sudo().search([
            ("enrollment_id", "=", self.id), ("state", "=", "confirmed")])
        present = len(lines.filtered(lambda x: x.status == "present"))
        absent = len(lines.filtered(lambda x: x.status == "absent"))
        days = present + absent
        return {"present": present, "absent": absent, "leave": len(lines) - days,
                "percent": round(100 * present / days, 2) if days else None}

    @api.depends("daily_attendance_ids.state", "daily_attendance_ids.status")
    def _attendance_summary(self):
        for e in self:
            d = e._attendance_data()
            e.attendance_summary = (self.env._("No attendance yet") if d["percent"] is None else
                                    f'{d["present"]}/{d["present"] + d["absent"]} · {d["percent"]:g}%')


class Placement(models.Model):
    _inherit = "school.placement"

    def _revise(self, **values):
        if "date_to" in values:
            for model in ["school.attendance", "school.mark"]:
                if self.env[model].sudo().search_count([
                    ("placement_id", "in", self.ids), ("day", ">", values["date_to"])]):
                    raise UserError(self.env._("This move conflicts with later attendance or marks."))
        return super()._revise(**values)

