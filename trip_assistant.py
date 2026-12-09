"""Trip assistant MVP. A Supervisor routes work to Research, Budget, Itinerary and Validator agents.
Arithmetic and time checks are plain Python. Costs are ESTIMATES from the dataset; nothing is booked."""
from __future__ import annotations
import json, math, textwrap, datetime as dt
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal as D
from pathlib import Path

DATA = Path(__file__).with_name("sample_dataset.json")
DAY_START, LUNCH_AT, LUNCH_MIN, LATE = 540, 750, 60, 1260   # minutes after midnight
MAX_PER_DAY, MAX_TRAVEL_DAY = 3, 90

class Unsupported(Exception): pass
def tm(s): h, m = s.split(":"); return int(h) * 60 + int(m)
def fm(m): return f"{m // 60:02d}:{m % 60:02d}"
def money(x): return D(str(x)).quantize(D("0.01"))
def travel_min(res, a, b):
    if a == b: return 10
    t = res["travel"]; return t.get(f"{a}|{b}") or t.get(f"{b}|{a}") or 45   # 45 = assumption for unknown pairs

@dataclass
class Request:
    destination: str; days: int; travelers: int; budget: float
    interests: list = field(default_factory=list)
    start_date: str | None = None
    accessibility: bool = False

def check_request(r):
    e = []
    if not str(r.destination).strip(): e.append("Destination is required.")
    if not isinstance(r.days, int) or isinstance(r.days, bool) or not 1 <= r.days <= 7: e.append("Days must be a whole number from 1 to 7.")
    if not isinstance(r.travelers, int) or isinstance(r.travelers, bool) or not 1 <= r.travelers <= 10: e.append("Travelers must be a whole number from 1 to 10.")
    try: ok = float(r.budget) > 0
    except (TypeError, ValueError): ok = False
    if not ok: e.append("Budget must be a positive number.")
    if r.start_date:
        try: dt.date.fromisoformat(r.start_date)
        except ValueError: e.append("Start date must be YYYY-MM-DD (or left blank).")
    return e

class Trace(list):
    """Visible tool-call log: every agent records what it called and what came back."""
    def call(self, agent, tool, args, summary): self.append(dict(agent=agent, tool=tool, args=args, result=summary))

@dataclass
class Issue:
    code: str; sev: str; msg: str; day: int | None = None; item: str | None = None

@dataclass
class Plan:
    req: Request; research: dict; selection: dict
    schedule: dict = field(default_factory=dict); budget: dict = field(default_factory=dict)
    issues: list = field(default_factory=list); notes: list = field(default_factory=list); approved: bool = False
    def errors(self): return [i for i in self.issues if i.sev == "error"]

class ResearchAgent:
    def __init__(self, trace, path=DATA): self.trace = trace; self.db = json.loads(Path(path).read_text(encoding="utf-8"))
    def names(self): return list(self.db["destinations"])
    def run(self, req):
        dest = next((k for k in self.db["destinations"] if k.lower() == req.destination.strip().lower()), None)
        if not dest: raise Unsupported(f"'{req.destination}' is not in the dataset. Supported: {', '.join(self.names())}.")
        d = self.db["destinations"][dest]; notes = []
        want = {i.lower() for i in req.interests}; cats = {a["category"] for a in d["attractions"]}
        if want - cats: notes.append(f"No dataset entries for interest(s): {', '.join(sorted(want - cats))}. Available: {', '.join(sorted(cats))}.")
        atts = [a for a in d["attractions"] if not want or a["category"] in want]
        if not atts: atts = d["attractions"]; notes.append("No interest matched, so all attractions were considered.")
        if req.accessibility: atts = [a for a in atts if a["accessible"] is not False]
        self.trace.call("Research", "query_dataset", {"destination": dest, "interests": sorted(want), "step_free": req.accessibility}, f"{len(atts)} attractions retrieved")
        return dict(destination=dest, rates=d["rates"], attractions=atts, all=d["attractions"], travel=d["travel_minutes"],
                    source=self.db["meta"]["source"], as_of=self.db["meta"]["as_of"], currency=d.get("currency", self.db["meta"]["currency"]), notes=notes)

