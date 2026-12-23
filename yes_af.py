#!/usr/bin/env python3
"""yes-af: put a program's yes/no/maybe question in front of a person. Hub, CLI and MCP server.

An agent posts an ASK (a title, a short markdown body, optional side panels called wings) and waits.
The popup (Yes-af.app, or any browser) shows it as a card. The person picks an answer and the
waiting agent gets it back.

    yes_af.py serve                       run the hub on 127.0.0.1
    yes_af.py ask --requester R --title T [--body MD] [--wing id:side:format:source[:width]] --wait
    yes_af.py wait ID [--timeout 600]     0 answered, 4 still pending, 5 closed without an answer
    yes_af.py answer ID yes|no|maybe|not_easy|more_context [--note TEXT]
    yes_af.py list | get ID | cancel ID | snooze ID --minutes 10
    yes_af.py mcp                         MCP server over stdio

Standard library only. Runs on Python 3.9 or newer.
"""
from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


class CFG:
    PORT = int(os.environ.get("YES_AF_PORT") or 9475)
    HUB = os.environ.get("YES_AF_HUB") or f"http://127.0.0.1:{PORT}"
    STATE_DIR = Path(os.environ.get("YES_AF_STATE") or Path.home() / ".local/state/yes-af")
    UI = Path(__file__).resolve().with_name("ui") / "popup.html"
    CHOICES = ("yes", "no", "maybe", "not_easy", "more_context")
    URGENCIES = ("normal", "now")
    KINDS = ("choice", "score")      # score: an integer 0-10 plus an optional note
    WING_FORMATS = ("md", "html", "url")
    WING_SIDES = ("left", "right")
    TTL_HOURS = 24.0
    KEEP_CLOSED_DAYS = 30
    MAX_TITLE = 200
    MAX_BODY = 4000
    MAX_WING = 2_000_000             # room for two embedded screenshots
    MAX_WINGS = 8
    MAX_REQUEST = 40_000_000
    MAX_WAIT_S = 600
    LONGPOLL_S = 25
    LISTEN_GRACE_S = 10              # the CLI re-polls at once, so a 10 s gap means the waiter left
    CSRF_HEADER = "X-Yes-AF"
    LOCAL_HOSTS = ("127.0.0.1", "localhost")
    PROXY_MARKERS = ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded")
    HARNESS_SESSION_ENV = (("claude-code", "CLAUDE_CODE_SESSION_ID"), ("codex", "CODEX_SESSION_ID"),
                           ("cursor", "CURSOR_SESSION_ID"))


EXIT_ANSWERED, EXIT_HTTP, EXIT_INVALID, EXIT_DOWN, EXIT_PENDING, EXIT_CLOSED = 0, 1, 2, 3, 4, 5
WING_ID = re.compile(r"[A-Za-z0-9_-]{1,32}")
WING_LINK = re.compile(r"\]\(wing:([^)\s]+)\)")
CODE = re.compile(r"```.*?(```|\Z)|`[^`\n]*`", re.S)   # links inside code are examples, not links


# ------------------------------------------------------------------------------------------------- model
@dataclass
class Ask:
    id: str
    title: str
    body: str
    requester: str
    host: str
    harness: str
    session: str
    cwd: str
    urgency: str
    wings: list[dict]
    ref: str | None
    supersedes: str | None
    round: int
    status: str            # pending | answered | superseded | cancelled | expired
    created_at: float
    updated_at: float
    expires_at: float
    snoozed_until: float = 0.0
    answer: dict | None = None   # {choice, note, via, answered_at}
    superseded_by: str | None = None
    kind: str = "choice"
    quiet: bool = False          # no sound


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


