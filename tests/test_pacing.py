
import importlib
from datetime import datetime, timedelta, timezone

import pytest

from test_unipile_adapter import _session


NOON = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)


def _now():
    return NOON


def _org_and_db():
    db = importlib.import_module("app.db").SessionLocal()
    models = importlib.import_module("app.models")
    return db, db.query(models.Organization).one(), models


def _send(db, models, org_id, capability="linkedin.invite", minutes_ago=0.0, status="succeeded", account="work",
          environment="live"):
    run = models.ApiRun(organization_id=org_id, environment=environment, capability=capability, status=status,
                        provider="unipile", input={"provider_id": "ACoAAA1", "account_id": account},
                        created_at=_now() - timedelta(minutes=minutes_ago))
    db.add(run)
    db.commit()
    return run


def _account(db, models, org_id, external_id="li_1", name="work", days_ago=60):
    db.add(models.OrganizationResource(organization_id=org_id, provider="unipile", kind="linkedin_account",
                                       name=name, external_id=external_id, meta={"status": "OK"},
                                       created_at=_now() - timedelta(days=days_ago)))
    db.commit()


def test_gap_daily_and_weekly_ceilings(signed_up):
    pacing = importlib.import_module("app.pacing")
    ApiError = importlib.import_module("app.errors").ApiError
    db, org, models = _org_and_db()
    try:
        _account(db, models, org.id)
        new = models.ApiRun(id="run_new", organization_id=org.id, environment="live", capability="linkedin.invite")
        payload = {"provider_id": "ACoAAA1", "account_id": "li_1"}
        pacing.check(db, new, "linkedin.invite", payload, now=_now())
        last = _send(db, models, org.id, minutes_ago=0.2)
        with pytest.raises(ApiError) as e:
            pacing.check(db, new, "linkedin.invite", payload, now=_now())
        assert e.value.code == "paced" and e.value.details["control"] == "send_pacing"
        assert e.value.details["run_id"] == last.id and 48 <= e.value.details["retry_after"] <= 78
        assert "never a burst" in e.value.message
        last.status, last.created_at = "running", _now() - timedelta(seconds=5)
        db.commit()
        with pytest.raises(ApiError):
            pacing.check(db, new, "linkedin.invite", payload, now=_now())
        last.created_at = _now() - timedelta(minutes=3)
        db.commit()
        pacing.check(db, new, "linkedin.invite", payload, now=_now())
        _send(db, models, org.id, minutes_ago=0.1, account="other")
        _send(db, models, org.id, minutes_ago=0.1, environment="test")
        _send(db, models, org.id, minutes_ago=0.1, status="failed")
        pacing.check(db, new, "linkedin.invite", payload, now=_now())
        for i in range(29):
            _send(db, models, org.id, minutes_ago=5 + i)
        with pytest.raises(ApiError) as e:
            pacing.check(db, new, "linkedin.invite", payload, now=_now())
        assert e.value.details["sent_today"] == 30 and e.value.details["daily_cap"] == 30
        assert 12 * 3600 < e.value.details["retry_after"] <= 12 * 3600 + 30 and "cap of 30 a day" in e.value.message
        st = pacing.status(db, org.id, "linkedin.invite", "li_1", now=_now())
        assert st["remaining_today"] == 0 and st["sent_this_week"] == 30 and st["remaining_this_week"] == 150
        pacing.check(db, new, "linkedin.message", payload, now=_now())
        _send(db, models, org.id, capability="linkedin.message", minutes_ago=0.1)
        with pytest.raises(ApiError) as e:
            pacing.check(db, new, "linkedin.message", payload, now=_now())
        assert e.value.details["gap_seconds"] == 15
        pacing.check(db, models.ApiRun(id="run_t", organization_id=org.id, environment="test"), "linkedin.invite", payload, now=_now())
        pacing.check(db, new, "contact.find", payload, now=_now())
    finally:
        db.close()


