"""
Entity context filtering for LLM extraction prompt injection.

Controls token consumption by selecting only relevant entities from the knowledge base.
Uses Aho-Corasick automaton for efficient longest-match entity detection.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import ahocorasick

if TYPE_CHECKING:
    from src.entities import Entity
    from src.knowledge_base import RawDocument


@dataclass
class EntityContext:
    """Entity context injected into LLM extraction prompt."""

    canonical_name: str
    entity_type: str
    identifiers: dict[str, str] = field(default_factory=dict)
    aliases: list[str] = field(default_factory=list)


def _build_automaton(
    all_entities: dict[str, "Entity"],
) -> tuple[ahocorasick.Automaton, dict[str, str]]:
    """Build Aho-Corasick automaton from entity names/aliases.

    When multiple entities share a name/alias, listed master entities
    (``secid is not None``) take precedence so subsidiaries cannot overwrite
    listed parent prompts.
    """
    automaton = ahocorasick.Automaton()
    name_to_entity_id: dict[str, str] = {}

    def _register(key: str, entity_id: str, entity: "Entity", *, overwrite: bool) -> None:
        existing_id = name_to_entity_id.get(key)
        if existing_id is not None:
            existing = all_entities.get(existing_id)
            existing_listed = existing is not None and existing.secid is not None
            new_listed = entity.secid is not None
            if existing_listed and not new_listed:
                return
            if not overwrite and not (new_listed and not existing_listed):
                return
        name_to_entity_id[key] = entity_id
        automaton.add_word(key, key)

    for entity_id, entity in all_entities.items():
        if entity.canonical_name:
            _register(entity.canonical_name.lower(), entity_id, entity, overwrite=True)
        if entity.short_name:
            _register(entity.short_name.lower(), entity_id, entity, overwrite=True)

        for alias in entity.aliases:
            if alias:
                _register(alias.lower(), entity_id, entity, overwrite=False)

    automaton.make_automaton()
    return automaton, name_to_entity_id


def filter_relevant_entities(
    document: "RawDocument",
    all_entities: dict[str, "Entity"],
    max_entities: int = 50,
    max_tokens_estimate: int = 2000,
) -> list[EntityContext]:
    """Filter entities relevant to the current document for prompt injection.

    Uses Aho-Corasick automaton for O(text_length) matching with longest-match
    semantics. Separately checks identifiers (tickers, etc.) via substring match.

    Args:
        document: The raw document being processed
        all_entities: All entities from the knowledge base (entity_id -> Entity)
        max_entities: Maximum number of entities to inject
        max_tokens_estimate: Token budget for entity context section

    Returns:
        List of EntityContext objects sorted by relevance
    """
    if not all_entities:
        return []

    text_lower = f"{document.title} {document.content}".lower()

    automaton, name_to_entity_id = _build_automaton(all_entities)

    # Collect matched entity_ids with hit details
    entity_hits: dict[str, list[tuple[int, str]]] = {}  # entity_id → [(length, matched_name)]

    for end_index, matched_name in automaton.iter(text_lower):
        entity_id = name_to_entity_id[matched_name]
        length = len(matched_name)
        entity_hits.setdefault(entity_id, []).append((length, matched_name))

    # Also match identifiers (tickers, etc.) via substring
    for entity in all_entities.values():
        for identifier in entity.identifiers.values():
            if identifier and identifier.lower() in text_lower:
                entity_hits.setdefault(entity.entity_id, []).append(
                    (len(identifier), identifier),
                )

    # Prioritize explicit document.tickers via secid / identifier match
    ticker_matched_ids: set[str] = set()
    if document.tickers:
        from src.entity_master import parse_security_code

        target_secids: set[str] = set()
        target_tickers_lower: set[str] = set()
        for raw_ticker in document.tickers:
            clean_t = raw_ticker.strip()
            if not clean_t:
                continue
            target_tickers_lower.add(clean_t.lower())
            parsed_secid = parse_security_code(clean_t)
            if parsed_secid:
                target_secids.add(parsed_secid)

        for entity in all_entities.values():
            matched = False
            if entity.secid and entity.secid in target_secids:
                matched = True
            else:
                for id_val in entity.identifiers.values():
                    if not id_val:
                        continue
                    if id_val.strip().lower() in target_tickers_lower:
                        matched = True
                        break
                    id_secid = parse_security_code(id_val)
                    if id_secid and id_secid in target_secids:
                        matched = True
                        break
            if matched:
                ticker_matched_ids.add(entity.entity_id)
                entity_hits.setdefault(entity.entity_id, []).append((10, entity.secid or "ticker"))

    # Score entities: ticker direct match gets highest weight, then longest match × hit count
    scored: list[tuple[float, "Entity"]] = []
    for entity_id, hits in entity_hits.items():
        entity = all_entities[entity_id]
        max_len = max(h[0] for h in hits)
        hit_count = len(hits)
        # Canonical name match gets bonus
        canonical_bonus = 2.0 if any(
            h[1] == entity.canonical_name.lower() for h in hits
        ) else 0.0
        ticker_bonus = 1000.0 if entity_id in ticker_matched_ids else 0.0
        score = ticker_bonus + max_len * hit_count + canonical_bonus
        scored.append((score, entity))

    scored.sort(key=lambda x: (-x[0], x[1].canonical_name))
    selected = scored[:max_entities]

    # Token budget control
    result: list[EntityContext] = []
    estimated_tokens = 0

    for score, entity in selected:
        entity_ctx = EntityContext(
            canonical_name=entity.canonical_name,
            entity_type=entity.entity_type or "",
            identifiers=entity.identifiers,
            aliases=entity.aliases[:3],
        )

        entity_tokens = 20 + len(entity_ctx.aliases) * 5
        if estimated_tokens + entity_tokens > max_tokens_estimate:
            break

        estimated_tokens += entity_tokens
        result.append(entity_ctx)

    return result


def build_entity_context_section(entities: list[EntityContext]) -> str:
    """Build the entity context section for the extraction prompt."""
    if not entities:
        return ""

    section = "\n## 已知实体参考\n"
    section += "以下实体已在知识库中存在，抽取时请优先使用标准名称：\n\n"

    for entity in entities:
        identifiers_str = ""
        if entity.identifiers:
            key_id = next(iter(entity.identifiers.values()), "")
            if key_id:
                identifiers_str = f" [{key_id}]"

        section += f"- **{entity.canonical_name}** ({entity.entity_type}){identifiers_str}\n"

        if entity.aliases:
            section += f"  别名: {', '.join(entity.aliases)}\n"

    return section
