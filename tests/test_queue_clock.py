from zoneinfo import ZoneInfo


def test_now_local_uses_configured_timezone(monkeypatch, pytestconfig, tmp_path):
    from issuesmith.config import reset_config_cache

    bundled = pytestconfig.rootpath / "src/issuesmith/lines/develop/files/issuesmith.yaml"
    cfg = tmp_path / "issuesmith.yaml"
    cfg.write_text(
        bundled.read_text(encoding="utf-8") + "\ntimezone: America/New_York\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ISSUESMITH_CONFIG", str(cfg))
    reset_config_cache()
    import issuesmith.queue as queue

    now = queue._now_local()
    assert now.tzinfo == ZoneInfo("America/New_York") and now.utcoffset() is not None
    reset_config_cache()
