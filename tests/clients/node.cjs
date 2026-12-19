'use strict';
// Run the clients' own discovery and readiness checks on a fresh connection.
const assert = require('node:assert/strict');
const { createClient, createCluster } = require('redis');
const Redis = require('ioredis');
const host = '127.0.0.1';
const port = Number(process.argv[2]);
const cluster = process.argv[3] === 'cluster';

async function exercise(client, io) {
  const errors = [];
  client.on('error', err => errors.push(err.message));
  try {
    await client.connect();
    if (process.argv[3] === 'wide') {
      const rows = io ? await client.cluster('SLOTS') : await client.sendCommand(['CLUSTER', 'SLOTS']);
      assert.equal(rows.length, 16384);
      for (const [i, row] of rows.entries()) {
        assert.deepEqual(row, [i, i, [host, port + i, (port + i).toString(16).padStart(40, '0')]]);
      }
      assert.equal(await client.ping(), 'PONG');
      assert.deepEqual(errors, []);
      return;
    }
    // bar, c and foo reach all ranges in the three-owner test.
    const names = ['{foo}a', '{bar}b', '{c}c', '{bar}d'];
    const writes = await Promise.all(names.map((key, i) => io
      ? client.set(key, 'value\r\n\0' + i, 'PX', 60000)
      : client.set(key, 'value\r\n\0' + i, { expiration: { type: 'PX', value: 60000 } })));
    assert.deepEqual(writes, names.map(() => 'OK'));
    const values = await Promise.all(names.map(key => client.get(key)));
    assert.deepEqual(values, names.map((_, i) => 'value\r\n\0' + i));
    const lengths = await Promise.all(names.map(key => io ? client.strlen(key) : client.strLen(key)));
    assert.deepEqual(lengths, values.map(v => Buffer.byteLength(v)));
    assert.deepEqual(await Promise.all(names.map(key => client.exists(key))), names.map(() => 1));
    const blocked = await Promise.all(names.map(key => io
      ? client.set(key, 'ignored', 'NX', 'GET')
      : client.set(key, 'ignored', { condition: 'NX', GET: true })));
    assert.deepEqual(blocked, values);
    const swapped = await Promise.all(names.map(key => io
      ? client.set(key, 'next', 'KEEPTTL', 'XX', 'GET')
      : client.set(key, 'next', { expiration: 'KEEPTTL', condition: 'XX', GET: true })));
    assert.deepEqual(swapped, values);
    for (const key of names) {
      assert.equal(await client.get(key), 'next');
      const ttl = io ? await client.pttl(key) : await client.pTTL(key);
      assert.ok(ttl > 0 && ttl <= 60000);
    }
    assert.deepEqual(await Promise.all(names.map(key => client.del(key))), names.map(() => 1));
    await Promise.all(names.map((key, i) => client.set(key, values[i])));
    const old = await Promise.all(names.map(key => io ? client.getdel(key) : client.getDel(key)));
    assert.deepEqual(old, values);
    assert.deepEqual(await Promise.all(names.map(key => client.get(key))), names.map(() => null));
    assert.deepEqual(errors, []);
  } catch (err) {
    console.error(errors.slice(0, 3));
    throw err;
  } finally {
    if (io) client.disconnect();
    else if (client.isOpen) client.destroy();
  }
}

async function main() {
  for (const RESP of [2, 3]) {
    const options = { RESP, socket: { reconnectStrategy: false }, name: 'ratdis-node' };
    const nodeClient = cluster
      ? createCluster({ rootNodes: [{ socket: { host, port } }], defaults: options, RESP })
      : createClient({ ...options, socket: { host, port, reconnectStrategy: false } });
    await exercise(nodeClient, false);
    console.log('node-redis', process.argv[3], 'RESP', RESP);
  }
  const ioClient = cluster
    ? new Redis.Cluster([{ host, port }], { lazyConnect: true, clusterRetryStrategy: () => null })
    : new Redis({ host, port, lazyConnect: true, retryStrategy: () => null });
  await exercise(ioClient, true);
  console.log('ioredis', process.argv[3]);
}
main().catch(err => { console.error(err); process.exitCode = 1; });
