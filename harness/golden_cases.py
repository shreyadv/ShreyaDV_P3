"""The 40-cart golden pack. Every expected total was worked out by hand
(the arithmetic is in each `why`), NOT produced by running the engine.

`greedy_total` marks the 10 carts where "take the biggest saving first" is
wrong; the harness checks the engine beats it on each.
"""
from __future__ import annotations

_n = 0


def L(sku, price, qty=1, cat=""):
    global _n
    _n += 1
    return {"line_id": f"L{_n}", "sku": sku, "category": cat, "unit_price": price, "qty": qty}


def pct(rid, percent, skus=None, cats=None, **kw):
    return {"id": rid, "kind": "percent_off", "percent": percent,
            "target": {"skus": skus or [], "categories": cats or []}, **kw}


def fixed(rid, amount, skus=None, cats=None, **kw):
    return {"id": rid, "kind": "fixed_off", "amount": amount,
            "target": {"skus": skus or [], "categories": cats or []}, **kw}


def bxgy(rid, x, y, buy, get, **kw):
    return {"id": rid, "kind": "buy_x_get_y", "buy_qty": x, "get_qty": y, "buy": buy, "get": get, **kw}


def bundle(rid, price, comps, **kw):
    return {"id": rid, "kind": "bundle", "bundle_price": price,
            "components": [{"target": t, "qty": q} for t, q in comps], **kw}


def order(rid, min_subtotal, percent=None, amount=None, **kw):
    body = {"percent": percent} if percent is not None else {"amount": amount}
    return {"id": rid, "kind": "order_threshold", "min_subtotal": min_subtotal, **body, **kw}


S = lambda *s: {"skus": list(s)}  # noqa: E731
C = lambda *c: {"categories": list(c)}  # noqa: E731


def case(cid, why, rules, lines, total, customer=None, already_redeemed=(), greedy_total=None, line_order_discounts=None):
    return {"id": cid, "why": why, "rules": rules, "lines": lines, "expected_total": total,
            "customer": customer, "already_redeemed": list(already_redeemed),
            "greedy_total": greedy_total, "line_order_discounts": line_order_discounts}


