"""Groups: each group manages its own houses, data sources and members, and sees nothing of the others."""

import pytest
from conftest import role_id
from fastapi.testclient import TestClient

from watt_lanes.main import app

PASSWORD = "member-password"


def login(username):
    c = TestClient(app)
    assert c.post("/api/auth/login", json={"username": username, "password": PASSWORD}).status_code == 200
    return c


@pytest.fixture()
def world(client, house, source):
    """The administrator's group (a house, a Home Assistant), and a second group with its manager, Greg."""
    home = client.get("/api/groups").json()[0]
    team = client.post("/api/groups", json={"name": "Colleagues", "max_members": 2}).json()
    r = client.post("/api/users", json={"username": "greg", "password": PASSWORD, "group_id": team["id"], "group_manager": True})
    assert r.status_code == 201, r.text
    opened = [login("greg")]
    yield {"admin": client, "home": home, "house": house, "source": source, "team": team, "greg": opened[0], "opened": opened}
    for c in opened:
        c.close()


def test_existing_installation_is_one_group(client, house):
    (home,) = client.get("/api/groups").json()
    assert (home["name"], home["members"], home["managers"], home["houses"]) == ("Default", 1, ["Ada Admin"], 1)
    me = client.get("/api/auth/me").json()
    assert (me["group_id"], me["group_name"], me["manages_group"]) == (home["id"], "Default", True)
    assert (house["group_id"], house["group_name"]) == (home["id"], "Default")  # a new house joins the group of who adds it


def test_group_admin_api(client, house):
    assert client.post("/api/groups", json={"name": "default"}).status_code == 409  # names are unique, whatever the case
    g = client.post("/api/groups", json={"name": " Family ", "max_members": 3, "notes": "cousins"}).json()
    assert (g["name"], g["max_members"], g["members"], g["houses"]) == ("Family", 3, 0, 0)
    assert client.put(f"/api/groups/{g['id']}", json={"name": "Family", "max_members": 0}).status_code == 422
    assert client.put(f"/api/groups/{g['id']}", json={"name": "Family", "max_members": 6}).json()["max_members"] == 6
    # A house can be moved to another group by an administrator; a group with something in it can't be deleted
    moved = client.put(f"/api/houses/{house['id']}", json={"name": house["name"], "group_id": g["id"]}).json()
    assert moved["group_name"] == "Family"
    assert client.delete(f"/api/groups/{g['id']}").status_code == 409
    client.put(f"/api/houses/{house['id']}", json={"name": house["name"], "group_id": house["group_id"]})
    assert client.delete(f"/api/groups/{g['id']}").status_code == 204
    assert client.post("/api/houses", json={"name": "Ghost", "group_id": 9999}).status_code == 422


def test_a_group_manager_runs_their_own_group(world, fake_ha):
    greg, team = world["greg"], world["team"]
    me = greg.get("/api/auth/me").json()
    assert (me["group_name"], me["manages_group"], me["permissions"]) == ("Colleagues", True, [])
    assert greg.get("/api/houses").json() == [] and greg.get("/api/sources").json() == []

    # Their own house and Home Assistant; the same names as in the other group are fine
    mine = greg.post("/api/houses", json={"name": "Gaspard 16"})
    assert mine.status_code == 201 and mine.json()["group_name"] == "Colleagues"
    mine = mine.json()
    assert greg.post("/api/houses", json={"name": "gaspard 16"}).status_code == 409  # unique in the group
    assert greg.post("/api/houses", json={"name": "Elsewhere", "group_id": world["home"]["id"]}).status_code == 403
    assert greg.put(f"/api/houses/{mine['id']}", json={"name": "Gaspard 16", "main_fuse_a": 25}).json()["main_fuse_a"] == 25
    assert greg.put(f"/api/houses/{mine['id']}", json={"name": "Gaspard 16", "group_id": world["home"]["id"]}).status_code == 403
    ha = greg.post("/api/sources", json={"name": "Our HA", "config": {"url": "http://ha.team:8123", "token": "t"}})
    assert ha.status_code == 201 and ha.json()["group_name"] == "Colleagues" and "token" not in ha.json()["config"]
    ha = ha.json()
    assert greg.post("/api/sources", json={"name": "Theirs", "group_id": world["home"]["id"], "config": {"url": "http://x", "token": "t"}}).status_code == 403
    assert [s["name"] for s in greg.get("/api/sources").json()] == ["Our HA"]

    # Their house's sensors come from their source, not from the other group's
    grid = greg.get(f"/api/houses/{mine['id']}/devices").json()[0]
    assert grid["kind"] == "grid"
    ok = greg.post(f"/api/devices/{grid['id']}/sensors", json={"source_id": ha["id"], "metric": "power", "entity_id": "sensor.p1_power"})
    assert ok.status_code == 201, ok.text
    stolen = greg.post(f"/api/devices/{grid['id']}/sensors", json={"source_id": world["source"]["id"], "metric": "power", "entity_id": "sensor.x"})
    assert stolen.status_code == 404

    # The administrator sees both groups
    admin = world["admin"]
    assert sorted((h["name"], h["group_name"]) for h in admin.get("/api/houses").json()) == [("Gaspard 16", "Colleagues"), ("Gaspard 16", "Default")]
    assert sorted(s["group_name"] for s in admin.get("/api/sources").json()) == ["Colleagues", "Default"]
    assert admin.delete(f"/api/groups/{team['id']}").status_code == 409

    # A house can be deleted by its manager, with its devices and measurements
    spare = greg.post("/api/houses", json={"name": "Spare"}).json()
    assert greg.delete(f"/api/houses/{spare['id']}").status_code == 204


