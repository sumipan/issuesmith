from zoneinfo import ZoneInfo


def test_now_local_uses_configured_timezone(monkeypatch, pytestconfig):
    bundled = pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(bundled))
    import issuesmith.queue as queue

    ny = ZoneInfo("America/New_York")
    monkeypatch.setattr(queue, "TZ", ny)
    now = queue._now_local()
    assert now.tzinfo == ny and now.utcoffset() is not None
