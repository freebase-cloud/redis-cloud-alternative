# Examples

Two scripts. One runs before you touch the target, one runs after.

## Requirements

```bash
pip install 'redis>=5.0'     # for preflight.sh and everything in tools/
npm  install redis           # for post_cutover_smoke.mjs
```

Both read connection strings from the environment. Nothing here contains a
credential, and nothing here writes a credential to disk.

```bash
export SOURCE_REDIS_URL='rediss://default:PASSWORD@redis-12345.example.com:12345'
export TARGET_REDIS_URL='redis://HOST:6379/0'
```

`SOURCE_REDIS_URL` is whatever you are moving away from — a Redis Cloud
endpoint, a self-hosted server, a container. `TARGET_REDIS_URL` is the
instance you are moving into.

## `preflight.sh`

```bash
chmod +x examples/preflight.sh
./examples/preflight.sh 'session:*'
```

Runs the module scan, then a dry run of the key move, then counts what already
exists on the target under the same pattern, then prints the apply / verify /
rollback commands so they exist in your scrollback before you need them.

It exits non-zero if the module scan finds a blocker. That is deliberate: the
common failure mode is discovering halfway through a migration that a third of
the keyspace is `ReJSON-RL` and cannot be recreated by `RESTORE`.

## `post_cutover_smoke.mjs`

```bash
TARGET_REDIS_URL='redis://HOST:6379' node examples/post_cutover_smoke.mjs
```

Six assertions run through the `redis` npm client rather than `redis-cli`, so
they exercise the same code path your service will: TTL behaviour, sorted-set
ordering and float scores, UTF-8 in hash fields, pipelined `INCR`, and stream
append/read. Cleans up its own keys, exits non-zero on the first failure, and
is short enough to read before you trust it.

Run it against the *source* first and keep the output. A smoke test only means
something when you have a passing baseline to compare it to.
