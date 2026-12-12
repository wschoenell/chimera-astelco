# SPDX-FileCopyrightText: 2015-present Tiago Ribeiro de Souza <tiago.astro@gmail.com>
# SPDX-FileCopyrightText: 2015-present William Schoenell <wschoenell@gmail.com>
# SPDX-License-Identifier: GPL-2.0-or-later
"""The TPL client against the fake TSI: the recorded replies, then the faults."""

import logging
import threading
import time

import msgspec
import pytest

from chimera_astelco.tpl import (
    TRACE,
    TPLCommandError,
    TPLConnectionError,
    TPLException,
    TPLTimeout,
)


def test_recorded_values_read_as_python(client, tsi, recorded):
    variables, _ = recorded
    tsi.store.update(variables)
    assert client.get("TELESCOPE.CONFIG.MOUNTOPTIONS") == "HA-DEC"
    assert client.get("AUXILIARY.SENSOR[3].DESCRIPTION") == "TM1"
    assert client.get("AUXILIARY.SENSOR[3].VALUE") == 15.9399995803833
    assert client.get("POINTING.MODEL.FILE") == ""
    assert client.get("POSITION.INSTRUMENTAL.HA.OFFSET") == -2.803594e-10
    # a meta name has no !TYPE: its value is read as written
    assert client.get("POSITION.INSTRUMENTAL.FOCUS[0].REALPOS!MIN") == -5.0
    track = client.get("POINTING.TRACK")
    assert track == 0 and type(track) is int
    ready = client.get("TELESCOPE.READY_STATE")
    assert ready == 1.0 and type(ready) is float


def test_tsi_error_words_read_as_none(client, tsi, recorded):
    variables, _ = recorded
    tsi.store.update(variables)
    # FAILED 1, after an EVENT ERROR: a GET still completes
    assert client.get("AUXILIARY.SENSOR[2].DESCRIPTION") is None
    assert client.get("POINTING.MODEL.CALCULATE") is None
    # UNKNOWN and DIMENSION
    assert client.get("AUXILIARY.SENSOR[1].UNITY") is None
    assert client.get("AUXILIARY.SENSOR[7].DESCRIPTION") is None
    assert client.get("NO.SUCH.VARIABLE") is None


def test_types_are_asked_once_per_connection(client, tsi, waiter):
    for _ in range(3):
        assert client.get("POINTING.SLEWTIME") == 1.0
    assert len(tsi.commands("POINTING.SLEWTIME!TYPE")) == 1

    # a restarted TSI may type its variables differently
    tsi.drop()
    assert waiter(lambda: not client.connected)
    assert client.get("POINTING.SLEWTIME") == 1.0
    assert len(tsi.commands("POINTING.SLEWTIME!TYPE")) == 2


def test_several_values_come_in_one_get(client, tsi):
    before = len(tsi.commands(" GET "))
    values = client.get("SERVER.UPTIME", "POINTING.TRACK", "SERVER.UPTIME")
    assert values == (1234, 0, 1234)
    gets = tsi.commands(" GET ")[before:]
    assert len(gets) == 1
    assert gets[0].split(" ", 2)[2].split(";") == [
        "SERVER.UPTIME!TYPE",
        "SERVER.UPTIME",
        "POINTING.TRACK!TYPE",
        "POINTING.TRACK",
    ]


def test_set_returns_once_tsi_completes_it(client, tsi):
    name = "POINTING.SETUP.OPTIMIZATION"
    tsi.delay[name] = 0.5
    t0 = time.monotonic()
    cmd = client.set(name, 1)
    assert time.monotonic() - t0 >= 0.5
    assert cmd.ok and cmd.status == "COMPLETE"
    assert tsi.store[name] == 1


def test_set_without_wait_returns_the_command_in_flight(client, tsi):
    name = "POINTING.SETUP.OPTIMIZATION"
    tsi.delay[name] = 0.5
    cmd = client.set(name, 1, wait=False)
    assert not cmd.complete
    assert [c["id"] for c in client.in_flight()] == [cmd.id]
    assert cmd.done(2) and cmd.ok
    assert client.in_flight() == []


def test_a_refused_set_raises(client, tsi):
    name = "POSITION.INSTRUMENTAL.FOCUS[2].OFFSET"
    tsi.set_errors[name] = (3, "Value out of range.")
    with pytest.raises(TPLCommandError, match="out of range"):
        client.set(name, 9.0)
    assert client.get("SERVER.UPTIME") == 1234


def test_a_command_error_ends_the_command_at_once(client, tsi):
    tsi.command_errors["POINTING.TRACK"] = "IDBUSY 7"
    t0 = time.monotonic()
    with pytest.raises(TPLCommandError, match="COMMAND ERROR IDBUSY 7"):
        client.set("POINTING.TRACK", 1)
    assert time.monotonic() - t0 < 1.0
    assert client.in_flight() == []