# ------------------------------------------------------------------------------------------------- store
class Store:
    """The hub's state. The server is the only writer, so the in-memory revision is always current."""

    def __init__(self, state_dir: Path):
        state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = state_dir / "asks.json"
        self.events = state_dir / "events.jsonl"
        self.cond = threading.Condition()
        self.rev = 0
        self.asks: dict[str, Ask] = {}
        self.waiters: dict[str, int] = {}       # long-polls in progress, per ask (memory only)
        self.last_wait: dict[str, float] = {}   # when a waiter last left, per ask
        self.live_prev: set[str] = set()
        if self.path.exists():
            self.asks = {k: Ask(**v) for k, v in json.loads(self.path.read_text("utf-8")).items()}

    # ---- internals (call with self.cond held)
    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({k: asdict(v) for k, v in self.asks.items()}, ensure_ascii=False, indent=1),
                       "utf-8")
        tmp.replace(self.path)

    def _log(self, event: str, ask: Ask, **extra) -> None:
        line = {"ts": time.time(), "event": event, "id": ask.id, "requester": ask.requester,
                "title": ask.title[:80], "status": ask.status, **extra}
        with self.events.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False) + "\n")

    def _bump(self) -> None:
        self.rev += 1
        self._save()
        self.cond.notify_all()

    def _get(self, ask_id: str) -> Ask:
        if ask_id not in self.asks:
            raise ApiError(404, f"no ask {ask_id}")
        return self.asks[ask_id]

    # ---- operations
    def create(self, body: dict) -> Ask:
        ask = _validate_new(body)
        with self.cond:
            if ask.supersedes:
                old = self._get(ask.supersedes)
                if old.status == "answered" and old.answer and old.answer["choice"] != "more_context":
                    raise ApiError(409, f"ask {old.id} was answered {old.answer['choice']!r}; only a "
                                        f"pending or more_context ask can be re-asked")
                if old.status in ("cancelled", "expired", "superseded") or old.superseded_by:
                    raise ApiError(409, f"ask {old.id} is closed or already re-asked")
                if not ask.wings:
                    raise ApiError(400, "a re-ask must carry at least one wing with the extra detail")
                if ask.kind != old.kind:
                    raise ApiError(400, f"a re-ask keeps the kind of {old.id} ({old.kind})")
                ask.round = old.round + 1
                old.superseded_by = ask.id
                if old.status == "pending":
                    old.status, old.updated_at = "superseded", time.time()
                self._log("superseded", old, by=ask.id)
            self.asks[ask.id] = ask
            self._log("created", ask, urgency=ask.urgency, round=ask.round)
            self._bump()
        return ask

    def answer(self, ask_id: str, choice: str, note: str, via: str, score=None) -> Ask:
        with self.cond:
            ask = self._get(ask_id)
            if choice == "note":
                if not note.strip():
                    raise ApiError(400, "a note-only answer needs a note")
                choice, score = note_answer(note, ask.kind)
            if ask.kind == "score" and choice != "note":
                if isinstance(score, bool) or not isinstance(score, int) or not 0 <= score <= 10:
                    raise ApiError(400, f"ask {ask_id} is a score ask: send an integer score 0-10, got {score!r}")
                choice = "score"
            elif score is not None:
                raise ApiError(400, f"ask {ask_id} is a choice ask; it takes no score")
            elif choice not in CFG.CHOICES + ("note",):
                raise ApiError(400, f"choice must be one of {', '.join(CFG.CHOICES)}, got {choice!r}")
            if ask.status != "pending":
                raise ApiError(409, f"ask {ask_id} is {ask.status}; the first answer stands")
            now = time.time()
            ask.status, ask.updated_at = "answered", now
            ask.answer = {"choice": choice, "note": note.strip(), "via": via, "answered_at": now}
            if ask.kind == "score" and score is not None:
                ask.answer["score"] = score
            self._log("answered", ask, choice=choice, via=via, seconds=round(now - ask.created_at, 1))
            self._bump()
            return ask

    def close(self, ask_id: str, status: str) -> Ask:
        with self.cond:
            ask = self._get(ask_id)
            if ask.status != "pending":
                raise ApiError(409, f"ask {ask_id} is already {ask.status}")
            ask.status, ask.updated_at = status, time.time()
            self._log(status, ask)
            self._bump()
            return ask

    def snooze(self, ask_id: str, minutes: float) -> Ask:
        if not 0 < minutes <= 24 * 60:
            raise ApiError(400, "minutes must be between 0 and 1440")
        with self.cond:
            ask = self._get(ask_id)
            if ask.status != "pending":
                raise ApiError(409, f"ask {ask_id} is {ask.status}")
            ask.snoozed_until = time.time() + minutes * 60
            self._log("snoozed", ask, minutes=minutes)
            self._bump()
            return ask

    def get(self, ask_id: str) -> Ask:
        with self.cond:
            return self._get(ask_id)

    def list(self, status: str | None) -> list[Ask]:
        with self.cond:
            rows = [a for a in self.asks.values() if status in (None, "all") or a.status == status]
        return sorted(rows, key=lambda a: a.created_at)

    def visible(self) -> list[Ask]:
        """What the popup shows: pending, not snoozed, `now` first, then oldest first."""
        now = time.time()
        with self.cond:
            rows = [a for a in self.asks.values() if a.status == "pending" and a.snoozed_until <= now]
        return sorted(rows, key=lambda a: (a.urgency != "now", a.created_at))

    def wait_change(self, rev: int, timeout: float) -> int:
        with self.cond:
            self.cond.wait_for(lambda: self.rev != rev, timeout=timeout)
            return self.rev

    def listening(self) -> set[str]:
        """Asks an agent is still waiting on."""
        now = time.time()
        with self.cond:
            return {i for i in self.asks if self.waiters.get(i, 0) > 0
                    or now - self.last_wait.get(i, 0) < CFG.LISTEN_GRACE_S}

    def _bump_if_listening_changed(self) -> None:
        live = self.listening()
        if live != self.live_prev:
            self.live_prev = live
            self._bump()

    def wait_closed(self, ask_id: str, timeout: float) -> Ask:
        with self.cond:
            self._get(ask_id)
            self.waiters[ask_id] = self.waiters.get(ask_id, 0) + 1
            self._bump_if_listening_changed()
            try:
                self.cond.wait_for(lambda: self._get(ask_id).status != "pending", timeout=timeout)
            finally:
                self.waiters[ask_id] -= 1
                self.last_wait[ask_id] = time.time()
            return self._get(ask_id)

    def tick(self) -> None:
        """Expire overdue asks, wake the popup when a snooze ends, drop old closed rows."""
        now = time.time()
        with self.cond:
            changed = False
            for ask in list(self.asks.values()):
                if ask.status == "pending" and ask.expires_at <= now:
                    ask.status, ask.updated_at = "expired", now
                    self._log("expired", ask)
                    changed = True
                elif ask.status == "pending" and 0 < ask.snoozed_until <= now:
                    ask.snoozed_until = 0.0
                    self._log("unsnoozed", ask)
                    changed = True
                elif ask.status != "pending" and ask.updated_at < now - CFG.KEEP_CLOSED_DAYS * 86400:
                    del self.asks[ask.id]
                    changed = True
            if changed:
                self._bump()
            self._bump_if_listening_changed()


