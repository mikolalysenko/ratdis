# ratdis

A small, in-memory Redis-compatible cache in [Rattle](https://github.com/anthropics/rattle). Early experiment for x86-64 Linux with AVX2. Nothing here is ready for production.

The first milestone is a loopback TCP server that understands binary RESP2 arrays, pipelines, `GET`, `SET` with optional `EX` or `PX`, single-key `DEL` and `PING`. Keep memory bounded. Leave persistence, replication, auth, scripting and other data types out of scope.

Two questions drive the experiment.

* Can a specialized server double Redis throughput on a realistic, pipelined cache workload?
* Which properties of the implementation can Rattle actually check? Start with expiry and update rules. Test wire compatibility against a real Redis server separately.

These are targets. No benchmark or verification results yet. Follow the [build log](docs/log.md).
