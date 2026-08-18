#!/usr/bin/env python3
# Requires a freebase.cloud connection. Create one free at https://freebase.cloud
"""
module_scan.py — decide whether a Redis keyspace can be moved at all.

Reads SOURCE_REDIS_URL (required) and optionally TARGET_REDIS_URL.

It answers three questions, in the order that actually matters:

  1. Does the source hold key types that only exist because a module is loaded?
     (JSON, TimeSeries, Bloom/Cuckoo/CMS/TopK/t-digest, Vector Set, Graph)
  2. Are there secondary indexes defined by the query engine (FT._LIST)?
  3. Is the DUMP payload format of the source newer than the target can parse?

Question 3 is the one people forget. DUMP appends a 2-byte RDB version and an
8-byte CRC64 to every serialized value, and RESTORE refuses any payload whose
RDB version is higher than its own. A newer source will fail key by key with
"DUMP payload version or checksum are wrong", which reads like corruption and
is not.

Exit codes:  0 = clear to move   1 = blocked   2 = could not connect
"""

import os
import struct
import sys
import uuid

try:
    import redis
except ImportError:  # pragma: no cover - dependency hint
    sys.exit("pip install 'redis>=5.0' first")

# Key TYPE strings that only appear when a module supplies the type.
MODULE_TYPES = {
    "ReJSON-RL": "JSON documents (RedisJSON / Redis 8 JSON)",
    "TSDB-TYPE": "time series (RedisTimeSeries)",
    "MBbloom--": "Bloom filter (RedisBloom)",
    "MBbloomCF": "Cuckoo filter (RedisBloom)",
    "CMSk-TYPE": "count-min sketch (RedisBloom)",
    "topk-TYPE": "top-k sketch (RedisBloom)",
    "TDIS-TYPE": "t-digest (RedisBloom)",
    "vectorset": "vector set (Redis 8, beta)",
    "graphdata": "RedisGraph (end of life)",
}

CORE_TYPES = {"string", "list", "set", "zset", "hash", "stream"}


def connect(url: str) -> "redis.Redis":
    return redis.from_url(url, decode_responses=False, socket_timeout=10)


def rdb_payload_version(client: "redis.Redis") -> int:
    """Serialize a throwaway key and read the RDB version footer from DUMP."""
    probe = f"__rdbprobe:{uuid.uuid4().hex}".encode()
    client.set(probe, b"1", ex=60)
    try:
        payload = client.dump(probe)
    finally:
        client.delete(probe)
    if not payload or len(payload) < 10:
        raise RuntimeError("DUMP returned an unusable payload")
    return struct.unpack("<H", payload[-10:-8])[0]


def sample_types(client: "redis.Redis", sample_limit: int) -> dict:
    """SCAN a bounded sample and count key types. Never blocks the server."""
    counts: dict = {}
    seen = 0
    cursor = 0
    while True:
        cursor, keys = client.scan(cursor=cursor, count=500)
        for key in keys:
            try:
                ktype = client.type(key).decode()
            except redis.ResponseError:
                ktype = "unreadable"
            counts[ktype] = counts.get(ktype, 0) + 1
            seen += 1
        if cursor == 0 or seen >= sample_limit:
            break
    return counts


def loaded_modules(client: "redis.Redis") -> list:
    try:
        raw = client.execute_command("MODULE", "LIST")
    except redis.ResponseError:
        return []  # command restricted by the provider; fall back to type scan
    names = []
    for entry in raw or []:
        if isinstance(entry, (list, tuple)):
            flat = [x.decode() if isinstance(x, bytes) else str(x) for x in entry]
            pairs = dict(zip(flat[::2], flat[1::2]))
            names.append(f"{pairs.get('name', '?')} v{pairs.get('ver', '?')}")
    return names


def search_indexes(client: "redis.Redis") -> list:
    try:
        raw = client.execute_command("FT._LIST")
    except redis.ResponseError:
        return []
    return [x.decode() if isinstance(x, bytes) else str(x) for x in raw or []]


def main() -> int:
    source_url = os.environ.get("SOURCE_REDIS_URL")
    if not source_url:
        sys.exit("set SOURCE_REDIS_URL (redis://... or rediss://...)")
    target_url = os.environ.get("TARGET_REDIS_URL")
    sample_limit = int(os.environ.get("SAMPLE_LIMIT", "20000"))

    try:
        src = connect(source_url)
        src.ping()
    except Exception as exc:
        print(f"cannot reach source: {exc}")
        return 2

    src_version = src.info("server").get("redis_version", "unknown")
    print(f"source          redis {src_version}")
    print(f"source dbsize   {src.dbsize()} keys")

    mods = loaded_modules(src)
    print(f"MODULE LIST     {', '.join(mods) if mods else 'empty or restricted'}")

    idx = search_indexes(src)
    print(f"FT._LIST        {', '.join(idx) if idx else 'no query-engine indexes'}")

    counts = sample_types(src, sample_limit)
    print(f"type sample     {sum(counts.values())} keys scanned")
    for ktype, n in sorted(counts.items(), key=lambda kv: -kv[1]):
        label = MODULE_TYPES.get(ktype, "core type" if ktype in CORE_TYPES else "unknown")
        print(f"  {ktype:<12} {n:>8}  {label}")

    blockers = []
    for ktype in counts:
        if ktype in MODULE_TYPES:
            blockers.append(f"{counts[ktype]} keys of type {ktype} — {MODULE_TYPES[ktype]}")
    if idx:
        blockers.append(f"{len(idx)} query-engine index(es); FT.* queries will not resolve")

    src_rdb = rdb_payload_version(src)
    print(f"source RDB ver  {src_rdb}")

    if target_url:
        try:
            dst = connect(target_url)
            dst.ping()
        except Exception as exc:
            print(f"cannot reach target: {exc}")
            return 2
        dst_rdb = rdb_payload_version(dst)
        dst_version = dst.info("server").get("redis_version", "unknown")
        print(f"target          redis {dst_version}")
        print(f"target RDB ver  {dst_rdb}")
        if src_rdb > dst_rdb:
            blockers.append(
                f"source serializes at RDB {src_rdb}, target parses up to {dst_rdb}; "
                "RESTORE will reject every payload"
            )
        if dst.dbsize() != 0:
            print(f"note            target is not empty ({dst.dbsize()} keys)")
    else:
        print("target          not checked (TARGET_REDIS_URL unset)")

    print()
    if blockers:
        print("BLOCKED — do not start a key migration yet:")
        for b in blockers:
            print(f"  - {b}")
        print()
        print("Module-typed keys cannot be recreated by DUMP/RESTORE on a server")
        print("that lacks the module. Either keep those keys where they are, or")
        print("re-derive them from their source of truth after moving the rest.")
        return 1

    print("CLEAR — core types only, payload versions compatible.")
    print("Run tools/keymove.py --dry-run next.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
