import signal
import subprocess
import threading
import time

from fakes import assert_stops

from cerberus.adapters.query import Children, killed_on_signals


def test_a_signal_also_kills_a_tool_that_is_just_starting():
    """It has its own process group, so it would outlive Cerberus."""
    children, started, found = Children(), threading.Event(), []

    def spawn():
        started.set()
        time.sleep(0.2)  # the signal arrives while it is being started
        return subprocess.Popen(["sleep", "20"], process_group=0)

    thread = threading.Thread(target=lambda: found.append(children.start(spawn)))
    before = signal.signal(signal.SIGTERM, lambda *_: None)
    try:
        with killed_on_signals(children):
            thread.start()
            started.wait(5)
            signal.raise_signal(signal.SIGTERM)
        thread.join()
    finally:
        signal.signal(signal.SIGTERM, before)

    (process,) = found
    try:
        assert_stops(process.pid)
    finally:
        process.kill()
        process.wait()
