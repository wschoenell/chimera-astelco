# SPDX-FileCopyrightText: 2015-present Tiago Ribeiro de Souza <tiago.astro@gmail.com>
# SPDX-FileCopyrightText: 2015-present William Schoenell <wschoenell@gmail.com>
# SPDX-License-Identifier: GPL-2.0-or-later
"""TPL against the fake TSI server, through a Manager on a Bus."""

import threading
import time

import msgspec
import pytest
from chimera.core.exceptions import ChimeraObjectException
from chimera.core.proxy import Proxy

from chimera_astelco.instruments import tpl as tpl_module
from chimera_astelco.instruments.tpl import TPL, TPLException


def test_get_cmd_is_plain_data(astelco, logged_errors):
    tpl = astelco.tpl()
    cmdid = tpl.set("POINTING.SETUP.OPTIMIZATION", 1, wait=True)
    cmd = tpl.get_cmd(cmdid)
    assert isinstance(cmd, dict)
    assert cmd["id"] == cmdid
    assert cmd["complete"] and cmd["ok"]
    assert cmd["status"] == "COMPLETE"
    msgspec.json.encode(cmd)

    cmdid = tpl.get("POINTING.SLEWTIME!TYPE;POINTING.SLEWTIME", wait=True)
    assert tpl.get_cmd(cmdid)["data"] == [1.0]
    assert cmdid in [c["id"] for c in tpl.get_commands()]
    assert not logged_errors("serialization issue")


def test_get_cmd_from_another_bus(astelco, bus, other_bus):
    astelco.tpl()
    tpl = Proxy(f"{bus.url.bus}/TPL/tpl", other_bus)
    cmdid = tpl.set("POINTING.SETUP.OPTIMIZATION", 2, wait=True)
    cmd = tpl.get_cmd(cmdid)
    assert cmd["complete"] and cmd["status"] == "COMPLETE"
    assert tpl.getobject("POINTING.SETUP.OPTIMIZATION") == 2


def test_command_filed_while_control_iterates(
    astelco, manager, monkeypatch, logged_errors
):
    # a handler thread preempted between taking its id and filing its command,
    # resumed while control() is half-way through the commands sent
    in_window, control_reading, filed = (threading.Event() for _ in range(3))
    loop = {}

    class Probe(tpl_module.Command):
        @property
        def complete(self):
            if (
                in_window.is_set()
                and threading.get_native_id() == loop.get("id")
                and not control_reading.is_set()
            ):
                control_reading.set()
                filed.wait(5)
            return self._complete

        @complete.setter
        def complete(self, value):
            self._complete = value

        def __setattr__(self, name, value):
            super().__setattr__(name, value)
            if name == "object" and value == "TEST.RACE":
                in_window.set()
                control_reading.wait(5)

        def __str__(self):
            if self.object == "TEST.RACE":
                filed.set()
            return super().__str__()

    monkeypatch.setattr(tpl_module, "Command", Probe)
    tpl = astelco.tpl()
    assert tpl.getobject("SERVER.UPTIME") == 1234
    loop["id"] = astelco.instance("/TPL/tpl").__loop_native_id__

    inserter = threading.Thread(
        target=manager.get_proxy("/TPL/tpl").sendcomm, args=("GET", "TEST.RACE")
    )
    inserter.start()
    inserter.join(timeout=10)
    assert control_reading.is_set() and filed.is_set()
    time.sleep(0.5)  # the rest of that control() cycle

    assert not logged_errors("control() raised")
    assert tpl.get_cmd(2)["object"] == "TEST.RACE"


def test_no_welcome_is_a_tpl_error(manager, silent_tsi):
    with pytest.raises(ChimeraObjectException) as excinfo:
        manager.add_class(TPL, "tpl", {"tpl_port": silent_tsi.port, "timeout": 1})
    assert isinstance(excinfo.value.__context__, TPLException)
