"""probe, park, restore, list. Backend-agnostic: takes anything shaped like SpotifyBackend."""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from contextlib import contextmanager
from typing import Any, Callable, Iterator

from spotapi.models.playback import PlaybackTrack, PlayerState

from .state import (
    Item,
    Snapshot,
    StateError,
    is_real_track,
    list_snapshots,
    load_snapshot,
    mark_completed,
    parse_state,
    require_fields,
    snapshot_from_cluster,
    write_snapshot,
)

Out = Callable[[str], None]

# Base wait between playlist read-back attempts (grows linearly). Tests set it to 0.
READBACK_BASE_S = 1.0


class StageError(RuntimeError):
    """A named stage failed. Exit code 2."""

    def __init__(self, stage: str, cause: BaseException) -> None:
        super().__init__(f"{stage} failed: {type(cause).__name__}: {cause}")
        self.stage = stage


class NoActiveDevice(RuntimeError):
    """Nothing is playing anywhere. Exit code 3."""


@contextmanager
def stage(name: str) -> Iterator[None]:
    try:
        yield
    except (StageError, NoActiveDevice):
        raise
    except Exception as e:  # SpotAPIError, StateError, TimeoutError, ...
        raise StageError(name, e) from e


def device_lines(sp: Any) -> list[str]:
    devs = list(sp.devices or ())
    if not devs:
        return ["  (no devices visible)"]
    return [f"  {d.name} [{d.type}]{' (active)' if d.is_active else ''}" for d in devs]


async def read_state(sp: Any, *, need_active: bool = True) -> tuple[dict, PlayerState]:
    with stage("read state"):
        raw = await sp.refresh()
        require_fields(raw)
        st = parse_state(raw)  # classified copy; ``raw`` itself is never changed
    if need_active and not st.active_device_id:
        raise NoActiveDevice("no active Spotify device")
    return raw, st


def queued(st: PlayerState) -> list[PlaybackTrack]:
    return [t for t in st.next_tracks if t.provider == "queue"]


def queue_end_visible(st: PlayerState) -> bool:
    """The read shows the END of the queue: some non-queue entry comes after the last queued one.

    A state read lists queued songs first, then the context, inside one window (80 entries on the
    Mac desktop app, 2026-11-25; at 120 queued it showed 80 queued and no context). A window that
    holds nothing but queued songs may be cut off, whatever its length, so its end is not proof
    that the queue ends there. Nothing queued: trivially True.
    """
    nt = list(st.next_tracks)
    last = max((i for i, t in enumerate(nt) if t.provider == "queue"), default=-1)
    return last == -1 or any(t.provider != "queue" for t in nt[last + 1:])


def restore_tail_problem(st: PlayerState, total: int, cap: int | None, *,
                         end_check: bool = True) -> str | None:
    """Why a whole-queue write could drop or not confirm songs, or None when it is safe.

    ``total`` is how many queued songs the write would leave. ``set_queue`` replaces the whole
    list from one read, and a read shows at most ``cap`` entries, queued songs first: the write is
    safe only when the read shows fewer than ``cap`` queued songs, the result stays below ``cap``
    (so a read after it shows where the queue ends), and (``end_check``) the read shows a
    non-queued entry after the last queued one.
    """
    if total <= 0 and not queued(st):
        return None
    if cap is None:
        return "read cap unknown"
    if len(queued(st)) >= cap:
        return f"{len(queued(st))} queued visible, read cap {cap}"
    if total >= cap:
        return f"the queue would hold {total} songs, a read shows at most {cap - 1} with its end"
    if end_check and not queue_end_visible(st):
        return "no song after the queued ones was shown"
    return None


