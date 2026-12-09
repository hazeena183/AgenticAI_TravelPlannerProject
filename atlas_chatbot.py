"""Atlas: a tool-using travel-planning chatbot.
An LLM (Google Gemini API, function calling) plays the Supervisor from atlas_prompt.md. Its tools are thin wrappers over
trip_assistant.py (Research, Budget, Itinerary, Validator agents), so all arithmetic and checks run in Python.
Guardrails enforced in code, not just in the prompt: input validation, approval gate, export gate, no booking tools."""
from __future__ import annotations
import json, os, re, time
from dataclasses import dataclass, field
from decimal import Decimal as D
from pathlib import Path
from trip_assistant import DATA, Supervisor, Request, Plan, check_request, export, fm, money, render, Unsupported

HERE = Path(__file__).parent

def load_env(path=None):
    """Read KEY=value lines from a .env file next to this script (no extra package needed). Real env vars win."""
    p = Path(path) if path else HERE / ".env"
    if not p.exists(): return False
    for line in p.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1); os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return True

load_env()
MODEL = os.getenv("ATLAS_MODEL", "gemini-3.5-flash")   # any Gemini model that supports function calling
MAX_STEPS = 12

TOOLS = [
 {"name": "query_dataset", "description": "Look up attractions, rates, source and as-of date for a destination in the curated dataset. Call first.",
  "parameters": {"type": "object", "properties": {"destination": {"type": "string"}, "interests": {"type": "array", "items": {"type": "string"}}, "step_free": {"type": "boolean"}}, "required": ["destination"]}},
 {"name": "estimate_costs", "description": "Estimate stay, food, transport and activity costs from dataset rates. Returns the baseline cost without activities.",
  "parameters": {"type": "object", "properties": {"days": {"type": "integer"}, "travelers": {"type": "integer"}, "budget": {"type": "number"}, "activity_ids": {"type": "array", "items": {"type": "string"}}}, "required": ["days", "travelers", "budget"]}},
 {"name": "draft_itinerary", "description": "Build the day-wise schedule, estimate costs and run checks.",
  "parameters": {"type": "object", "properties": {"days": {"type": "integer"}, "travelers": {"type": "integer"}, "budget": {"type": "number"}, "start_date": {"type": "string", "description": "YYYY-MM-DD, optional"}}, "required": ["days", "travelers", "budget"]}},
 {"name": "validate_plan", "description": "Re-run all checks on the current plan.", "parameters": {"type": "object", "properties": {}}},
 {"name": "revise_itinerary", "description": "Automatically fix validation errors in the current plan.", "parameters": {"type": "object", "properties": {}}},
 {"name": "edit_plan", "description": "Apply a customer edit (add or remove an activity, or change the budget), then re-check.",
  "parameters": {"type": "object", "properties": {"operation": {"type": "string", "enum": ["add", "remove", "budget"]}, "activity_id": {"type": "string"}, "day": {"type": "integer"}, "budget": {"type": "number"}}, "required": ["operation"]}},
 {"name": "approve_plan", "description": "Mark the plan approved. Works only if the customer's latest message explicitly says approve and no errors remain.", "parameters": {"type": "object", "properties": {}}},
 {"name": "export_plan", "description": "Export the approved plan as a text summary (and PDF if available).", "parameters": {"type": "object", "properties": {}}},
]

def explicit_approval(text: str) -> bool:
    t = text.lower()
    if "?" in t or re.search(r"\b(not|don'?t|do not|can'?t|cannot|won'?t|never|before i)\b[^.!]{0,25}\bapprov", t): return False
    return bool(re.search(r"\bapprove(d)?\b", t))

INTENTS = {
    "approve": {"approve", "approved", "i approve", "approve plan", "approve the plan", "approve this plan", "yes approve", "yes i approve", "i approve this plan", "i approve the plan"},
    "cancel": {"cancel", "reject", "cancel plan", "cancel the plan", "cancel this plan", "reject plan", "reject the plan", "reject this plan", "start over", "discard", "discard plan", "new trip"},
    "quit": {"quit", "exit", "stop", "bye", "quit atlas", "exit atlas", "close"},
}
def intent(text: str):
    """Return 'approve' / 'cancel' / 'quit' only when the whole message is that command (so 'approve but change day 2' still goes to the model)."""
    t = " ".join(re.sub(r"[^a-z ]", " ", text.lower()).split())
    return next((k for k, v in INTENTS.items() if t in v), None)

@dataclass
class Session:
    sup: Supervisor
    base: dict | None = None; research: dict | None = None; req: Request | None = None; plan: Plan | None = None
    last_user: str = ""; out_stem: str = "atlas_itinerary"

