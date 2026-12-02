import json, os
from datetime import date
import pytest
from fastapi.testclient import TestClient

from famcal.app import create_app
from famcal.core import Service, _norm_rrule
from famcal.db import DB
from famcal.sources import FixtureSource, GoogleSource, from_google, to_google, TAG_KEY

H = {"X-API-Key": "k"}


@pytest.fixture
def env(tmp_path):
    db = DB(str(tmp_path / "f.db"))
    fx = FixtureSource(str(tmp_path / "fx.json"))
    svc = Service(db, fx)
    c = TestClient(create_app(svc, api_key="k", data_dir=str(tmp_path), start_sync=False))
    return svc, fx, c


def test_auth_required(env):
    _, _, c = env
    assert c.get("/api/profiles").status_code == 401
    assert c.get("/api/profiles", headers=H).status_code == 200
    assert c.get("/health").json()["ok"]


def test_profiles_and_family(env):
    _, _, c = env
    ids = [p["id"] for p in c.get("/api/profiles", headers=H).json()]
    assert ids == ["jack", "liv", "mom", "dad", "bruce", "family"]


def test_phone_added_untagged_goes_family_and_totag(env):
    svc, fx, c = env
    fx.seed("shared", [{"id": "g1", "title": "Dentist", "start": "2026-11-02T09:00", "end": "2026-11-02T10:00",
                        "all_day": False, "status": "confirmed", "updated": "1"}])
    svc.sync()
    it = c.get("/api/instances?start=2026-11-02&end=2026-11-02", headers=H).json()["items"]
    assert it[0]["profiles"] == ["family"] and it[0]["needs_tag"]
    assert [e["id"] for e in c.get("/api/totag", headers=H).json()] == ["g1"]
    # tap-to-tag: Jack + Dad, written to source extendedProperties too
    c.put("/api/events/g1/tags", json={"profiles": ["jack", "dad"]}, headers=H)
    assert fx.data["shared"]["g1"]["tags"] == ["jack", "dad"]
    assert c.get("/api/totag", headers=H).json() == []
    # an edit made on a phone (title change) keeps tags
    fx.update("shared", "g1", {"title": "Dentist (Jack)"})
    svc.sync()
    assert svc.event("g1")["profiles"] == ["jack", "dad"]


def test_rules(env):
    svc, fx, c = env
    fx.seed("shared", [
        {"id": "a", "title": "Swim lessons", "start": "2026-11-03T17:00", "end": "2026-11-03T18:00", "updated": "1"},
        {"id": "b", "title": "Liv dentist", "start": "2026-11-03", "end": "2026-11-03", "all_day": True, "updated": "1"},
        {"id": "c", "title": "Sara book club", "start": "2026-11-04T19:00", "end": "2026-11-04T21:00", "updated": "1"}])
    fx.seed("soccer", [{"id": "s", "title": "Game vs Eagles", "start": "2026-11-05T10:00", "end": "2026-11-05T11:00", "updated": "1"}])
    svc.sync()
    assert svc.event("a")["profiles"] == ["jack", "liv"]
    assert svc.event("b")["profiles"] == ["liv"]
    assert svc.event("c")["profiles"] == ["mom"]
    assert svc.event("s")["profiles"] == ["jack"]
    assert "tags" not in fx.data["shared"]["a"]  # rule result stays in the helper DB, never bulk-written to Google
    assert "tags" not in fx.data["soccer"]["s"]  # read-only feed not written


def test_history_rule(env):
    svc, fx, c = env
    fx.seed("shared", [{"id": "p1", "title": "Piano", "start": "2026-11-02T16:00", "end": "2026-11-02T17:00", "updated": "1"}])
    svc.sync()
    c.put("/api/events/p1/tags", json={"profiles": ["liv"]}, headers=H)
    fx.seed("shared", [{"id": "p2", "title": "piano!", "start": "2026-11-09T16:00", "end": "2026-11-09T17:00", "updated": "1"}])
    svc.sync()
    assert svc.event("p2")["profiles"] == ["liv"]


def test_tags_survive_server_loss(tmp_path):
    fx = FixtureSource(str(tmp_path / "fx.json"))
    s1 = Service(DB(str(tmp_path / "a.db")), fx)
    fx.seed("shared", [{"id": "x", "title": "Thing", "start": "2026-11-02", "end": "2026-11-02", "all_day": True, "updated": "1"}])
    s1.sync(); s1.set_tags("x", ["bruce", "dad"])
    s2 = Service(DB(str(tmp_path / "b.db")), fx)  # fresh DB = rebuilt server
    s2.sync()
    assert s2.event("x")["profiles"] == ["bruce", "dad"]


def test_create_edit_delete_event(env):
    svc, fx, c = env
    e = c.post("/api/events", json={"title": "Swim", "start": "2026-11-07T09:00", "end": "2026-11-07T10:00",
                                    "profiles": ["jack", "liv"]}, headers=H).json()
    assert e["profiles"] == ["jack", "liv"] and fx.data["shared"][e["id"]]["tags"] == ["jack", "liv"]
    e2 = c.patch(f"/api/events/{e['id']}", json={"title": "Swim meet", "start": "2026-11-07T10:00", "end": "2026-11-07T12:00"}, headers=H).json()
    assert e2["title"] == "Swim meet" and e2["profiles"] == ["jack", "liv"]
    assert c.post("/api/events", json={"title": ""}, headers=H).status_code == 400
    assert c.post("/api/events", json={"title": "x", "start": "bad"}, headers=H).status_code == 400
    c.delete(f"/api/events/{e['id']}", headers=H)
    assert c.get("/api/instances?start=2026-11-07&end=2026-11-07", headers=H).json()["items"] == []