NOTE_WORDS = (("more context", "more_context"), ("not easy", "not_easy"), ("maybe", "maybe"),
              ("yes", "yes"), ("yep", "yes"), ("yeah", "yes"), ("ok", "yes"), ("no", "no"), ("nope", "no"))


def note_answer(note: str, kind: str) -> tuple[str, int | None]:
    """What a note sent on its own answers. A leading answer word wins; otherwise it is just a note."""
    text = note.strip().lower()
    if kind == "score":
        m = re.match(r"(10|[0-9])\b", text)
        return ("score", int(m.group(1))) if m else ("note", None)
    for word, choice in NOTE_WORDS:
        if re.match(rf"{word}\b", text):
            return choice, None
    return "note", None


def _validate_new(body: dict) -> Ask:
    def text(key: str, limit: int, required: bool) -> str:
        val = body.get(key)
        if val is None or (isinstance(val, str) and not val.strip()):
            if required:
                raise ApiError(400, f"missing required field: {key}")
            return ""
        if not isinstance(val, str):
            raise ApiError(400, f"{key} must be a string")
        if len(val) > limit:
            raise ApiError(400, f"{key} is {len(val)} chars; the limit is {limit}")
        return val.strip()

    title = text("title", CFG.MAX_TITLE, True)
    requester = text("requester", 60, True)
    md_body = text("body", CFG.MAX_BODY, False)
    host, harness, session = (text(key, 200, True) for key in ("host", "harness", "session"))
    kind = body.get("kind") or "choice"
    if kind not in CFG.KINDS:
        raise ApiError(400, f"kind must be one of {CFG.KINDS}")
    urgency = body.get("urgency") or "normal"
    if urgency not in CFG.URGENCIES:
        raise ApiError(400, f"urgency must be one of {CFG.URGENCIES}")
    quiet = body.get("quiet") or False
    if not isinstance(quiet, bool):
        raise ApiError(400, "quiet must be true or false")
    wings = _validate_wings(body.get("wings") or [])
    ids = {w["id"] for w in wings}
    for src in [md_body] + [w.get("body", "") for w in wings if w["format"] == "md"]:
        for link in WING_LINK.findall(CODE.sub("", src)):
            if link not in ids:
                raise ApiError(400, f"wing:{link} is linked but no wing has id {link!r} (have: {sorted(ids)})")
    raw_ttl = body.get("ttl_hours")
    ttl = float(CFG.TTL_HOURS if raw_ttl is None else raw_ttl)
    if not 0 < ttl <= 24 * 14:
        raise ApiError(400, "ttl_hours must be between 0 and 336")
    now = time.time()
    return Ask(id=secrets.token_hex(5), title=title, body=md_body, requester=requester,
               host=host, harness=harness, session=session,
               cwd=str(body.get("cwd") or ""), urgency=urgency, wings=wings,
               ref=(str(body["ref"])[:200] if body.get("ref") else None),
               supersedes=text("supersedes", 32, False) or None, round=1, status="pending",
               created_at=now, updated_at=now, expires_at=now + ttl * 3600, kind=kind, quiet=quiet)


