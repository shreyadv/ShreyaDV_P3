"""Compile a validated rule set into an immutable, indexed snapshot.

Pricing never reads rules from the database: each replica keeps compiled
snapshots in memory, keyed by version. A quote grabs ONE snapshot reference
at the start, so it can never mix rules from two versions.

The index maps sku -> rules and category -> rules, so a cart only evaluates
rules that can touch at least one of its lines (500 rules in the set, usually
a handful per cart).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field

from .rules import Bundle, BuyXGetY, FixedOff, OrderThreshold, PercentOff, RuleSetDoc, Target


def _targets(rule) -> list[Target]:
    if isinstance(rule, (PercentOff, FixedOff)):
        return [rule.target]
    if isinstance(rule, BuyXGetY):
        return [rule.buy, rule.get]
    if isinstance(rule, Bundle):
        return [c.target for c in rule.components]
    return []


def rule_sort_key(rule) -> tuple:
    """Canonical order everywhere: higher priority first, then lower id."""
    return (-rule.priority, rule.id)


@dataclass(frozen=True)
class CompiledRuleSet:
    version: int
    checksum: str
    rules: dict[str, object]
    order_rules: tuple  # sorted by rule_sort_key
    by_sku: dict[str, tuple[str, ...]] = field(default_factory=dict)
    by_category: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def candidate_item_rules(self, lines) -> list:
        ids: set[str] = set()
        for line in lines:
            ids.update(self.by_sku.get(line.sku, ()))
            ids.update(self.by_category.get(line.category, ()))
        # sort -> never depend on set iteration order (hash seed differs per process)
        return sorted((self.rules[i] for i in ids), key=rule_sort_key)


def ruleset_checksum(doc: RuleSetDoc) -> str:
    canonical = json.dumps(doc.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def compile_ruleset(version: int, doc: RuleSetDoc) -> CompiledRuleSet:
    by_sku: dict[str, set[str]] = {}
    by_cat: dict[str, set[str]] = {}
    order_rules = []
    for rule in doc.rules:
        if isinstance(rule, OrderThreshold):
            order_rules.append(rule)
            continue
        for t in _targets(rule):
            for s in t.skus:
                by_sku.setdefault(s, set()).add(rule.id)
            for c in t.categories:
                by_cat.setdefault(c, set()).add(rule.id)
    return CompiledRuleSet(
        version=version,
        checksum=ruleset_checksum(doc),
        rules={r.id: r for r in doc.rules},
        order_rules=tuple(sorted(order_rules, key=rule_sort_key)),
        by_sku={k: tuple(sorted(v)) for k, v in by_sku.items()},
        by_category={k: tuple(sorted(v)) for k, v in by_cat.items()},
    )
