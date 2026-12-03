"""Tests for glfailover. The signing lease uses a real temp file; the nodes are
in-memory mocks whose health we toggle. The core assertion in every cutover test
is the safety invariant: never two active signers at once."""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from glfailover import (DEGRADED, DOWN, HEALTHY, Failover, Health, MockController,
                        SigningLease, assess)

HEALTHY_H = Health(state=HEALTHY, synced=True)
DOWN_H = Health(state=DOWN, synced=False, reasons=["ops /health unreachable"])
BANNED_H = Health(state=DOWN, synced=True, banned=True, reasons=["operator banned"])
BEHIND_H = Health(state=DEGRADED, synced=False, blocks_behind=5000, reasons=["blocks_behind"])


@pytest.fixture
def lease(tmp_path):
    return SigningLease(str(tmp_path / "signing.lease"))


def make(active_h=HEALTHY_H, standby_h=HEALTHY_H, lease=None):
    a = MockController("active", active_h, running=True)
    s = MockController("standby", standby_h, running=False)
    lease.acquire("active")  # active starts as the signer
    return Failover(a, s, lease), a, s


# ---- health assessment from captured node output ---------------------------

def test_assess_healthy():
    h = assess({"conditions": {"chain.rpc": {"state": "healthy"},
                               "chain.sync": {"state": "healthy"},
                               "chain.websocket": {"state": "healthy"}}},
               'genlayer_node_blocks_behind{network="clarke"} 0\n')
    assert h.state == HEALTHY and h.synced and h.can_be_active


def test_assess_banned_is_down_and_unpromotable():
    h = assess({"conditions": {"chain.rpc": {"state": "healthy"},
                               "chain.sync": {"state": "healthy"}}},
               'genlayer_node_operator_condition_occurrences_total{reason="validator_banned"} 3\n')
    assert h.banned and h.state == DOWN and not h.can_be_active


def test_assess_behind_is_degraded():
    h = assess({"conditions": {"chain.rpc": {"state": "healthy"},
                               "chain.sync": {"state": "healthy"},
                               "chain.websocket": {"state": "healthy"}}},
               'genlayer_node_blocks_behind{network="clarke"} 5000\n')
    assert h.state == DEGRADED and not h.synced and not h.can_be_active


# ---- cutover keeps a single active -----------------------------------------

def test_failover_promotes_standby_and_keeps_single_active(lease):
    fo, a, s = make(active_h=DOWN_H, lease=lease)
    assert fo.single_active()
    r = fo.failover(reason="test")
    assert r["action"] == "failover"
    assert s.is_running() and not a.is_running()
    assert lease.holder()["holder"] == "standby"
    assert fo.single_active()


def test_failover_is_idempotent(lease):
    fo, a, s = make(active_h=DOWN_H, lease=lease)
    fo.failover()
    r2 = fo.failover()
    assert r2["action"] == "noop"
    assert fo.single_active()


def test_failover_refuses_unpromotable_standby(lease):
    fo, a, s = make(active_h=DOWN_H, standby_h=BEHIND_H, lease=lease)
    with pytest.raises(RuntimeError, match="not promotable"):
        fo.failover()
    # safety: nothing changed, active still the only lease holder
    assert lease.holder()["holder"] == "active"


# ---- split-brain prevention -------------------------------------------------

def test_split_brain_prevented_promote_blocked_while_active_runs(lease):
    fo, a, s = make(lease=lease)            # active healthy + running + holds lease
    # try to promote the standby WITHOUT fencing the active first
    with pytest.raises(RuntimeError, match="fence it first"):
        fo._promote(s)
    assert fo.single_active()
    # two controllers can never both hold the lease
    assert lease.acquire("standby") is False


def test_old_active_returning_does_not_double_sign(lease):
    fo, a, s = make(active_h=DOWN_H, lease=lease)
    fo.failover()                            # standby now active
    a.set_health(HEALTHY_H)                  # old active recovers...
    # it is fenced (stopped) and does not hold the lease; reconcile keeps it so
    r = fo.reconcile()
    assert r["action"] == "steady"
    assert not a.is_running()
    assert lease.holder()["holder"] == "standby"
    assert fo.single_active()


# ---- reconcile loop ---------------------------------------------------------

def test_reconcile_fails_over_when_holder_unhealthy(lease):
    fo, a, s = make(lease=lease)
    a.set_health(DOWN_H)                     # the lease holder goes down
    r = fo.reconcile()
    assert r["action"] == "failover"
    assert lease.holder()["holder"] == "standby" and s.is_running()
    assert fo.single_active()


def test_reconcile_holds_when_no_promotable_standby(lease):
    fo, a, s = make(active_h=DOWN_H, standby_h=DOWN_H, lease=lease)
    r = fo.reconcile()
    assert r["action"] == "hold"             # nobody healthy: do NOT thrash
    assert fo.single_active()


def test_lease_epoch_increments_on_handoff(lease):
    fo, a, s = make(active_h=DOWN_H, lease=lease)
    assert lease.holder()["epoch"] == 1
    fo.failover()
    assert lease.holder()["epoch"] == 2      # every hand-off is visible
