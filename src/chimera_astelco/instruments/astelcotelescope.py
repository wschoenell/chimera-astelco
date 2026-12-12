# SPDX-FileCopyrightText: 2006-present Paulo Henrique Silva <ph.silva@gmail.com>
# SPDX-FileCopyrightText: 2015-present Tiago Ribeiro de Souza <tiago.astro@gmail.com>
# SPDX-License-Identifier: GPL-2.0-or-later

"""ASTELCO telescope driver (TSI/TPL2 protocol)."""

import datetime as dt
import math
import threading
import time

from chimera.core.exceptions import (
    CantPointScopeException,
    ObjectNotFoundException,
    ObjectTooLowException,
)
from chimera.core.lock import lock
from chimera.instruments.telescope import TelescopeBase
from chimera.interfaces.telescope import (
    AlignMode,
    TelescopeCover,
    TelescopePier,
    TelescopePierSide,
    TelescopeStatus,
)
from chimera.util.coord import Coord
from chimera.util.enum import Enum
from chimera.util.position import Position

from chimera_astelco.instruments.astelcoexceptions import (
    AstelcoException,
    AstelcoTelescopeException,
)
from chimera_astelco.tpl import (
    POLL,
    TPL_CONFIG,
    TPLCommandError,
    TPLException,
    TPLTimeout,
    open_session,
)


class Direction(Enum):
    E = "E"
    W = "W"
    N = "N"
    S = "S"


class AstelcoTelescopeStatus(Enum):
    NoLICENSE = "NoLICENSE"  # noqa: N815
    NoTELESCOPE = "NoTELESCOPE"  # noqa: N815
    OK = "OK"
    PANIC = "PANIC"
    ERROR = "ERROR"
    WARNING = "WARNING"
    INFO = "INFO"


