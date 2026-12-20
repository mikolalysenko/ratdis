# Ratdis performance

## v3 (92 commands, `--requirepass-file`, RAM scrub, 4-shard CI) — `bce6f33`

[Checked build `bce6f33`](https://github.com/mikolalysenko/ratdis/actions/runs/50655022321) (binary SHA-256 `0842f7d7d77ee519ed7bf1cf4d3a25db5fd28ebb70a04176570c8e1ec173a751`) passed **`prove`**, **all 4 parallel `challenge` matrix shards (`challenge (1..4)`)**, **`capacity`**, **`soak`**, and **`clients`** on AMD EPYC 7763 (Linux `7.0.0-1020-azure`, Python 3.12.3). Compared to v2 (`606b7aa`), v3 adds 20 volatile collection/keyspace commands (92 total in `COMMAND`), `--requirepass-file` BLAKE2s-256 client authentication, proved plaintext RAM scrubbing + oversized `Vec` shrinking (`#13`), and 4-way sharded `challenge.py --shard K/N` — cutting full CI wall time to ~70 minutes with **no throughput regression** vs v2. [Raw JSONLs](../bench/results/server-bce6f33) are archived in the repository.

### Single-owner workloads vs Redis 8.12.2 and `5c3a836` (`bce6f33`)

Ratdis won **60 of 60 paired trials** against Redis 8.12.2 (`oom_restarts=0` across all 120 paired trials).

| Workload | Ratdis M/s | Redis M/s | Paired vs Redis | Paired vs `5c3a836` | Ratdis p99 µs | Redis p99 µs |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Primary mix | 6.667 | 1.885 | 3.527× | 1.237× | 453.0 | 1549.7 |
| GET hits | 6.756 | 1.978 | 3.410× | 1.233× | 440.7 | 1471.3 |
| SET overwrites | 4.452 | 1.542 | 2.895× | 1.173× | 674.9 | 1992.7 |
| GET misses | 9.848 | 2.281 | 4.312× | 1.431× | 304.8 | 1282.5 |
| Full buckets (durable GET) | 6.410 | 1.959 | 3.264× | 1.448× | 469.1 | 1510.1 |
| Leased keys | 6.382 | 1.769 | 3.602× | 1.205× | 463.3 | 1820.1 |
| Leased, full (durable GET) | 6.416 | 1.955 | 3.289× | 1.456× | 470.8 | 1528.2 |
| Skewed mix | 8.275 | 1.902 | 4.352× | 1.077× | 366.4 | 1626.5 |
| Depth one | 0.145 | 0.125 | 1.163× | 0.993× | 161.1 | 197.7 |
| Durable mix | 2.679 | 1.210 | 2.219× | 1.300× | 1238.9 | 3137.1 |

Stock `redis-benchmark`: SET `2.632 M/s` (`2.134×` vs Redis `1.233 M/s`), GET `2.913 M/s` (`1.916×` vs Redis `1.520 M/s`). Quorum (3-voter): mixed `1.361 M/s` (`1.837×` vs `5c3a836`), GET `4.492 M/s` (`1.356×`), SET `0.481 M/s` (`4.052×`), depth-1 `60.7k/s` (`1.220×`). Voter `APPEND`: full `3.699M rec/s` (`5.801×`), 4-way finite `3.684M rec/s` (`3.767×`). 16 MiB election: `0.126 s` (`4.903×`, 5/5 wins). WAL paths: `--check` `13.45×` (`0.079 s`), restart `5.81×` (`0.205 s`), compact `13.44×` (`0.087 s`), `KEYSLOT` 12/64/512 B `0.96×`/`1.78×`/`4.12×`. Shards: 2-owner balanced spread `8.371 M/s` (`1.696×` vs colocated), 4-owner balanced spread `9.092 M/s` (`1.732×` vs colocated). Fleet-97: `12.129 s`.

## v2 (72 commands, volatile SipHash-2-4, auth, dirfd, `EINTR`) — `606b7aa`

[Checked build `606b7aa`](https://github.com/mikolalysenko/ratdis/actions/runs/50606875162) (binary SHA-256 `d6635b12e595d4c3554972e0dd62fc53d6d1f83bbd2ac983f3f8f33901c805c2`) passed the full `prove` job (all 32 steps, incl. 423+ negative controls in `challenge.py --focused`), `clients`, and `capacity` on one AMD EPYC 7763 runner (Linux `7.0.0-1020-azure`, Python 3.12.3). Compared to `3e441de` above, this build adds 51 commands (72 total in `COMMAND`, 25 volatile-only collections), per-process `getrandom(16)` SipHash-2-4 hashing on volatile mode, optional `--evict`, `--auth-file` BLAKE2s-256 voter RPC auth, voter slowloris/idle eviction, dirfd-anchored storage checks, proved `EINTR` retries, and arbitrary offline `--reshape`, plus hot-path `GET`/`SET` fast paths in `volatile::execute` / `command::plan` / `Stats::record`. [Raw JSONLs](../bench/results/server-606b7aa) are archived in the repository.

### Single-owner workloads vs Redis 8.12.2 and `5c3a836` (`606b7aa`)

Ratdis won **60 of 60 paired trials** against Redis 8.12.2 across separate physical cores (`[0, 2]`), with all 6 durable pairs above 2.2×. Because volatile mode uses per-process random SipHash-2-4, `full` and `leased-full` run in durable `GET` mode (`--ways 16 --workload get --durable`, FNV-1a, zero fsyncs during timed reads) so all replies remain byte-exact; one of 12 volatile `set` trials hit the expected ~0.46% Poisson(4) preload overflow and cleanly restarted with a fresh seed (`oom_restarts=1`, zero skipped reply checks).

| Workload | Ratdis M/s | Redis M/s | Paired vs Redis (range) | Paired vs `5c3a836` (range) | Ratdis p99 µs | Redis p99 µs |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Primary mix | 6.725 | 1.882 | 3.571× (3.466–3.665) | 1.280× (1.262–1.303) | 443.5 | 1535.9 |
| GET hits | 6.824 | 1.994 | 3.420× (3.315–3.473) | 1.257× (1.199–1.377) | 441.0 | 1447.1 |
| SET overwrites | 4.527 | 1.529 | 2.965× (2.902–2.998) | 1.201× (1.194–1.224) | 663.1 | 1876.6 |
| GET misses | 9.982 | 2.299 | 4.344× (4.295–4.367) | 1.439× (1.414–1.446) | 304.1 | 1252.1 |
| Full buckets (durable GET) | 6.092 | 1.954 | 3.138× (2.980–3.150) | 1.441× (1.396–1.542) | 563.1 | 1504.7 |
| Leased keys | 6.503 | 1.780 | 3.653× (3.586–3.718) | 1.203× (1.165–1.226) | 456.6 | 1645.4 |
| Leased, full (durable GET) | 6.092 | 1.949 | 3.105× (2.696–3.231) | 1.466× (1.455–1.506) | 519.0 | 1520.1 |
| Skewed mix | 8.107 | 1.912 | 4.246× (4.089–4.296) | 1.060× (0.993–1.107) | 374.2 | 1521.5 |
| Depth one | 0.144 | 0.124 | 1.163× (1.149–1.220) | 0.998× (0.980–1.016) | 164.5 | 203.4 |
| Durable mix | 2.707 | 1.200 | 2.244× (2.208–2.319) | 1.274× (1.265–1.325) | 1177.4 | 3413.2 |

Independent [`redis-benchmark`](../bench/results/server-606b7aa/stock.jsonl) cross-check (5 alternating pairs, 16 clients, depth 128, 64-byte values, 16,384 keys, 3,276,800 ops):

| Command | Ratdis M/s | Redis M/s | Ratio of medians |
| --- | ---: | ---: | ---: |
| SET | 2.632 | 1.238 | 2.126× |
| GET | 2.859 | 1.516 | 1.887× |

### WAL paths, voters, quorum, shards and 97-owner fleet (`606b7aa`)

| Benchmark | `5c3a836` | `606b7aa` | Paired speedup (range) | Notes |
| --- | ---: | ---: | ---: | --- |
| `KEYSLOT` 12 B | 0.195 s | 0.191 s | 1.02× (1.01–1.06) | CPU 1.03× |
| `KEYSLOT` 64 B | 0.446 s | 0.233 s | 1.92× (1.85–1.93) | CPU 2.17× |
| `KEYSLOT` 512 B | 2.620 s | 0.622 s | 4.24× (4.13–4.28) | CPU 4.75× |
| WAL `--check` (129 MiB) | 1.066 s | 0.079 s | 13.44× (12.56–13.49) | CPU 13.63× |
| WAL restart (default) | 1.169 s | 0.208 s | 5.81× (4.56–6.72) | CPU 7.71× |
| WAL compact (1 MiB thresh.) | 1.174 s | 0.088 s | 13.28× (13.04–13.42) | CPU 13.25× |
| Voter `APPEND` (65,536 keys) | 639,556 rec/s | 3,800,230 rec/s | 5.942× (5.640–6.077) | `--check` 57.93 → 16.30 ms |
| Voter `APPEND` (4-way, finite) | 979,196 rec/s | 3,911,290 rec/s | 3.978× (3.599–4.275) | `--check` 34.65 → 10.40 ms |
| Quorum mixed (10% SET) | 0.729 M/s | 1.330 M/s | 1.819× (1.800–1.881) | 3 colocated voters |
| Quorum GET (barrier) | 3.339 M/s | 4.486 M/s | 1.343× (1.277–1.348) | |
| Quorum SET (100% write) | 0.117 M/s | 0.450 M/s | 3.845× (3.603–3.887) | |
| Quorum depth 1 GET | 0.050 M/s | 0.061 M/s | 1.220× (1.163–1.231) | |
| 16 MiB 3-voter election | 0.623 s | 0.122 s | 5.091× (5/5 wins) | Rejoin: `append` 5/5 vs `install` 5/5 |

Shards and fleet ([`owners2.jsonl`](../bench/results/server-606b7aa/owners2.jsonl), [`owners3.jsonl`](../bench/results/server-606b7aa/owners3.jsonl), [`owners4-smoke.jsonl`](../bench/results/server-606b7aa/owners4-smoke.jsonl), [`fleet-97.jsonl`](../bench/results/server-606b7aa/fleet-97.jsonl)):
- 2 owners balanced: `8.356 M/s` spread (`1.674×` paired vs colocated, capacity `117,995 / 65,531 = 1.801×`).
- 2 owners skewed: `5.393 M/s` spread (`1.184×` paired vs colocated, capacity `91,605 / 65,535 = 1.398×`).
- 3 owners balanced / skewed (shared client CPU on 2-core guest): `7.076 M/s` (`1.184×`, capacity `2.703×`) / `6.221 M/s` (`1.068×`, capacity `1.600×`).
- 4 owners balanced (`--share` smoke, 2 cores): `9.513 M/s` spread (`1.718×` paired vs colocated).
- 97-owner expansion/outage (ext4): split `6,357,008 B` in `113.84 ms`, capacity `65,536 → 262,144` (`4.0×`), served `12,162` updates with zero errors/misses during a 25-owner outage, restarted lost owners in median `4.817 ms` (`max 5.987 ms`), total PSS `109,402 KiB` (`max RSS 1,832 KiB`, `0 swap`), wall `12.353 s`.

## Integrated suite, replicated voters and shard checks (`3e441de`)

[Checked build `3e441de`](https://github.com/mikolalysenko/ratdis/actions/runs/50520631158) (binary SHA-256 `e3f3a3f1f2de5e2ec666b3ec12a080f29384995e6c2cc6bf3031b1a56ec06020`) ran the full [server suite](../bench/suite.py), [shard placement checks](../bench/scale.py), [stock `redis-benchmark` cross-check](../bench/stock.py), replicated three-voter trials, voter `APPEND`/`--check` trials, 16 MiB election/rejoin trials, cluster discovery trials and the 97-owner split/outage experiment on one Intel Xeon Platinum 8573C runner (Linux `7.0.0-1020-azure`, Python 3.12.3, 2 physical cores / 4 logical CPUs). [Raw JSONL observations](../bench/results/server-3e441de) and the [ext4 failure-recovery log](evidence/3e441de-ext4.log) are archived in the repository.

### Single-owner workloads vs Redis 8.12.2 and `5c3a836`

Ratdis won **60 of 60 paired trials** against Redis 8.12.2 across separate physical cores (`[0, 2]`), with all 6 durable pairs above 2×.

| Workload | Ratdis M/s | Redis M/s | Paired vs Redis (range) | Paired vs `5c3a836` (range) | Ratdis p99 µs | Redis p99 µs |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Primary mix | 9.718 | 1.978 | 4.903× (3.502–4.945) | 1.516× (1.490–1.558) | 307.6 | 1393.8 |
| GET hits | 9.737 | 2.086 | 4.690× (4.522–4.806) | 1.518× (1.498–1.528) | 339.0 | 1362.5 |
| SET overwrites | 6.988 | 1.698 | 4.107× (4.025–4.159) | 1.421× (1.390–1.437) | 430.5 | 1556.4 |
| GET misses | 16.680 | 2.493 | 6.713× (6.627–6.765) | 1.829× (1.817–1.887) | 178.7 | 1134.3 |
| Full buckets | 7.188 | 1.726 | 4.139× (4.090–4.412) | 1.878× (1.827–1.985) | 501.2 | 1619.7 |
| Leased keys | 9.349 | 1.871 | 5.007× (4.873–5.033) | 1.457× (1.418–1.526) | 316.0 | 1499.4 |
| Leased, full buckets | 7.309 | 1.655 | 4.379× (4.278–4.623) | 1.949× (1.897–2.004) | 408.1 | 1971.3 |
| Skewed mix | 11.636 | 2.067 | 5.639× (5.532–5.731) | 1.243× (1.223–1.253) | 247.5 | 1329.9 |
| Depth one | 0.196 | 0.172 | 1.137× (1.135–1.164) | 1.007× (0.999–1.014) | 118.5 | 154.8 |
| Durable mix | 2.385 | 1.094 | 2.211× (2.116–2.300) | 1.442× (1.381–1.473) | 1007.4 | 2562.2 |

Independent [`redis-benchmark`](../bench/results/server-3e441de/stock.jsonl) cross-check (5 alternating pairs, 16 clients, depth 128, 64-byte values, 16,384 keys, 3,276,800 ops):

| Command | Ratdis M/s | Redis M/s | Ratio of medians | Paired median (range) |
| --- | ---: | ---: | ---: | ---: |
| GET | 4.190 | 1.716 | 2.443× | 2.446× (2.426–2.459) |
| SET | 3.819 | 1.436 | 2.660× | 2.666× (2.651–2.730) |

### Slot lookups, WAL replay, compaction, voters and elections vs `5c3a836`

| Benchmark | `5c3a836` | `3e441de` | Paired speedup (range) | Notes |
| --- | ---: | ---: | ---: | --- |
| `KEYSLOT` 12 B | 0.188 s | 0.130 s | 1.45× (1.29–1.49) | CPU 1.80× (1.77–1.85) |
| `KEYSLOT` 64 B | 0.498 s | 0.156 s | 3.21× (3.15–3.26) | CPU 4.24× (4.20–4.29) |
| `KEYSLOT` 512 B | 3.192 s | 0.402 s | 7.93× (7.80–8.02) | CPU 9.21× (9.07–9.31) |
| WAL `--check` (129 MiB) | 1.405 s | 0.083 s | 16.91× (15.97–17.01) | CPU 17.13× (16.16–17.20) |
| WAL restart (default) | 2.007 s | 0.681 s | 2.95× (2.90–3.12) | CPU 9.89× (9.76–9.93) |
| WAL compact (1 MiB thresh.) | 2.156 s | 0.092 s | 23.45× (22.12–23.77) | CPU 16.73× (16.53–16.77) |
| Voter `APPEND` (65,536 keys) | 546,862 rec/s | 2,657,808 rec/s | 4.863× (4.683–5.079) | `--check` 70.86 → 18.36 ms |
| Voter `APPEND` (4-way, finite) | 741,806 rec/s | 3,027,868 rec/s | 4.107× (3.924–4.234) | `--check` 41.75 → 9.80 ms |
| 16 MiB 3-voter election | 0.993 s | 0.294 s | 3.362× (5/5 wins) | Rejoin: `append` 5/5 vs `install` 5/5 |

Replicated three-voter owners ([`quorum-*.jsonl`](../bench/results/server-3e441de)) ran all three voters colocated with the owner on one core over loopback (no inter-machine RTT, no Redis comparison):

| Workload | `3e441de` M/s | `5c3a836` M/s | Paired speedup (range) | Owner CPU ns/op | p99 µs (`3e441de` / `5c3a836`) |
| --- | ---: | ---: | ---: | ---: | ---: |
| Mixed (10% SET) | 1.339 | 0.590 | 2.277× (2.194–2.393) | 242.5 / 523.3 | 1970.1 / 4058.1 |
| GET (barrier) | 7.333 | 4.495 | 1.630× (1.621–1.655) | 127.9 / 203.3 | 304.5 / 579.1 |
| SET (100% write) | 0.465 | 0.087 | 5.351× (5.047–5.399) | 509.2 / 2808.4 | 4969.3 / 24427.6 |
| Depth 1 GET (1-way) | 0.120 | 0.097 | 1.240× (1.236–1.243) | 6775.5 / 7790.7 | 169.8 / 205.4 |

### Shards, discovery and 97-owner fleet (`3e441de`)

The runner exposed only 2 physical cores (4 logical CPUs): the two-owner run placed owners on separate cores (clients on their SMT siblings), whereas the three- and four-owner runs shared physical cores and are **not** evidence of 3- or 4-core linear scaling.

| Placement | Traffic | Standalone M/s | Colocated M/s | Spread M/s | Spread / colocated (range) | Capacity (`spread` / `standalone`) |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| 2 owners (2 cores, SMT clients) | balanced | 8.194 | 7.053 | 13.390 | 1.894× (1.863–2.138) | 117,822 / 65,535 (1.798×) |
| 2 owners (2 cores, SMT clients) | skewed | 8.134 | 6.857 | 8.591 | 1.254× (1.237–1.260) | 91,591 / 65,527 (1.398×) |
| 3 owners (shared client CPU, 2 cores) | balanced | 9.166 | 8.234 | 10.909 | 1.377× (1.246–1.390) | 177,236 / 65,536 (2.704×) |
| 3 owners (shared client CPU, 2 cores) | skewed | 9.692 | 8.060 | 9.059 | 1.121× (1.117–1.124) | 104,858 / 65,536 (1.600×) |
| 4 owners (`--share` smoke, 2 cores) | balanced | 7.715 | 7.367 | 15.139 | 2.097× (1.980–2.237) | — |

[Discovery (`CLUSTER SLOTS`)](../bench/results/server-3e441de/discovery.jsonl) (3 trials, 32 retained idle peers, 4 concurrent map readers):

| Owners | Map bytes | Depth 1 maps/s (ns) | Depth 4 maps/s (ns) | Concurrent GET p99 µs (0 → 4 readers) |
| ---: | ---: | ---: | ---: | ---: |
| 2 | 186 | 29,778.9 (11,712.9) | 100,345.7 (2,969.3) | 52.2 → 82.7 |
| 97 | 8,991 | 29,886.2 (12,162.0) | 91,019.9 (3,600.3) | 54.7 → 91.7 |
| 512 | 47,438 | 33,284.1 (13,168.7) | 65,352.9 (11,417.9) | 39.9 → 123.4 |
| 16,384 | 1,517,884 | 2,405.3 (399,585.3) | 2,537.6 (389,456.9) | 39.8 → 254.4 |

[97-owner expansion and outage](../bench/results/server-3e441de/fleet-97.jsonl) (ext4): split 6,357,008 B into 97 owners in 123.5 ms, expanded accepted capacity from 65,536 to 262,144 (4.0×), served 12,162 updates with zero errors or misses across 72 survivors during a 25-owner outage, restarted the 25 lost owners in median 5.61 ms (max 5.82 ms), used 109,080 KiB total PSS (max RSS 1,572 KiB, 0 swap) and finished in 11.65 s.

## Inline keys

[Checked build de72d7d](https://github.com/mikolalysenko/ratdis/actions/runs/50514503551) on an Intel Xeon 6975P-C uses inline keys through 30 bytes and smaller initial reply buffers. It reached 10,644,855 commands/s on the primary mix and 19.9 million on misses. Relative to the earlier Ratdis build the median speedup was 1.43× on the primary mix and 1.99× at full occupancy. At depth one it slipped to 0.981× (0.950–1.037). In that case its p99 was also higher than Redis’s. [Raw observations and executable digests](../bench/results/server-de72d7d) include all ten workloads on Linux 7.0.0-1018-aws.

The [driver](../bench/suite.py) alternated which server ran first, used two separate physical cores for the server and client and checked every reply. Each rate is the median of six trials against Redis 8.12.2. Each ratio is the median of six paired rates, with a separate set of pairs against [5c3a836](https://github.com/mikolalysenko/ratdis/commit/5c3a836). Latency is the median of the per-trial p99s for a complete pipeline. The primary workload uses 16 clients at depth 128, 90% GET hits, 10% SET overwrites, 16,384 keys and 64-byte payloads. The durable comparison uses the local WAL and Redis AOF with `appendfsync always`. It excludes voter and inter-machine round trips.

| Workload | Ratdis M/s | Redis M/s | Paired vs Redis (range) | Paired vs `5c3a836` | Ratdis p99 µs | Redis p99 µs |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Primary mix | 10.645 | 2.572 | 4.143× (4.024–4.174) | 1.425× | 266.1 | 1018.3 |
| GET hits | 10.837 | 2.711 | 3.987× (3.919–4.011) | 1.411× | 266.9 | 999.0 |
| SET overwrites | 7.919 | 2.217 | 3.569× (3.545–3.608) | 1.365× | 371.3 | 1133.1 |
| GET misses | 19.905 | 3.296 | 6.049× (6.022–6.131) | 1.772× | 152.9 | 768.7 |
| Full buckets | 9.836 | 2.498 | 3.943× (3.916–3.947) | 1.990× | 279.6 | 1061.7 |
| Leased keys | 10.285 | 2.438 | 4.215× (4.192–4.252) | 1.380× | 270.8 | 1120.3 |
| Leased, full buckets | 9.395 | 2.364 | 3.969× (3.867–4.010) | 1.925× | 292.0 | 1196.5 |
| Skewed mix | 13.760 | 2.719 | 5.064× (4.865–5.102) | 1.171× | 202.3 | 998.4 |
| Durable mix | 4.656 | 1.776 | 2.657× (2.532–2.788) | 1.642× | 530.2 | 1563.1 |
| Depth one | 0.267 | 0.256 | 1.042× (1.018–1.054) | 0.981× | 105.7 | 99.5 |

### AMD comparison before inline keys

[Build 7316459](https://github.com/mikolalysenko/ratdis/actions/runs/50513520718) on an AMD EPYC 7763 used the same trial design on Linux 7.0.0-1020-azure. The [raw pairs](../bench/results/server-7316459) show 3.50× Redis on mixed traffic, 2.25× on durable traffic and 1.17× at depth one. Ratdis had higher throughput than Redis in 60 of 60 pairs on each of these two hosts. Hardware, storage, software revisions and scheduling differ between the two runs. Use the within-host comparisons to assess speedups.

| Workload | Ratdis M/s | Redis M/s | Paired vs Redis (range) | Paired vs `5c3a836` | Ratdis p99 µs | Redis p99 µs |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Primary mix | 6.499 | 1.856 | 3.504× (3.454–3.549) | 1.236× | 525.0 | 1567.9 |
| GET hits | 6.581 | 1.941 | 3.389× (3.197–3.576) | 1.223× | 455.2 | 1494.4 |
| SET overwrites | 4.347 | 1.546 | 2.820× (2.666–2.843) | 1.162× | 694.4 | 1814.3 |
| GET misses | 11.019 | 2.257 | 4.873× (4.845–4.971) | 1.617× | 277.6 | 1278.1 |
| Full buckets | 5.649 | 1.776 | 3.168× (3.075–3.348) | 1.495× | 592.8 | 1648.8 |
| Leased keys | 6.296 | 1.754 | 3.590× (3.534–3.667) | 1.206× | 462.5 | 1669.8 |
| Leased, full buckets | 5.361 | 1.638 | 3.260× (3.001–3.337) | 1.498× | 683.3 | 1891.6 |
| Skewed mix | 8.174 | 1.881 | 4.358× (4.250–4.500) | 1.095× | 366.2 | 1536.4 |
| Durable mix | 2.656 | 1.186 | 2.253× (2.187–2.412) | 1.303× | 1287.4 | 3526.9 |
| Depth one | 0.140 | 0.120 | 1.175× (1.162–1.260) | 0.995× | 166.0 | 217.5 |

## Ten workloads

[The checked executable at df6ca74](https://github.com/mikolalysenko/ratdis/actions/runs/50511807026) had higher throughput than Redis 8.12.2 in **60 of 60 paired trials** on an Intel Xeon Platinum 8573C. The primary workload reached 8.90 million commands/s. The slowest primary pair was 3.73× Redis. At depth one the median was 1.13×. Five of six durable pairs reached 2×.

[The raw trials](../bench/results/server-df6ca74) include server, reference and load-generator digests. The host ran Linux 7.0.0-1020-azure. Each server and the driver had separate physical cores. The driver alternated server order and checked the expected replies. Rates are independent medians in millions of commands per second. The speedup column gives the median and range of six within-pair ratios. Each p99 column is the median of per-trial 99th percentiles for a **pipeline**, in microseconds.

| Workload | Ratdis M/s | Redis M/s | Paired speedup (range) | Ratdis p99 µs | Redis p99 µs |
| --- | ---: | ---: | ---: | ---: | ---: |
| Primary mix | 8.901 | 2.357 | 3.783× (3.726–3.973) | 354.8 | 1284.4 |
| GET hits | 9.141 | 2.502 | 3.652× (3.596–3.710) | 353.6 | 1204.4 |
| SET overwrites | 6.384 | 2.060 | 3.099× (3.077–3.144) | 475.1 | 1374.6 |
| GET misses | 15.791 | 2.962 | 5.324× (5.187–5.353) | 190.8 | 1010.6 |
| Full buckets | 7.586 | 2.304 | 3.275× (3.234–3.295) | 410.0 | 1287.2 |
| Leased keys | 8.576 | 2.238 | 3.837× (3.816–3.845) | 370.5 | 1331.6 |
| Leased, full buckets | 7.329 | 2.184 | 3.355× (3.279–3.388) | 419.6 | 1391.2 |
| Skewed mix | 11.912 | 2.475 | 4.800× (4.686–4.854) | 257.1 | 1170.9 |
| Durable mix | 2.812 | 1.376 | 2.044× (1.799–2.096) | 834.9 | 2007.5 |
| Depth one | 0.226 | 0.200 | 1.126× (1.114–1.135) | 110.5 | 135.4 |

The [suite](../bench/suite.py) defaults to 16 clients, depth 128, 16,384 keys, 64-byte values and a 90% GET hit, 10% SET overwrite mix. Full buckets use 65,536 deliberately balanced keys, leased runs use one-hour TTLs and skew sets `--hot-percent 90`. The durable case uses local storage, Redis AOF with `appendfsync always` and no automatic rewrite. There are no voters in this comparison. The test does not measure the cost of authentication, a WAN or a replica round trip.

Against the separately measured [earlier checked Ratdis executable](https://github.com/mikolalysenko/ratdis/commit/5c3a836), the primary speedup was 1.209×, durable 1.275× and depth one 0.999×. Use paired ratios on each host. Comparing absolute rates across different runner models confounds the code change with hardware and scheduling differences.

## Checked owner comparison

On an Intel Xeon 6975P-C, a single checked Ratdis owner served **9.05M commands/s** on the primary pipelined mix. Redis 8.12.2 served **2.54M**. Across six alternating pairs the median speedup was **3.56×**. At pipeline depth one both the driver and the owner used a full CPU. Throughput there was within 1% of the earlier Ratdis build.

The [hosted comparison](https://github.com/mikolalysenko/ratdis/actions/runs/50505720602) used the [81b8240 candidate](https://github.com/mikolalysenko/ratdis/tree/81b8240) and [5c3a836 baseline](https://github.com/mikolalysenko/ratdis/tree/5c3a836), both built with the same optimized proof toolchain. The candidate includes expiry-aware SIMD lookup, sliced checksums, the common request parser, flexible partition widths and additional string commands. This comparison measures their combined effect. Later event, split and promotion changes are outside these measurements.

[Raw trials and executable digests](../bench/results/server-81b8240) record Linux 7.0.0-1018-aws and separate physical cores for the server and load generator. The [driver](../bench/native.py) uses loopback, keeps one pipeline outstanding on each of 16 connections and checks every response byte. Each pair replays the same trace, reversing execution order between pairs. Unless specified, each side runs 2,621,440 timed commands at depth 128 with 16,384 keys, 64-byte values, 90% GET hits and 10% SET overwrites. The full rows use 65,536 keys, the leased rows set an hour-long TTL and skew directs 90% of requests to the hottest 1% of each client's keys.

Rates are separate medians in millions of commands/s. Ratios show the median and full range of the **paired** speedups. The latency columns are medians of the trial p99 durations in microseconds for an entire pipeline. Each Redis and Ratdis-baseline comparison has its own candidate trials.

| Reference | Load | Reference M/s | Ratdis M/s | Paired speedup (range) | Reference p99 µs | Ratdis p99 µs |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Redis 8.12.2 | Primary | 2.540 | 9.052 | 3.564× (3.441–3.833) | 994.4 | 306.6 |
| Redis 8.12.2 | Depth 1 | 0.239 | 0.259 | 1.101× (1.070–1.123) | 108.9 | 99.2 |
| Redis 8.12.2 | Durable | 1.726 | 3.972 | 2.241× (2.197–2.373) | 1439.3 | 611.2 |
| 5c3a836 | Primary | 7.390 | 8.947 | 1.225× (1.168–1.281) | 418.3 | 318.9 |
| 5c3a836 | GET hits | 7.728 | 9.268 | 1.199× (1.187–1.212) | 361.9 | 304.6 |
| 5c3a836 | SET overwrites | 5.811 | 6.503 | 1.120× (1.096–1.140) | 486.4 | 442.7 |
| 5c3a836 | GET misses | 10.748 | 18.194 | 1.703× (1.531–1.811) | 322.3 | 187.1 |
| 5c3a836 | Full rows | 3.663 | 6.617 | 1.773× (1.611–1.904) | 769.2 | 529.6 |
| 5c3a836 | Leased | 7.215 | 8.669 | 1.204× (1.193–1.217) | 381.9 | 315.1 |
| 5c3a836 | Full leased rows | 3.588 | 6.533 | 1.830× (1.678–1.958) | 767.7 | 426.8 |
| 5c3a836 | Skew | 11.237 | 11.408 | 1.015× (0.978–1.131) | 240.4 | 234.1 |
| 5c3a836 | Depth 1 | 0.262 | 0.261 | 0.990× (0.976–1.025) | 98.7 | 100.5 |
| 5c3a836 | Durable | 2.882 | 3.839 | 1.348× (1.316–1.379) | 768.7 | 615.2 |

Depth one ran 163,840 requests per side. Durable pairs ran 1,310,720 per side with Ratdis standalone group commit and Redis AOF `appendfsync always`, snapshots and automatic AOF rewrites disabled. The guest storage stack, client load and closed-loop queueing affect these numbers. They do not predict open-loop tail latency, power-loss safety, quorum throughput or scaling across machines.

Eight further pairs used a warm 135,233,552-byte journal of 32,768 overwrites. Median time from launch to PING fell from 1.268 s to 0.166 s (7.63× paired). The driver also verified the last value after each restart. The read-only check fell from 1.170 s to 0.068 s (17.16× paired). Paired wall speedups for `CLUSTER KEYSLOT` were 1.29×, 3.22× and 8.40× for 12, 64 and 512-byte inputs.

To reproduce the matrix on an idle Linux host, use the [suite](../bench/suite.py) with three built binaries and a new output directory.

```sh
python3 -B bench/suite.py ./ratdis-81b8240 ./ratdis-5c3a836 ./redis-server paired
```

### A second host and a slower storage path

The [d8676f8 build](https://github.com/mikolalysenko/ratdis/actions/runs/50510086388) added conditional SET, stricter journal replay and parser changes. It ran on an AMD EPYC 9V74 VM, Linux 7.0.0-1020-azure, with the server and client on separate physical cores. The [full trial set](../bench/results/server-d8676f8) uses the same workload and six alternating pairs per comparison. Both hardware and code changed between this run and the Intel run above. Compare each build to the references measured on its own host.

| Reference | Workload | Reference M/s | Ratdis M/s | Paired median (range) | Ratdis wins |
| --- | --- | ---: | ---: | ---: | ---: |
| Redis 8.12.2 | [Mixed](../bench/results/server-d8676f8/redis-mixed.jsonl) | 2.437 | 7.501 | 3.075× (2.931–3.205) | 6/6 |
| Redis 8.12.2 | [Depth 1](../bench/results/server-d8676f8/redis-depth1.jsonl) | 0.148 | 0.169 | 1.144× (1.129–1.174) | 6/6 |
| Redis 8.12.2 | [Durable](../bench/results/server-d8676f8/redis-durable.jsonl) | 1.197 | 1.755 | 1.720× (0.700–2.395) | 5/6 |
| 5c3a836 | [Mixed](../bench/results/server-d8676f8/baseline-mixed.jsonl) | 6.410 | 7.631 | 1.197× (1.101–1.224) | 6/6 |
| 5c3a836 | [Depth 1](../bench/results/server-d8676f8/baseline-depth1.jsonl) | 0.168 | 0.168 | 1.003× (0.990–1.010) | 3/6 |
| 5c3a836 | [Durable](../bench/results/server-d8676f8/baseline-durable.jsonl) | 1.577 | 1.768 | 0.973× (0.786–2.654) | 3/6 |

Mixed pipeline p99 dropped from 1,238 µs for Redis to 403 µs for Ratdis. Durability results varied widely. Against 5c3a836, median main-thread CPU per durable operation fell from 269 to 194 ns, while elapsed throughput split the six trials evenly. Neither a 2× durable gain over Redis nor a durable gain over the old build held consistently.

In [eight warm restart pairs](../bench/results/server-d8676f8/paths.jsonl) with the same 135,233,552-byte journal, median startup CPU fell from 996 to 126 ms. Median wall time fell from 1.651 s to 0.773 s. The paired speedup was 2.13× for restart and 13.93× for read-only validation. A restart also writes and syncs a fresh copy. The [ext4 guest run](evidence/d8676f8-ext4.log) separately checked write and flush errors and five persistence points during an overwrite.

## Restart when compaction is due

[Build `18d87d7`](https://github.com/mikolalysenko/ratdis/actions/runs/50515284531) validates the entire committed prefix, then publishes just one compacted generation when the configured threshold is already reached at startup. The [paired trials](../bench/results/server-18d87d7/paths.jsonl) on an Intel Xeon Platinum 8573C compared the checked binary to `5c3a836` on a warm 135,233,552-byte journal. Each compacting start had its own identical, synced input. The repeated overwrites left just one live value. All output journals held exactly 4,143 bytes with the expected signature, offset, cell, value, deadline, CRCs and committed boundary.

| Action | Earlier elapsed | Updated elapsed | Paired elapsed speedup | Paired CPU speedup |
| --- | ---: | ---: | ---: | ---: |
| Check only | 1,187 ms | 72 ms | 16.54× | 16.72× |
| Restart with default threshold | 1,740 ms | 634 ms | 2.80× | 9.62× |
| Restart with 1 MiB threshold | 1,894 ms | 79 ms | 23.82× | 16.42× |

Elapsed times are medians of eight trials per binary. Speedups are medians of ratios within each pair. [The harness](../bench/paths.py) times startup through PING and checks the surviving key and file outside the interval. The ordinary startup still writes the complete validated prefix. Different flush latency and a larger live fraction can materially change these results. This [run’s ten server workloads](../bench/results/server-18d87d7) measured 4.37× Redis on the pipelined primary mix and 2.11× on the durable mix. The depth-one speedup versus the earlier Ratdis was 0.991×.

To separate these results from earlier replay optimizations, [a second experiment](../bench/results/compact-de72d7d-18d87d7.jsonl) compared checked `de72d7d` directly to `18d87d7` under the same 1 MiB threshold, with the same inputs on a shared two-CPU Linux container and memory-backed storage. Median elapsed time fell from 194 to 107 ms, with a median 1.83× paired speedup (1.64–2.15×) and 1.84× CPU speedup. With a full table, a separate 65,536-entry correctness test observed peak child RSS of 604,720 KiB for `18d87d7`, including its second table during readback.

### Full live table

[Four alternating pairs](../bench/results/peak-18d87d7-5aea1c0.jsonl) compared checked [18d87d7](https://github.com/mikolalysenko/ratdis/actions/runs/50515284531) with [5aea1c0](https://github.com/mikolalysenko/ratdis/actions/runs/50518719100) on the same two shared vCPUs and tmpfs. [full_table.py](../tests/full_table.py) fills all 65,536 positions with 512-byte keys and 4,096-byte values. It overwrites the last cell, restarts with compaction due, checks the exact 303,824,940-byte snapshot and reads all values. Then it reopens the new journal and checks them again. Every trial retained the first key's absolute deadline.

| Server high-water RSS through first successful PING | Before | Streaming readback |
| --- | ---: | ---: |
| Restart with compaction | 604,714 KiB | 305,796 KiB |
| Reopen without compaction | 303,598 KiB | 303,604 KiB |

These are medians of Linux `VmHWM` for each new server process. Peak resident memory during compacting restart fell by **49.4%**. The [streaming check](../specs/Review.antt) verifies one page at a time against the filtered image. The old reader rebuilt a second populated table. These numbers exclude kernel page cache and the client. Wall times were noisy on this host, ranging from 0.957 to 2.305 seconds before the change and 0.868 to 1.218 seconds after it. The paired time ratio ranged from 0.79× to 2.15×.

## Checked slot lookups and journal replay

[Eight paired trials](../bench/results/7124c1c-paths.jsonl) compared the
[5c3a836 binary](https://github.com/mikolalysenko/ratdis/actions/runs/50496748240)
with the [7124c1c binary](https://github.com/mikolalysenko/ratdis/actions/runs/50499856018).
Both executables came from the optimized proof build. The latter adds sliced
checksums, vector search, filtered buckets and flexible owner counts through
255. These results predate the RESP specialization and later storage work.

The server and client occupied logical CPUs 13 and 14 in a shared Linux
7.0.14-8-pve environment on an Intel Core i5-12600H. Each pair alternated
execution order. The speedups below are medians of the eight individual
baseline-to-candidate time ratios. The two times in each row are separate
medians, which can yield a different ratio.

| Operation | Baseline wall | Candidate wall | Wall speedup (range) | CPU speedup |
| --- | ---: | ---: | ---: | ---: |
| Check a 129 MiB journal | 1.893 s | 0.161 s | 13.36× (10.09–14.02) | 13.53× |
| Start through successful PING | 1.962 s | 0.323 s | 6.93× (4.92–7.23) | 7.25× |

The warm journal held 32,768 overwrites of one 4,096-byte value. Every restart
included the normal replacement and sync path. The harness checked the final
value and verified the WAL digest and committed frontier after every run.
Cold media, many distinct keys or physical flush delays may dominate elsewhere.

| KEYSLOT key | Baseline CPU ns/op | Candidate CPU ns/op | CPU speedup | Wall speedup (range) |
| --- | ---: | ---: | ---: | ---: |
| 12 bytes | 340 | 215 | 1.61× | 1.01× (0.85–1.91) |
| 64 bytes | 1,052 | 264 | 3.94× | 1.24× (0.80–4.47) |
| 512 bytes | 7,151 | 853 | 8.35× | 2.37× (0.79–8.04) |

Each timed trial queried 393,216 binary keys and checked every reply against
an independent XMODEM calculation. These keys lack opening braces, forcing a
whole-key scan. Main-thread CPU cost fell in every pair. Large wall-time
variation on the shared host included regressions in individual trials.
No ordinary GET throughput claim follows from the slot measurements.

See [CPU paths and proofs](fast-paths.md) and the [benchmark protocol](../bench/README.md#key-slot-queries-and-wal-recovery).

```sh
python3 -B bench/paths.py ./old/ratdis ./new/ratdis --trials 8 --blocks 1024 --repeats 192
```

See the [paired lookup results](lookup.md#checked-comparison) for 44 additional pairs covering hits, misses, overwrites and full buckets.

For takeover and rejoin timings see the [checked 16 MiB election trials](replication.md#checked-16-mib-election-trials). The [97-owner expansion and restart experiment](../bench/README.md#durable-expansion-and-partial-outages) measures admission capacity and isolation under partial outages.

## Durable groups after readiness coalescing

The [aee4c24 checked executable](https://github.com/mikolalysenko/ratdis/actions/runs/50428816354) can add ready sockets to a group with up to three zero-timeout polls. A second readiness report for the same peer cannot grant it a second turn. Data and metadata still get separate flushes.

With the [native driver](../bench/native.py) and `--durable --repeats 16 --trials 3`, each side ran 2,621,440 commands per timed trial, 16 clients, 128 commands per pipeline. The request mix and machine are the same as the next section. The driver processes sockets as they become readable. The ratdis WAL grew by 26 MiB per trial.

| Pair | ratdis ops/s | Redis ops/s | ratdis p99, ms | Redis p99, ms |
| --- | ---: | ---: | ---: | ---: |
| 1 | 667,006 | 210,649 | 4.98 | 39.70 |
| 2 | 642,350 | 537,376 | 6.14 | 6.79 |
| 3 | 637,288 | 512,160 | 8.67 | 6.63 |

[Raw native trials](../bench/results/aee4c24-durable-native.jsonl) give a median throughput ratio of **1.25×**. Each p99 spans a full pipeline from send to verified reply. Redis had lower p99 latency in the third pair. The shared virtual disk had substantial variability. Comparing this directly with the older Python experiment would conflate the driver, duration, disk conditions and code changes.

## After the durability and command changes

The [checked artifact at bef79fb](https://github.com/mikolalysenko/ratdis/actions/runs/50426318333) ran the original comparison with both the table invariants and the two-flush commit protocol. The primary workload met the 2× target in all seven pairs. The shallow-pipeline and durable results make the scope important. These are end-to-end loopback rates, including the Python client. Ratios divide the two medians. Ranges show the slowest and fastest paired ratios.

| Workload | Clients | Pipeline | ratdis ops/s | Redis ops/s | Ratio | Paired range |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| **90% GET hits, 10% SET overwrites** | **16** | **128** | **5,322,842** | **1,839,169** | **2.89×** | 2.08–3.21× |
| GET hits | 16 | 128 | 5,520,175 | 2,018,824 | 2.73× | 2.07–3.04× |
| SET overwrites | 16 | 128 | 4,078,838 | 1,579,752 | 2.58× | 2.42–2.77× |
| Mixed | 16 | 16 | 1,815,996 | 1,086,821 | 1.67× | 0.60–1.69× |
| Mixed | 16 | 1 | 106,455 | 132,350 | 0.80× | 0.19–1.18× |
| Mixed | 1 | 1 | 49,481 | 31,647 | 1.56× | 1.19–1.72× |
| Mixed, synchronous durability | 16 | 128 | 70,470 | 120,761 | 0.58× | 0.50–2.69× |

The [volatile raw data](../bench/results/bef79fb-volatile.jsonl) show the driver using a median 99% of its own CPU with ratdis at depth 16 and with Redis at depth 1 across 16 connections. Those ratios cannot isolate server capacity. The [durable data](../bench/results/bef79fb-durable.jsonl) show large swings on this shared virtual disk. Each timed durable trace wrote only 3.25 MiB. The ratdis median is below Redis with AOF and appendfsync always. These short observations do not predict physical-device throughput or demonstrate crash durability.

Rattle whole-program O3, Redis 8.12.2, i5-12600H on Linux 7.0.14-8-pve, Python 3.13.5. The same pair of cores as below was used. The first line of each JSONL gives both executable digests. Use the [reproduction commands](../bench/README.md) for details and the native driver for separate latency controls.

## Original MVP, 18 December 2026

The [target fixed before implementation](https://github.com/mikolalysenko/ratdis/blob/6f4c571a88bd5d8fc27cfc5318cb3453384c1efb/docs/log.md#before-measuring) was 2× Redis throughput on a pipelined, in-memory cache workload. The checked executable achieved **5,178,332 vs 1,833,597 operations/s**, or **2.824×**, on that workload. This is a measurement on one system. [Algorithmic work bounds](properties.md#deriving-a-command-bound) answer a different question.

### Paired measurements

Rates are median successful commands per second over seven trials of each server. Ratios divide the two medians. The final column gives the range of individual paired ratios, which shows variation hidden by the median. All replies were checked against the expected bytes during timing.

| Workload | Clients | Pipeline | ratdis ops/s | Redis ops/s | Ratio | Paired range |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| **90% GET hits, 10% SET overwrites** | **16** | **128** | **5,178,332** | **1,833,597** | **2.82×** | 2.19–3.12× |
| GET hits | 16 | 128 | 5,325,153 | 1,997,662 | 2.67× | 1.49–2.87× |
| SET overwrites | 16 | 128 | 4,020,670 | 1,528,943 | 2.63× | 2.57–2.82× |
| Mixed | 16 | 16 | 1,799,249 | 1,064,535 | 1.69× | 1.61–2.01× |
| Mixed | 16 | 1 | 120,200 | 131,464 | 0.91× | 0.71–0.95× |
| Mixed | 1 | 1 | 54,133 | 43,007 | 1.26× | 1.17–1.49× |
| Mixed, synchronous durability | 16 | 128 | 707,386 | 497,242 | 1.42× | 0.91–1.62× |

<!-- REVIEW(claude): I recomputed every median and range in this section from the raw trials and they
match. Two rows measure the driver, as the paragraph below says: at depth 16, and at depth 1 with 16
clients, the Python client is saturated. The durable row predates the second flush per group. Use
the sections above for the current code. -->

Redis won all seven mixed, 16-client, depth-1 pairs. The driver used a median 0.97 CPU for ratdis and 0.99 for Redis there. It also used 0.99 CPU for ratdis at depth 16. These are client-inclusive results. With deep pipelines in the primary case the driver used 0.49 and 0.17 CPU respectively. A prior five-pair run on an earlier build included a primary pair below 2× under CPU contention. The target is not a guarantee for individual runs, latency, other hardware, misses or arbitrary Redis workloads.

* [Volatile trials](../bench/results/volatile.jsonl) used 16,384 distinct 12-byte keys, uniformly sampled within each client's partition, and changing 64-byte binary values. Persistence was off for both servers. Redis snapshots were disabled and it used one I/O thread. Each primary timed section issued 3,276,800 commands after preloading and warmup.
* [Durable trials](../bench/results/durable.jsonl) used the same mix with 327,680 timed commands per server per pair. Both used the same ext4 scratch filesystem. ratdis issued one fdatasync for each nonempty mutation group. Redis used AOF with `appendfsync always` and automatic rewrite disabled. Group sizes, record formats and storage latency can differ. The disk and underlying device caches were outside the experiment's control.
* The driver alternated which server ran first and regenerated the trace per pair. It used loopback TCP and checked every timed reply, then verified PING alignment on each connection. See the [driver, exact commands and test design](../bench/README.md).

## Stock Redis client cross-check

The [Redis 8.12.2 benchmark client](https://github.com/redis/redis/blob/8.12.2/src/redis-benchmark.c) gave the following medians over [five pairs](../bench/results/stock.jsonl). It used 16 clients, depth 128, 64-byte values, 16,384 preloaded keys and 3,276,800 operations per command type. Ratios divide the two medians; the final column gives the full range of paired trial ratios.

| Command | ratdis ops/s | Redis ops/s | Ratio | Paired range |
| --- | ---: | ---: | ---: | ---: |
| GET | 5,048,998 | 1,882,137 | 2.68× | 2.15–4.25× |
| SET | 3,685,939 | 1,508,656 | 2.44× | 1.83–3.04× |

This independent cross-check uses the stock client's randomized 16-byte keys and payloads. It checks key presence and value lengths after each run. The stock client cannot fetch CONFIG from ratdis, which only implements the documented command subset. The paired Python tests above supply the stricter reply oracle.

## Two-owner scaling

A [separate six-trial experiment](https://github.com/mikolalysenko/ratdis/actions/runs/50407618363) used the same checked executable on a GitHub-hosted AMD EPYC 7763 machine. The runner exposed four logical CPUs on two cores. The servers used CPUs 0 and 2, with clients on sibling threads 1 and 3. The kernel was 7.0.0-1020-azure and Python was 3.12.3. Compare placements **within** this experiment. Its hardware differs from the Redis trials.

| Placement | Median ops/s |
| --- | ---: |
| Standalone owner | 4,296,055 |
| Two owners sharing one CPU | 4,292,009 |
| Two owners on separate cores | 7,432,790 |

Moving the same two owners onto separate cores gave **1.73×** the colocated rate. Each [trial](../bench/results/scale.jsonl) checked the same 3,276,800 requests across placements. Each client process drove eight connections and half the keys, with one tag per half. The order rotated. This measures balanced traffic on one host. A single hot tag, extra network hops, replicated writes or more owners could give different results.

A [repeat on aee4c24](https://github.com/mikolalysenko/ratdis/actions/runs/50428816354) used AMD EPYC 9V74 on the same CPU layout and kernel. The [six trials](../bench/results/scale-batch.jsonl) gave medians of 5,546,278 on one owner, 5,756,492 on two sharing a CPU and 10,360,891 on separate cores. Spreading the pair gave 1.80× the colocated rate and 1.87× the single-owner rate.

The [clean source-built run at a60d261](https://github.com/mikolalysenko/ratdis/actions/runs/50494064714) repeated the same placement experiment on a Xeon Platinum 8573C with two physical cores and SMT. Across [six rotated trials](../bench/results/scale-a60d261.jsonl), the median rates were 5,458,806 commands/s for one Ratdis owner, 5,898,973 for two sharing a core and 11,773,816 for two on separate cores. The separate-core result was **1.996×** the colocated rate. The two clients shared the server cores' SMT siblings. This measures a balanced two-shard workload on one host with pre-routed requests. It provides no estimate for a hot shard or a network round trip to storage voters.

## Redis comparison environment

* [Server source](https://github.com/mikolalysenko/ratdis/tree/e221e9d1b4d382cf323534ee2289d342e478be9f), [public proof build](https://github.com/mikolalysenko/ratdis/actions/runs/50407347757), [benchmark driver](https://github.com/mikolalysenko/ratdis/blob/fa288973233259fefaa39a4b95ceee3aad391437/bench/compare.py). The Rattle build used the upstream Bazel rules with O3 and whole-program optimization. Binary SHA-256 was `d2c5ffb28d64a17121dbf6c794d1c4508db315fbe94310edf9761205bfe4f04a`.
* [Redis 8.12.2](https://github.com/redis/redis/releases/tag/8.12.2) built from the pinned source archive with jemalloc 5.3.0 and the release defaults. Binary SHA-256 was `2eb5f64d200b0e27148d8abb1533827e82f2231f2ec4d76e55a0e26e92c77db1`.
* Intel Core i5-12600H, x86-64 Linux 7.0.14-8-pve, Python 3.13.5. One server at a time on logical CPU 13 and client on 14, on separate cores. The processes ran at the same reduced scheduling priority in a private network namespace on a shared host. CPU affinity fixes placement but does not reserve the machine. Rates include network and client costs.
