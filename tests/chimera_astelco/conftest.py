# SPDX-FileCopyrightText: 2015-present Tiago Ribeiro de Souza <tiago.astro@gmail.com>
# SPDX-FileCopyrightText: 2015-present William Schoenell <wschoenell@gmail.com>
# SPDX-License-Identifier: GPL-2.0-or-later
"""A fake TSI server answering as the recorded one did, and a Manager on a Bus."""

import logging
import re
import socket
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import pytest
from chimera.core.bus import Bus
from chimera.core.manager import Manager
from chimera.core.site import Site

from chimera_astelco.instruments.astelcodome import AstelcoDome
from chimera_astelco.instruments.astelcofocuser import AstelcoFocuser
from chimera_astelco.instruments.astelcotelescope import AstelcoTelescope
from chimera_astelco.tpl import TPLClient

SESSION = Path(__file__).parent / "data" / "tsi_session.txt"

# placeholders: the fake accepts only these
USER = "observer"
PASSWORD = "placeholder"


@dataclass(frozen=True)
class Reply:
    """What TSI sends for one variable, verbatim: its !TYPE, value and events."""

    type: str
    value: str
    events: tuple[str, ...] = ()


def load_session(path=SESSION):
    """The recorded variables as Replies, and the lines sent with foreign ids."""
    types, values, events, foreign = {}, {}, {}, []
    for line in path.read_text().splitlines():
        if not line.startswith("< "):
            continue
        cid, kind, rest = line[2:].split(" ", 2)
        if int(cid) >= 2**32:
            foreign.append(line[2:])
        elif kind == "DATA" and rest.startswith("INLINE "):
            name, _, value = rest.removeprefix("INLINE ").partition("=")
            if name.endswith("!TYPE"):
                types[name.removesuffix("!TYPE")] = value
            else:
                values[name] = value
        elif kind == "EVENT":
            name = rest.split(" ", 1)[1].split(":", 1)[0]
            events.setdefault(name, []).append(rest)
    recorded = {
        name: Reply(types.get(name, "UNKNOWN"), value, tuple(events.get(name, ())))
        for name, value in values.items()
    }
    return recorded, foreign


RECORDED, FOREIGN = load_session()

# what the tests rely on, over the recorded state
OVERRIDES = {
    "TELESCOPE.CONFIG.MOUNTOPTIONS": "HA-DEC",
    "TELESCOPE.READY_STATE": 1.0,
    "TELESCOPE.MOTION_STATE": 0,
    "TELESCOPE.STATUS.GLOBAL": 0,
    "TELESCOPE.STATUS.LIST": "",
    "POINTING.TRACK": 0,
    "POINTING.SLEWTIME": 1.0,
    "POINTING.MODEL.TYPE": -1,
    "POINTING.MODEL.FILE": "none.dat",
    "POINTING.MODEL.CALCULATE": 0.0,
    "POINTING.SETUP.ORIENTATION": 2,
    "POINTING.SETUP.OPTIMIZATION": 0,
    "POINTING.SETUP.DOME.SYNCMODE": 0,
    "POINTING.SETUP.DOME.MAX_DEVIATION": 1.0,
    "POSITION.EQUATORIAL.RA_J2000": 5.5,
    "POSITION.EQUATORIAL.DEC_J2000": -30.0,
    "POSITION.HORIZONTAL.AZ": 120.0,
    "POSITION.HORIZONTAL.ALT": 60.0,
    "POSITION.HORIZONTAL.DOME": 10.0,
    "POSITION.INSTRUMENTAL.DOME[0].CURRPOS": 10.0,
    "POSITION.INSTRUMENTAL.DOME[0].OFFSET": 0.0,
    "POSITION.INSTRUMENTAL.HA.OFFSET": 0.0,
    "POSITION.INSTRUMENTAL.DEC.OFFSET": 0.0,
    "POSITION.INSTRUMENTAL.DEC.MOTION_STATE": 0,
    "POSITION.LOCAL.SIDEREAL_TIME": 6.0,
    "AUXILIARY.DOME.REALPOS": 0,
    "AUXILIARY.DOME.OPEN_MASK": 0,
    "SERVER.UPTIME": 1234,
    "OBJECT.EQUATORIAL.RA": 0.0,
    "OBJECT.EQUATORIAL.DEC": 0.0,
    "OBJECT.EQUATORIAL.EPOCH": 2000.0,
}
for _i in range(6):
    OVERRIDES[f"POSITION.INSTRUMENTAL.FOCUS[{_i}].REALPOS"] = 1.0 + _i
    OVERRIDES[f"POSITION.INSTRUMENTAL.FOCUS[{_i}].OFFSET"] = 0.0
    OVERRIDES[f"POSITION.INSTRUMENTAL.FOCUS[{_i}].MOTION_STATE"] = 0
    OVERRIDES[f"POSITION.INSTRUMENTAL.FOCUS[{_i}].LIMIT_STATE"] = 0