class BudgetAgent:
    def __init__(self, trace): self.trace = trace
    def run(self, req, res, ids):
        r, by = res["rates"], {a["id"]: a for a in res["all"]}
        rooms, nights, n = math.ceil(req.travelers / 2), max(req.days - 1, 0), req.travelers
        L = [dict(item="Stay", kind="stay", amount=money(rooms * nights * D(str(r["stay_per_room_night"]))), basis=f"{rooms} room x {nights} night(s) x {r['stay_per_room_night']}"),
             dict(item="Food", kind="food", amount=money(n * req.days * D(str(r["food_pp_day"]))), basis=f"{n} traveler(s) x {req.days} day(s) x {r['food_pp_day']}"),
             dict(item="Local transport", kind="transport", amount=money(n * req.days * D(str(r["transport_pp_day"]))), basis=f"{n} x {req.days} day(s) x {r['transport_pp_day']}")]
        for i in ids:
            a = by[i]; L.append(dict(item=f"Activity: {a['name']}", kind="activity", amount=money(n * D(str(a["cost_pp"]))), basis=f"{n} x {a['cost_pp']}"))
        total = sum((l["amount"] for l in L), D("0.00"))
        self.trace.call("Budget", "estimate_costs", {"activities": len(ids)}, f"{len(L)} line items, total {total} {res['currency']}")
        return dict(lines=L, total=total)

class ItineraryAgent:
    def __init__(self, trace): self.trace = trace
    @staticmethod
    def order(ids, by): return sorted(ids, key=lambda i: tm(by[i]["opens"]) if by[i]["opens"] else 0)
    def draft(self, req, res):
        by = {a["id"]: a for a in res["all"]}; pool = sorted(res["attractions"], key=lambda a: (a["area"], a["opens"] or ""))
        pool = pool[:req.days * MAX_PER_DAY]; per = max(1, math.ceil(len(pool) / req.days)) if pool else 1
        sel = {d + 1: self.order([a["id"] for a in pool[d * per:(d + 1) * per]], by) for d in range(req.days)}
        self.trace.call("Itinerary", "draft_selection", {"days": req.days}, {d: v for d, v in sel.items()}); return sel
    def schedule(self, sel, res):
        by, out = {a["id"]: a for a in res["all"]}, {}
        for day in sorted(sel):
            t, prev, lunch, items = DAY_START, None, False, []
            for aid in sel[day]:
                a = by[aid]
                if not lunch and prev and LUNCH_AT - 30 <= t <= 870:
                    s = max(t, LUNCH_AT); items.append(dict(id="lunch", name="Lunch break (suggested)", kind="meal", start=s, end=s + LUNCH_MIN, area=prev["area"])); t, lunch = s + LUNCH_MIN, True
                s = t + (travel_min(res, prev["area"], a["area"]) if prev else 0)
                if a["opens"]: s = max(s, tm(a["opens"]))
                prev = dict(id=aid, name=a["name"], kind="activity", start=s, end=s + a["duration_min"], area=a["area"], opens=a["opens"], closes=a["closes"], accessible=a["accessible"], cost_pp=a["cost_pp"])
                items.append(prev); t = prev["end"]
            out[day] = items
        return out
    def revise(self, plan):
        """Route-back step: fix ONE error per call so we never over-trim the plan."""
        sel = {d: list(v) for d, v in plan.selection.items()}; by = {a["id"]: a for a in plan.research["all"]}; notes = []
        def drop(aid, why, last=False):
            for d in sorted(sel, reverse=last):
                if aid in sel[d]:
                    idx = len(sel[d]) - 1 - sel[d][::-1].index(aid) if last else sel[d].index(aid)
                    sel[d].pop(idx); notes.append(f"Removed '{by[aid]['name']}' (day {d}): {why}"); return
        for i in plan.errors():
            if i.code in ("HOURS", "ACCESS", "TRAVEL", "TRAVEL_EXCESS", "OVERLAP") and i.item: drop(i.item, i.msg)
            elif i.code == "DUP" and i.item: drop(i.item, "duplicate activity", last=True)
            elif i.code == "BUDGET_OVER":
                paid = [a for v in sel.values() for a in v if by[a]["cost_pp"] > 0]
                if paid: drop(max(paid, key=lambda a: by[a]["cost_pp"]), "over budget, removing the costliest activity")
            if notes: break
        self.trace.call("Itinerary", "revise", {"errors": [i.code for i in plan.errors()]}, notes or "no automatic fix available")
        return sel, notes

