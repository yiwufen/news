"""Contract lock tests ensuring contracts/v1/kg-contract.json stays in sync with code."""

from __future__ import annotations

import json
from pathlib import Path

from src.graph.knowledge_retrieval import MAX_HOPS
from src.mcp_server import create_server
from src.paths import PROJECT_ROOT
from src.schemas.enums import UnitType, _RELATION_TYPE_TO_DIRECT_EDGE
from src.schemas.query import IntentType

CONTRACT_PATH = PROJECT_ROOT / "contracts" / "v1" / "kg-contract.json"


def _load_contract() -> dict:
    assert CONTRACT_PATH.exists(), f"Missing contract file: {CONTRACT_PATH}"
    return json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))


def test_event_types_match_unit_type_enum() -> None:
    contract = _load_contract()
    contract_types = contract["event_types"]
    enum_types = [t.value for t in UnitType]

    assert len(contract_types) == len(set(contract_types)), "Duplicate event_types in contract"
    assert set(contract_types) == set(enum_types)
    assert len(contract_types) == 32


def test_intents_match_intent_type_enum() -> None:
    contract = _load_contract()
    contract_intents = contract["intents"]
    enum_intents = [i.value for i in IntentType]

    assert len(contract_intents) == len(set(contract_intents))
    assert set(contract_intents) == set(enum_intents)
    assert len(contract_intents) == 6


def test_direct_edge_types_match_relation_mapping() -> None:
    contract = _load_contract()
    expected_types = {
        mapped[0]
        for mapped in _RELATION_TYPE_TO_DIRECT_EDGE.values()
        if mapped is not None
    }
    assert set(contract["direct_edge_types"]) == expected_types


def test_limits_match_server_constants() -> None:
    contract = _load_contract()
    limits = contract["limits"]

    assert limits["hops_min"] == 1
    assert limits["hops_max"] == MAX_HOPS
    assert limits["top_k_min"] == 1
    assert limits["top_k_max"] == 100
    assert limits["quotes_max_symbols"] == 50
    assert limits["history_max_limit"] == 500


def test_mcp_tools_match_registered_server_tools() -> None:
    contract = _load_contract()
    declared = set(contract["mcp_tools"]["knowledge"]) | set(
        contract["mcp_tools"]["marketdata"]
    )
    server = create_server()
    registered = {tool.name for tool in server._tool_manager.list_tools()}

    assert declared == registered
