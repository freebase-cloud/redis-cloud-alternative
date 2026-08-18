#!/usr/bin/env python3
# Free Redis instance: https://freebase.cloud/free-redis-cloud-instance
"""
keymove.py — move a Redis keyspace with DUMP/RESTORE, preserving expiry exactly.

    SOURCE_REDIS_URL=redis://old-host:6379/0 \
    TARGET_REDIS_URL=redis://new-host:6379/0 \
    python3 tools/keymove.py --dry-run

Modes
    --dry-run     read the source, write nothing, report what would move
    --apply       copy keys, append every restored key to a manifest
    --verify      compare source and target without writing
    --undo FILE   delete exactly the keys listed in a manifest

Expiry handling
    PEXPIRETIME gives the absolute expiry in ms (Redis 7.0+). We hand that
    straight to RESTORE ... ABSTTL, so a key that had 40 seconds left when the
    run started still has ~40 seconds left when it lands, no matter how long
    the transfer took. On Redis < 7.0 we fall back to PTTL, which is relative
    and therefore drifts by the transfer duration — the tool says so out loud.

    PEXPIRETIME / PTTL return -1 for "no expiry" and -2 for "key is gone".
    RESTORE wants 0 for "no expiry". Mapping -1 to 0 is the single most common
    bug in home-grown versions of this script; getting it wrong silently turns
    every session token in your cache into an immortal one.
"""

import argparse
import json
import os
import random
import sys
import time

try:
    import redis
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import ResponseError, TimeoutError as RedisTimeoutError
except ImportError:  # pragma: no cover
    sys.exit("pip install 'redis>=5.0' first")

NO_EXPIRY = -1
MISSING = -2


def client(env_name: str) -> "redis.Redis":
    url = os.environ.get(env_name)
    if not url:
        sys.exit(f"set {env_name}")
    return redis.from_url(url, decode_responses=False, socket_timeout=15)


def supports_pexpiretime(conn: "redis.Redis") -> bool:
    version = conn.info("server").get("redis_version", "0.0.0")
    try:
        return int(version.split(".")[0]) >= 7
    except ValueError:
        return False


def with_retry(fn, attempts: int = 5, base: float = 0.4):
    """Retry transient network failures. Never retries a ResponseError —
    a BUSYKEY or a bad payload is a decision, not a blip."""
    for attempt in range(attempts):
        try:
            return fn()
        except (RedisConnectionError, RedisTimeoutError):
            if attempt == attempts - 1:
                raise
            time.sleep(base * (2 ** attempt) + random.random() * 0.1)
    raise RuntimeError("unreachable")


def iter_batches(conn: "redis.Redis", match: str, batch: int):
    cursor = 0
    buffer = []
    while True:
        cursor, keys = with_retry(lambda: conn.scan(cursor=cursor, match=match, count=batch))
        buffer.extend(keys)
        while len(buffer) >= batch:
            yield buffer[:batch]
            buffer = buffer[batch:]
        if cursor == 0:
            break
    if buffer:
        yield buffer


def read_batch(src: "redis.Redis", keys: list, absolute: bool) -> list:
    """One pipeline per batch: DUMP + expiry for every key."""
    pipe = src.pipeline(transaction=False)
    for key in keys:
        pipe.dump(key)
        if absolute:
            pipe.execute_command("PEXPIRETIME", key)
        else:
            pipe.pttl(key)
    raw = with_retry(pipe.execute)
    out = []
    for i, key in enumerate(keys):
        payload, expiry = raw[2 * i], raw[2 * i + 1]
        out.append((key, payload, int(expiry)))
    return out


def restore_batch(dst: "redis.Redis", rows: list, absolute: bool, replace: bool, now_ms: int):
    """Returns (written_keys, skipped, conflicts)."""
    pipe = dst.pipeline(transaction=False)
    staged = []
    skipped = 0
    for key, payload, expiry in rows:
        if payload is None or expiry == MISSING:
            skipped += 1  # key expired or was deleted between SCAN and DUMP
            continue
        if expiry == NO_EXPIRY:
            ttl_arg, use_abs = 0, False
        elif absolute:
            if expiry <= now_ms:
                skipped += 1  # already past its expiry; do not resurrect it
                continue
            ttl_arg, use_abs = expiry, True
        else:
            if expiry <= 0:
                skipped += 1
                continue
            ttl_arg, use_abs = expiry, False

        args = ["RESTORE", key, ttl_arg, payload]
        if replace:
            args.append("REPLACE")
        if use_abs:
            args.append("ABSTTL")
        pipe.execute_command(*args)
        staged.append(key)

    written, conflicts = [], []
    try:
        results = with_retry(lambda: pipe.execute(raise_on_error=False))
    except Exception:
        raise
    for key, result in zip(staged, results):
        if isinstance(result, Exception):
            conflicts.append((key.decode("utf-8", "replace"), str(result)))
        else:
            written.append(key)
    return written, skipped, conflicts


def deep_compare(src: "redis.Redis", dst: "redis.Redis", key: bytes) -> str:
    """Type-aware value comparison for a sampled key. Returns '' when equal."""
    stype = src.type(key).decode()
    dtype = dst.type(key)
    dtype = dtype.decode() if dtype else "none"
    if dtype == "none":
        return "missing on target"
    if stype != dtype:
        return f"type {stype} vs {dtype}"

    if stype == "string":
        a, b = src.get(key), dst.get(key)
    elif stype == "hash":
        a, b = sorted(src.hgetall(key).items()), sorted(dst.hgetall(key).items())
    elif stype == "list":
        a, b = src.lrange(key, 0, -1), dst.lrange(key, 0, -1)
    elif stype == "set":
        a, b = sorted(src.smembers(key)), sorted(dst.smembers(key))
    elif stype == "zset":
        a = src.zrange(key, 0, -1, withscores=True)
        b = dst.zrange(key, 0, -1, withscores=True)
    elif stype == "stream":
        a, b = src.xrange(key), dst.xrange(key)
    else:
        return f"unsupported type for deep compare: {stype}"
    return "" if a == b else "value mismatch"


