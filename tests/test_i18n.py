"""Languages: every text used has its translations, and each person gets their language."""

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from watt_lanes import energy, i18n, tariffs
from watt_lanes.connectors import CONNECTORS
from watt_lanes.main import app
from watt_lanes.permissions import ALL_PERMISSIONS

SRC = Path(i18n.__file__).parent
STRING = r"""("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')"""
# t("…") in templates, WL.t('…') and T('…') in scripts, tr(language, "…") and msg("…") in Python
CALLS = [re.compile(r"(?<![\w.])(?:WL\.t|T|t|_?msg)\(\s*" + STRING), re.compile(r"\btr\(\s*[\w.]+\s*,\s*" + STRING)]


def used_texts() -> dict[str, str]:
    """Every text passed to a translation function, with a file it is used in."""
    found: dict[str, str] = {}
    for path in SRC.rglob("*"):
        if path.suffix not in (".html", ".js", ".py") or "vendor" in path.parts or "migrations" in path.parts or path.name == "i18n.py":
            continue
        source = path.read_text(encoding="utf-8")
        for call in CALLS:
            for m in call.finditer(source):
                found.setdefault(m.group(1)[1:-1].replace("\\'", "'").replace('\\"', '"'), path.name)
    for label, _group in ALL_PERMISSIONS.values():  # shown through WL.t(label)
        found.setdefault(label, "permissions.py")
    for connector in CONNECTORS.values():  # the connection form of a data source: WL.t(label)
        for label in (connector.label, *(field[1] for field in connector.fields)):
            found.setdefault(label, "connectors")
    # The vocabulary of the forms (GET /api/catalogue), shown through WL.t
    labels = [v[0] for v in energy.GRID_TYPES.values()] + [v[0] for v in energy.KINDS.values()] + list(energy.SUBTYPES.values())
    labels += [v[0] for v in energy.METRICS.values()] + [t for c in energy.CONVENTIONS.values() for t in c.values()]
    labels += list(energy.INVERT_HINTS.values()) + [t for pair in energy.POWER_MEANINGS.values() for t in pair if t] + list(tariffs.KINDS.values())
    for label in labels:
        found.setdefault(label, "energy.py")
    for _label, group in ALL_PERMISSIONS.values():  # the titles of the lists of permissions: WL.t(group)
        found.setdefault(group, "permissions.py")
    return found


@pytest.mark.parametrize("language", [code for code in i18n.LANGUAGES if code != i18n.DEFAULT])
def test_every_text_is_translated(language):
    catalogue = i18n.CATALOGUES[language]
    used = used_texts()
    assert len(used) > 100  # the search above still finds the texts
    missing = sorted(f"{text!r} ({where})" for text, where in used.items() if text not in catalogue)
    assert not missing, f"{language}: no translation for {missing}"
    unused = sorted(set(catalogue) - set(used))
    assert not unused, f"{language}: translations of texts no longer used: {unused}"
    for text, translation in catalogue.items():
        assert translation.strip(), text
        assert set(re.findall(r"\{\w+\}", text)) == set(re.findall(r"\{\w+\}", translation)), f"{language}: the values of {text!r} differ in its translation"
        assert re.findall(r"</?\w+>", text) == re.findall(r"</?\w+>", translation), f"{language}: the markup of {text!r} differs in its translation"


def test_translate_and_browser_language():
    assert i18n.translate("fr", "Sign in") == "Se connecter" and i18n.translate("fr", "Not in the catalogue") == "Not in the catalogue"
    assert i18n.translate("fr", "Sign in with {name}", name="Authelia") == "Se connecter avec Authelia"
    assert i18n.translate(None, "Hello {name},", name="Ada") == "Hello Ada," and i18n.translate("xx", "Sign in") == "Sign in"
    assert str(i18n.translator("fr")("Sign in with {name}", name="<b>x</b>")) == "Se connecter avec &lt;b&gt;x&lt;/b&gt;"  # values are escaped in pages
    assert i18n.from_browser("fr-BE,fr;q=0.9,en;q=0.8") == "fr" and i18n.from_browser("es,nl;q=0.5,fr;q=0.8") == "fr"
    assert i18n.from_browser("es-ES,pt;q=0.5") is None and i18n.from_browser(None) is None and i18n.from_browser("de;q=abc,fr") == "fr"


