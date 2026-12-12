# SPDX-FileCopyrightText: 2015-present Tiago Ribeiro de Souza <tiago.astro@gmail.com>
# SPDX-FileCopyrightText: 2015-present William Schoenell <wschoenell@gmail.com>
# SPDX-License-Identifier: GPL-2.0-or-later

"""A TPL2 client for an ASTELCO TSI server.

One socket and one reader thread per client. Every command waits on its own
event, completed by the reader as TSI's replies arrive, and is forgotten once
it completes, fails or times out. A dropped connection fails the commands in
flight; the next call logs in again and nothing is ever sent twice.
"""

import itertools
import logging
import math
import re
import select
import socket
import threading
import time

from chimera_astelco.instruments.astelcoexceptions import AstelcoTPLException

__all__ = [
    "POLL",
    "TPL_CONFIG",
    "TRACE",
    "Command",
    "TPLClient",
    "TPLCommandError",
    "TPLConnectionError",
    "TPLException",
    "TPLTimeout",
    "open_session",
]

# below DEBUG: every line on the wire, for when someone asks for it
TRACE = 5

# seconds between reads while the drivers wait on the hardware
POLL = 0.5

# the keys each instrument adds to its __config__ to reach TSI
TPL_CONFIG = {
    "tpl_host": "localhost",
    "tpl_port": 65432,
    "tpl_user": "admin",
    "tpl_password": "admin",
    "tpl_timeout": 10.0,
}

# TSI's welcome and login replies
_WELCOME = re.compile(
    r"TPL2\s+(?P<version>\S+)\s+CONN\s+(?P<conn>\d+)\s+AUTH\s+(?P<auth>\S+)"
    r"(\s+ENC\s+MESSAGE\s*(?P<message>.*))?$"
)
_AUTH = re.compile(r"AUTH\s+(?P<result>\S+)(\s+(?P<read>\d+)\s+(?P<write>\d+))?")

# every reply to a command starts with its id
_REPLY = re.compile(r"(?P<id>\d+)\s+(?P<kind>COMMAND|DATA|EVENT)\s+(?P<rest>.*)$")
_INT = re.compile(r"[+-]?\d+")

# TSI's !TYPE codes; 0 is what older fakes and servers send for a string
_INTEGER, _DOUBLE, _STRINGS = 1, 2, (0, 3)


class TPLException(AstelcoTPLException):
    pass


class TPLConnectionError(TPLException):
    pass


class TPLTimeout(TPLException):
    pass


class TPLCommandError(TPLException):
    pass


def convert(raw, code=None):
    """A DATA INLINE value as Python, typed by its !TYPE code when known.

    None stands for NULL and for TSI's error words (FAILED 1, UNKNOWN,
    DIMENSION, ...), which are neither quoted nor numbers.
    """
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        return raw[1:-1]
    if raw == "NULL":
        return None
    try:
        number = float(raw)
    except ValueError:
        return None
    if code in _STRINGS:
        return raw
    if code == _DOUBLE:
        return number
    if _INT.fullmatch(raw):
        return int(raw)
    if code == _INTEGER and math.isfinite(number) and number.is_integer():
        return int(number)
    return number


class Command:
    """One command sent to TSI and what came back for it."""

    def __init__(self, cid, verb, args, deadline):
        self.id = cid
        self.verb = verb
        self.args = args
        self.deadline = deadline
        self.status = None
        self.data = {}
        self.events = []
        self.errors = []
        self.error = None
        self._done = threading.Event()
        # the reader and a waiter giving up may finish it at the same time
        self._finish_lock = threading.Lock()

    def __str__(self):
        return f"{self.id} {self.verb} {self.args}"

    @property
    def complete(self):
        return self._done.is_set()

    @property
    def ok(self):
        return self._done.is_set() and self.error is None

    def done(self, timeout=0.0):
        """True once the command completed, failed or timed out."""
        return self._done.wait(timeout)

    def result(self):
        """Wait for the command, raising whatever ended it badly."""
        # the reader expires commands past their deadline; this only covers
        # a reader that is gone
        if not self._done.wait(max(0.0, self.deadline - time.monotonic()) + 1.0):
            self._finish(TPLTimeout(f"no reply to {self}"))
        if self.error is not None:
            raise self.error
        return self

    def as_dict(self):
        # what crosses the bus: a Command does not serialize
        return {
            "id": self.id,
            "verb": self.verb,
            "args": self.args,
            "status": self.status,
            "complete": self.complete,
            "ok": self.ok,
            "data": dict(self.data),
            "events": list(self.events),
            "error": None if self.error is None else str(self.error),
        }

    def _finish(self, error=None):
        with self._finish_lock:
            if not self._done.is_set():
                self.error = error
                self._done.set()