def test_unanswered_commands_time_out_and_are_forgotten(client, tsi):
    tsi.hold.add("POINTING.TRACK")
    calls = [
        lambda: client.get("POINTING.TRACK", timeout=0.5),
        lambda: client.set("POINTING.TRACK", 1, timeout=0.5),
    ]
    for call in calls:
        t0 = time.monotonic()
        with pytest.raises(TPLTimeout):
            call()
        assert 0.5 <= time.monotonic() - t0 < 1.5
    assert client.in_flight() == []
    assert client.get("SERVER.UPTIME") == 1234


def test_a_reply_after_the_timeout_is_ignored(client, tsi):
    name = "POINTING.SETUP.OPTIMIZATION"
    tsi.delay[name] = 0.8
    with pytest.raises(TPLTimeout):
        client.set(name, 1, timeout=0.3)
    # the late DATA OK and COMPLETE arrive
    time.sleep(0.8)
    assert client.connected
    assert client.get("SERVER.UPTIME") == 1234


@pytest.mark.parametrize("chunk", [1, 7])
def test_lines_split_across_reads(connect, tsi, chunk):
    tsi.chunk = chunk
    tsi.chunk_pause = 0.001
    # the welcome and the login arrive in pieces too
    client = connect().open()
    values = client.get("TELESCOPE.CONFIG.MOUNTOPTIONS", "POINTING.SLEWTIME")
    assert values == ("HA-DEC", 1.0)
    assert client.set("POINTING.SETUP.OPTIMIZATION", 2).ok
    assert tsi.store["POINTING.SETUP.OPTIMIZATION"] == 2


def test_other_sessions_lines_are_ignored(client, tsi, recorded):
    _, foreign = recorded
    name = "POINTING.SETUP.OPTIMIZATION"
    tsi.delay[name] = 0.6
    cmd = client.set(name, 1, wait=False)
    # what TSI sent under other sessions' ids, then this command's id
    # from another connection, then an id this session never sent
    for line in foreign:
        tsi.broadcast(line)
    tsi.broadcast(f"{(3 << 32) + cmd.id} EVENT ERROR {name}:1 Not this session's.")
    tsi.broadcast(f"{(3 << 32) + cmd.id} COMMAND COMPLETE")
    tsi.broadcast(f"{cmd.id + 1000} COMMAND COMPLETE")
    assert not cmd.done(0.3)
    assert cmd.done(2) and cmd.ok
    assert cmd.events == []


def test_a_drop_fails_the_commands_in_flight(
    client, tsi, credentials, chimera_log, waiter
):
    user, _ = credentials
    tsi.hold.add("POINTING.TRACK")
    cmd = client.set("POINTING.TRACK", 2, wait=False, timeout=5)
    assert waiter(lambda: tsi.set_values("POINTING.TRACK") == ["2"])
    t0 = time.monotonic()
    tsi.drop()
    assert cmd.done(2)
    assert time.monotonic() - t0 < 1.0
    assert isinstance(cmd.error, TPLConnectionError)

    # the next call logs in again, and the SET is not sent twice
    assert client.get("SERVER.UPTIME") == 1234
    assert tsi.logins == [user, user]
    assert tsi.set_values("POINTING.TRACK") == ["2"]
    assert "none is sent again" in chimera_log.text


def test_a_reader_failure_drops_the_session(
    client, tsi, credentials, chimera_log, monkeypatch
):
    user, _ = credentials
    dispatch = client._dispatch
    failed = []

    def fail_once(line):
        if not failed:
            failed.append(line)
            raise RuntimeError("a bug while reading a reply")
        dispatch(line)

    monkeypatch.setattr(client, "_dispatch", fail_once)
    tsi.hold.add("POINTING.TRACK")
    t0 = time.monotonic()
    cmd = client.set("POINTING.TRACK", 2, wait=False, timeout=5)
    assert cmd.done(2)
    assert time.monotonic() - t0 < 1.0
    assert isinstance(cmd.error, TPLConnectionError)

    # the next call logs in again
    assert client.get("SERVER.UPTIME") == 1234
    assert tsi.logins == [user, user]
    assert "a bug while reading a reply" in chimera_log.text


def test_tsi_down_fails_fast_then_recovers(client, tsi, waiter):
    tsi.reject = True
    tsi.drop()
    assert waiter(lambda: not client.connected)
    with pytest.raises(TPLConnectionError):
        client.get("SERVER.UPTIME")
    # no new attempt within retry_interval, so no wait either
    t0 = time.monotonic()
    with pytest.raises(TPLConnectionError, match="retrying later"):
        client.get("SERVER.UPTIME")
    assert time.monotonic() - t0 < 0.1

    tsi.reject = False
    time.sleep(client.retry_interval)
    assert client.get("SERVER.UPTIME") == 1234