STORE = RECORDED | OVERRIDES

# what TSI answers for a variable it does not have
UNKNOWN = Reply("UNKNOWN", "UNKNOWN")


def encode(name, value):
    """A stored value as TSI writes it: (!TYPE, value, events)."""
    if isinstance(value, Reply):
        return value.type, value.value, value.events
    # TSI has no type for meta names like REALPOS!MIN
    meta = "!" in name
    if isinstance(value, str):
        return "INVALID" if meta else "3", f'"{value}"', ()
    if isinstance(value, int):
        return "INVALID" if meta else "1", str(value), ()
    return "INVALID" if meta else "2", repr(float(value)), ()


def decode(old, value):
    """A SET value as the fake stores it."""
    if len(value) >= 2 and value[0] == value[-1] == '"':
        return value[1:-1]
    kind = type(old) if isinstance(old, int | float) else float
    try:
        return kind(float(value)) if kind is int else kind(value)
    except ValueError:
        return value


def dome_slit(store, value):
    opened = float(value) > 0
    store["AUXILIARY.DOME.REALPOS"] = 1 if opened else 0
    store["AUXILIARY.DOME.OPEN_MASK"] = 0b10 if opened else 0


def dome_arrives(store, value):
    store["POSITION.INSTRUMENTAL.DOME[0].CURRPOS"] = float(value)


def telescope_stops(store, value):
    store["TELESCOPE.MOTION_STATE"] = 0
    store["POINTING.TRACK"] = 0