def _validate_wings(raw: list) -> list[dict]:
    if not isinstance(raw, list) or len(raw) > CFG.MAX_WINGS:
        raise ApiError(400, f"wings must be a list of at most {CFG.MAX_WINGS}")
    out, seen = [], set()
    for w in raw:
        if not isinstance(w, dict):
            raise ApiError(400, "each wing must be an object")
        wid, side, fmt = str(w.get("id", "")), w.get("side", "right"), w.get("format", "md")
        if not WING_ID.fullmatch(wid) or wid in seen:
            raise ApiError(400, f"wing id {wid!r} must be unique and match {WING_ID.pattern}")
        if side not in CFG.WING_SIDES or fmt not in CFG.WING_FORMATS:
            raise ApiError(400, f"wing {wid}: side must be {CFG.WING_SIDES}, format {CFG.WING_FORMATS}")
        clean = {"id": wid, "title": str(w.get("title") or wid)[:60], "side": side, "format": fmt}
        if fmt == "url":
            url = str(w.get("url", ""))
            if not re.match(r"https?://", url):
                raise ApiError(400, f"wing {wid}: url wings need an http(s) url, got {url[:60]!r}")
            clean["url"] = url
        else:
            body = w.get("body")
            if not isinstance(body, str) or not body.strip():
                raise ApiError(400, f"wing {wid}: {fmt} wings need a non-empty body")
            if len(body) > CFG.MAX_WING:
                raise ApiError(400, f"wing {wid} is {len(body)} chars; the limit is {CFG.MAX_WING}")
            clean["body"] = body
        if w.get("open"):
            target = str(w["open"])
            if not (re.match(r"https?://", target) or target.startswith("/")):
                raise ApiError(400, f"wing {wid}: open must be an http(s) url or an absolute path, got {target[:60]!r}")
            clean["open"] = target
        for dim in ("width", "height"):
            if w.get(dim) is not None:
                val = int(w[dim])
                if not 160 <= val <= 1200:
                    raise ApiError(400, f"wing {wid}: {dim} must be 160-1200 px")
                clean[dim] = val
        seen.add(wid)
        out.append(clean)
    return out


# ------------------------------------------------------------------------------------------------- server
def make_handler(store: Store):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args) -> None:
            pass

        def _send(self, status: int, payload, ctype: str = "application/json") -> None:
            data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            if ctype.startswith("text/html"):   # no other page may frame the card and steer a click onto it
                self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
                self.send_header("X-Frame-Options", "DENY")
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(data)

        def _check_caller(self) -> None:
            """This machine only. The Host check stops a web page that re-points its own name at 127.0.0.1."""
            host = re.sub(r":\d+$", "", self.headers.get("Host") or "").lower()
            if host not in CFG.LOCAL_HOSTS:
                raise ApiError(403, f"Host {host!r} is not a loopback name")
            if any(h in self.headers for h in CFG.PROXY_MARKERS):
                raise ApiError(403, "proxied requests are refused; use loopback or an SSH tunnel")

        def _body(self) -> dict:
            if self.headers.get(CFG.CSRF_HEADER) != "1":
                raise ApiError(403, f"POST requires header {CFG.CSRF_HEADER}: 1")
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 <= length <= CFG.MAX_REQUEST:
                raise ApiError(413, f"request body must be at most {CFG.MAX_REQUEST} bytes")
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError as err:
                raise ApiError(400, f"body is not JSON: {err}") from err
            if not isinstance(body, dict):
                raise ApiError(400, "body must be a JSON object")
            return body

        def _route(self) -> None:
            self._check_caller()
            path, _, qs = self.path.partition("?")
            query = dict(kv.split("=", 1) for kv in qs.split("&") if "=" in kv)
            parts = [p for p in path.split("/") if p]
            body = self._body() if self.command == "POST" else {}
            method, n = self.command, len(parts)
            route = tuple(parts[:2]) == ("api", "asks")
            ask_id = parts[2] if route and n >= 3 else ""
            verb = parts[3] if route and n == 4 else ""
            if method == "GET" and parts in ([], ["popup"]):
                self._send(200, CFG.UI.read_bytes(), "text/html; charset=utf-8")
            elif method == "GET" and parts == ["api", "health"]:
                self._send(200, {"ok": True, "rev": store.rev, "pending": len(store.visible())})
            elif method == "GET" and parts == ["api", "changes"]:
                timeout = min(float(query.get("timeout", CFG.LONGPOLL_S)), CFG.LONGPOLL_S)
                rev = store.wait_change(int(query.get("rev", "-1")), timeout)
                live = store.listening()
                self._send(200, {"rev": rev, "pending": [{**asdict(a), "listening": a.id in live}
                                                         for a in store.visible()]})
            elif route and n == 2 and method == "GET":
                self._send(200, [asdict(a) for a in store.list(query.get("status"))])
            elif route and n == 2 and method == "POST":
                self._send(201, asdict(store.create(body)))
            elif route and n == 3 and method == "GET":
                self._send(200, asdict(store.get(ask_id)))
            elif route and verb == "wait" and method == "GET":
                timeout = min(float(query.get("timeout", CFG.LONGPOLL_S)), CFG.LONGPOLL_S)
                self._send(200, asdict(store.wait_closed(ask_id, timeout)))
            elif route and verb == "answer" and method == "POST":
                ask = store.answer(ask_id, str(body.get("choice", "")), str(body.get("note") or ""),
                                   str(body.get("via") or "api")[:20], body.get("score"))
                self._send(200, asdict(ask))
            elif route and verb == "cancel" and method == "POST":
                self._send(200, asdict(store.close(ask_id, "cancelled")))
            elif route and verb == "snooze" and method == "POST":
                self._send(200, asdict(store.snooze(ask_id, float(body.get("minutes", 10)))))
            else:
                raise ApiError(404, f"no route {method} {path}")

        def _handle(self) -> None:
            try:
                self._route()
            except ApiError as err:
                self.close_connection = True   # an unread request body must not be parsed as the next request
                self._send(err.status, {"error": str(err)})
            except (ValueError, KeyError, TypeError) as err:
                self.close_connection = True
                self._send(400, {"error": f"bad request: {err}"})

        do_GET = do_POST = _handle

    return Handler


