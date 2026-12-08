"""End-to-end scenario ledgers and the strategy comparison."""

import os

import pytest

from numbering.bench import compare, crash_loss
from numbering.scenarios import SCENARIOS


@pytest.fixture(params=list(SCENARIOS))
def scenario(request):
    return request.param


def test_scenario_runs_and_explains_every_gap(scenario, tmp_path):
    ledger = SCENARIOS[scenario](str(tmp_path / f"{scenario}.log"))
    assert ledger["journal_records"] >= 1
    # Every reported gap has a source string from the known vocabulary.
    known = {"unconfirmed-open", "skipped-at-confirm", "returned-early",
             "expired-unclaimed", "late-return-after-expiry",
             "lost-attempt-abandoned", "reservation-jump"}
    for gap in ledger["gaps"]:
        assert gap["source"] in known
        assert gap["source"] in gap["causes"]
    m = ledger["metrics"]
    assert m["issued"] == m["confirmed"] + m["gaps"]
    assert m["cursor"] == m["issued"] + m["skipped"]


def test_scenario_ledgers_are_replay_stable(tmp_path):
    """The same script twice yields the same ledger."""
    a = SCENARIOS["late-return"](str(tmp_path / "a.log"))
    b = SCENARIOS["late-return"](str(tmp_path / "b.log"))
    assert a["metrics"] == b["metrics"]
    assert a["gaps"] == b["gaps"]


# -- throughput & loss comparison -----------------------------------------
def test_batch_writes_far_fewer_records_than_item():
    result = compare(n=200, crash_points=())
    by = {r["strategy"]: r for r in result["throughput"]}
    assert by["batch"]["records"] == 2
    assert by["item"]["records"] == 2 * 200
    assert by["batch"]["confirmed"] == 200
    assert by["item"]["confirmed"] == 200


def test_loss_range_batch_is_wide_item_is_one():
    batch = crash_loss(os.path.join("/tmp", "nb-batch.log"), "batch", 100, 50)
    item = crash_loss(os.path.join("/tmp", "nb-item.log"), "item", 100, 50)
    assert batch["lost"] == 50 and batch["lost_ratio"] == 0.5
    assert item["lost"] == 1
    assert batch["sources"] == ["lost-attempt-abandoned"]


def test_batch_loss_shrinks_as_confirmation_progresses():
    losses = []
    for progress in (0, 30, 70, 99):
        row = crash_loss(os.path.join("/tmp", f"nbp-{progress}.log"),
                         "batch", 100, progress)
        losses.append(row["lost"])
    assert losses == [100, 70, 30, 1]


def test_item_loss_is_constant_regardless_of_progress():
    losses = []
    for progress in (0, 30, 70, 99):
        row = crash_loss(os.path.join("/tmp", f"nbi-{progress}.log"),
                         "item", 100, progress)
        losses.append(row["lost"])
    assert losses == [1, 1, 1, 1]
