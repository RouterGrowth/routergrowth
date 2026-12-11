
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from tests.test_mcp import payload_of, tool

T0 = datetime(2026, 11, 23, 9, 0, tzinfo=timezone.utc)

ROWS = [
    {"name": "Camille Martin", "title": "Head of Sales", "company": "Lumio",
     "linkedin_url": "https://www.linkedin.com/in/camille-martin", "email": "camille@lumio.example"},
    {"name": "Julien Lefevre", "title": "VP Sales", "company": "Datapulse",
     "linkedin_url": "https://www.linkedin.com/in/julien-lefevre", "email": "julien@datapulse.example"},
    {"name": "Sophie Bernard", "title": "Sales Director", "company": "Orkest",
     "linkedin_url": "https://www.linkedin.com/in/sophie-bernard"},
]

SEQUENCE = {
    "table": "heads-of-sales-fr",
    "per_day": 20,
    "sending": "first_day",
    "email": {"inbox_id": "me@acme.example"},
    "steps": [
        {"channel": "linkedin.invite", "writer": "template",
         "text": "Hi {first name}, I work on prospecting tools for sales leaders at companies like {company}."},
        {"channel": "linkedin.message", "writer": "ai", "after": "accepted", "wait_days": 1, "give_up_days": 14,
         "instructions": "Thank them, ask one question. Under 300 characters."},
        {"channel": "email", "writer": "mix", "wait_days": 4, "subject": "{company} and new accounts",
         "text": "Hi {first_name}, [AI line: about their company] Would 20 accounts that fit {company} help?"},
    ],
}


def _db():
    from app.db import SessionLocal
    return SessionLocal()


class Clock:
    def __init__(self):
        self.now = T0

    def __call__(self):
        return self.now

    def days(self, n):
        self.now = self.now + timedelta(days=n)


class FakeWriter:

    def __init__(self):
        self.calls = []
        self.messages = SimpleNamespace(create=self.create)

    def create(self, **params):
        self.calls.append(params)
        prompt = params["messages"][0]["content"]
        lines = ["Lumio just doubled its sales team."] if "Lines to write" in prompt else []
        return SimpleNamespace(
            model="claude-haiku-5-5",
            content=[SimpleNamespace(type="tool_use", name="write",
                                     input={"text": "" if lines else "Thanks for connecting. How does your team find accounts?",
                                            "lines": lines})],
            usage=SimpleNamespace(input_tokens=900, output_tokens=60, cache_read_input_tokens=0,
                                  cache_creation_input_tokens=0))


class FakeSends:

    def __init__(self):
        self.calls, self.answer = [], None
        self.n = 0

    def __call__(self, body, response, auth=None, idempotency_key=None, db=None):
        self.calls.append({"capability": body.capability, "input": dict(body.input), "key": idempotency_key,
                           "credential": auth.credential, "allow_repeat": body.routing.allow_repeat,
                           "record": body.record})
        if callable(self.answer):
            return self.answer(body)
        self.n += 1
        result = {"linkedin.profile": {"headline": "Head of Sales", "connected": False},
                  "linkedin.invite": {"invitation_id": f"inv{self.n}", "provider_id": f"ACo{self.n}"},
                  "linkedin.message": {"chat_id": f"chat{self.n}", "message_id": f"m{self.n}"},
                  "email.send": {"message_id": f"<msg{self.n}@acme.example>"}}[body.capability]
        return {"run_id": f"run_fake_{self.n}", "status": "succeeded", "done": True, "result": result,
                "billing": {"charged": "0"}}


@pytest.fixture(autouse=True)
def loops_on(monkeypatch):
    monkeypatch.setenv("LOOPS_WORKSPACES", "all")


