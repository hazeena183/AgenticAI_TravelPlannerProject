"""Streamlit interface for Atlas.   Run:  streamlit run app.py
One text box for the customer. Type trip details, then 'approve', 'cancel' or 'quit'.
The sidebar shows LATENCY (per reply) and ACCURACY (live plan audit + test suites)."""
import os, sys, threading, uuid
from pathlib import Path
import streamlit as st

HERE = Path(__file__).parent; sys.path.insert(0, str(HERE)); EXPORTS = HERE / "exports"; EXPORTS.mkdir(exist_ok=True)
st.set_page_config(page_title="Atlas Travel Planner", page_icon="🧭", layout="wide")
REQUIRED = ["atlas_chatbot.py", "trip_assistant.py", "atlas_prompt.md", "sample_dataset.json"]
_missing = [f for f in REQUIRED if not (HERE / f).exists()]
if _missing:   # friendly message instead of a traceback
    st.error("These required files are missing from the folder that contains app.py:\n\n" + "\n".join(f"- {f}" for f in _missing) + f"\n\nFolder checked: {HERE}")
    st.stop()
from atlas_chatbot import Atlas, GeminiBackend, view, hint
try: import evaluation as ev      # optional: powers the latency and accuracy panels
except ModuleNotFoundError: ev = None
GREETING = "Hi, I'm Atlas. Please enter your trip details in the box below: destination, number of days, group size, budget and interests."
@st.cache_resource
def backend(key): return GeminiBackend(api_key=key)

def esc(t): return str(t).replace("$", "\\$")   # stop Streamlit treating $...$ as maths

def init(key):
    ss = st.session_state
    if "bot" not in ss:
        ss.sid = uuid.uuid4().hex
        ss.bot = Atlas(backend(key), log_path=str(HERE / "atlas_log.jsonl")); ss.bot.s.out_stem = str(EXPORTS / ss.sid); ss.bot.show_file_names = False
        ss.msgs = [dict(role="assistant", text=GREETING, kind="")]; ss.quit = False; ss.offline = None; ss.live = None

def handle(prompt):
    ss, bot = st.session_state, st.session_state.bot
    ss.msgs.append(dict(role="user", text=prompt, kind=""))
    with st.spinner("Atlas is thinking…"): reply = bot.chat(prompt)
    ss.msgs.append(dict(role="assistant", text=reply, kind="approved" if bot.approved_now else ""))
    if bot.last_error: ss.msgs.append(dict(role="assistant", text=f"Details: {bot.last_error[:500]}\n{hint(bot.last_error)}", kind="error"))
    if bot.quit_requested: ss.quit = True

def show_messages():
    for m in st.session_state.msgs:
        with st.chat_message(m["role"]):
            if m["kind"] == "approved": st.success("Plan approved. Final itinerary:"); st.code(m["text"], language=None)
            elif m["kind"] == "error": st.error(m["text"])
            else: st.markdown(esc(m["text"]))

def show_plan(bot):
    st.subheader("Your itinerary")
    p = bot.s.plan
    if not p: st.info("Your draft plan will appear here."); return
    v = view(p); cur = v["currency"]
    (st.success if v["approved"] else st.warning)("Approved" if v["approved"] else "Draft, awaiting approval. Type approve to finalize.")
    for d, items in v["days"].items():
        st.markdown(f"**Day {d}**")
        for i in items:
            cost = f" · est. {i['est_cost']} {cur}" if i["est_cost"] is not None else ""
            hrs = f" · hours {i['hours']}" if i["hours"] else ""
            st.markdown(esc(f"`{i['start']}-{i['end']}` {i['name']} ({i['area']}){cost}{hrs}"))
    st.markdown("**Cost estimate**")
    rows = [{"Item": l["item"], "Amount (est.)": f"{l['amount']} {cur}"} for l in v["cost_lines"]] + [{"Item": f"TOTAL (budget {v['budget']})", "Amount (est.)": f"{v['total']} {cur}"}]
    st.table(rows)
    for i in v["issues"]: (st.error if i["severity"] == "error" else st.warning)(i["message"])
    for c in v["changes_made"]: st.caption("• " + c)
    st.caption(f"Source: {v['source']} (as of {v['as_of']}). Schedules are suggestions. Nothing is booked.")
    if v["approved"]:
        for ext, mime in (("txt", "text/plain"), ("pdf", "application/pdf")):
            f = EXPORTS / f"{st.session_state.sid}.{ext}"
            if f.exists(): st.download_button(f"Download {ext.upper()}", f.read_bytes(), file_name=f"itinerary.{ext}", mime=mime, key=f"dl_{ext}")

def show_offline(r):
    b, v, e = r["budget"], r["validator"], r["engine_ms"]
    st.metric("Budget arithmetic accuracy", f"{b['accuracy']}%", f"{b['correct']}/{b['cases']} cases")
    st.metric("Validator accuracy", f"{v['accuracy']}%", f"precision {v['precision']}% · recall {v['recall']}%")
    st.metric("Planning engine latency (mean)", f"{e['mean']:.2f} ms", f"p95 {e['p95']:.2f} ms")
    st.dataframe([{"case": x["case"], "expected": x["expected"], "result": "✅" if x["correct"] else "❌"} for x in v["rows"]], hide_index=True, use_container_width=True)

