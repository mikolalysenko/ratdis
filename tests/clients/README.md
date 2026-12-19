# Client checks

Run Redis clients with their standard startup handshakes, with a standalone server and with two and three owners using `CLUSTER SLOTS`. The test writes expiring strings across all ranges and checks retrieval, conditional SET with old-value replies and retained TTLs, byte lengths, deletion, GETDEL and misses. It uses nontransactional pipelines or overlapping calls. Each client also decodes a full 16,384-row map through one connection and verifies every node ID, endpoint and range. These tests exercise this particular subset, with no claims about unrelated Redis commands.

| Client | Version | Protocol |
| --- | --- | --- |
| redis-py | 8.2.1 | 2 and 3 |
| node-redis | 6.4.0 | 2 and 3 |
| ioredis | 6.2.0 | default |
| go-redis | 9.24.1 | 2 and 3 |

From the repository root with a checked build, Linux, Python 3.12+, Node 22+ and Go with toolchain selection enabled, use a disposable environment.

```sh
mkdir -p build
python3 -m venv build/clients
build/clients/bin/python -m pip install --only-binary=:all: --require-hashes --no-deps -r tests/clients/requirements.txt
npm ci --prefix tests/clients --ignore-scripts --no-audit --no-fund
export RATDIS_GO_CHECK="$PWD/build/client-go"
GOTOOLCHAIN=go1.27.5 go -C tests/clients build -mod=readonly -o "$RATDIS_GO_CHECK" .
build/clients/bin/python -B tests/clients/check.py redis-py node go
```

Use `RATDIS` to select a particular executable. Select individual libraries by passing fewer names. For example, `check.py redis-py` only needs the Python dependency. `node` runs both JavaScript clients.
