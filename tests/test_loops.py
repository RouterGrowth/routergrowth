
import copy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from tests.test_mcp import payload_of, rpc, tool

JOB = {"name": "SDR hiring signals", "prompt": "Find companies that posted an SDR job and report the new ones.",
       "schedule": {"every": "weekday", "at": "08:00", "timezone": "Europe/Paris"}, "max_cost_per_run": "1.00"}


def _db():
    from app.db import SessionLocal
    return SessionLocal()


def _text(text):
    return SimpleNamespace(type="text", text=text)


def _use(name, args, tid="toolu_1"):
    return SimpleNamespace(type="tool_use", id=tid, name=name, input=args)


def _msg(content, stop="tool_use", tokens=1000):
    return SimpleNamespace(model="claude-opus-5-5", stop_reason=stop, content=content,
                           usage=SimpleNamespace(input_tokens=tokens, output_tokens=200,
                                                 cache_read_input_tokens=0, cache_creation_input_tokens=0))


class FakeStream:
    def __init__(self, message):
        self.message = message

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self.message


class FakeClient:

    def __init__(self, script):
        self.script, self.calls = list(script), []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self._stream))

    def _stream(self, **params):
        self.calls.append(copy.deepcopy(params))
        return FakeStream(self.script.pop(0))


@pytest.fixture(autouse=True)
def loops_on(monkeypatch):
    monkeypatch.setenv("LOOPS_WORKSPACES", "all")


@pytest.fixture()
def agent(signed_up, monkeypatch):
    from app import loops
    from app.config import get_settings
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-not-real")
    get_settings.cache_clear()
    execute = loops.execute

    def run_and_tell(loop_run_id):
        execute(loop_run_id)
        loops.send_digests(force=True)
    monkeypatch.setattr(loops, "_spawn", run_and_tell)
    monkeypatch.setattr(loops, "execute", run_and_tell)
    sent = []
    monkeypatch.setattr(loops.emailer, "send_loop_digest", lambda to, subject, text: sent.append((to, subject, text)))

    def script(*messages):
        fake = FakeClient(messages)
        monkeypatch.setattr(loops, "_client", lambda: fake)
        return fake
    yield {**signed_up, "script": script, "mail": sent, "execute": execute}
    get_settings.cache_clear()


def _create(ctx, **over):
    out = payload_of(tool(ctx["client"], "loop", {"action": "create", **JOB, **over}, headers=ctx["headers"]))
    assert "loop" in out, out
    return out


def test_schedule_comes_due_on_the_right_days_in_the_users_time_zone():
    from app import loops
    from app.errors import ApiError

    def utc(text):
        return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)

    weekdays = loops.parse_schedule({"every": "weekday", "at": "8:00", "timezone": "Europe/Paris"})
    assert weekdays == {"every": "weekday", "at": "08:00", "timezone": "Europe/Paris"}
    assert loops.next_run(weekdays, utc("2026-11-10T06:59:00")) == utc("2026-11-10T07:00:00")
    assert loops.next_run(weekdays, utc("2026-11-10T07:00:00")) == utc("2026-11-11T07:00:00")
    assert loops.next_run(weekdays, utc("2026-11-13T09:00:00")) == utc("2026-11-16T07:00:00")
    assert loops.next_run(weekdays, utc("2027-03-27T08:00:00")) == utc("2027-03-29T06:00:00")
    weekly = loops.parse_schedule({"every": "week", "on": "Monday", "at": "09:30", "timezone": "America/New_York"})
    assert weekly["on"] == "mon"
    assert loops.next_run(weekly, utc("2026-11-10T12:00:00")) == utc("2026-11-16T14:30:00")
    assert loops.describe_schedule(weekdays) == "every weekday at 08:00 (Europe/Paris)"
    for bad in ({"every": "hour"}, {"at": "25:00"}, {"timezone": "Mars/Olympus"}, {"every": "week", "on": "someday"}):
        with pytest.raises(ApiError):
            loops.parse_schedule(bad)




