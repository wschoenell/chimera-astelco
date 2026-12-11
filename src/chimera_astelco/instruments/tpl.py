# SPDX-FileCopyrightText: 2006-present Paulo Henrique Silva <ph.silva@gmail.com>
# SPDX-FileCopyrightText: 2015-present Tiago Ribeiro de Souza <tiago.astro@gmail.com>
# SPDX-License-Identifier: GPL-2.0-or-later

"""TPL2 protocol client for ASTELCO TSI servers (telnet line protocol)."""

import logging
import os
import re
import threading
import time
from collections import defaultdict

from chimera.core.chimeraobject import ChimeraObject
from chimera.core.constants import SYSTEM_CONFIG_DIRECTORY
from chimera.core.exceptions import ChimeraException
from chimera.core.lock import lock
from chimera.util.enum import Enum

from chimera_astelco import _telnetlib as telnetlib

__all__ = ["TPL"]


class TPLException(ChimeraException):
    pass


class TPLStatus(Enum):
    CONNECTED = "CONNECTED"
    CLOSED = "CLOSED"


class CMDStatus(Enum):
    DONE = "DONE"
    ABORTED = "ABORTED"
    WAITING = "WAITING"
    TIMEOUT = "TIMEOUT"


class SEND(Enum):
    OK = "OK"
    ERROR = "ERROR"


_cmd_type = defaultdict(lambda: str)

_cmd_type["0"] = str
_cmd_type["1"] = int
_cmd_type["2"] = float
_cmd_type["3"] = str


class Command:
    def __init__(self):
        self.id = 0
        self.cmd = None
        self.object = None
        self.received = []
        self.events = []
        self.dtype = str
        self.status = None
        self.allstatus = []
        self.ok = False
        self.complete = False
        self.data = []
        self.send_time = time.time()

    def __str__(self):
        return f"{self.id} {self.cmd} {self.object}\r\n"

    def as_dict(self):
        # what crosses the bus: a Command does not serialize
        return {
            "id": self.id,
            "cmd": self.cmd,
            "object": self.object,
            "status": self.status,
            "allstatus": list(self.allstatus),
            "ok": self.ok,
            "complete": self.complete,
            "data": list(self.data),
            "events": list(self.events),
        }