def test_fresh_account_starts_low_and_week_cap_holds(signed_up):
    pacing = importlib.import_module("app.pacing")
    ApiError = importlib.import_module("app.errors").ApiError
    db, org, models = _org_and_db()
    try:
        _account(db, models, org.id, days_ago=2)
        new = models.ApiRun(id="run_new", organization_id=org.id, environment="live", capability="linkedin.invite")
        payload = {"provider_id": "ACoAAA1", "account_id": "li_1"}
        assert pacing.status(db, org.id, "linkedin.invite", "li_1", now=_now())["daily_cap"] == 20
        for i in range(20):
            _send(db, models, org.id, minutes_ago=5 + i)
        with pytest.raises(ApiError) as e:
            pacing.check(db, new, "linkedin.invite", payload, now=_now())
        assert e.value.details["daily_cap"] == 20 and "cap rises as the account ages" in e.value.message
        row = db.query(models.OrganizationResource).one()
        row.created_at = _now() - timedelta(days=40)
        db.commit()
        for i in range(160):
            _send(db, models, org.id, minutes_ago=60 * 25 + i)
        with pytest.raises(ApiError) as e:
            pacing.check(db, new, "linkedin.invite", payload, now=_now())
        assert e.value.details.get("weekly_cap") == 180 and e.value.details["sent_this_week"] == 180
    finally:
        db.close()


def test_the_day_starts_again_at_midnight_utc(signed_up):
    pacing = importlib.import_module("app.pacing")
    ApiError = importlib.import_module("app.errors").ApiError
    db, org, models = _org_and_db()
    try:
        _account(db, models, org.id)
        new = models.ApiRun(id="run_new", organization_id=org.id, environment="live", capability="linkedin.invite")
        payload = {"provider_id": "ACoAAA1", "account_id": "li_1"}
        for i in range(30):
            _send(db, models, org.id, minutes_ago=13 * 60 + 3 * i)
        st = pacing.status(db, org.id, "linkedin.invite", "li_1", now=_now())
        assert st["sent_today"] == 0 and st["remaining_today"] == 30 and st["sent_this_week"] == 30
        assert st["resets_at"] == (_now() + timedelta(hours=12)).isoformat(timespec="seconds").replace("+00:00", "Z")
        pacing.check(db, new, "linkedin.invite", payload, now=_now())
        for i in range(30):
            _send(db, models, org.id, minutes_ago=5 + 3 * i)
        with pytest.raises(ApiError) as e:
            pacing.check(db, new, "linkedin.invite", payload, now=_now())
        assert e.value.details["sent_today"] == 30 and "30 invitations today" in e.value.message
        assert "00:00 UTC" in e.value.message and e.value.details["resets_at"] == st["resets_at"]
        assert 12 * 3600 < e.value.details["retry_after"] <= 12 * 3600 + 30
        last_minute = _now() + timedelta(hours=11, minutes=59)
        with pytest.raises(ApiError) as e:
            pacing.check(db, new, "linkedin.invite", payload, now=last_minute)
        assert 60 < e.value.details["retry_after"] <= 90
        after = _now() + timedelta(hours=12, seconds=1)
        assert pacing.status(db, org.id, "linkedin.invite", "li_1", now=after)["remaining_today"] == 30
        pacing.check(db, new, "linkedin.invite", payload, now=after)
    finally:
        db.close()


def test_an_operator_sets_one_accounts_daily_ceiling(signed_up):
    pacing = importlib.import_module("app.pacing")
    ops = importlib.import_module("app.ops.pacing")
    unipile = importlib.import_module("app.adapters.unipile")
    ApiError = importlib.import_module("app.errors").ApiError
    db, org, models = _org_and_db()
    try:
        _account(db, models, org.id)
        _account(db, models, org.id, external_id="li_2", name="other")
        new = models.ApiRun(id="run_new", organization_id=org.id, environment="live", capability="linkedin.invite")
        payload = {"provider_id": "ACoAAA1", "account_id": "li_1"}
        for i in range(30):
            _send(db, models, org.id, minutes_ago=5 + 2 * i)
        with pytest.raises(ApiError):
            pacing.check(db, new, "linkedin.invite", payload, now=_now())
        row = ops.set_cap(db, org.id, "Work", "linkedin.invite", 50)
        assert row.meta == {"status": "OK", "pacing": {"linkedin.invite": 50}}
        pacing.check(db, new, "linkedin.invite", payload, now=_now())
        st = pacing.status(db, org.id, "linkedin.invite", "li_1", now=_now())
        assert st["daily_cap"] == 50 and st["remaining_today"] == 20
        assert pacing.status(db, org.id, "linkedin.invite", "li_2", now=_now())["daily_cap"] == 30
        assert pacing.status(db, org.id, "linkedin.message", "li_1", now=_now())["daily_cap"] == 150
        for i in range(20):
            _send(db, models, org.id, minutes_ago=70 + 2 * i)
        with pytest.raises(ApiError) as e:
            pacing.check(db, new, "linkedin.invite", payload, now=_now())
        assert e.value.details["daily_cap"] == 50 and "cap of 50 a day" in e.value.message
        assert "rises as the account ages" not in e.value.message
        store = importlib.import_module("app.executor").ResourceStore(db, org.id, "unipile")
        adapter = unipile.UnipileAdapter(0)
        adapter.context = {"organization_id": org.id, "resources": store}
        assert adapter._invite_cap("li_1") == 50 and adapter._invite_cap("li_2") == 30
        kept = adapter._meta({"id": "li_1", "name": "rg-x-work", "sources": [{"status": "OK"}]}, "OK", dict(row.meta))
        assert kept["pacing"] == {"linkedin.invite": 50}
        for i in range(130):
            _send(db, models, org.id, minutes_ago=60 * 30 + i)
        ops.set_cap(db, org.id, "work", "linkedin.invite", 100)
        with pytest.raises(ApiError) as e:
            pacing.check(db, new, "linkedin.invite", payload, now=_now())
        assert e.value.details.get("weekly_cap") == 180
        row = ops.set_cap(db, org.id, "work", "linkedin.invite", None)
        assert "pacing" not in row.meta
        assert pacing.status(db, org.id, "linkedin.invite", "li_1", now=_now())["daily_cap"] == 30
        with pytest.raises(SystemExit):
            ops.set_cap(db, org.id, "nobody", "linkedin.invite", 50)
        assert pacing.override({"pacing": {"linkedin.invite": "many"}}, "linkedin.invite") is None
    finally:
        db.close()