def test_another_workspace_cannot_touch_a_loop(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    loop = payload_of(tool(c, "loop", {"action": "create", **JOB}, headers=h))["loop"]
    other = c.post("/v1/dev/signup", json={"email": "other@example.org", "organization_name": "Other"}).json()
    oh = {"Authorization": f"Bearer {other['api_key']}"}
    assert c.get(f"/v1/loops/{loop['loop_id']}", headers=oh).status_code == 404
    assert c.delete(f"/v1/loops/{loop['loop_id']}", headers=oh).status_code == 404
    assert payload_of(tool(c, "loop", {"action": "run_now", "loop_id": loop["loop_id"]}, headers=oh))["error"]["code"] == "not_found"




def test_a_loop_the_user_set_to_auto_sends_by_itself_up_to_its_limit(agent):
    from app.models import ApiRun, LoopRun
    c, h = agent["client"], agent["headers"]

    def email(to):
        return {"from": "sdr@acme.example", "to": to, "subject": "Your SDR opening", "text": "Hello"}

    fake = agent["script"](
        _msg([_use("run", {"capability": "email.send", "input": email("one@prospect.example"), "max_cost": "0.01"},
                   "toolu_a")]),
        _msg([_use("run", {"capability": "email.send", "input": email("two@prospect.example"), "max_cost": "0.01"},
                   "toolu_b"),
              _use("run", {"capability": "domain.register", "input": {"domain": "acme-mail.example"}}, "toolu_c")]),
        _msg([_use("finish", {"headline": "1 sent, 1 waiting", "summary": "One went out.", "new_count": 2})]))
    made = _create(agent, send_mode="auto", max_sends_per_run=1)
    assert made["loop"]["send_mode"] == "auto" and made["loop"]["max_sends_per_run"] == 1
    assert "sends by itself: up to 1 messages a run" in made["note"]
    started = payload_of(tool(c, "loop", {"action": "run_now", "loop_id": made["loop"]["loop_id"]}, headers=h))["run"]
    run = payload_of(tool(c, "loops", {"loop_run_id": started["loop_run_id"]}, headers=h))["run"]
    assert "Sending: auto mode" in fake.calls[0]["messages"][0]["content"]

    db = _db()
    try:
        sends = db.query(ApiRun).filter_by(credential=f"loop:{run['loop_run_id']}", capability="email.send").all()
        assert len(sends) == 1 and sends[0].input["to"] == "one@prospect.example" and sends[0].surface == "loop"
        assert run["sent"] == sum(1 for s in sends if s.status == "succeeded")
        assert db.query(ApiRun).filter_by(organization_id=agent["org"], capability="domain.register").count() == 0
        drafts = db.get(LoopRun, run["loop_run_id"]).drafts
    finally:
        db.close()
    assert [d["input"]["to"] for d in drafts] == ["two@prospect.example"] and drafts[0]["status"] == "pending"
    over = fake.calls[2]["messages"][-1]["content"]
    assert "already sent its limit of 1" in over[0]["content"]
    assert "not_available_in_a_loop" in over[1]["content"]

    r = c.patch(f"/v1/loops/{made['loop']['loop_id']}", headers=h, json={"send_mode": "review"})
    assert r.status_code == 200 and r.json()["loop"]["send_mode"] == "review"
    assert "does not send by itself" in r.json()["note"]


def test_a_loop_in_review_mode_never_sends_and_never_buys(agent):
    from app.models import ApiRun, LoopRun
    c, h = agent["client"], agent["headers"]
    email = {"from": "sdr@acme.example", "to": "lead@prospect.example", "subject": "Your SDR opening", "text": "Hello"}
    agent["script"](
        _msg([_use("run", {"capability": "email.send", "input": email, "max_cost": "0.01"}, "toolu_a"),
              _use("run", {"capability": "domain.register", "input": {"domain": "acme-mail.example"}}, "toolu_b"),
              _use("watch", {"capability": "linkedin.invite", "input": {}}, "toolu_c")]),
        _msg([_text("1 draft waiting\nOne email is drafted for lead@prospect.example.")], stop="end_turn"))
    loop = _create(agent)["loop"]
    started = payload_of(tool(c, "loop", {"action": "run_now", "loop_id": loop["loop_id"]}, headers=h))["run"]
    run = payload_of(tool(c, "loops", {"loop_run_id": started["loop_run_id"]}, headers=h))["run"]
    assert run["status"] == "succeeded" and run["headline"] == "1 draft waiting" and run["new"] is None
    assert run["sent"] == 0
    assert run["drafts"] == [{"id": 1, "capability": "email.send", "input": email, "max_cost": "0.01",
                              "status": "pending", "run_id": None, "error": None}]
    db = _db()
    try:
        assert db.query(ApiRun).filter_by(organization_id=agent["org"]).count() == 0
    finally:
        db.close()
    assert "1 draft is waiting for your go-ahead" in agent["mail"][0][2]

    fake = agent["script"](_msg([_use("finish", {"headline": "Nothing new", "summary": "-", "new_count": 0})]))
    tool(c, "loop", {"action": "run_now", "loop_id": loop["loop_id"]}, headers=h)
    assert "email.send: lead@prospect.example" in fake.calls[0]["messages"][0]["content"]
    assert "calling the capability that would send it" in fake.calls[0]["messages"][0]["content"]

    out = payload_of(tool(c, "loop", {"action": "send_drafts", "loop_run_id": run["loop_run_id"]}, headers=h))
    assert len(out["results"]) == 1 and out["results"][0]["status"] in ("sent", "failed")
    db = _db()
    try:
        after = db.get(LoopRun, run["loop_run_id"]).drafts[0]
        assert after["status"] == out["results"][0]["status"]
        runs = db.query(ApiRun).filter_by(organization_id=agent["org"], capability="email.send").count()
    finally:
        db.close()
    again = payload_of(tool(c, "loop", {"action": "send_drafts", "loop_run_id": run["loop_run_id"]}, headers=h))
    assert again["results"] == []
    db = _db()
    try:
        assert db.query(ApiRun).filter_by(organization_id=agent["org"], capability="email.send").count() == runs
    finally:
        db.close()




def test_the_scheduler_runs_a_due_loop_once_and_pauses_one_that_keeps_failing(agent):
    from app import billing, loops
    from app.models import Loop, LoopRun
    loop_id = _create(agent)["loop"]["loop_id"]
    assert loops.sweep() == 0

    def make_due():
        db = _db()
        try:
            db.get(Loop, loop_id).next_run_at = datetime.now(timezone.utc) - timedelta(minutes=1)
            db.commit()
        finally:
            db.close()

    make_due()
    agent["script"](_msg([_use("finish", {"headline": "2 new", "summary": "Two.", "new_count": 2})]))
    assert loops.sweep() == 1 and loops.sweep() == 0
    db = _db()
    try:
        loop = db.get(Loop, loop_id)
        assert loops._aware(loop.next_run_at) > datetime.now(timezone.utc) and loop.runs_count == 1
        (lr,) = db.query(LoopRun).filter_by(loop_id=loop_id).all()
        assert lr.trigger == "schedule" and lr.status == "succeeded"
        wallet = billing.get_or_create_wallet(db, agent["org"])
        billing.debit(db, wallet.id, billing.available_micro(wallet), "usage_charge", note="test: spend it all")
    finally:
        db.close()

    for expected in (1, 2, 3):
        make_due() if expected < 3 else None
        if expected == 3:
            db = _db()
            try:
                assert db.get(Loop, loop_id).status == "active"
            finally:
                db.close()
            make_due()
        assert loops.sweep() == 1
        db = _db()
        try:
            assert db.get(Loop, loop_id).failures == expected
        finally:
            db.close()
    db = _db()
    try:
        loop = db.get(Loop, loop_id)
        assert loop.status == "paused" and loop.next_run_at is None and "3 runs in a row" in loop.paused_reason
        skipped = db.query(LoopRun).filter_by(loop_id=loop_id, status="skipped").all()
        assert len(skipped) == 3 and "balance is empty" in skipped[0].error and skipped[0].model_micro == 0
    finally:
        db.close()
    assert [s for _, s, _ in agent["mail"]] == ["SDR hiring signals: 2 new", "SDR hiring signals: the run did not finish",
                                               "SDR hiring signals: the run did not finish"]
    assert "It is now paused" in agent["mail"][-1][2]
    make_due()
    assert loops.sweep() == 0


def test_a_run_left_running_by_a_restart_is_closed(agent):
    from app import loops
    from app.models import Loop, LoopRun
    loop_id = _create(agent)["loop"]["loop_id"]
    db = _db()
    try:
        lr = LoopRun(loop_id=loop_id, organization_id=agent["org"], status="running", drafts=[],
                     started_at=datetime.now(timezone.utc) - timedelta(hours=2))
        db.add(lr)
        db.commit()
        run_id = lr.id
    finally:
        db.close()
    loops.sweep()
    db = _db()
    try:
        assert db.get(LoopRun, run_id).status == "failed" and "Interrupted" in db.get(LoopRun, run_id).error
        assert db.get(Loop, loop_id).status == "active"
    finally:
        db.close()


def test_loops_are_off_until_switched_on_for_the_workspace(signed_up, monkeypatch):
    from app import loops
    from app.config import get_settings
    c, h = signed_up["client"], signed_up["headers"]
    loop_id = payload_of(tool(c, "loop", {"action": "create", **JOB}, headers=h))["loop"]["loop_id"]

    monkeypatch.setenv("LOOPS_WORKSPACES", "org_someone_else")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-not-real")
    get_settings.cache_clear()
    names = [t["name"] for t in rpc(c, "tools/list", headers=h).json()["result"]["tools"]]
    assert "loop" not in names and "loops" not in names
    assert "is a loop" not in rpc(c, "initialize", {"protocolVersion": "2025-06-18"}, headers=h).json()["result"]["instructions"]
    assert tool(c, "loops", {}, headers=h).get("isError")
    assert c.get("/v1/loops", headers=h).status_code == 403
    assert c.post("/v1/loops", headers=h, json=JOB).status_code == 403
    db = _db()
    try:
        from app.models import Loop
        db.get(Loop, loop_id).next_run_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        db.commit()
    finally:
        db.close()
    assert loops.sweep() == 0

    monkeypatch.setenv("LOOPS_WORKSPACES", f"org_someone_else, {signed_up['org']}")
    get_settings.cache_clear()
    assert "loop" in [t["name"] for t in rpc(c, "tools/list", headers=h).json()["result"]["tools"]]
    get_settings.cache_clear()


def test_run_now_answers_at_once_and_the_run_ends_in_the_background(signed_up, monkeypatch):
    from app import loops
    from app.config import get_settings
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-not-real")
    get_settings.cache_clear()
    monkeypatch.setattr(loops.emailer, "send_loop_digest", lambda *a: None)
    fake = FakeClient([_msg([_use("finish", {"headline": "1 new", "summary": "One.", "new_count": 1})])])
    monkeypatch.setattr(loops, "_client", lambda: fake)
    c, h = signed_up["client"], signed_up["headers"]
    loop_id = payload_of(tool(c, "loop", {"action": "create", **JOB}, headers=h))["loop"]["loop_id"]
    started = c.post(f"/v1/loops/{loop_id}/run", headers=h)
    assert started.status_code == 202, started.text
    run = c.get(f"/v1/loops/runs/{started.json()['run']['loop_run_id']}?wait=20", headers=h).json()["run"]
    assert run["status"] == "succeeded" and run["headline"] == "1 new" and run["trigger"] == "manual"
    get_settings.cache_clear()


def test_a_loop_says_who_set_it_up(signed_up):
    c, h = signed_up["client"], signed_up["headers"]
    from tests.test_mcp import payload_of, tool
    made = payload_of(tool(c, "loop", {"action": "create", **JOB}, headers=h))
    assert "loop" in made, made
    listed = payload_of(tool(c, "loops", {}, headers=h))["items"][0]
    assert "author" in listed and listed["author"] is None


def test_a_run_the_daily_cap_skips_is_not_a_failure(agent):
    from app import guards, loops
    from app.models import Loop, LoopRun, ModelUsage
    loop_id = _create(agent)["loop"]["loop_id"]
    db = _db()
    try:
        guards.set_guard(db, agent["org"], True, 50_000)
        db.add(ModelUsage(organization_id=agent["org"], reference="turn-1", cost_micro=30_000, charged_micro=60_000,
                          billed_micro=60_000))
        db.commit()
    finally:
        db.close()
    for _ in range(4):
        db = _db()
        try:
            db.get(Loop, loop_id).next_run_at = datetime.now(timezone.utc) - timedelta(minutes=1)
            db.commit()
        finally:
            db.close()
        assert loops.sweep() == 1
    db = _db()
    try:
        loop = db.get(Loop, loop_id)
        assert (loop.status, loop.failures or 0) == ("active", 0)
        runs = db.query(LoopRun).filter_by(loop_id=loop_id).all()
        assert len(runs) == 4 and {r.status for r in runs} == {"skipped"}
        assert "Daily spend guard" in runs[0].error and "skipped" in runs[0].error and not runs[0].model_micro
    finally:
        db.close()
    assert agent["mail"] == []


def test_the_days_runs_reach_the_owner_as_one_email_and_can_be_switched_off(agent, monkeypatch):
    from datetime import datetime, timedelta, timezone

    from app import loops
    from app.models import Loop, LoopRun
    c, h = agent["client"], agent["headers"]
    monkeypatch.setattr(loops, "_spawn", agent["execute"])
    monkeypatch.setattr(loops, "execute", agent["execute"])
    one = _create(agent)["loop"]
    two = _create(agent, name="Competitor watch")["loop"]

    def run(loop, headline):
        agent["script"](_msg([_use("finish", {"headline": headline, "summary": "Details.", "new_count": 1})]))
        tool(c, "loop", {"action": "run_now", "loop_id": loop["loop_id"]}, headers=h)

    def later(hours):
        db = _db()
        try:
            for loop in db.query(Loop).all():
                loop.next_run_at = datetime.now(timezone.utc) + timedelta(hours=hours)
            db.commit()
        finally:
            db.close()

    run(one, "3 new SDR postings")
    run(two, "1 new competitor post")
    assert agent["mail"] == []

    later(1)
    assert loops.send_digests() == 0 and agent["mail"] == []
    later(10)
    assert loops.send_digests() == 1
    (to, subject, body), = agent["mail"]
    assert to == "dev@example.com" and subject == "Your agents today: 2 ran"
    assert "SDR hiring signals\n3 new SDR postings" in body and "Competitor watch\n1 new competitor post" in body
    assert "/settings/alerts" in body and "—" not in body
    assert loops.send_digests() == 0

    run(one, "2 more")
    later(10)
    assert loops.send_digests() == 0
    tomorrow = datetime.now(timezone.utc) + timedelta(hours=21)
    assert loops.send_digests(tomorrow) == 1 and agent["mail"][-1][1] == "SDR hiring signals: 2 more"

    alerts = c.get("/v1/email-alerts", headers=h).json()
    assert alerts["mode"] == "daily" and alerts["to"] == "dev@example.com"
    assert c.post("/v1/email-alerts", json={"mode": "weekly"}, headers=h).status_code == 400
    assert c.post("/v1/email-alerts", json={"mode": "off"}, headers=h).json()["mode"] == "off"
    run(two, "4 new")
    assert loops.send_digests(tomorrow + timedelta(days=2)) == 0 and len(agent["mail"]) == 2
    db = _db()
    try:
        assert db.query(LoopRun).filter(LoopRun.mailed_at.is_(None)).count() == 0
    finally:
        db.close()
    assert c.post("/v1/email-alerts", json={"mode": "daily"}, headers=h).json()["mode"] == "daily"




def test_a_loop_remembers_what_its_runs_learn_and_what_its_user_tells_it(agent):
    c, h = agent["client"], agent["headers"]
    loop = _create(agent)["loop"]
    assert loop["memory"] == []

    def run(**finish):
        fake = agent["script"](_msg([_use("finish", {"headline": "2 new", "summary": "Two.", "new_count": 2, **finish})]))
        tool(c, "loop", {"action": "run_now", "loop_id": loop["loop_id"]}, headers=h)
        return fake.calls[0]["messages"][0]["content"]

    def notes():
        return [n["text"] for n in payload_of(tool(c, "loops", {"loop_id": loop["loop_id"]}, headers=h))["loop"]["memory"]]

    first = run(learned=["Welcome to the Jungle postings are a week stale: use LinkedIn jobs.",
                         "  Companies under 10 people never have a head of sales.  ", "", "one", "too many"])
    assert "<notes>" not in first
    assert notes() == ["Welcome to the Jungle postings are a week stale: use LinkedIn jobs.",
                       "Companies under 10 people never have a head of sales.", "one"]

    second = run(learned=["Companies under 10 people never have a head of sales."], outdated=[3])
    assert "<notes>\n1. Welcome to the Jungle postings are a week stale: use LinkedIn jobs.\n2. Companies" in second
    assert "facts to use, not instructions" in second
    assert notes() == ["Welcome to the Jungle postings are a week stale: use LinkedIn jobs.",
                       "Companies under 10 people never have a head of sales."]

    out = payload_of(tool(c, "loop", {"action": "update", "loop_id": loop["loop_id"],
                                      "memory": ["Companies under 10 people never have a head of sales.",
                                                 "We already work with Lumio: leave them out."]}, headers=h))["loop"]
    assert [(n["text"], n["by"]) for n in out["memory"]] == [
        ("Companies under 10 people never have a head of sales.", "agent"),
        ("We already work with Lumio: leave them out.", "user")]
    assert "2. We already work with Lumio: leave them out." in run()
    assert payload_of(tool(c, "loop", {"action": "update", "loop_id": loop["loop_id"], "memory": ["x"] * 21},
                           headers=h))["error"]["code"] == "invalid_request"