def test_recurrence_until_utc_and_exdates(env):
    svc, fx, c = env
    fx.seed("shared", [{"id": "r", "title": "Jack's Soccer", "start": "2026-07-23T18:30", "end": "2026-07-23T19:30",
                        "rrule": "FREQ=WEEKLY;UNTIL=20260806;BYDAY=TH", "exdates": ["2026-07-30T18:30"], "updated": "1"}])
    svc.sync()
    it = c.get("/api/instances?start=2026-07-20&end=2026-08-20", headers=H).json()["items"]
    assert [i["start"] for i in it] == ["2026-07-23T18:30", "2026-08-06T18:30"]
    assert "UNTIL=20260625T185900" in _norm_rrule("FREQ=DAILY;UNTIL=20260625T235900Z")


def test_compat_events_roundtrip(env):
    svc, fx, c = env
    svc.db.x("UPDATE profiles SET ecal_id='2045961353543335937' WHERE id='jack'")
    body = {"title": "Field trip", "isAllDay": 0, "startDatetime": "2026-11-12 14:00:00",
            "endDatetime": "2026-11-12 20:00:00", "userCalendarCategoryIds": ["2045961353543335937"], "eventType": 0}
    r = c.post("/events", json=body, headers=H).json()
    assert r["code"] == 200 and r["data"]["profiles"] == ["jack"]
    rows = c.get("/events?start=2026-11-12&end=2026-11-12", headers=H).json()["rows"]
    assert rows[0]["localStart"] == "2026-11-12T08:00"  # 14:00Z = 8:00 CST
    assert rows[0]["startDatetime"] == "2026-11-12 14:00:00"
    assert rows[0]["userCalendarCategoryIds"] == ["2045961353543335937"]
    ad = c.post("/events", json={"title": "No school", "isAllDay": 1, "startDatetime": "2026-11-13 00:00:00",
                                 "endDatetime": "2026-11-13 23:59:59", "userCalendarCategoryIds": ["liv"]}, headers=H).json()
    assert ad["data"]["profiles"] == ["liv"]
    cats = c.get("/profiles", headers=H).json()
    assert any(x["id"] == "2045961353543335937" and x["name"] == "Jack" for x in cats)


def test_chores_stars_rewards(env):
    svc, fx, c = env
    ch = c.post("/api/chores", json={"title": "Feed Bruce", "profile_id": "jack", "stars": 2, "days": "1111111"}, headers=H).json()
    today = c.get("/api/chores", headers=H).json()
    assert today[0]["id"] == ch["id"] and not today[0]["done"]
    assert c.post(f"/api/chores/{ch['id']}/toggle", json={}, headers=H).json() == {"done": True, "stars": 2}
    assert c.post(f"/api/chores/{ch['id']}/toggle", json={}, headers=H).json() == {"done": False, "stars": 0}
    c.post(f"/api/chores/{ch['id']}/toggle", json={}, headers=H)
    rw = c.post("/api/rewards", json={"title": "Ice cream", "cost": 2}, headers=H).json()
    assert c.post(f"/api/rewards/{rw['id']}/redeem", json={"profile_id": "liv"}, headers=H).status_code == 400
    assert c.post(f"/api/rewards/{rw['id']}/redeem", json={"profile_id": "jack"}, headers=H).json() == {"stars": 0}


def test_weekday_chores(env):
    svc, _, _ = env
    svc.add_chore({"title": "Trash", "profile_id": "dad", "days": "0000100", "start_date": "2026-01-01"})
    assert [c["title"] for c in svc.chores_for(date(2026, 10, 30))] == ["Trash"]  # Friday
    assert svc.chores_for(date(2026, 10, 29)) == []


def test_lists(env):
    _, _, c = env
    L = c.get("/api/lists", headers=H).json()
    lid = L[0]["id"]
    it = c.post(f"/api/lists/{lid}/items", json={"text": "Milk"}, headers=H).json()
    c.patch(f"/api/items/{it['id']}", json={"done": 1}, headers=H)
    c.post(f"/api/lists/{lid}/clear-done", headers=H)
    assert c.get("/api/lists", headers=H).json()[0]["items"] == []


def test_google_mapping():
    g = {"id": "e1", "summary": "Swim", "start": {"dateTime": "2026-11-07T15:00:00Z"},
         "end": {"dateTime": "2026-11-07T16:00:00Z"}, "updated": "u",
         "extendedProperties": {"private": {TAG_KEY: "jack,liv"}}}
    ev = from_google(g)
    assert ev["start"] == "2026-11-07T09:00" and ev["tags"] == ["jack", "liv"]
    ad = from_google({"id": "e2", "summary": "Trip", "start": {"date": "2026-11-07"}, "end": {"date": "2026-11-09"},
                      "recurrence": ["RRULE:FREQ=YEARLY", "EXDATE;VALUE=DATE:20271107"]})
    assert ad["end"] == "2026-11-08" and ad["rrule"] == "FREQ=YEARLY" and ad["exdates"] == ["2027-11-07"] and ad["tags"] is None
    back = to_google({"title": "Trip", "start": "2026-11-07", "end": "2026-11-08", "all_day": True, "tags": ["dad"]})
    assert back["end"] == {"date": "2026-11-09"} and back["extendedProperties"]["private"][TAG_KEY] == "dad"


