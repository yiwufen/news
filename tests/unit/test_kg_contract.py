"""Contract lock tests ensuring contracts/v1/kg-contract.json stays in sync with code."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import get_args, get_type_hints

from src.graph.knowledge_retrieval import MAX_HOPS
from src.knowledge_extractor import EXTRACTION_TOOL_SCHEMA
from src.marketdata.models import Quote
from src.marketdata.symbols import (
    US_MARKETS,
    US_SECID_PATTERN,
    canonical_us_secid,
    us_display_symbol,
)
from src.marketdata.us_instruments import DEFAULT_US_INSTRUMENTS
from src.mcp_server import create_server
from src.paths import PROJECT_ROOT
from src.schemas.enums import (
    CORE_ENTITY_ROLES,
    DIRECT_EDGE_TYPES,
    EDGE_NATURES,
    EDGE_ROLES,
    EDGE_SCOPES,
    ENTITY_ROLES,
    EXTRACTION_ENTITY_ROLES,
    EntityRole,
    UnitType,
    _RELATION_TYPE_TO_DIRECT_EDGE,
)
from src.schemas.query import IntentType
from src.sync_api import (
    CURSOR_FORMAT,
    CURSOR_SORT_ORDER,
    ENTITY_SEARCH_LIMIT_DEFAULT,
    ENTITY_SEARCH_LIMIT_MAX,
    ENTITY_SEARCH_LIMIT_MIN,
    ENTITY_SEARCH_OFFSET_MAX,
    ENTITY_SEARCH_QUERY_MAX_LEN,
    EVENTS_LIMIT_DEFAULT,
    EVENTS_LIMIT_MAX,
    EVENTS_LIMIT_MIN,
    FEED_MAX_ENTITY_IDS,
    FEEDBACK_COMMENT_MAX_LEN,
    FEEDBACK_CONTEXT_MAX_BYTES,
    FEEDBACK_EXTERNAL_ID_MAX_LEN,
    FEEDBACK_LABELS,
    FEEDBACK_LIMIT_DEFAULT,
    FEEDBACK_LIMIT_MAX,
    FEEDBACK_LIMIT_MIN,
    FEEDBACK_OFFSET_MAX,
    FEEDBACK_STATUSES,
    RELATION_DIRECTIONS,
    RELATIONS_LIMIT_DEFAULT,
    RELATIONS_LIMIT_MAX,
    RELATIONS_LIMIT_MIN,
    SYNC_API_BASE_PATH,
    SYNC_ENDPOINTS,
    SYNC_ERROR_CODES,
    create_sync_app,
)

CONTRACT_PATH = PROJECT_ROOT / "contracts" / "v1" / "kg-contract.json"
SYNC_OPENAPI_PATH = PROJECT_ROOT / "contracts" / "v1" / "sync-openapi.json"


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


def test_edge_enums_match_code_constants() -> None:
    contract = _load_contract()
    assert tuple(contract["edge_roles"]) == EDGE_ROLES
    assert tuple(contract["edge_scopes"]) == EDGE_SCOPES
    assert tuple(contract["edge_natures"]) == EDGE_NATURES
    assert tuple(contract["direct_edge_types"]) == DIRECT_EDGE_TYPES
    assert contract["limits"]["query_max_length"] == 500


def test_entity_roles_match_code_constants_and_extraction_schema() -> None:
    contract = _load_contract()
    assert contract["schema_version"] == "1.4.0"  # news#37：新增 marketdata 节点
    assert tuple(contract["entity_roles"]) == ENTITY_ROLES
    assert tuple(contract["entity_roles"]) == tuple(r.value for r in EntityRole)
    assert len(contract["entity_roles"]) == 7
    assert tuple(contract["core_entity_roles"]) == CORE_ENTITY_ROLES
    assert len(contract["core_entity_roles"]) == 5
    assert tuple(contract["extraction_entity_roles"]) == EXTRACTION_ENTITY_ROLES
    assert "unknown" not in contract["extraction_entity_roles"]

    ku_item_schema = EXTRACTION_TOOL_SCHEMA["input_schema"]["properties"]["knowledge_units"]["items"]
    role_prop = ku_item_schema["$defs"]["EntityRef"]["properties"]["role"]
    assert role_prop["enum"] == contract["extraction_entity_roles"]
    assert "unknown" not in role_prop["enum"]
    assert "role" in ku_item_schema["$defs"]["EntityRef"]["required"]


def test_sync_api_contract_matches_constants() -> None:
    contract = _load_contract()
    sync = contract["sync_api"]
    assert sync["base_path"] == SYNC_API_BASE_PATH
    assert sync["endpoints"] == SYNC_ENDPOINTS
    assert sync["cursor_format"] == CURSOR_FORMAT
    assert tuple(sync["cursor_sort_order"]) == CURSOR_SORT_ORDER
    assert tuple(sync["relation_directions"]) == RELATION_DIRECTIONS
    assert tuple(sync["feedback_labels"]) == FEEDBACK_LABELS
    assert tuple(sync["feedback_statuses"]) == FEEDBACK_STATUSES
    assert tuple(sync["error_codes"]) == SYNC_ERROR_CODES
    assert sync["limits"] == {
        "events_limit_min": EVENTS_LIMIT_MIN,
        "events_limit_default": EVENTS_LIMIT_DEFAULT,
        "events_limit_max": EVENTS_LIMIT_MAX,
        "feed_max_entity_ids": FEED_MAX_ENTITY_IDS,
        "relations_limit_min": RELATIONS_LIMIT_MIN,
        "relations_limit_default": RELATIONS_LIMIT_DEFAULT,
        "relations_limit_max": RELATIONS_LIMIT_MAX,
        "entity_search_limit_min": ENTITY_SEARCH_LIMIT_MIN,
        "entity_search_limit_default": ENTITY_SEARCH_LIMIT_DEFAULT,
        "entity_search_limit_max": ENTITY_SEARCH_LIMIT_MAX,
        "entity_search_offset_max": ENTITY_SEARCH_OFFSET_MAX,
        "entity_search_query_max_len": ENTITY_SEARCH_QUERY_MAX_LEN,
        "feedback_limit_min": FEEDBACK_LIMIT_MIN,
        "feedback_limit_default": FEEDBACK_LIMIT_DEFAULT,
        "feedback_limit_max": FEEDBACK_LIMIT_MAX,
        "feedback_offset_max": FEEDBACK_OFFSET_MAX,
        "feedback_comment_max_len": FEEDBACK_COMMENT_MAX_LEN,
        "feedback_context_max_bytes": FEEDBACK_CONTEXT_MAX_BYTES,
        "feedback_external_id_max_len": FEEDBACK_EXTERNAL_ID_MAX_LEN,
    }


def test_marketdata_contract_matches_code() -> None:
    """news#37：marketdata 节点锁定美股市场白名单、secid 形态、资产类型与 currency 语义。"""
    contract = _load_contract()
    md = contract["marketdata"]
    assert md["us_markets"] == sorted(US_MARKETS)
    assert md["us_secid_pattern"] == US_SECID_PATTERN
    assert re.compile(md["us_secid_pattern"]).match("106.BRK_B")
    assert not re.compile(md["us_secid_pattern"]).match("106.BRK.B")  # 展示形态不是规范 secid
    assert not re.compile(md["us_secid_pattern"]).match("116.00700")
    # 资产类型与种子一致：只有 stock / etf
    assert sorted(md["us_asset_types"]) == sorted({i.asset_type for i in DEFAULT_US_INSTRUMENTS})
    assert set(md["us_asset_types"]) == {"stock", "etf"}
    # 种子全部满足白名单与 secid 形态，展示 symbol 可还原
    for inst in DEFAULT_US_INSTRUMENTS:
        assert inst.market in US_MARKETS and canonical_us_secid(inst.secid) == inst.secid
        assert us_display_symbol(inst.secid) == inst.symbol
    currency = md["quote_fields"]["currency"]
    assert currency["enum"] == ["CNY", "HKD", "USD"] and currency["required"] is False
    assert currency["required_for_us"] is True and currency["us_value"] == "USD"
    quote_fields = get_type_hints(Quote)["currency"]  # Literal["CNY","HKD","USD"] | None
    literal_part = get_args(quote_fields)[0]
    assert get_args(literal_part) == ("CNY", "HKD", "USD") and type(None) in get_args(quote_fields)
    assert md["us_history_adjust"] == "qfq" and md["us_history_trade_timezone"] == "America/New_York"