def test_no_welcome_times_out(connect, silent_tsi):
    client = connect(silent_tsi, timeout=0.5)
    t0 = time.monotonic()
    with pytest.raises(TPLTimeout):
        client.open()
    assert time.monotonic() - t0 < 1.5


def test_a_refused_login_keeps_the_password_out(connect, caplog):
    caplog.set_level(TRACE, logger="tpl.test")
    secret = "not-the-password"
    client = connect(password=secret, log=logging.getLogger("tpl.test"))
    with pytest.raises(TPLException, match="refused") as excinfo:
        client.open()
    assert secret not in str(excinfo.value)
    assert '> AUTH PLAIN "observer" "***"' in caplog.text
    assert secret not in caplog.text


def test_the_wire_log_hides_the_password(connect, credentials, caplog):
    _, password = credentials
    caplog.set_level(TRACE, logger="tpl.test")
    client = connect(log=logging.getLogger("tpl.test")).open()
    client.get("SERVER.UPTIME")
    assert "> 1 GET SERVER.UPTIME!TYPE;SERVER.UPTIME" in caplog.text
    assert "< 1 COMMAND COMPLETE" in caplog.text
    assert password not in caplog.text


def test_threads_share_one_session(client, tsi):
    errors = []
    sending = threading.Event()

    def work(n):
        try:
            for _ in range(20):
                assert client.get("SERVER.UPTIME", "POINTING.TRACK") == (1234, 0)
                assert client.set(f"TEST.THREAD[{n}]", n).ok
        except Exception as e:
            errors.append(e)

    def watch():
        # as get_commands_sent() does from the bus
        while sending.is_set():
            msgspec.json.encode(client.in_flight())
            time.sleep(0.001)

    sending.set()
    watcher = threading.Thread(target=watch)
    watcher.start()
    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    sending.clear()
    watcher.join(timeout=5)

    assert errors == []
    assert [tsi.store[f"TEST.THREAD[{n}]"] for n in range(8)] == list(range(8))
    assert len(tsi.logins) == 1
    assert client.in_flight() == []


def test_a_command_filed_while_the_reader_sweeps(client, tsi, monkeypatch):
    # a caller files a command while the reader walks the commands in flight
    sweeping, filed = threading.Event(), threading.Event()

    class Probe(dict):
        def values(self):
            for n, cmd in enumerate(dict.values(self)):
                yield cmd
                if n == 0 and not sweeping.is_set():
                    sweeping.set()
                    filed.wait(1)

        def __setitem__(self, key, value):
            super().__setitem__(key, value)
            filed.set()

    tsi.hold.add("POINTING.TRACK")
    held = client.set("POINTING.TRACK", 1, wait=False, timeout=10)
    monkeypatch.setattr(client, "_inflight", Probe(client._inflight))
    caller = threading.Thread(
        target=lambda: sweeping.wait(5) and client.get("SERVER.UPTIME")
    )
    caller.start()
    caller.join(timeout=10)

    assert sweeping.is_set() and filed.is_set()
    # the reader lived through it and still answers
    assert client.get("SERVER.UPTIME") == 1234
    assert not held.complete
    assert len(tsi.logins) == 1


def test_a_slow_set_does_not_hold_up_others(client, tsi):
    name = "POINTING.SETUP.OPTIMIZATION"
    tsi.delay[name] = 0.6
    slow = client.set(name, 1, wait=False)
    t0 = time.monotonic()
    assert client.get("SERVER.UPTIME") == 1234
    assert time.monotonic() - t0 < 0.3
    assert not slow.complete
    assert slow.done(2) and slow.ok


def test_abort_ends_a_running_command(client, tsi):
    tsi.hold.add("POINTING.TRACK")
    cmd = client.set("POINTING.TRACK", 2, wait=False)
    abort = client.abort(cmd)
    assert abort.result().ok
    assert cmd.done(1)
    assert isinstance(cmd.error, TPLCommandError)
    assert "ABORTEDBY" in str(cmd.error)
    assert tsi.commands(f"{abort.id} ABORT {cmd.id}")


def test_a_command_is_plain_data(client):
    cmd = client.set("POINTING.SETUP.OPTIMIZATION", 1).as_dict()
    msgspec.json.encode(cmd)
    assert cmd["complete"] and cmd["ok"]
    assert cmd["status"] == "COMPLETE"
    assert cmd["error"] is None


def test_a_closed_client_refuses(client):
    client.close()
    assert not client.connected
    with pytest.raises(TPLConnectionError, match="closed"):
        client.get("SERVER.UPTIME")