def test_google_source_with_fake_http(tmp_path):
    p = tmp_path / "tok.json"
    p.write_text(json.dumps({"client_id": "c", "client_secret": "s", "refresh_token": "r"}))
    calls = []
    def http(method, url, headers, body):
        calls.append((method, url, json.loads(body) if body and method != "POST" or (body and url.endswith("/events")) else None))
        if "oauth2" in url:
            return 200, {"access_token": "AT", "expires_in": 3600}
        if method == "GET":
            return 200, {"items": [{"id": "g", "summary": "Hi", "start": {"date": "2026-11-01"}, "end": {"date": "2026-11-02"}}],
                         "nextSyncToken": "T"}
        return 200, {"id": "g", "summary": "Hi", "start": {"date": "2026-11-01"}, "end": {"date": "2026-11-02"}}
    src = GoogleSource(str(p), http=http)
    evs, full = src.list_events("fam@group.calendar.google.com")
    assert full and evs[0]["title"] == "Hi"
    evs, full = src.list_events("fam@group.calendar.google.com")
    assert not full and "syncToken=T" in calls[-1][1]
    src.set_tags("fam@group.calendar.google.com", "g", ["jack"])
    assert calls[-1][0] == "PATCH" and calls[-1][2] == {"extendedProperties": {"private": {TAG_KEY: "jack"}}}


def test_oauth_state_check(env, tmp_path):
    _, _, c = env
    c.post("/oauth/client", json={"client_id": "id", "client_secret": "sec"}, headers=H)
    u = c.get("/oauth/start", headers=H).json()["url"]
    assert "access_type=offline" in u and "code_challenge" in u
    r = c.post("/oauth/finish", json={"url": "http://127.0.0.1:8765/?state=wrong&code=x"}, headers=H)
    assert r.status_code == 400
    assert "sec" not in json.dumps(c.get("/oauth/status", headers=H).json())


def test_import_real_db_if_present(tmp_path):
    src = "/workspace/familycalendar/testdata/calendar_db"
    if not os.path.exists(src):
        pytest.skip("no calendar_db")
    from famcal import importer
    db = DB(str(tmp_path / "i.db")); fx = FixtureSource(str(tmp_path / "fx.json")); svc = Service(db, fx)
    st = importer.run(src, db, fx, today=date(2026, 10, 28))
    assert st["stars"] == {"dad": 54, "jack": 6, "liv": 6, "mom": 20}
    assert st["events"] > 400 and st["multi"] > 10
    svc.sync()
    assert svc.instances(date(2026, 10, 26), date(2026, 11, 8))


def test_method_override(env):
    _, _, c = env
    c.post("/api/lists", json={"name": "Zed"}, headers=H)
    lid = next(l["id"] for l in c.get("/api/lists", headers=H).json() if l["name"] == "Zed")
    it = c.post(f"/api/lists/{lid}/items", json={"text": "milk"}, headers=H).json()
    r = c.post(f"/api/items/{it['id']}", json={"done": 1}, headers={**H, "X-HTTP-Method-Override": "PATCH"})
    assert r.status_code == 200, r.text
    items = [x for l in c.get("/api/lists", headers=H).json() if l["id"] == lid for x in l["items"]]
    assert items[0]["done"] == 1


def test_service_account_token(tmp_path):
    import base64, json as _j
    from cryptography.hazmat.primitives import serialization, hashes
    from cryptography.hazmat.primitives.asymmetric import rsa, padding
    from famcal.sources import GoogleSource
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    p = tmp_path / "sa.json"
    p.write_text(_j.dumps({"type": "service_account", "client_email": "fc@x.iam.gserviceaccount.com", "private_key": pem,
                           "private_key_id": "kid1", "token_uri": "https://oauth2.googleapis.com/token"}))
    seen = {}
    def http(method, url, headers, body):
        if url.endswith("/token"):
            from urllib.parse import parse_qs
            q = parse_qs(body.decode()); seen["grant"] = q["grant_type"][0]
            h, c, sig = q["assertion"][0].split(".")
            pad = lambda s: s + "=" * (-len(s) % 4)
            seen["claims"] = _j.loads(base64.urlsafe_b64decode(pad(c)))
            k.public_key().verify(base64.urlsafe_b64decode(pad(sig)), f"{h}.{c}".encode(), padding.PKCS1v15(), hashes.SHA256())
            return 200, {"access_token": "T", "expires_in": 3600}
        seen["auth"] = headers["Authorization"]
        return 200, {"items": [{"id": "cal1", "summary": "Shared"}]}
    g = GoogleSource(str(p), http=http)
    assert g.mode == "service_account" and g.list_calendars()[0]["id"] == "cal1"
    assert seen["grant"].endswith("jwt-bearer") and seen["claims"]["iss"] == "fc@x.iam.gserviceaccount.com"
    assert seen["auth"] == "Bearer T"


def test_sa_preferred_over_oauth(tmp_path):
    import json as _j
    from famcal.sources import make_source
    (tmp_path / "google_token.json").write_text(_j.dumps({"client_id": "c", "client_secret": "s", "refresh_token": "r"}))
    assert make_source(str(tmp_path)).main.mode == "oauth"
    (tmp_path / "google_sa.json").write_text(_j.dumps({"type": "service_account", "client_email": "e", "private_key": "x"}))
    assert make_source(str(tmp_path)).main.mode == "service_account"


