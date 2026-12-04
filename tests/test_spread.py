from hypothesis import given
from hypothesis import strategies as st

from app.pricing.spread import spread


def test_worked_example_1000_over_three_lines():
    assert spread(1000, [1000, 1000, 1000]) == [333, 333, 334]


def test_partial_return_refund():
    shares = spread(1000, [1000, 1000, 1000])
    returned_line_net = 1000 - shares[2]
    assert returned_line_net == 666


def test_proportional_and_exact():
    assert spread(100, [1, 1, 2]) == [25, 25, 50]
    assert spread(1, [5, 5]) == [0, 1]  # tie -> last line
    assert spread(0, [3, 4]) == [0, 0]
    assert spread(7, [0, 0]) == [3, 4]  # zero weights still exact


@given(st.integers(0, 10**9), st.lists(st.integers(0, 10**7), min_size=1, max_size=40))
def test_sum_is_always_exact(amount, weights):
    assert sum(spread(amount, weights)) == amount


@given(st.lists(st.integers(1, 10**7), min_size=1, max_size=40), st.data())
def test_never_exceeds_line_and_never_negative(weights, data):
    amount = data.draw(st.integers(0, sum(weights)))
    out = spread(amount, weights)
    assert all(0 <= o <= w for o, w in zip(out, weights))


@given(st.lists(st.integers(1, 10**6), min_size=1, max_size=30), st.data())
def test_each_share_within_one_unit_of_exact_quota(weights, data):
    amount = data.draw(st.integers(0, sum(weights)))
    total = sum(weights)
    for o, w in zip(spread(amount, weights), weights):
        assert abs(o * total - amount * w) < total  # |share - exact| < 1 minor unit


@given(st.integers(0, 10**6), st.lists(st.integers(0, 10**5), min_size=1, max_size=20))
def test_deterministic(amount, weights):
    assert spread(amount, weights) == spread(amount, list(weights))
