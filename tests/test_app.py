import shutil

import pytest
from streamlit.testing.v1 import AppTest

from ap.config import ROOT
from ap.engine import Engine

APP = str(ROOT / "app.py")


@pytest.fixture
def app_root(tmp_path, monkeypatch):
    """The app works on a scratch copy, so running it never changes the project."""
    root = tmp_path / "project"
    shutil.copytree(ROOT / "data", root / "data")
    shutil.copytree(ROOT / "config", root / "config")
    monkeypatch.setenv("AP_ROOT", str(root))
    return root


def fresh_app() -> AppTest:
    at = AppTest.from_file(APP, default_timeout=300)
    at.run()
    at.slider(key="pause").set_value(0.0)
    at.run()
    return at


def button(at, label):
    return next(b for b in at.button if b.label == label)


def metric(at, label):
    return next(m.value for m in at.metric if m.label == label)


def test_the_app_has_the_four_sections(app_root):
    at = fresh_app()
    assert not at.exception
    assert [t.label for t in at.tabs] == ["Upload", "Processing", "Decisions", "Audit history"]


def test_the_demo_batch_is_read_and_decided(app_root):
    at = fresh_app()
    button(at, "Load the five-invoice demo").click().run()
    button(at, "Run decisions").click().run()
    assert not at.exception
    assert metric(at, "Approved") == "3"
    assert metric(at, "Held") == "1"


def test_a_clerk_cannot_approve_a_missing_po_but_can_confirm_it(app_root):
    at = fresh_app()
    button(at, "Load the five-invoice demo").click().run()
    button(at, "Run decisions").click().run()
    approve = next(b for b in at.button if b.label == "Approve exception")
    assert approve.disabled                                  # a missing PO must be confirmed, not waved through

    held = next(i for i in Engine(root=app_root).items() if i.status == "hold")
    at.text_area(key=f"po-reason-{held.id}").input("Requester confirmed PO-2026-0446 by email.")
    next(b for b in at.button if b.label == "Confirm PO").click().run()
    assert not at.exception
    assert metric(at, "Approved") == "4"
    assert Engine(root=app_root).verify_audit()[0]