ICS = """BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:a1\r\nSUMMARY:Practice\\, Field 3\r\nDTSTART;TZID=America/Chicago:20261103T173000\r\nDTEND;TZID=America/Chicago:20261103T190000\r\nLOCATION:Park\r\nEND:VEVENT\r\nBEGIN:VEVENT\r\nUID:a2\r\nSUMMARY:Game\r\nDTSTART:20261107T150000Z\r\nDTEND:20261107T163000Z\r\nEND:VEVENT\r\nBEGIN:VEVENT\r\nUID:a3\r\nSUMMARY:Tournament\r\nDTSTART;VALUE=DATE:20261114\r\nDTEND;VALUE=DATE:20261116\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"""


def test_ics_and_routing(env):
    from famcal.sources import IcsSource, RoutingSource
    svc, fx, c = env
    evs = {e["title"]: e for e in IcsSource(fetch=lambda u: ICS).list_events("https://x/cal.ics")[0]}
    assert evs["Practice, Field 3"]["start"] == "2026-11-03T17:30"
    assert evs["Game"]["start"] == "2026-11-07T09:00"  # UTC -> Chicago
    assert evs["Tournament"]["all_day"] and evs["Tournament"]["end"] == "2026-11-15"
    # route the soccer calendar to the feed while the main source stays the same
    svc.source = RoutingSource(svc.source.main if hasattr(svc.source, "main") else svc.source, IcsSource(fetch=lambda u: ICS))
    svc.source.name = "google"  # pretend Google mode so google_id is honoured
    svc.db.x("UPDATE calendars SET google_id='https://x/cal.ics' WHERE id='soccer'")
    svc.db.x("UPDATE calendars SET google_id='shared' WHERE id='shared'")
    assert svc.sync() >= 0, svc.last_sync_error
    rows = c.get("/api/instances?start=2026-11-01&end=2026-11-20", headers=H).json()
    rows = rows["items"] if isinstance(rows, dict) else rows
    soc = [r for r in rows if r["cal"] == "soccer"]
    assert len(soc) == 3 and all(r["profiles"] == ["jack"] for r in soc)



