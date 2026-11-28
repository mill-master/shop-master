"""HTTP for the platform adapters: JSON in and out, paced and counted per host across runs, patient when throttled or cut off."""

import base64
import gzip
import json
import os
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode, urlsplit

try:
    import fcntl
except ImportError:  # Windows has no file locks of this kind; there the pacing holds within one run
    fcntl = None

# Seconds between two requests to one host. One a second is well under what the platforms' own pages send while loading; at three a second Glovo answered 429 in most gathers.
GAP = 1.0
# A request made for a signed-in account keeps a wider berth, and is made once: the first throttle or refusal is taken as the answer.
ACCOUNT_GAP = 3.0
# The most one host is asked in an hour, and the most of that for a signed-in account. They are this tool's own restraint; no platform publishes a figure.
HOURLY = 300
ACCOUNT_HOURLY = 40
# The most one host is asked in any five minutes. Glovo's figure comes from what was seen of it: after a day unasked it answered 429 to the 43rd request
# of 84 seconds, and nothing in its replies states a limit. A host with no figure gets one when it first throttles.
WINDOW = 300
CEILING = {"api.glovoapp.com": 30}
# A host that throttles is from then on asked at most this share of what it had been asked in the five minutes before, for a day, and never under the floor.
LEARNED_SHARE, LEARNED_FOR, LEARNED_FLOOR = 0.75, 86400, 15
# Seconds a request waits for room under the five-minute ceiling. A longer wait is refused with the time from which the host may be asked,
# so that a run ends while the shopper is still there.
PATIENCE = 20
RETRY_ON = (429, 502, 503, 504)
ATTEMPTS = 4
# Seconds a host is left alone once it has answered 429 that many times running. Trying on would add to the load it is refusing.
REST = 600
# What has been asked of each host and when it may next be asked. It is kept on disk so that runs one after another, or side by side, pace themselves as one.
PACE_FILE = Path.home() / ".cache" / "shop-master" / "pace.json"

_lock = threading.Lock()


@contextmanager
def _pace(host):
    """One host's pacing record, held against other threads and other runs while it is read and amended."""
    PACE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with _lock, os.fdopen(os.open(PACE_FILE, os.O_RDWR | os.O_CREAT, 0o600), "r+") as kept:
        if fcntl:
            fcntl.flock(kept, fcntl.LOCK_EX)
        try:
            record = json.loads(kept.read() or "{}")
        except ValueError:  # a run was stopped while writing it
            record = {}
        try:
            yield record.setdefault(host, {})
        finally:  # what was amended is kept also when the turn is refused
            kept.seek(0)
            kept.truncate()
            json.dump(record, kept)


def _throttled(host, asked):
    """The refusal raised while `host` is being left alone, with what it had been asked when it began to throttle."""
    after = (asked.get("learned") or {}).get("after")
    seen = f", after {after} request{'s' if after != 1 else ''} in five minutes," if after else ""
    refusal = RuntimeError(f"{host} is throttling{seen} and is left alone until {time.strftime('%H:%M', time.localtime(asked['resting']))}")
    refusal.status, refusal.reply = 429, None
    return refusal


def _ceiling(host, asked, now):
    """The most `host` is asked in five minutes: its known figure, lowered by what a throttle taught within the last day."""
    learned, known = asked.get("learned"), CEILING.get(host)
    if learned and now - learned["at"] < LEARNED_FOR:
        return min(learned["ceiling"], known or learned["ceiling"])
    return known


def _wait_turn(host, gap, acting=False):
    """Take the next free moment on `host` and wait for it. Returns how many times running the host has answered 429.

    Refuses while the host is being left alone, once it has been asked as often as this tool asks in an hour, and when room under its five-minute ceiling is more than a short wait away.
    """
    counted = False
    while True:
        with _pace(host) as asked:
            now = time.time()
            if asked.get("resting", 0) > now:
                raise _throttled(host, asked)
            if not counted:
                if "since" not in asked or now - asked["since"] >= 3600:
                    asked.update(since=now, count=0, for_account=0)
                if asked["count"] >= HOURLY or (acting and asked["for_account"] >= ACCOUNT_HOURLY):
                    whose, most = (" for your account", ACCOUNT_HOURLY) if asked["count"] < HOURLY else ("", HOURLY)
                    again = time.strftime("%H:%M", time.localtime(asked["since"] + 3600))
                    raise RuntimeError(f"{host} has been asked {most} times within the hour{whose}, the most this tool asks; it may be asked again from {again}")
            recent = [moment for moment in asked.get("recent", []) if moment > now - WINDOW]
            slot = max(now, asked.get("next", 0), asked.get("held", 0))
            ceiling = _ceiling(host, asked, now)
            if ceiling and len(recent) >= ceiling:
                room = recent[-ceiling] + WINDOW  # when the oldest of that many requests is five minutes old
                if room - now > PATIENCE:
                    asked["recent"] = recent
                    again = time.strftime("%H:%M", time.localtime(room + 59))
                    raise RuntimeError(f"{host} has been asked {ceiling} times within five minutes, the most this tool asks it; it may be asked again from {again}")
                slot = max(slot, room)
            if not counted:
                asked["count"] += 1
                asked["for_account"] += bool(acting)
                counted = True
            asked["next"] = slot + gap
            asked["recent"] = recent + [slot]
        time.sleep(slot - now)
        with _pace(host) as asked:
            now = time.time()
            if asked.get("resting", 0) <= now and asked.get("held", 0) <= now:
                return asked.get("strikes", 0)
            # The host refused another request while this one waited for its turn. The turn goes unused: this request takes a later one, or is refused if the host now rests.
            asked["recent"] = [moment for moment in asked.get("recent", []) if moment != slot]


