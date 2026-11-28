from textual.widgets import DataTable

from orchestra.controller import Controller
from orchestra.store import EventStore
from orchestra.tui import OrchestraApp
from test_tui import store, wait_for  # noqa: F401  (store is a fixture)


async def test_task_row_shows_cached_input_separately(store: EventStore):  # noqa: F811
    store.add_event("scheduler", "run_start", {
        "run_id": "r1", "goal": "g", "tasks": 1, "parallel": 1, "integration_branch": "orchestra/run-r1",
        "plan": [{"id": "a", "difficulty": "easy", "depends_on": [], "description": "d"}]})
    store.add_event("worker:w", "task_attempt", {"run_id": "r1", "task_id": "a", "attempt": 1, "status": "ok",
                                                 "cache_read": 900}, tokens_in=1000, tokens_out=50)
    app = OrchestraApp(store, Controller(store, []), poll_s=0.05)
    async with app.run_test(size=(160, 36)) as pilot:
        await wait_for(pilot, lambda: "task:a" in app._status)
        await pilot.pause(0.2)
        t = app.query_one("#agents", DataTable)
        assert t.get_cell("task:a", "tin") == "100"  # without cache reads
        assert t.get_cell("task:a", "cache") == "900"
        assert t.get_cell("task:a", "tout") == "50"