class FakeTSI:
    """Answers GET (with !TYPE), SET and ABORT from `store`, as TSI does.

    Faults to inject, matched against a command's text:
      hold            never complete a command containing it
      drop_on         close the connection, no reply, on a command containing it
    and keyed by variable name:
      delay[name]     complete a SET of it this many seconds later
      set_errors      SET answers EVENT ERROR name:code text, then COMPLETE
      command_errors  the command answers COMMAND ERROR <word> and nothing more
    and for every connection: `chunk` bytes per write with `chunk_pause`
    between (partial lines), `drop()` and `broadcast(line)`.
    """

    def __init__(self, welcome=True):
        self.store = dict(STORE)
        self.hold = set()
        self.delay = {}
        self.drop_on = set()
        self.set_errors = {}
        self.command_errors = {}
        self.chunk = None
        self.chunk_pause = 0.002
        self.reject = False
        self.sets = []
        self.received = []
        # for each delayed SET: how many commands had arrived when it completed
        self.completed_after = {}
        self.logins = []
        self.on_set = {
            "AUXILIARY.DOME.TARGETPOS": dome_slit,
            "POSITION.INSTRUMENTAL.DOME[0].TARGETPOS": dome_arrives,
            "TELESCOPE.STOP": telescope_stops,
        }
        self.lock = threading.Lock()
        self._welcome = welcome
        self._conns = {}
        self._numbers = iter(range(1, 1000))
        self._srv = socket.create_server(("127.0.0.1", 0))
        self.port = self._srv.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self):
        self._srv.close()
        self.drop()

    def drop(self):
        """Close every client connection, as a TSI restart or a cut cable would."""
        with self.lock:
            conns, self._conns = list(self._conns.values()), {}
        for conn, _ in conns:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()

    @property
    def connections(self):
        with self.lock:
            return len(self._conns)

    def broadcast(self, line):
        with self.lock:
            conns = list(self._conns.values())
        for conn, send_lock in conns:
            self._send(conn, send_lock, [line])

    def set_values(self, key):
        with self.lock:
            return [v for k, v in self.sets if k == key]

    def commands(self, text):
        """Command lines received that contain text."""
        with self.lock:
            return [line for line in self.received if text in line]

    def first(self, text):
        """The position of the first command received that contains text."""
        with self.lock:
            return next(i for i, line in enumerate(self.received) if text in line)

    def _serve(self):
        while True:
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return
            if self.reject:
                conn.close()
                continue
            number = next(self._numbers)
            send_lock = threading.Lock()
            with self.lock:
                self._conns[number] = (conn, send_lock)
            threading.Thread(
                target=self._handle, args=(conn, send_lock, number), daemon=True
            ).start()

    def _send(self, conn, send_lock, lines):
        data = ("\n".join(lines) + "\n").encode("latin-1")
        step = self.chunk or len(data)
        try:
            with send_lock:
                for i in range(0, len(data), step):
                    conn.sendall(data[i : i + step])
                    if self.chunk:
                        time.sleep(self.chunk_pause)
        except OSError:
            pass

    def _handle(self, conn, send_lock, number):
        try:
            if self._welcome:
                self._send(
                    conn,
                    send_lock,
                    [f"TPL2 2.0 CONN {number} AUTH PLAIN,MD5 ENC MESSAGE fake"],
                )
            buf = b""
            while data := conn.recv(4096):
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    line = line.decode("latin-1").strip()
                    out = self._reply(line, conn, send_lock, number)
                    if out is None:
                        conn.close()
                        return
                    if out:
                        self._send(conn, send_lock, out)
        except OSError:
            return
        finally:
            with self.lock:
                self._conns.pop(number, None)

    def _reply(self, line, conn, send_lock, number):
        if line.startswith("AUTH"):
            user, password = re.findall(r'"([^"]*)"', line)
            self.logins.append(user)
            return [
                "AUTH OK 3 3" if (user, password) == (USER, PASSWORD) else "AUTH ERROR"
            ]
        with self.lock:
            self.received.append(line)
        m = re.match(r"(\d+) (\w+) (.*)", line)
        if not m:
            return []
        cid, verb, rest = m.groups()
        objects = rest.split(";") if verb == "GET" else [rest.partition("=")[0]]
        names = {obj.removesuffix("!TYPE") for obj in objects}
        if any(text in line for text in self.drop_on):
            return None
        held = any(text in line for text in self.hold)
        for name in names:
            if name in self.command_errors:
                return [f"{cid} COMMAND ERROR {self.command_errors[name]}"]
        out = [f"{cid} COMMAND OK"]
        if verb == "GET":
            out += self._get(cid, objects, number)
        elif verb == "SET":
            key, _, value = rest.partition("=")
            done = self._set(cid, key, value, out)
            if key in self.delay:
                timer = threading.Timer(
                    self.delay[key], self._complete_later, (conn, send_lock, key, done)
                )
                timer.daemon = True
                timer.start()
                return out
            out += done
            if held:
                return out
            return out + [f"{cid} COMMAND COMPLETE"]
        elif verb == "ABORT":
            # TSI ends the aborted command, then the abort
            out.insert(0, f"{rest} COMMAND ABORTEDBY {cid}")
        else:
            return [f"{cid} COMMAND ERROR UNKNOWN"]
        if held:
            return out
        return out + [f"{cid} COMMAND COMPLETE"]

    def _get(self, cid, objects, number):
        out = []
        with self.lock:
            for obj in objects:
                base = obj.removesuffix("!TYPE")
                kind, value, events = encode(base, self.store.get(base, UNKNOWN))
                if obj.endswith("!TYPE"):
                    out.append(f"{cid} DATA INLINE {obj}={kind}")
                    continue
                for event in events:
                    out.append(f"{cid} EVENT {event}")
                    # TSI tells every other session too, under its own id
                    self._tell_others(
                        number, f"{(number << 32) + int(cid)} EVENT {event}"
                    )
                out.append(f"{cid} DATA INLINE {obj}={value}")
        return out

    def _set(self, cid, key, value, out):
        with self.lock:
            self.sets.append((key, value))
            if key in self.set_errors:
                code, text = self.set_errors[key]
                return [f"{cid} EVENT ERROR {key}:{code} {text}"]
            self.store[key] = decode(self.store.get(key), value)
            if key in self.on_set:
                self.on_set[key](self.store, value)
        tail = [f"{cid} DATA OK {key}"]
        return tail + ([f"{cid} COMMAND COMPLETE"] if key in self.delay else [])

    def _complete_later(self, conn, send_lock, key, lines):
        with self.lock:
            self.completed_after[key] = len(self.received)
        self._send(conn, send_lock, lines)

    def _tell_others(self, number, line):
        for other, (conn, send_lock) in self._conns.items():
            if other != number:
                threading.Thread(
                    target=self._send, args=(conn, send_lock, [line]), daemon=True
                ).start()


