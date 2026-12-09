"""Evaluation for Atlas: ACCURACY and LATENCY.
  python evaluation.py            offline tests (no API calls): budget maths, validator, planning-engine speed
  python evaluation.py --live     also runs the LLM extraction test through Gemini (needs GEMINI_API_KEY, ~8 conversations)
Accuracy here means four separate, measurable things (see each function)."""
from __future__ import annotations
import copy, math, re, sys, time
from decimal import Decimal as D
from trip_assistant import Supervisor, Request, money, tm, travel_min

def pct(a, b): return round(100.0 * a / b, 1) if b else 0.0
def latency_stats(vals):
    v = sorted(vals)
    if not v: return dict(n=0, mean=0.0, p50=0.0, p95=0.0, max=0.0)
    rank = lambda p: v[min(len(v) - 1, math.ceil(p / 100 * len(v)) - 1)]
    return dict(n=len(v), mean=round(sum(v) / len(v), 3), p50=round(rank(50), 3), p95=round(rank(95), 3), max=round(v[-1], 3))

# ---------- 1. Budget arithmetic accuracy (code vs independent formula) ----------
def expected_total(rates, days, trav, costs):
    rooms, nights = -(-trav // 2), max(days - 1, 0)
    return money(rooms * nights * D(str(rates["stay_per_room_night"])) + trav * days * D(str(rates["food_pp_day"]))
                 + trav * days * D(str(rates["transport_pp_day"])) + sum((trav * D(str(c)) for c in costs), D("0")))
def budget_accuracy():
    sup, ok = Supervisor(), []
    for dest in sup.research.names():
        res = sup.research.run(Request(dest, 1, 1, 1e6, [])); by = {a["id"]: a for a in res["all"]}; ids = list(by)
        for days in (1, 2, 3, 5, 7):
            for trav in (1, 2, 3, 4, 7, 10):
                for k in (0, 2, len(ids)):
                    b = sup.budget.run(Request(dest, days, trav, 1e6, []), res, ids[:k])
                    exp = expected_total(res["rates"], days, trav, [by[i]["cost_pp"] for i in ids[:k]])
                    ok.append(b["total"] == exp and sum((l["amount"] for l in b["lines"]), D("0.00")) == b["total"])
    return dict(cases=len(ok), correct=sum(ok), accuracy=pct(sum(ok), len(ok)))

# ---------- 2. Validator accuracy (does it catch injected faults, and stay quiet on clean plans?) ----------
def _acts(p, d): return [i for i in sorted(p.schedule[d], key=lambda x: x["start"]) if i["kind"] == "activity"]
def _busiest(p): return max(p.schedule, key=lambda d: len(_acts(p, d)))
def _f_overlap(p): a = _acts(p, _busiest(p)); a[1]["start"] = a[0]["start"] + 5
def _f_hours(p):
    i = next(i for d in p.schedule for i in _acts(p, d) if i["closes"]); i["start"] = tm(i["closes"]); i["end"] = i["start"] + 30
def _f_dup(p):
    d = _busiest(p); c = copy.deepcopy(_acts(p, d)[0]); c["start"], c["end"] = 1000, 1030; p.schedule[[x for x in p.schedule if x != d][0]].append(c)
def _f_travel(p):
    a = _acts(p, _busiest(p)); a[0]["area"], a[1]["area"] = "ZoneY", "ZoneX"; p.research["travel"]["ZoneX|ZoneY"] = 50; a[1]["start"] = a[0]["end"] + 5
def _f_excess(p):
    a = _acts(p, _busiest(p)); p.research["travel"]["ZoneX|ZoneY"] = 100
    for k, i in enumerate(a): i["area"] = "ZoneX" if k % 2 == 0 else "ZoneY"
def _f_over(p): p.req.budget = float(p.budget["total"]) - 1
def _f_base(p): p.req.budget = 1.0
def _f_sum(p): p.budget["total"] += D("1.00")
def _f_access(p): p.req.accessibility = True; _acts(p, _busiest(p))[0]["accessible"] = False
def _f_unknown(p): i = _acts(p, _busiest(p))[0]; i["opens"] = i["closes"] = None
def _f_late(p): i = _acts(p, _busiest(p))[-1]; i["start"], i["end"] = 1250, 1290
def _f_empty(p): p.schedule[1] = []
FAULTS = {"time blocks overlap": ("OVERLAP", _f_overlap), "activity outside opening hours": ("HOURS", _f_hours), "duplicate activity": ("DUP", _f_dup),
          "not enough travel time": ("TRAVEL", _f_travel), "too much travel in a day": ("TRAVEL_EXCESS", _f_excess), "over budget": ("BUDGET_OVER", _f_over),
          "budget below baseline": ("BUDGET_BASELINE", _f_base), "total differs from line items": ("SUM", _f_sum), "inaccessible place for step-free trip": ("ACCESS", _f_access),
          "unknown opening hours": ("HOURS_UNKNOWN", _f_unknown), "very late finish": ("LATE", _f_late), "empty day": ("EMPTY_DAY", _f_empty)}
CONTROLS = [("Lisbon", 2, 2, 5000), ("Lisbon", 3, 2, 3000), ("Porto", 1, 2, 3000), ("New York", 2, 3, 9000), ("New York", 1, 1, 3000)]
def validator_accuracy():
    sup = Supervisor(); base = sup.plan(Request("Lisbon", 2, 2, 5000, [])); rows = []
    for name, (code, fn) in FAULTS.items():
        p = copy.deepcopy(base); fn(p); codes = {i.code for i in sup.val.run(p)}
        rows.append(dict(case=f"fault: {name}", expected=code, correct=code in codes, kind="fault"))
    for dest, d, t, b in CONTROLS:
        errs = [i.code for i in sup.plan(Request(dest, d, t, b, [])).errors()]
        rows.append(dict(case=f"clean plan: {dest}, {d}d, {t} travelers", expected="no errors", correct=not errs, kind="control"))
    tp = sum(r["correct"] for r in rows if r["kind"] == "fault"); fn_ = sum(not r["correct"] for r in rows if r["kind"] == "fault")
    tn = sum(r["correct"] for r in rows if r["kind"] == "control"); fp = sum(not r["correct"] for r in rows if r["kind"] == "control")
    return dict(rows=rows, tp=tp, fn=fn_, tn=tn, fp=fp, accuracy=pct(tp + tn, len(rows)), precision=pct(tp, tp + fp), recall=pct(tp, tp + fn_))

# ---------- 3. Live plan audit (independent re-check of the plan on screen) ----------
def plan_quality(plan):
    res, req = plan.research, plan.req; by = {a["id"]: a for a in res["all"]}; checks = []
    add = lambda name, ok, detail="": checks.append(dict(check=name, passed=bool(ok), detail=detail))
    acts = [(d, i) for d, items in plan.schedule.items() for i in items if i["kind"] == "activity"]
    add("All activities exist in the dataset", all(i["id"] in by for _, i in acts))
    ov = 0
    for items in plan.schedule.values():
        s = sorted(items, key=lambda x: x["start"]); ov += sum(1 for a, b in zip(s, s[1:]) if b["start"] < a["end"])
    add("No overlapping time blocks", ov == 0, f"{ov} overlap(s)")
    bad = [i["name"] for _, i in acts if (i["closes"] and i["end"] > tm(i["closes"])) or (i["opens"] and i["start"] < tm(i["opens"]))]
    add("Inside known opening hours", not bad, ", ".join(bad))
    unk = [i for _, i in acts if i["opens"] is None and i["closes"] is None]
    add("Unknown opening hours are flagged", all(any(x.code == "HOURS_UNKNOWN" and x.item == i["id"] for x in plan.issues) for i in unk), f"{len(unk)} with unknown hours")
    short = 0
    for d in plan.schedule:
        last = None
        for i in _acts(plan, d):
            if last and i["start"] - last["end"] < travel_min(res, last["area"], i["area"]): short += 1
            last = i
    add("Enough travel time between stops", short == 0, f"{short} too-tight transfer(s)")
    ids = [i["id"] for _, i in acts]; add("No duplicate activities", len(ids) == len(set(ids)))
    exp = expected_total(res["rates"], req.days, req.travelers, [i["cost_pp"] for _, i in acts])
    add("Cost total matches an independent recalculation", plan.budget["total"] == exp, f"{plan.budget['total']} vs {exp}")
    add("Total equals the sum of line items", sum((l["amount"] for l in plan.budget["lines"]), D("0.00")) == plan.budget["total"])
    add("Within budget", plan.budget["total"] <= money(req.budget), f"{plan.budget['total']} of {money(req.budget)}")
    if req.accessibility: add("Step-free requirement respected", all(i["accessible"] is not False for _, i in acts))
    n = sum(c["passed"] for c in checks); return dict(checks=checks, passed=n, total=len(checks), score=pct(n, len(checks)))

# ---------- 4. LLM extraction accuracy (live: does Gemini understand the request?) ----------
CASES = [
 ("Plan 2 days in New York for 3 people with a USD 2000 budget. We like history.", dict(destination="New York", days=2, travelers=3, budget=2000, interests={"history"}, step_free=False)),
 ("Newyork, 2 days, 3 people, 2500, history", dict(destination="New York", days=2, travelers=3, budget=2500, interests={"history"}, step_free=False)),
 ("3 days in Lisbon for 2 people, 900 EUR, food and culture", dict(destination="Lisbon", days=3, travelers=2, budget=900, interests={"food", "culture"}, step_free=False)),
 ("One day in Porto for a couple. Budget 300 euros. We love food.", dict(destination="Porto", days=1, travelers=2, budget=300, interests={"food"}, step_free=False)),
 ("Lisbon trip, 4 days, 4 travelers, budget 1500, nature and history, we need step-free access", dict(destination="Lisbon", days=4, travelers=4, budget=1500, interests={"nature", "history"}, step_free=True)),
 ("I'm travelling solo to Porto for 2 days with 400 EUR. Interested in culture.", dict(destination="Porto", days=2, travelers=1, budget=400, interests={"culture"}, step_free=False)),
 ("New York, 3 days, family of 4, $3500, history and food", dict(destination="New York", days=3, travelers=4, budget=3500, interests={"history", "food"}, step_free=False)),
 ("2-day Lisbon holiday, 2 adults, 800 EUR budget, nightlife", dict(destination="Lisbon", days=2, travelers=2, budget=800, interests={"nightlife"}, step_free=False))]
FIELDS = ("destination", "days", "travelers", "budget", "interests", "step_free")
_n = lambda s: re.sub(r"[^a-z0-9]", "", str(s).lower())
def extracted(bot):
    """What the model actually passed to the tools (last values win)."""
    got = {}
    for m in bot.history:
        for c in (m.get("calls") or []) if m["role"] == "model" else []:
            a = c["args"]
            if c["name"] == "query_dataset": got.update(destination=a.get("destination"), interests=a.get("interests") or [], step_free=bool(a.get("step_free")))
            if c["name"] in ("estimate_costs", "draft_itinerary"): got.update({k: a[k] for k in ("days", "travelers", "budget") if k in a})
    return got
def compare(got, exp):
    def num(k, f):
        try: return f(got[k]) == exp[k]
        except (KeyError, TypeError, ValueError): return False
    return dict(destination=_n(got.get("destination")) == _n(exp["destination"]), days=num("days", lambda x: int(float(x))), travelers=num("travelers", lambda x: int(float(x))),
                budget=num("budget", float), interests={str(i).lower() for i in got.get("interests", [])} == exp["interests"], step_free=bool(got.get("step_free")) == exp["step_free"])
def extraction_accuracy(make_bot, cases=CASES, progress=None):
    rows, lat = [], []
    for n, (msg, exp) in enumerate(cases, 1):
        bot = make_bot(); t = time.perf_counter(); bot.chat(msg); dt = time.perf_counter() - t; lat.append(dt)
        ok = compare(extracted(bot), exp); rows.append(dict(message=msg[:60], correct_fields=f"{sum(ok.values())}/{len(FIELDS)}", all_correct=all(ok.values()), seconds=round(dt, 2), error=bot.last_error or "", **ok))
        if progress: progress(n, len(cases))
    f = sum(sum(r[k] for k in FIELDS) for r in rows)
    return dict(rows=rows, field_accuracy=pct(f, len(rows) * len(FIELDS)), case_accuracy=pct(sum(r["all_correct"] for r in rows), len(rows)), latency=latency_stats(lat))

# ---------- latency ----------
def engine_latency(n=30):
    sup, ms = Supervisor(), []
    for _ in range(n):
        for dest, d, t, b in (("Lisbon", 3, 2, 900), ("New York", 2, 3, 2000), ("Porto", 1, 2, 300)):
            t0 = time.perf_counter(); sup.plan(Request(dest, d, t, b, [])); ms.append((time.perf_counter() - t0) * 1000)
    return latency_stats(ms)
def session_latency(metrics):
    model = [m for m in metrics if m["kind"] == "model"]; cmd = [m for m in metrics if m["kind"] == "command"]
    tot = sum(m["total_s"] for m in model)
    return dict(model_turns=latency_stats([m["total_s"] for m in model]), command_turns=latency_stats([m["total_s"] for m in cmd]),
                model_share=pct(sum(m["model_s"] for m in model), tot), tool_share=pct(sum(m["tool_s"] for m in model), tot), errors=sum(m["kind"] == "error" for m in metrics))
def run_offline(): return dict(budget=budget_accuracy(), validator=validator_accuracy(), engine_ms=engine_latency())

def main():
    r = run_offline(); b, v, e = r["budget"], r["validator"], r["engine_ms"]
    print(f"Budget arithmetic accuracy : {b['accuracy']}%  ({b['correct']}/{b['cases']} cases)")
    print(f"Validator accuracy         : {v['accuracy']}%  precision {v['precision']}%  recall {v['recall']}%  (TP {v['tp']} FN {v['fn']} TN {v['tn']} FP {v['fp']})")
    for row in v["rows"]: print(f"   [{'ok' if row['correct'] else 'MISS'}] {row['case']}")
    print(f"Planning-engine latency    : mean {e['mean']:.1f} ms, p95 {e['p95']:.1f} ms")
    if "--live" in sys.argv:
        from atlas_chatbot import Atlas, GeminiBackend, load_env
        import os; load_env(); llm = GeminiBackend(api_key=os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"))
        x = extraction_accuracy(lambda: Atlas(llm, log_path=None), progress=lambda i, n: print(f"  live case {i}/{n}", end="\r"))
        print(f"\nLLM extraction accuracy    : fields {x['field_accuracy']}%  whole cases {x['case_accuracy']}%  | latency mean {x['latency']['mean']}s p95 {x['latency']['p95']}s")
        for row in x["rows"]: print(f"   [{'ok' if row['all_correct'] else 'MISS'}] {row['message']}  ({row['correct_fields']} fields, {row['seconds']}s) {row['error'][:80]}")

if __name__ == "__main__": main()
