from zoneinfo import ZoneInfo

import issuesmith.queue as queue


def test_now_local_uses_configured_timezone(monkeypatch):
    ny = ZoneInfo("America/New_York")
    monkeypatch.setattr(queue, "TZ", ny)
    now = queue._now_local()
    assert now.tzinfo == ny and now.utcoffset() is not None