def _comment(db, models, org_id, post, minutes_ago, account="work", comment_id=None):
    data = {"post_url": post, "text": "x", "account_id": account}
    if comment_id:
        data["comment_id"] = comment_id
    run = models.ApiRun(organization_id=org_id, environment="live", capability="linkedin.comment", status="succeeded",
                        provider="unipile", input=data, created_at=_now() - timedelta(minutes=minutes_ago))
    db.add(run)
    db.commit()
    return run


def test_one_comment_per_post_then_the_gap_and_the_day(signed_up):
    pacing = importlib.import_module("app.pacing")
    ApiError = importlib.import_module("app.errors").ApiError
    db, org, models = _org_and_db()
    act = "7332661864792854528"
    try:
        _account(db, models, org.id)
        _account(db, models, org.id, external_id="li_2", name="second")
        new = models.ApiRun(id="run_new", organization_id=org.id, environment="live", capability="linkedin.comment")
        payload = {"post_ref": act, "text": "x", "account_id": "li_1", "comment_id": ""}
        pacing.check(db, new, "linkedin.comment", payload, now=_now())
        first = _comment(db, models, org.id, f"https://www.linkedin.com/feed/update/urn:li:activity:{act}/", 180)
        with pytest.raises(ApiError) as e:
            pacing.check(db, new, "linkedin.comment", payload, now=_now())
        assert e.value.code == "repeat_touch" and e.value.details["run_id"] == first.id
        assert "already commented on this post" in e.value.message
        pacing.check(db, new, "linkedin.comment", {**payload, "comment_id": "c1"}, now=_now())
        pacing.check(db, new, "linkedin.comment", {**payload, "account_id": "li_2"}, now=_now())
        _comment(db, models, org.id, "https://www.linkedin.com/posts/x_y-activity-7332661864792850000-Zz", 1)
        with pytest.raises(ApiError) as e:
            pacing.check(db, new, "linkedin.comment", {**payload, "post_ref": "7332661864792859999"}, now=_now())
        assert e.value.code == "paced" and e.value.details["gap_seconds"] == 120
        for i in range(18):
            _comment(db, models, org.id, f"https://www.linkedin.com/feed/update/urn:li:activity:73326618647928{i:05d}/", 10 + i * 5)
        with pytest.raises(ApiError) as e:
            pacing.check(db, new, "linkedin.comment", {**payload, "post_ref": "7332661864792859999"},
                         now=_now() + timedelta(minutes=5))
        assert e.value.code == "paced" and e.value.details["daily_cap"] == 20 and "20 comments today" in e.value.message
        assert pacing.status(db, org.id, "linkedin.comment", "li_1", now=_now())["remaining_today"] == 0
    finally:
        db.close()




def test_posts_keep_a_gap_and_a_small_daily_ceiling():
    from app import pacing
    rule = pacing.RULES["linkedin.post"]
    assert rule["kind"] == "linkedin_account" and rule["gap_seconds"] == 600 and rule["per_day"] == (2, 5, 5)
    assert pacing.OVERRIDE_MAX["linkedin.post"] == 20
