#!/usr/bin/env bash
# Apply to the disposable, pinned source checkout before building ratdis.
# This only tightens std's effect bounds. Rattle checks the extra clauses
# against the original function bodies. No compiler or runtime changes.
set -euo pipefail
file=${1:?pass the Rattle source checkout}/rattle/library/std/specs/Allows.antt
before=0ca956dcc107cd7ee2439e822a7235760a8ad818133196f23057b56f85663fbd
after=ff87123cafef14934a12e7ea695756c15ef49f733b024365ac008b65d2dd8b62
check() { printf '%s  %s\n' "$1" "$file" | sha256sum --check --status -; }
if check "$after"; then exit 0; fi
check "$before" || { echo 'Unexpected standard library allowances' >&2; exit 1; }
sed -i '/^  ("thread::current"/i\  ("signal", allocations),\n  ("signal::impl-Signals::new", calls_named [ "close", "signalfd4", "rt_sigprocmask_block" ]),\n  ("signal::impl-Signals::wait", calls_named [ "read" ]),\n  ("signal::impl-Signals::close", calls_named [ "close" ]),\n  ("signal::impl-Drop-for-Signals", calls_named [ "close" ]),\n  ("thread::has_spawned", no_more),' "$file"
check "$after"
