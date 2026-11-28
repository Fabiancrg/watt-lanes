"""What a user with a role on some houses sees and may do."""


def test_a_viewer_sees_only_their_houses(client, house, make_driver):
    other = client.post("/api/houses", json={"name": "Gaspard 18"}).json()
    dave = make_driver([house["id"]], role="Viewer")

    assert [h["name"] for h in dave.get("/api/houses").json()] == ["Gaspard 16"]
    assert dave.get(f"/api/houses/{other['id']}").status_code == 404
    assert dave.get(f"/api/houses/{other['id']}/energy").status_code == 404
    assert dave.get(f"/api/houses/{other['id']}/power").status_code == 404
    assert dave.post("/api/houses", json={"name": "Mine"}).status_code == 403
    assert dave.put(f"/api/houses/{house['id']}", json={"name": "Renamed"}).status_code == 403
    assert dave.post(f"/api/houses/{house['id']}/devices", json={"kind": "consumer", "name": "Oven"}).status_code == 403
    assert dave.get(f"/api/houses/{house['id']}/devices").status_code == 200
    assert dave.get(f"/api/houses/{house['id']}/live").status_code == 200
    assert dave.get(f"/api/houses/{house['id']}/tariffs").status_code == 200


def test_admin_pages_and_apis_are_closed(client, house, make_driver):
    dave = make_driver([house["id"]])
    for page in ("/users", "/roles", "/groups", "/sources", "/settings/sso", "/audit"):
        assert dave.get(page, follow_redirects=False).headers["location"] == "/", page
    assert dave.get("/api/users").status_code == 403
    assert dave.post("/api/sources", json={"name": "HA", "config": {"url": "http://x", "token": "y"}}).status_code == 403
    assert dave.post("/api/prices/download", json={"zone": "BE", "start": "2026-01-01", "end": "2026-01-02"}).status_code == 403
    for page in ("/", "/houses", f"/houses/{house['id']}", f"/houses/{house['id']}/setup", "/prices", "/account"):
        assert dave.get(page).status_code == 200, page


def test_a_user_without_houses(client, house, make_driver):
    dave = make_driver([])
    assert dave.get("/api/houses").json() == []
    assert dave.get("/api/sources").json() == []


def test_house_colour_follows_the_house(client, house, make_driver):
    other = client.post("/api/houses", json={"name": "Gaspard 18"}).json()
    assert other["color_index"] == 1
    dave = make_driver([other["id"]])
    assert dave.get("/api/houses").json()[0]["color_index"] == 1  # same colour as for the admin