class _Lines:
    """Bytes from a socket, cut at newlines; a partial line waits for the rest."""

    def __init__(self, sock):
        self.sock = sock
        self.buffer = b""

    def feed(self, data):
        self.buffer += data
        *lines, self.buffer = self.buffer.split(b"\n")
        return [line.rstrip(b"\r").decode("latin-1") for line in lines if line.strip()]

    def readline(self, deadline):
        while b"\n" not in self.buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TPLTimeout("TSI sent no complete line in time")
            self.sock.settimeout(remaining)
            try:
                data = self.sock.recv(4096)
            except TimeoutError:
                continue
            if not data:
                raise TPLConnectionError("TSI closed the connection")
            self.buffer += data
        line, self.buffer = self.buffer.split(b"\n", 1)
        return line.rstrip(b"\r").decode("latin-1")


class TPLClient:
    """A session with a TSI server, safe to share between threads."""

    def __init__(
        self,
        host,
        port=65432,
        user="",
        password="",
        timeout=10.0,
        retry_interval=5.0,
        log=None,
    ):
        self.host = host
        self.port = int(port)
        self.user = user
        self._password = password
        self.timeout = float(timeout)
        self.retry_interval = float(retry_interval)
        self.log = log or logging.getLogger("chimera.astelco.tpl")
        self.server = {}
        # guards _inflight, _types, _sock and _generation
        self._lock = threading.Lock()
        self._connect_lock = threading.Lock()
        # one command line on the socket at a time
        self._send_lock = threading.Lock()
        self._inflight = {}
        self._types = {}
        self._ids = itertools.count(1)
        self._sock = None
        self._generation = 0
        self._failed_at = None
        self._closed = True

    def __repr__(self):
        return f"TPLClient({self.host}:{self.port})"

    # session

    def open(self):
        """Connect and log in; raise if TSI cannot be reached."""
        self._closed = False
        self._failed_at = None
        self._connect()
        return self

    def close(self):
        self._closed = True
        with self._lock:
            generation = self._generation
        self._drop(generation, "closed", quiet=True)

    @property
    def connected(self):
        return self._sock is not None

    def in_flight(self):
        with self._lock:
            return [cmd.as_dict() for cmd in self._inflight.values()]

    # commands

    def get(self, name, *names, timeout=None):
        """The value of one variable, or a tuple of several, in one GET."""
        wanted = (name, *names)
        unique = list(dict.fromkeys(wanted))
        with self._lock:
            untyped = {n for n in unique if n not in self._types}
        request = []
        for n in unique:
            if n in untyped:
                request.append(f"{n}!TYPE")
            request.append(n)
        cmd = self.send("GET", ";".join(request), timeout).result()

        with self._lock:
            for n in untyped:
                code = cmd.data.get(f"{n}!TYPE")
                if code is not None:
                    # UNKNOWN, INVALID, ...: the value is read as written
                    self._types[n] = int(code) if code.isdigit() else None
            types = {n: self._types.get(n) for n in unique}

        values = {}
        for n in unique:
            raw = cmd.data.get(n)
            values[n] = None if raw is None else convert(raw, types[n])
            if values[n] is None and raw != "NULL":
                self.log.debug(f"TSI has no value for {n}: {raw}")
        return values[name] if not names else tuple(values[n] for n in wanted)

    def set(self, name, value, wait=True, timeout=None):
        """SET name=value; with wait, return once complete or raise."""
        cmd = self.send("SET", f"{name}={value}", timeout)
        return cmd.result() if wait else cmd

    def abort(self, cmd, timeout=None):
        """Ask TSI to abort a command still running."""
        target = cmd.id if isinstance(cmd, Command) else int(cmd)
        return self.send("ABORT", str(target), timeout)

    def send(self, verb, args, timeout=None):
        """Send one command and return it at once, in flight."""
        timeout = self.timeout if timeout is None else float(timeout)
        if self._sock is None:
            self._connect()
        with self._send_lock:
            with self._lock:
                sock, generation = self._sock, self._generation
                if sock is None:
                    raise TPLConnectionError(f"{self}: connection lost")
                cmd = Command(next(self._ids), verb, args, time.monotonic() + timeout)
                self._inflight[cmd.id] = cmd
            self.log.log(TRACE, f"> {cmd}")
            try:
                sock.sendall(f"{cmd}\r\n".encode("latin-1"))
            except OSError as e:
                self._drop(generation, f"could not send {cmd}: {e}")
                raise TPLConnectionError(f"{self}: could not send {cmd}: {e}") from e
        return cmd

    # connection

    def _connect(self):
        with self._connect_lock:
            if self._sock is not None:
                return
            if self._closed:
                raise TPLConnectionError(f"{self}: closed")
            if (
                self._failed_at is not None
                and time.monotonic() - self._failed_at < self.retry_interval
            ):
                # a TSI that is down must not stall every caller for a timeout
                raise TPLConnectionError(f"{self}: not connected, retrying later")
            try:
                sock, lines = self._login()
            except TPLException:
                self._failed_at = time.monotonic()
                raise
            except OSError as e:
                self._failed_at = time.monotonic()
                raise TPLConnectionError(f"{self}: {e}") from e
            self._failed_at = None
            with self._lock:
                self._sock = sock
                self._generation += 1
                generation = self._generation
                # a restarted TSI may load another configuration
                self._types.clear()
            threading.Thread(
                target=self._read,
                args=(sock, lines, generation),
                name=f"tpl-{self.host}:{self.port}",
                daemon=True,
            ).start()
            self.log.info(
                f"Logged in to TSI at {self.host}:{self.port} "
                f"(connection {self.server.get('conn')})"
            )

    def _login(self):
        deadline = time.monotonic() + self.timeout
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        try:
            # a peer gone without a FIN is noticed eventually
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            lines = _Lines(sock)
            welcome = lines.readline(deadline)
            match = _WELCOME.match(welcome)
            if match is None:
                raise TPLException(f"{self}: not a TPL2 welcome: {welcome!r}")
            self.server = match.groupdict()
            self.log.log(TRACE, f'> AUTH PLAIN "{self.user}" "***"')
            sock.sendall(
                f'AUTH PLAIN "{self.user}" "{self._password}"\r\n'.encode("latin-1")
            )
            while not (match := _AUTH.match(reply := lines.readline(deadline))):
                self.log.log(TRACE, f"< {reply}")
            if match["result"] != "OK":
                raise TPLException(f"{self}: TSI refused the login ({match['result']})")
            self.server.update(read=match["read"], write=match["write"])
            sock.settimeout(self.timeout)
            return sock, lines
        except BaseException:
            sock.close()
            raise

    def _read(self, sock, lines, generation):
        reason = "TSI closed the connection"
        try:
            while True:
                ready, _, _ = select.select([sock], [], [], 0.25)
                if ready:
                    data = sock.recv(65536)
                    if not data:
                        break
                    for line in lines.feed(data):
                        self._dispatch(line)
                self._expire()
                if generation != self._generation:
                    return
        except (OSError, ValueError) as e:
            reason = f"connection lost: {e}"
        except Exception as e:
            # a dead reader with the socket kept would never reconnect
            self.log.exception(f"{self}: reader failed")
            reason = f"reader failed: {e!r}"
        finally:
            # a no-op when this connection was already replaced or closed
            self._drop(generation, reason)

    def _drop(self, generation, reason, quiet=False):
        with self._lock:
            if generation != self._generation or self._sock is None:
                return
            sock, self._sock = self._sock, None
            pending = list(self._inflight.values())
            self._inflight.clear()
            self._types.clear()
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        sock.close()
        if not quiet:
            self.log.warning(
                f"{self}: {reason}; {len(pending)} command(s) in flight failed, "
                "none is sent again"
            )
        for cmd in pending:
            cmd._finish(TPLConnectionError(f"{self}: {reason} while waiting for {cmd}"))

    # replies

    def _dispatch(self, line):
        match = _REPLY.match(line)
        if match is None:
            self.log.log(TRACE, f"< {line} (ignored)")
            return
        with self._lock:
            cmd = self._inflight.get(int(match["id"]))
        if cmd is None:
            # another session's EVENT, or a reply to a command already given up
            self.log.log(TRACE, f"< {line} (not ours)")
            return
        self.log.log(TRACE, f"< {line}")
        kind, rest = match["kind"], match["rest"]
        if kind == "DATA":
            what, _, item = rest.partition(" ")
            if what == "INLINE":
                name, _, value = item.partition("=")
                cmd.data[name] = value
            elif what != "OK":
                cmd.errors.append(f"DATA {rest}")
        elif kind == "EVENT":
            cmd.events.append(rest)
            if rest.startswith("ERROR") and cmd.verb != "GET":
                # a GET's failures come back as its values (FAILED n)
                cmd.errors.append(f"EVENT {rest}")
        else:
            cmd.status = rest
            word = rest.split()[0] if rest else ""
            if word == "OK":
                return
            if word == "COMPLETE":
                error = None
                if cmd.errors:
                    error = TPLCommandError(f"{cmd}: {'; '.join(cmd.errors)}")
                self._complete(cmd, error)
            else:
                # ERROR ..., FAILED, ABORTEDBY n: TSI is done with it
                self._complete(cmd, TPLCommandError(f"{cmd}: COMMAND {rest}"))

    def _complete(self, cmd, error):
        with self._lock:
            self._inflight.pop(cmd.id, None)
        cmd._finish(error)

    def _expire(self):
        now = time.monotonic()
        with self._lock:
            late = [cmd for cmd in self._inflight.values() if now > cmd.deadline]
            for cmd in late:
                del self._inflight[cmd.id]
        for cmd in late:
            self.log.warning(f"{self}: no reply to {cmd} in time, giving up on it")
            cmd._finish(TPLTimeout(f"{self}: no reply to {cmd} in time"))


def open_session(instrument):
    """A logged-in client for the TSI an instrument's tpl_* keys point at."""
    return TPLClient(
        instrument["tpl_host"],
        instrument["tpl_port"],
        instrument["tpl_user"],
        instrument["tpl_password"],
        timeout=instrument["tpl_timeout"],
        log=instrument.log,
    ).open()
