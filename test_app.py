import os
import tempfile

os.environ.update(APP_PASSWORD="clave-de-prueba-1", SECRET_KEY="x" * 40, DATA_DIR=tempfile.mkdtemp())

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from instagrapi.exceptions import ClientThrottledError, LoginRequired  # noqa: E402

import app as appmod  # noqa: E402

c = TestClient(appmod.app, base_url="http://testserver")
H = {"Origin": "http://testserver"}


def test_auth_flow():
    assert c.get("/api/state").json() == {"auth": False}
    assert c.post("/api/ig/login", json={}, headers=H).status_code == 401  # sin acceso a la app
    assert c.post("/api/auth/login", json={"password": "x"}).status_code == 403  # sin Origin (CSRF)
    assert c.post("/api/auth/login", json={"password": "x"}, headers={"Origin": "http://evil.com"}).status_code == 403
    assert c.post("/api/auth/login", json={"password": "mala"}, headers=H).status_code == 401
    assert c.post("/api/auth/login", json={"password": "clave-de-prueba-1"}, headers=H).status_code == 200
    s = c.get("/api/state").json()
    assert s["auth"] and s["ig"] is None and len(s["usage"]["follow"]) == 2
    assert c.post("/api/analyze/unfollow", headers=H).status_code == 409  # falta conectar Instagram
    assert "Content-Security-Policy" in c.get("/").headers


def test_lockout():
    for _ in range(5):
        c2 = TestClient(appmod.app, base_url="http://testserver")
        r = c2.post("/api/auth/login", json={"password": "mala"}, headers=H)
    assert c2.post("/api/auth/login", json={"password": "clave-de-prueba-1"}, headers=H).status_code == 429


def test_non_followers_rejects_incomplete_list():
    from types import SimpleNamespace as NS

    import ig

    def user(pk):
        return NS(pk=pk, username=f"u{pk}", full_name="", profile_pic_url=None, is_private=False, is_verified=False)

    class Fake:
        user_id = 1
        followers = {}

        def user_info_v1(self, _):
            return NS(follower_count=1000)

        def user_following(self, _, use_cache=True):
            return {pk: user(pk) for pk in (2, 3)}

        def user_followers(self, _, use_cache=True):
            return self.followers

    ig.cl = Fake()
    try:
        Fake.followers = {pk: user(pk) for pk in range(2, 500)}  # faltan ~500: lista cortada
        with pytest.raises(ig.IncompleteList):
            ig.non_followers()
        Fake.followers = {pk: user(pk) for pk in range(3, 995)}  # faltan 8: margen normal
        assert [u["username"] for u in ig.non_followers()] == ["u2"]
    finally:
        ig.cl = None


def test_throttle_triggers_cooldown():
    import time

    import limits

    try:
        msg, fatal = appmod.ig_error(ClientThrottledError("429"))
        assert fatal and limits.cooldown_until() > time.time() + 3000
    finally:
        limits._q("DELETE FROM kv WHERE k='cooldown'")


def _connected(monkeypatch, client):
    import ig

    monkeypatch.setattr(ig, "cl", client)
    appmod.fails.clear()
    assert c.post("/api/auth/login", json={"password": "clave-de-prueba-1"}, headers=H).status_code == 200


def test_analyze_respects_cooldown(monkeypatch):
    import limits

    _connected(monkeypatch, object())  # sin métodos: si llegara a consultar Instagram daría 502
    limits.set_cooldown(600)
    try:
        for path, body in (("unfollow", {}), ("follow", {"username": "alguien"})):
            r = c.post("/api/analyze/" + path, json=body, headers=H)
            assert r.status_code == 409 and "pausa" in r.json()["detail"]
    finally:
        limits._q("DELETE FROM kv WHERE k='cooldown'")


@pytest.mark.parametrize("fails_with", [None, LoginRequired])
def test_job_stops_when_account_changes(monkeypatch, fails_with):
    import ig
    import limits

    calls = []

    class New:
        def user_unfollow(self, pk):
            calls.append(("nueva", pk))
            return True

    new = New()

    class Old:
        def user_unfollow(self, pk):
            calls.append(("vieja", pk))
            ig.cl = new  # cambio de cuenta a mitad de la acción
            if fails_with:
                raise fails_with("sesión anterior")
            return True

    monkeypatch.setattr(ig, "cl", Old())
    monkeypatch.setitem(limits.LIMITS, "unfollow", (10**7, 10**7))  # sin esperas entre acciones
    appmod.stop.clear()
    appmod.job.update(done=0, failed=0, log=[])
    appmod.run("unfollow", [appmod.Target(pk=str(i), username=f"u{i}") for i in (1, 2, 3)])
    assert calls == [("vieja", 1)]
    assert appmod.job["status"] == "stopped"
    assert ig.cl is new  # la sesión nueva sigue conectada


def test_ig_logout_stops_job(monkeypatch):
    _connected(monkeypatch, object())
    appmod.stop.clear()
    assert c.post("/api/ig/logout", headers=H).status_code == 200
    assert appmod.stop.is_set()


@pytest.mark.parametrize("error, kept", [(None, True), (ConnectionError, True), (ClientThrottledError, True),
                                         (LoginRequired, False)])
def test_restore_only_drops_expired_session(monkeypatch, tmp_path, error, kept):
    import ig

    class Fake:
        def get_settings(self):
            return {}

        def set_settings(self, _):
            pass

        def account_info(self):
            if error:
                raise error("x")

    file = tmp_path / "session.bin"
    monkeypatch.setattr(ig, "FILE", str(file))
    monkeypatch.setattr(ig, "_new", Fake)
    monkeypatch.setattr(ig, "cl", Fake())
    monkeypatch.setattr(ig, "username", "yo")
    ig._save()
    ig.cl = ig.username = None
    ig.restore()
    assert file.exists() == kept
    assert (ig.cl is not None) == kept and ig.username == ("yo" if kept else None)