def test_marketdata_quote_runtime_currency_presence() -> None:
    """运行时出参：US 行必带 currency=USD，A/H 行不输出 currency 键。"""
    us_q = Quote(secid="105.NVDA", symbol="NVDA", name="n", price=1.0, change=0.0, change_pct=0.0,
                 open=1.0, high=1.0, low=1.0, pre_close=1.0, volume=1.0, amount=1.0,
                 market_time=datetime(2026, 12, 30, 21, 0, tzinfo=timezone.utc), source="t",
                 currency="USD").to_dict()
    ah_q = Quote(secid="1.600519", symbol="600519", name="n", price=1.0, change=0.0, change_pct=0.0,
                 open=1.0, high=1.0, low=1.0, pre_close=1.0, volume=1.0, amount=1.0,
                 market_time=datetime(2026, 9, 21, 3, 0, tzinfo=timezone(timedelta(hours=8))), source="t").to_dict()
    assert us_q["currency"] == "USD" and "currency" not in ah_q
    assert list(us_q)[:-1] == list(ah_q)  # 其余键完全相同，currency 追加在末尾


def test_sync_openapi_snapshot_matches_live_schema() -> None:
    assert SYNC_OPENAPI_PATH.exists(), f"Missing OpenAPI snapshot: {SYNC_OPENAPI_PATH}"
    snapshot = json.loads(SYNC_OPENAPI_PATH.read_text(encoding="utf-8"))
    live = create_sync_app(ensure_schema=False).openapi()
    assert snapshot == live
