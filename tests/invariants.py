"""Money invariants every priced result must satisfy. Shared by tests and harness."""


def assert_result_invariants(res: dict, lines: list[dict]) -> None:
    gross = sum(l["unit_price"] * l["qty"] for l in lines)
    assert res["gross"] == gross
    assert res["total"] == gross - res["total_discount"]
    assert res["total_discount"] == res["item_discount"] + res["order_discount"]
    assert sum(l["item_discount"] for l in res["lines"]) == res["item_discount"]
    assert sum(l["order_discount"] for l in res["lines"]) == res["order_discount"]
    for l in res["lines"]:
        assert l["net"] == l["gross"] - l["item_discount"] - l["order_discount"]
        assert l["net"] >= 0
        assert sum(l["discounts"].values()) == l["item_discount"] + l["order_discount"]
    applied = res["trace"]["applied"]
    # every unit used by at most one NON-stackable item promotion
    units = [u for a in applied if not a.get("stackable") for u in a.get("units", [])]
    assert len(units) == len(set(units))
    assert sum(a["saving"] for a in applied) == res["total_discount"]
    # every order-level allocation sums exactly to its saving
    for a in applied:
        if "lines" in a:
            assert sum(a["lines"].values()) == a["saving"]
    assert res["trace"]["version"] == res["version"]