def describe(st: PlayerState, raw: dict, out: Out) -> None:
    from .state import device_name

    counts = Counter(t.provider or "?" for t in st.next_tracks)
    out(f"device:  {device_name(raw, st.active_device_id) or '-'}")
    out(f"context: {st.context_uri or '-'}")
    out(f"track:   {st.track.uri if st.track else '-'}  playing={st.is_playing}  pos={st.position_ms}ms")
    out("upcoming: " + (", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "none"))


# ---------------------------------------------------------------------------- probe
async def probe(sp: Any, out: Out, *, seed: int = 0, keep: bool = False) -> int:
    try:
        raw, st = await read_state(sp)
    except NoActiveDevice:
        out("no active device; nothing changed. devices:")
        for line in device_lines(sp):
            out(line)
        return 3
    describe(st, raw, out)
    if seed <= 0:
        return 0

    start = [(t.uri, t.uid) for t in queued(st)]
    pool = [t.uri for t in (*st.next_tracks, *st.prev_tracks) if t.uri.startswith("spotify:track:")]
    if st.track and st.track.uri.startswith("spotify:track:"):
        pool.append(st.track.uri)
    if not pool:
        raise StageError("seed", StateError("no track URIs available to seed with"))
    need = max(0, seed - len(start))
    cap = getattr(sp, "queue_cap", None)
    # Past the cap an add lands unseen, so it can be neither confirmed nor removed by uid. Without
    # --keep the seeded songs are removed with a whole-queue write, which needs the queue's end in
    # the read, so seeding then stops one below the cap.
    limit = None if cap is None else (cap if keep else cap - 1)
    if limit is not None and len(start) + need > limit:
        out(f"note: seeding stops at the read cap ({cap} queued visible), not {seed}" if keep else
            f"note: seeding stops at {limit} queued, one below the read cap ({cap}), so the "
            f"removal can see where the queue ends; not {seed}")
        need = max(0, limit - len(start))
    added: list[str] = []
    seed_error: StageError | None = None
    try:
        with stage("seed: add_to_queue"):
            for i in range(need):
                await sp.add_to_queue(pool[i % len(pool)])
                added.append(pool[i % len(pool)])
    except StageError as e:  # still remove the ones that did land, then report
        seed_error = e
    raw, st = await read_state(sp)
    visible = len(queued(st))
    start_uids = {uid for _, uid in start}
    mine = [t for t in queued(st) if t.uid not in start_uids]
    out(f"queued visible after seeding: {visible} (added {len(added)}, identified {len(mine)} by uid)")
    if seed_error is not None:
        out(f"note: {seed_error}; stopped seeding")
    if keep:
        out(f"seeded {len(start) + len(added)}, visible {visible}; kept in the queue (--keep)")
        if seed_error is not None:
            raise seed_error
        return 0 if visible >= seed else 1
    if Counter(t.uri for t in mine) - Counter(added):
        # Something not added by this probe appeared: another client changed the queue. The new
        # uids cannot be told apart, so remove none of them.
        raise StageError("seed: remove added", StateError(
            f"{len(mine)} new queued items but this probe added {len(added)}; another client "
            "changed the queue, so nothing was removed"))

    if mine and not queue_end_visible(st):
        out(f"seed: remove added: nothing removed; the read does not show where the queue ends, "
            f"so a whole-queue write could drop songs it cannot see. The {len(added)} songs this "
            "probe added are still queued.")
        if seed_error is not None:
            raise seed_error
        return 1
    with stage("seed: remove added"):
        if mine:
            mine_uids = {t.uid for t in mine}
            await sp.set_queue([t for t in st.next_tracks if t.uid not in mine_uids])
    restored = False
    for _ in range(5):
        raw, st = await read_state(sp)
        if [(t.uri, t.uid) for t in queued(st)] == start:
            restored = True
            break
        await asyncio.sleep(1)
    ok = visible >= seed
    out(f"seeded {len(start) + len(added)}, visible {'>=' if ok else '<'}{seed} ({visible}), "
        f"restored: {'yes' if restored else 'no'}")
    if seed_error is not None:
        raise seed_error
    return 0 if (ok and restored) else 1


# ---------------------------------------------------------------------------- park
async def park(sp: Any, out: Out, *, version: str, queued_only: bool = False,
               name_prefix: str = "Queue Saver", readback_tries: int = 6) -> int:
    try:
        raw, _st = await read_state(sp)
    except NoActiveDevice:
        out("no active device; nothing parked. devices:")
        for line in device_lines(sp):
            out(line)
        return 3
    with stage("snapshot"):
        snap = snapshot_from_cluster(raw, version)
        path = write_snapshot(snap)
    out(f"snapshot: {path}")

    items = snap.queued if queued_only else [snap.track, *snap.upcoming]
    uris = [i.uri for i in items if i.uri.startswith("spotify:track:")]
    skipped = len(items) - len(uris)
    if skipped:
        out(f"note: {skipped} non-track items (episodes, markers) are in the snapshot only")

    with stage("create playlist"):
        name = f"{name_prefix} {time.strftime('%Y-%m-%d %H:%M')}"
        pl = await sp.create_playlist(name)
        await sp.set_private(pl)
        if uris:
            await sp.add_tracks(pl, uris)
    pl_url = "https://open.spotify.com/playlist/" + pl.rsplit(":", 1)[-1]
    snap.playlist_url = pl_url
    with stage("snapshot"):
        write_snapshot(snap, path)

    with stage("playlist read-back"):
        got: list[str] = []
        for i in range(readback_tries):
            got = await sp.playlist_uris(pl)
            if len(got) >= len(uris):
                break
            await asyncio.sleep(READBACK_BASE_S * (1 + i))
        if got != uris:
            raise StateError(f"playlist holds {len(got)} items, expected {len(uris)}; queue left as is")
    with stage("snapshot"):
        mark_completed(path)  # only now may a bare restore pick this snapshot
    out(f"playlist: {pl_url} ({len(got)} tracks)")

    # Only now remove queued songs, and only the occurrences that are in the snapshot, have a uid
    # to remove them by, and that restore can requeue (local files cannot be: leave them in place).
    parked_uids = {i.uid for i in snap.queued if i.uid and is_real_track(i.uri)}
    unparked = [i for i in snap.queued if i.uid not in parked_uids]
    raw, st = await read_state(sp)
    keep = [t for t in st.next_tracks if not (t.provider == "queue" and t.uid in parked_uids)]
    # set_queue replaces the WHOLE queue, so an entry hidden past the read cap would be deleted
    # unsaved. Clear only when the visible queue is shorter than a known cap AND the read shows
    # where the queue ends (see queue_end_visible): the cap was measured on one device only.
    cap = sp.queue_cap
    if len(keep) != len(st.next_tracks) and (cap is None or len(queued(st)) >= cap
                                             or not queue_end_visible(st)):
        why = (f"read cap {cap if cap is not None else 'unknown'}" if cap is None or
               len(queued(st)) >= cap else "no song after the queued ones was shown")
        out(f"clear queued: nothing removed; the queue may be longer than what Spotify showed "
            f"({len(queued(st))} visible, {why}). Snapshot and playlist are kept.")
        return 1
    paused: list[str] = []
    if len(keep) != len(st.next_tracks):
        was_playing = st.is_playing
        with stage("clear queued"):
            await sp.set_queue(keep)
        if was_playing:
            paused = await watch_playback(sp)
    raw, st = await read_state(sp, need_active=not paused)
    left = [t for t in queued(st) if t.uid in parked_uids]
    out(f"parked {len(snap.queued)} queued + {len(snap.upcoming) - len(snap.queued)} context; "
        f"queued visible now: {len(queued(st))} (parked ones left: {len(left)})")
    out(f"current: {st.track.uri if st.track else '-'} (was {snap.track.uri})")
    if unparked:
        out(f"clear queued: left {len(unparked)} queued item(s) in the queue (no occurrence uid, or "
            "restore cannot requeue them): " + ", ".join(i.uri for i in unparked))
    if paused:
        out("!!! PLAYBACK STOPPED: it was playing before the queue was cleared and read "
            f"paused after it ({'; '.join(paused)}). park sent no pause; it does not resume "
            "playback itself. Press play on the device.")
        return 1
    return 0 if not left and not unparked else 1


# Seconds park watches playback after its set_queue, and how often it reads. Tests set them low.
WATCH_S = 5.0
WATCH_EVERY_S = 1.0


async def watch_playback(sp: Any) -> list[str]:
    """Read is_playing/is_paused for WATCH_S seconds; one line per read that shows it stopped.

    Report only: never sends play or resume (park must not touch playback).
    """
    seen: list[str] = []
    t0 = time.monotonic()
    while True:
        _raw, st = await read_state(sp, need_active=False)
        if not st.active_device_id or not st.is_playing or st.is_paused:
            seen.append(f"+{time.monotonic() - t0:.1f}s is_playing={st.is_playing} "
                        f"is_paused={st.is_paused} pos={st.position_ms}ms "
                        f"active={'yes' if st.active_device_id else 'no'}")
        if time.monotonic() - t0 >= WATCH_S:
            return seen
        await asyncio.sleep(WATCH_EVERY_S)


# ---------------------------------------------------------------------------- restore
# restore's set_queue: one more try after an HTTP 403 (refused, so nothing was applied).
SET_QUEUE_RETRIES = 1
SET_QUEUE_RETRY_S = 2.0
REFUSED_STATUS = {403}


def _refused(e: BaseException | None) -> bool:
    status = getattr(e, "status_code", None)
    return type(e).__name__ == "HTTPError" and status in REFUSED_STATUS


def _kept_since_park(st: PlayerState, want: list[str]) -> list[PlaybackTrack]:
    """Queued entries restore keeps after the saved songs: never remove a queued song that is not
    in the snapshot. One live occurrence per saved song is replaced; the rest (songs queued since
    the park, local files) stay after them."""
    need = Counter(want)
    kept = []
    for t in queued(st):
        if is_real_track(t.uri) and need[t.uri] > 0:
            need[t.uri] -= 1
        else:
            kept.append(t)
    return kept


async def restore(sp: Any, out: Out, *, name: str | None = None, device: str | None = None,
                  position_tolerance_ms: int = 5000) -> int:
    with stage("load snapshot"):
        path, snap = load_snapshot(name)

    try:
        raw, st = await read_state(sp, need_active=device is None)
    except NoActiveDevice:
        out("no active device; pass --device NAME. devices:")
        for line in device_lines(sp):
            out(line)
        return 3
    if device is not None:
        match = [d for d in (sp.devices or ()) if d.name == device]
        if not match:
            out(f"no device named {device!r}. devices:")
            for line in device_lines(sp):
                out(line)
            return 3
        if len(match) > 1:
            out(f"{len(match)} devices are named {device!r}; not guessing. matches:")
            for d in match:
                out(f"  {d.name} [{d.type}] id={d.id}{' (active)' if d.is_active else ''}")
            return 3
        sp.select(match[0].id)

    want = [i.uri for i in snap.queued if is_real_track(i.uri)]
    # Refuse before any write when the restored queue could not be confirmed by a read, or the
    # live queue fills the read (its unseen tail would be replaced away). This runs before the
    # "restoring" line, so the voice lane reads it as "nothing was restored". The end-of-queue
    # check waits until after play: the context playing now may simply have nothing left.
    since = _kept_since_park(st, want)
    problem = (restore_tail_problem(st, len(want) + len(since), sp.queue_cap, end_check=False)
               if want else None)  # nothing saved to queue: restore writes no queue at all
    if problem:
        out(f"restore refused: nothing changed; {len(want)} saved + {len(since)} queued since the "
            f"park could not all be kept and checked ({problem}). Play or remove some queued songs, "
            f"then restore again; the snapshot {path.name} is kept.")
        return 1
    out(f"restoring {path.name}: {snap.track.uri} @ {snap.position_ms}ms, {len(snap.queued)} queued")

    context_ok = True
    use_context = bool(snap.context_uri and not snap.context_uri.startswith("spotify:track:"))
    started = time.monotonic()
    # A snapshot taken while paused is started paused, so no sound comes out (2026-11-30: play then
    # pause played ~0.5 s, 137462 -> 138027 ms). A device that ignores it is paused and seeked below.
    start_kw = {} if snap.is_playing else {"paused": True}
    with stage("play saved song"):
        try:
            if use_context:
                await sp.play(snap.context_uri, track=snap.track.uri, position_ms=snap.position_ms,
                              **start_kw)
            else:
                await sp.play(snap.track.uri, track=None, position_ms=snap.position_ms, **start_kw)
        except Exception as e:  # context deleted or unplayable: fall back to the song itself
            context_ok = False
            out(f"context {snap.context_uri} could not be played ({type(e).__name__}); "
                "restoring the song and the queued songs only")
            await sp.play(snap.track.uri, track=None, position_ms=snap.position_ms, **start_kw)

    async def loaded_saved_song() -> PlayerState | None:
        st = None
        for _ in range(10):
            raw, st = await read_state(sp, need_active=False)
            if st.track and st.track.uri == snap.track.uri:
                break
            await asyncio.sleep(1)
        return st

    st = await loaded_saved_song()
    if use_context and context_ok and (not st or not st.track or st.track.uri != snap.track.uri):
        # The context played but started another song (the saved one was queued by hand and is not
        # in the context): take the same fallback as a context that cannot be played.
        context_ok = False
        out(f"context {snap.context_uri} loaded {st.track.uri if st and st.track else 'nothing'} "
            "instead of the saved song; restoring the song and the queued songs only")
        with stage("play saved song"):
            await sp.play(snap.track.uri, track=None, position_ms=snap.position_ms, **start_kw)
        st = await loaded_saved_song()
    if not st or not st.track or st.track.uri != snap.track.uri:
        raise StageError("play saved song", StateError("player did not load the saved song"))
    if not snap.is_playing:
        with stage("pause"):
            await sp.pause()
            raw, st = await read_state(sp, need_active=False)  # position moved until the pause landed
    # Paused: put it back on the exact saved position (no sound, so a seek costs nothing).
    if (st.position_ms != snap.position_ms if not snap.is_playing
            else abs(st.position_ms - snap.position_ms) > position_tolerance_ms):
        with stage("seek"):
            await sp.seek(snap.position_ms)

    with stage("options"):
        if st.shuffle != snap.shuffle:
            await sp.shuffle(snap.shuffle)
        if st.repeat_mode != snap.repeat:
            await sp.repeat(snap.repeat)

    kept: list[PlaybackTrack] = []
    refused = ""
    for attempt in range(1 + SET_QUEUE_RETRIES):
        try:
            with stage("set queue"):
                # Built from a FRESH read on every attempt: the write replaces the whole list,
                # so a retry is the same idempotent request against the state as it is now.
                raw, st = await read_state(sp, need_active=False)
                context_rest = [t for t in st.next_tracks if t.provider != "queue"]
                kept = _kept_since_park(st, want)
                if [t.uri for t in queued(st)] != [*want, *(t.uri for t in kept)]:
                    # The write replaces the whole list from this read: never send it when the
                    # read may hide part of the queue or the result could not be confirmed.
                    problem = restore_tail_problem(st, len(want) + len(kept), sp.queue_cap)
                    if problem:
                        refused = (f"set queue: nothing written; the queue may be longer than what "
                                   f"Spotify showed ({problem}). The queue was left as it is; "
                                   f"the snapshot {path.name} is kept.")
                        kept = []
                    else:
                        await sp.set_queue([*want, *kept, *context_rest])
            break
        except StageError as e:
            if attempt >= SET_QUEUE_RETRIES or not _refused(e.__cause__):
                raise
            # 2026-11-28 bench: the first set_queue right after play/pause got HTTP 403, the same
            # restore run again a minute later passed. A refused request changed nothing.
            out(f"note: {e}; retrying once in {SET_QUEUE_RETRY_S:g} s")
            await asyncio.sleep(SET_QUEUE_RETRY_S)
    if refused:
        out(refused)
    extras = [t.uri for t in kept if is_real_track(t.uri)]

    got: list[str] = []
    for _ in range(1 if refused else 5):
        raw, st = await read_state(sp, need_active=False)
        if refused:  # none of the saved songs were put back
            break
        got = [t.uri for t in queued(st) if is_real_track(t.uri)][: len(want)]
        if got == want:
            break
        await asyncio.sleep(1)
    pos = st.position_ms if st else -1
    out(f"track: {st.track.uri if st and st.track else '-'} (saved {snap.track.uri}); "
        f"position {pos}ms (saved {snap.position_ms}ms); queued {len(got)}/{len(want)} in order: "
        f"{'yes' if got == want else 'no'}"
        + ("" if context_ok else "; context NOT restored"))
    if extras:
        out(f"kept {len(extras)} song(s) queued since the park, after the restored ones: " + ", ".join(extras))
    problems = []
    if refused:
        problems.append("set queue: not written (queue end not confirmed)")
    elif got != want:
        problems.append("set queue: queued songs differ from the snapshot")
    if not st or not st.track or st.track.uri != snap.track.uri:
        problems.append("play saved song: a different song is loaded")
    else:
        drift = int((time.monotonic() - started) * 1000) if snap.is_playing else 0
        if not snap.position_ms - position_tolerance_ms <= pos <= snap.position_ms + position_tolerance_ms + drift:
            problems.append(f"seek: position {pos}ms, saved {snap.position_ms}ms")
        if st.is_playing != snap.is_playing:
            problems.append(f"{'play' if snap.is_playing else 'pause'}: playing={st.is_playing}, "
                            f"saved playing={snap.is_playing}")
    if problems:
        out("restore incomplete: " + "; ".join(problems))
    return 0 if not problems else 1


# ---------------------------------------------------------------------------- list
def list_parked(out: Out) -> int:
    files = list_snapshots()
    if not files:
        out("no parked states")
        return 0
    for p in files:
        try:
            s = Snapshot.from_json(p.read_text())
        except Exception as e:
            out(f"{p.name}: unreadable ({type(e).__name__})")
            continue
        out(f"{p.stem}  {s.track.name or s.track.uri} - {s.track.artist}  "
            f"queued={len(s.queued)} context={len(s.upcoming) - len(s.queued)}  "
            f"{s.playlist_url or '(no playlist)'}")
    return 0