class ValidatorAgent:
    def __init__(self, trace): self.trace = trace
    def run(self, plan):
        I, req, res, seen = [], plan.req, plan.research, Counter()
        add = lambda c, s, m, d=None, i=None: I.append(Issue(c, s, m, d, i))
        for n in res["notes"]: add("DATA", "warning", n)
        for day, items in plan.schedule.items():
            prev = last = None; travel = 0
            if not any(i["kind"] == "activity" for i in items): add("EMPTY_DAY", "warning", f"Day {day} has no activities.", day)
            for i in sorted(items, key=lambda x: x["start"]):
                if prev and i["start"] < prev["end"]:
                    add("OVERLAP", "error", f"Day {day}: '{i['name']}' starts {fm(i['start'])} before '{prev['name']}' ends {fm(prev['end'])}.", day, i["id"] if i["kind"] == "activity" else prev["id"])
                prev = i
                if i["kind"] != "activity": continue
                seen[i["id"]] += 1
                if seen[i["id"]] > 1: add("DUP", "error", f"'{i['name']}' appears more than once.", day, i["id"])
                if i["opens"] is None and i["closes"] is None: add("HOURS_UNKNOWN", "warning", f"Day {day}: opening hours for '{i['name']}' are unknown. Verify before going.", day, i["id"])
                if (i["closes"] and i["end"] > tm(i["closes"])) or (i["opens"] and i["start"] < tm(i["opens"])):
                    add("HOURS", "error", f"Day {day}: '{i['name']}' ({fm(i['start'])}-{fm(i['end'])}) is outside dataset hours {i['opens']}-{i['closes']}.", day, i["id"])
                if req.accessibility and i["accessible"] is False: add("ACCESS", "error", f"'{i['name']}' is not step-free in the dataset.", day, i["id"])
                if req.accessibility and i["accessible"] is None: add("ACCESS_UNKNOWN", "warning", f"Step-free access for '{i['name']}' is unverified.", day, i["id"])
                if i["end"] > LATE: add("LATE", "warning", f"Day {day}: '{i['name']}' ends after {fm(LATE)}.", day, i["id"])
                if last:
                    need = travel_min(res, last["area"], i["area"]); travel += need
                    if i["start"] - last["end"] < need: add("TRAVEL", "error", f"Day {day}: only {i['start'] - last['end']} min to get from '{last['name']}' to '{i['name']}' (needs about {need}).", day, i["id"])
                last = i
            if travel > MAX_TRAVEL_DAY and last: add("TRAVEL_EXCESS", "error", f"Day {day}: about {travel} min of travel (limit {MAX_TRAVEL_DAY}).", day, last["id"])
        b = plan.budget; total, budget = b["total"], money(req.budget)
        if sum((l["amount"] for l in b["lines"]), D("0.00")) != total: add("SUM", "error", "Budget total does not equal the sum of line items.")
        base = total - sum((l["amount"] for l in b["lines"] if l["kind"] == "activity"), D("0.00"))
        if base > budget: add("BUDGET_BASELINE", "error", f"Stay, food and transport alone are estimated at {base} {res['currency']}, above your {budget} budget. Raise the budget or shorten the trip.")
        elif total > budget: add("BUDGET_OVER", "error", f"Estimated {total} exceeds budget {budget} by {total - budget} {res['currency']}.")
        elif total > budget * D("0.9"): add("BUDGET_TIGHT", "warning", f"Estimate uses {total / budget:.0%} of the budget; little buffer for price changes.")
        self.trace.call("Validator", "validate_plan", {"days": len(plan.schedule)}, f"{sum(i.sev == 'error' for i in I)} error(s), {sum(i.sev == 'warning' for i in I)} warning(s)")
        return I