def serve(port: int) -> None:
    store = Store(CFG.STATE_DIR)

    def ticker() -> None:
        while True:
            time.sleep(5)
            store.tick()

    threading.Thread(target=ticker, daemon=True).start()
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(store))
    except OSError as err:
        sys.exit(f"[ERROR] cannot listen on 127.0.0.1:{port}: {err}")
    server.daemon_threads = True
    print(f"[OK] yes-af hub on http://127.0.0.1:{port} state={CFG.STATE_DIR} "
          f"pending={len(store.visible())}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


# ---------------------------------------------------------------------------------------------- client
class HubDown(Exception):
    pass


def api(hub: str, method: str, path: str, body: dict | None = None, timeout: float = 40) -> dict | list:
    """One call to the hub."""
    req = urllib.request.Request(hub.rstrip("/") + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json", CFG.CSRF_HEADER: "1"})
    # never send a loopback call through an HTTP proxy from the environment
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as err:
        raw = err.read()
        try:
            message = json.loads(raw).get("error", "")
        except (ValueError, AttributeError):
            message = raw[:200].decode(errors="replace")
        raise ApiError(err.code, message) from err
    except (urllib.error.URLError, ConnectionError, TimeoutError, socket.timeout) as err:
        raise HubDown(str(err)) from err


def ask_path(ask_id: str, verb: str = "") -> str:
    """The URL path of one ask. The id is escaped, so it can never name another route."""
    return f"/api/asks/{urllib.parse.quote(str(ask_id), safe='')}" + (f"/{verb}" if verb else "")


def compare_wing(before: str, after: str) -> dict:
    """A 'Before / after' wing from two image files, embedded so the wing needs no file access."""
    def img(path: str, label: str) -> str:
        src = Path(path).expanduser().resolve()   # absolute, so sips cannot read a name as an option
        data, mime = src.read_bytes(), mimetypes.guess_type(str(src))[0] or "image/png"
        if Path("/usr/bin/sips").exists():   # macOS: shrink to keep the ask small
            with tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp) / "img.jpg"
                done = subprocess.run(["/usr/bin/sips", "-Z", "900", "-s", "format", "jpeg", "-s", "formatOptions", "75",
                                       str(src), "--out", str(out)], capture_output=True)
                if done.returncode == 0 and out.exists():
                    data, mime = out.read_bytes(), "image/jpeg"
        return (f'<figure style="margin:0 0 10px"><figcaption style="color:#9A9DA6;font-size:12px;margin-bottom:4px">'
                f'{label}</figcaption><img style="width:100%;border-radius:8px" '
                f'src="data:{mime};base64,{base64.b64encode(data).decode()}"></figure>')
    return {"id": "compare", "title": "Before / after", "side": "left", "format": "html", "width": 460,
            "body": img(before, "Before") + img(after, "After")}


def caller_identity() -> dict:
    """The host, harness and session an ask comes from, shown on the card."""
    harness, session = "shell", f"pid-{os.getppid()}"
    for name, var in CFG.HARNESS_SESSION_ENV:
        if os.environ.get(var):
            harness, session = name, os.environ[var]
            break
    return {"host": socket.gethostname().split(".")[0] or "localhost", "harness": harness,
            "session": session, "cwd": os.getcwd()}


def build_ask(args: argparse.Namespace) -> dict:
    body = Path(args.body_file).read_text("utf-8") if args.body_file else (args.body or "")
    wings = json.loads(Path(args.wings_json).read_text("utf-8")) if args.wings_json else []
    for spec in args.wing or []:
        # id:side:format:source[:width]   source is a file path for md/html, a url for url (no width:
        # it could not be told from a port)
        wid, side, fmt, rest = (spec.split(":", 3) + ["", "", ""])[:4]
        width = None
        if fmt != "url" and ":" in rest and rest.rsplit(":", 1)[1].isdigit():
            rest, width = rest.rsplit(":", 1)
        # the button takes its label from the body's own link text for this wing
        linked = re.search(r"\[([^\]]+)\]\(wing:" + re.escape(wid) + r"\)", body)
        title = linked.group(1) if linked else wid.replace("-", " ").replace("_", " ")
        wing = {"id": wid, "title": title, "side": side, "format": fmt}
        if fmt == "url":
            wing["url"] = rest
        else:
            wing["body"] = Path(rest).expanduser().read_text("utf-8")
        if width:
            wing["width"] = int(width)
        wings.append(wing)
    if args.compare:
        wings.append(compare_wing(*args.compare))
    for spec in args.wing_open or []:
        wid, _, target = spec.partition("=")
        matches = [w for w in wings if w["id"] == wid]
        if not matches:
            raise ApiError(400, f"--wing-open names {wid!r}, which is not a wing of this ask")
        matches[0]["open"] = target
    return {"kind": args.kind, "title": args.title, "body": body, "requester": args.requester, "wings": wings,
            "urgency": args.urgency, "quiet": args.quiet, "supersedes": args.supersedes, "ref": args.ref,
            "ttl_hours": args.ttl_hours, **caller_identity()}


def wait_for(hub: str, ask_id: str, timeout: float) -> tuple[int, dict]:
    deadline = time.time() + timeout
    while True:
        left = deadline - time.time()
        ask = api(hub, "GET", f"{ask_path(ask_id, 'wait')}?timeout={max(0, min(left, CFG.LONGPOLL_S)):.3f}")
        if ask["status"] == "answered":
            return EXIT_ANSWERED, ask
        if ask["status"] != "pending":
            return EXIT_CLOSED, ask
        if time.time() >= deadline:
            return EXIT_PENDING, ask


def _summary(ask: dict) -> dict:
    """What a waiting agent needs: the choice, the note, and what to do next."""
    out = {"id": ask["id"], "status": ask["status"], "title": ask["title"], "round": ask["round"]}
    answer = ask.get("answer")
    if answer:
        out.update(choice=answer["choice"], note=answer["note"], via=answer["via"],
                   seconds=round(answer["answered_at"] - ask["created_at"], 1))
        if "score" in answer:
            out["score"] = answer["score"]
        if answer["choice"] == "more_context":
            out["next"] = (f"re-ask with --supersedes {ask['id']} and at least one wing; explain more "
                           f"plainly and link the detail as [text](wing:<id>)")
        elif answer["choice"] == "note":
            out["next"] = "a note with no yes or no: read it and act on what it says, or ask again"
        elif answer["choice"] == "not_easy":
            out["next"] = "this is not a yes/no question: do not pick for them; discuss it instead"
    if ask.get("superseded_by"):
        out["superseded_by"] = ask["superseded_by"]
    return out


# ------------------------------------------------------------------------------------------------- MCP
_ID_SCHEMA = {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}}
MCP_TOOLS = [
    {"name": "approve_ask",
     "description": "Show a decision card on the user's screen and optionally wait for the answer: yes, no, maybe, "
                    "not_easy, more_context, or note (free text with no yes or no). Keep the title to one question; "
                    "put detail in wings and link them from the body as [text](wing:<id>). After more_context, "
                    "call again with supersedes=<id> and at least one wing.",
     "inputSchema": {"type": "object", "required": ["title", "requester"], "properties": {
         "title": {"type": "string", "description": "one yes/no question, <= 200 chars"},
         "requester": {"type": "string", "description": "short label for who is asking"},
         "body": {"type": "string", "description": "markdown, <= 4000 chars; link wings as [x](wing:id)"},
         "wings": {"type": "array", "items": {"type": "object", "required": ["id", "format"], "properties": {
             "id": {"type": "string"}, "title": {"type": "string"},
             "side": {"type": "string", "enum": ["left", "right"]},
             "format": {"type": "string", "enum": ["md", "html", "url"]},
             "body": {"type": "string"}, "url": {"type": "string"}, "open": {"type": "string"},
             "width": {"type": "integer"}, "height": {"type": "integer"}}}},
         "urgency": {"type": "string", "enum": ["normal", "now"]},
         "quiet": {"type": "boolean", "description": "true to show the card without a sound"},
         "kind": {"type": "string", "enum": ["choice", "score"],
                  "description": "choice (default): yes, no, maybe and so on. score: 0-10 plus a note"},
         "supersedes": {"type": "string", "description": "id of the ask answered more_context"},
         "ref": {"type": "string", "description": "your own id for the thing being decided"},
         "ttl_hours": {"type": "number"},
         "wait_seconds": {"type": "integer", "description": "0 returns at once; max 600"}}}},
    {"name": "approve_wait", "description": "Wait up to timeout_seconds (max 600) for an ask's answer.",
     "inputSchema": {"type": "object", "required": ["id"], "properties": {
         "id": {"type": "string"}, "timeout_seconds": {"type": "integer"}}}},
    {"name": "approve_get", "description": "Read one ask, with its answer if any.", "inputSchema": _ID_SCHEMA},
    {"name": "approve_list", "description": "List asks by status (pending, answered, superseded, cancelled, expired, all).",
     "inputSchema": {"type": "object", "properties": {"status": {"type": "string"}}}},
    {"name": "approve_cancel", "description": "Withdraw a pending ask you no longer need.", "inputSchema": _ID_SCHEMA},
]


