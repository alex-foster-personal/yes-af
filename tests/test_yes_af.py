#!/usr/bin/env python3
"""Tests for yes_af.py against a real hub on a throwaway port and state directory.

Run: python3 tests/test_yes_af.py   (standard library only; the popup tests also need `node`)
"""
from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "yes_af.py"
PAGE = ROOT / "ui" / "popup.html"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class HubCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.port = free_port()
        cls.url = f"http://127.0.0.1:{cls.port}"
        cls.env = {**os.environ, "YES_AF_STATE": cls.tmp.name, "YES_AF_PORT": str(cls.port), "YES_AF_HUB": cls.url}
        cls.proc = subprocess.Popen([sys.executable, str(SCRIPT), "serve"], env=cls.env,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                with socket.create_connection(("127.0.0.1", cls.port), timeout=1):
                    return
            except OSError:
                time.sleep(0.1)
        cls.proc.kill()
        raise RuntimeError("hub did not start")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.proc.terminate()
        cls.proc.wait(5)
        cls.tmp.cleanup()

    def http(self, method: str, path: str, body=None, headers: dict | None = None) -> tuple[int, object]:
        """One raw request, so a test controls every header including Host."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=40)
        try:
            h = {"Content-Type": "application/json", "X-Yes-AF": "1", **(headers or {})}
            conn.request(method, path, body=None if body is None else json.dumps(body), headers=h)
            res = conn.getresponse()
            return res.status, json.loads(res.read())
        finally:
            conn.close()

    def payload(self, **kw) -> dict:
        return {"title": "Publish the draft?", "requester": "test bot", "host": "example-host",
                "harness": "shell", "session": "s1", **kw}

    def new(self, **kw) -> dict:
        code, ask = self.http("POST", "/api/asks", self.payload(**kw))
        self.assertEqual(code, 201, ask)
        return ask

    def answer(self, ask_id: str, **body) -> tuple[int, dict]:
        return self.http("POST", f"/api/asks/{ask_id}/answer", body)

    def pending(self) -> list[dict]:
        return self.http("GET", "/api/changes?rev=-2&timeout=0")[1]["pending"]

    def cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(SCRIPT), *args], env=self.env, capture_output=True,
                              text=True, timeout=60)

    def post_cli(self, *args: str) -> str:
        res = self.cli("ask", "--requester", "test bot", "--title", "Run the backup now?", *args)
        self.assertEqual(res.returncode, 0, res.stderr)
        return res.stdout.strip()


class Answers(HubCase):
    def test_each_choice_is_recorded_with_its_note(self) -> None:
        for choice in ("yes", "no", "maybe", "not_easy", "more_context"):
            code, got = self.answer(self.new()["id"], choice=choice, note=" n ")
            self.assertEqual((code, got["answer"]["choice"], got["answer"]["note"]), (200, choice, "n"))

    def test_unknown_choice_is_refused(self) -> None:
        ask = self.new()
        self.assertEqual(self.answer(ask["id"], choice="sure")[0], 400)
        self.assertEqual(self.http("GET", f"/api/asks/{ask['id']}")[1]["status"], "pending")

    def test_first_answer_stands(self) -> None:
        ask = self.new()
        self.answer(ask["id"], choice="yes")
        self.assertEqual(self.answer(ask["id"], choice="no")[0], 409)
        self.assertEqual(self.http("GET", f"/api/asks/{ask['id']}")[1]["answer"]["choice"], "yes")

    def test_score_asks_take_only_an_integer_from_0_to_10(self) -> None:
        ask = self.new(kind="score")
        for bad in ({"choice": "yes"}, {"score": 11}, {"score": 7.5}, {"score": True}):
            self.assertEqual(self.answer(ask["id"], **bad)[0], 400, bad)
        code, got = self.answer(ask["id"], score=7, note="fairly important")
        self.assertEqual((code, got["answer"]["choice"], got["answer"]["score"]), (200, "score", 7))
        self.assertEqual(self.answer(self.new()["id"], choice="yes", score=3)[0], 400)

    def test_note_alone_is_read_by_its_first_word(self) -> None:
        for note, want in (("Yes, after lunch", "yes"), ("which one?", "note"), ("not easy, let's talk", "not_easy"),
                           ("nobody told me", "note"), ("more context please", "more_context")):
            got = self.answer(self.new()["id"], choice="note", note=note)[1]
            self.assertEqual(got["answer"]["choice"], want, note)
        self.assertEqual(self.answer(self.new()["id"], choice="note", note=" ")[0], 400)
        got = self.answer(self.new(kind="score")["id"], choice="note", note="8, do it soon")[1]
        self.assertEqual((got["answer"]["choice"], got["answer"]["score"]), ("score", 8))

    def test_a_ttl_out_of_range_is_refused_not_defaulted(self) -> None:
        for ttl in (0, -1, 337):
            self.assertEqual(self.http("POST", "/api/asks", self.payload(ttl_hours=ttl))[0], 400, ttl)


class Reasks(HubCase):
    WING = [{"id": "why", "format": "md", "body": "because"}]

    def test_reask_is_round_2_and_links_back(self) -> None:
        first = self.new()
        self.answer(first["id"], choice="more_context")
        second = self.new(supersedes=first["id"], wings=self.WING, body="see [why](wing:why)")
        self.assertEqual(second["round"], 2)
        self.assertEqual(self.http("GET", f"/api/asks/{first['id']}")[1]["superseded_by"], second["id"])
        code, _ = self.http("POST", "/api/asks", self.payload(supersedes=first["id"], wings=self.WING))
        self.assertEqual(code, 409, "one ask can only be re-asked once")

    def test_reask_needs_a_wing(self) -> None:
        first = self.new()
        self.assertEqual(self.http("POST", "/api/asks", self.payload(supersedes=first["id"]))[0], 400)

    def test_a_yes_cannot_be_reasked(self) -> None:
        first = self.new()
        self.answer(first["id"], choice="yes")
        code, _ = self.http("POST", "/api/asks", self.payload(supersedes=first["id"], wings=self.WING))
        self.assertEqual(code, 409)

    def test_reasking_a_pending_ask_replaces_it(self) -> None:
        first = self.new()
        second = self.new(supersedes=first["id"], wings=self.WING)
        ids = [a["id"] for a in self.pending()]
        self.assertIn(second["id"], ids)
        self.assertNotIn(first["id"], ids)


class Wings(HubCase):
    def refused(self, **kw) -> None:
        self.assertEqual(self.http("POST", "/api/asks", self.payload(**kw))[0], 400, kw)

    def test_bad_wings_are_refused(self) -> None:
        self.refused(body="[see](wing:nope)")
        self.refused(wings=[{"id": "u", "format": "url", "url": "file:///etc/hosts"}])
        self.refused(wings=[{"id": "a", "format": "md", "body": "x", "open": "javascript:alert(1)"}])
        self.refused(wings=[{"id": "a", "format": "md", "body": "x", "width": []}])
        self.refused(wings="not a list")

    def test_links_inside_code_are_not_links(self) -> None:
        self.new(body="run `see [x](wing:nope)`",
                 wings=[{"id": "a", "format": "md", "body": "```\n[d](wing:day)\n```"}])

    def test_cli_wing_flag_loads_the_file(self) -> None:
        f = Path(self.tmp.name) / "detail.md"
        f.write_text("# Detail\nbody")
        ask_id = self.post_cli("--body", "[the detail](wing:d)", "--wing", f"d:left:md:{f}:320",
                               "--wing-open", "d=https://example.com/report")
        wing = self.http("GET", f"/api/asks/{ask_id}")[1]["wings"][0]
        self.assertEqual((wing["side"], wing["width"], wing["body"], wing["title"], wing["open"]),
                         ("left", 320, "# Detail\nbody", "the detail", "https://example.com/report"))

    def test_cli_reports_bad_input_without_a_traceback(self) -> None:
        for extra in (["--wing", "d:left:md:/no/such/file"], ["--wing-open", "zz=https://example.com"]):
            res = self.cli("ask", "--requester", "t", "--title", "x", *extra)
            self.assertEqual(res.returncode, 2, res.stderr)
            self.assertNotIn("Traceback", res.stderr)


class Access(HubCase):
    def test_post_needs_the_custom_header(self) -> None:
        code, _ = self.http("POST", "/api/asks", self.payload(), headers={"X-Yes-AF": "0"})
        self.assertEqual(code, 403)

    def test_a_foreign_host_name_is_refused(self) -> None:
        """DNS rebinding: a web page whose own name resolves to 127.0.0.1."""
        for method, path in (("GET", "/api/asks"), ("POST", "/api/asks")):
            code, _ = self.http(method, path, self.payload() if method == "POST" else None,
                                headers={"Host": f"rebind.example.com:{self.port}"})
            self.assertEqual(code, 403, method)
        self.assertEqual(self.http("GET", "/api/health", headers={"Host": f"localhost:{self.port}"})[0], 200)

    def test_proxied_requests_are_refused(self) -> None:
        self.assertEqual(self.http("GET", "/api/asks", headers={"X-Forwarded-For": "192.0.2.9"})[0], 403)

    def test_the_card_cannot_be_framed(self) -> None:
        with urllib.request.urlopen(self.url + "/popup", timeout=5) as r:
            self.assertEqual(r.headers["Content-Security-Policy"], "frame-ancestors 'none'")
            self.assertEqual(r.headers["X-Frame-Options"], "DENY")

    def test_an_id_cannot_name_another_route(self) -> None:
        ask_id = self.post_cli()
        self.assertEqual(self.cli("cancel", f"{ask_id}/snooze?").returncode, 1)
        row = self.http("GET", f"/api/asks/{ask_id}")[1]
        self.assertEqual((row["status"], row["snoozed_until"]), ("pending", 0.0))

    def test_non_object_bodies_are_refused(self) -> None:
        self.assertEqual(self.http("POST", "/api/asks", ["x"])[0], 400)

    def test_an_environment_proxy_is_not_used_for_the_hub(self) -> None:
        env = {**self.env, "http_proxy": "http://127.0.0.1:1", "no_proxy": ""}
        res = subprocess.run([sys.executable, str(SCRIPT), "list"], env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(res.returncode, 0, res.stderr)


class Cli(HubCase):
    def test_wait_returns_the_answer_with_exit_0(self) -> None:
        ask_id = self.post_cli()
        waiter = subprocess.Popen([sys.executable, str(SCRIPT), "wait", ask_id, "--timeout", "20"], env=self.env,
                                  stdout=subprocess.PIPE, text=True)
        time.sleep(0.5)
        self.assertEqual(self.cli("answer", ask_id, "maybe", "--note", "after lunch").returncode, 0)
        out, _ = waiter.communicate(timeout=20)
        self.assertEqual(waiter.returncode, 0)
        got = json.loads(out)
        self.assertEqual((got["choice"], got["note"], got["via"]), ("maybe", "after lunch", "cli"))

    def test_exit_codes_say_what_happened(self) -> None:
        ask_id = self.post_cli()
        self.assertEqual(self.cli("wait", ask_id, "--timeout", "1").returncode, 4)
        self.cli("cancel", ask_id)
        self.assertEqual(self.cli("wait", ask_id, "--timeout", "2").returncode, 5)
        self.assertEqual(self.cli("get", "nosuchask").returncode, 1)
        down = self.cli("--hub", f"http://127.0.0.1:{free_port()}", "wait", "x", "--timeout", "1")
        self.assertEqual((down.returncode, down.stdout), (3, ""))

    def test_score_round_trip(self) -> None:
        ask_id = self.post_cli("--kind", "score")
        self.assertEqual(self.cli("answer", ask_id, "yes", "--score", "9").returncode, 2)
        self.assertEqual(self.cli("answer", ask_id, "score", "--score", "9").returncode, 0)
        self.assertEqual(json.loads(self.cli("wait", ask_id, "--timeout", "2").stdout)["score"], 9)

    def test_mcp_ask_waits_for_the_choice_and_offers_no_answer_tool(self) -> None:
        proc = subprocess.Popen([sys.executable, str(SCRIPT), "mcp"], env=self.env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True)

        def call(msg: dict) -> dict:
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()
            return json.loads(proc.stdout.readline())

        def answer_soon() -> None:
            for _ in range(100):
                hit = [a for a in self.pending() if a["title"] == "mcp question?"]
                if hit:
                    self.answer(hit[0]["id"], choice="yes")
                    return
                time.sleep(0.1)

        try:
            init = call({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            self.assertEqual(init["result"]["serverInfo"]["name"], "yes-af")
            names = [t["name"] for t in call({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]]
            self.assertNotIn("approve_answer", names)
            threading.Thread(target=answer_soon).start()
            res = call({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "approve_ask",
                        "arguments": {"title": "mcp question?", "requester": "test bot", "wait_seconds": 15}}})
            self.assertEqual(json.loads(res["result"]["content"][0]["text"])["choice"], "yes")
            bad = call({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                        "params": {"name": "approve_ask", "arguments": {"requester": "t"}}})
            self.assertTrue(bad["result"]["isError"])
            self.assertIn("title", bad["result"]["content"][0]["text"])
        finally:
            proc.stdin.close()
            proc.wait(5)
            proc.stdout.close()


class Queue(HubCase):
    def test_listening_follows_a_live_waiter(self) -> None:
        ask = self.new()

        def live() -> bool:
            return [a for a in self.pending() if a["id"] == ask["id"]][0]["listening"]

        self.assertFalse(live())
        waiter = subprocess.Popen([sys.executable, str(SCRIPT), "wait", ask["id"], "--timeout", "3"], env=self.env,
                                  stdout=subprocess.DEVNULL)
        time.sleep(0.8)
        self.assertTrue(live())
        waiter.wait(10)
        self.assertTrue(live(), "still inside the grace window")

    def test_urgent_first_and_snoozed_hidden(self) -> None:
        normal = self.new()
        urgent = self.new(urgency="now")
        self.assertEqual(self.pending()[0]["id"], urgent["id"])
        self.http("POST", f"/api/asks/{normal['id']}/snooze", {"minutes": 5})
        self.assertNotIn(normal["id"], [a["id"] for a in self.pending()])

    def test_long_poll_wakes_on_a_new_ask(self) -> None:
        rev = self.http("GET", "/api/health")[1]["rev"]
        started = time.time()
        timer = threading.Timer(0.4, lambda: self.new(title="wake up?"))
        timer.start()
        res = self.http("GET", f"/api/changes?rev={rev}&timeout=10")[1]
        timer.join()
        self.assertLess(time.time() - started, 5)
        self.assertIn("wake up?", [a["title"] for a in res["pending"]])

    def test_every_transition_is_logged(self) -> None:
        answered, dropped, replaced = self.new(), self.new(), self.new()
        self.http("POST", f"/api/asks/{answered['id']}/snooze", {"minutes": 5})
        self.answer(answered["id"], choice="no")
        self.http("POST", f"/api/asks/{dropped['id']}/cancel", {})
        self.new(supersedes=replaced["id"], wings=[{"id": "why", "format": "md", "body": "because"}])
        lines = [json.loads(x) for x in (Path(self.tmp.name) / "events.jsonl").read_text().splitlines()]
        for ask, want in ((answered, ["created", "snoozed", "answered"]), (dropped, ["created", "cancelled"]),
                          (replaced, ["created", "superseded"])):
            self.assertEqual([x["event"] for x in lines if x["id"] == ask["id"]], want)

    def test_quiet_reaches_the_popup(self) -> None:
        ask_id = self.post_cli("--quiet")
        self.assertIs([a for a in self.pending() if a["id"] == ask_id][0]["quiet"], True)
        self.assertEqual(self.http("POST", "/api/asks", self.payload(quiet="yes"))[0], 400)

    def test_the_popup_page_is_served(self) -> None:
        with urllib.request.urlopen(self.url + "/popup", timeout=5) as r:
            self.assertEqual(r.read(), PAGE.read_bytes())


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class Page(unittest.TestCase):
    """The page's script, checked without a browser."""

    def script(self) -> str:
        return PAGE.read_text("utf-8").split("<script>\n", 1)[1].rsplit("</script>", 1)[0]

    def node(self, source: str) -> str:
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "page.js"
            f.write_text(source, "utf-8")
            res = subprocess.run(["node", str(f)], capture_output=True, text=True, timeout=30, cwd=d)
        self.assertEqual(res.returncode, 0, res.stderr)
        return res.stdout

    def test_script_parses(self) -> None:
        self.node(f"new Function({json.dumps(self.script())});")

    def test_markdown_never_lets_agent_text_add_tags(self) -> None:
        js = self.script()
        renderer = js[js.index("function esc("):js.index("const WING_CSS")]
        hostile = '<img src=x onerror=alert(1)>\n`<b>`\n[x](javascript:alert(1))\n[y](https://example.com/"onmouseover="z)'
        out = self.node(renderer + f"\nprocess.stdout.write(md({json.dumps(hostile)}));")
        self.assertNotIn("<img", out)
        self.assertNotIn('href="javascript', out)
        self.assertNotIn('"onmouseover="', out)
        self.assertIn("&lt;img", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
