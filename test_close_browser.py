import threading
from unittest.mock import MagicMock, patch

import automation
from automation import AutomationEngine


def test_hung_browser_close_is_force_killed():
    engine = AutomationEngine(account_name="test_profile")
    released = threading.Event()
    engine.context = MagicMock()
    engine.context.close.side_effect = lambda: released.wait(10)  # stuck like the orphaned renderer case
    engine.browser = MagicMock()
    engine.playwright = MagicMock()
    logs = []
    engine.log_callback = logs.append

    with (
        patch.object(automation, "BROWSER_CLOSE_TIMEOUT", 0.2),
        patch.object(engine, "_kill_browser_processes", side_effect=released.set) as kill,
    ):
        engine.close_browser()

    kill.assert_called_once()
    assert logs[-1].endswith("Browser closed")


def test_normal_close_does_not_kill():
    engine = AutomationEngine(account_name="test_profile")
    engine.context, engine.browser, engine.playwright = MagicMock(), MagicMock(), MagicMock()
    with (
        patch.object(automation, "BROWSER_CLOSE_TIMEOUT", 0.2),
        patch.object(engine, "_kill_browser_processes") as kill,
    ):
        engine.close_browser()
        threading.Event().wait(0.4)
    kill.assert_not_called()


def test_watchdog_alerts_once_per_stall_and_keeps_watching():
    import watchdog
    calls = []
    wd = watchdog.Watchdog(restart_callback=lambda idle, state: calls.append(idle))
    idles = iter([700, 900, 5, 800])  # stall, still stalled, recovered, stalled again

    def fake_sleep(_):
        if not wd._running:
            return
        try:
            fake_sleep.idle = next(idles)
        except StopIteration:
            wd._running = False

    wd._running = True
    with (
        patch.object(watchdog.time, "sleep", side_effect=fake_sleep),
        patch.object(watchdog, "load_run_state", return_value={"status": "running"}),
        patch.object(watchdog, "get_last_beat", side_effect=lambda: fake_sleep.idle),
    ):
        wd._loop()
    assert calls == [700, 800]