def mcp_call(hub: str, name: str, a: dict) -> dict:
    if name == "approve_ask":
        body = {k: a.get(k) for k in ("kind", "title", "requester", "body", "wings", "urgency", "quiet",
                                      "supersedes", "ref", "ttl_hours")}
        body.update(caller_identity())
        body["harness"] += "/mcp"
        ask = api(hub, "POST", "/api/asks", body)
        wait = min(int(a.get("wait_seconds") or 0), CFG.MAX_WAIT_S)
        if wait:
            _, ask = wait_for(hub, ask["id"], wait)
        return _summary(ask)
    if name == "approve_wait":
        _, ask = wait_for(hub, a["id"], min(int(a.get("timeout_seconds") or 60), CFG.MAX_WAIT_S))
        return _summary(ask)
    if name == "approve_get":
        return api(hub, "GET", ask_path(a["id"]))
    if name == "approve_list":
        return {"asks": [_summary(x) for x in api(hub, "GET", f"/api/asks?status={urllib.parse.quote(str(a.get('status') or 'pending'))}")]}
    if name == "approve_cancel":
        return _summary(api(hub, "POST", ask_path(a["id"], "cancel"), {}))
    raise ApiError(400, f"unknown tool {name}")


def mcp_serve(hub: str) -> None:
    """Minimal MCP over stdio (newline-delimited JSON-RPC 2.0): initialize, tools/list, tools/call."""
    def reply(msg_id, result=None, error=None) -> None:
        out = {"jsonrpc": "2.0", "id": msg_id}
        out.update({"error": error} if error else {"result": result})
        sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    for line in sys.stdin:
        if not line.strip():
            continue
        msg = json.loads(line)
        method, msg_id = msg.get("method"), msg.get("id")
        if msg_id is None:
            continue   # notifications need no reply
        if method == "initialize":
            reply(msg_id, {"protocolVersion": msg.get("params", {}).get("protocolVersion", "2025-06-18"),
                           "capabilities": {"tools": {}},
                           "serverInfo": {"name": "yes-af", "version": "0.1.0"}})
        elif method == "tools/list":
            reply(msg_id, {"tools": MCP_TOOLS})
        elif method == "tools/call":
            params = msg.get("params", {})
            try:
                result = mcp_call(hub, params.get("name", ""), params.get("arguments") or {})
                reply(msg_id, {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]})
            except (ApiError, HubDown, KeyError, ValueError, TypeError) as err:
                reply(msg_id, {"isError": True, "content": [{"type": "text", "text": f"[ERROR] {err!r}"}]})
        elif method == "ping":
            reply(msg_id, {})
        else:
            reply(msg_id, error={"code": -32601, "message": f"method not found: {method}"})


