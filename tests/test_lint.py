from app.pricing.lint import lint
from app.pricing.rules import parse_ruleset


def codes(rules):
    return [(w["rule"], w["code"]) for w in lint(parse_ruleset({"rules": rules}))]


def test_clean_ruleset_has_no_warnings():
    assert codes([{"id": "A", "kind": "percent_off", "target": {"skus": ["x"]}, "percent": 10}]) == []


def test_duplicate_and_shadowed_and_free_and_threshold():
    rules = [
        {"id": "A", "kind": "percent_off", "target": {"skus": ["x"]}, "percent": 10, "exclusivity_group": "g"},
        {"id": "B", "kind": "percent_off", "target": {"skus": ["x"]}, "percent": 20, "exclusivity_group": "g"},
        {"id": "C", "kind": "percent_off", "target": {"skus": ["x"]}, "percent": 20, "exclusivity_group": "g"},
        {"id": "F", "kind": "percent_off", "target": {"skus": ["y"]}, "percent": 100},
        {"id": "T", "kind": "order_threshold", "min_subtotal": 500, "amount": 800},
    ]
    assert codes(rules) == [("A", "never_applies"), ("C", "duplicate"), ("F", "unlimited_free"),
                            ("T", "discount_exceeds_threshold")]


def test_different_targets_are_not_shadowed():
    rules = [
        {"id": "A", "kind": "percent_off", "target": {"skus": ["x", "z"]}, "percent": 10, "exclusivity_group": "g"},
        {"id": "B", "kind": "percent_off", "target": {"skus": ["x"]}, "percent": 20, "exclusivity_group": "g"},
    ]
    assert codes(rules) == []