@pytest.fixture()
def seq(signed_up, monkeypatch):
    from app import loops, sequences, tables
    from app.api import v1
    from app.config import get_settings
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-not-real")
    get_settings.cache_clear()
    clock = Clock()
    monkeypatch.setattr(sequences, "utcnow", clock)
    monkeypatch.setattr(loops, "utcnow", clock)
    monkeypatch.setattr(loops, "_spawn", loops.execute)
    monkeypatch.setattr(loops.emailer, "send_loop_digest", lambda *a: None)
    monkeypatch.setattr(sequences.random, "randint", lambda lo, hi: lo)
    writer = FakeWriter()
    monkeypatch.setattr(sequences, "_client", lambda: writer)
    sends = FakeSends()
    monkeypatch.setattr(v1, "run_capability", sends)
    db = _db()
    try:
        tables.upsert(db, signed_up["org"], "heads-of-sales-fr", ROWS)
    finally:
        db.close()
    yield {**signed_up, "clock": clock, "writer": writer, "sends": sends}
    get_settings.cache_clear()


def _create(ctx, **over):
    out = payload_of(tool(ctx["client"], "loop", {"action": "create", "kind": "sequence", "name": "FR heads of sales",
                                                   "sequence": {**SEQUENCE, **over},
                                                   "schedule": {"timezone": "UTC"}}, headers=ctx["headers"]))
    assert "loop" in out, out
    return out


def _run(ctx, loop_id):
    started = payload_of(tool(ctx["client"], "loop", {"action": "run_now", "loop_id": loop_id}, headers=ctx["headers"]))
    return payload_of(tool(ctx["client"], "loops", {"loop_run_id": started["run"]["loop_run_id"]},
                           headers=ctx["headers"]))["run"]


def _people(ctx, loop_id, **kw):
    return payload_of(tool(ctx["client"], "loops", {"loop_id": loop_id, "contacts": True, **kw}, headers=ctx["headers"]))


def _by_name(people):
    return {p["name"]: p for p in people["contacts"]}


def _event(org, type_, data, at):
    from app.models import WorkspaceEvent
    db = _db()
    try:
        db.add(WorkspaceEvent(organization_id=org, type=type_, provider="unipile", data=data, created_at=at))
        db.commit()
    finally:
        db.close()


def _dispatch(ctx):
    from app import sequences
    return sequences.dispatch(ctx["clock"].now + timedelta(hours=6), limit=50)


def test_a_sequence_is_checked_described_and_filled():
    from app import sequences
    who = sequences.person({"name": "Camille Martin", "company_name": "Lumio", "headline": "Head of Sales"})
    assert who["first_name"] == "Camille" and who["company"] == "Lumio" and who["title"] == "Head of Sales"
    assert sequences.fill("Hi {first name}, how is {company}?", who) == "Hi Camille, how is Lumio?"
    assert sequences.fill("Hi {first_name}, hello", {"first_name": ""}) == "Hi, hello"
    assert sequences._trim("First sentence here. Second one runs long.", 30) == "First sentence here."
    assert sequences._trim("One. Two is longer than it should be.", 12) == "One. Two is"


def test_a_sequence_always_starts_from_a_list_and_checks_its_steps(seq):
    c, h = seq["client"], seq["headers"]

    def refused(**over):
        out = payload_of(tool(c, "loop", {"action": "create", "kind": "sequence", "name": "x",
                                          "sequence": {**SEQUENCE, **over}}, headers=h))
        return out.get("error", {}).get("message", "")

    assert "starts from a list" in refused(table="no-such-list")
    assert "needs an invite step before it" in refused(steps=[{"channel": "linkedin.message", "after": "accepted"}])
    assert "needs a sender" in refused(email=None, steps=[{"channel": "email", "writer": "ai"}])
    assert "AI line" in refused(steps=[{"channel": "linkedin.invite", "writer": "mix", "text": "Hi {first_name}"}])
    long_note = "Hi {first_name}, " + "x" * 190
    assert "the connection note is 207 characters and LinkedIn takes 200. Shorten it by 7." in refused(
        steps=[{"channel": "linkedin.invite", "writer": "template", "text": long_note}])
    assert refused(steps=[{"channel": "linkedin.invite", "writer": "mix",
                           "text": "Hi {first_name}, [AI line: about their profile] " + "x" * 150}]) == ""
    assert "the connection note is 201 characters" in refused(
        steps=[{"channel": "linkedin.invite", "writer": "mix", "text": "[AI line: about their profile] " + "x" * 201}])
    made = _create(seq)
    loop = made["loop"]
    assert loop["kind"] == "sequence" and loop["table"] == "heads-of-sales-fr"
    assert loop["schedule"]["every"] == "weekday" and loop["schedule"]["at"] == "09:00"
    assert "a linkedin invite, then a linkedin message 1 day after they accept" in loop["prompt"]
    assert "first day's messages wait for your go-ahead" in made["note"]
    assert loop["people"]["total"] == 0 and "cursor" not in loop["sequence"]




