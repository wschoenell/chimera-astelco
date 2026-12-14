# SPDX-FileCopyrightText: 2015-present Tiago Ribeiro de Souza <tiago.astro@gmail.com>
# SPDX-FileCopyrightText: 2015-present William Schoenell <wschoenell@gmail.com>
# SPDX-License-Identifier: GPL-2.0-or-later
"""Telescope, dome and focuser against the fake TSI server, through a Manager."""

import math
import threading
import time

import msgspec
import pytest
from chimera.core.exceptions import ChimeraObjectException
from chimera.core.proxy import Proxy
from chimera.interfaces.dome import DomeStatus, Mode
from chimera.interfaces.focuser import FocuserAxis
from chimera.interfaces.telescope import AlignMode, TelescopeStatus

from chimera_astelco.instruments.astelcotelescope import AstelcoTelescope
from chimera_astelco.tpl import TPLException


def lst_hours(manager):
    return manager.site.lst_in_rads() * 12 / math.pi


def test_site_is_read_as_degrees(astelco, tsi, manager, logged_errors):
    astelco.telescope()
    site = manager.site
    assert tsi.store["POINTING.SETUP.LOCAL.LATITUDE"] == pytest.approx(
        site.latitude_in_degs()
    )
    assert tsi.store["POINTING.SETUP.LOCAL.LONGITUDE"] == pytest.approx(
        site.longitude_in_degs()
    )
    assert not logged_errors("serialization issue")


def test_ha_dec_mount_is_polar(astelco):
    tel = astelco.telescope()
    assert tel.get_align_mode() == AlignMode.POLAR


def test_control_runs_the_pier_flip_check(astelco, tsi, manager, waiter):
    tsi.store["POINTING.TRACK"] = 1
    tsi.store["POSITION.EQUATORIAL.RA_J2000"] = (lst_hours(manager) - 0.2) % 24
    tsi.store["POSITION.EQUATORIAL.DEC_J2000"] = -23.0
    astelco.telescope(pier_flip_ha=0.5)
    tel = astelco.instance("/AstelcoTelescope/tel")
    assert waiter(lambda: tel._last_ha is not None)
    assert tel._last_ha == pytest.approx(0.2, abs=0.1)


def test_pier_flip_reslews_where_the_mount_points(astelco, tsi, manager, waiter):
    tsi.store["POINTING.TRACK"] = 1
    tsi.store["POSITION.EQUATORIAL.RA_J2000"] = (lst_hours(manager) - 0.2) % 24
    tsi.store["POSITION.EQUATORIAL.DEC_J2000"] = -23.0
    astelco.telescope(pier_flip_ha=0.5)
    tel = astelco.instance("/AstelcoTelescope/tel")
    assert waiter(lambda: tel._last_ha is not None)

    # tracked past the flip hour angle
    ra = (lst_hours(manager) - 0.8) % 24
    with tsi.lock:
        tsi.store["POSITION.EQUATORIAL.RA_J2000"] = ra
    # stop tracking, slew, track again
    track = ["0", "2", "1"]
    assert waiter(lambda: tsi.set_values("POINTING.TRACK") == track, timeout=20)
    assert float(tsi.set_values("OBJECT.EQUATORIAL.RA")[-1]) == pytest.approx(ra)


def test_abort_slew_stops_a_slew_in_progress(astelco, tsi, manager, waiter):
    def slewing(store, value):
        # a slew that only ends when TELESCOPE.STOP arrives
        if value == "2":
            store["TELESCOPE.MOTION_STATE"] = 1

    tsi.on_set["POINTING.TRACK"] = slewing
    tel = astelco.telescope(max_slew_time=8)
    result = {}

    def slew():
        try:
            result["status"] = tel.slew_to_ra_dec((lst_hours(manager) + 1) % 24, -23.0)
        except Exception as e:
            result["status"] = e

    slewer = threading.Thread(target=slew)
    slewer.start()
    assert waiter(lambda: "2" in tsi.set_values("POINTING.TRACK"))

    t0 = time.monotonic()
    manager.get_proxy("/AstelcoTelescope/tel").abort_slew()
    aborted_in = time.monotonic() - t0
    slewer.join(timeout=15)

    assert aborted_in < 3
    assert tsi.set_values("TELESCOPE.STOP")
    assert result["status"] == TelescopeStatus.ABORTED


