# SPDX-FileCopyrightText: 2015-present Tiago Ribeiro de Souza <tiago.astro@gmail.com>
# SPDX-FileCopyrightText: 2015-present William Schoenell <wschoenell@gmail.com>
# SPDX-License-Identifier: GPL-2.0-or-later
"""A fake TSI server speaking enough TPL2 for the drivers, and a Manager on a Bus."""

import logging
import re
import socket
import threading
import time

import pytest
from chimera.core.bus import Bus
from chimera.core.manager import Manager
from chimera.core.site import Site

from chimera_astelco.instruments import tpl as tpl_module
from chimera_astelco.instruments.astelcodome import AstelcoDome
from chimera_astelco.instruments.astelcofocuser import AstelcoFocuser
from chimera_astelco.instruments.astelcotelescope import AstelcoTelescope
from chimera_astelco.instruments.tpl import TPL

STORE = {
    "TELESCOPE.CONFIG.MOUNTOPTIONS": '"HA-DEC"',
    "TELESCOPE.READY_STATE": 1.0,
    "TELESCOPE.MOTION_STATE": 0,
    "TELESCOPE.STATUS.GLOBAL": 0,
    "TELESCOPE.STATUS.LIST": '""',
    "POINTING.TRACK": 0,
    "POINTING.SLEWTIME": 1.0,
    "POINTING.MODEL.TYPE": -1,
    "POINTING.MODEL.FILE": '"none.dat"',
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
    "AUXILIARY.SENSOR[1].DESCRIPTION": '"Mirror temperature"',
    "AUXILIARY.SENSOR[1].VALUE": 12.5,
    "AUXILIARY.SENSOR[1].UNITY": '"C"',
    "SERVER.UPTIME": 1234,
    "OBJECT.EQUATORIAL.RA": 0.0,
    "OBJECT.EQUATORIAL.DEC": 0.0,
    "OBJECT.EQUATORIAL.EPOCH": 2000.0,
}
for _i in range(6):
    STORE[f"POSITION.INSTRUMENTAL.FOCUS[{_i}].REALPOS"] = 1.0 + _i
    STORE[f"POSITION.INSTRUMENTAL.FOCUS[{_i}].OFFSET"] = 0.0
    STORE[f"POSITION.INSTRUMENTAL.FOCUS[{_i}].MOTION_STATE"] = 0
    STORE[f"POSITION.INSTRUMENTAL.FOCUS[{_i}].LIMIT_STATE"] = 0


def tsi_type(value):
    if isinstance(value, str):
        return 0
    if isinstance(value, int):
        return 1
    return 2


def convert(old, value):
    if isinstance(old, str):
        return value
    try:
        return type(0.0 if old is None else old)(value)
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
    """Answers GET (with !TYPE) and SET from STORE. Objects in `hold` never
    complete, and `on_set[key](store, value)` runs after a SET of key."""

    def __init__(self, welcome=True):
        self.store = dict(STORE)
        self.hold = set()
        self.sets = []
        self.on_set = {
            "AUXILIARY.DOME.TARGETPOS": dome_slit,
            "POSITION.INSTRUMENTAL.DOME[0].TARGETPOS": dome_arrives,
            "TELESCOPE.STOP": telescope_stops,
        }
        self.lock = threading.Lock()
        self._welcome = welcome
        self._conns = []
        self._srv = socket.create_server(("127.0.0.1", 0))
        self.port = self._srv.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def close(self):
        self._srv.close()
        for conn in self._conns:
            conn.close()

    def set_values(self, key):
        with self.lock:
            return [v for k, v in self.sets if k == key]

    def _serve(self):
        while True:
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return
            self._conns.append(conn)
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn):
        try:
            if self._welcome:
                conn.sendall(b"TPL2 2.0 CONN 1 AUTH PLAIN,MD5 ENC MESSAGE fake\n")
            buf = b""
            while data := conn.recv(4096):
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    out = self._reply(line.decode("latin-1").strip())
                    if out:
                        conn.sendall(("\n".join(out) + "\n").encode("latin-1"))
        except OSError:
            return

    def _reply(self, line):
        if line.startswith("AUTH"):
            return ["AUTH OK 3 3"]
        m = re.match(r"(\d+) (GET|SET) (.*)", line)
        if not m:
            return []
        cid, verb, rest = m.groups()
        out = [f"{cid} COMMAND OK"]
        with self.lock:
            if verb == "GET":
                objects = rest.split(";")
                for obj in objects:
                    base = obj.removesuffix("!TYPE")
                    if base not in self.store:
                        continue
                    value = self.store[base]
                    if obj.endswith("!TYPE"):
                        value = tsi_type(value)
                    out.append(f"{cid} DATA INLINE {obj}={value}")
                if any(obj.removesuffix("!TYPE") in self.hold for obj in objects):
                    return out
            else:
                key, _, value = rest.partition("=")
                self.sets.append((key, value))
                self.store[key] = convert(self.store.get(key), value)
                if key in self.on_set:
                    self.on_set[key](self.store, value)
        out.append(f"{cid} COMMAND COMPLETE")
        return out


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


@pytest.fixture(autouse=True)
def tpl_debug_log(tmp_path, monkeypatch):
    # TPL writes a debug log under the chimera config directory
    monkeypatch.setattr(tpl_module, "SYSTEM_CONFIG_DIRECTORY", str(tmp_path))
    yield
    for name in list(logging.Logger.manager.loggerDict):
        if name.startswith("_tpldebug_"):
            logger = logging.getLogger(name)
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()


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
    """Starts TPL and the drivers on the manager, against the fake TSI."""

    class Astelco:
        def tpl(self, **config):
            config = {"tpl_port": tsi.port, "freq": 200.0, "waittime": 0.01} | config
            return manager.add_class(TPL, "tpl", config)

        def telescope(self, **config):
            config = {
                "tpl": "/TPL/tpl",
                "maxidletime": 0.2,
                "sensors": 1,
                "stabilization_time": 0.1,
            } | config
            return manager.add_class(AstelcoTelescope, "tel", config)

        def dome(self, **config):
            config = {
                "tpl": "/TPL/tpl",
                "telescope": "/AstelcoTelescope/tel",
                "maxidletime": 0.25,
            } | config
            return manager.add_class(AstelcoDome, "dome", config)

        def focuser(self, **config):
            config = {"tpl": "/TPL/tpl"} | config
            return manager.add_class(AstelcoFocuser, "foc", config)

        def instance(self, location):
            return manager.resources.get(location).instance

    yield Astelco()
    # while the fake TSI still answers: a TPL command it drops blocks for minutes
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
