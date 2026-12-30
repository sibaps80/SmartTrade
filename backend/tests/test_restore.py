import asyncio
import os
import stat

import httpx

from app import main, tokenstore


def point_store_at(monkeypatch, tmp_path):
    monkeypatch.setattr(tokenstore, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(tokenstore, "PATH", str(tmp_path / "dhan_token.json"))


def spy(monkeypatch):
    started = []
    monkeypatch.setattr(main.recorder, "start", lambda c, t: started.append(("recorder", c, t)))
    monkeypatch.setattr(main.chain, "start", lambda c, t: started.append(("chain", c, t)))
    monkeypatch.setattr(main, "refresh_feed", lambda creds: started.append(("feed", creds["client_id"], creds["token"])))
    monkeypatch.setattr(main, "SESSIONS", {})
    return started


def test_saved_login_is_private_and_removed_on_clear(monkeypatch, tmp_path):
    point_store_at(monkeypatch, tmp_path)
    assert tokenstore.load() is None
    tokenstore.save("100", "tok")
    assert tokenstore.load() == {"client_id": "100", "token": "tok"}
    assert stat.S_IMODE(os.stat(tokenstore.PATH).st_mode) == 0o600
    tokenstore.clear()
    tokenstore.clear()   # nothing to remove: no error
    assert tokenstore.load() is None


def test_recording_resumes_after_a_restart_with_a_login_dhan_still_accepts(monkeypatch, tmp_path):
    point_store_at(monkeypatch, tmp_path)
    started = spy(monkeypatch)
    tokenstore.save("100", "tok")

    async def ok(token):
        assert token == "tok"
        return {}
    monkeypatch.setattr(main.dhan_api, "profile", ok)
    asyncio.run(main.restore_login())
    assert started == [("recorder", "100", "tok"), ("chain", "100", "tok"), ("feed", "100", "tok")]
    [s] = main.SESSIONS.values()
    assert s["dhan"] == {"client_id": "100", "token": "tok"}


def test_an_expired_saved_login_is_dropped_and_nothing_starts(monkeypatch, tmp_path):
    point_store_at(monkeypatch, tmp_path)
    started = spy(monkeypatch)
    tokenstore.save("100", "old")

    async def rejected(token):
        raise httpx.HTTPStatusError("401", request=httpx.Request("GET", "http://x"), response=httpx.Response(401))
    monkeypatch.setattr(main.dhan_api, "profile", rejected)
    asyncio.run(main.restore_login())
    assert started == [] and main.SESSIONS == {} and tokenstore.load() is None


def test_logging_out_forgets_the_saved_login_and_restored_sessions(monkeypatch, tmp_path):
    point_store_at(monkeypatch, tmp_path)
    spy(monkeypatch)
    tokenstore.save("100", "tok")
    main.SESSIONS.update({"mine": {"dhan": {"client_id": "100", "token": "tok"}, "kite": None, "demo": False},
                          "restored": {"dhan": {"client_id": "100", "token": "tok"}, "kite": None, "demo": False}})
    asyncio.run(main.logout(main.Response(), sid="mine"))
    assert main.SESSIONS == {} and tokenstore.load() is None
