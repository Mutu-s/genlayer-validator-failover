# Validator failover runbook

Operational procedures for running a GenLayer validator as an **active + standby**
pair with `glfailover`. The one rule that overrides everything:

> **Never let two hosts run the same operator and take part in consensus at the
> same time.** Double-signing gets the validator slashed/banned. Being briefly
> absent does not — a committee is a subset of validators — so always choose
> "stop the old signer" over "keep signing through the change".

`glfailover` enforces this with an exclusive **signing lease**: only the lease
holder is the active node, and a promotion fences (stops) the old holder and takes
the lease before the new node starts. Every hand-off bumps a lease epoch, so it is
auditable.

## One-time setup

1. Build a **standby** host identical to the active one, with its **own** data dir
   and keystore files, kept synced. Install its node unit as
   `genlayer-clarke-standby.service` but **leave it stopped**.
2. Decide where the lease lives. If both hosts can reach shared storage (NFS, a
   small replicated volume), put the lease there so a single controller on either
   host coordinates both. Otherwise run the controller from a **third** host that
   can reach both nodes' ops ports, and let it own the lease locally.
3. Install the controller: copy `glfailover.py` to `/opt/glfailover/`, create the
   `glfailover` user and `/var/lib/glfailover/`, and enable the timer:
   ```bash
   sudo cp glfailover.py /opt/glfailover/
   sudo cp systemd/glfailover.* /etc/systemd/system/
   sudo systemctl enable --now glfailover.timer
   ```
   The timer runs `reconcile` every 30 s. **Start without `--apply`** (edit the
   unit) for a day and read the journal: it logs the plan without touching
   anything. Add `--apply` only once the plan looks right.

## Check status (read-only, safe any time)

```bash
glfailover status      # both nodes, lease holder, single-active invariant
glfailover health      # the health verdict for each node
```

`single_active_ok: true` must always hold. If it is ever false, **stop one node by
hand immediately** — that is the dangerous state.

## Planned maintenance (drain the active)

To patch or reboot the active host with no lost transactions:

```bash
glfailover drain --apply
```

This fences the active (stops it, releases the lease), confirms the standby is
synced and promotable, then promotes it. The gap is just the standby's start time
— seconds, far inside the strike window. Do your maintenance on the old active;
when done it comes back as the **standby** (it does not reclaim the lease).

If `drain` refuses ("no promotable standby"), the standby is not synced — fix that
first. Never force a drain into an unsynced standby; you would trade a short,
safe absence for a long, failed one.

## Emergency failover (active crashed / degraded)

The timer does this automatically. To force it:

```bash
glfailover failover --apply
```

`reconcile` fails over on its own when the lease holder is unhealthy (down, not
synced, or **operator banned**) and the standby is promotable. If **neither** node
is promotable it holds and alerts rather than thrashing between two bad nodes.

## Failback

There is deliberately no automatic failback. Once the standby is serving, the
recovered old-active stays a standby until you choose a maintenance window and run
`drain` again in the other direction. Avoiding automatic ping-pong is itself a
safety property.

## What can still go wrong (and the guard)

| Risk | Guard |
|---|---|
| Two nodes sign at once | Exclusive lease + fence-before-promote; `single_active` asserted around every cutover |
| Controller races itself / two controllers | `flock` serialises every lease change; `acquire` is compare-and-set |
| Promote into an unsynced standby | `can_be_active` requires synced + not banned before any promote |
| Flapping between two unhealthy nodes | `reconcile` holds when no node is promotable |
| Silent hand-off | Monotonic lease epoch records every change |

## Scope / honesty

The controller logic and the lease are real and tested (`tests/`, 11 cases,
including split-brain prevention). The two-node cutover is demonstrated against an
in-memory mock pair — this repo does not spin up two full Clarke validators — while
the health gating has been run read-only against a live node. Wiring it to real
systemd units is the setup above; run it in plan mode first.