def test_public_pages_follow_the_browser_then_the_choice(anon):
    assert "Create the first <b>administrator</b>" in anon.get("/setup").text  # English by default
    french = anon.get("/setup", headers={"Accept-Language": "fr-BE,fr;q=0.9,en;q=0.8"})
    assert '<html lang="fr">' in french.text and "Créez le premier compte <b>administrateur</b>" in french.text and "/i18n/fr.js?v=" in french.text
    assert '<option value="fr" selected>Français</option>' in french.text
    # Chosen on the page: remembered by the browser, before the browser's own language
    assert anon.put("/api/auth/language", json={"language": "xx"}).status_code == 422
    assert anon.put("/api/auth/language", json={"language": "nl"}).status_code == 422  # English and French only
    assert anon.put("/api/auth/language", json={"language": "fr"}).json() == {"language": "fr"}
    assert "Créez le premier compte <b>administrateur</b>" in anon.get("/setup", headers={"Accept-Language": "en"}).text
    assert anon.put("/api/auth/language", json={"language": None}).status_code == 200
    assert '<html lang="en">' in anon.get("/setup", headers={"Accept-Language": "de-DE"}).text  # a language we don't have: English

    script = anon.get("/i18n/fr.js")
    assert script.status_code == 200 and "immutable" in script.headers["cache-control"] and '"Sign in":"Se connecter"' in script.text.replace('": "', '":"')
    assert json.loads(script.text[script.text.index("T:") + 2 : -3])["Cancel"] == "Annuler"
    assert anon.get("/i18n/en.js").text.endswith("T:{}});") and anon.get("/i18n/xx.js").status_code == 404


def test_language_of_the_profile(client):
    assert client.get("/api/auth/me").json()["language"] is None and "My account" in client.get("/account").text
    assert client.put("/api/auth/language", json={"language": "fr"}).status_code == 200
    assert client.get("/api/auth/me").json()["language"] == "fr"
    page = client.get("/account", headers={"Accept-Language": "en"})  # the profile comes before the browser
    assert '<html lang="fr">' in page.text and "Mon compte" in page.text and "Tableau de bord" in page.text and '<option value="fr" selected>' in page.text
    # Another browser of the same person gets it too, and the sign-in page keeps it after signing out
    other = TestClient(app)
    other.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})
    assert "Tableau de bord" in other.get("/").text
    client.post("/api/auth/logout")
    assert "Connectez-vous pour enregistrer" in client.get("/login").text
    other.put("/api/auth/language", json={"language": None})
    assert other.get("/api/auth/me").json()["language"] is None and "Dashboard" in other.get("/").text
    other.close()


def test_messages_of_the_server_in_the_language_of_the_person(client, anon):
    assert client.get("/api/houses/999").json() == {"detail": "House not found"}  # English by default
    assert client.get("/api/houses/999", headers={"Accept-Language": "fr"}).json() == {"detail": "Maison introuvable"}
    assert anon.post("/api/auth/login", json={"username": "x", "password": "y"}, headers={"Accept-Language": "fr"}).json() == {
        "detail": "Nom d'utilisateur ou mot de passe incorrect"
    }
    client.put("/api/auth/language", json={"language": "fr"})
    assert client.get("/api/houses/999", headers={"Accept-Language": "en"}).json() == {"detail": "Maison introuvable"}  # the profile first
    house = client.post("/api/houses", json={"name": "Gaspard 16"}).json()
    assert client.post("/api/houses", json={"name": "Gaspard 16"}).json() == {"detail": "Une maison nommée 'Gaspard 16' existe déjà dans ce groupe"}  # with its values
    assert client.get(f"/api/houses/{house['id']}/devices").json()[0]["name"] == "Raccordement au réseau"  # named in the language of who adds the house


