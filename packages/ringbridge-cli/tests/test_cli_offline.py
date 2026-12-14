"""CLI commands that need no server: version, help, init, validate, schema."""

from __future__ import annotations

import json
import re
from pathlib import Path

from typer.testing import CliRunner

from ringbridge_cli import __version__
from ringbridge_cli.client import normalize_number
from ringbridge_cli.main import app

REPO = Path(__file__).resolve().parents[3]
EXAMPLE = str(REPO / "examples" / "dental-clinic" / "agent.yaml")
FIXTURES = REPO / "packages" / "ringbridge-core" / "tests" / "fixtures" / "spec"
INVALID = str(FIXTURES / "invalid" / "start-missing.yaml")
WARNING = str(FIXTURES / "warning" / "unreachable-node.yaml")
run = CliRunner().invoke


def test_version_and_help() -> None:
    assert run(app, ["--version"]).output.strip() == f"ringbridge {__version__}"
    out = run(app, []).output
    for command in ("init", "agent", "trunks", "numbers", "call", "calls", "connectors", "sim"):
        assert command in out


def test_validate() -> None:
    ok = run(app, ["agent", "validate", EXAMPLE])
    assert ok.exit_code == 0
    assert "ok" in ok.output
    bad = run(app, ["agent", "validate", INVALID])
    assert bad.exit_code == 1
    assert "start-missing.yaml:" in bad.output
    assert "error: spec.graph.start" in bad.output
    assert run(app, ["agent", "validate", WARNING]).exit_code == 0
    assert run(app, ["agent", "validate", "--strict", WARNING]).exit_code == 1


def test_validate_json() -> None:
    r = run(app, ["agent", "validate", "--json", EXAMPLE, INVALID])
    assert r.exit_code == 1
    out = json.loads(r.output)
    assert [item["ok"] for item in out] == [True, False]
    assert out[1]["issues"][0]["path"] == "spec.graph.start"


def test_schema() -> None:
    schema = json.loads(run(app, ["agent", "schema"]).output)
    assert schema["title"] == "Ringbridge AgentSpec v1alpha1"


def test_init_creates_a_valid_agent(tmp_path: Path) -> None:
    folder = tmp_path / "Asha Front Desk"
    r = run(app, ["init", str(folder), "--business", "Smile Dental"])
    assert r.exit_code == 0, r.output
    assert "agent 'asha-front-desk'" in r.output
    text = (folder / "agent.yaml").read_text(encoding="utf-8")
    assert "name: asha-front-desk" in text
    assert "Smile Dental's AI assistant" in text
    assert run(app, ["agent", "validate", "--strict", str(folder / "agent.yaml")]).exit_code == 0
    again = run(app, ["init", str(folder)])
    assert again.exit_code == 1
    assert "already exists" in again.output


def test_numbers_are_normalised_like_the_server() -> None:
    assert normalize_number("+91 484 200-0123") == "+914842000123"
    assert normalize_number("00914842000123") == "+914842000123"
    assert normalize_number("914842000123") == "+914842000123"


def test_unreachable_server_is_a_clear_error() -> None:
    r = run(app, ["agent", "list", "--server", "http://127.0.0.1:1"])
    assert r.exit_code == 1
    assert "can't reach the control plane at http://127.0.0.1:1" in r.output


def test_connectors_list() -> None:
    out = run(app, ["connectors", "list"])
    assert out.exit_code == 0
    assert "fake" in out.output
    assert "calendar, crm, messaging" in out.output
    listed = json.loads(run(app, ["connectors", "list", "--json"]).output)
    assert {"id": "calcom", "kinds": ["calendar"]}.items() <= listed[0].items()
    fake = next(f for f in listed if f["id"] == "fake")
    assert {"id": "fake", "kinds": ["calendar", "crm", "messaging"]}.items() <= fake.items()


def test_sim_run_refuses_what_it_cannot_use(tmp_path: Path) -> None:
    """Bad inputs fail before any model is called (the suite itself: ringbridge-sim's tests)."""
    missing = run(app, ["sim", "run", EXAMPLE, str(tmp_path / "missing")])
    assert missing.exit_code == 2
    bad = run(app, ["sim", "run", INVALID, str(REPO / "examples" / "dental-clinic" / "scenarios")])
    assert bad.exit_code == 2
    # CI terminals get rich colour codes, which can split an option name
    help_text = re.sub(r"\x1b\[[0-9;]*m", "", run(app, ["sim", "run", "--help"]).output)
    assert "--caller-model" in help_text
    assert "--min-pass-rate" in help_text
