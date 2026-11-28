import io
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

import net  # noqa: E402


def reply(payload):
    """What urlopen hands back for a JSON body: a readable context manager with headers."""
    body = io.BytesIO(json.dumps(payload).encode())
    body.headers = {}
    return body


def http_error(code, headers=None):
    return urllib.error.HTTPError("https://example.test/", code, "", headers or {}, None)


class Fetch(unittest.TestCase):
    acting = False

    def setUp(self):
        # Each case keeps its pacing record in a folder of its own, and runs on a clock of its own, which waiting moves forward.
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.clock, self.sleeps = [1_800_000_000.0], []

        def sleep(pause):
            self.sleeps.append(pause)
            self.clock[0] += max(pause, 0)
        for target, name, stand_in in ((net, "PACE_FILE", Path(folder.name) / "pace.json"), (net.time, "time", lambda: self.clock[0]), (net.time, "sleep", sleep)):
            patch = mock.patch.object(target, name, stand_in)
            patch.start()
            self.addCleanup(patch.stop)

    def record(self, host="example.test"):
        return json.loads(net.PACE_FILE.read_text())[host]

    def fetch(self, *outcomes, fresh=True, **options):
        """Call fetch with urlopen yielding `outcomes` in turn; returns (result or raised error, attempts, waits in whole seconds)."""
        queue = list(outcomes)
        self.sleeps.clear()
        if fresh:
            net.PACE_FILE.unlink(missing_ok=True)  # every host starts free

        def urlopen(request, timeout):
            outcome = queue.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return reply(outcome)

        with mock.patch.object(net.urllib.request, "urlopen", urlopen), mock.patch.object(net, "GAP", 0), mock.patch.object(net, "ACCOUNT_GAP", 0):
            try:
                result = net.fetch("https://example.test/", acting=self.acting, **options)
            except Exception as error:
                result = error
        return result, len(outcomes) - len(queue), [round(pause) for pause in self.sleeps if pause > 0.5]

    def test_a_request_that_got_no_reply_is_tried_again(self):
        result, attempts, _ = self.fetch(urllib.error.URLError("name lookup failed"), ConnectionResetError(), {"ok": 1})
        self.assertEqual((result, attempts), ({"ok": 1}, 3))

    def test_it_gives_up_after_four_attempts_and_names_the_call(self):
        result, attempts, _ = self.fetch(*[urllib.error.URLError("down")] * 5)
        self.assertEqual(str(result), "example.test/ could not be reached (down)")
        self.assertIsInstance(result.__cause__, urllib.error.URLError)
        self.assertEqual(attempts, 4)

    def test_a_throttled_host_is_left_alone_as_long_as_it_asks(self):
        result, attempts, waits = self.fetch(http_error(429, {"retry-after": "7"}), {"ok": 1})
        self.assertEqual((result, attempts, waits), ({"ok": 1}, 2, [7]))
        self.assertEqual(self.record()["strikes"], 0)  # a host that answers again is no longer counted as throttling

    def test_a_request_made_for_an_account_is_never_repeated(self):
        self.acting = True
        result, attempts, waits = self.fetch(http_error(429, {"retry-after": "7"}), {"ok": 1})
        self.assertRegex(str(result), r"^example.test is throttling, after 1 request in five minutes, and is left alone until \d\d:\d\d$")
        self.assertEqual((result.status, attempts, waits), (429, 1, []))
        result, attempts, _ = self.fetch(urllib.error.URLError("down"), {"ok": 1})
        self.assertEqual(attempts, 1)

    def test_requests_to_one_host_are_spaced_and_an_account_s_more_widely(self):
        began, taken = self.clock[0], []
        for gap in (net.GAP, net.GAP, net.ACCOUNT_GAP, net.GAP):
            net._wait_turn("example.test", gap)
            taken.append(self.clock[0] - began)
        self.assertEqual(taken, [0.0, 1.0, 2.0, 5.0])

    def test_the_pacing_is_kept_on_disk_so_that_a_later_run_waits_its_turn_too(self):
        began = self.clock[0]
        net._wait_turn("example.test", net.GAP)
        net._hold("example.test", 30)
        kept = self.record()
        self.assertEqual((kept["count"], kept["next"] - began, kept["held"] - began, kept["recent"]), (1, 1.0, 30.0, [began]))
        self.clock[0] += 4  # as a run started four seconds later would find it
        net._wait_turn("example.test", net.GAP)
        net._wait_turn("other.test", net.GAP)
        self.assertEqual(self.sleeps, [0.0, 26.0, 0.0])

    def test_a_host_is_asked_only_so_often_in_an_hour(self):
        with mock.patch.object(net, "HOURLY", 3), mock.patch.object(net, "ACCOUNT_HOURLY", 1):
            net._wait_turn("example.test", 0, acting=True)
            with self.assertRaisesRegex(RuntimeError, r"example.test has been asked 1 times within the hour for your account, the most this tool asks; it may be asked again from \d\d:\d\d"):
                net._wait_turn("example.test", 0, acting=True)
            net._wait_turn("example.test", 0)
            net._wait_turn("example.test", 0)
            with self.assertRaisesRegex(RuntimeError, "example.test has been asked 3 times within the hour, the most this tool asks"):
                net._wait_turn("example.test", 0)
            self.clock[0] += 3600
            net._wait_turn("example.test", 0, acting=True)  # a new hour

    def test_a_host_is_asked_only_so_often_in_five_minutes(self):
        # A refusal by the tool itself, before the host has cause for one: the lookup fails at once and says from when it can be made.
        began = self.clock[0]
        with mock.patch.dict(net.CEILING, {"example.test": 3}):
            for _ in range(3):
                net._wait_turn("example.test", net.GAP)
            with self.assertRaisesRegex(RuntimeError, r"^example.test has been asked 3 times within five minutes, the most this tool asks it; it may be asked again from \d\d:\d\d$"):
                net._wait_turn("example.test", net.GAP)
            self.assertEqual(self.record()["count"], 3)  # a refused turn is not counted as a request
            self.clock[0] = began + net.WINDOW - 10      # room is now a short wait away, which is waited
            net._wait_turn("example.test", net.GAP)
            self.assertEqual(self.clock[0], began + net.WINDOW)
        net._wait_turn("other.test", net.GAP)            # a host with no figure has no ceiling until it throttles

    def test_a_throttle_teaches_a_lower_ceiling_which_is_kept_for_a_day(self):
        for _ in range(40):
            net._wait_turn("example.test", net.GAP)
        self.assertIsNone(net._struck("example.test", "", final=False))
        learned = self.record()["learned"]
        self.assertEqual((learned["ceiling"], learned["after"]), (30, 40))
        self.clock[0] += 60
        with self.assertRaisesRegex(RuntimeError, "example.test has been asked 30 times within five minutes"):
            net._wait_turn("example.test", net.GAP)
        self.clock[0] += net.LEARNED_FOR
        net._wait_turn("example.test", net.GAP)

    def test_a_learned_ceiling_stays_under_the_known_one_and_over_a_floor(self):
        with mock.patch.dict(net.CEILING, {"example.test": 75, "small.test": 75}):
            for _ in range(60):
                net._wait_turn("example.test", net.GAP)
            for _ in range(4):
                net._wait_turn("small.test", net.GAP)
            net._struck("example.test", "", final=False)
            net._struck("small.test", "", final=False)
        self.assertEqual((self.record()["learned"]["ceiling"], self.record("small.test")["learned"]["ceiling"]), (45, net.LEARNED_FLOOR))

    def test_a_request_waiting_its_turn_does_not_fire_into_a_host_that_began_to_throttle(self):
        # Six lookups wait in line a second apart. The first is answered 429: the others hold their fire until the wait is over, and one asks at a time.
        began, woke = self.clock[0], []
        net._wait_turn("example.test", net.GAP)            # the request that will be refused

        def sleep(pause):                                  # while the next one sleeps towards its turn, the refusal arrives
            self.clock[0] += max(pause, 0)
            woke.append(self.clock[0] - began)
            if len(woke) == 1:
                net._struck("example.test", "", final=False)
        with mock.patch.object(net.time, "sleep", sleep):
            struck = net._wait_turn("example.test", net.GAP)
        self.assertEqual((struck, woke), (1, [1.0, 5.0]))   # its turn at one second went unused; it asked when the four-second hold was over
        self.assertEqual([moment - began for moment in self.record()["recent"]], [0.0, 5.0])

    def test_a_host_that_throttles_four_times_running_is_left_alone_by_this_run_and_the_next(self):
        result, attempts, waits = self.fetch(*[http_error(429)] * 4, {"ok": 1})
        self.assertRegex(str(result), r"^example.test is throttling, after 1 request in five minutes, and is left alone until \d\d:\d\d$")
        self.assertEqual((attempts, waits), (4, [4, 12, 36]))
        sent = []
        with mock.patch.object(net.urllib.request, "urlopen", lambda request, timeout: sent.append(request)):
            for _ in range(3):  # as later lookups of this run, or a run started afterwards, would ask
                with self.assertRaisesRegex(RuntimeError, "is throttling, after 1 request in five minutes, and is left alone until"):
                    net.fetch("https://example.test/")
        self.assertEqual(sent, [])
        self.clock[0] += net.REST + 1
        result, attempts, _ = self.fetch({"ok": 1}, fresh=False)
        self.assertEqual((result, attempts), ({"ok": 1}, 1))

    def test_refusals_are_counted_for_the_host_whichever_requests_they_meet(self):
        # Three different requests each refused once count as three in a row, and the fourth refusal rests the host.
        for expected_hold in (4, 12, 36):
            result, _, _ = self.fetch(http_error(429), fresh=False, patient=False)
            self.assertEqual(str(result), "example.test/ answered 429")
            self.assertEqual(round(self.record()["held"] - self.clock[0]), expected_hold)
        result, _, _ = self.fetch(http_error(429), fresh=False, patient=False)
        self.assertIn("is left alone until", str(result))

    def test_a_refused_turn_stops_the_request_before_it_is_sent(self):
        with mock.patch.object(net, "HOURLY", 0):
            result, attempts, _ = self.fetch({"ok": 1})
        self.assertEqual((type(result), attempts), (RuntimeError, 0))

    def test_a_record_cut_short_by_a_stopped_run_is_started_again(self):
        net.PACE_FILE.write_text('{"example.test": {"since": 1')
        net._wait_turn("example.test", net.GAP)
        self.assertEqual(self.record()["count"], 1)

    def test_a_reply_with_nothing_in_it_is_an_empty_answer_and_one_that_is_not_json_names_its_call(self):
        def answering(raw):
            body = io.BytesIO(raw)
            body.headers = {}
            return lambda request, timeout: body
        for nothing in (b"", b"null"):
            with mock.patch.object(net.urllib.request, "urlopen", answering(nothing)):
                self.assertEqual(net.fetch("https://example.test/logout"), {})
        with mock.patch.object(net.urllib.request, "urlopen", answering(b"<html>busy</html>")), \
                self.assertRaisesRegex(RuntimeError, r"^example.test/logout answered with something that is not JSON$"):
            net.fetch("https://example.test/logout")

    def test_a_request_whose_failure_is_the_answer_is_made_once(self):
        result, attempts, _ = self.fetch(http_error(503), {"ok": 1}, patient=False)
        self.assertEqual((str(result), attempts), ("example.test/ answered 503", 1))

    def test_a_refusal_is_not_retried(self):
        result, attempts, _ = self.fetch(http_error(403), {"ok": 1})
        self.assertEqual((str(result), result.__cause__.code, attempts), ("example.test/ answered 403", 403, 1))


if __name__ == "__main__":
    unittest.main()
