"""The search must find the true optimum. Hypothesis generates thousands of
small random rule sets + carts (every rule kind, exclusivity groups, caps,
overlapping buy/get sets, order rules) and the engine total must equal the
brute-force total. Shrinking gives a minimal counter-example if it ever fails."""
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from app.pricing.compiler import compile_ruleset
from app.pricing.engine import CartLine, PricingContext, price_cart
from app.pricing.rules import parse_ruleset
from tests.invariants import assert_result_invariants
from tests.reference import brute_force_total

SKUS = ["s0", "s1", "s2", "s3"]
CATS = ["c0", "c1"]
PRICES = [100, 250, 400, 999, 1000, 2000]

target = st.one_of(
    st.builds(lambda s: {"skus": s}, st.lists(st.sampled_from(SKUS), min_size=1, max_size=3, unique=True)),
    st.builds(lambda c: {"categories": [c]}, st.sampled_from(CATS)),
)
common = st.fixed_dictionaries(
    {
        "priority": st.integers(0, 3),
        "exclusivity_group": st.sampled_from([None, "g1", "g2"]),
        "max_applications": st.sampled_from([None, None, 1, 2]),
    }
)


def _assemble(rid, common_fields, body):
    rule = {"id": rid, **{k: v for k, v in common_fields.items() if v is not None}, **body}
    if rule.get("stackable"):  # stackable rules carry no group / cap by definition
        rule.pop("exclusivity_group", None)
        rule.pop("max_applications", None)
    return rule


def rule_strategy(i):
    rid = f"r{i}"
    item = st.one_of(
        st.builds(lambda t, p: {"kind": "percent_off", "target": t, "percent": p}, target, st.sampled_from([10, 25, 40, 50, 100])),
        st.builds(lambda t, p: {"kind": "percent_off", "target": t, "percent": p, "stackable": True},
                  target, st.sampled_from([5, 10, 12.5, 33])),
        st.builds(lambda t, a: {"kind": "fixed_off", "target": t, "amount": a}, target, st.sampled_from([50, 150, 500])),
        st.builds(
            lambda b, g, x, y: {"kind": "buy_x_get_y", "buy": b, "get": g, "buy_qty": x, "get_qty": y},
            target, target, st.integers(1, 2), st.integers(1, 2),
        ),
        st.builds(
            lambda t1, t2, p: {"kind": "bundle", "components": [{"target": t1, "qty": 1}, {"target": t2, "qty": 1}], "bundle_price": p},
            target, target, st.sampled_from([300, 900, 1500]),
        ),
        st.builds(
            lambda m, on, d: {"kind": "order_threshold", "min_subtotal": m, "threshold_on": on, **d},
            st.sampled_from([0, 1000, 2500, 3000, 4000]),
            st.sampled_from(["gross", "net"]),
            st.one_of(st.builds(lambda p: {"percent": p}, st.sampled_from([5, 10])), st.builds(lambda a: {"amount": a}, st.sampled_from([100, 700]))),
        ),
    )
    return st.builds(lambda c, body: _assemble(rid, c, body), common, item)


rulesets = st.integers(1, 5).flatmap(lambda n: st.tuples(*[rule_strategy(i) for i in range(n)])).map(lambda rs: {"rules": list(rs)})
carts = st.lists(
    st.builds(lambda s, p, q: (s, p, q), st.sampled_from(SKUS), st.sampled_from(PRICES), st.integers(1, 2)),
    min_size=1, max_size=4,
).filter(lambda ls: sum(q for _, _, q in ls) <= 6)


def to_lines(raw):
    return [
        {"line_id": f"l{i}", "sku": s, "category": CATS[SKUS.index(s) % 2], "unit_price": p, "qty": q}
        for i, (s, p, q) in enumerate(raw)
    ]


@settings(max_examples=1000, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(rulesets, carts)
def test_engine_matches_bruteforce(rules, raw):
    lines = to_lines(raw)
    snap = compile_ruleset(1, parse_ruleset(rules))
    res = price_cart(snap, [CartLine(**l) for l in lines], PricingContext())
    assert res["trace"]["search"]["exact"]
    assert res["total"] == brute_force_total(rules, lines)
    assert_result_invariants(res, lines)


@settings(max_examples=300, deadline=None)
@given(rulesets, carts)
def test_never_worse_than_greedy(rules, raw):
    lines = to_lines(raw)
    snap = compile_ruleset(1, parse_ruleset(rules))
    s = price_cart(snap, [CartLine(**l) for l in lines], PricingContext())["trace"]["search"]
    assert s["item_value"] >= s["greedy_item_value"]


@settings(max_examples=300, deadline=None)
@given(rulesets, carts, st.data())
def test_rule_order_in_json_does_not_change_the_outcome(rules, raw, data):
    """Tie-breaking must depend only on priority and rule id, never on where a
    rule sits in the published JSON (or on set/dict iteration order)."""
    lines = to_lines(raw)
    shuffled = {"rules": data.draw(st.permutations(rules["rules"]))}

    def price(rs):
        snap = compile_ruleset(1, parse_ruleset(rs))
        res = price_cart(snap, [CartLine(**l) for l in lines], PricingContext())
        res.pop("ruleset_checksum")  # differs legitimately: the document differs
        return res

    assert price(shuffled) == price(rules)