def _statuses(ctx):
    from app.models import DataRow
    db = _db()
    try:
        return {(r.data or {}).get("name", "").split(" ")[0]: r.status for r in db.query(DataRow).all()}
    finally:
        db.close()


def test_the_list_says_who_was_written_to_and_who_answered(seq):
    from app import sequences
    from app.models import DataRow
    clock = seq["clock"]
    loop = _create(seq, sending="auto")["loop"]
    _run(seq, loop["loop_id"])
    assert set(_statuses(seq).values()) == {"new"}
    assert _dispatch(seq) == 3
    assert set(_statuses(seq).values()) == {"contacted"}

    db = _db()
    try:
        row = next(r for r in db.query(DataRow).all() if (r.data or {}).get("name") == "Sophie Bernard")
        row.status = "dropped"
        db.commit()
    finally:
        db.close()
    clock.days(1)
    _event(seq["org"], "email.received", {"from": "Julien <julien@datapulse.example>", "subject": "Re"},
           clock.now - timedelta(hours=2))
    _run(seq, loop["loop_id"])
    assert _statuses(seq) == {"Camille": "contacted", "Julien": "replied", "Sophie": "dropped"}

    db = _db()
    try:
        for r in db.query(DataRow).all():
            r.status = "new"
        db.commit()
        assert sequences.sync_all(db, seq["org"]) == 3
        assert sequences.sync_all(db, seq["org"]) == 0
    finally:
        db.close()
    assert _statuses(seq) == {"Camille": "contacted", "Julien": "replied", "Sophie": "contacted"}


def test_a_reply_drops_the_queued_message_before_it_leaves(seq):
    clock, sends = seq["clock"], seq["sends"]
    loop = _create(seq, sending="auto")["loop"]
    _run(seq, loop["loop_id"])
    assert _people(seq, loop["loop_id"])["counts"]["queued"] == 3
    _event(seq["org"], "linkedin.message_received",
           {"sender_profile_url": "https://www.linkedin.com/in/julien-lefevre", "chat_id": "c9", "text": "hi"},
           clock.now + timedelta(minutes=1))
    _dispatch(seq)
    assert len([s for s in sends.calls if s["capability"] == "linkedin.invite"]) == 3

    clock.days(1)
    _event(seq["org"], "linkedin.new_connection", {"provider_id": "ACo1"}, clock.now - timedelta(hours=1))
    clock.days(1)
    _run(seq, loop["loop_id"])
    assert _by_name(_people(seq, loop["loop_id"]))["Camille Martin"]["status"] == "queued"
    _event(seq["org"], "linkedin.message_received", {"sender_id": "ACo1", "chat_id": "c1", "text": "Hi!"},
           clock.now + timedelta(minutes=1))
    _dispatch(seq)
    camille = _by_name(_people(seq, loop["loop_id"]))["Camille Martin"]
    assert camille["status"] == "replied" and camille["message"] is None
    assert not [s for s in sends.calls if s["capability"] == "linkedin.message"]


