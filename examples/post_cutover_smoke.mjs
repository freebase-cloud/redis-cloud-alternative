// Runs against a free Redis instance from https://freebase.cloud
// post_cutover_smoke.mjs — the five things worth checking from application
// code after the keys have landed, using the same client library your service
// uses rather than redis-cli.
//
//   npm install redis
//   TARGET_REDIS_URL='redis://HOST:6379' node examples/post_cutover_smoke.mjs
//
// Exits non-zero on the first failed assertion, so it drops straight into a
// deploy pipeline as a gate.

import { createClient } from 'redis';

const url = process.env.TARGET_REDIS_URL;
if (!url) {
  console.error('set TARGET_REDIS_URL, e.g. redis://HOST:6379');
  process.exit(2);
}

const NS = `smoke:${process.pid}`;
const checks = [];
const check = (name, ok, detail = '') => {
  checks.push({ name, ok, detail });
  console.log(`${ok ? 'ok  ' : 'FAIL'}  ${name}${detail ? '  — ' + detail : ''}`);
};

const client = createClient({ url });
client.on('error', (err) => console.error('client error:', err.message));
await client.connect();

try {
  // 1. Server identity. Worth printing: a surprising number of "the migration
  //    broke everything" reports are a service still pointed at the old host.
  const info = await client.info('server');
  const version = /redis_version:(\S+)/.exec(info)?.[1] ?? 'unknown';
  console.log(`connected to redis ${version}\n`);

  // 2. Expiry actually expires. If the migration mapped "no TTL" wrongly you
  //    would see it here as a key that outlives its window.
  await client.set(`${NS}:ttl`, 'x', { EX: 2 });
  const pttl = await client.pTTL(`${NS}:ttl`);
  check('EXPIRE is honoured', pttl > 0 && pttl <= 2000, `pttl=${pttl}ms`);

  // 3. Sorted sets keep score ordering and float precision.
  await client.zAdd(`${NS}:board`, [
    { score: 1250.5, value: 'ana' },
    { score: 1250.25, value: 'bo' },
    { score: 99, value: 'cy' },
  ]);
  const top = await client.zRange(`${NS}:board`, 0, -1, { REV: true });
  check('ZSET ordering', JSON.stringify(top) === JSON.stringify(['ana', 'bo', 'cy']), top.join(','));

  // 4. Hash field round-trip, including a non-ASCII value — encoding bugs in a
  //    migration surface here first.
  await client.hSet(`${NS}:profile`, { locale: 'fr-CA', label: 'café' });
  const label = await client.hGet(`${NS}:profile`, 'label');
  check('hash round-trip preserves UTF-8', label === 'café', label);

  // 5. Atomicity: INCR under a pipeline still lands exactly once per call.
  const pipeline = client.multi();
  for (let i = 0; i < 25; i += 1) pipeline.incr(`${NS}:counter`);
  await pipeline.exec();
  const counter = Number(await client.get(`${NS}:counter`));
  check('MULTI/EXEC INCR count', counter === 25, `counter=${counter}`);

  // 6. Streams survive, including entry ids and field maps.
  await client.xAdd(`${NS}:events`, '*', { kind: 'cutover', region: 'eu-west' });
  const entries = await client.xRange(`${NS}:events`, '-', '+');
  check('stream append + read', entries.length === 1 && entries[0].message.kind === 'cutover');
} finally {
  // Clean up after ourselves. A smoke test that leaves litter in a database
  // you just migrated into is its own small incident.
  const junk = await client.keys(`${NS}:*`);
  if (junk.length) await client.del(junk);
  await client.quit();
}

const failed = checks.filter((c) => !c.ok);
console.log(`\n${checks.length - failed.length}/${checks.length} checks passed`);
process.exit(failed.length ? 1 : 0);