class TPL(ChimeraObject):
    __config__ = {
        "device": "/dev/ttyS0",
        "tpl_host": "localhost",
        "tpl_port": 65432,
        "user": "admin",
        "password": "admin",
        "freq": 2.0,
        "timeout": 60,
        "cmd_timeout": 60,
        "waittime": 0.5,
        "history": 1000,
    }

    def __init__(self):
        ChimeraObject.__init__(self)

        self.sock = None

        # Command counter
        self.next_command_id = 1
        self.last_cmd_deleted = 0

        # Store received objects
        self.commands_sent = {}
        # sendcomm() inserts from bus handler threads while control() iterates
        self._commands_lock = threading.Lock()

        self._expect = [
            r"(?P<CMDID>\d+) DATA INLINE (?P<OBJECT>\S+)=(?P<VALUE>.+)",
            r"(?P<CMDID>\d+) DATA OK (?P<OBJECT>\S+)",
            r"(?P<CMDID>\d+) COMMAND (?P<STATUS>\S+)",
            r"(?P<CMDID>\d+) EVENT ERROR (?P<OBJECT>\S+):(?P<ENCM>(.*?)\s*)",
        ]

        self._debuglog = None

    def __start__(self):
        self.set_hz(self["freq"])

        # debug log
        logfile = os.path.join(
            SYSTEM_CONFIG_DIRECTORY,
            "tpl_001_{}.log".format(time.strftime("%Y%m%d-%H%M%S")),
        )
        index = 2
        while os.path.exists(logfile):
            logfile = os.path.join(
                SYSTEM_CONFIG_DIRECTORY,
                "tpl_{:03d}_{}.log".format(index, time.strftime("%Y%m%d-%H%M%S")),
            )
            index += 1

        self._debuglog = logging.getLogger(f"_tpldebug_{index - 1:03d}_")

        _log_handler = logging.FileHandler(logfile)
        _log_handler.setFormatter(
            logging.Formatter(
                fmt="%(asctime)s[%(levelname)s:%(threadName)s]-%(name)s-"
                "(%(filename)s:%(lineno)d):: %(message)s"
            )
        )
        self._debuglog.setLevel(logging.DEBUG)
        self._debuglog.addHandler(_log_handler)
        self.log.setLevel(logging.INFO)

        self._debuglog.debug("tpl START")
        self.open()

        return True

    def __stop__(self):
        self._debuglog.debug("tpl STOP")
        self.close()

    @lock
    def control(self):
        # check if there is any incomplete command
        commands = self._commands()
        incomplete = any(not cmd.complete for cmd in commands)
        if incomplete:
            self._debuglog.debug("[control] TPL has incomplete commands")
            for cmd in commands:
                if not cmd.complete:
                    self._debuglog.debug(f"[control] Command {cmd.id} not complete")
        else:
            return True

        try:
            exp_recv = self.expect()
        except Exception as e:
            self.log.error(
                "Could not retrieve information from telescope server. Server may be "
                "down! Reconnecting and re-sending incomplete commands."
            )
            self.log.exception(e)
            self._debuglog.exception(e)

            self.connect()
            for cmd in commands:
                if not cmd.complete:
                    self._debuglog.warning(f"Resending: {cmd}")
                    self.send(cmd)
            return True

        self._debuglog.debug(f"[control] Received {len(exp_recv)} commands")

        for recv in exp_recv:
            self._debuglog.debug(recv[2])
            cmdid = int(recv[1].group("CMDID"))
            if cmdid not in self.commands_sent:
                self._debuglog.warning(f"Received a bad command id {cmdid}. Skipping")
                continue

            self.commands_sent[cmdid].received.append(recv[2])

            try:
                if "DATA INLINE" in recv[2]:
                    if "!TYPE" in recv[2]:
                        self.commands_sent[cmdid].dtype = _cmd_type[
                            recv[1].group("VALUE")
                        ]
                    else:
                        self.commands_sent[cmdid].data.append(
                            self.commands_sent[cmdid].dtype(
                                recv[1].group("VALUE").replace('"', "")
                            )
                        )
                elif "COMMAND" in recv[2]:
                    self.commands_sent[cmdid].status = recv[1].group("STATUS")
                    self.commands_sent[cmdid].allstatus.append(recv[1].group("STATUS"))
                    if self.commands_sent[cmdid].status == "OK":
                        self.commands_sent[cmdid].ok = True
                    elif self.commands_sent[cmdid].status == "COMPLETE":
                        self.commands_sent[cmdid].complete = True

                elif "EVENT ERROR" in recv[2]:
                    self.commands_sent[cmdid].events.append(recv[1].group("ENCM"))

            except Exception as e:
                self.log.error(f"[control] Error on command: {recv[2][:-1]}")
                self.commands_sent[cmdid].ok = False
                self.commands_sent[cmdid].complete = True
                self.log.exception(e)

        # Check size of commands and clear history
        with self._commands_lock:
            while len(self.commands_sent) > int(self["history"]):
                self.last_cmd_deleted += 1
                self._debuglog.debug(
                    "[control] Cleaning command history. Deleting cmd with id: "
                    f"{self.last_cmd_deleted}"
                )
                self.commands_sent.pop(self.last_cmd_deleted)

        # Check for timed-out commands
        for cmd in self._commands():
            if time.time() > cmd.send_time + self["cmd_timeout"]:
                self._debuglog.warning(
                    f"Command {cmd.id} timed out! Marking as complete with status "
                    "TIMEOUT."
                )
                cmd.complete = True
                cmd.ok = False
                cmd.status = "TIMEOUT"

        self._debuglog.debug("[control] Done")

        return True

    def expect(self):
        buff = b""
        recv = None
        while recv != b"":
            recv = self.sock.read_very_eager()
            buff += recv

        ret = []

        for line in buff.decode("latin-1").split("\n"):
            if len(line) < 1:
                continue
            for exp in self._expect:
                re_exp = re.search(exp, line)
                if re_exp:
                    ret.append((0, re_exp, line))
                    break

        return ret

    def _commands(self):
        with self._commands_lock:
            return list(self.commands_sent.values())

    @lock
    def open(self):
        self.log.info(
            "Connecting to TSI server @ {}:{}".format(
                self["tpl_host"], int(self["tpl_port"])
            )
        )

        self.connect()

    @lock
    def close(self):
        self.disconnect()

    def connect(self):
        """
        Connect to tpl server
        """

        self.log.info("Connecting to {}:{}".format(self["tpl_host"], self["tpl_port"]))

        # Open the socket
        self.sock = telnetlib.Telnet(
            self["tpl_host"], int(self["tpl_port"]), self["timeout"]
        )

        # Read in welcome message up to the end
        s = self.sock.expect(
            [
                rb"TPL2\s+(?P<TPL2>\S+)\s+CONN\s+(?P<CONN>\d+)\s+"
                rb"AUTH\s+(?P<AUTH>\S+(,\S+)*)\s+"
                rb"ENC MESSAGE (?P<ENCM>(.*?)\s*\n)"
            ],
            timeout=self["timeout"],
        )
        if s[1] is None:
            self.sock.close()
            raise TPLException(
                "Error connecting to {}:{}. Got no answer.".format(
                    self["tpl_host"], self["tpl_port"]
                )
            )

        # parse information
        self.protocol_version = s[1].group("TPL2").decode("latin-1")
        self.conn = s[1].group("CONN").decode("latin-1")
        self.auth_methods = s[1].group("AUTH").decode("latin-1")
        self.encmsg = s[1].group("ENCM").decode("latin-1")

        # Sends credentials
        self.send('AUTH PLAIN "' + self["user"] + '" "' + self["password"] + '"\r\n')
        s = self.sock.expect(
            [rb"AUTH\s+(?P<AUTH>\S+)\s+(?P<read_level>\d)\s+(?P<write_level>\d)\n"],
            timeout=self["timeout"],
        )

        if (not s[1]) or (s[1].group("AUTH") != b"OK"):
            self.sock.close()
            raise TPLException("Not authorized.")

        self.read_level = int(s[1].group("read_level"))
        self.write_level = int(s[1].group("write_level"))

    def disconnect(self):
        """
        Disconnect from tpl server
        """
        self.log.info(
            "Disconnecting from {}:{}".format(self["tpl_host"], self["tpl_port"])
        )

        self.sock.close()

    @lock
    def get_next_id(self):
        ocmid = self.next_command_id
        self.next_command_id += 1
        return ocmid

    def get_cmd(self, cmdid):
        cmd = self.commands_sent.get(cmdid)
        if cmd is None:
            self.log.warning(f"cmdid {cmdid} does not exists.")
            return None
        return cmd.as_dict()

    def get_commands(self):
        return [cmd.as_dict() for cmd in self._commands()]

    def sendcomm(self, comm, obj):
        cmd = Command()
        cmd.id = self.get_next_id()
        cmd.cmd = comm
        cmd.object = obj
        cmd.data = []
        cmd.allstatus = []

        with self._commands_lock:
            self.commands_sent[cmd.id] = cmd
        status = self.send(cmd)

        if status != SEND.OK:
            self.commands_sent[cmd.id].status = status

        return cmd.id

    def send(self, message="\r\n"):
        msg = str(message)
        self._debuglog.debug(msg[:-1])

        try:
            self.sock.write(msg.encode("latin-1"))
        except Exception as e:
            self.log.exception(e)
            self.log.warning("Reseting connection...")
            self.close()
            self.open()
            try:
                self.sock.write(msg.encode("latin-1"))
            except Exception as e:
                self.log.exception(e)
                return SEND.ERROR

        return SEND.OK

    def get(self, obj, wait=False):
        ret = self.sendcomm("GET", obj)

        if wait:
            start = time.time()
            while self.commands_sent[ret].status != "COMPLETE":
                if time.time() > start + self["timeout"]:
                    self.log.warning(f"Command {ret} timed out...")
                    break
                continue

        return ret

    def set(self, obj, value, wait=False, binary=False):
        cmid = None

        if not binary:
            cmid = self.sendcomm("SET", obj + "=" + str(value))
        else:
            cmid = self.sendcomm("SET", (obj + ":", len(value)))
            self.sock.write(value.tobytes())
        if wait:
            start = time.time()
            while not self.commands_sent[cmid].status == "COMPLETE":
                if time.time() > start + self["timeout"]:
                    self.log.warning(f"Command {cmid} timed out...")
                    break
                continue

        return cmid

    def getobject(self, obj):
        ocmid = self.get(obj + "!TYPE;" + obj, wait=True)

        start = time.time()
        while not self.commands_sent[ocmid].complete:
            time.sleep(self["waittime"])
            if time.time() > start + self["timeout"]:
                break

        if len(self.commands_sent[ocmid].data) > 0:
            return self.commands_sent[ocmid].data[0]
        else:
            cmd = str(self.commands_sent[ocmid])
            self.log.warning(f"Command {cmd[:-2]} returned nothing...")
            return None

    def succeeded(self, cmdid):
        return self.commands_sent[cmdid].status == "COMPLETE"
