# SPDX-FileCopyrightText: 2006-present Paulo Henrique Silva <ph.silva@gmail.com>
# SPDX-FileCopyrightText: 2015-present Tiago Ribeiro de Souza <tiago.astro@gmail.com>
# SPDX-License-Identifier: GPL-2.0-or-later

"""ASTELCO dome driver (TSI/TPL2 protocol)."""

import threading
import time

from chimera.core.lock import lock
from chimera.instruments.dome import DomeBase
from chimera.interfaces.dome import (
    DomeStatus,
    InvalidDomePositionException,
    Mode,
)
from chimera.util.position import Position

from chimera_astelco.instruments.astelcoexceptions import (
    AstelcoDomeException,
    AstelcoException,
)
from chimera_astelco.tpl import POLL, TPL_CONFIG, TPLTimeout, open_session


class AstelcoDome(DomeBase):
    """
    AstelcoDome interfaces chimera with TSI system to control dome.
    """

    __config__ = {
        "maxidletime": 90.0,
        "stabilization_time": 5.0,
        **TPL_CONFIG,
    }

    def __init__(self):
        DomeBase.__init__(self)

        self._position = 0
        self._slewing = False
        self._max_slew_time = 300.0

        self._syncmode = 0

        self._slit_open = False
        self._slit_moving = False

        self._abort = threading.Event()

        self._error_no = 0
        self._error_string = ""

        self._tpl = None

    def __start__(self):
        self.set_hz(1.0 / self["maxidletime"])

        self._tpl = open_session(self)
        try:
            self._read_state()
        except Exception:
            self._tpl.close()
            raise

        return True

    def _read_state(self):
        self.open()

        # Reading position
        self._position, self._slit_pos, self._syncmode = self._tpl.get(
            "POSITION.HORIZONTAL.DOME",
            "AUXILIARY.DOME.REALPOS",
            "POINTING.SETUP.DOME.SYNCMODE",
        )
        self._slit_open = (self._slit_pos or 0) > 0

        if self._syncmode == 0:
            self._mode = Mode.Stand
        else:
            self._mode = Mode.Track

    def __stop__(self):
        if self._tpl is None:
            return True
        try:
            if self.is_slewing():
                self.abort_slew()
        finally:
            self._tpl.close()

        return True

    def control(self):
        # AsTelOS slaves the dome in Track mode, where slew_to_az refuses
        return True

    @lock
    def slew_to_az(self, az: float) -> None:
        # Astelco Dome will only enable slew if it is not tracking
        # If told to slew I will check if the dome is synchronized with
        # the telescope. If it is not, it will wait until it gets
        # in sync or timeout...

        if self.get_mode() == Mode.Track:
            raise AstelcoDomeException(
                "Dome is in track mode... Slew is completely controlled by AsTelOS..."
            )
        else:
            az = float(az)
            self.log.info(f"Slewing to {az}...")

            start_time = time.time()
            self._abort.clear()
            self._slewing = True
            current_az = self.get_az()

            tpl = self._tpl

            self.slew_begin(az)
            cmd = tpl.set(
                "POSITION.INSTRUMENTAL.DOME[0].TARGETPOS",
                f"{az:f}",
                wait=False,
                timeout=self._max_slew_time,
            )
            reference_alt = 0.0
            desired_position = Position.from_alt_az(reference_alt, az)
            # Wait for command to be completed
            cmd.done(self._max_slew_time)
            if isinstance(cmd.error, TPLTimeout) or not cmd.complete:
                self.log.warning("Dome synchronization timed-out...")
                self.slew_complete(self.get_az(), DomeStatus.ABORTED)
                return
            if cmd.error is not None:
                self.slew_complete(self.get_az(), DomeStatus.ABORTED)
                raise AstelcoDomeException(f"TSI refused the dome slew: {cmd.error}")
            max_deviation = tpl.get("POINTING.SETUP.DOME.MAX_DEVIATION")

            # Wait dome arrive on desired position
            while True:
                current_position = Position.from_alt_az(reference_alt, current_az)
                if time.time() > (start_time + self._max_slew_time):
                    self.slew_complete(self.get_az(), DomeStatus.ABORTED)
                    raise AstelcoDomeException("Dome synchronization timed-out...")
                elif self._abort.is_set():
                    self._slewing = False
                    tpl.set(
                        "POSITION.INSTRUMENTAL.DOME[0].TARGETPOS",
                        current_az,
                        wait=False,
                    )
                    self.slew_complete(self.get_az(), DomeStatus.ABORTED)
                    return
                elif (
                    abs(float(current_position.angsep(desired_position)))
                    < max_deviation * 2.0
                ):
                    self._slewing = False
                    self.slew_complete(self.get_az(), DomeStatus.OK)
                    return
                else:
                    # TSI answers in milliseconds: pace the reads
                    self._abort.wait(POLL)
                    current_az = self.get_az()

    @lock
    def sync_with_tel(self):
        self.sync_begin()

        self.log.debug("[sync] Check if dome is in sync with telescope")

        if self.get_mode() == Mode.Track:
            self.log.warning(
                "Dome is in track mode... Slew is completely controlled by "
                "AsTelOS... Waiting for dome to reach expected position"
            )

            start_time = time.time()

            tpl = self._tpl
            ref_altitude = 0.0
            target_az, max_deviation = tpl.get(
                "POSITION.INSTRUMENTAL.DOME[0].TARGETPOS",
                "POINTING.SETUP.DOME.MAX_DEVIATION",
            )
            target_position = Position.from_alt_az(ref_altitude, target_az)
            while True:
                current_az = self.get_az()
                current_position = Position.from_alt_az(ref_altitude, current_az)
                self.log.debug(f"Current az: {current_az} | Target az: {target_az}")
                if time.time() > (start_time + self._max_slew_time):
                    if (
                        abs(float(target_position.angsep(current_position)))
                        < max_deviation * 4.0
                    ):
                        self.log.warning("[sync] Dome too far from target position!")
                        break
                    else:
                        self.sync_complete()
                        raise AstelcoDomeException("Dome synchronization timed-out")
                elif (
                    abs(float(target_position.angsep(current_position)))
                    < max_deviation * 2.0
                ):
                    break
                # TSI answers in milliseconds: pace the reads
                time.sleep(POLL)

        self.sync_complete()
        self.log.debug("[sync] Dome in sync")

    @lock
    def stand(self):
        self.log.debug("[mode] standing...")
        tpl = self._tpl
        tpl.set("POINTING.SETUP.DOME.SYNCMODE", 0)
        self._syncmode = tpl.get("POINTING.SETUP.DOME.SYNCMODE")
        self._mode = Mode.Stand

    @lock
    def track(self):
        self.log.debug("[mode] tracking...")
        tpl = self._tpl
        tpl.set("POINTING.SETUP.DOME.SYNCMODE", 4)
        self._syncmode = tpl.get("POINTING.SETUP.DOME.SYNCMODE")
        self._mode = Mode.Track

    def is_slewing(self) -> bool:
        tpl = self._tpl
        motion_state = tpl.get("TELESCOPE.MOTION_STATE")
        return motion_state != 11

    def abort_slew(self) -> None:
        self._abort.set()

    @lock
    def get_az(self) -> float:
        tpl = self._tpl
        ret = tpl.get("POSITION.INSTRUMENTAL.DOME[0].CURRPOS")
        if ret:
            self._position = ret
        elif not self._position:
            self._position = 0.0

        return float(self._position)

    @lock
    def get_az_offset(self) -> float:
        tpl = self._tpl
        return tpl.get("POSITION.INSTRUMENTAL.DOME[0].OFFSET")

    def get_mode(self) -> Mode:
        tpl = self._tpl
        syncmode = tpl.get("POINTING.SETUP.DOME.SYNCMODE")

        return Mode.Stand if syncmode == 0 else Mode.Track

    @lock
    def open(self):
        try:
            device, uptime = self._tpl.get("SERVER.INFO.DEVICE", "SERVER.UPTIME")
            self.log.debug(f"TSI device {device}, up {uptime} s")
        except Exception:
            raise AstelcoException(f"Error while opening {self['device']}.")

        return True

    @lock
    def open_slit(self):
        # check slit condition
        if self.slit_moving():
            raise AstelcoException("Slit already opening...")
        elif self.is_slit_open():
            self.log.info("Slit already opened...")
            return 0

        self._abort.clear()
        tpl = self._tpl

        cmd = tpl.set(
            "AUXILIARY.DOME.TARGETPOS", 2, wait=False, timeout=self._max_slew_time
        )

        time_start = time.time()

        if not self._wait(cmd, time_start):
            return DomeStatus.ABORTED
        self.log.debug("Command complete... Waiting while slit opens...")
        time_start = time.time()

        while not self.is_slit_open():
            if time.time() > time_start + self._max_slew_time:
                return DomeStatus.ABORTED
            time.sleep(POLL)

        return DomeStatus.OK

    def open_flap(self):
        if not self.is_slit_open():
            self.log.warning("Slit is closed. Cannot open Flap.")
            raise InvalidDomePositionException(
                "Cannot open dome flap with slit closed."
            )

        tpl = self._tpl
        cmd = tpl.set(
            "AUXILIARY.DOME.TARGETPOS", 4, wait=False, timeout=self._max_slew_time
        )

        time_start = time.time()

        if not self._wait(cmd, time_start):
            return DomeStatus.ABORTED

        realpos = tpl.get("AUXILIARY.DOME.REALPOS")

        if realpos == 1:
            return DomeStatus.OK
        else:
            return DomeStatus.ABORTED

    @lock
    def close_slit(self):
        if not self.is_slit_open():
            self.log.info("Slit already closed")
            return 0
        elif self.is_flap_open():
            self.log.warning("Flap is open. Closing everything...")

        self.log.info("Closing slit")

        tpl = self._tpl

        realpos = tpl.get("AUXILIARY.DOME.REALPOS")

        cmd = tpl.set(
            "AUXILIARY.DOME.TARGETPOS", 0, wait=False, timeout=self._max_slew_time
        )

        time_start = time.time()

        if realpos == 0:
            return DomeStatus.OK
        if not self._wait(cmd, time_start):
            return DomeStatus.ABORTED

        realpos = tpl.get("AUXILIARY.DOME.REALPOS")

        while realpos != 0:
            if self._abort.is_set():
                return DomeStatus.ABORTED
            elif time.time() > time_start + self._max_slew_time:
                return DomeStatus.ABORTED

            time.sleep(POLL)
            realpos = tpl.get("AUXILIARY.DOME.REALPOS")

        return DomeStatus.OK

    @lock
    def close_flap(self):
        # Todo: Implement Close Flap. Still needs to find a way to close the
        # flap.
        if not self.is_flap_open():
            self.log.info("Flap already closed")
            return 0

        tpl = self._tpl
        cmd = tpl.set(
            "AUXILIARY.DOME.TARGETPOS", 2, wait=False, timeout=self._max_slew_time
        )

        time_start = time.time()

        self._abort.clear()

        if not self._wait(cmd, time_start):
            return DomeStatus.ABORTED

        while self.is_flap_open():
            if self._abort.is_set():
                return DomeStatus.ABORTED
            elif time.time() > time_start + self._max_slew_time:
                return DomeStatus.ABORTED
            time.sleep(POLL)

        return DomeStatus.OK

    def slit_moving(self):
        # Todo: Find command to check if slit is moving
        return False

    def is_slit_open(self) -> bool:
        tpl = self._tpl
        openmask = tpl.get("AUXILIARY.DOME.OPEN_MASK") or 0
        return (openmask & (1 << 1)) != 0

    def is_flap_open(self) -> bool:
        tpl = self._tpl
        openmask = tpl.get("AUXILIARY.DOME.OPEN_MASK") or 0
        return (openmask & (1 << 2)) != 0

    # utilities
    def _wait(self, cmd, time_start):
        """Wait for a slit or flap command: True when TSI completed it."""
        while not cmd.done(POLL):
            if self._abort.is_set():
                return False
            elif time.time() > time_start + self._max_slew_time:
                return False
        if cmd.error is not None:
            self.log.warning(f"Dome command failed: {cmd.error}")
            return False
        return True

    def get_metadata(self, request):
        # Check first if there is metadata from an metadata override method.
        md = self.get_metadata_override(request)
        if md is not None:
            return md
        # If not, just go on with the instrument's default metadata.

        return [
            ("DOME_MDL", str(self["model"]), "Dome Model"),
            ("DOME_TYP", str(self["style"]), "Dome Type"),
            # the live mode: self["mode"] is only the one the dome started in
            ("DOME_TRK", str(self.get_mode()), "Dome Tracking/Standing"),
            ("DOME_AZ", self.get_az(), "Dome Azimuth"),
            ("D_OFFSET", self.get_az_offset(), "Dome Azimuth offset"),
        ]