def test_nothing_of_another_group_is_reachable(world):
    greg, house, src = world["greg"], world["house"], world["source"]
    admin = world["admin"]
    grid = admin.get(f"/api/houses/{house['id']}/devices").json()[0]
    sensor = admin.post(f"/api/devices/{grid['id']}/sensors", json={"source_id": src["id"], "metric": "power", "entity_id": "sensor.grid"}).json()
    tariff = admin.post(f"/api/houses/{house['id']}/tariffs", json={"name": "Fixed", "valid_from": "2026-01-01", "import_price": 0.3}).json()
    for method, url, body in (
        ("get", f"/api/houses/{house['id']}", None),
        ("get", f"/api/houses/{house['id']}/live", None),
        ("get", f"/api/houses/{house['id']}/energy", None),
        ("put", f"/api/houses/{house['id']}", {"name": "Hijacked"}),
        ("delete", f"/api/houses/{house['id']}", None),
        ("post", f"/api/houses/{house['id']}/devices", {"kind": "consumer", "name": "x"}),
        ("put", f"/api/devices/{grid['id']}", {"kind": "grid", "name": "x"}),
        ("delete", f"/api/sensors/{sensor['id']}", None),
        ("put", f"/api/tariffs/{tariff['id']}", {"name": "x", "valid_from": "2026-01-01", "import_price": 0.1}),
        ("put", f"/api/sources/{src['id']}", {"name": "Hijacked"}),
        ("delete", f"/api/sources/{src['id']}", None),
        ("get", f"/api/sources/{src['id']}/entities", None),
        ("post", f"/api/houses/{house['id']}/backfill", {"days": 1}),
        ("put", f"/api/users/{admin.get('/api/auth/me').json()['id']}", {"username": "admin", "active": False}),
        ("delete", f"/api/users/{admin.get('/api/auth/me').json()['id']}", None),
        ("post", "/api/groups", {"name": "Mine too"}),
        ("put", f"/api/groups/{world['team']['id']}", {"name": "Colleagues", "max_members": 99}),
        ("put", "/api/settings/sso", {}),
    ):
        r = getattr(greg, method)(url, **({"json": body} if body is not None else {}))
        assert r.status_code in (403, 404), (method, url, r.status_code, r.text)
    assert admin.get(f"/api/houses/{house['id']}").json()["name"] == "Gaspard 16"