def test_ics_skips_goalkeeper_events():
    from famcal.sources import IcsSource, is_goalkeeper_ics
    ics = (
        "BEGIN:VCALENDAR\r\n"
        "BEGIN:VEVENT\r\nUID:p1\r\nSUMMARY:Boys U9 Academy 2 White - Practice\r\n"
        "DTSTART;TZID=America/Chicago:20261208T180000\r\n"
        "DTEND;TZID=America/Chicago:20261208T190000\r\nEND:VEVENT\r\n"
        "BEGIN:VEVENT\r\nUID:g1\r\nSUMMARY:Boys U9 Academy 2 White - Game\r\n"
        "DTSTART;TZID=America/Chicago:20261212T100000\r\n"
        "DTEND;TZID=America/Chicago:20261212T110000\r\nEND:VEVENT\r\n"
        "BEGIN:VEVENT\r\nUID:gk1\r\nSUMMARY:Boys U9 Academy 2 White - Optional - Goal Keeper Training\r\n"
        "DESCRIPTION:Optional training for anyone who wants to develop skills as a goal keeper.\r\n"
        "DTSTART;TZID=America/Chicago:20261208T183000\r\n"
        "DTEND;TZID=America/Chicago:20261208T193000\r\nEND:VEVENT\r\n"
        "BEGIN:VEVENT\r\nUID:gk2\r\nSUMMARY:Club training\r\n"
        "DESCRIPTION:Optional - GOALKEEPER clinic\r\n"
        "DTSTART;TZID=America/Chicago:20270119T183000\r\n"
        "DTEND;TZID=America/Chicago:20270119T193000\r\nEND:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    evs = IcsSource(fetch=lambda u: ics).list_events("https://x/cal.ics")[0]
    assert [e["title"] for e in evs] == [
        "Boys U9 Academy 2 White - Practice",
        "Boys U9 Academy 2 White - Game",
    ]
    assert is_goalkeeper_ics({"SUMMARY": "Optional - Goal Keeper", "DESCRIPTION": ""})
    assert is_goalkeeper_ics({"SUMMARY": "Practice", "DESCRIPTION": "skills as a goalkeeper"})
    assert not is_goalkeeper_ics({"SUMMARY": "Boys U9 Academy 2 White - Practice", "DESCRIPTION": "Field 3"})


def test_native_events_survive_full_sync(env):
    svc, fx, c = env
    svc.db.x("""INSERT INTO events(id,cal,title,description,location,start,end,all_day,exdates,origin,updated,deleted)
                VALUES('n1','shared','Native only','','','2026-11-05','2026-11-05',1,'[]','ecal-native','x',0)""")
    assert svc.sync() >= 0
    assert svc.db.one("SELECT deleted FROM events WHERE id='n1'")["deleted"] == 0


def test_phase2_meta_chores_lists(tmp_path):
    from fastapi.testclient import TestClient
    from famcal.app import create_app
    from famcal.core import Service
    from famcal.db import DB
    from famcal.sources import FixtureSource, to_google
    svc = Service(DB(":memory:"), FixtureSource(str(tmp_path / "fx.json")))
    c = TestClient(create_app(svc, api_key="", data_dir=str(tmp_path), start_sync=False))
    ev = c.post("/api/events", json={"title": "Bday", "start": "2026-11-02", "all_day": True,
                                      "rrule": "FREQ=YEARLY", "reminders": [1440], "anniversary": True}).json()
    assert ev["reminders"] == [1440] and ev["anniversary"] and ev["rrule"] == "FREQ=YEARLY"
    ev = c.patch(f"/api/events/{ev['id']}", json={"reminders": [10, 60]}).json()
    assert ev["reminders"] == [10, 60] and ev["anniversary"]
    g = to_google({"title": "x", "reminders": [10], "anniversary": True, "tags": ["jack"]})
    assert g["reminders"]["overrides"][0]["minutes"] == 10
    assert g["extendedProperties"]["private"]["famcal_anniversary"] == "1"
    out = c.post("/api/chores", json={"title": "Feed dog", "profile_ids": ["jack", "liv"], "stars": 3,
                                      "days": "1010100", "time": "07:30", "start_date": "2026-11-01"}).json()
    assert len(out) == 2 and out[0]["grp"] == out[1]["grp"]
    h = c.get("/api/home", params={"start": "2026-11-02", "end": "2026-11-03", "chores_date": "2026-11-02"}).json()
    mine = [x for x in h["chores"] if x["title"] == "Feed dog"]
    assert len(mine) == 2 and mine[0]["time"] == "07:30" and "calendars" in h
    h = c.get("/api/home", params={"start": "2026-11-03", "end": "2026-11-03", "chores_date": "2026-11-03"}).json()
    assert not [x for x in h["chores"] if x["title"] == "Feed dog"]
    r = c.patch(f"/api/chores/{out[0]['id']}", json={"time": "08:00", "stars": 2}).json()
    assert r["time"] == "08:00" and r["stars"] == 2
    ls = c.post("/api/lists", json={"name": "Trip"}).json()
    lid = [l for l in ls if l["name"] == "Trip"][0]["id"]
    ls = c.patch(f"/api/lists/{lid}", json={"name": "Trip 2"}).json()
    assert any(l["name"] == "Trip 2" for l in ls)
    assert c.delete(f"/api/lists/{lid}").json()["ok"]


def test_phase3_move_event(tmp_path):
    from fastapi.testclient import TestClient
    from famcal.app import create_app
    from famcal.core import Service
    from famcal.db import DB
    from famcal.sources import FixtureSource
    fx = FixtureSource(str(tmp_path / "fx.json"))
    svc = Service(DB(":memory:"), fx)
    svc.db.x("INSERT INTO calendars(id,name,google_id,color,writable) VALUES('kids','Kids',NULL,'#00AA00',1)")
    c = TestClient(create_app(svc, api_key="", data_dir=str(tmp_path), start_sync=False))
    ev = c.post("/api/events", json={"title": "Move me", "start": "2026-11-02T10:00", "end": "2026-11-02T11:00",
                                      "profiles": ["jack"]}).json()
    assert ev["cal"] == "shared"
    ev2 = c.patch(f"/api/events/{ev['id']}", json={"cal": "kids", "title": "Moved"}).json()
    assert ev2["cal"] == "kids" and ev2["title"] == "Moved" and ev2["profiles"] == ["jack"]
    assert ev["id"] in fx.data["kids"] and ev["id"] not in fx.data.get("shared", {})
    assert c.patch(f"/api/events/{ev['id']}", json={"cal": "soccer"}).status_code == 400
    svc.sync()
    assert svc.event(ev["id"])["cal"] == "kids"


def test_phase3_upcoming_reminders(tmp_path):
    from datetime import datetime
    from famcal.core import Service
    from famcal.db import DB
    from famcal.sources import FixtureSource
    svc = Service(DB(":memory:"), FixtureSource(str(tmp_path / "fx.json")))
    svc.create_event({"title": "Dentist", "start": "2026-11-02T10:00", "end": "2026-11-02T11:00", "reminders": [0, 30]}, "shared")
    svc.create_event({"title": "Daily", "start": "2026-10-01T08:00", "end": "2026-10-01T08:15", "rrule": "FREQ=DAILY", "reminders": [5]}, "shared")
    svc.create_event({"title": "No rem", "start": "2026-11-02T12:00", "end": "2026-11-02T13:00"}, "shared")
    r = svc.upcoming_reminders(now=datetime(2026, 11, 2, 9, 0), hours=24)
    ats = [(x["title"], x["at"]) for x in r]
    assert ("Dentist", "2026-11-02T09:30") in ats and ("Dentist", "2026-11-02T10:00") in ats
    assert ("Daily", "2026-11-03T07:55") in ats and not any(t == "No rem" for t, _ in ats)
    assert ats == sorted(ats, key=lambda x: x[1])


def test_bundled_default_config_matches_example():
    here = os.path.dirname(__file__)
    a = json.load(open(os.path.join(here, "..", "famcal", "default_config.json")))
    b = json.load(open(os.path.join(here, "..", "..", "config.example.json")))
    assert a == b and b["profiles"] and b["app"]["camera"]["package"] == ""


def test_doors_proxy_fake_and_threshold(env, monkeypatch):
    svc, fx, c = env
    from famcal import config
    monkeypatch.setitem(config.get(), "doors", {"threshold_min": 5, "sensors": [
        {"name": "Front", "entity": "binary_sensor.front"}, {"name": "Garage", "entity": "binary_sensor.garage"}]})
    monkeypatch.delenv("HA_URL", raising=False)
    d = c.get("/api/doors", headers=H).json()
    assert d["threshold_min"] == 5 and d["alerts"] == [] and all(not x["ok"] for x in d["doors"])
    assert "entity" not in d["doors"][0]
    d = c.post("/api/doors/fake", headers=H, json={"name": "Garage", "minutes": 3}).json()
    assert d["alerts"] == []
    d = c.post("/api/doors/fake", headers=H, json={"name": "Garage", "minutes": 12}).json()
    assert [a["name"] for a in d["alerts"]] == ["Garage"] and d["alerts"][0]["open_min"] >= 12
    h = c.get("/api/home?start=2026-01-01&end=2026-01-02", headers=H).json()
    assert [(a["name"], a["open"]) for a in h["doors"]] == [("Front", False), ("Garage", True)]
    assert c.post("/api/doors/fake", headers=H, json={"clear_all": True}).json()["alerts"] == []


def test_doors_reads_ha_state(env, monkeypatch):
    from famcal.doors import Doors
    from famcal import config
    from datetime import datetime, timedelta, timezone
    monkeypatch.setitem(config.get(), "doors", {"threshold_min": 5, "sensors": [{"name": "Deck", "entity": "binary_sensor.deck"}]})
    d = Doors()
    since = (datetime.now(timezone.utc) - timedelta(minutes=7)).isoformat()
    monkeypatch.setattr(d, "_ha_state", lambda e: {"state": "on", "last_changed": since})
    s = d.status()
    assert s["alerts"][0]["name"] == "Deck" and s["alerts"][0]["open_min"] == 7


def test_controls_fireplace_and_alarm(env, monkeypatch):
    """Fireplace/alarm proxy: explicit services on configured entities only; HA is stubbed (nothing real is called)."""
    svc, fx, c = env
    from famcal import config
    monkeypatch.setitem(config.get(), "controls", {"fireplace": {"entity": "switch.fp"},
                                                  "alarm": {"entity": "alarm_control_panel.am", "arm_mode": "away"}})
    from famcal.controls import Controls
    calls, states = [], {"switch.fp": "off", "alarm_control_panel.am": "disarmed"}
    def fake_ha(self, method, path, body=None):
        if method == "GET":
            return {"state": states[path.rsplit("/", 1)[1]]}
        calls.append((path, body)); return []
    monkeypatch.setattr(Controls, "_ha", fake_ha)
    d = c.get("/api/doors", headers=H).json()["controls"]
    assert d["fireplace"]["on"] is False and d["alarm"]["armed"] is False and d["alarm"]["ok"]
    r = c.post("/api/controls/fireplace", headers=H, json={"on": True, "dry_run": True}).json()
    assert r["call"] == {"domain": "switch", "service": "turn_on", "data": {"entity_id": "switch.fp"}} and calls == []
    r = c.post("/api/controls/alarm", headers=H, json={"armed": False, "dry_run": True}).json()
    assert r["call"]["service"] == "alarm_disarm" and calls == []
    states["switch.fp"] = "on"
    r = c.post("/api/controls/fireplace", headers=H, json={"on": False}).json()
    assert calls == [("/api/services/switch/turn_off", {"entity_id": "switch.fp"})]
    r = c.post("/api/controls/alarm", headers=H, json={"armed": True}).json()
    assert calls[-1] == ("/api/services/alarm_control_panel/alarm_arm_away", {"entity_id": "alarm_control_panel.am"})
    assert c.post("/api/controls/fireplace", headers=H, json={"on": "yes"}).status_code == 400
    assert c.post("/api/controls/garage", headers=H, json={"on": True}).status_code == 404
    assert "controls" in c.get("/api/home?start=2026-01-01&end=2026-01-02", headers=H).json()


def test_reward_redeem_subtracts_stars(env):
    svc, fx, c = env
    r = c.post("/api/rewards", headers=H, json={"title": "Pick the movie", "emoji": "🎬", "cost": 20}).json()
    c.post("/api/stars/adjust", headers=H, json={"profile_id": "jack", "delta": 25, "reason": "t"})
    assert c.post(f"/api/rewards/{r['id']}/redeem", headers=H, json={"profile_id": "jack"}).json()["stars"] == 5
    assert c.post(f"/api/rewards/{r['id']}/redeem", headers=H, json={"profile_id": "jack"}).status_code >= 400


# ---------------------------------------------------------------- migration safety (2026-10-29)
class _CountingSource(FixtureSource):
    def __init__(self, path):
        super().__init__(path); self.tag_writes = []; self.creates = []
    def set_tags(self, cal_id, ev_id, profiles):
        self.tag_writes.append(ev_id); super().set_tags(cal_id, ev_id, profiles)
    def create(self, cal_id, ev):
        r = super().create(cal_id, ev); self.creates.append(r["id"]); return r


def _svc(tmp_path, events=()):
    src = _CountingSource(str(tmp_path / "fx.json"))
    src.seed("shared", list(events))
    return Service(DB(str(tmp_path / "db.sqlite")), src), src


def test_sync_never_writes_auto_tags_to_source(tmp_path):
    evs = [{"id": f"g{i}", "title": t, "start": "2026-11-0%dT10:00" % (i + 1), "end": "2026-11-0%dT11:00" % (i + 1), "updated": "u"}
           for i, t in enumerate(["Jack soccer", "Liv dentist", "Dinner"])]
    svc, src = _svc(tmp_path, evs)
    svc.sync(); svc.sync()
    assert src.tag_writes == [] and src.creates == []
    assert svc.event("g0")["profiles"]            # still auto-tagged, in the helper DB
    # a manual tag and an app-created event are mirrored to the source
    svc.set_tags("g2", ["family"] if "family" in svc.valid_ids() else [])
    assert src.tag_writes == ["g2"]
    svc.create_event({"title": "New", "start": "2026-11-09T09:00", "profiles": []})
    assert len(src.creates) == 1


def test_nothing_migrates_automatically(tmp_path):
    import inspect
    from famcal import oauth, core, app as appmod, google_setup
    for m in (oauth, core, appmod, google_setup):
        assert "migrate_native" not in inspect.getsource(m)
        assert "famcal.migrate import" not in inspect.getsource(m) and "from .migrate" not in inspect.getsource(m)
    svc, src = _svc(tmp_path)
    svc.db.x("INSERT INTO events(id,cal,title,start,origin,ecal_id) VALUES('ec1','shared','Native','2026-11-03T10:00','ecal-native','1')")
    c = TestClient(create_app(svc, api_key="k", start_sync=False))
    c.post("/api/sync", headers={"X-API-Key": "k"})
    svc.sync()
    assert src.creates == [] and svc.event("ec1")["title"] == "Native"


def test_cleanup_stale_migrated_copies(tmp_path):
    from famcal.migrate import cleanup_stale
    svc, _ = _svc(tmp_path)
    x = svc.db.x
    x("INSERT INTO events(id,cal,title,start,origin,deleted) VALUES('gcopy','shared','Boat','2026-08-01T09:00','google',1)")
    x("INSERT INTO tags(event_id,profiles,source) VALUES('gcopy','[]','manual')")
    x("INSERT INTO events(id,cal,title,start,origin,deleted) VALUES('glive','shared','Keep','2026-08-01T09:00','google',0)")
    x("INSERT INTO events(id,cal,title,start,origin,deleted,ecal_id) VALUES('ec9','shared','Boat','2026-08-01T09:00','ecal-native-migrated',0,'9')")
    assert cleanup_stale(svc.db, ["gcopy", "glive"]) == (1, 1)
    assert svc.db.one("SELECT 1 FROM events WHERE id='gcopy'") is None and svc.db.one("SELECT 1 FROM tags WHERE event_id='gcopy'") is None
    assert svc.db.one("SELECT 1 FROM events WHERE id='glive'")
    assert svc.db.one("SELECT origin FROM events WHERE id='ec9'")["origin"] == "ecal-native"
    # a full sync keeps the eCalendar-only rows
    svc.sync()
    assert svc.db.one("SELECT deleted FROM events WHERE id='ec9'")["deleted"] == 0


def _g(id_, title, start, rrule=None):
    s = {"date": start} if len(start) == 10 else {"dateTime": start + ":00-05:00"}
    g = {"id": id_, "summary": title, "start": s, "end": s, "updated": "u", "status": "confirmed"}
    if rrule:
        g["recurrence"] = ["RRULE:" + rrule]
    return g


def test_migration_plan_dedupes(tmp_path):
    from famcal.migrate import plan
    svc, _ = _svc(tmp_path)
    rows = [("n1", "Boat", "2026-08-01T09:00", None), ("n2", "boat!", "2026-08-02T09:00", None),
            ("n3", "Dentist", "2026-08-03T10:00", None), ("n4", "Swim", "2026-08-04T17:00", None),
            ("n5", "Trash day", "2026-08-03T07:00", "FREQ=WEEKLY;BYDAY=MO"), ("n6", "Brand new", "2026-07-01T08:00", None),
            ("n7", "Anniversary", "2026-08-26", "FREQ=YEARLY;BYMONTH=8;BYMONTHDAY=26")]
    for i, t, st, rr in rows:
        svc.db.x("INSERT INTO events(id,cal,title,start,end,all_day,rrule,origin,ecal_id) VALUES(?,?,?,?,?,?,?,?,?)",
                 (i, "shared", t, st, st, int(len(st) == 10), rr, "ecal-native", i))
    google = [_g("a", "Boat", "2026-08-01T09:00"), _g("b", "Boat", "2026-08-02T15:00"),
              _g("c", "Swim", "2026-07-07T17:00", "FREQ=WEEKLY;BYDAY=TU"), _g("d", "Trash Day", "2026-01-05T07:00", "FREQ=WEEKLY;BYDAY=MO")]
    items = {i["native_id"]: i for i in plan(svc.db, google)}
    assert items["n1"]["action"] == "skip" and items["n1"]["match"]["id"] == "a"
    assert items["n2"]["action"] == "skip" and "time differs" in items["n2"]["reason"]
    assert items["n3"]["action"] == "create"
    assert items["n4"]["action"] == "skip" and "covered" in items["n4"]["reason"]
    assert items["n5"]["action"] == "skip" and "series" in items["n5"]["reason"]
    assert items["n6"]["action"] == "create"            # older rows are included (no date cutoff)
    assert items["n7"]["action"] == "create" and items["n7"]["rrule"]


def test_migration_apply_and_undo(tmp_path):
    from famcal.migrate import plan, apply, undo
    svc, src = _svc(tmp_path)
    svc.db.x("INSERT INTO events(id,cal,title,start,end,origin,ecal_id) VALUES('n1','shared','Dentist','2026-08-03T10:00','2026-08-03T11:00','ecal-native','1')")
    svc.db.x("INSERT INTO tags(event_id,profiles,source) VALUES('n1','[\"jack\"]','import')") if "jack" in svc.valid_ids() else None
    rb = str(tmp_path / "rb.json")
    items = plan(svc.db, [])
    done = apply(svc, items, rb)
    assert len(done) == 1 and json.load(open(rb))["created"][0]["google_id"] == src.creates[0]
    assert svc.db.one("SELECT origin,deleted FROM events WHERE id='n1'") == {"origin": "ecal-native-migrated", "deleted": 1}
    assert apply(svc, plan(svc.db, []), rb) == done        # re-running creates nothing new
    assert len(src.creates) == 1
    assert undo(svc, rb) == 1
    assert svc.db.one("SELECT origin,deleted FROM events WHERE id='n1'") == {"origin": "ecal-native", "deleted": 0}


# ---------------------------------------------------------------- eCalendar-only events (read-only)
def _gw(eid, title, start, end=None, allday=0, rrule=None, src=0):
    return {"eventId": eid, "title": title, "startDatetime": start, "endDatetime": end or start, "isAllDay": allday,
            "eventSource": src, "eventType": 0, "isRecurring": int(bool(rrule)), "rrule": rrule, "isDeleted": 0,
            "syncThirdEventId": "g" if src == 2 else None, "syncCalendarId": None, "userCalendarCategoryIds": None}


def test_ecal_feed_refresh_dedupe_and_local_edits(tmp_path):
    from datetime import date
    from famcal.ecal_feed import refresh, dedupe
    svc, src = _svc(tmp_path)
    x = svc.db.x
    # Google already has: a yearly birthday and a one-off; PlayMetrics has a practice
    x("INSERT INTO events(id,cal,title,start,end,rrule,origin) VALUES('gb','shared','Liv Bday!','2026-04-26','2026-04-26','FREQ=YEARLY','google')")
    x("INSERT INTO events(id,cal,title,start,end,origin) VALUES('pm','soccer','Boys U9 - Practice','2026-11-03T17:30','2026-11-03T18:30','ics')")
    rows = [_gw("1", "Dad Bday", "2026-10-01 00:00:00", allday=1, rrule="FREQ=YEARLY;BYMONTH=10;BYMONTHDAY=1"),
            _gw("2", "Liv Bday", "2027-04-26 00:00:00", allday=1, rrule="FREQ=YEARLY;BYMONTH=4;BYMONTHDAY=26"),
            _gw("3", "Jack soccer practice", "2026-11-03 23:30:00", "2026-11-04 00:30:00"),
            _gw("4", "Liv - No School", "2026-11-03 00:00:00", allday=1),
            _gw("5", "Block for CT", "2026-11-02 15:00:00", src=2),                    # Google-synced: ignored
            _gw("6", "Dad Bday", "2027-10-01 00:00:00", allday=1, rrule="FREQ=YEARLY;BYMONTH=10;BYMONTHDAY=1")]  # next year, new id
    st = refresh(svc.db, rows, date(2026, 10, 1), date(2027, 6, 1))
    assert st["added"] == 4
    assert svc.event("ec3")["start"] == "2026-11-03T17:30"                                # UTC -> Chicago
    hidden, why = dedupe(svc.db)
    assert set(why) == {"ec2", "ec3"} and hidden == 2 and svc.event("ec6") is None
    shown = {e["id"] for e in svc.instances(date(2026, 9, 30), date(2026, 11, 4))}
    assert {"ec1", "ec4"} <= shown and "ec3" not in shown and "pm" in shown
    assert svc.event("ec1")["source"] == "ecalendar" and svc.event("ec1")["local_only"]
    # edits stay local: nothing goes to the source, and a refresh doesn't overwrite them
    c = TestClient(create_app(svc, api_key="k", start_sync=False))
    c.patch("/api/events/ec4", json={"title": "Liv - No School!"}, headers={"X-API-Key": "k"})
    c.put("/api/events/ec4/tags", json={"profiles": []}, headers={"X-API-Key": "k"})
    c.delete("/api/events/ec1", headers={"X-API-Key": "k"})
    assert src.creates == [] and src.tag_writes == [] and src.data.get("shared", {}) == {}
    refresh(svc.db, rows, date(2026, 10, 1), date(2027, 6, 1))
    assert svc.event("ec4")["title"] == "Liv - No School!"
    assert svc.db.one("SELECT deleted FROM events WHERE id='ec1'")["deleted"] == 1
    # an event removed from the eCalendar disappears; an empty response changes nothing
    refresh(svc.db, rows[1:3], date(2026, 10, 1), date(2027, 6, 1))
    assert svc.db.one("SELECT deleted FROM events WHERE id='ec4'")["deleted"] == 0       # edited locally: kept
    assert svc.db.one("SELECT deleted FROM events WHERE id='ec1'")["deleted"] == 1       # local delete sticks
    assert refresh(svc.db, [], date(2026, 10, 1), date(2027, 6, 1)) == {"skipped": "empty response"}


def test_no_auto_tags_on_past_events(tmp_path):
    from datetime import date, timedelta
    past = (date.today() - timedelta(days=3)).isoformat()
    fut = (date.today() + timedelta(days=3)).isoformat()
    evs = [{"id": "p", "title": "Jack soccer", "start": past + "T10:00", "end": past + "T11:00", "updated": "u"},
           {"id": "f", "title": "Jack soccer", "start": fut + "T10:00", "end": fut + "T11:00", "updated": "u"},
           {"id": "q", "title": "Mystery", "start": past + "T10:00", "end": past + "T11:00", "updated": "u"}]
    svc, src = _svc(tmp_path, evs)
    svc.sync()
    assert svc.db.one("SELECT profiles FROM tags WHERE event_id='p'")["profiles"] == "[]"
    assert svc.db.one("SELECT profiles FROM tags WHERE event_id='f'")["profiles"] != "[]"
    assert all(e["id"] not in ("p", "q") for e in svc.to_tag())
    # previously stored auto tags on past events are cleared; hand tags stay
    svc.db.x("UPDATE tags SET profiles='[\"x\"]', source='rule' WHERE event_id='p'")
    svc.db.x("UPDATE tags SET profiles='[\"y\"]', source='manual', rule='tagged by hand' WHERE event_id='q'")
    assert svc.clear_past_auto_tags() == 1
    assert svc.db.one("SELECT profiles FROM tags WHERE event_id='q'")["profiles"] == '["y"]'