# -------------------------------------------------------------------------------------------------- CLI
def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="yes-af", description=__doc__.split("\n\n")[0])
    p.add_argument("--hub", default=CFG.HUB, help="http://127.0.0.1:port (default: %(default)s)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sv = sub.add_parser("serve", help="run the hub")
    sv.add_argument("--port", type=int, default=CFG.PORT)
    ak = sub.add_parser("ask", help="post an ask; prints its id, or the answer with --wait")
    ak.add_argument("--title", required=True)
    ak.add_argument("--requester", required=True, help="who is asking, e.g. 'build bot'")
    ak.add_argument("--body")
    ak.add_argument("--body-file")
    ak.add_argument("--wing", action="append", help="id:left|right:md|html|url:<file or url>[:width, md and html only]")
    ak.add_argument("--wings-json", help="file holding a JSON list of wing objects")
    ak.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"),
                    help="two images: adds a 'Before / after' wing")
    ak.add_argument("--wing-open", action="append", metavar="ID=URL_OR_PATH",
                    help="give a wing an open link: a web page, or a path to show in Finder")
    ak.add_argument("--urgency", choices=CFG.URGENCIES, default="normal")
    ak.add_argument("--quiet", action="store_true", help="no sound")
    ak.add_argument("--kind", choices=CFG.KINDS, default="choice", help="score: answered 0-10 plus a note")
    ak.add_argument("--supersedes")
    ak.add_argument("--ref")
    ak.add_argument("--ttl-hours", type=float, default=CFG.TTL_HOURS)
    ak.add_argument("--wait", action="store_true")
    ak.add_argument("--timeout", type=float, default=CFG.MAX_WAIT_S)
    wt = sub.add_parser("wait", help="wait for an answer")
    wt.add_argument("id")
    wt.add_argument("--timeout", type=float, default=CFG.MAX_WAIT_S)
    an = sub.add_parser("answer", help="answer from the terminal")
    an.add_argument("id")
    an.add_argument("choice", choices=CFG.CHOICES + ("score", "note"))
    an.add_argument("--note", default="")
    an.add_argument("--score", type=int, help="0-10, with choice 'score'")
    ls = sub.add_parser("list", help="list asks")
    ls.add_argument("--status", default="pending")
    ls.add_argument("--json", action="store_true")
    for name in ("get", "cancel"):
        sub.add_parser(name, help=f"{name} one ask").add_argument("id")
    sn = sub.add_parser("snooze", help="hide an ask for a while")
    sn.add_argument("id")
    sn.add_argument("--minutes", type=float, default=10)
    sub.add_parser("mcp", help="MCP server over stdio")
    return p


