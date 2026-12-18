# ratdis

A minimal Redis-compatible cache in [Rattle](https://github.com/anthropics/rattle), for x86-64 Linux with AVX2. Research experiment for trusted local clients.

The MVP targets four RESP2 commands, bounded per-key work and a 2× throughput improvement over Redis on a specified pipelined workload. An optional synced journal and static Redis hash slots give the same small interface different recovery and availability choices.

* [Interface and fault model](docs/design.md) defines the protocol, resource limits, acknowledgement point and behavior during failures.
* [Proof plan](docs/properties.md) separates properties to check in Rattle from experiments and performance measurements.
* [Build log](docs/log.md) records the work as it happens, including the benchmark workload chosen before tuning.

Design stage. No working-server, proof or speed claims yet.
