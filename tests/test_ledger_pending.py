from orchestra.ledger_report import LedgerRow, format_table, proposed_threshold


def row(task_id, outcome, spec=100, review=100):
    return LedgerRow(task_id, outcome, 1000, 100, 0.0, spec, review, 500)


def test_pending_rows_are_listed_and_counted_separately():
    text = format_table([row("a", "accepted"), row("b", "pending")])
    assert "pending" in text.splitlines()[2]
    assert "1/0/0 (+1 pending)" in text.splitlines()[-1]
    assert "pending" not in format_table([row("a", "accepted")])


def test_pending_rows_do_not_affect_the_threshold():
    reviewed = [row("a", "accepted"), row("b", "fixed")]
    assert proposed_threshold(reviewed + [row("c", "pending", spec=100_000)]) == proposed_threshold(reviewed)


def test_only_pending_rows_ask_for_a_review():
    p = proposed_threshold([row("a", "pending")])
    assert p.n == 0 and p.threshold_tokens is None and "ledger add" in p.text
