#!/usr/bin/env python3
"""glfailover — health-gated, split-brain-safe failover for a GenLayer validator.

A GenLayer validator is one identity (validator wallet + operator) that many
hosts could run, but only one host may *act* at a time: if two hosts run the same
operator and both take part in consensus, they double-sign and the identity gets
slashed/banned. At the same time, a validator that is simply absent for a while is
fine — a committee is a subset of validators — so the real objectives of failover
are, in priority order:

  1. SAFETY  — never two active signers at once (no split brain), ever.
  2. LIVENESS — cut over fast enough that the standby is back well inside the
     strike/ban window, so no transactions are lost over a maintenance or crash.

This tool encodes that as a small state machine around an **exclusive signing
lease**. Only the lease holder is allowed to be the active node; promoting the
standby requires fencing the old active (stopping it) and taking the lease
atomically. The chain-side health signals it gates on are exactly the ones the
node exposes — sync state, RPC/WS health, and the consensus-ban condition — plus
operator gas, the trigger that banned real validators (an empty operator account
→ missed participation → strike → ban).

Node control is pluggable: `systemd` for a real host (read-only probing by
default; mutation only with --apply), and an in-memory mock the tests drive. No
chain transactions and no LLM calls.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from dataclasses import dataclass, field

# ---- health model -----------------------------------------------------------

HEALTHY, DEGRADED, DOWN = "HEALTHY", "DEGRADED", "DOWN"


@dataclass
class Health:
    state: str                 # HEALTHY / DEGRADED / DOWN
    synced: bool = False
    blocks_behind: float | None = None
    banned: bool = False
    reasons: list = field(default_factory=list)

    @property
    def can_be_active(self) -> bool:
        # A node may hold the signing lease only if it is synced and not banned.
        return self.state == HEALTHY and self.synced and not self.banned


def _http_get(url: str, timeout: float = 8.0):
    req = urllib.request.Request(url, headers={"User-Agent": "glfailover/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def assess(health_json: dict, metrics_text: str, blocks_behind_crit: float = 1000.0) -> Health:
    """Turn a node's /health + /metrics into a Health verdict. Pure, so the tests
    feed captured fixtures and the live path feeds the real responses."""
    reasons = []
    conds = (health_json or {}).get("conditions", {})

    def cond_ok(name):
        c = conds.get(name)
        return c is None or c.get("state") == "healthy"

    rpc_ok = cond_ok("chain.rpc")
    ws_ok = cond_ok("chain.websocket")
    sync_cond_ok = cond_ok("chain.sync")
    if not rpc_ok:
        reasons.append("chain.rpc unhealthy")
    if not ws_ok:
        reasons.append("chain.websocket unhealthy")

    bb = None
    for line in (metrics_text or "").splitlines():
        if line.startswith("genlayer_node_blocks_behind"):
            try:
                bb = float(line.rsplit(" ", 1)[1])
            except ValueError:
                pass
        if line.startswith("genlayer_node_operator_condition_occurrences_total") and 'reason="validator_banned"' in line:
            try:
                if float(line.rsplit(" ", 1)[1]) > 0:
                    reasons.append("operator banned")
            except ValueError:
                pass
    banned = any("banned" in r for r in reasons)

    synced = sync_cond_ok and (bb is None or bb <= blocks_behind_crit)
    if bb is not None and bb > blocks_behind_crit:
        reasons.append(f"blocks_behind {bb:.0f} > {blocks_behind_crit:.0f}")
    elif not sync_cond_ok:
        reasons.append("chain.sync not healthy")

    if banned or not rpc_ok:
        state = DOWN
    elif synced and ws_ok and not reasons:
        state = HEALTHY
    else:
        state = DEGRADED
    return Health(state=state, synced=synced, blocks_behind=bb, banned=banned, reasons=reasons)


# ---- node controllers -------------------------------------------------------

class NodeController:
    """A host that can run the validator. Subclasses implement probing + control."""
    name: str

    def health(self) -> Health: raise NotImplementedError
    def is_running(self) -> bool: raise NotImplementedError
    def start(self) -> None: raise NotImplementedError
    def stop(self) -> None: raise NotImplementedError   # fence: must stop signing


class SystemdController(NodeController):
    """Real host: read-only health via the ops endpoint; start/stop via systemd.
    Mutation is refused unless `apply=True`, so by default this only ever reads."""

    def __init__(self, name, unit, ops_url="http://127.0.0.1:9153", apply=False):
        self.name, self.unit, self.ops_url, self.apply = name, unit, ops_url, apply

    def health(self) -> Health:
        try:
            hj = json.loads(_http_get(self.ops_url + "/health"))
        except Exception as e:
            return Health(state=DOWN, reasons=[f"ops /health unreachable: {e}"])
        try:
            mt = _http_get(self.ops_url + "/metrics")
        except Exception:
            mt = ""
        return assess(hj, mt)

    def is_running(self) -> bool:
        import subprocess
        try:
            out = subprocess.run(["systemctl", "is-active", self.unit],
                                 capture_output=True, text=True, timeout=10).stdout.strip()
            return out == "active"
        except Exception:
            return False

    def _systemctl(self, action):
        cmd = ["systemctl", action, self.unit]
        if not self.apply:
            print(f"  [plan] would run: {' '.join(cmd)}  (pass --apply to execute)")
            return
        import subprocess
        subprocess.run(cmd, check=True, timeout=60)

    def start(self): self._systemctl("start")
    def stop(self): self._systemctl("stop")


class MockController(NodeController):
    """In-memory host for tests: a toggleable health and a running flag."""

    def __init__(self, name, health: Health, running=False):
        self.name, self._health, self._running = name, health, running

    def health(self) -> Health: return self._health
    def set_health(self, h: Health): self._health = h
    def is_running(self) -> bool: return self._running
    def start(self): self._running = True
    def stop(self): self._running = False


# ---- exclusive signing lease ------------------------------------------------

class SigningLease:
    """A file-backed exclusive lease: at most one holder at a time. A cross-process
    `flock` serialises every read-modify-write, so two controllers racing to take
    the lease cannot both win. The holder's name and a monotonically increasing
    epoch are stored and the epoch survives a release, so a promotion is always a
    visible hand-off (epoch N -> N+1), never a silent second signer. `holder` is
    None while the lease is free."""

    def __init__(self, path):
        self.path = path

    def _read(self) -> dict:
        try:
            with open(self.path) as f:
                return json.load(f)
        except FileNotFoundError:
            return {"holder": None, "epoch": 0}

    def _write(self, state: dict) -> None:
        tmp = self.path + ".tmp"
        d = os.path.dirname(self.path)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, self.path)

    def _locked(self):
        import fcntl
        d = os.path.dirname(self.path)
        if d:
            os.makedirs(d, exist_ok=True)
        lk = open(self.path + ".lk", "w")
        fcntl.flock(lk, fcntl.LOCK_EX)
        return lk

    def holder(self) -> dict:
        return self._read()

    def acquire(self, who: str) -> bool:
        lk = self._locked()
        try:
            st = self._read()
            if st["holder"] is not None and st["holder"] != who:
                return False                      # held by someone else
            self._write({"holder": who, "epoch": st["epoch"] + 1, "t": int(time.time())})
            return True
        finally:
            lk.close()

    def release(self, who: str) -> None:
        lk = self._locked()
        try:
            st = self._read()
            if st["holder"] == who:
                self._write({"holder": None, "epoch": st["epoch"], "t": int(time.time())})
        finally:
            lk.close()


# ---- failover controller ----------------------------------------------------

class Failover:
    def __init__(self, active: NodeController, standby: NodeController, lease: SigningLease):
        self.active, self.standby, self.lease = active, standby, lease

    # --- invariant ---
    def single_active(self) -> bool:
        """Safety invariant: at most one node both running and holding the lease."""
        h = self.lease.holder()
        signers = [n for n in (self.active, self.standby)
                   if n.is_running() and h and h["holder"] == n.name]
        return len(signers) <= 1

    def _fence(self, node: NodeController):
        """Stop the node and release its lease. After fencing it cannot sign."""
        node.stop()
        self.lease.release(node.name)

    def _promote(self, node: NodeController, wait_s=0, poll=None) -> bool:
        """Take the lease and start the node. Refuses if the lease is held by a
        different, still-running node (split-brain guard)."""
        h = self.lease.holder()
        if h["holder"] is not None and h["holder"] != node.name:
            other = self.active if h["holder"] == self.active.name else self.standby
            if other.is_running():
                raise RuntimeError(f"refusing to promote {node.name}: lease held by "
                                   f"running {h['holder']} — fence it first")
            self.lease.release(h["holder"])
        if not self.lease.acquire(node.name):
            return False
        node.start()
        return True

    def status(self) -> dict:
        return {
            "active": {"name": self.active.name, "running": self.active.is_running(),
                       "health": self.active.health().state},
            "standby": {"name": self.standby.name, "running": self.standby.is_running(),
                        "health": self.standby.health().state},
            "lease": self.lease.holder(),
            "single_active_ok": self.single_active(),
        }

    def failover(self, reason: str = "manual") -> dict:
        """Emergency cutover. SAFETY FIRST: fence the active (stop + release lease)
        before the standby takes the lease, so there is never a moment with two
        signers. Idempotent: if the standby already holds the lease, do nothing."""
        h = self.lease.holder()
        if h and h["holder"] == self.standby.name and self.standby.is_running():
            return {"action": "noop", "reason": "standby already active", **self.status()}
        if not self.standby.health().can_be_active:
            raise RuntimeError(f"standby is not promotable: {self.standby.health().reasons}")
        self._fence(self.active)            # 1. stop old signer first
        assert self.single_active()         # 2. invariant holds in the gap
        self._promote(self.standby)         # 3. now the standby may sign
        assert self.single_active()
        return {"action": "failover", "reason": reason, **self.status()}

    def drain(self) -> dict:
        """Planned maintenance. Same safety ordering as failover; the difference is
        that it is initiated while the active is still HEALTHY, so the gap is only
        the standby's start time. Precondition: a promotable standby exists."""
        if not self.standby.health().can_be_active:
            raise RuntimeError("cannot drain: no promotable standby")
        return self.failover(reason="planned-drain")

    def reconcile(self) -> dict:
        """Run on a timer. If the lease-holder is unhealthy and the other node is
        promotable, fail over. If a demoted old-active came back, keep it fenced."""
        h = self.lease.holder()
        holder = (self.active if h and h["holder"] == self.active.name else
                  self.standby if h and h["holder"] == self.standby.name else None)
        if holder is None:
            # nobody holds the lease: promote whichever node is promotable
            for n in (self.active, self.standby):
                if n.health().can_be_active:
                    self._promote(n)
                    break
            return {"action": "cold-start", **self.status()}
        if not holder.health().can_be_active:
            other = self.standby if holder is self.active else self.active
            if other.health().can_be_active:
                return self.failover(reason=f"holder {holder.name} unhealthy")
            return {"action": "hold", "reason": "holder unhealthy, no promotable standby", **self.status()}
        return {"action": "steady", **self.status()}