def show_live(x):
    st.metric("LLM extraction accuracy (fields)", f"{x['field_accuracy']}%"); st.metric("Whole requests understood", f"{x['case_accuracy']}%")
    st.metric("Mean latency per request", f"{x['latency']['mean']:.2f} s", f"p95 {x['latency']['p95']:.2f} s")
    st.dataframe([{"request": r["message"], "fields": r["correct_fields"], "seconds": r["seconds"], "error": r["error"][:60]} for r in x["rows"]], hide_index=True, use_container_width=True)

def sidebar(bot, key):
    ss = st.session_state
    if ev is None:
        st.sidebar.warning("evaluation.py was not found next to app.py, so the latency and accuracy panels are turned off. Copy evaluation.py into the same folder and refresh the page."); return
    with st.sidebar:
        st.header("📊 Latency")
        sl = ev.session_latency(bot.metrics); mt = sl["model_turns"]
        if mt["n"]:
            last = [m for m in bot.metrics if m["kind"] == "model"][-1]
            a, b = st.columns(2); a.metric("Last reply", f"{last['total_s']:.2f} s"); b.metric("Average", f"{mt['mean']:.2f} s")
            a.metric("p95", f"{mt['p95']:.2f} s"); b.metric("Slowest", f"{mt['max']:.2f} s")
            st.caption(f"Time split: Gemini {sl['model_share']}% · planning tools {sl['tool_share']}%. Gemini time includes retry waits. Failed turns: {sl['errors']}.")
        else: st.caption("Send a message to see response times.")
        if sl["command_turns"]["n"]: st.caption(f"Typed commands (approve/cancel/quit) averaged {sl['command_turns']['mean'] * 1000:.1f} ms.")
        if bot.metrics: st.dataframe(list(reversed(bot.metrics[-10:])), hide_index=True, use_container_width=True)
        st.header("✅ Accuracy")
        if bot.s.plan:
            q = ev.plan_quality(bot.s.plan); st.metric("Current plan audit", f"{q['score']}%", f"{q['passed']}/{q['total']} checks passed")
            for c in q["checks"]: st.markdown(esc(f"{'✅' if c['passed'] else '❌'} {c['check']}" + (f" ({c['detail']})" if c["detail"] and not c["passed"] else "")))
        else: st.caption("Create a plan to audit it.")
        with st.expander("Run accuracy tests"):
            st.caption("Offline tests use no API calls. The live test sends 8 requests to Gemini.")
            if st.button("Run offline tests", key="btn_offline"): ss.offline = ev.run_offline()
            if ss.offline: show_offline(ss.offline)
            if st.button("Run live extraction test (Gemini)", key="btn_live"):
                prog = st.progress(0.0, text="Running…")
                ss.live = ev.extraction_accuracy(lambda: Atlas(backend(key), log_path=None), progress=lambda i, n: prog.progress(i / n, text=f"Request {i}/{n}")); prog.empty()
            if ss.live: show_live(ss.live)
        with st.expander("How accuracy is measured"):
            st.markdown("- **Plan audit:** re-checks the plan on screen independently (overlaps, opening hours, travel time, duplicates, cost recalculation, budget).\n"
                        "- **Budget arithmetic:** 270 combinations compared with an independent formula.\n"
                        "- **Validator:** 12 injected faults must be caught and 5 clean plans must raise no errors.\n"
                        "- **LLM extraction:** does Gemini pass the right destination, days, travelers, budget, interests and access need to the tools?\n\n"
                        "Scores describe this sample dataset and these test cases, not real-world prices or availability.")

def main():
    st.title("🧭 Atlas Travel Planner")
    st.caption("Enter your trip details, review the draft itinerary, then type **approve** to finalize it. All costs are estimates; nothing is booked or paid.")
    key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    if not key:
        key = st.sidebar.text_input("Gemini API key (not saved)", type="password")
        if not key: st.info("Add GEMINI_API_KEY to your .env file, or paste the key in the sidebar to start."); st.stop()
    init(key); ss = st.session_state; bot = ss.bot
    prompt = st.chat_input("Enter your trip details: destination, number of days, group size, budget and interests", disabled=ss.quit)
    if prompt: handle(prompt)
    left, right = st.columns(2)
    with left:
        with st.container(height=520): show_messages()
        st.caption("You can also type: **approve** to approve the plan · **cancel** to discard it · **quit** to exit")
    with right: show_plan(bot)
    sidebar(bot, key)
    if ss.quit:
        st.success("Atlas has stopped. Goodbye! You can close this tab. To plan another trip, run: streamlit run app.py")
        threading.Timer(2.0, os._exit, args=[0]).start()

main()