def view(plan: Plan) -> dict:
    n, cur = plan.req.travelers, plan.research["currency"]; r = plan.req
    days = {}
    for d, items in plan.schedule.items():
        days[d] = [dict(id=i["id"], name=i["name"], start=fm(i["start"]), end=fm(i["end"]), area=i["area"],
                        source="suggested lunch break (generated)" if i["kind"] == "meal" else "dataset attraction",
                        est_cost=str(money(n * D(str(i["cost_pp"])))) if i["kind"] == "activity" else None,
                        hours=(f"{i['opens']}-{i['closes']}" if i.get("opens") else "unknown") if i["kind"] == "activity" else None,
                        step_free={True: "yes", False: "no", None: "unverified"}[i.get("accessible")] if i["kind"] == "activity" else None)
                   for i in sorted(items, key=lambda x: x["start"])]
    total = plan.budget["total"]
    return dict(currency=cur, start_date=r.start_date, days=days, estimates_note="all costs are estimates",
                cost_lines=[dict(item=l["item"], amount=str(l["amount"]), basis=l["basis"]) for l in plan.budget["lines"]],
                total=str(total), budget=str(money(r.budget)), within_budget=total <= money(r.budget),
                issues=[dict(severity=i.sev, code=i.code, message=i.msg) for i in plan.issues], changes_made=plan.notes,
                approved=plan.approved, source=plan.research["source"], as_of=plan.research["as_of"])

class Tools:
    def __init__(self, s: Session): self.s = s
    @staticmethod
    def _norm(x):
        """Gemini returns every JSON number as a float (2.0); turn whole floats back into ints."""
        if isinstance(x, float) and x.is_integer(): return int(x)
        if isinstance(x, dict): return {k: Tools._norm(v) for k, v in x.items()}
        if isinstance(x, (list, tuple)): return [Tools._norm(v) for v in x]
        return x
    def run(self, name, args):
        try: return getattr(self, name)(**self._norm(args or {}))
        except (ValueError, Unsupported) as e: return {"error": str(e)}
        except TypeError as e: return {"error": f"Bad tool arguments: {e}"}
        except AttributeError: return {"error": f"Unknown tool {name}"}
    def _need_research(self):
        if not self.s.research: raise ValueError("Call query_dataset first.")
    def _req(self, days, travelers, budget, start_date=None):
        b = self.s.base; r = Request(b["destination"], days, travelers, budget, b["interests"], start_date or None, b["step_free"])
        errs = check_request(r)
        if errs: raise ValueError(" ".join(errs))
        r.budget = float(r.budget); return r
    def _need_plan(self):
        if not self.s.plan: raise ValueError("No plan yet. Call draft_itinerary first.")
        return self.s.plan
    def query_dataset(self, destination, interests=None, step_free=False):
        if not str(destination).strip(): raise ValueError("Destination is required.")
        probe = Request(destination, 1, 1, 1.0, interests or [], None, bool(step_free))
        res = self.s.sup.research.run(probe)
        self.s.research, self.s.plan, self.s.req = res, None, None
        self.s.base = dict(destination=res["destination"], interests=[i.lower() for i in (interests or [])], step_free=bool(step_free))
        return dict(destination=res["destination"], currency=res["currency"], source=res["source"], as_of=res["as_of"], notes=res["notes"], rates=res["rates"],
                    attractions=[dict(id=a["id"], name=a["name"], category=a["category"], area=a["area"], cost_pp=a["cost_pp"], duration_min=a["duration_min"],
                                      hours=f"{a['opens']}-{a['closes']}" if a["opens"] else "unknown", step_free={True: "yes", False: "no", None: "unverified"}[a["accessible"]]) for a in res["attractions"]])
    def estimate_costs(self, days, travelers, budget, activity_ids=None):
        self._need_research(); req = self._req(days, travelers, budget); res = self.s.research
        ids = activity_ids if activity_ids is not None else [i for v in (self.s.plan.selection.values() if self.s.plan else []) for i in v]
        known = {a["id"] for a in res["all"]}
        if any(i not in known for i in ids): raise ValueError("One or more activity ids are not in the dataset.")
        b = self.s.sup.budget.run(req, res, ids); total = b["total"]
        base = total - sum((l["amount"] for l in b["lines"] if l["kind"] == "activity"), D("0.00"))
        return dict(currency=res["currency"], lines=[dict(item=l["item"], amount=str(l["amount"]), basis=l["basis"]) for l in b["lines"]], total=str(total),
                    baseline_without_activities=str(base), budget=str(money(req.budget)), within_budget=total <= money(req.budget),
                    note="estimates from dataset rates", source=res["source"], as_of=res["as_of"])
    def draft_itinerary(self, days, travelers, budget, start_date=None):
        self._need_research(); req = self._req(days, travelers, budget, start_date)
        plan = Plan(req, self.s.research, self.s.sup.itin.draft(req, self.s.research))
        self.s.sup.rebuild(plan, auto=False); self.s.req, self.s.plan = req, plan; return view(plan)
    def validate_plan(self): p = self._need_plan(); self.s.sup.rebuild(p, auto=False); return view(p)
    def revise_itinerary(self): p = self._need_plan(); self.s.sup.revise(p); return view(p)
    def edit_plan(self, operation, activity_id=None, day=None, budget=None):
        p = self._need_plan()
        if operation not in ("add", "remove", "budget"): raise ValueError("operation must be add, remove or budget.")
        self.s.sup.edit(p, operation, activity_id.upper() if activity_id else None, day, budget); return view(p)
    def approve_plan(self):
        p = self._need_plan()
        if not explicit_approval(self.s.last_user): return {"error": "The customer has not explicitly approved in their latest message. Ask them to confirm by saying 'approve'."}
        if not self.s.sup.approve(p): return {"error": "Cannot approve while errors remain.", "issues": view(p)["issues"]}
        return {"approved": True}
    def export_plan(self):
        p = self._need_plan()
        if not p.approved: return {"error": "Plan is not approved yet."}
        return {"files": [str(x) for x in export(p, self.s.out_stem)]}

