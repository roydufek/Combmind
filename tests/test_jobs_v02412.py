"""v0.24.12 — jobs run independently (one lock per job), Run now returns at once, Health shows a running job + the
curator's live progress."""
import json
import threading
import time

from brain.ai import AISettings
from brain.curator import Curator
from brain.jobs import Jobs
from brain.records import Records


def _jobs(tmp_path, **kw):
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    return Jobs(data, host="ai", claude=tmp_path / "c", codex=tmp_path / "x", projects=tmp_path / "p", **kw)


def _wait(cond, secs=5.0):
    t = time.time()
    while not cond() and time.time() - t < secs:
        time.sleep(0.02)
    return cond()


def test_a_long_job_does_not_block_the_others_and_never_runs_twice(tmp_path):
    j = _jobs(tmp_path)
    gate, entered = threading.Event(), threading.Event()

    def slow_backup():
        entered.set()
        gate.wait(5)
        return "slow done"
    j.backup = slow_backup
    j.mirror = lambda: "quick"
    assert "started" in j.start("backup")
    assert entered.wait(2)
    st = j.status()["backup"]
    assert st["running_since"] and "progress" not in st
    assert "already_running" in j.start("backup")                  # same job twice → refused
    assert "already_running" in j.run("backup")
    assert j.run("mirror")["result"] == "quick"                    # another job runs while backup is busy
    gate.set()
    assert _wait(lambda: "backup" not in j.running)
    assert j.state["backup"]["result"] == "slow done" and "running_since" not in j.status()["backup"]
    assert json.loads(j.state_file.read_text())["mirror"]["ok"]


def test_failed_background_job_is_recorded_and_released(tmp_path):
    j = _jobs(tmp_path)

    def boom():
        raise RuntimeError("nope")
    j.backup = boom
    j.start("backup")
    assert _wait(lambda: "backup" in j.state and "backup" not in j.running)
    assert not j.state["backup"]["ok"] and "nope" in j.state["backup"]["result"]
    assert "started" in j.start("backup")                          # the lock was released


class SlowModel:
    def __init__(self, gate, entered):
        self.gate, self.entered = gate, entered

    def ask(self, instructions, text):
        self.entered.set()
        self.gate.wait(5)
        return json.dumps({"items": []}), {"input_tokens": 1234, "output_tokens": 5}


def test_curator_shows_live_progress_while_running(tmp_path):
    from test_curator_v019 import _setup
    recs, s = _setup(tmp_path)
    s.set("budget_tokens", "900000")
    cur = Curator(tmp_path, recs, s, private_source=lambda: {"health"}, owner="Alex")
    gate, entered = threading.Event(), threading.Event()
    orig = cur.run
    cur.run = lambda model=None: orig(model=SlowModel(gate, entered))
    j = Jobs(tmp_path, curator=cur, claude=tmp_path / "c", codex=tmp_path / "x", projects=tmp_path / "p")
    assert "started" in j.start("curate")
    assert entered.wait(3)                                         # the model was asked → progress is live
    st = j.status()["curate"]
    assert st["running_since"] and st["progress"]["phase"] == "reading new conversations"
    assert st["progress"]["budget"] == 900000
    assert j.stop("curate") == {"stopping": True}                  # graceful stop: the call in flight finishes
    gate.set()
    assert _wait(lambda: "curate" not in j.running)
    assert cur.live == {} and "progress" not in j.status()["curate"]
    assert j.state["curate"]["ok"] and "stopped on request" in j.state["curate"]["result"]
    assert "stopped on request" in j.state["curate"]["result"]


def test_stop_is_graceful_and_only_for_the_curator(tmp_path):
    j = _jobs(tmp_path)
    assert "error" in j.stop("curate")                             # nothing running
    gate = threading.Event()
    j.backup = lambda: gate.wait(5) and "done"
    j.start("backup")
    assert _wait(lambda: "backup" in j.running)
    assert "can't be stopped" in j.stop("backup")["error"]
    gate.set()
    assert _wait(lambda: "backup" not in j.running)


def test_curator_request_stop_raises_at_the_next_model_call(tmp_path):
    from brain.curator import _Counting
    from brain.ai import AIError

    class M:
        n = 0

        def ask(self, i, t):
            M.n += 1
            return "{}", {"input_tokens": 10, "output_tokens": 1}
    live, ev = {}, threading.Event()
    c = _Counting(M(), live, ev)
    c.ask("i", "t")
    assert live["input_tokens"] == 10 and live["calls"] == 1
    ev.set()
    try:
        c.ask("i", "t")
        raise AssertionError("should have stopped")
    except AIError as e:
        assert "stopped on request" in str(e)
    assert M.n == 1                                                # the stopped call never reached the model