class Supervisor:
    def __init__(self, path=DATA):
        self.trace = Trace(); self.research = ResearchAgent(self.trace, path); self.budget = BudgetAgent(self.trace)
        self.itin = ItineraryAgent(self.trace); self.val = ValidatorAgent(self.trace)
    def route(self, agent, why): self.trace.append(dict(agent="Supervisor", tool="route", args={"to": agent}, result=why))
    def plan(self, req):
        errs = check_request(req)
        if errs: raise ValueError(" ".join(errs))
        req.budget = float(req.budget)
        self.route("Research", "collect destination facts"); res = self.research.run(req)
        self.route("Itinerary", "draft day-wise plan"); plan = Plan(req, res, self.itin.draft(req, res))
        return self.rebuild(plan, auto=True)
    def rebuild(self, plan, auto):
        for rnd in range(12):
            self.route("Itinerary", "schedule time blocks"); plan.schedule = self.itin.schedule(plan.selection, plan.research)
            self.route("Budget", "re-estimate costs"); plan.budget = self.budget.run(plan.req, plan.research, [i for v in plan.selection.values() for i in v])
            self.route("Validator", "check plan"); plan.issues = self.val.run(plan)
            if not auto or not plan.errors(): break
            sel, notes = self.itin.revise(plan)
            if not notes: break
            plan.selection, plan.notes = sel, plan.notes + notes
        return plan
    def edit(self, plan, op, aid=None, day=None, budget=None):
        by = {a["id"]: a for a in plan.research["all"]}; plan.approved = False
        if op == "remove":
            if not any(aid in v for v in plan.selection.values()): raise ValueError(f"{aid} is not in the plan.")
            for v in plan.selection.values():
                if aid in v: v.remove(aid)
        elif op == "add":
            if aid not in by: raise ValueError(f"Unknown activity id '{aid}' (not in dataset).")
            if day not in plan.selection: raise ValueError(f"Day must be 1-{plan.req.days}.")
            plan.selection[day] = self.itin.order(plan.selection[day] + [aid], by)
        elif op == "budget":
            if float(budget) <= 0: raise ValueError("Budget must be positive.")
            plan.req.budget = float(budget)
        plan.notes.append(f"User edit: {op} {aid or budget or ''}".strip())
        return self.rebuild(plan, auto=False)
    def revise(self, plan): plan.approved = False; return self.rebuild(plan, auto=True)
    def approve(self, plan):
        if plan.errors(): return False
        plan.approved = True; return True