def test_a_soft_bounce_keeps_the_person_in_and_a_hard_one_stops_them(seq):
    loop = _create(seq, sending="auto")["loop"]
    _run(seq, loop["loop_id"])
    _dispatch(seq)
    clock = seq["clock"]
    clock.days(1)
    _event(seq["org"], "email.bounced", {"recipients": ["julien@datapulse.example"], "type": "Transient",
                                         "sub_type": "General"}, clock.now - timedelta(hours=2))
    _run(seq, loop["loop_id"])
    assert _by_name(_people(seq, loop["loop_id"]))["Julien Lefevre"]["status"] == "waiting"
    _event(seq["org"], "email.bounced", {"recipients": ["julien@datapulse.example"], "type": "Permanent",
                                         "sub_type": "General"}, clock.now - timedelta(hours=1))
    _run(seq, loop["loop_id"])
    julien = _by_name(_people(seq, loop["loop_id"]))["Julien Lefevre"]
    assert julien["status"] == "stopped" and julien["stop_reason"] == "Their email bounced."


def test_paced_and_blocked_sends(seq):
    from app import sequences
    from app.errors import ApiError
    sends = seq["sends"]
    loop = _create(seq, sending="auto")["loop"]
    _run(seq, loop["loop_id"])

    def answer(body):
        who = body.input.get("profile_url", "")
        if "camille" in who:
            raise ApiError("paced", "Wait.", details={"retry_after": 120})
        if "julien" in who:
            raise ApiError("suppressed", "Julien is on the suppression list.")
        return {"run_id": "r1", "status": "failed", "done": True, "error": {"code": "provider_error", "message": "Down."}}
    sends.answer = answer
    sequences.dispatch(seq["clock"].now + timedelta(hours=6), limit=50)
    people = _by_name(_people(seq, loop["loop_id"]))
    assert people["Camille Martin"]["status"] == "queued"
    assert people["Julien Lefevre"]["status"] == "stopped" and "suppression" in people["Julien Lefevre"]["stop_reason"]
    assert people["Sophie Bernard"]["status"] == "failed" and people["Sophie Bernard"]["error"] == "Down."

    out = payload_of(tool(seq["client"], "loop", {"action": "skip", "loop_id": loop["loop_id"],
                                                  "contacts": [people["Camille Martin"]["id"]]}, headers=seq["headers"]))
    assert out["skipped"] == 1




def test_sequences_over_rest(seq):
    c, h = seq["client"], seq["headers"]
    r = c.post("/v1/loops", headers=h, json={"name": "REST sequence", "kind": "sequence", "sequence": SEQUENCE})
    assert r.status_code == 201, r.text
    loop_id = r.json()["loop"]["loop_id"]
    _run(seq, loop_id)
    people = c.get(f"/v1/loops/{loop_id}/contacts", headers=h, params={"status": "drafted"}).json()
    assert len(people["contacts"]) == 3
    first = people["contacts"][0]["id"]
    r = c.patch(f"/v1/loops/{loop_id}/contacts/{first}", headers=h, json={"text": "x" * 201})
    assert r.status_code == 400 and "200 characters" in r.text
    assert c.post(f"/v1/loops/{loop_id}/approve", headers=h, json={"contacts": [first]}).json()["queued"] == 1
    assert c.post(f"/v1/loops/{loop_id}/skip", headers=h, json={}).status_code == 400
    r = c.patch(f"/v1/loops/{loop_id}", headers=h, json={"sequence": {"per_day": 5}})
    assert r.status_code == 200 and r.json()["loop"]["sequence"]["per_day"] == 5
    assert r.json()["loop"]["sequence"]["approved_at"]


