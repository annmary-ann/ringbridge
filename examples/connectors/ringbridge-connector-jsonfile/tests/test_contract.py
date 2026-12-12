"""The SDK's contract suite, run against this connector: all a connector author needs to write."""

from pathlib import Path

import pytest
from ringbridge_connector_jsonfile import JSONFILE

from ringbridge_connectors.testing import CRMContract, MessagingContract
from ringbridge_core.connectors import ConnectorContext, CRMProvider, MessagingProvider, Registry
from ringbridge_core.spec.models import ConnectorRef


def build(kind: str, path: Path) -> object:
    ref = ConnectorRef(provider="jsonfile", options={"path": str(path)})
    return Registry([JSONFILE]).build(kind, ref, ConnectorContext())  # type: ignore[arg-type]


class TestCRM(CRMContract):
    @pytest.fixture
    def crm(self, tmp_path: Path) -> CRMProvider:
        crm = build("crm", tmp_path / "contacts.json")
        assert isinstance(crm, CRMProvider)
        return crm


class TestOutbox(MessagingContract):
    @pytest.fixture
    def messaging(self, tmp_path: Path) -> MessagingProvider:
        outbox = build("messaging", tmp_path / "outbox.jsonl")
        assert isinstance(outbox, MessagingProvider)
        return outbox


def test_it_is_discovered_once_installed() -> None:
    assert "jsonfile" in Registry.discover().ids("crm")


def test_path_is_required() -> None:
    problems = Registry([JSONFILE]).problems("crm", ConnectorRef(provider="jsonfile"))
    assert "'path' is a required property" in problems[0]
