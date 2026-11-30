"""r62 (t_58370087): restore must not drop the hidden tail of the queue, probe's removal likewise,
and restoring a paused snapshot must make no sound and land on the exact saved position.

Measured 2026-11-30 (Mac desktop app): a state read holds exactly 80 upcoming entries, queued
songs first, then the context (30 queued -> 30 + 50 context, 79 -> 79 + 1, 80 -> 80 + 0). Restoring a
snapshot taken while paused moved the position 137462 -> 138027 ms: it played before it paused.
"""

import asyncio
import copy

import pytest

from queue_saver import cli, ops
from queue_saver.spotify import SpotifyBackend
from fakes import FakeBackend, load_cluster

FAKE_COOKIE = "AQfakeSessionCookieValue_0123456789abcdefghijklmnopqrstuvwxyz_DO_NOT_LEAK"
CTX = "spotify:album:ALBUM0000000000000000001"


def T(i):
    return "spotify:track:" + "T%021d" % i


CONTEXT = [T(1)] + [T(5000 + i) for i in range(50)]  # the saved song, then 50 context songs


@pytest.fixture(autouse=True)
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("QS_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(cli, "read_sp_dc", lambda fresh=False: FAKE_COOKIE)
    monkeypatch.setattr(ops, "READBACK_BASE_S", 0.0)
    monkeypatch.setattr(ops, "SET_QUEUE_RETRY_S", 0.0)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(ops.asyncio, "sleep", lambda s: real_sleep(0))
    return tmp_path / "state"


def run(argv, backend):
    lines = []
    rc = cli.main(argv, factory=lambda _h: backend, out=lines.append)
    return rc, "\n".join(lines)


class Live(FakeBackend):
    """A state read shows the first ``window`` next_tracks entries, queued songs first (measured
    with window=80); ``queue_cap`` is what the tool BELIEVES. Like Spotify, play() keeps the songs
    queued by hand and puts the new context after them."""

    def __init__(self, cluster, *, window=80, believed_cap=80, **kw):
        kw.setdefault("contexts", {CTX: CONTEXT})
        super().__init__(cluster, queue_cap=None, **kw)
        self.window = window
        self.queue_cap = believed_cap

    def _visible(self):
        c = copy.deepcopy(self.cluster)
        c["player_state"]["next_tracks"] = c["player_state"]["next_tracks"][: self.window]
        return c

    async def play(self, uri, *, track, position_ms, **kw):
        kept = [t for t in self.ps["next_tracks"] if t.get("provider") == "queue"]
        await super().play(uri, track=track, position_ms=position_ms, **kw)
        self.ps["next_tracks"][:0] = kept


def _cluster(n_queued, first=1000, n_context=50):
    c = load_cluster("playing.json")
    q = [{"uri": T(first + i), "uid": f"q{first + i}", "provider": "queue"} for i in range(n_queued)]
    ctx = [{"uri": T(5000 + i), "uid": f"c{i}", "provider": "context"} for i in range(n_context)]
    c["player_state"]["next_tracks"] = q + ctx
    return c


def _park(n):
    fb = Live(_cluster(n))
    rc, out = run(["park"], fb)
    assert rc == 0, out
    assert not _queued(fb)
    return fb


def _queue_since_park(fb, n, first=2000):
    fb.ps["next_tracks"][:0] = [{"uri": T(first + i), "uid": f"s{i}", "provider": "queue"}
                                for i in range(n)]


def _queued(fb):
    return [t["uri"] for t in fb.ps["next_tracks"] if t["provider"] == "queue"]


def _context(fb):
    return [t["uri"] for t in fb.ps["next_tracks"] if t["provider"] != "queue"]


# ------------------------------------------------------------------ (1) restore's hidden tail
def test_restore_refuses_before_playing_when_saved_plus_queued_since_reach_the_read_cap():
    """40 saved + 40 queued since the park = 80: after the write a read would show 80 queued and
    no context, so nothing could confirm the queue ends there. Before r62 restore wrote all 80."""
    fb = _park(40)
    _queue_since_park(fb, 40)
    before = _queued(fb)
    live = Live(fb.cluster)
    rc, out = run(["restore"], live)
    assert rc == 1, out
    assert "set_queue" not in live.log and "play" not in live.log, live.log
    assert _queued(live) == before
    assert "restore refused" in out and "40 saved + 40 queued since the park" in out
    # Voice contract (ha-command-router queue_saver_voice.restore_outcome): rc 1 with no
    # "restoring <name>: " line is "not_begun" = "nothing was restored", which is true here.
    assert not any(ln.startswith("restoring ") for ln in out.splitlines()), out


def test_restore_refuses_before_playing_when_the_live_queue_fills_the_read():
    """100 songs queued since the park: the read shows 80 of them and no context. Before r62 the
    restore's set_queue sent back the 80 it saw and the 20 unseen ones were gone."""
    fb = _park(10)
    _queue_since_park(fb, 100)
    live = Live(fb.cluster)
    rc, out = run(["restore"], live)
    assert rc == 1, out
    assert "set_queue" not in live.log and "play" not in live.log
    assert _queued(live) == [T(2000 + i) for i in range(100)]
    assert "80 queued visible" in out


def test_restore_writes_no_queue_when_the_read_after_play_does_not_show_the_queue_end():
    """A device with a 50-entry read window (not measured; 80 is the Mac app): 60 queued since the
    park read as 50 queued and no context. The count check passes (10 + 50 < 80), the end check after
    play does not, so the song comes back, the queue is left as it is, and the summary line says
    the queue did not come back (voice: "inexact")."""
    fb = _park(10)
    _queue_since_park(fb, 60)
    live = Live(fb.cluster, window=50)
    rc, out = run(["restore"], live)
    assert rc == 1, out
    assert "play" in live.log and "set_queue" not in live.log
    assert _queued(live) == [T(2000 + i) for i in range(60)]
    assert _context(live) == CONTEXT[1:]
    assert "queued 0/10 in order: no" in out
    assert "no song after the queued ones was shown" in out


def test_restore_still_restores_up_to_one_below_the_read_cap():
    fb = _park(40)
    _queue_since_park(fb, 39)
    live = Live(fb.cluster)
    rc, out = run(["restore"], live)
    assert rc == 0, out
    assert _queued(live) == [T(1000 + i) for i in range(40)] + [T(2000 + i) for i in range(39)]
    assert "queued 40/40 in order: yes" in out


def test_restore_of_no_queued_songs_is_not_refused_by_a_full_live_queue():
    c = _cluster(0)
    assert run(["park"], Live(c))[0] == 0  # nothing queued: nothing to put back
    live = Live(_cluster(100, first=2000))
    rc, out = run(["restore"], live)
    assert rc == 0, out
    assert "set_queue" not in live.log
    assert _queued(live) == [T(2000 + i) for i in range(100)]


def test_restore_tail_problem():
    from spotapi.models.playback import PlayerState

    def st(*providers):
        c = load_cluster("playing.json")
        c["player_state"]["next_tracks"] = [{"uri": T(i), "uid": f"u{i}", "provider": p}
                                            for i, p in enumerate(providers)]
        return PlayerState.from_cluster(c)

    # (read state, number of queued songs the write would leave, believed cap)
    assert ops.restore_tail_problem(st("queue", "context"), 79, 80) is None
    assert ops.restore_tail_problem(st("queue", "context"), 80, 80) is not None
    assert ops.restore_tail_problem(st("queue", "queue"), 2, 80) is not None  # end not shown
    assert ops.restore_tail_problem(st("queue", "queue"), 2, 80, end_check=False) is None
    assert ops.restore_tail_problem(st(*["queue"] * 80), 0, 80, end_check=False) is not None
    assert ops.restore_tail_problem(st(), 5, None) is not None
    assert ops.restore_tail_problem(st(), 0, None) is None


# ------------------------------------------------------------------ (1b) probe --seed removal
def test_probe_seed_without_keep_stays_below_the_cap_so_its_removal_sees_the_queue_end():
    """Seeding to exactly 80 filled the read (80 queued, no context), so the removal's whole-queue
    write could not tell whether a song sat unseen after them. One below the cap, the read shows a
    context song after the last queued one."""
    fb = Live(_cluster(0))
    rc, out = run(["probe", "--seed", "80"], fb)
    assert fb.log.count("add_to_queue") == 79, out
    assert "seeding stops at 79 queued, one below the read cap (80)" in out
    assert _queued(fb) == [] and "restored: yes" in out
    assert rc == 1  # 79 < 80 asked: the probe did not show 80


def test_probe_removes_nothing_when_the_read_after_seeding_does_not_show_the_queue_end():
    fb = Live(_cluster(0), window=50)
    rc, out = run(["probe", "--seed", "60"], fb)
    assert rc == 1, out
    assert "set_queue" not in fb.log
    assert len(_queued(fb)) == 60 and len(_context(fb)) == 50
    assert "nothing removed" in out and "60 songs this probe added are still queued" in out


def test_probe_seed_keep_still_seeds_to_the_cap():
    fb = Live(_cluster(0))
    rc, out = run(["probe", "--seed", "80", "--keep"], fb)
    assert rc == 0, out
    assert fb.log.count("add_to_queue") == 80
    assert "seeding stops at the read cap" not in out


# ------------------------------------------------------------------ (2) paused restore
def _paused_cluster():
    c = load_cluster("playing.json")
    c["player_state"]["is_playing"], c["player_state"]["is_paused"] = False, True
    c["player_state"]["position_as_of_timestamp"] = 137462
    return c


class Recording(FakeBackend):
    """Records whether any play() call would make sound (started without paused=True)."""

    def __init__(self, *a, honours_paused=True, pause_drift_ms=0, **kw):
        super().__init__(*a, contexts={CTX: [T(0), T(1), T(2)]}, **kw)
        self.honours_paused = honours_paused
        self.pause_drift_ms = pause_drift_ms
        self.sounded = False

    async def play(self, uri, *, track, position_ms, paused=False):
        await super().play(uri, track=track, position_ms=position_ms)
        if paused and self.honours_paused:
            self.ps["is_paused"], self.ps["is_playing"] = True, False
        else:
            self.sounded = True

    async def pause(self):
        if self.ps.get("is_playing"):  # playback ran on until the pause landed
            self.ps["position_as_of_timestamp"] += self.pause_drift_ms
        await super().pause()


def test_paused_restore_starts_the_song_paused():
    assert run(["park"], FakeBackend(_paused_cluster()))[0] == 0
    fb = Recording(load_cluster("playing.json"))
    rc, out = run(["restore"], fb)
    assert rc == 0, out
    assert not fb.sounded, fb.log
    st = fb.state
    assert st.is_paused and st.position_ms == 137462


def test_paused_restore_lands_on_the_exact_position_when_the_device_plays_anyway():
    """A device that ignores the start-paused option plays ~0.5 s before the pause lands
    (137462 -> 138027 ms, 2026-11-30). Before r62 that was inside the 5 s tolerance, so no seek."""
    assert run(["park"], FakeBackend(_paused_cluster()))[0] == 0
    fb = Recording(load_cluster("playing.json"), honours_paused=False, pause_drift_ms=565)
    rc, out = run(["restore"], fb)
    assert rc == 0, out
    assert "seek" in fb.log
    assert fb.state.position_ms == 137462 and fb.state.is_paused


def test_playing_restore_is_not_started_paused():
    assert run(["park"], FakeBackend(load_cluster("playing.json")))[0] == 0  # saved while playing
    fb = Recording(load_cluster("playing.json"))
    rc, out = run(["restore"], fb)
    assert rc == 0, out
    assert fb.sounded and "pause" not in fb.log


# ------------------------------------------------------------------ SpotifyBackend.play(paused=)
class _Player:
    def __init__(self):
        self.sent, self.played = [], []

    async def command(self, endpoint, *, wait=True, **args):
        self.sent.append((endpoint, wait, args))

    async def play(self, uri, *, track=None, position_ms=0):
        self.played.append((uri, track, position_ms))


def _backend():
    sp = SpotifyBackend("sp_dc=unused")
    sp.player = _Player()
    return sp


def test_spotify_backend_play_paused_sends_play_with_initially_paused():
    sp = _backend()
    asyncio.run(sp.play(CTX, track=T(1), position_ms=137462, paused=True))
    assert sp.player.played == []
    [(endpoint, wait, args)] = sp.player.sent
    assert endpoint == "play" and wait is True
    assert args["context"]["uri"] == CTX and args["context"]["url"] == "context://" + CTX
    assert args["options"] == {"initially_paused": True, "seek_to": 137462,
                               "skip_to": {"track_uri": T(1)}}


def test_spotify_backend_play_paused_without_a_context_track():
    sp = _backend()
    asyncio.run(sp.play(T(1), track=None, position_ms=5, paused=True))
    [(_e, _w, args)] = sp.player.sent
    assert args["context"]["uri"] == T(1)
    assert args["options"] == {"initially_paused": True, "seek_to": 5}


def test_spotify_backend_play_unpaused_uses_spotapi_play():
    sp = _backend()
    asyncio.run(sp.play(CTX, track=T(1), position_ms=7))
    assert sp.player.played == [(CTX, T(1), 7)] and sp.player.sent == []
