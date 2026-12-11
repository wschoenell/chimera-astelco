# SPDX-FileCopyrightText: 2015-present Tiago Ribeiro de Souza <tiago.astro@gmail.com>
# SPDX-FileCopyrightText: 2015-present William Schoenell <wschoenell@gmail.com>
# SPDX-License-Identifier: GPL-2.0-or-later
"""Telescope, dome and focuser against the fake TSI server, through a Manager."""

import math
import threading
import time

import pytest
from chimera.interfaces.dome import DomeStatus, Mode
from chimera.interfaces.telescope import AlignMode, TelescopeStatus


def lst_hours(manager):
    return manager.site.lst_in_rads() * 12 / math.pi


def test_site_is_read_as_degrees(astelco, tsi, manager, logged_errors):
    astelco.tpl()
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
    astelco.tpl()
    tel = astelco.telescope()
    assert tel.get_align_mode() == AlignMode.POLAR


def test_control_runs_the_pier_flip_check(astelco, tsi, manager, waiter):
    tsi.store["POINTING.TRACK"] = 1
    tsi.store["POSITION.EQUATORIAL.RA_J2000"] = (lst_hours(manager) - 0.2) % 24
    tsi.store["POSITION.EQUATORIAL.DEC_J2000"] = -23.0
    astelco.tpl()
    astelco.telescope(pier_flip_ha=0.5)
    tel = astelco.instance("/AstelcoTelescope/tel")
    assert waiter(lambda: tel._last_ha is not None)
    assert tel._last_ha == pytest.approx(0.2, abs=0.1)


def test_pier_flip_reslews_where_the_mount_points(astelco, tsi, manager, waiter):
    tsi.store["POINTING.TRACK"] = 1
    tsi.store["POSITION.EQUATORIAL.RA_J2000"] = (lst_hours(manager) - 0.2) % 24
    tsi.store["POSITION.EQUATORIAL.DEC_J2000"] = -23.0
    astelco.tpl()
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
    astelco.tpl()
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
    astelco.tpl()
    tel = astelco.telescope()
    assert tel.add_pm("star") is True
    assert not logged_errors("serialization issue")


def test_dome_command_waits_get_plain_data(astelco, logged_errors):
    astelco.tpl()
    dome = astelco.dome()
    assert dome.open_slit() == DomeStatus.OK
    assert dome.is_slit_open()
    assert dome.close_slit() == DomeStatus.OK
    dome.slew_to_az(42.0)
    assert dome.get_az() == 42.0
    assert not logged_errors("serialization issue")


def test_focuser_command_wait_gets_plain_data(astelco, tsi, logged_errors):
    astelco.tpl()
    foc = astelco.focuser()
    foc.move_out(10)
    assert tsi.store["POSITION.INSTRUMENTAL.FOCUS[2].OFFSET"] == pytest.approx(0.01)
    assert not logged_errors("serialization issue")


def test_dome_in_track_mode_leaves_the_dome_to_the_tsi(
    astelco, tsi, logged_errors, waiter
):
    tsi.store["POINTING.SETUP.DOME.SYNCMODE"] = 4
    astelco.tpl()
    astelco.telescope(maxidletime=2.0)
    dome = astelco.dome()
    assert dome.get_mode() == Mode.Track
    # the queue-then-slew failure needs two dome cycles of telescope polling
    assert not waiter(lambda: logged_errors("control() raised"), timeout=6)
    assert not tsi.set_values("POSITION.INSTRUMENTAL.DOME[0].TARGETPOS")
    assert tsi.store["POINTING.SETUP.DOME.SYNCMODE"] == 4


def test_focuser_metadata_has_one_card_per_key(astelco):
    astelco.tpl()
    foc = astelco.focuser()
    keys = [card[0] for card in foc.get_metadata(None)]
    assert len(keys) == len(set(keys))
    assert {"ZHEX", "DZHEX", "XHEX", "DWHEX"} <= set(keys)