CASES = [
    # ---------------------------------------------------------------- every rule type
    case("G01", "25% off x: 2x1000 -> 2000-500", [pct("P25", 25, ["x"])], [L("x", 1000, 2)], 1500),
    case("G02", "150 off y: 3x400 -> 1200-450", [fixed("F150", 150, ["y"])], [L("y", 400, 3)], 750),
    case("G03", "fixed 500 off a 300 item is capped at the price", [fixed("F500", 500, ["z"])], [L("z", 300)], 0),
    case("G04", "10% off bakery: 250->25, 550->55", [pct("BAK", 10, cats=["bakery"])],
         [L("a", 250, 1, "bakery"), L("b", 550, 1, "bakery")], 720),
    case("G05", "buy 2 drinks get 1 free, cheapest (water 200) free", [bxgy("B2G1", 2, 1, C("drinks"), C("drinks"))],
         [L("cola", 300, 1, "drinks"), L("juice", 450, 1, "drinks"), L("water", 200, 1, "drinks")], 750),
    case("G06", "buy a burger get fries free", [bxgy("BF", 1, 1, S("burger"), S("fries"))],
         [L("burger", 900), L("fries", 350)], 900),
    case("G07", "meal bundle burger+fries+cola for 1200 (was 1550)",
         [bundle("MEAL", 1200, [(S("burger"), 1), (S("fries"), 1), (S("cola"), 1)])],
         [L("burger", 900), L("fries", 350), L("cola", 300)], 1200),
    case("G08", "spend 2000 get 300 off: 2500 -> 2200", [order("SP", 2000, amount=300)], [L("x", 2500)], 2200),
    case("G09", "10% off order: 1234 -> 123.4 rounds half-up to 123", [order("O10", 0, percent=10)], [L("x", 1234)], 1111),
    case("G10", "threshold 5000 not met by 4999", [order("SP5", 5000, amount=1000)], [L("x", 4999)], 4999),
    case("G11", "3rd visit free coffee: visit 3", [pct("V3", 100, ["coffee"], conditions={"nth_visit": 3})],
         [L("coffee", 350), L("tea", 200)], 200, customer={"visit_number": 3}),
    case("G12", "3rd visit free coffee: visit 2 -> not applied", [pct("V3", 100, ["coffee"], conditions={"nth_visit": 3})],
         [L("coffee", 350), L("tea", 200)], 550, customer={"visit_number": 2}),
    case("G13", "once-per-30-days 200 off: one application per order -> 2000-200",
         [fixed("ONCE", 200, ["x"], limit={"once_per_days": 30})], [L("x", 1000, 2)], 1800, customer={}),
    case("G14", "once-per-30-days already redeemed -> full price",
         [fixed("ONCE", 200, ["x"], limit={"once_per_days": 30})], [L("x", 1000, 2)], 2000,
         customer={}, already_redeemed=["ONCE"]),
    case("G15", "once-per-30-days needs a known customer", [fixed("ONCE", 200, ["x"], limit={"once_per_days": 30})],
         [L("x", 1000, 2)], 2000),
    case("G16", "50% off x, max 2 applications: 5x400 -> 2000-2x200", [pct("HALF", 50, ["x"], max_applications=2)],
         [L("x", 400, 5)], 1600),
    # ---------------------------------------------------------------- exclusivity and stacking
    case("G17", "P 10% vs Q 15% same group -> Q", [pct("P", 10, ["x"], exclusivity_group="g"),
                                                   pct("Q", 15, ["x"], exclusivity_group="g")], [L("x", 2000)], 1700),
    case("G18", "item 10% (400) vs order 500 in one group -> order", [pct("I", 10, ["a"], exclusivity_group="g"),
                                                                      order("O", 0, amount=500, exclusivity_group="g")],
         [L("a", 2000, 2)], 3500),
    case("G19", "P 30% on a (300) vs Q 20% on a and b (400), same group",
         [pct("P", 30, ["a"], exclusivity_group="g"), pct("Q", 20, ["a", "b"], exclusivity_group="g")],
         [L("a", 1000), L("b", 1000)], 1600, greedy_total=1700),
    case("G20", "item 10% (200) then order 10% of 1800 (180)", [pct("I", 10, ["x"]), order("O", 0, percent=10)],
         [L("x", 1000, 2)], 1620),
    case("G21", "two order rules stack in priority order: 3000-500=2500, then 10% -> 2250",
         [order("A", 0, amount=500, priority=5), order("B", 0, percent=10, priority=1)], [L("x", 3000)], 2250),
    case("G22", "two order rules in one group: 500 vs 20% (600) -> 20%",
         [order("A", 0, amount=500, exclusivity_group="o"), order("B", 0, percent=20, exclusivity_group="o")],
         [L("x", 3000)], 2400),
    # ---------------------------------------------------------------- greedy is wrong
    case("G23", "problem statement: 40% off shirts beats buy-2-shirts-get-cap", [
        bxgy("X", 2, 1, C("shirts"), S("cap")), pct("Y", 40, cats=["shirts"])],
        [L("shirt", 2000, 2, "shirts"), L("cap", 1000, 1, "hats")], 3400, greedy_total=4000),
    case("G24", "3 shirts: Y on all three (2400) beats X (1000) + Y on one (800)", [
        bxgy("X", 2, 1, C("shirts"), S("cap")), pct("Y", 40, cats=["shirts"])],
        [L("shirt", 2000, 3, "shirts"), L("cap", 1000, 1, "hats")], 4600, greedy_total=5200),
    case("G25", "35% on a and b (280+245=525) beats bundle a+b for 1000 (500)",
         [bundle("AB", 1000, [(S("a"), 1), (S("b"), 1)]), pct("P35", 35, ["a", "b"])],
         [L("a", 800), L("b", 700)], 975, greedy_total=1000),
    case("G26", "two medium bundles (700+700) beat one big bundle (1000) that blocks both",
         [bundle("BIG", 1000, [(S("a"), 1), (S("b"), 1)]), bundle("M1", 1300, [(S("a"), 1), (S("c"), 1)]),
          bundle("M2", 1300, [(S("b"), 1), (S("d"), 1)])],
         [L("a", 1000), L("b", 1000), L("c", 1000), L("d", 1000)], 2600, greedy_total=3000),
    case("G27", "capped 500-off goes on y so 450-off-x can use x (950 vs 500)",
         [fixed("A", 500, ["x", "y"], max_applications=1, priority=9), fixed("B", 450, ["x"])],
         [L("x", 1000), L("y", 1000)], 1050, greedy_total=1500),
    case("G28", "Q 25% on three items (750) beats P 40% on one (400) in one group",
         [pct("P", 40, ["a"], exclusivity_group="g"), pct("Q", 25, ["a", "b", "c"], exclusivity_group="g")],
         [L("a", 1000), L("b", 1000), L("c", 1000)], 2250, greedy_total=2600),
    case("G29", "4 units: two pair-bundles (2x500) beat buy-2-get-1 (600)",
         [bxgy("B2G1", 2, 1, S("a"), S("a")), bundle("PAIR", 700, [(S("a"), 2)])], [L("a", 600, 4)],
         1400, greedy_total=1800),
    case("G30", "50% on each of 3 (1500) beats a 900 pair bundle + 500",
         [bundle("AB", 1100, [(S("a"), 1), (S("b"), 1)]), bundle("BC", 1100, [(S("b"), 1), (S("c"), 1)]),
          bundle("AC", 1100, [(S("a"), 1), (S("c"), 1)]), pct("H", 50, ["a", "b", "c"])],
         [L("a", 1000), L("b", 1000), L("c", 1000)], 1500, greedy_total=1600),
    case("G31", "one group: 20% on 4 items (200+200+400+400=1200) beats the a+b bundle (1000)",
         [bundle("DUO", 1000, [(S("a"), 1), (S("b"), 1)], exclusivity_group="g"),
          pct("T20", 20, ["a", "b", "c", "d"], exclusivity_group="g")],
         [L("a", 1000), L("b", 1000), L("c", 2000), L("d", 2000)], 4800, greedy_total=5000),
    # ---------------------------------------------------------------- allocation, scale, misc
    case("G32", "rules exist but nothing matches", [pct("P", 50, ["other"]), bundle("B", 1, [(S("q"), 1), (S("r"), 1)])],
         [L("x", 1500)], 1500),
    case("G33", "1000 off spread over three 1000 lines: 333/333/334", [order("TEN", 0, amount=1000)],
         [L("p", 1000), L("q", 1000), L("r", 1000)], 2000, line_order_discounts=[333, 333, 334]),
    case("G34", "10% (200) over lines 999/1/1000: 99.9/0.1/100 -> 100/0/100", [order("O10", 0, percent=10)],
         [L("p", 999), L("q", 1), L("r", 1000)], 1800, line_order_discounts=[100, 0, 100]),
    case("G35", "buy 2 get 1 cheapest free on 3x3000 + 3x1000: group by price -> 3000+1000 free",
         [bxgy("B2G1", 2, 1, C("shirts"), C("shirts"))],
         [L("silk", 3000, 3, "shirts"), L("tee", 1000, 3, "shirts")], 8000),
    case("G36", "2 donuts + coffee for 500 (was 700)", [bundle("BRK", 500, [(S("donut"), 2), (S("coffee"), 1)])],
         [L("donut", 200, 2), L("coffee", 300)], 500),
    case("G37", "10 off each of 50 units", [fixed("TEN", 10, ["x"])], [L("x", 100, 50)], 4500),
    case("G38", "three independent promotions in one cart: 100 + 200 + 200",
         [pct("PA", 10, ["a"]), fixed("FB", 200, ["b"]), bundle("CD", 600, [(S("c"), 1), (S("d"), 1)])],
         [L("a", 1000), L("b", 500), L("c", 400), L("d", 400)], 1800),
    case("G39", "spend threshold is on the gross subtotal: 5000 qualifies even after 10% off",
         [pct("P10", 10, ["x"]), order("SP", 5000, amount=1000)], [L("x", 2500, 2)], 3500),
    case("G40", "12.5% in integers: 99 -> 12 (12.375), 100 -> 13 (12.5 half-up)", [pct("P", 12.5, ["x", "y"])],
         [L("x", 99), L("y", 100)], 174),
]

assert len(CASES) == 40
assert sum(1 for c in CASES if c["greedy_total"] is not None) >= 8