def render(plan):
    r, res = plan.req, plan.research; cur = res["currency"]; by = {a["id"]: a for a in res["all"]}
    L = [f"TRIP PLAN: {res['destination']}, {r.days} day(s), {r.travelers} traveler(s)",
         f"Status: {'APPROVED by user' if plan.approved else 'DRAFT, awaiting your approval'}",
         f"Facts retrieved from: {res['source']} (as of {res['as_of']}). Schedules and the lunch break are generated suggestions.",
         f"All costs are ESTIMATES in {cur}, not live prices. Nothing is booked or paid.", ""]
    for day, items in plan.schedule.items():
        label = f" ({dt.date.fromisoformat(r.start_date) + dt.timedelta(days=day - 1):%a %d %b})" if r.start_date else ""
        L.append(f"Day {day}{label}")
        for i in sorted(items, key=lambda x: x["start"]):
            if i["kind"] == "meal": L.append(f"  {fm(i['start'])}-{fm(i['end'])}  {i['name']}")
            else:
                hrs = f"hours {i['opens']}-{i['closes']}" if i["opens"] else "hours unknown"
                L.append(f"  {fm(i['start'])}-{fm(i['end'])}  [{i['id']}] {i['name']} ({i['area']}), est. {money(r.travelers * D(str(i['cost_pp'])))} {cur}; {hrs}")
        if not items or not any(i["kind"] == "activity" for i in items): L.append("  (nothing planned)")
    L += ["", "Cost estimate"] + [f"  {l['item']}: {l['amount']} {cur}  ({l['basis']})" for l in plan.budget["lines"]]
    L += [f"  TOTAL: {plan.budget['total']} {cur}  (budget {money(r.budget)})", "", "Validation"]
    L += [f"  [{i.sev.upper()}] {i.msg}" for i in plan.issues] or ["  No issues found."]
    if plan.notes: L += ["", "Changes made"] + [f"  - {n}" for n in plan.notes]
    return "\n".join(L)

def export(plan, stem="itinerary"):
    if not plan.approved: raise PermissionError("Approve the plan before exporting.")
    out = [Path(f"{stem}.txt")]; out[0].write_text(render(plan), encoding="utf-8")
    try:
        from reportlab.lib.pagesizes import A4; from reportlab.pdfgen import canvas
        c = canvas.Canvas(f"{stem}.pdf", pagesize=A4); y = 800; c.setFont("Helvetica", 9)
        for line in render(plan).split("\n"):
            for part in textwrap.wrap(line, 105, subsequent_indent="      ") or [""]:
                if y < 50: c.showPage(); c.setFont("Helvetica", 9); y = 800
                c.drawString(40, y, part); y -= 12
        c.save(); out.append(Path(f"{stem}.pdf"))
    except ImportError: pass   # text summary is always produced; PDF needs reportlab
    return out

def main():
    sup = Supervisor(); ask = lambda p, d="": input(f"{p}" + (f" [{d}]" if d else "") + ": ").strip() or d
    print(f"Trip assistant (estimates only, nothing is booked). Destinations: {', '.join(sup.research.names())}")
    while True:
        try:
            req = Request(ask("Destination", "Lisbon"), int(ask("Days", "3")), int(ask("Travelers", "2")), float(ask("Budget", "700")),
                          [x.strip().lower() for x in ask("Interests, comma-separated", "history,food").split(",") if x.strip()],
                          ask("Start date YYYY-MM-DD (blank is fine)") or None, ask("Need step-free access? y/n", "n").lower() == "y")
            plan = sup.plan(req); break
        except (ValueError, Unsupported) as e: print("Problem:", e)
    print("\n" + render(plan))
    while True:
        cmd = input("\nCommands: add ID DAY | remove ID | budget N | revise | trace | approve | quit > ").split()
        try:
            if not cmd: continue
            if cmd[0] == "quit": break
            elif cmd[0] == "trace": [print(t) for t in sup.trace]
            elif cmd[0] == "add": sup.edit(plan, "add", cmd[1].upper(), int(cmd[2]))
            elif cmd[0] == "remove": sup.edit(plan, "remove", cmd[1].upper())
            elif cmd[0] == "budget": sup.edit(plan, "budget", budget=cmd[1])
            elif cmd[0] == "revise": sup.revise(plan)
            elif cmd[0] == "approve":
                if sup.approve(plan): print("Approved. Exported:", ", ".join(map(str, export(plan)))); break
                print("Cannot approve while errors remain. Edit or type 'revise'.")
            else: print("Unknown command."); continue
            if cmd[0] != "trace": print("\n" + render(plan))
        except (ValueError, IndexError) as e: print("Problem:", e)

if __name__ == "__main__": main()