@pytest.fixture
def tsi():
    server = FakeTSI()
    yield server
    server.close()


@pytest.fixture
def silent_tsi():
    """Accepts the connection and never sends the welcome line."""
    server = FakeTSI(welcome=False)
    yield server
    server.close()


@pytest.fixture
def recorded():
    """The recorded variables, and the lines TSI sent under other sessions' ids."""
    return dict(RECORDED), list(FOREIGN)


@pytest.fixture
def credentials():
    return USER, PASSWORD


@pytest.fixture
def connect(tsi):
    """Makes clients of a fake TSI, quick to give up, closed after the test."""
    clients = []

    def make(server=None, user=USER, password=PASSWORD, **options):
        options = {"timeout": 2.0, "retry_interval": 0.5} | options
        server = server or tsi
        tpl = TPLClient("127.0.0.1", server.port, user, password, **options)
        clients.append(tpl)
        return tpl

    yield make
    for tpl in clients:
        tpl.close()


@pytest.fixture
def client(connect):
    return connect().open()


def free_port():
    # a random port collides with the many client sockets these tests open
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_bus():
    bus = Bus(f"tcp://127.0.0.1:{free_port()}")
    thread = threading.Thread(target=bus.run_forever, daemon=True)
    thread.start()
    assert bus._bus_started.wait(5)
    return bus, thread


@pytest.fixture
def bus():
    bus, thread = start_bus()
    yield bus
    bus.shutdown()
    thread.join(timeout=10)


@pytest.fixture
def other_bus():
    """A second bus in the process: calls from it go over TCP and get encoded."""
    bus, thread = start_bus()
    yield bus
    bus.shutdown()
    thread.join(timeout=10)


@pytest.fixture
def manager(bus):
    manager = Manager(bus, site=Site())
    yield manager
    manager.shutdown()


@pytest.fixture
def chimera_log(caplog):
    # chimera's logger does not propagate to the root logger caplog listens on
    logger = logging.getLogger("chimera")
    # the command waits log at DEBUG on every poll; only errors are asserted on
    caplog.set_level(logging.WARNING, logger="chimera")
    logger.addHandler(caplog.handler)
    yield caplog
    logger.removeHandler(caplog.handler)


@pytest.fixture
def astelco(tsi, manager):
    """Starts the drivers on the manager, each with its own fake TSI session."""

    session = {
        "tpl_host": "127.0.0.1",
        "tpl_port": tsi.port,
        "tpl_user": USER,
        "tpl_password": PASSWORD,
        "tpl_timeout": 5.0,
    }

    class Astelco:
        def telescope(self, **config):
            config = (
                session
                | {
                    "maxidletime": 0.2,
                    "sensors": 1,
                    "stabilization_time": 0.1,
                }
                | config
            )
            return manager.add_class(AstelcoTelescope, "tel", config)

        def dome(self, **config):
            config = (
                session
                | {
                    "telescope": "/AstelcoTelescope/tel",
                    "maxidletime": 0.25,
                }
                | config
            )
            return manager.add_class(AstelcoDome, "dome", config)

        def focuser(self, **config):
            config = session | config
            return manager.add_class(AstelcoFocuser, "foc", config)

        def instance(self, location):
            return manager.resources.get(location).instance

    yield Astelco()
    # while the fake TSI still answers
    manager.shutdown()


def wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


@pytest.fixture
def waiter():
    return wait_for


def errors(log, text):
    return [r for r in log.records if r.levelno >= logging.ERROR and text in r.message]


@pytest.fixture
def logged_errors(chimera_log):
    return lambda text: errors(chimera_log, text)