def test_messages_of_the_data_sources(client):
    from watt_lanes.connectors.base import ConnectorError
    from watt_lanes.connectors.homeassistant import HomeAssistantConnector

    with pytest.raises(ConnectorError) as raised:
        HomeAssistantConnector({"url": "ha.local"})
    message = str(raised.value)
    assert message == "Enter: Long-lived access token" and i18n.localize("fr", message) == "Saisissez : Jeton d'accès longue durée"
    # The last error of a sensor is kept with what is needed to show it in the language of who reads it
    kept = i18n.store(i18n.msg("Cannot reach Home Assistant at {url} ({error})", url="http://ha", error=i18n.msg("Home Assistant refused the access token")))
    assert i18n.stored(None, kept) == "Cannot reach Home Assistant at http://ha (Home Assistant refused the access token)"
    assert i18n.stored("fr", kept) == "Impossible de joindre Home Assistant à l'adresse http://ha (Home Assistant a refusé le jeton d'accès)"
    assert i18n.stored("fr", "HA is down") == "HA is down" and i18n.stored("fr", None) is None and i18n.store("plain " * 900) == ("plain " * 900)[:2000]
    # Refused when connecting a data source: the answer is in the language of the profile
    client.put("/api/auth/language", json={"language": "fr"})
    refused = client.post("/api/sources/test", json={"config": {"url": "ftp://ha"}})
    assert refused.status_code == 422 and refused.json()["detail"] == "Saisissez : Jeton d'accès longue durée"


def test_emails_in_the_language_of_the_recipient(client, mailbox):
    client.put("/api/signup/settings", json={"enabled": True})
    visitor = TestClient(app, base_url="https://wl.example.com", headers={"Accept-Language": "fr-BE"})
    form = {"full_name": "Greg Collègue", "email": "greg@example.org", "group_name": "Collègues"}
    assert visitor.post("/api/signup", json=form).json()["detail"].startswith("Consultez votre boîte mail")
    to, subject, text = mailbox.messages[-1]
    assert (
        subject == "Confirmez votre adresse e-mail"
        and "Bonjour Greg Collègue," in text
        and "« Collègues »" in text
        and "Confirmer mon adresse: https://wl.example.com/signup/verify" in text
    )
    assert visitor.post("/api/signup/verify", json={"token": "x" * 30}).json()["detail"].startswith("Ce lien n'est pas valide")
    visitor.post("/api/signup/verify", json={"token": mailbox.token()})
    # Approved by an administrator working in English: the e-mail is still in the requester's language
    (req,) = client.get("/api/signup/requests").json()
    client.post(f"/api/signup/requests/{req['id']}/approve", json={"username": "greg", "group_name": "Collègues"})
    to, subject, text = mailbox.messages[-1]
    assert subject == "Votre accès à Watt-lanes est prêt" and "votre nom d'utilisateur est greg" in text
    me = visitor.post("/api/invitations/accept", json={"token": mailbox.token(), "password": "member-password"}).json()
    assert me["language"] == "fr"  # their account starts in their language

    # An invitation is written in the inviter's language; the invited person's own choice on the page wins for their account
    visitor.post("/api/invitations", json={"email": "mia@example.org"})
    assert mailbox.messages[-1][1] == "Rejoignez « Collègues » sur Watt-lanes"
    invited = TestClient(app)
    invited.put("/api/auth/language", json={"language": "en"})
    assert (
        invited.post("/api/invitations/accept", json={"token": mailbox.token(), "username": "greg", "password": "member-password"})
        .json()["detail"]
        .startswith("The username 'greg'")
    )
    assert invited.post("/api/invitations/accept", json={"token": mailbox.token(), "username": "mia", "password": "member-password"}).json()["language"] == "en"
    for c in (visitor, invited):
        c.close()