def test_a_loop_holding_a_note_over_the_limit_does_not_run(seq):
    from app import sequences
    from app.models import Loop, SequenceContact
    c, h, sends = seq["client"], seq["headers"], seq["sends"]
    loop = _create(seq)["loop"]
    long_note = "Hi {first_name}, " + "x" * 200
    with _db() as db:
        row = db.get(Loop, loop["loop_id"])
        steps = [dict(step) for step in row.sequence["steps"]]
        steps[0]["text"] = long_note
        row.sequence = {**row.sequence, "steps": steps}
        db.commit()
        assert "Step 1: the connection note is 217 characters and LinkedIn takes 200. Shorten it by 17." in (
            sequences.note_problem(row.sequence) or "")
    run = _run(seq, loop["loop_id"])
    assert run["status"] == "skipped" and "The loop runs again once the note fits." in str(run)
    with _db() as db:
        assert db.query(SequenceContact).filter_by(loop_id=loop["loop_id"]).count() == 0
    assert sends.calls == []
    who = sequences.person({"name": "Maximilian Alexander", "company": "International Business Machines Corporation"})
    note = "Hi {first_name}, I saw what {company} is doing in sales. " + "Happy to connect and compare notes. " * 3
    assert len(note) <= 200
    written = sequences.Writer({}).write({"channel": "linkedin.invite", "writer": "template", "text": note}, 0, who, {}, None, [])
    assert len(written["text"]) <= 200 and written["text"].endswith(".")


def test_a_connection_request_can_go_without_a_note(seq):
    from app import sequences
    c, h, sends = seq["client"], seq["headers"], seq["sends"]
    refused = payload_of(tool(c, "loop", {"action": "create", "kind": "sequence", "name": "x",
                                          "sequence": {**SEQUENCE, "steps": [{"channel": "email", "writer": "none"}]}},
                              headers=h))
    assert "only a connection request can go without words" in refused["error"]["message"]
    made = _create(seq, steps=[{"channel": "linkedin.invite", "writer": "none", "text": "ignored"}], sending="auto")
    loop = made["loop"]
    assert "a linkedin invite without a note" in loop["prompt"]
    assert loop["sequence"]["steps"][0]["text"] == "" and not sequences.uses_ai(loop["sequence"])
    _run(seq, loop["loop_id"])
    _dispatch(seq)
    invites = [s for s in sends.calls if s["capability"] == "linkedin.invite"]
    assert invites and all("message" not in s["input"] for s in invites)


def test_the_senders_rules_reach_every_message_and_leave_people_out(seq, monkeypatch):
    from app import sequences
    prompts = []

    class RuleReader:

        def __init__(self):
            self.messages = SimpleNamespace(create=self.create)

        def create(self, **params):
            prompt = params["messages"][0]["content"]
            prompts.append(prompt)
            left_out = "<rules>" in prompt and "Datapulse" in prompt.split("</person>")[0]
            return SimpleNamespace(
                model="claude-haiku-5-5",
                content=[SimpleNamespace(type="tool_use", name="write", input=(
                    {"text": "", "skip": "Datapulse is a customer"} if left_out else
                    {"text": "Hello, how does your team find accounts?"}))],
                usage=SimpleNamespace(input_tokens=900, output_tokens=60, cache_read_input_tokens=0,
                                      cache_creation_input_tokens=0))

    monkeypatch.setattr(sequences, "_client", RuleReader)
    steps = [{"channel": "linkedin.message", "writer": "ai", "instructions": "Ask one question. Under 300 characters."}]
    loop = _create(seq, steps=steps, sending="auto", email=None,
                   rules="We already work with Datapulse: never write to them. Plain words, no buzzwords.")["loop"]
    assert loop["sequence"]["rules"].startswith("We already work with Datapulse")
    _run(seq, loop["loop_id"])
    people = _by_name(_people(seq, loop["loop_id"]))
    assert all("<rules>\nWe already work with Datapulse" in prompt for prompt in prompts) and len(prompts) == 3
    assert people["Julien Lefevre"]["status"] == "stopped"
    assert people["Julien Lefevre"]["stop_reason"] == "Left out by your rules: Datapulse is a customer"
    assert {people[name]["status"] for name in ("Camille Martin", "Sophie Bernard")} == {"queued"}
    assert _dispatch(seq) == 2
    assert len([s for s in seq["sends"].calls if s["capability"] == "linkedin.message"]) == 2
