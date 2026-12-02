"""Stage S4 (F6): the integrity rules of the S4 negative-control runner (.github/scripts/encryption_s4_controls.py).

No database and no mutant run here: the runner's own refusals. A replacement that does not occur exactly the declared
number of times is a problem (never silently skipped); every control declares baseline identities of its own selection
with an outcome the oracle accepts and a marker; the work directory must be new or empty, private and outside the
checkout; a run directory is removed only when it is a direct, marked child of the work directory.
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / ".github" / "scripts" / "encryption_s4_controls.py"


def _load():
    spec = importlib.util.spec_from_file_location("encryption_s4_controls", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


controls = _load()


def test_every_control_is_well_formed_and_covers_every_finding():
    assert {spec["finding"] for spec in controls.CONTROLS.values()} == {f"F{n}" for n in range(1, 8)}
    for name, spec in controls.CONTROLS.items():
        postgres, nodes = controls.SELECTIONS[spec["selection"]]
        assert spec["replacements"], name
        for relative, old, new, count in spec["replacements"]:
            assert old and old != new and type(count) is int and count >= 1, name
            assert (REPO / relative).is_file(), name
            # Each replacement matches the checked-in source exactly as declared.
            assert (REPO / relative).read_text(encoding="utf-8").count(old) == count, name
        assert spec["intended"], name
        for node, (outcome, marker) in spec["intended"].items():
            assert node in nodes and outcome in controls.ci.DECLARABLE and marker, name
    # Markers are matched against the failure's own crash text only, never the test's source.
    assert "--tb=line" in controls.PYTEST
    for postgres, nodes in controls.SELECTIONS.values():
        assert len(set(nodes)) == len(nodes) and all("::" in n for n in nodes)


def test_a_replacement_that_does_not_match_exactly_is_a_problem(tmp_path):
    (tmp_path / "f.py").write_text("a = 1\na = 1\n", encoding="utf-8")
    assert controls._apply(tmp_path, [("f.py", "a = 1", "a = 2", 1)]) == ["f.py: replacement expected 1, found 2"]
    assert controls._apply(tmp_path, [("f.py", "b = 1", "b = 2", 1)]) == ["f.py: replacement expected 1, found 0"]
    assert (tmp_path / "f.py").read_text(encoding="utf-8") == "a = 1\na = 1\n"
    assert controls._apply(tmp_path, [("f.py", "a = 1", "a = 2", 2)]) == []
    assert (tmp_path / "f.py").read_text(encoding="utf-8") == "a = 2\na = 2\n"


def test_the_work_directory_must_be_new_or_empty_private_and_outside_the_checkout(tmp_path):
    with pytest.raises(SystemExit):
        controls._prepare_work(REPO / "candidate" / "tests" / "no-such-work-dir-s4")
    assert not (REPO / "candidate" / "tests" / "no-such-work-dir-s4").exists() or pytest.fail("created")
    busy = tmp_path / "busy"
    busy.mkdir()
    (busy / "x").write_text("x")
    with pytest.raises(SystemExit):
        controls._prepare_work(busy)
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    (tmp_path / "elsewhere").mkdir()
    with pytest.raises(SystemExit):
        controls._prepare_work(link)
    fresh = controls._prepare_work(tmp_path / "fresh")
    assert fresh.is_dir() and (os.stat(fresh).st_mode & 0o077) == 0


def test_a_run_directory_is_removed_only_when_it_is_a_marked_child_of_the_work_directory(tmp_path):
    work = controls._prepare_work(tmp_path / "work")
    stranger = work / "stranger"
    stranger.mkdir()
    with pytest.raises(RuntimeError):
        controls._remove_run(work, stranger)                       # no marker
    (stranger / controls.MARKER_FILE).write_text("other-name")
    with pytest.raises(RuntimeError):
        controls._remove_run(work, stranger)                       # marker of another run
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / controls.MARKER_FILE).write_text("outside")
    with pytest.raises(RuntimeError):
        controls._remove_run(work, outside)                        # not a child of the work directory
    linked = work / "linked"
    linked.symlink_to(outside, target_is_directory=True)
    with pytest.raises(RuntimeError):
        controls._remove_run(work, linked)                         # a link, whatever it points to
    assert stranger.is_dir() and outside.is_dir()
    real = work / "real"
    real.mkdir()
    (real / controls.MARKER_FILE).write_text("real")
    controls._remove_run(work, real)
    assert not real.exists()
