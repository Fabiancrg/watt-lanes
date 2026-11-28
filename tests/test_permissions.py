"""Roles, per-house permissions, API tokens, sign-in sessions and the audit log."""

from conftest import ADMIN_PASSWORD, role_id
from fastapi.testclient import TestClient

from watt_lanes.main import app


def _device(c, house_id, **kw):
    return c.post(f"/api/houses/{house_id}/devices", json={"kind": "consumer", "name": "Boiler", "phase": "L1"} | kw)


def _user(client, username, global_role=None, grants=()):
    body = {"username": username, "password": "user-password", "role_id": role_id(global_role) if global_role else None,
            "grants": [{"house_id": c, "role_id": role_id(r)} for c, r in grants]}  # fmt: skip
    r = client.post("/api/users", json=body)
    assert r.status_code == 201, r.text
    c = TestClient(app)
    assert c.post("/api/auth/login", json={"username": username, "password": "user-password"}).status_code == 200
    return c


def test_a_different_role_on_each_house(client, house):
    other = client.post("/api/houses", json={"name": "Gaspard 18"}).json()
    mia = _user(client, "mia", None, [(house["id"], "Owner"), (other["id"], "Viewer")])
    me = mia.get("/api/auth/me").json()
    assert me["permissions"] == [] and set(me["house_permissions"][str(house["id"])]) == {"house:view", "house:edit", "sensors:edit", "tariffs:edit"}
    assert me["house_permissions"][str(other["id"])] == ["house:view"]

    assert {h["name"] for h in mia.get("/api/houses").json()} == {"Gaspard 16", "Gaspard 18"}
    assert _device(mia, house["id"]).status_code == 201
    assert _device(mia, other["id"]).status_code == 403  # viewer there
    assert mia.get(f"/api/houses/{other['id']}/devices").status_code == 200  # but may see it
    assert mia.put(f"/api/houses/{other['id']}", json={"name": "Renamed"}).status_code == 403
    assert mia.post(f"/api/houses/{other['id']}/tariffs", json={"name": "Fixed", "valid_from": "2026-01-01", "import_price": 0.3}).status_code == 403
    assert mia.post(f"/api/houses/{house['id']}/tariffs", json={"name": "Fixed", "valid_from": "2026-01-01", "import_price": 0.3}).status_code == 201
    assert mia.delete(f"/api/houses/{house['id']}").status_code == 403  # deleting a house: houses:manage or the group's manager
    mia.close()


def test_custom_role_and_all_houses(client, house):
    other = client.post("/api/houses", json={"name": "Gaspard 18"}).json()
    # An installer: edits every house and adds houses, nothing else
    r = client.post("/api/roles", json={"name": "Installer", "permissions": ["house:*", "houses:manage"], "all_houses": True})
    assert r.status_code == 201 and r.json()["permissions"] == ["house:*", "houses:manage"]
    assert client.post("/api/roles", json={"name": "INSTALLER", "permissions": []}).status_code == 409
    assert client.post("/api/roles", json={"name": "Bad", "permissions": ["nope:x"]}).status_code == 422
    fm = _user(client, "fred", "Installer")
    assert fm.put(f"/api/houses/{other['id']}", json={"name": "Gaspard 18 bis"}).status_code == 200
    assert fm.post("/api/houses", json={"name": "New house"}).status_code == 201
    assert _device(fm, house["id"]).status_code == 201
    grid = next(d for d in client.get(f"/api/houses/{house['id']}/devices").json() if d["kind"] == "grid")
    assert fm.post(f"/api/devices/{grid['id']}/sensors", json={"source_id": 1, "metric": "power", "entity_id": "sensor.x"}).status_code == 403  # no sensors:edit
    assert fm.get("/api/users").status_code == 403
    fm.close()


def test_role_rules(client):
    roles = {r["name"]: r for r in client.get("/api/roles").json()}
    assert {"Administrator", "Owner", "Viewer", "Analyst"} <= set(roles)
    assert client.delete(f"/api/roles/{roles['Owner']['id']}").status_code == 409  # built-in
    # Removing user management from the only administrator's role is refused
    admin = roles["Administrator"]
    body = {"name": "Administrator", "permissions": ["house:view"], "all_houses": True}
    assert client.put(f"/api/roles/{admin['id']}", json=body).status_code == 409
    custom = client.post("/api/roles", json={"name": "Temp", "permissions": ["house:view"]}).json()
    client.post("/api/users", json={"username": "tom", "role_id": custom["id"]})
    assert client.delete(f"/api/roles/{custom['id']}").status_code == 409  # in use
    cat = client.get("/api/roles/permissions").json()
    assert "users:manage" in {p["name"] for p in cat["global"]} and "sensors:edit" in {p["name"] for p in cat["house"]}


