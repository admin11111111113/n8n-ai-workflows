"""End-to-end tests for the n8n AI workflows.

Fires the sample payloads from ../samples at the production webhooks of a
running n8n instance (workflows imported and published) and asserts the
shape and the business logic of every response. Real LLM calls are made
(Groq), so results vary slightly between runs; the asserts check structure
and the decisions that must be stable (hot vs cold lead, email category,
dedupe on the second RSS run, agent math).

Usage:
    python -X utf8 tests/run_tests.py [--base http://localhost:5679]

Responses are saved to tests/results/*.json as evidence.
"""
import argparse
import json
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "samples"
RESULTS = Path(__file__).resolve().parent / "results"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def post(base, path, payload, timeout=180):
    req = urllib.request.Request(
        f"{base}/webhook/{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    t0 = time.time()
    with OPENER.open(req, timeout=timeout) as r:
        body = json.loads(r.read().decode("utf-8"))
        return r.status, body, round(time.time() - t0, 2)


def sample(name):
    return json.loads((SAMPLES / name).read_text(encoding="utf-8"))


def save(name, data):
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / name).write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


class Check:
    def __init__(self):
        self.passed = 0
        self.failed = []

    def ok(self, cond, label):
        if cond:
            self.passed += 1
            print(f"  PASS  {label}")
        else:
            self.failed.append(label)
            print(f"  FAIL  {label}")


def test_leads(base, c):
    print("\n[1] Lead intake & qualification")
    for fname, expect_hot in (("lead_hot.json", True), ("lead_cold.json", False)):
        status, body, secs = post(base, "lead-intake", sample(fname))
        save(f"lead_{'hot' if expect_hot else 'cold'}.response.json", body)
        print(f"  {fname}: HTTP {status} in {secs}s, score={body.get('score')}, route={body.get('route')}")
        c.ok(status == 200, f"{fname}: HTTP 200")
        for key in ("lead_id", "score", "route", "lead", "reply_draft", "stored"):
            c.ok(key in body, f"{fname}: has '{key}'")
        c.ok(isinstance(body.get("score"), int) and 1 <= body["score"] <= 10, f"{fname}: score int 1..10")
        c.ok(body.get("route") == ("hot" if expect_hot else "cold"), f"{fname}: routed {'hot' if expect_hot else 'cold'}")
        c.ok((body.get("score", 0) >= 7) == expect_hot, f"{fname}: score consistent with route")
        lead = body.get("lead") or {}
        for key in ("name", "email", "company", "need", "budget", "timeline"):
            c.ok(key in lead, f"{fname}: lead.{key} extracted")
        c.ok(len(body.get("reply_draft") or "") > 40, f"{fname}: reply draft written")
        c.ok(body.get("stored") is True, f"{fname}: stored in Data Table")
        if expect_hot:
            c.ok("telegram" in body and "HOT LEAD" in (body["telegram"].get("text") or ""), "hot lead: Telegram message built")


def test_triage(base, c):
    print("\n[2] Email triage")
    cases = {
        "email_support.json": "support",
        "email_sales.json": "sales",
        "email_invoice.json": "invoice",
        "email_spam.json": "spam",
    }
    for fname, expected in cases.items():
        status, body, secs = post(base, "email-triage", sample(fname))
        save(f"triage_{expected}.response.json", body)
        print(f"  {fname}: HTTP {status} in {secs}s, category={body.get('category')}, action={body.get('action')}")
        c.ok(status == 200, f"{fname}: HTTP 200")
        c.ok(body.get("category") == expected, f"{fname}: category == {expected}")
        c.ok(body.get("sentiment") in ("positive", "neutral", "negative"), f"{fname}: sentiment enum")
        c.ok(isinstance(body.get("entities"), dict), f"{fname}: entities object")
        c.ok(isinstance(body.get("action"), str), f"{fname}: action set by branch")
        if expected == "support":
            c.ok(len(body.get("draft_reply") or "") > 60, "support: draft reply generated")
        if expected == "sales":
            c.ok(body.get("crm", {}).get("seats") == 40, "sales: seats=40 extracted to CRM record")
            deadline = body.get("crm", {}).get("decision_deadline") or ""
            c.ok(deadline > time.strftime("%Y-%m-%d"), f"sales: 'end of January' resolved to a future date ({deadline})")
        if expected == "invoice":
            inv = body.get("invoice") or {}
            c.ok(inv.get("invoice_number") == "INV-2026-11873", "invoice: number")
            c.ok(abs(float(inv.get("total") or 0) - 111.0) < 0.01, "invoice: total 111.00")
            c.ok(inv.get("currency") == "USD", "invoice: currency USD")
            c.ok(inv.get("due_date") == "2026-12-15", "invoice: due date ISO")
            c.ok(inv.get("line_items_sum_matches") is True, "invoice: line items add up to subtotal")
        if expected == "spam":
            c.ok(body.get("action") == "discard", "spam: discarded")