def split_log(text: str):
    m = re.search(r"\[Intent:.*?\]", text, re.S); log = m.group(0) if m else ""
    return re.sub(r"\[Intent:.*?\]", "", text, flags=re.S).strip(), log

@dataclass
class Turn:
    text: str; calls: list; raw: object = None   # calls: [{"id", "name", "args"}]

TRANSIENT = ("429", "500", "503", "504", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "DEADLINE", "INTERNAL", "OVERLOADED", "HIGH DEMAND")
MISSING = ("404", "NOT_FOUND")

def with_retry(call, models, attempts=5, base=2.0, sleep=time.sleep, notify=print):
    """Call call(model). Busy server (503/429): wait and retry, then try the next model. Unknown model (404): next model at once."""
    last = busy = None   # busy: the last "server busy" error, which is more useful to report than a later 404
    for m in models:
        for i in range(attempts):
            try: return call(m)
            except Exception as e:
                last, msg = e, str(e).upper()
                if any(k in msg for k in TRANSIENT): busy = e
                if any(k in msg for k in MISSING): break
                if not any(k in msg for k in TRANSIENT): raise
                if i < attempts - 1:
                    notify(f"  (Gemini is busy on {m}; retrying in {base * 2 ** i:.0f}s...)"); sleep(base * 2 ** i)
        else:
            if m != models[-1]: notify(f"  (switching to fallback model {models[models.index(m) + 1]})")
    raise busy or last