def test_api_tokens_have_their_own_access(client, house):
    other = client.post("/api/houses", json={"name": "Gaspard 18"}).json()
    # A token with the Owner role, on one house only
    r = client.post("/api/tokens", json={"name": "Home Assistant", "description": "Reads the house", "role_id": role_id("Owner"),
                                         "house_ids": [house["id"]], "expires_days": 30})  # fmt: skip
    assert r.status_code == 201, r.text
    tok = r.json()
    raw = tok["token"]
    assert raw.startswith("wl_") and tok["prefix"] == raw[:12] and tok["role_name"] == "Owner" and tok["house_ids"] == [house["id"]]
    assert "house:edit" in tok["permissions"] and tok["created_by"] == "Ada Admin"
    api = TestClient(app)
    h = {"Authorization": f"Bearer {raw}"}
    assert [x["id"] for x in api.get("/api/houses", headers=h).json()] == [house["id"]]  # only its house
    assert api.get(f"/api/houses/{other['id']}/live", headers=h).status_code == 404
    assert api.get(f"/api/houses/{house['id']}/live", headers=h).status_code == 200
    assert _device(api, house["id"]).status_code == 401  # no header: not signed in
    assert api.post(f"/api/houses/{house['id']}/devices", headers=h, json={"kind": "consumer", "name": "Oven"}).status_code == 201
    assert api.post(f"/api/houses/{other['id']}/devices", headers=h, json={"kind": "consumer", "name": "Oven"}).status_code == 404
    assert api.get("/api/users", headers=h).status_code == 403
    assert api.get("/api/tokens", headers=h).status_code == 403  # tokens are managed from a browser
    assert api.get("/api/auth/sessions", headers=h).status_code == 403
    me = api.get("/api/auth/me", headers=h).json()
    assert me["via_token"] and me["house_permissions"] == {str(house["id"]): sorted(me["house_permissions"][str(house["id"])])}
    # Change its access without changing the secret: chosen permissions, all houses, read only
    upd = client.put(f"/api/tokens/{tok['id']}", json={"name": "Home Assistant", "permissions": ["house:view"], "house_ids": None})
    assert upd.status_code == 200 and upd.json()["role_id"] is None and upd.json()["house_ids"] is None
    assert len(api.get("/api/houses", headers=h).json()) == 2
    assert api.post(f"/api/houses/{house['id']}/devices", headers=h, json={"kind": "consumer", "name": "Oven"}).status_code == 403
    assert client.put(f"/api/tokens/{tok['id']}", json={"name": "x", "permissions": []}).status_code == 422  # no access at all
    assert client.post("/api/tokens", json={"name": "bad", "permissions": ["root"]}).status_code == 422
    assert client.post("/api/tokens", json={"name": "bad", "permissions": ["house:view"], "house_ids": [999]}).status_code == 422
    listed = client.get("/api/tokens").json()
    assert listed[0]["last_used_at"] is not None and "token" not in listed[0]
    assert client.post(f"/api/tokens/{tok['id']}/revoke").json()["revoked"] is True
    assert api.get("/api/houses", headers=h).status_code == 401
    assert client.delete(f"/api/tokens/{tok['id']}").status_code == 204
    assert {e["action"] for e in client.get("/api/audit?action=token.").json()["items"]} >= {"token.created", "token.updated", "token.revoked", "token.deleted"}
    api.close()


def test_token_rules(client, house, make_driver):
    dave = make_driver([house["id"]])
    assert dave.get("/api/tokens").status_code == 403  # an Owner has no tokens:manage
    r = client.post("/api/tokens", json={"name": "ci", "role_id": role_id("Viewer")}).json()
    viewer_role = role_id("Viewer")
    # A role used by a token can't be deleted; custom roles only
    custom = client.post("/api/roles", json={"name": "Robot", "permissions": ["house:view"]}).json()
    client.put(f"/api/tokens/{r['id']}", json={"name": "ci", "role_id": custom["id"]})
    assert client.delete(f"/api/roles/{custom['id']}").status_code == 409
    assert viewer_role
    # The token stops working when its creator is disabled
    other_admin = client.post("/api/users", json={"username": "boss2", "role_id": role_id("Administrator"), "password": "boss-password"}).json()
    boss = TestClient(app)
    boss.post("/api/auth/login", json={"username": "boss2", "password": "boss-password"})
    t2 = boss.post("/api/tokens", json={"name": "boss token", "permissions": ["house:view"]}).json()
    h = {"Authorization": f"Bearer {t2['token']}"}
    assert boss.get("/api/houses", headers=h).status_code == 200
    client.put(f"/api/users/{other_admin['id']}", json={"username": "boss2", "role_id": role_id("Administrator"), "active": False})
    assert TestClient(app).get("/api/houses", headers=h).status_code == 401
    boss.close()


def test_sign_in_sessions(client):
    other = TestClient(app, headers={"User-Agent": "Mozilla/5.0 (iPhone) Safari/605.1"})
    assert other.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}).status_code == 200
    rows = client.get("/api/auth/sessions").json()
    assert len(rows) == 2 and sum(r["current"] for r in rows) == 1
    phone = next(r for r in rows if not r["current"])
    assert "iPhone" in phone["user_agent"] and phone["method"] == "password"
    assert client.delete(f"/api/auth/sessions/{phone['id']}").status_code == 204
    assert other.get("/api/auth/me").status_code == 401
    assert client.delete("/api/auth/sessions/short").status_code == 404
    assert other.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}).status_code == 200
    assert client.post("/api/auth/sessions/revoke-others").status_code == 204
    assert other.get("/api/auth/me").status_code == 401 and client.get("/api/auth/me").status_code == 200
    other.close()


def test_audit_log(client, house, make_driver):
    client.post("/api/auth/login", json={"username": "admin", "password": "nope"})
    client.put(f"/api/houses/{house['id']}", json={"name": "Gaspard 16 bis"})
    dave = make_driver([house["id"]])
    events = client.get("/api/audit").json()
    actions = [e["action"] for e in events["items"]]
    assert {"setup", "login.failed", "house.updated", "houses.update", "user.created", "login"} <= set(actions)
    upd = next(e for e in events["items"] if e["action"] == "houses.update")
    assert upd["username"] == "admin" and upd["target"] == f"houses:{house['id']}"
    assert client.get("/api/audit?action=login.").json()["total"] >= 2
    assert client.get("/api/audit?username=dave").json()["items"][0]["action"] == "login"
    assert dave.get("/api/audit").status_code == 403