def test_jobs(base, c):
    print("\n[3] RSS job monitor (cache reset, then run twice to prove dedupe)")
    status, first, secs = post(base, "job-monitor/run", {"reset_cache": True}, timeout=300)
    save("jobs_run1.response.json", first)
    print(f"  run 1: HTTP {status} in {secs}s, feed={first.get('feed_items')}, new={first.get('new_items')}, top={len(first.get('top') or [])}")
    c.ok(status == 200, "run 1: HTTP 200")
    c.ok(isinstance(first.get("feed_items"), int) and first["feed_items"] > 0, "run 1: feed read")
    c.ok(isinstance(first.get("new_items"), int), "run 1: new_items counted")
    c.ok(first.get("new_items", 0) > 0, "run 1: fresh cache -> new items found")
    if first.get("new_items", 0) > 0:
        top = first.get("top") or []
        c.ok(0 < len(top) <= 5, "run 1: top list 1..5")
        c.ok(all(isinstance(t.get("score"), int) and t.get("link") for t in top), "run 1: each top item has score+link")
        c.ok(top == sorted(top, key=lambda t: -t["score"]), "run 1: sorted by score")
        c.ok("Job digest" in (first.get("telegram", {}).get("text") or ""), "run 1: Telegram digest built")
    status, second, secs = post(base, "job-monitor/run", {}, timeout=300)
    save("jobs_run2.response.json", second)
    print(f"  run 2: HTTP {status} in {secs}s, feed={second.get('feed_items')}, new={second.get('new_items')}")
    c.ok(status == 200, "run 2: HTTP 200")
    c.ok(second.get("new_items") == 0, "run 2: dedupe -> 0 new items")


def test_agent(base, c):
    print("\n[4] AI agent with tools")
    status, body, secs = post(base, "ai-agent", sample("agent_question.json"), timeout=240)
    save("agent.response.json", body)
    print(f"  HTTP {status} in {secs}s, tools={body.get('tools_used')}")
    print("  answer:", (body.get("answer") or "")[:300].replace("\n", " "))
    c.ok(status == 200, "agent: HTTP 200")
    c.ok(len(body.get("answer") or "") > 20, "agent: answer text")
    tools = body.get("tools_used") or []
    c.ok(any("rate" in t.lower() or "http" in t.lower() for t in tools), "agent: used the exchange-rate HTTP tool")
    c.ok(any("calc" in t.lower() for t in tools), "agent: used the calculator tool")
    c.ok("1487.5" in (body.get("answer") or "").replace(",", ""), "agent: EUR total incl. VAT = 1487.50")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:5679")
    ap.add_argument("--only", choices=["leads", "triage", "jobs", "agent"])
    ap.add_argument("--pause", type=float, default=30, help="seconds between groups (LLM rate limits)")
    a = ap.parse_args()
    c = Check()
    tests = {"leads": test_leads, "triage": test_triage, "jobs": test_jobs, "agent": test_agent}
    first = True
    for name, fn in tests.items():
        if a.only and a.only != name:
            continue
        if not first:
            time.sleep(a.pause)  # Groq free tier: 8k tokens/minute, let the window roll over
        first = False
        try:
            fn(a.base, c)
        except Exception as e:  # network / HTTP errors count as failures
            c.failed.append(f"{name}: exception {e!r}")
            print(f"  FAIL  {name}: exception {e!r}")
    print(f"\n{c.passed} passed, {len(c.failed)} failed")
    for f in c.failed:
        print("  -", f)
    sys.exit(1 if c.failed else 0)


if __name__ == "__main__":
    main()
