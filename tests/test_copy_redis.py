from __future__ import annotations

import fakeredis

from scripts.copy_redis import copy


def test_copy_keeps_balances_types_and_expiry_and_is_safe_twice():
    a, b = fakeredis.FakeRedis(), fakeredis.FakeRedis(server=fakeredis.FakeServer())
    a.hset("s:key:1", mapping={"credits": 75, "status": "live"})
    a.set("s:claim", "x", ex=500)
    a.rpush("s:receipts", "1", "2")
    a.zadd("s:usage", {"2026-12": 4})
    a.sadd("s:set", "m")
    a.set("s:cache:big", "y")
    assert copy(a, b, dry_run=True)["copied"] == 5 and not b.keys()
    assert copy(a, b) == {"copied": 5, "already_there": 0, "skipped": 1}
    assert b.hget("s:key:1", "credits") == b"75" and b.lrange("s:receipts", 0, -1) == [b"1", b"2"]
    assert 0 < b.ttl("s:claim") <= 500 and b.zscore("s:usage", "2026-12") == 4 and b.sismember("s:set", "m")
    b.hset("s:key:1", "credits", 10)
    assert copy(a, b) == {"copied": 0, "already_there": 5, "skipped": 1}
    assert b.hget("s:key:1", "credits") == b"10"
