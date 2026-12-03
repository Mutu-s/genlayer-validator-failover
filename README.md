# glfailover — split-brain-safe failover for a GenLayer validator

A small controller that runs a GenLayer validator as an **active + standby** pair
and fails over on crash or for maintenance **without ever double-signing**.

A GenLayer validator is one identity (validator wallet + operator) that several
hosts *could* run, but only one may take part in consensus at a time: two hosts
signing with the same operator is a slashable, bannable fault. A validator that is
merely *absent* for a short while is fine. So failover has two objectives, in
order:

1. **Safety** — never two active signers at once.
2. **Liveness** — cut over fast enough to stay inside the strike/ban window, so no
   transactions are lost.

`glfailover` encodes this with an exclusive **signing lease**: only the lease
holder is active, and promoting the standby *fences* (stops) the old holder and
takes the lease before the new node starts. Each hand-off bumps a monotonic epoch,
so every change is auditable.

```
glfailover.py          the controller: health model, node controllers, lease, state machine
tests/test_failover.py 11 tests incl. split-brain prevention, idempotency, reconcile
systemd/               glfailover.service + .timer (runs `reconcile` every 30s)
RUNBOOK.md             setup, planned drain, emergency failover, failback, risks
```

## Health gating

The controller promotes/holds based on the exact signals the node exposes at its
ops endpoint — sync state, RPC/WebSocket health, and the **consensus-ban**
condition — plus operator gas, the trigger that banned real validators (empty
operator account → missed participation → strike → ban). A node is promotable only
when it is **synced and not banned**.

## Commands

```bash
glfailover status      # both nodes + lease holder + single-active invariant (read-only)
glfailover health      # health verdict per node (read-only)
glfailover drain       # planned maintenance: fence active, promote synced standby
glfailover failover    # emergency cutover
glfailover reconcile   # one control-loop pass (what the timer runs)
```

Mutation (`start`/`stop` via systemd) happens only with `--apply`; without it the
tool prints the plan, so you can watch it decide before it is allowed to act.

A read-only run against the live 0xHub Clarke node:

```
$ glfailover health
active : Health(state='HEALTHY', synced=True, blocks_behind=2.0, banned=False, reasons=[])
standby: Health(state='DOWN', ... 'ops /health unreachable: Connection refused')   # standby not deployed
$ glfailover status
... "lease": {"holder": null, "epoch": 0}, "single_active_ok": true
```

## Test

```bash
pip install pytest
pytest            # 11 passed
```

The controller logic and lease are real and tested (including the split-brain and
"old active returns" cases). The two-node cutover runs against an in-memory mock
pair — this repo does not start two full Clarke validators — while the health
gating is exercised read-only against a live node. See **RUNBOOK.md** for wiring it
to real systemd units (start in plan mode first).

## License

MIT (see [LICENSE](LICENSE)).