def run(args: argparse.Namespace) -> int:
    if args.cmd == "serve":
        serve(args.port)
    elif args.cmd == "mcp":
        mcp_serve(args.hub)
    elif args.cmd == "ask":
        ask = api(args.hub, "POST", "/api/asks", build_ask(args))
        if not args.wait:
            print(ask["id"])
            return 0
        code, ask = wait_for(args.hub, ask["id"], args.timeout)
        print(json.dumps(_summary(ask), ensure_ascii=False))
        return code
    elif args.cmd == "wait":
        code, ask = wait_for(args.hub, args.id, args.timeout)
        print(json.dumps(_summary(ask), ensure_ascii=False))
        return code
    elif args.cmd == "answer":
        if args.score is not None and args.choice != "score":
            raise ApiError(400, "--score goes only with the choice 'score'")
        ask = api(args.hub, "POST", ask_path(args.id, "answer"),
                  {"choice": args.choice, "note": args.note, "via": "cli",
                   **({"score": args.score} if args.choice == "score" else {})})
        print(json.dumps(_summary(ask), ensure_ascii=False))
    elif args.cmd == "list":
        rows = api(args.hub, "GET", f"/api/asks?status={urllib.parse.quote(args.status)}")
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=1))
        else:
            for r in rows:
                choice = r["answer"]["choice"] if r.get("answer") else ""
                print(f"{r['id']}  {r['status']:<10} {choice:<12} {r['requester']:<14} {r['title'][:70]}")
    elif args.cmd == "get":
        print(json.dumps(api(args.hub, "GET", ask_path(args.id)), ensure_ascii=False, indent=1))
    elif args.cmd == "cancel":
        print(json.dumps(_summary(api(args.hub, "POST", ask_path(args.id, "cancel"), {}))))
    elif args.cmd == "snooze":
        api(args.hub, "POST", ask_path(args.id, "snooze"), {"minutes": args.minutes})
        print(f"[OK] snoozed {args.id} for {args.minutes:g} min")
    return 0


def main() -> None:
    args = parser().parse_args()
    try:
        sys.exit(run(args))
    except HubDown as err:
        print(f"[ERROR] yes-af hub {args.hub} is unreachable (is `yes_af.py serve` running?): {err}",
              file=sys.stderr)
        sys.exit(EXIT_DOWN)
    except ApiError as err:
        print(f"[ERROR] HTTP {err.status}: {err}", file=sys.stderr)
        sys.exit(EXIT_INVALID if err.status == 400 else EXIT_HTTP)
    except (OSError, ValueError) as err:   # an unreadable --wing file, bad --wings-json
        print(f"[ERROR] {err}", file=sys.stderr)
        sys.exit(EXIT_INVALID)


if __name__ == "__main__":
    main()