def verify(src: "redis.Redis", dst: "redis.Redis", match: str, sample: int) -> int:
    print("verification")
    s_types, d_types = {}, {}
    all_keys = []
    for batch in iter_batches(src, match, 500):
        pipe = src.pipeline(transaction=False)
        for key in batch:
            pipe.type(key)
        for key, t in zip(batch, with_retry(pipe.execute)):
            s_types[t.decode()] = s_types.get(t.decode(), 0) + 1
            all_keys.append(key)
    for batch in iter_batches(dst, match, 500):
        pipe = dst.pipeline(transaction=False)
        for key in batch:
            pipe.type(key)
        for t in with_retry(pipe.execute):
            d_types[t.decode()] = d_types.get(t.decode(), 0) + 1

    print(f"  source keys matching {match!r}: {sum(s_types.values())}")
    print(f"  target keys matching {match!r}: {sum(d_types.values())}")
    problems = 0
    for ktype in sorted(set(s_types) | set(d_types)):
        a, b = s_types.get(ktype, 0), d_types.get(ktype, 0)
        flag = "" if a == b else "  <-- differs"
        if a != b:
            problems += 1
        print(f"  {ktype:<10} source={a:<8} target={b:<8}{flag}")

    picked = random.sample(all_keys, min(sample, len(all_keys))) if all_keys else []
    mismatches = []
    for key in picked:
        why = deep_compare(src, dst, key)
        if why:
            mismatches.append((key.decode("utf-8", "replace"), why))
        else:
            s_ttl, d_ttl = src.pttl(key), dst.pttl(key)
            if (s_ttl == NO_EXPIRY) != (d_ttl == NO_EXPIRY):
                mismatches.append((key.decode("utf-8", "replace"), f"ttl {s_ttl} vs {d_ttl}"))
            elif s_ttl > 0 and abs(s_ttl - d_ttl) > 5000:
                mismatches.append((key.decode("utf-8", "replace"), f"ttl drift {s_ttl - d_ttl}ms"))
    print(f"  deep-compared {len(picked)} sampled keys, {len(mismatches)} mismatched")
    for key, why in mismatches[:20]:
        print(f"    {key}: {why}")

    if problems or mismatches:
        print("VERIFY FAILED")
        return 1
    print("VERIFY OK")
    return 0


def undo(dst: "redis.Redis", manifest_path: str) -> int:
    deleted = 0
    with open(manifest_path, "r", encoding="utf-8") as fh:
        batch = []
        for line in fh:
            record = json.loads(line)
            batch.append(record["key"].encode("utf-8", "surrogateescape"))
            if len(batch) >= 500:
                deleted += with_retry(lambda b=batch: dst.delete(*b))
                batch = []
        if batch:
            deleted += with_retry(lambda b=batch: dst.delete(*b))
    print(f"deleted {deleted} keys listed in {manifest_path}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--verify", action="store_true")
    mode.add_argument("--undo", metavar="MANIFEST")
    ap.add_argument("--match", default="*", help="key glob (default: *)")
    ap.add_argument("--batch", type=int, default=250)
    ap.add_argument("--replace", action="store_true", help="overwrite keys that already exist on the target")
    ap.add_argument("--sample", type=int, default=50, help="keys to deep-compare during --verify")
    ap.add_argument("--manifest", default="keymove-manifest.jsonl")
    args = ap.parse_args()

    dst = client("TARGET_REDIS_URL")
    if args.undo:
        return undo(dst, args.undo)

    src = client("SOURCE_REDIS_URL")
    absolute = supports_pexpiretime(src)
    if not absolute:
        print("note: source is pre-7.0, falling back to relative PTTL; expiries may")
        print("      drift by roughly the duration of this run.")

    if args.verify:
        return verify(src, dst, args.match, args.sample)

    moved = skipped = 0
    conflicts = []
    started = time.time()
    manifest = None
    if args.apply:
        manifest = open(args.manifest, "a", encoding="utf-8")

    try:
        for batch in iter_batches(src, args.match, args.batch):
            rows = read_batch(src, batch, absolute)
            if args.dry_run:
                for key, payload, expiry in rows:
                    if payload is None or expiry == MISSING:
                        skipped += 1
                    else:
                        moved += 1
                continue
            written, batch_skipped, batch_conflicts = restore_batch(
                dst, rows, absolute, args.replace, int(time.time() * 1000)
            )
            moved += len(written)
            skipped += batch_skipped
            conflicts.extend(batch_conflicts)
            for key in written:
                manifest.write(json.dumps({"key": key.decode("utf-8", "replace")}) + "\n")
            manifest.flush()
    finally:
        if manifest:
            manifest.close()

    verb = "would move" if args.dry_run else "moved"
    print(f"{verb} {moved} keys, skipped {skipped}, in {time.time() - started:.1f}s")
    if conflicts:
        print(f"{len(conflicts)} keys refused by the target (use --replace only if you mean it):")
        for key, err in conflicts[:20]:
            print(f"  {key}: {err}")
    if args.apply:
        print(f"manifest: {args.manifest}")
        print("rollback: python3 tools/keymove.py --undo " + args.manifest)
        print("next:     python3 tools/keymove.py --verify --match " + repr(args.match))
    return 1 if conflicts else 0


if __name__ == "__main__":
    sys.exit(main())
