"""Power devig for two-way sportsbook markets."""
import math

from scipy.optimize import brentq


def power_devig(over_odds, under_odds):
    """Return fair over and under probabilities from American prices."""
    def implied(odds):
        price = float(odds)
        if not math.isfinite(price) or abs(price) < 100:
            raise ValueError("invalid American odds")
        return 100 / (price + 100) if price > 0 else -price / (-price + 100)

    over, under = implied(over_odds), implied(under_odds)
    exponent = brentq(lambda k: over**k + under**k - 1, 1e-4, 500)
    return over**exponent, under**exponent
