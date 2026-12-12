"""Life and death rules. Pure functions so they can be tested without any API."""
DAY = 86400
FREE_DAYS = 7
RENT_PER_DAY = 5.0
MAX_LOSS = 0.10          # die at 10% below starting budget
NO_PROFIT_DAYS = 7       # die if no new equity high for more than this many days


def rent_due(start, now, rent_days_paid):
    """Days of rent owed since the free week ended, minus what was already paid."""
    days_after_free = int((now - start) // DAY) - FREE_DAYS
    return max(0, days_after_free - rent_days_paid)


def update_high(hwm, hwm_time, equity, now):
    return (equity, now) if equity > hwm else (hwm, hwm_time)


def check_life(budget, start, hwm_time, equity, now):
    """Returns None if alive, else the reason of death. Nobody dies in the free week."""
    if now - start < FREE_DAYS * DAY:
        return None
    if equity <= budget * (1 - MAX_LOSS):
        return f"lost more than {MAX_LOSS:.0%} (equity ${equity:,.2f})"
    if now - hwm_time > NO_PROFIT_DAYS * DAY:
        return f"no new profit for more than {NO_PROFIT_DAYS} days"
    return None


if __name__ == "__main__":  # self-test
    s, B = 0, 10_000
    assert rent_due(s, 6 * DAY, 0) == 0
    assert rent_due(s, 8 * DAY + 5, 0) == 1 and rent_due(s, 10 * DAY, 1) == 2
    assert check_life(B, s, s, 5_000, 6 * DAY) is None                       # free week: can't die
    assert "lost" in check_life(B, s, 7 * DAY, 8_999, 7 * DAY + 1)          # >10% loss
    assert check_life(B, s, 7 * DAY, 9_001, 7 * DAY + 1) is None
    assert "no new profit" in check_life(B, s, s, 10_000, 7 * DAY + 1)     # never made a high
    assert check_life(B, s, 3 * DAY, 10_000, 10 * DAY) is None              # high 7 days ago, ok
    assert "no new profit" in check_life(B, s, 3 * DAY, 10_000, 10 * DAY + 1)
    assert update_high(B, 0, 10_100, 5) == (10_100, 5) and update_high(B, 0, 9_000, 5) == (B, 0)
    print("rules self-test passed")