def test_telescope_command_wait_gets_plain_data(astelco, logged_errors):
    tel = astelco.telescope()
    assert tel.add_pm("star") is True
    assert not logged_errors("serialization issue")


def test_dome_command_waits_get_plain_data(astelco, logged_errors):
    dome = astelco.dome()
    assert dome.open_slit() == DomeStatus.OK
    assert dome.is_slit_open()
    assert dome.close_slit() == DomeStatus.OK
    dome.slew_to_az(42.0)
    assert dome.get_az() == 42.0
    assert not logged_errors("serialization issue")


def test_focuser_command_wait_gets_plain_data(astelco, tsi, logged_errors):
    foc = astelco.focuser()
    foc.move_out(10)
    assert tsi.store["POSITION.INSTRUMENTAL.FOCUS[2].OFFSET"] == pytest.approx(0.01)
    assert not logged_errors("serialization issue")


def test_dome_in_track_mode_leaves_the_dome_to_the_tsi(
    astelco, tsi, logged_errors, waiter
):
    tsi.store["POINTING.SETUP.DOME.SYNCMODE"] = 4
    astelco.telescope(maxidletime=2.0)
    dome = astelco.dome()
    assert dome.get_mode() == Mode.Track
    # the queue-then-slew failure needs two dome cycles of telescope polling
    assert not waiter(lambda: logged_errors("control() raised"), timeout=6)
    assert not tsi.set_values("POSITION.INSTRUMENTAL.DOME[0].TARGETPOS")
    assert tsi.store["POINTING.SETUP.DOME.SYNCMODE"] == 4


def test_dome_metadata_reports_the_live_mode(astelco):
    dome = astelco.dome()
    for switch, mode in ((dome.track, Mode.Track), (dome.stand, Mode.Stand)):
        switch()
        cards = {card[0]: card[1] for card in dome.get_metadata(None)}
        assert cards["DOME_TRK"] == str(mode)


def test_focuser_metadata_has_one_card_per_key(astelco):
    foc = astelco.focuser()
    keys = [card[0] for card in foc.get_metadata(None)]
    assert len(keys) == len(set(keys))
    assert {"ZHEX", "DZHEX", "XHEX", "DWHEX"} <= set(keys)


def test_no_welcome_is_a_tpl_error(manager, silent_tsi):
    config = {"tpl_host": "127.0.0.1", "tpl_port": silent_tsi.port, "tpl_timeout": 1}
    with pytest.raises(ChimeraObjectException) as excinfo:
        manager.add_class(AstelcoTelescope, "tel", config)
    assert isinstance(excinfo.value.__context__, TPLException)


def test_telescope_set_and_getobject_from_another_bus(astelco, bus, other_bus):
    astelco.telescope()
    tel = Proxy(f"{bus.url.bus}/AstelcoTelescope/tel", other_bus)
    cmd = tel.set("POINTING.SETUP.OPTIMIZATION", 2, wait=True)
    assert cmd["complete"] and cmd["status"] == "COMPLETE"
    assert tel.getobject("POINTING.SETUP.OPTIMIZATION") == 2
    msgspec.json.encode(tel.get_commands_sent())


def test_recorded_sensors_reach_m2control(astelco, bus, other_bus):
    # the sensors TSI reported, as configured in production
    astelco.telescope(sensors=7)
    tel = Proxy(f"{bus.url.bus}/AstelcoTelescope/tel", other_bus)
    sensors = tel.get_sensors()
    assert [entry[0] for entry in sensors] == [
        "SENSTIME",
        "ManControlSpeed",
        "TM1",
        "TM2",
        "FrontRing",
        "TubeRod",
    ]
    # as M2Control and the supervisor read them
    values = {entry[0]: entry[1] for entry in sensors}
    assert float(values["TubeRod"]) == pytest.approx(13.6)
    assert values["TM1"] - values["FrontRing"] == pytest.approx(2.96)