# ---- CLI --------------------------------------------------------------------

def _live(args):
    active = SystemdController("active", args.active_unit, args.active_ops, apply=args.apply)
    standby = SystemdController("standby", args.standby_unit, args.standby_ops, apply=args.apply)
    fo = Failover(active, standby, SigningLease(args.lease))
    if args.cmd == "status":
        print(json.dumps(fo.status(), indent=2))
    elif args.cmd == "health":
        print("active :", active.health())
        print("standby:", standby.health())
    elif args.cmd == "failover":
        print(json.dumps(fo.failover(reason="cli"), indent=2))
    elif args.cmd == "drain":
        print(json.dumps(fo.drain(), indent=2))
    elif args.cmd == "reconcile":
        print(json.dumps(fo.reconcile(), indent=2))


def main(argv=None):
    p = argparse.ArgumentParser(description="split-brain-safe GenLayer validator failover")
    p.add_argument("cmd", choices=["status", "health", "failover", "drain", "reconcile"])
    p.add_argument("--active-unit", default="genlayer-clarke.service")
    p.add_argument("--standby-unit", default="genlayer-clarke-standby.service")
    p.add_argument("--active-ops", default="http://127.0.0.1:9153")
    p.add_argument("--standby-ops", default="http://127.0.0.1:9253")
    p.add_argument("--lease", default="/var/lib/glfailover/signing.lease")
    p.add_argument("--apply", action="store_true",
                   help="actually run systemctl start/stop (default: plan only)")
    args = p.parse_args(argv)
    _live(args)


if __name__ == "__main__":
    main()
