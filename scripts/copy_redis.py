"""Copy every key, balance and receipt from one Redis to another, for moving hosts.

    FROM_REDIS_URL=redis://... TO_REDIS_URL=rediss://... uv run python scripts/copy_redis.py [--dry-run]

Nothing is changed in the source. Cached reads (they rebuild themselves) are skipped. Keys that already
exist in the target are left alone, so running it twice is safe. Prints counts only, never values.
"""

from __future__ import annotations

import os
import sys

from redis import Redis

SKIP = (":cache:", ":result:", ":rate:")


def copy(source: Redis, target: Redis, dry_run: bool = False) -> dict[str, int]:
    done = {"copied": 0, "already_there": 0, "skipped": 0}
    for key in source.scan_iter(count=500):
        name = key.decode(errors="replace") if isinstance(key, bytes) else key
        if any(part in name for part in SKIP):
            done["skipped"] += 1
        elif target.exists(key):
            done["already_there"] += 1
        else:
            if not dry_run:
                _copy_key(source, target, key)
            done["copied"] += 1
    return done


def _copy_key(source: Redis, target: Redis, key: bytes) -> None:
    kind = source.type(key)
    kind = kind.decode() if isinstance(kind, bytes) else kind
    if kind == "string":
        target.set(key, source.get(key))
    elif kind == "hash":
        target.hset(key, mapping=source.hgetall(key))
    elif kind == "list":
        target.rpush(key, *source.lrange(key, 0, -1))
    elif kind == "set":
        target.sadd(key, *source.smembers(key))
    elif kind == "zset":
        target.zadd(key, dict(source.zrange(key, 0, -1, withscores=True)))
    else:
        raise ValueError(f"unexpected Redis type: {kind}")
    ttl = source.pttl(key)
    if ttl > 0:
        target.pexpire(key, ttl)


def main() -> int:
    urls = os.environ.get("FROM_REDIS_URL", ""), os.environ.get("TO_REDIS_URL", "")
    if not all(urls) or urls[0] == urls[1]:
        print("Set FROM_REDIS_URL and TO_REDIS_URL to two different databases.", file=sys.stderr)
        return 2
    print(copy(Redis.from_url(urls[0]), Redis.from_url(urls[1]), "--dry-run" in sys.argv))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