AXES = [FocuserAxis.X, FocuserAxis.Y, FocuserAxis.Z, FocuserAxis.U, FocuserAxis.V]


def test_focuser_axes_from_another_bus(astelco, tsi, bus, other_bus):
    astelco.focuser()
    foc = Proxy(f"{bus.url.bus}/AstelcoFocuser/foc", other_bus)
    for index, axis in enumerate(AXES):
        position = 1.0 + index
        assert foc.get_position(axis) == position
        assert foc.get_offset(axis) == 0.0
        # M2Control's move: a position in steps of the axis's step key
        step = foc[f"step_{axis.lower()}"]
        foc.move_to((position + 0.5) / step, axis=axis)
        name = f"POSITION.INSTRUMENTAL.FOCUS[{index}].OFFSET"
        assert tsi.store[name] == pytest.approx(0.5)
        assert foc.get_offset(axis) == pytest.approx(0.5)


def test_hexapod_move_waits_for_tsi(astelco, tsi):
    foc = astelco.focuser()
    name = "POSITION.INSTRUMENTAL.FOCUS[2].OFFSET"
    # TSI completes an offset SET when the hexapod stops
    tsi.delay[name] = 1.0
    t0 = time.monotonic()
    foc.move_out(10)
    assert time.monotonic() - t0 >= 1.0
    # the limits are read after the move, not while MOTION_STATE reads 0
    assert tsi.first("FOCUS[2].LIMIT_STATE") >= tsi.completed_after[name]
    assert foc.get_offset(FocuserAxis.Z) == pytest.approx(0.01)


def test_hexapod_move_times_out(astelco, tsi):
    foc = astelco.focuser(move_timeout=1)
    tsi.hold.add("SET POSITION.INSTRUMENTAL.FOCUS[2].OFFSET")
    t0 = time.monotonic()
    with pytest.raises(Exception, match="AstelcoHexapodException: Operation timed out"):
        foc.move_out(10)
    assert time.monotonic() - t0 < 3


def test_hexapod_refusal_raises(astelco, tsi):
    foc = astelco.focuser()
    name = "POSITION.INSTRUMENTAL.FOCUS[2].OFFSET"
    tsi.set_errors[name] = (3, "Value out of range.")
    # the bus re-raises a remote error as Exception, with its traceback
    with pytest.raises(Exception, match="InvalidFocusPositionException: .*range"):
        foc.move_out(10)


def test_each_instrument_has_its_own_session(astelco, tsi, credentials):
    user, _ = credentials
    astelco.telescope()
    astelco.dome()
    astelco.focuser()
    assert tsi.logins == [user] * 3
    assert tsi.connections == 3


def test_telescope_logs_in_again_after_a_drop(astelco, tsi, waiter):
    tel = astelco.telescope()
    tsi.drop()
    # control() runs every maxidletime and logs in again
    assert waiter(lambda: len(tsi.logins) == 2)
    with tsi.lock:
        tsi.store["POSITION.EQUATORIAL.RA_J2000"] = 7.25
    assert tel.get_ra() == 7.25


def test_a_slew_cut_by_a_drop_is_not_sent_again(astelco, tsi, manager, waiter):
    tsi.drop_on.add("SET POINTING.TRACK=2")
    tel = astelco.telescope(max_slew_time=5)
    with pytest.raises(Exception, match="Command failed"):
        tel.slew_to_ra_dec((lst_hours(manager) + 1) % 24, -23.0)
    # the telescope logs in again and goes on, without the SET
    assert tel.get_ra() == 5.5
    time.sleep(1.0)
    assert len(tsi.commands("SET POINTING.TRACK=2")) == 1
