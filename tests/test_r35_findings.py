"""r35 (t_58370087 / t_9fe01099): park's clear rule against a capped read window, and restore's
set_queue retry after an HTTP 403."""

import asyncio
import copy

import pytest
from spotapi.types.exceptions import HTTPError

from queue_saver import cli, ops
from fakes import FakeBackend, load_cluster

FAKE_COOKIE = "AQfakeSessionCookieValue_0123456789abcdefghijklmnopqrstuvwxyz_DO_NOT_LEAK"
CTX = "spotify:album:ALBUM0000000000000000001"


def T(i):
    return "spotify:track:" + "T%021d" % i


@pytest.fixture(autouse=True)
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("QS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(cli, "read_sp_dc", lambda fresh=False: FAKE_COOKIE)
    monkeypatch.setattr(ops, "READBACK_BASE_S", 0.0)
    monkeypatch.setattr(ops, "SET_QUEUE_RETRY_S", 0.0, raising=False)
    return tmp_path / "state"


def run(argv, backend):
    lines = []
    rc = cli.main(argv, factory=lambda _h: backend, out=lines.append)
    return rc, "\n".join(lines)


class Windowed(FakeBackend):
    """A state read shows the first ``window`` next_tracks entries, queued songs first (the shape
    measured on the Mac desktop app with window=80). ``queue_cap`` is what the tool BELIEVES."""

    def __init__(self, cluster, *, window, believed_cap=80, **kw):
        super().__init__(cluster, queue_cap=None, **kw)
        self.window = window
        self.queue_cap = believed_cap

    def _visible(self):
        c = copy.deepcopy(self.cluster)
        c["player_state"]["next_tracks"] = c["player_state"]["next_tracks"][: self.window]
        return c


def _cluster(n_queued, n_context=50):
    c = load_cluster("playing.json")
    q = [{"uri": T(1000 + i), "uid": f"q{i}", "provider": "queue"} for i in range(n_queued)]
    ctx = [{"uri": T(5000 + i), "uid": f"c{i}", "provider": "context"} for i in range(n_context)]
    c["player_state"]["next_tracks"] = q + ctx
    return c


def _queued_uids(fb):
    return [t["uid"] for t in fb.ps["next_tracks"] if t["provider"] == "queue"]


# ------------------------------------------------------------------ (1) park clear rule
@pytest.mark.parametrize("n, clears", [(4, True), (30, True), (79, True), (80, False), (200, False)])
def test_park_on_an_80_entry_window(n, clears):
    fb = Windowed(_cluster(n), window=80)
    rc, out = run(["park"], fb)
    if clears:
        assert rc == 0, out
        assert _queued_uids(fb) == []
    else:
        assert rc == 1, out
        assert "set_queue" not in fb.log
        assert len(_queued_uids(fb)) == n  # every song, including the unseen ones, still queued


def test_park_never_clears_a_full_queue_window_shorter_than_the_believed_cap():
    """A device whose read window is 50 (not measured; the cap of 80 is from the Mac app only):
    200 queued read as 50 queued and no context. Before r35 that was < 80, so park cleared and
    the 150 unseen songs were in neither the snapshot nor the playlist."""
    fb = Windowed(_cluster(200), window=50)
    rc, out = run(["park"], fb)
    assert rc == 1, out
    assert "no song after the queued ones was shown" in out
    assert "set_queue" not in fb.log and len(_queued_uids(fb)) == 200


def test_park_still_clears_on_a_short_window_when_the_queue_end_is_shown():
    fb = Windowed(_cluster(30), window=50)
    rc, out = run(["park"], fb)
    assert rc == 0, out
    assert _queued_uids(fb) == []


def test_queue_end_visible():
    from spotapi.models.playback import PlayerState

    def st(*providers):
        c = load_cluster("playing.json")
        c["player_state"]["next_tracks"] = [{"uri": T(i), "uid": f"u{i}", "provider": p}
                                            for i, p in enumerate(providers)]
        return PlayerState.from_cluster(c)

    assert ops.queue_end_visible(st())
    assert ops.queue_end_visible(st("context"))
    assert ops.queue_end_visible(st("queue", "context"))
    assert not ops.queue_end_visible(st("queue", "queue"))


# ------------------------------------------------------------------ (3) restore set_queue 403
class Refuses(FakeBackend):
    def __init__(self, *a, refusals=1, error=None, **kw):
        super().__init__(*a, **kw)
        self.refusals = refusals
        self.refuse_with = error or HTTPError("403", status_code=403)

    async def set_queue(self, tracks):
        if self.refusals > 0:
            self.refusals -= 1
            self.log.append("set_queue")
            raise self.refuse_with
        await super().set_queue(tracks)


def _parked(cls=FakeBackend, **kw):
    contexts = {CTX: [T(0), T(1), T(2), T(3), T(4)], "spotify:playlist:PARTY": [T(900), T(901)]}
    fb = FakeBackend(load_cluster("playing.json"), contexts=contexts)
    assert run(["park"], fb)[0] == 0
    asyncio.run(fb.play("spotify:playlist:PARTY", track=None, position_ms=0))
    return cls(fb.cluster, contexts=contexts, **kw)


def test_restore_retries_set_queue_once_after_a_403():
    fb = _parked(Refuses, refusals=1)
    rc, out = run(["restore"], fb)
    assert rc == 0, out
    assert "retrying once" in out and "in order: yes" in out
    assert fb.log.count("set_queue") == 2 and fb.log.count("play") == 1  # play is never resent


def test_restore_gives_up_after_a_second_403():
    fb = _parked(Refuses, refusals=2)
    rc, out = run(["restore"], fb)
    assert rc == 2 and "set queue failed" in out, out
    assert fb.log.count("set_queue") == 2


@pytest.mark.parametrize("err", [HTTPError("500", status_code=500), RuntimeError("write did not land")])
def test_restore_does_not_retry_other_set_queue_failures(err):
    fb = _parked(Refuses, refusals=1, error=err)
    rc, out = run(["restore"], fb)
    assert rc == 2 and "set queue failed" in out, out
    assert fb.log.count("set_queue") == 1
