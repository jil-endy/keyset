"""The December design upgrade: crest reveal hooks, wallet, bento dashboard, sounds."""

from pathlib import Path

from tests.test_app import add_property, app_module, client  # noqa: F401  (fixtures)

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"


def test_crest_has_parts_to_animate(client):
    html = client.get("/").text
    for part in ("crest-shield", "crest-inner", "crest-key"):
        assert part in html


def test_crest_reveal_is_once_per_visit_and_respects_reduced_motion():
    theme = (STATIC / "theme.js").read_text()
    assert "sessionStorage" in theme and "crestSeen" in theme and "prefers-reduced-motion" in theme
    css = (STATIC / "app.css").read_text()
    assert "*, *::before, *::after { transition: none !important; animation: none !important; }" in css


def test_landing_has_green_hero_and_wallet(app_module):
    from fastapi.testclient import TestClient
    with TestClient(app_module.app) as c:
        html = c.get("/").text
    assert 'class="hero-band"' in html and 'class="btn btn-gold btn-big"' in html
    assert html.count('class="wallet-card') == 3
    assert "Gas safety record" in html and "Electrical report (EICR)" in html and "Energy certificate (EPC)" in html


def test_property_page_shows_certificates_as_a_wallet(client):
    add_property(client)
    html = client.get("/properties/1").text
    assert 'class="wallet wallet-property"' in html
    for label in ("Gas safety record (CP12)", "Electrical safety report (EICR)", "Energy Performance Certificate (EPC)"):
        assert label in html


def test_dashboard_is_a_bento_with_empty_states(client):
    add_property(client)
    html = client.get("/").text
    for card in ("bento-score", "bento-lights", "bento-timeline", "bento-next", "bento-rent"):
        assert card in html
    assert "No rent recorded yet" in html
    assert "Do this next" in html


def test_sounds_are_small_off_by_default_and_switchable(client):
    for name in ("click.wav", "chime.wav"):
        f = STATIC / "sounds" / name
        assert f.exists() and f.stat().st_size < 20_000
        assert client.get(f"/static/sounds/{name}").status_code == 200
    assert "data-sound-switch" in client.get("/settings").text
    js = (STATIC / "app.js").read_text()
    assert 'localStorage.getItem("sounds") === "on"' in js  # nothing plays unless switched on


def test_site_starts_in_light_mode_even_if_the_device_is_dark():
    css = (STATIC / "app.css").read_text()
    js = (STATIC / "app.js").read_text()
    assert "prefers-color-scheme" not in css and "prefers-color-scheme" not in js
    assert ':root[data-theme="dark"]' in css
