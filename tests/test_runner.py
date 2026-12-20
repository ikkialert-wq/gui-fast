import ctypes
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import gui_fast as g

SAMPLE = Path("examples/smoke.json")


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=".")
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.path = str(self.folder / "attempts.json")

    def ledger(self, sha="a"):
        return g.locked_ledger(self.path, "demo", sha)

    def test_f1_process_exclusion_and_release(self):
        code = """
import gui_fast as g, sys
try:
    with g.locked_ledger(sys.argv[1], 'demo', 'a') as ledger:
        ledger.reserve_click('x', 3)
except g.LedgerError as error:
    sys.exit(10 if 'busy' in str(error) else 11)
"""
        command = [sys.executable, "-B", "-c", code, self.path]
        with self.ledger() as ledger:
            for _ in range(2):
                ledger.reserve_click("x", 3)
            self.assertEqual(subprocess.run(command, timeout=10).returncode, 10)
        subprocess.run(command, timeout=10, check=True)
        with self.ledger() as ledger:
            with self.assertRaises(g.ClickLimitError):
                ledger.reserve_click("x", 3)
            self.assertEqual(ledger.loaded_clicks["x"]["clicks_reserved"], 3)

    def test_restart_boundary(self):
        for expected in [True, True, False]:
            with self.ledger() as ledger:
                self.assertEqual(ledger.reserve_restart("x", 2), expected)

    def launch_failure(self, windows, message, slow=False):
        c = Mock(app={"launch": "dummy", "ready": {"name": "ready"}})
        c.until.return_value = -1
        c.window_candidates.side_effect = [[], windows]
        c.find_now.return_value = None
        with patch.object(g.subprocess, "Popen") as start, patch.object(g, "owner_check", return_value={"ok": True}):
            child = start.return_value
            child.poll.return_value = None
            if slow:
                child.wait.side_effect = [subprocess.TimeoutExpired("dummy", 2), 0]
            with self.assertRaisesRegex(g.StepError, message):
                g.a_launch(c, {})
            child.terminate.assert_called_once()
            self.assertTrue(child.wait.called)
            self.assertEqual(child.kill.call_count, int(slow))

    def test_f2_ambiguous(self):
        self.launch_failure([(1, None), (2, None)], "ambiguous")

    def test_f2_timeout(self):
        self.launch_failure([], "no window", True)

    def test_f2_ready(self):
        self.launch_failure([(1, Mock())], "not ready")

    def test_f3_bad_state_returns_json(self):
        result = self.folder / "result.json"
        args = ["gui_fast.py", str(SAMPLE), str(result), "--ledger-dir", str(self.folder)]
        for bad in [{"steps": {"x": 5}}, {"runs": True}, {"history": {}}, {"sha_changes": 1},
                    {"restarts": -1}, {"steps": {"x": {"clicks_reserved": -1}}}]:
            raw = json.dumps({"request_id": "demo", "steps": {}, "restarts": 0, **bad})
            Path(self.path).write_text(raw)
            result.unlink(missing_ok=True)
            with patch.object(sys, "argv", args), patch.object(sys, "stdout", io.StringIO()), patch.object(g, "initialize_uia") as init:
                self.assertEqual(g.main(), 1)
                init.assert_not_called()
            data = g.load_strict(result)
            self.assertIn("ledger", data["error"])
            self.assertEqual(data["executed_steps"], 0)
            self.assertEqual(Path(self.path).read_text(), raw)

    def test_f4_partial(self):
        for released in [0, 1]:
            events = []

            def send(n, pointer, size):
                inputs = ctypes.cast(pointer, ctypes.POINTER(g.INPUT))
                events.append([inputs[i].u.mi.dwFlags for i in range(n)])
                return 1 if n == 2 else released

            with patch.object(g, "u32", SendInput=send):
                with self.assertRaisesRegex(g.StepError, f"LEFTUP accepted {released}/1"):
                    g.send_click()
            self.assertEqual(events, [[2, 4], [4]])

    def test_f4_no_extra_release(self):
        for n in [0, 2]:
            with patch.object(g, "u32") as api:
                api.SendInput.return_value = n
                self.assertEqual(g.send_click(), n)
                api.SendInput.assert_called_once()

    def test_f5_keep_newest(self):
        with self.ledger() as ledger:
            ledger.d["sha_changes"] = [{"to": i} for i in range(220)]
            ledger.save()
        with self.ledger("b") as ledger:
            ledger.begin_run("test")
        with self.ledger("b") as ledger:
            changes = ledger.d["sha_changes"]
            self.assertEqual(len(changes), 200)
            self.assertEqual(changes[0]["to"], 21)
            self.assertEqual(changes[-1]["to"], "b")

    def test_sample_and_limits(self):
        sample = g.load_strict(SAMPLE)
        self.assertFalse(g.validate(sample)[0])
        errors, limits = g.validate(dict(sample, max_retries=99, deadline_sec=999))
        self.assertFalse(errors)
        self.assertEqual(limits["max_retries"]["effective"], 2)
        self.assertEqual(limits["deadline_sec"]["effective"], 300)
        for rid in ["", "../x", "x\n", "a"*65]:
            self.assertTrue(g.validate(dict(sample, request_id=rid))[0])

    def test_duplicate_keys(self):
        Path(self.path).write_text('{"x":1,"x":2}')
        with self.assertRaises(ValueError):
            g.load_strict(self.path)