class AstelcoTelescope(TelescopeBase, TelescopeCover, TelescopePier):
    __config__ = {
        "azimuth180Correct": False,
        "maxidletime": 1.0,
        "parktimeout": 600.0,
        "sensors": 7,
        # The filename of the pointing model. None is leave as is
        "pointing_model": None,
        # Type of pointing model. None is leave as is. either 0, 1 or 2
        "pointing_model_type": None,
        "pointing_setup_orientation": None,
        "pointing_setup_optimization": None,
        **TPL_CONFIG,
    }

    def __init__(self):
        TelescopeBase.__init__(self)

        self._slew_rate = None
        self._abort = threading.Event()
        self._slewing = False
        self._tracking = False

        self._error_no = 0
        self._error_string = ""

        self._last_align_mode = None
        self._parked = False

        self._target_az = None
        self._target_alt = None

        self._ra = None
        self._dec = None

        self._az = None
        self._alt = None

        self.sensors = []

        self._tpl = None

    # -- ILifeCycle implementation --

    def __start__(self):
        self.set_hz(1.0 / self["maxidletime"])

        self._tpl = open_session(self)
        try:
            self.open()
        except Exception:
            self._tpl.close()
            raise

        return True

    def __stop__(self):
        if self._tpl is not None:
            self._tpl.close()
        return True

    @lock
    def open(self):
        try:
            self._check_astelco()

            # manually initialize scope
            if self["skip_init"]:
                self.log.info("Skipping init as requested.")
            else:
                self._init_telescope()

            # Update sensors and position
            self.update_sensors()
            tpl = self._tpl
            # set brightness to zero
            self._set_quietly("AUXILIARY.PADDLE.BRIGHTNESS", 0.0)

            # Loading pointing model
            if self["pointing_model"] is not None:
                pt_model = tpl.get("POINTING.MODEL.FILE")
                if pt_model != self["pointing_model"]:
                    self._set_quietly("POINTING.MODEL.FILE", self["pointing_model"])
                if self["pointing_model_type"] is not None:
                    pt_model_type = tpl.get("POINTING.MODEL.TYPE")
                    if pt_model_type != self["pointing_model_type"]:
                        self._set_quietly(
                            "POINTING.MODEL.TYPE", int(self["pointing_model_type"])
                        )
                        cmd = tpl.set(
                            "POINTING.MODEL.CALCULATE",
                            1,
                            wait=False,
                            timeout=self["max_slew_time"],
                        )
                        ptt = tpl.get("POINTING.MODEL.TYPE")
                        self.log.debug(
                            f"MODEL TYPE: {ptt}/{self['pointing_model_type']}"
                        )
                        self.log.debug("Waiting for pointing model calculation...")
                        if not cmd.done(self["max_slew_time"]) or isinstance(
                            cmd.error, TPLTimeout
                        ):
                            self.log.warning(
                                "Pointing model calculation taking too long..."
                                " Will not wait..."
                            )
                        else:
                            modelinfo = tpl.get("POINTING.MODEL.CALCULATE")
                            self.log.info(f"Pointing model quality: {modelinfo}")
            ptm_type, pt_model, modelinfo = tpl.get(
                "POINTING.MODEL.TYPE",
                "POINTING.MODEL.FILE",
                "POINTING.MODEL.CALCULATE",
            )
            mtype = (
                "NONE"
                if ptm_type == -1
                else tpl.get(f"POINTING.MODEL.DATA[{ptm_type}].NAME")
            )
            self.log.debug(
                "Pointing model info:\n"
                f"\tNAME: {pt_model}\n\tTYPE: {mtype}\n\tQUALITY: {modelinfo}."
            )

            # Setting up POINTING
            if self["pointing_setup_orientation"] is not None:
                self.log.debug(
                    "Setting pointing orientation to: "
                    f"{self['pointing_setup_orientation']}"
                )
                self._set_quietly(
                    "POINTING.SETUP.ORIENTATION",
                    int(self["pointing_setup_orientation"]),
                )
            if self["pointing_setup_optimization"] is not None:
                self._set_quietly(
                    "POINTING.SETUP.OPTIMIZATION",
                    self["pointing_setup_optimization"],
                )

            orient, optim = tpl.get(
                "POINTING.SETUP.ORIENTATION", "POINTING.SETUP.OPTIMIZATION"
            )

            orient = (
                "NORMAL" if orient == 0 else "REVERSE" if orient == 1 else "AUTOMATIC"
            )
            optim = (
                "NO OPTIMIZATION"
                if optim == 0
                else "MAX TRACKING TIME"
                if optim == 1
                else "MIN SLEW TIME"
            )
            self.log.info(
                "Current pointing setup:\n"
                f"\tORIENTATION: {orient}\n\tOPTIMIZATION: {optim}"
            )

            self.get_ra()
            self.get_dec()
            self.get_alt()
            self.get_az()

            return True

        except Exception as e:
            raise AstelcoException(
                f"Error while opening {self['device']}. Error message:\n{e}"
            )

    def _control(self):
        # hold the instance lock, as the old @lock control() did
        with self:
            return self._check_status()

    def _check_status(self):
        """
        Check for telescope status and try to acknowledge any event. This also
        keeps the connection alive.

        :return: True
        """

        if (not self.is_slewing()) and self.is_tracking() and (not self.check_limits()):
            self.stop_tracking()
            self.tracking_stopped(TelescopeStatus.OBJECT_TOO_LOW)

            self.log.warning("Telescope bellow horizontal limit.")

        # Check consistency between internal tracking flag and actual state of
        # the telescope
        if self._tracking and (not self.is_tracking()):
            self.tracking_stopped(TelescopeStatus.ERROR)
            self.log.warning(
                "Internal tracking flag and telescope state does not match."
            )
            self._tracking = self.is_tracking()
        else:
            self._tracking = self.is_tracking()

        # Update sensor and coordinate information
        self.update_sensors()

        status = self.get_telescope_status()

        try:
            if status == AstelcoTelescopeStatus.OK:
                return True
            elif (
                status == AstelcoTelescopeStatus.WARNING
                or status == AstelcoTelescopeStatus.INFO
            ):
                self.log.info(
                    f'[control] Got telescope status "{status}", trying to '
                    "acknowledge it... "
                )
                self.log_status()
                self.acknowledge_events()
            elif (
                status == AstelcoTelescopeStatus.PANIC
                or status == AstelcoTelescopeStatus.ERROR
            ):
                self.log_status()
                self.log.error(f"[control] Telescope in {status} mode!")
                # What should be done? Try to acknowledge and if that fails do
                # what?
            else:
                self.log_status()
                self.log.error(f"[control] Telescope in {status} mode!")
        except Exception as e:
            self.log.exception(e)

        return True

    # -- ITelescope implementation --

    def _check_astelco(self):
        align = self.get_align_mode()

        if align is None:
            raise AstelcoException(
                f"Couldn't find a Astelco telescope on '{self['device']}'."
            )

        return True

    def _init_telescope(self):
        self.set_align_mode(self["align_mode"])

        # set default slew rate
        self.set_slew_rate(self["slew_rate"])

        try:
            site = self.get_site()

            self.set_lat(site.latitude_in_degs())
            self.set_long(site.longitude_in_degs())
            self.set_local_time(dt.datetime.now().time())
            self.set_utc_offset(site.utc_offset())
            self.set_date(dt.date.today())
        except ObjectNotFoundException:
            self.log.warning(
                "Cannot initialize telescope. Site object not available. "
                "Telescope attitude cannot be determined."
            )

    # -- Start TelescopeSlew implementation --

    @lock
    def slew_to_ra_dec(self, ra: float, dec: float, epoch: float = 2000) -> None:
        self.log.debug("Validating position")
        self._validate_ra_dec(ra, dec)
        self.log.debug("Ok")

        self.log.debug("Check if telescope is already slewing")
        if self.is_slewing():
            # never should happens 'cause @lock
            raise AstelcoException("Telescope already slewing.")
        self.log.debug("OK")

        self.log.debug("Setting target RA/DEC")
        self.set_target_ra_dec(ra, dec)
        self.set_target_epoch(epoch)
        self.log.debug("Done")

        status = TelescopeStatus.OK

        try:
            status = self._slew_to_ra_dec(epoch=epoch)
            self._slewing = False
            ra_now, dec_now = self.get_position_ra_dec()
            self.slew_complete(ra_now, dec_now, status)
        except Exception:
            # Capture any exception and setup the appropriate flag before
            # raising the exception again
            self._slewing = False
            if self._abort.is_set():
                status = TelescopeStatus.ABORTED
            else:
                status = TelescopeStatus.ERROR
            ra_now, dec_now = self.get_position_ra_dec()
            self.slew_complete(ra_now, dec_now, status)
            raise
        return status

    @lock
    def slew_to_alt_az(self, alt: float, az: float) -> None:
        self._validate_alt_az(alt, az)

        if self.is_slewing():
            # never should happens 'cause @lock
            raise AstelcoException("Telescope already slewing.")

        self.set_target_alt_az(alt, az)

        status = TelescopeStatus.OK

        try:
            status = self._slew_to_alt_az()
        except Exception:
            self._slewing = False
            status = TelescopeStatus.ERROR
            if self._abort.is_set():
                status = TelescopeStatus.ABORTED

        ra_now, dec_now = self.get_position_ra_dec()
        self.slew_complete(ra_now, dec_now, status)
        return status

    def abort_slew(self):
        # not @lock: the slew being aborted holds the lock until it sees _abort
        self._abort.set()
        self._stop_slew()

    def _stop_slew(self):
        self._set_quietly("TELESCOPE.STOP", 1)
        time.sleep(self["stabilization_time"])

    def is_slewing(self):
        mstate, ptrack = self._tpl.get("TELESCOPE.MOTION_STATE", "POINTING.TRACK")

        return (int(mstate) != 0) and (int(ptrack) != 1)

    @lock
    def move_east(self, offset: float, rate=None) -> None:
        return self._move(Direction.E, offset, rate)

    @lock
    def move_west(self, offset: float, rate=None) -> None:
        return self._move(Direction.W, offset, rate)

    @lock
    def move_north(self, offset: float, rate=None) -> None:
        return self._move(Direction.N, offset, rate)

    @lock
    def move_south(self, offset: float, rate=None) -> None:
        return self._move(Direction.S, offset, rate)

    def get_ra(self) -> float:
        tpl = self._tpl
        ret = tpl.get("POSITION.EQUATORIAL.RA_J2000")
        if ret:
            self._ra = float(ret)
        return self._ra

    def get_dec(self) -> float:
        tpl = self._tpl
        ret = tpl.get("POSITION.EQUATORIAL.DEC_J2000")
        if ret:
            self._dec = float(ret)
        return self._dec

    def get_az(self) -> float:
        tpl = self._tpl
        ret = tpl.get("POSITION.HORIZONTAL.AZ")
        if ret:
            self._az = float(ret)
        az = self._az

        if self["azimuth180Correct"]:
            if az >= 180:
                az = az - 180
            else:
                az = az + 180

        return az

    def get_alt(self) -> float:
        tpl = self._tpl
        ret = tpl.get("POSITION.HORIZONTAL.ALT")
        if ret:
            self._alt = float(ret)

        return self._alt

    @lock
    def get_position_ra_dec(self) -> tuple[float, float]:
        return self.get_ra(), self.get_dec()

    @lock
    def get_position_alt_az(self) -> tuple[float, float]:
        return self.get_alt(), self.get_az()

    @lock
    def get_target_ra_dec(self) -> tuple[float, float, float]:
        return self.get_target_ra(), self.get_target_dec(), self.get_target_epoch()

    @lock
    def get_target_alt_az(self) -> tuple[float, float]:
        return self.get_target_alt(), self.get_target_az()

    # -- End   TelescopeSlew implementation --
    # -- Start TelescopePier implementation --

    def get_pier_side(self) -> TelescopePierSide:
        _, orientation = self.get_ps_orientation()
        return (
            TelescopePierSide.EAST
            if orientation == "REVERSE"
            else TelescopePierSide.WEST
            if orientation == "NORMAL"
            else TelescopePierSide.UNKNOWN
        )

    def set_pier_side(self, side: TelescopePierSide) -> None:
        orientation = (
            0
            if side == TelescopePierSide.WEST
            else 1
            if side == TelescopePierSide.EAST
            else 2
        )
        self.set_ps_orientation(orientation)

    # -- End   TelescopePier implementation --
    # -- Start TelescopeSync implementation --

    @lock
    def sync_ra_dec(self, ra: float, dec: float, epoch: float = 2000) -> None:
        self.set_target_ra_dec(ra, dec)
        ret = False  # not implemented on the TSI side
        if not ret:
            raise AstelcoException(f"Error syncing on '{ra}' '{dec}'.")
        self.sync_complete(*self.get_position_ra_dec())
        return True

    # -- End   TelescopeSync implementation --
    # -- Start TelescopePark implementation --

    @lock
    def park(self):
        if self.is_parked():
            return True

        if self.is_tracking():
            self.stop_tracking()

        # 1. slew to park position FIXME: allow different park
        # positions and conversions from ra/dec -> az/alt

        tpl = self._tpl
        cmd = tpl.set("TELESCOPE.READY", 0, wait=False, timeout=self["parktimeout"])

        ready_state = tpl.get("TELESCOPE.READY_STATE")
        start_time = time.time()
        self._abort.clear()

        while ready_state is None or ready_state > 0.0:
            self.log.debug(f"Powering down Astelco: {ready_state}")
            old_ready_state = ready_state
            ready_state = tpl.get("TELESCOPE.READY_STATE")
            if ready_state != old_ready_state:
                self.log.debug(f"Powering down Astelco: {ready_state}")
            if self._abort.is_set():
                # Send abort command to astelco
                self.log.warning(
                    "Abort parking! This will leave the telescope in an "
                    "intermediate state!"
                )
                self._abort_quietly(cmd)
                return False
            if time.time() > start_time + self["parktimeout"]:
                self.log.error("Parking operation timedout!")
                return False
            if self.get_telescope_status() != AstelcoTelescopeStatus.OK:
                self.log.warning("Something wrong with telescope! Trying to fix it!")
                self.log_status()
                self.acknowledge_events()
                # What should I do if acknowledging events does not fix it?

            time.sleep(5.0)

        self._parked = True

        self.park_complete()

        cmd.done(self["tpl_timeout"])
        return cmd.ok

    @lock
    def unpark(self):
        if not self.is_parked():
            return True

        tpl = self._tpl

        # Checking Telescope state
        state = tpl.get("TELESCOPE.READY_STATE")
        if state == -3:
            raise AstelcoException("Telescope in local mode. Check cabinet.")
        elif state == -2:
            raise AstelcoException("Emergency stop.")
        elif state == -1:
            raise AstelcoException("Error block telescope operation.")
        elif state is not None and 0.0 < state < 1.0:
            self.log.critical("Telescope already powering up.")
            return False

        cmd = tpl.set("TELESCOPE.READY", 1, wait=False, timeout=self["parktimeout"])

        # 2. start tracking
        ready_state = 0.0
        start_time = time.time()
        self._abort.clear()

        while ready_state is None or ready_state < 1.0:
            self.log.debug(f"Powering up Astelco: {ready_state}")
            old_ready_state = ready_state
            ready_state = tpl.get("TELESCOPE.READY_STATE")

            if ready_state != old_ready_state:
                self.log.debug(f"Powering up Astelco: {ready_state}")
            if self._abort.is_set():
                # Send abort command to astelco
                self.log.warning(
                    "Aborting! This will leave the telescope in an intermediate state!"
                )
                self._abort_quietly(cmd)
                return False
            if time.time() > start_time + self["parktimeout"]:
                self.log.error("Parking operation timedout!")
                self._abort_quietly(cmd)
                raise AstelcoException("Unparking telescope timedout.")

            status = self.get_telescope_status()
            if (
                status == AstelcoTelescopeStatus.WARNING
                or status == AstelcoTelescopeStatus.INFO
            ):
                self.log.warning("Acknowledging telescope state.")
                self.log_status()
                # This is needed so I can tell the telescope to park
                self.acknowledge_events()
            elif (
                status == AstelcoTelescopeStatus.ERROR
                or status == AstelcoTelescopeStatus.PANIC
            ):
                # When something really bad happens during unpark, telescope
                # needs to be parked and then, start over.
                self.log.critical(
                    "Something wrong with the telescope. Waiting for command "
                    "completion."
                )
                if cmd.complete:
                    self.log_status()
                    errmsg = (
                        "Something wrong happened while trying to unpark the "
                        "telescope. In most cases this happens when one of the "
                        "submodules (like the hexapod) is not properly loaded "
                        "or working pressure could not be reached. Waiting a "
                        "couple of minutes, parking and unparking it again "
                        "should solve the problem or sending someone there to "
                        "check on the compressor. If that doesn't work, there "
                        "may be a more serious problem with the system."
                    )
                    raise AstelcoException(errmsg)
                else:
                    self.log.critical(
                        f"Waiting cmd {cmd.id} to complete. Sleeping for 6s."
                    )
                    time.sleep(6)

            # each pass is a few quick GETs, no longer paced by a TPL object
            time.sleep(POLL)

        # 3. set location, date and time
        self._init_telescope()

        self.unpark_complete()
        self._parked = False
        cmd.done(self["tpl_timeout"])
        return cmd.ok

    def is_parked(self):
        tpl = self._tpl
        self._parked = tpl.get("TELESCOPE.READY_STATE") == 0
        return self._parked

    # -- End   TelescopePark implementation --
    # -- Start TelescopeCover implementation --

    @lock
    def open_cover(self):
        if self.is_cover_open():
            return True
        tpl = self._tpl
        cmd = tpl.set(
            "AUXILIARY.COVER.TARGETPOS", 1, wait=False, timeout=self["parktimeout"]
        )

        self.log.debug("Opening telescope cover...")

        ready_state = 0.0
        start_time = time.time()
        while ready_state is None or ready_state < 1.0:
            self.log.debug(f"Opening telescope cover: {ready_state}")
            ready_state = tpl.get("AUXILIARY.COVER.REALPOS")
            time.sleep(5.0)
            if time.time() > start_time + self["parktimeout"]:
                self._abort_quietly(cmd)
                raise AstelcoTelescopeException("Opening telescope cover timed-out!")

        cmd.done(self["tpl_timeout"])
        return cmd.ok

    @lock
    def close_cover(self):
        if not self.is_cover_open():
            return True

        self.log.debug("Closing telescope cover...")
        tpl = self._tpl
        cmd = tpl.set(
            "AUXILIARY.COVER.TARGETPOS", 0, wait=False, timeout=self["parktimeout"]
        )

        ready_state = 1.0
        start_time = time.time()
        while ready_state is None or ready_state > 0.0:
            self.log.debug(f"Closing telescope cover: {ready_state}")
            ready_state = tpl.get("AUXILIARY.COVER.REALPOS")
            time.sleep(5.0)
            if time.time() > start_time + self["parktimeout"]:
                self._abort_quietly(cmd)
                raise AstelcoTelescopeException("Closing telescope cover timed-out!")

        return True

    def is_cover_open(self):
        tpl = self._tpl
        self._open = tpl.get("AUXILIARY.COVER.REALPOS") == 1
        return self._open

    # -- End   TelescopeCover implementation --
    # -- Start TelescopeTracking implementation --

    @lock
    def start_tracking(self):
        self._start_tracking(time.time(), self["stabilization_time"])

    @lock
    def stop_tracking(self):
        self._stop_tracking()

    def is_tracking(self):
        tpl = self._tpl
        return tpl.get("POINTING.TRACK")

    # -- End   TelescopeTracking implementation --
    # -- Start Utilities implementation --

    def _set_quietly(self, name, value):
        # what the old driver fired and forgot: a refusal is logged, not raised
        try:
            self._tpl.set(name, value)
            return True
        except TPLException as e:
            self.log.warning(f"Could not set {name} to {value}: {e}")
            return False

    def _abort_quietly(self, cmd):
        try:
            self._tpl.abort(cmd)
        except TPLException as e:
            self.log.warning(f"Could not abort {cmd}: {e}")

    def get_pm_file(self):
        """
        Get Pointing Model file
        """
        return self._tpl.get("POINTING.MODEL.FILE")

    def get_pm_file_list(self):
        """
        Get Pointing Model file list
        """
        return self._tpl.get("POINTING.MODEL.FILE_LIST").split(",")

    def get_pm_type(self):
        """
        Get Pointing Model Type
        """
        tpl = self._tpl
        ptm_type = tpl.get("POINTING.MODEL.TYPE")
        mtype = (
            "None"
            if ptm_type == -1
            else tpl.get(f"POINTING.MODEL.DATA[{ptm_type}].NAME")
        )
        return ptm_type, mtype

    def set_pm_type(self, pm_type):
        """
        Set Pointing Model Type
        """
        if pm_type in [-1, 0, 1]:
            tpl = self._tpl
            self["pointing_model_type"] = int(pm_type)
            tpl.set("POINTING.MODEL.TYPE", int(pm_type))
            return True
        else:
            return False

    def get_pm_quality(self):
        """
        Get Pointing Model Quality
        """
        return self._tpl.get("POINTING.MODEL.CALCULATE")

    def list_pm(self):
        """List of all measurements currently in memory as a list of tuples
        with columns (id, name, AZ, dAZ, ZD, dZD, ROT, dROT, DOMEAZ, dDOMEAZ).
        """
        data = self._tpl.get("POINTING.MODEL.LIST").split(";")

        if len(data) == 1:
            return []

        return [tuple(d.split(",")) for d in data]

    def calculate_pm(self, mode=1):
        if mode == 1 or mode == 2:
            self._tpl.set(
                "POINTING.MODEL.CALCULATE", mode, timeout=self["max_slew_time"]
            )
            return True
        else:
            raise AstelcoException(
                "Mode is either 1 (calculate) or 2 (calculate and set offsets to zero)."
            )

    def load_pm_file(self, filename, overwrite):
        flist = self.get_pm_file_list()
        if filename not in flist:
            return False
        else:
            tpl = self._tpl
            self["pointing_model"] = filename
            tpl.set("POINTING.MODEL.FILE", f'"{filename}"')
            tpl.set("POINTING.MODEL.LOAD", 1 if overwrite else 2)
            return True

    def clear_pm_list(self):
        self._tpl.set("POINTING.MODEL.CLEAR", 1)

    def add_pm(self, name=""):
        cmd = self._tpl.set("POINTING.MODEL.ADD", f'"{name}"', wait=False)
        cmd.done(self["tpl_timeout"])
        return cmd.ok

    def get_ps_orientation(self):
        """
        Get Pointing Setup Orientation
        """
        tpl = self._tpl
        orient_id = tpl.get("POINTING.SETUP.ORIENTATION")
        orient = (
            "NORMAL" if orient_id == 0 else "REVERSE" if orient_id == 1 else "AUTOMATIC"
        )
        return orient_id if orient_id in [0, 1, 2] else 2, orient

    def set_ps_orientation(self, orientation):
        tpl = self._tpl
        try:
            orient = int(orientation)
            # set to automatic if out of range
            orient = orient if orient in [0, 1, 2] else 2
            if orient != tpl.get("POINTING.SETUP.ORIENTATION"):
                tpl.set("POINTING.SETUP.ORIENTATION", orient)
                self["pointing_setup_orientation"] = orient
        except Exception as e:
            self.log.exception(e)

    def get_ps_optimization(self):
        """
        Get Pointing Setup Optimization
        """
        tpl = self._tpl
        optim_id = tpl.get("POINTING.SETUP.OPTIMIZATION")
        optim = (
            "NO OPTIMIZATION"
            if optim_id == 0
            else "MAX TRACKING TIME"
            if optim_id == 1
            else "MIN SLEW TIME"
        )

        return optim_id, optim

    @lock
    def auto_align(self):
        return True

    @lock
    def get_align_mode(self):
        tpl = self._tpl

        ret = tpl.get("TELESCOPE.CONFIG.MOUNTOPTIONS")

        if not ret or ret not in ("AZ-ZD", "ZD-ZD", "HA-DEC"):
            raise AstelcoException(
                "Couldn't get the alignment mode. Is this an Astelco??"
            )

        if ret == "AZ-ZD":
            return AlignMode.ALT_AZ
        elif ret == "HA-DEC":
            return AlignMode.POLAR
        else:
            return None

    @lock
    def set_align_mode(self, mode):
        return mode == self.get_align_mode()

    def _slew_to_ra_dec(self, epoch=2000.0):
        self._stop_tracking()
        self._slewing = True
        self._abort.clear()

        tpl = self._tpl
        # slew
        slew_time = tpl.get("POINTING.SLEWTIME")
        self.log.info(f"Time to slew to RA/Dec is reported to be {slew_time} s")

        target_ra, target_dec, target_epoch = self.get_target_ra_dec()
        self.log.debug(f"Target Ra/Dec ({target_ra}, {target_dec}).")
        status = self._wait_slew(
            time.time(),
            target_ra,
            target_dec,
            epoch=target_epoch,
            slew_time=slew_time if slew_time is not None else -1,
        )

        if status == TelescopeStatus.OK:
            return self._start_tracking(
                time.time(),
                slew_time=slew_time if slew_time is not None else -1,
            )
        else:
            return status

    def _slew_to_alt_az(self):
        self._stop_tracking()
        self._slewing = True
        self._abort.clear()

        tpl = self._tpl
        slew_time = tpl.get("POINTING.SLEWTIME")

        self.log.debug(f"Time to slew to Alt/Az is reported to be {slew_time} s.")

        target_alt, target_az = self.get_target_alt_az()
        self.log.debug(f"Target Alt/Az ({target_alt}, {target_az}).")

        # slew_begin event needs equatorial coordinates: use the current ones.
        target_ra, target_dec = self.get_position_ra_dec()
        return self._wait_slew(
            time.time(),
            target_ra,
            target_dec,
            local=True,
            slew_time=slew_time if slew_time is not None else -1,
        )

    def _target_position(self, local=False):
        if local:
            return Position.from_alt_az(*self.get_target_alt_az())
        target_ra, target_dec, _ = self.get_target_ra_dec()
        return Position.from_ra_dec(target_ra, target_dec)

    def _current_position(self, local=False):
        if local:
            return Position.from_alt_az(*self.get_position_alt_az())
        return Position.from_ra_dec(*self.get_position_ra_dec())

    def _wait_slew(
        self,
        start_time,
        target_ra,
        target_dec,
        epoch=2000.0,
        local=False,
        slew_time=-1,
    ):
        self.slew_begin(target_ra, target_dec, epoch)
        # todo: raise an exception if telescope is parked
        tpl = self._tpl
        # Set offset to zero
        if abs(self._get_offset(Direction.N)) > 0:
            tpl.set("POSITION.INSTRUMENTAL.DEC.OFFSET", 0.0)
        if abs(self._get_offset(Direction.W)) > 0:
            tpl.set("POSITION.INSTRUMENTAL.HA.OFFSET", 0.0)

        self.log.debug("SEND: POINTING.TRACK 2")
        cmd = tpl.set("POINTING.TRACK", 2, wait=False, timeout=self["max_slew_time"])
        self.log.debug("PASSED")

        while not cmd.done(POLL):
            if not self.check_limits():
                return TelescopeStatus.ABORTED

            if self._abort.is_set():
                self._slewing = False
                self.stop_move_all()
                return TelescopeStatus.ABORTED

            status = self.get_telescope_status()

            if (
                status == AstelcoTelescopeStatus.PANIC
                or status == AstelcoTelescopeStatus.ERROR
            ):
                self.log_status()
                self.log.error(f"Telescope in {status} mode!")
                self._slewing = False
                raise CantPointScopeException(f"Telescope in {status} mode!")
            else:
                self.log_status()
                self.log.error(f"Telescope in {status} mode!")

            # check timeout
            if time.time() >= (start_time + self["max_slew_time"]):
                self.stop_move_all()
                self._slewing = False
                self.log.error("Slew aborted. Max slew time reached.")
                raise CantPointScopeException("Slew aborted. Max slew time reached.")

            if time.time() >= (start_time + slew_time):
                self.log.warning("Estimated slewtime has passed...")
                target = self._target_position(local=local)
                position = self._current_position(local=local)
                angsep = target.angsep(position)
                self.log.debug(
                    f"Target: {target} | Position: {position} | Distance: {angsep}"
                )

                slew_time += slew_time

        # Checks that command completed successfully
        if not cmd.ok:
            self.log.error(f"Command failed: {cmd.error}")
            raise CantPointScopeException(f"Command failed: {cmd.error}")

        self.log.debug("Wait slew to complete...")

        while True:
            if not self.check_limits():
                return TelescopeStatus.ABORTED

            if self._abort.is_set():
                self._slewing = False
                self.abort_slew()
                return TelescopeStatus.ABORTED

            status = self.get_telescope_status()

            if (
                status == AstelcoTelescopeStatus.PANIC
                or status == AstelcoTelescopeStatus.ERROR
            ):
                self.log_status()
                self.log.error(f"Telescope in {status} mode!")
                self._slewing = False
                raise CantPointScopeException(f"Telescope in {status} mode!")
            else:
                self.log_status()
                self.log.error(f"Telescope in {status} mode!")

            # check timeout
            if time.time() >= (start_time + self["max_slew_time"]):
                self.stop_move_all()
                self._slewing = False
                self.log.error("Slew aborted. Max slew time reached.")
                raise AstelcoException("Slew aborted. Max slew time reached.")

            if time.time() >= (start_time + slew_time):
                self.log.warning("Estimated slewtime has passed...")
                target = self._target_position(local=local)
                position = self._current_position(local=local)
                angsep = target.angsep(position)
                self.log.debug(
                    f"Target: {target} | Position: {position} | "
                    f"Distance: {angsep.arcsec}"
                )
                if angsep.arcsec < 60.0:
                    self._stop_slew()

                slew_time += slew_time

            dec_state, ha_state, mstate = tpl.get(
                "POSITION.INSTRUMENTAL.DEC.MOTION_STATE",
                "POSITION.INSTRUMENTAL.DEC.MOTION_STATE",
                "TELESCOPE.MOTION_STATE",
            )

            self.log.debug(
                f"MSTATE: {mstate} ({bin(mstate)}) dec= {bin(dec_state)} "
                f"ra={bin(ha_state)}"
            )
            if (mstate & 1) == 0:
                status = self.get_telescope_status()

                if (
                    status == AstelcoTelescopeStatus.PANIC
                    or status == AstelcoTelescopeStatus.ERROR
                ):
                    self.log_status()
                    self.log.error(f"Telescope in {status} mode!")
                    self._slewing = False
                    raise CantPointScopeException(f"Telescope in {status} mode!")
                else:
                    self.log_status()
                    self.log.error(f"Telescope in {status} mode!")

                self.log.debug("Slew finished...")
                return TelescopeStatus.OK

            # TSI answers in milliseconds: without a pause this loop floods it
            self._abort.wait(POLL)

    def _start_tracking(self, start_time, slew_time=-1):
        tpl = self._tpl
        self.log.debug("SEND: POINTING.TRACK 1")
        cmd = tpl.set("POINTING.TRACK", 1, wait=False, timeout=self["max_slew_time"])
        self.log.debug("PASSED")

        self.log.debug("Wait for telescope to stabilize...")

        while not cmd.done(POLL):
            if not self.check_limits():
                return TelescopeStatus.ABORTED

            if self._abort.is_set():
                self._slewing = False
                self.abort_slew()
                return TelescopeStatus.ABORTED

            # check timeout
            if time.time() >= (start_time + self["max_slew_time"]):
                self._stop_slew()
                self._slewing = False
                self.log.error("Slew aborted. Max slew time reached.")
                raise AstelcoException("Slew aborted. Max slew time reached.")

            if time.time() >= (start_time + slew_time):
                self.log.warning("Estimated slewtime has passed...")
                slew_time += slew_time

        if not cmd.ok:
            self._slewing = False
            raise CantPointScopeException(f"Could not start tracking: {cmd.error}")

        status = self.get_telescope_status()

        if (
            status == AstelcoTelescopeStatus.PANIC
            or status == AstelcoTelescopeStatus.ERROR
        ):
            self.log_status()
            self.log.error(f"Telescope in {status} mode!")
            self._slewing = False
            raise CantPointScopeException(f"Telescope in {status} mode!")
        else:
            self.log_status()
            self.log.error(f"Telescope in {status} mode!")

        # Set control flag
        self._tracking = True

        self.tracking_started()
        return TelescopeStatus.OK

    def _stop_tracking(self):
        cmd = self._tpl.set("POINTING.TRACK", 0, wait=False)
        cmd.done(self["tpl_timeout"])
        self._tracking = False
        return cmd.ok

    def _get_offset(self, direction):
        tpl = self._tpl
        if direction == Direction.E or direction == Direction.W:
            return tpl.get("POSITION.INSTRUMENTAL.HA.OFFSET")
        elif direction == Direction.N or direction == Direction.S:
            return tpl.get("POSITION.INSTRUMENTAL.DEC.OFFSET")
        else:
            return 0

    def _move(self, direction, offset, rate=None):
        if offset / 3600.0 > 2.0:
            raise AstelcoException(f"Offset {offset:.2f} {direction} too large!")

        current_offset = self._get_offset(direction)

        self.log.debug(f"Current offset: {current_offset} | Requested: {offset}")

        tpl = self._tpl

        cos_dec = math.cos(math.radians(self.get_dec()))

        if direction == Direction.W:
            off = current_offset - offset / 3600.0 * cos_dec
            tpl.set("POSITION.INSTRUMENTAL.HA.OFFSET", off)
        elif direction == Direction.E:
            off = current_offset + offset / 3600.0 * cos_dec
            tpl.set("POSITION.INSTRUMENTAL.HA.OFFSET", off)
        elif direction == Direction.N:
            tpl.set(
                "POSITION.INSTRUMENTAL.DEC.OFFSET", current_offset + offset / 3600.0
            )
        elif direction == Direction.S:
            tpl.set(
                "POSITION.INSTRUMENTAL.DEC.OFFSET", current_offset - offset / 3600.0
            )

        return True

    def _stop_move(self, direction):
        self.stop_move_all()

        return True

    @lock
    def stop_move_east(self):
        return self._stop_move(Direction.E)

    @lock
    def stop_move_west(self):
        return self._stop_move(Direction.W)

    @lock
    def stop_move_north(self):
        return self._stop_move(Direction.N)

    @lock
    def stop_move_south(self):
        return self._stop_move(Direction.S)

    @lock
    def stop_move_all(self):
        return self._set_quietly("TELESCOPE.STOP", 1)

    @lock
    def set_target_ra_dec(self, ra: float, dec: float):
        self.set_target_ra(ra)
        self.set_target_dec(dec)

        return True

    @lock
    def set_target_alt_az(self, alt: float, az: float):
        self.set_target_az(az)
        self.set_target_alt(alt)

        return True

    @lock
    def get_target_ra(self) -> float:
        tpl = self._tpl
        return tpl.get("OBJECT.EQUATORIAL.RA")

    @lock
    def set_target_ra(self, ra: float):
        tpl = self._tpl
        try:
            tpl.set("OBJECT.EQUATORIAL.RA", float(ra))
        except TPLCommandError as e:
            raise AstelcoException(f"Invalid RA '{ra}'") from e

        return True

    @lock
    def set_target_dec(self, dec: float):
        tpl = self._tpl
        try:
            tpl.set("OBJECT.EQUATORIAL.DEC", float(dec))
        except TPLCommandError as e:
            raise AstelcoException(f"Invalid DEC '{dec}'") from e

        return True

    @lock
    def get_target_dec(self) -> float:
        tpl = self._tpl
        return tpl.get("OBJECT.EQUATORIAL.DEC")

    @lock
    def get_target_epoch(self) -> float:
        tpl = self._tpl
        return tpl.get("OBJECT.EQUATORIAL.EPOCH")

    @lock
    def set_target_epoch(self, epoch: float):
        tpl = self._tpl
        try:
            tpl.set("OBJECT.EQUATORIAL.EPOCH", float(epoch))
        except TPLCommandError as e:
            raise AstelcoException(f"Invalid EPOCH '{epoch}'") from e

        return True

    @lock
    def get_parallactic_angle(self) -> float:
        tpl = self._tpl
        ret = tpl.get("POSITION.EQUATORIAL.PARALLACTIC_ANGLE")
        return float(ret) if ret is not None else -1.0

    def get_target_alt(self) -> float:
        return self._target_alt

    @lock
    def set_target_alt(self, alt: float):
        tpl = self._tpl
        try:
            tpl.set("OBJECT.HORIZONTAL.ALT", float(alt))
        except TPLCommandError as e:
            raise AstelcoException(f"Invalid Altitude '{alt}'") from e

        self._target_alt = float(alt)

        return True

    def get_target_az(self) -> float:
        return self._target_az

    @lock
    def set_target_az(self, az: float):
        az = float(az)
        if self["azimuth180Correct"]:
            if az >= 180:
                az = az - 180
            else:
                az = az + 180

        tpl = self._tpl
        try:
            tpl.set("OBJECT.HORIZONTAL.AZ", az)
        except TPLCommandError as e:
            raise AstelcoException(f"Invalid Azimuth '{az}'") from e

        self._target_az = az

        return True

    def check_limits(self):
        try:
            alt, az = self.get_position_alt_az()
            self._validate_alt_az(alt, az)
        except ObjectTooLowException as e:
            self.log.exception(e)
            return False
        except Exception:
            pass
        return True

    @staticmethod
    def _degrees(value) -> float:
        if isinstance(value, str):
            return float(Coord.from_dms(value))
        return float(value)

    @lock
    def get_lat(self) -> float:
        tpl = self._tpl
        return tpl.get("POINTING.SETUP.LOCAL.LATITUDE")

    @lock
    def set_lat(self, lat):
        lat_float = self._degrees(lat)

        tpl = self._tpl
        try:
            tpl.set("POINTING.SETUP.LOCAL.LATITUDE", lat_float)
        except TPLCommandError as e:
            raise AstelcoException(f"Invalid Latitude '{lat}' ('{lat_float}')") from e
        return True

    @lock
    def get_long(self) -> float:
        tpl = self._tpl
        return tpl.get("POINTING.SETUP.LOCAL.LONGITUDE")

    @lock
    def set_long(self, coord):
        long_float = self._degrees(coord)
        tpl = self._tpl

        try:
            tpl.set("POINTING.SETUP.LOCAL.LONGITUDE", long_float)
        except TPLCommandError as e:
            raise AstelcoException(f"Invalid Longitude '{long_float}'") from e
        return True

    @lock
    def get_date(self):
        tpl = self._tpl
        timef = time.mktime(time.localtime(tpl.get("POSITION.LOCAL.UTC")))
        return dt.datetime.fromtimestamp(timef).date()

    @lock
    def set_date(self, date):
        return True

    @lock
    def get_local_time(self):
        tpl = self._tpl
        timef = time.mktime(time.localtime(tpl.get("POSITION.LOCAL.UTC")))
        return dt.datetime.fromtimestamp(timef).time()

    @lock
    def set_local_time(self, local):
        return True

    @lock
    def get_local_sidereal_time(self) -> float:
        tpl = self._tpl
        return tpl.get("POSITION.LOCAL.SIDEREAL_TIME")

    @lock
    def set_local_sidereal_time(self, local):
        return True

    @lock
    def get_utc_offset(self):
        return time.timezone / 3600.0

    @lock
    def set_utc_offset(self, offset):
        return True

    @lock
    def set_slew_rate(self, rate):
        self._slew_rate = rate
        return True

    def get_slew_rate(self):
        return self._slew_rate

    def get_telescope_status(self):
        """
        Get telescope status.
        -2 - No valid license found
        -1 - No Telescope hardware found
        0 - Operational
        Bit 0 - PANIC, a severe condition, completely disabling the entire
                telescope,
        Bit 1 - ERROR, a serious condition, disabling important parts of the
                telescope system,
        Bit 2 - WARNING, a critical condition, which is not (yet) disabling
                the telescope,
        Bit 3 - INFO, a informal situation, which is not affecting the
                operation.

        :return: AstelcoTelescopeStatus{Enum}
        """
        tpl = self._tpl

        # a FAILED reading is retried a few times, not forever
        for _ in range(3):
            status = tpl.get("TELESCOPE.STATUS.GLOBAL")
            if status is not None:
                break
            time.sleep(POLL)
        else:
            raise AstelcoTelescopeException("TSI did not report the telescope status")
        if status == 0:
            return AstelcoTelescopeStatus.OK

        if status == -2:
            return AstelcoTelescopeStatus.NoLICENSE
        elif status == -1:
            return AstelcoTelescopeStatus.NoTELESCOPE
        elif (status & (1 << 0)) != 0:
            # Bit 0 is set! PANIC!
            return AstelcoTelescopeStatus.PANIC
        elif (status & (1 << 1)) != 0:
            return AstelcoTelescopeStatus.ERROR
        elif (status & (1 << 2)) != 0:
            return AstelcoTelescopeStatus.WARNING
        elif (status & (1 << 3)) != 0:
            return AstelcoTelescopeStatus.INFO

        return AstelcoTelescopeStatus.OK

    def log_status(self):
        tpl = self._tpl

        status_list = tpl.get("TELESCOPE.STATUS.LIST") or ""
        # TODO: Improve separation of information for logging
        for group in status_list.split(","):
            self.log.debug(group)

    def acknowledge_events(self):
        """
        Try to resolve any issue with the telescope by acknowledging its
        existence. This may resolve most of the common issues. Depending on
        the severity, the telescope may be in an error state even after
        acknowledging.

        :return: True  - acknowledge registered
                 False - acknowledge ignored
        """

        # Get GLOBAL STATUS
        tpl = self._tpl

        status = tpl.get("TELESCOPE.STATUS.GLOBAL")
        if status and status > 0:
            self.log.debug("Telescope status not OK... Trying to acknowledge...")
            # writing GLOBAL status to CLEAR is how you acknowledge
            self._set_quietly("TELESCOPE.STATUS.CLEAR", status)
            # if GLOBAL is zero, than acknowledge worked
            oldstatus = status
            status = tpl.get("TELESCOPE.STATUS.GLOBAL")

            self.log.debug(f"Telescope status: {oldstatus} | Global status: {status}")
            if status == 0:
                self.log.debug("Acknowledge accepted...")
                return True
            else:
                self.log.warning("Acknowledge refused...")
                return False
        else:
            self.log.debug("Telescope status OK...")
            return True

    def getobject(self, obj):
        return self._tpl.get(obj)

    def set(self, obj, value, wait=False, binary=False):
        if binary:
            raise AstelcoException("Binary SET is not supported.")
        return self._tpl.set(obj, value, wait=wait).as_dict()

    def get_commands_sent(self):
        # the commands still in flight: completed ones are not kept
        return self._tpl.in_flight()

    def get_sensors(self):
        return self.sensors

    @lock
    def update_sensors(self):
        sensors = [
            ("SENSTIME", str(dt.datetime.now()), "Last time sensors where updated.")
        ]

        fields = [
            f"AUXILIARY.SENSOR[{n + 1}].{field}"
            for n in range(int(self["sensors"]))
            for field in ("DESCRIPTION", "VALUE", "UNITY")
        ]
        # every sensor in one round trip
        values = self._tpl.get(*fields) if fields else ()

        for n in range(0, len(values), 3):
            description, value, unit = values[n : n + 3]

            # TSI's error words (FAILED, DIMENSION, ...) come back as None
            if not description:
                continue
            elif "FAILED" in description:
                continue

            sensors.append((description, value, unit))

        self.sensors = sensors

    def get_metadata(self, request):
        # Check first if there is metadata from an metadata override method.
        md = self.get_metadata_override(request)
        if md is not None:
            return md
        # If not, just go on with the instrument's default metadata.

        lst = self.get_local_sidereal_time()  # in hours
        ra = self.get_ra()  # in hours
        dec = self.get_dec()  # in degrees
        alt = self.get_alt()  # in degrees
        az = self.get_az()  # in degrees

        base_hdr = [
            ("TELESCOP", self["model"], "Telescope Model"),
            ("OPTICS", self["optics"], "Telescope Optics Type"),
            ("MOUNT", self["mount"], "Telescope Mount Type"),
            ("APERTURE", self["aperture"], "Telescope aperture size [mm]"),
            ("F_LENGTH", self["focal_length"], "Telescope focal length [mm]"),
            ("F_REDUCT", self["focal_reduction"], "Telescope focal reduction"),
            (
                "RA",
                str(Coord.from_h(ra).to_hms()),
                "Right ascension of the observed object",
            ),
            (
                "DEC",
                str(Coord.from_d(dec).to_dms()),
                "Declination of the observed object",
            ),
            ("EQUINOX", 2000.0, "coordinate epoch"),
            (
                "ALT",
                str(Coord.from_d(alt).to_dms()),
                "Altitude of the observed object",
            ),
            ("AZ", str(Coord.from_d(az).to_dms()), "Azimuth of the observed object"),
            ("WCSAXES", 2, "wcs dimensionality"),
            ("RADESYS", "ICRS", "frame of reference"),
            (
                "CRVAL1",
                Coord.from_h(ra).deg,
                "coordinate system value at reference pixel",
            ),
            (
                "CRVAL2",
                Coord.from_d(dec).deg,
                "coordinate system value at reference pixel",
            ),
            ("CTYPE1", "RA---TAN", "name of the coordinate axis"),
            ("CTYPE2", "DEC--TAN", "name of the coordinate axis"),
            ("CUNIT1", "deg", "units of coordinate value"),
            ("CUNIT2", "deg", "units of coordinate value"),
        ] + self.get_sensors()

        ha = Coord.from_h(lst - ra)
        ra_offset = Coord.from_d(self._get_offset(Direction.E))
        dec_offset = Coord.from_d(self._get_offset(Direction.N))

        base_hdr += [
            (
                "RAOFFSET",
                str(ra_offset.to_dms()),
                "Current offset of the telescope in RA (DD:MM:SS.SS).",
            ),
            (
                "DEOFFSET",
                str(dec_offset.to_dms()),
                "Current offset of the telescope in Declination (DD:MM:SS.SS).",
            ),
            (
                "TEL_LST",
                str(Coord.from_h(lst).to_hms()),
                "Local Sidereal Time at the start of the observation (HH:MM:SS.SS).",
            ),
            (
                "TEL_HA",
                str(ha.to_hms()),
                "Hour Angle at the start of the observation (HH:MM:SS.SS).",
            ),
        ]

        return base_hdr
