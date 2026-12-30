import shutil

import pytest

from ap.config import ROOT
from cli import main


@pytest.fixture
def cli_root(tmp_path, monkeypatch):
    root = tmp_path / "project"
    shutil.copytree(ROOT / "data", root / "data")
    shutil.copytree(ROOT / "config", root / "config")
    monkeypatch.setenv("AP_ROOT", str(root))
    return root


def test_selftest_matches_every_authored_scenario(capsys):
    assert main(["selftest"]) == 0
    out = capsys.readouterr().out
    assert "15 of 15 scenarios match" in out
    assert "Audit trail intact" in out


def test_batch_then_confirm_then_refuse_from_the_command_line(cli_root, capsys):
    samples = ROOT / "samples"
    assert main(["--actor", "ana", "batch", str(samples / "INV-001_northwind_valid.pdf"),
                 str(samples / "INV-008_cobalt_no_po.pdf")]) == 0
    out = capsys.readouterr().out
    assert "Approved 1, held 1" in out

    from ap.engine import Engine
    held = next(i for i in Engine(root=cli_root).items() if i.status == "hold")
    assert main(["--actor", "ana", "review", held.id, "confirm_po", "--role", "ap_clerk",
                 "--reason", "Requester confirmed by email.", "--value", "PO-2026-0446"]) == 0
    # The invoice is now posted, so a further review must be refused with a non-zero exit.
    assert main(["--actor", "ana", "review", held.id, "reject", "--role", "ap_clerk",
                 "--reason", "Changed my mind."]) == 1


def test_audit_command_reports_an_intact_chain(cli_root, capsys):
    main(["--actor", "ana", "batch", str(ROOT / "samples" / "INV-001_northwind_valid.pdf")])
    capsys.readouterr()
    assert main(["audit"]) == 0
    assert "chain intact" in capsys.readouterr().out