class GeminiBackend:
    """Thin adapter over the google-genai SDK: manual function-calling loop (no automatic execution)."""
    def __init__(self, api_key=None, model=MODEL, client=None):
        from google import genai
        from google.genai import types
        self.types, self.model = types, model
        fb = [m.strip() for m in os.getenv("ATLAS_FALLBACK_MODELS", "gemini-3.5-flash-lite,gemini-2.5-flash").split(",") if m.strip()]
        self.models = list(dict.fromkeys([model] + fb))
        self.client = client or genai.Client(api_key=api_key or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"))
    def _decls(self, tools):
        out = []
        for t in tools:
            d = {"name": t["name"], "description": t["description"]}
            if t["parameters"].get("properties"): d["parameters"] = t["parameters"]   # Gemini rejects empty OBJECT schemas
            out.append(d)
        return [self.types.Tool(function_declarations=out)]
    def _contents(self, history):
        T, out = self.types, []
        for m in history:
            if m["role"] == "user": out.append(T.Content(role="user", parts=[T.Part(text=m["text"])]))
            elif m["role"] == "model": out.append(m["raw"] or T.Content(role="model", parts=[T.Part(text=m["text"] or "")]))   # keep the original content (preserves thought signatures)
            else: out.append(T.Content(role="user", parts=[T.Part.from_function_response(name=r["name"], response={"result": json.loads(json.dumps(r["response"], default=str))}) for r in m["results"]]))
        return out
    def generate(self, system, history, tools):
        T = self.types
        cfg = T.GenerateContentConfig(system_instruction=system, tools=self._decls(tools), temperature=0.3,
                                      automatic_function_calling=T.AutomaticFunctionCallingConfig(disable=True))
        contents = self._contents(history)
        resp = with_retry(lambda m: self.client.models.generate_content(model=m, contents=contents, config=cfg), self.models)
        content = resp.candidates[0].content if resp.candidates else None
        parts = (content.parts or []) if content else []
        text = "".join(p.text for p in parts if getattr(p, "text", None) and not getattr(p, "thought", False))
        calls = [{"id": f"call{i}", "name": p.function_call.name, "args": dict(p.function_call.args or {})} for i, p in enumerate(parts) if getattr(p, "function_call", None)]
        return Turn(text, calls, content)

def split_log(text: str):
    m = re.search(r"\[Intent:.*?\]", text, re.S); log = m.group(0) if m else ""
    return re.sub(r"\[Intent:.*?\]", "", text, flags=re.S).strip(), log

class Atlas:
    def __init__(self, llm, data=DATA, log_path="atlas_log.jsonl"):
        self.llm, self.log_path, self.last_error = llm, log_path, None
        self.quit_requested = self.approved_now = False; self.show_file_names = True; self.metrics = []
        self.s = Session(Supervisor(data)); self.tools = Tools(self.s); self.history = []
        self.template = (HERE / "atlas_prompt.md").read_text(encoding="utf-8")
    def system(self):
        db = self.s.sup.research.db; names = ", ".join(f"{k} ({v.get('currency', db['meta']['currency'])})" for k, v in db["destinations"].items())
        req = json.dumps(self.s.base | ({"days": self.s.req.days, "travelers": self.s.req.travelers, "budget": self.s.req.budget, "start_date": self.s.req.start_date} if self.s.req else {})) if self.s.base else "none yet"
        return (self.template.replace("{{trip_request}}", req).replace("{{travel_dataset}}", f"supported destinations: {names}; source: {db['meta']['source']}; as of {db['meta']['as_of']}")
                .replace("{{source}}", db["meta"]["source"]).replace("{{as_of}}", db["meta"]["as_of"]))
    def reset(self):
        self.s = Session(self.s.sup, out_stem=self.s.out_stem); self.tools = Tools(self.s); self.history = []
    def _write_log(self, user, reply, internal):
        if self.log_path:
            with open(self.log_path, "a", encoding="utf-8") as f: f.write(json.dumps(dict(ts=time.time(), user=user, reply=reply[:300], internal=internal)) + "\n")
    def _command(self, cmd, text):
        """Typed approve / cancel / quit are handled by code, not the model: reliable, instant, and not affected by API outages."""
        if cmd == "quit":
            self.quit_requested = True; reply = "Goodbye! Atlas is closing. Thanks for planning with me."
        elif cmd == "cancel":
            self.reset(); reply = "Your plan has been cancelled and discarded. Enter new trip details whenever you're ready."
        else:
            p = self.s.plan
            if not p: reply = "There is no plan to approve yet. Please enter your trip details first."
            else:
                self.s.last_user = text; r = self.tools.approve_plan()
                if "error" in r:
                    bad = [i["message"] for i in r.get("issues", []) if i["severity"] == "error"]
                    reply = "I can't approve this plan yet" + (" because of these problems:\n" + "\n".join(f"- {m}" for m in bad[:5]) if bad else ".") + "\n\nType a change (for example, 'remove N03' or a higher budget) and I'll re-check it, or type cancel to start over."
                else:
                    files = self.tools.export_plan().get("files", []); self.approved_now = True
                    reply = "Your plan is approved. Here is your final itinerary:\n\n" + render(p)
                    if self.show_file_names and files: reply += "\n\nSaved files: " + ", ".join(Path(f).name for f in files)
                    reply += "\n\nType cancel to start a new plan, or quit to exit."
                    self.history += [{"role": "user", "text": text}, {"role": "model", "text": "The customer approved the plan and it was exported.", "calls": [], "raw": None}]
        self._write_log(text, reply, f"[Intent: {cmd} | Action taken: local_command | Status: {'approved' if self.approved_now else cmd}]")
        return reply
    def _record(self, kind, t0, m):
        self.metrics.append(dict(turn=len(self.metrics) + 1, kind=kind, total_s=round(time.perf_counter() - t0, 3), model_s=round(m["model_s"], 3),
                                 tool_s=round(m["tool_s"], 3), llm_calls=m["llm_calls"], tool_calls=m["tool_calls"]))
    def chat(self, user_text: str) -> str:
        """One customer turn. Latency is recorded per turn in self.metrics (total, time in the model incl. retry waits, time in tools)."""
        t0 = time.perf_counter(); m = dict(model_s=0.0, tool_s=0.0, llm_calls=0, tool_calls=0)
        self.last_error = None; self.approved_now = False
        cmd = intent(user_text)
        if cmd:
            reply = self._command(cmd, user_text); self._record("command", t0, m); return reply
        mark = len(self.history); self.s.last_user = user_text; self.history.append({"role": "user", "text": user_text})
        try:
            for _ in range(MAX_STEPS):
                t = time.perf_counter(); turn = self.llm.generate(self.system(), self.history, TOOLS); m["model_s"] += time.perf_counter() - t; m["llm_calls"] += 1
                self.history.append({"role": "model", "text": turn.text, "calls": turn.calls, "raw": turn.raw})
                if not turn.calls: text = turn.text or "Sorry, I couldn't produce a response. Could you rephrase?"; break
                t = time.perf_counter()
                results = [{"id": c["id"], "name": c["name"], "response": self.tools.run(c["name"], c["args"])} for c in turn.calls]
                m["tool_s"] += time.perf_counter() - t; m["tool_calls"] += len(results)
                self.history.append({"role": "tool", "results": results})
            else: text = "I couldn't finish that request. Could you rephrase or simplify it?"
        except Exception as e:
            del self.history[mark:]; self.last_error = f"{type(e).__name__}: {e}"; self._record("error", t0, m)
            return "Sorry, something went wrong on my side. Please try again."
        reply, log = split_log(text); self._write_log(user_text, reply, log); self._record("model", t0, m)
        return reply

def hint(err: str) -> str:
    e = err.lower()
    if "503" in e or "unavailable" in e or "high demand" in e: return "Google's servers are busy. Atlas already retried and tried fallback models. Wait a minute and send your message again."
    if "404" in e or "not_found" in e or "not found" in e: return "Model name not available for your key. Try another model, e.g. ATLAS_MODEL=gemini-3.5-flash-lite in your .env file"
    if "api key" in e or "401" in e or "403" in e or "permission" in e or "unauthenticated" in e: return "Check that GEMINI_API_KEY is correct and the Gemini API is enabled for it."
    if "429" in e or "quota" in e or "resource_exhausted" in e: return "Rate limit or quota reached. Wait a minute and retry, or use another model."
    if "timeout" in e or "connect" in e or "network" in e: return "Network problem. Check your internet connection or proxy."
    return "Copy the error details above and share them to get help."

def launch_web():
    """Default start-up: open the browser interface (Streamlit, or the simple built-in server if Streamlit isn't installed)."""
    import importlib.util, subprocess, sys
    if importlib.util.find_spec("streamlit"):
        print("Starting the web interface. Click the 'Local URL' link shown below (usually http://localhost:8501).\nPress Ctrl+C here to stop it.\n")
        raise SystemExit(subprocess.call([sys.executable, "-m", "streamlit", "run", str(HERE / "app.py"), "--server.headless=true", "--browser.gatherUsageStats=false"]))
    print("Streamlit is not installed (pip install streamlit), so starting the simple web version instead.")
    from atlas_server import main as web_main; web_main(); raise SystemExit(0)

def main():
    import sys
    if "--cli" not in sys.argv: launch_web()   # terminal chat only when you ask for it: python atlas_chatbot.py --cli
    key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not key:
        import getpass
        print("No GEMINI_API_KEY found (env var or .env file). You can paste it now; it is used for this session only and is not saved.")
        key = getpass.getpass("Gemini API key (hidden while typing): ").strip()
        if not key: raise SystemExit("No key entered.")
    try: bot = Atlas(GeminiBackend(api_key=key))
    except ImportError: raise SystemExit("Install the SDK first:  pip install google-genai")
    print("Atlas travel planner. Estimates only; nothing is booked. Commands: /trace (tool calls), /retry (resend your last message), /quit.\n")
    print("Atlas: Hi, I'm Atlas. Tell me your destination, trip length, group size, budget and interests, and I'll draft an itinerary.")
    last_msg = None
    while True:
        try: u = input("\nYou: ").strip()
        except (EOFError, KeyboardInterrupt): break
        if not u: continue
        if u.lower() in ("/quit", "quit", "exit", "/exit"): break
        if u == "/trace": [print(t) for t in bot.s.sup.trace]; continue
        if u == "/retry":
            if not last_msg: print("Nothing to retry yet."); continue
            u = last_msg
        last_msg = u
        print("\nAtlas:", bot.chat(u))
        if bot.quit_requested: break
        if bot.last_error: print("\n[error details]", bot.last_error, "\n[hint]", hint(bot.last_error))

if __name__ == "__main__": main()