def _hold(host, seconds):
    """Keep every thread and every run off `host` for a while, those already waiting for their turn included."""
    with _pace(host) as asked:
        asked["held"] = max(asked.get("held", 0), time.time() + seconds)


def _struck(host, wait, final):
    """Note that `host` answered 429. Returns its record when it is now to be left alone, and None when it is held for a while.

    The hold grows with each refusal in a row, whichever requests they met, so that a throttling host is asked once a hold and not once for every waiting request. The first refusal in a row also teaches a ceiling: a share of what the host had been asked in the five minutes before.
    """
    with _pace(host) as asked:
        now = time.time()
        asked["strikes"] = asked.get("strikes", 0) + 1
        if asked["strikes"] == 1:
            sent = sum(1 for moment in asked.get("recent", []) if now - WINDOW < moment <= now)
            most = min(int(sent * LEARNED_SHARE), _ceiling(host, asked, now) or sent)
            asked["learned"] = {"ceiling": max(LEARNED_FLOOR, most), "after": sent, "at": now}
        if final or asked["strikes"] >= ATTEMPTS:
            asked.update(resting=now + REST, strikes=0)
            return dict(asked)
        asked["held"] = max(asked.get("held", 0), now + (float(wait) if wait.isdigit() else 4.0 * 3 ** (asked["strikes"] - 1)))


def _settle(host):
    """A host that answers again is no longer counted as throttling."""
    with _pace(host) as asked:
        asked["strikes"] = 0


def _reply(raw):
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode(errors="replace")[:300]


def fetch(url, headers=None, body=None, form=None, timeout=40, acting=False, patient=True):
    """GET `url`, or POST `body` as JSON or `form` as a web form when one is given. Returns the decoded JSON reply.

    `acting` marks a request made for a signed-in account, or one that signs in: it is paced more widely and never repeated, so that a throttled or refused account is left alone and a code is never sent twice. A request that is not `patient` is likewise made once: its failure is itself the answer wanted.

    A failure is raised as RuntimeError naming the host and path, with the cause chained. For a refusal it also carries the answer: `status`, and `reply` with what the host said.
    """
    data = json.dumps(body).encode() if body is not None else urlencode(form).encode() if form is not None else None
    request = urllib.request.Request(url, data=data)
    request.add_header("accept", "application/json")
    request.add_header("accept-encoding", "gzip")
    if data is not None:
        request.add_header("content-type", "application/json" if body is not None else "application/x-www-form-urlencoded")
    for name, value in (headers or {}).items():
        request.add_header(name, value)

    target = urlsplit(url)
    host, call = target.netloc, f"{target.netloc}{target.path}"
    attempts = ATTEMPTS if patient and not acting else 1
    for attempt in range(attempts):
        struck = _wait_turn(host, ACCOUNT_GAP if acting else GAP, acting)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
                if response.headers.get("content-encoding") == "gzip":
                    raw = gzip.decompress(raw)
            if struck:
                _settle(host)
            try:
                # A call that only acknowledges may answer with nothing, or with null as Wolt does when a basket is removed.
                return (json.loads(raw) if raw.strip() else None) or {}
            except ValueError as odd:
                raise RuntimeError(f"{call} answered with something that is not JSON") from odd
        except urllib.error.HTTPError as error:
            asks = error.headers.get("retry-after", "")
            if error.code == 429:
                resting = _struck(host, asks, final=acting)
                if resting:
                    raise _throttled(host, resting) from error
            if error.code not in RETRY_ON or attempt == attempts - 1:
                refusal = RuntimeError(f"{call} answered {error.code}")
                answer = error.read() if error.fp else b""
                refusal.status, refusal.reply = error.code, _reply(gzip.decompress(answer) if answer[:2] == b"\x1f\x8b" else answer)
                raise refusal from error
            if error.code != 429:
                _hold(host, float(asks) if asks.isdigit() else 4.0 * 3 ** attempt)
        except OSError as error:
            # No reply at all: a failed name lookup, a dropped connection, a timeout.
            if attempt == attempts - 1:
                raise RuntimeError(f"{call} could not be reached ({getattr(error, 'reason', error)})") from error
            _hold(host, 2.0 * 2 ** attempt)


def lapses(token):
    """When a signed web token stops being valid, as seconds since the epoch; 0 when it does not say."""
    try:
        claims = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4))).get("exp", 0)
    except (IndexError, ValueError):
        return 0