def test_members_and_the_group_limit(world):
    greg, admin, team = world["greg"], world["admin"], world["team"]
    mine = greg.post("/api/houses", json={"name": "Gaspard 12"}).json()
    owner, viewer, administrator, analyst = role_id("Owner"), role_id("Viewer"), role_id("Administrator"), role_id("Analyst")

    # A member, with a role on the group's house
    body = {"username": "mia", "password": PASSWORD, "grants": [{"house_id": mine["id"], "role_id": viewer}], "group_id": world["home"]["id"], "group_manager": True}
    mia = greg.post("/api/users", json=body)
    assert mia.status_code == 201, mia.text
    mia = mia.json()
    assert (mia["group_name"], mia["group_manager"]) == ("Colleagues", False)  # their own group, and not a manager: that's the administrator's call
    assert [u["username"] for u in greg.get("/api/users").json()] == ["greg", "mia"]

    # What a manager can't do: privileged roles, houses of other groups, more members than allowed
    assert greg.post("/api/users", json={"username": "eve", "password": PASSWORD, "role_id": administrator}).status_code == 403
    assert greg.put(f"/api/users/{mia['id']}", json={"username": "mia", "role_id": analyst}).status_code == 403
    assert greg.put(f"/api/users/{mia['id']}", json={"username": "mia", "grants": [{"house_id": world["house"]["id"], "role_id": owner}]}).status_code == 422
    full = greg.post("/api/users", json={"username": "tom", "password": PASSWORD})
    assert full.status_code == 409 and "limited to 2 member(s)" in full.json()["detail"]
    assert admin.post("/api/users", json={"username": "tom", "password": PASSWORD, "group_id": team["id"]}).status_code == 409  # the limit holds for everyone

    # The member sees the group's house, and manages nothing
    world["opened"].append(login("mia"))
    m = world["opened"][-1]
    assert [h["name"] for h in m.get("/api/houses").json()] == ["Gaspard 12"]
    assert m.get("/api/auth/me").json()["manages_group"] is False
    for method, url, body in (
        ("post", "/api/houses", {"name": "Mine"}),
        ("post", "/api/sources", {"name": "Mine", "config": {"url": "http://x", "token": "t"}}),
        ("get", "/api/users", None),
        ("delete", f"/api/houses/{mine['id']}", None),
        ("put", f"/api/houses/{mine['id']}", {"name": "Mine now"}),
    ):
        assert getattr(m, method)(url, **({"json": body} if body else {})).status_code == 403, url

    # A disabled member frees a place; the administrator raises the limit and names a second manager
    greg.put(f"/api/users/{mia['id']}", json={"username": "mia", "active": False, "grants": [{"house_id": mine["id"], "role_id": viewer}]})
    assert greg.post("/api/users", json={"username": "tom", "password": PASSWORD}).status_code == 201
    assert greg.put(f"/api/users/{mia['id']}", json={"username": "mia", "active": True}).status_code == 409  # no place left to come back
    admin.put(f"/api/groups/{team['id']}", json={"name": "Colleagues", "max_members": 3})
    assert greg.put(f"/api/users/{mia['id']}", json={"username": "mia", "active": True}).status_code == 200
    promoted = admin.put(f"/api/users/{mia['id']}", json={"username": "mia", "group_manager": True}).json()
    assert promoted["group_manager"] and admin.get("/api/groups").json()[0]["managers"] == ["greg", "mia"]
    assert greg.put(f"/api/users/{mia['id']}", json={"username": "mia"}).json()["group_manager"] is True  # a manager's edit keeps it
    assert greg.delete(f"/api/users/{mia['id']}").status_code == 204 and greg.delete(f"/api/users/{greg.get('/api/auth/me').json()['id']}").status_code == 409


def test_an_administrator_in_a_group_is_not_managed_by_its_manager(world):
    """The administrator is a member of the first group: another manager of that group can't touch that account."""
    admin, home = world["admin"], world["home"]
    admin.post("/api/users", json={"username": "partner", "password": PASSWORD, "group_id": home["id"], "group_manager": True})
    world["opened"].append(login("partner"))
    partner = world["opened"][-1]
    boss = admin.get("/api/auth/me").json()
    assert {u["username"] for u in partner.get("/api/users").json()} == {"admin", "partner"}
    assert partner.put(f"/api/users/{boss['id']}", json={"username": "admin", "active": False}).status_code == 403
    assert partner.delete(f"/api/users/{boss['id']}").status_code == 403
    assert [h["name"] for h in partner.get("/api/houses").json()] == ["Gaspard 16"]  # the houses of the group, as its manager
    assert partner.put(f"/api/houses/{world['house']['id']}", json={"name": "Gaspard 16", "main_fuse_a": 32}).json()["main_fuse_a"] == 32
    assert partner.put(f"/api/sources/{world['source']['id']}", json={"name": "Renamed", "config": {"url": "http://ha.local:8123"}}).json()["name"] == "Renamed"
