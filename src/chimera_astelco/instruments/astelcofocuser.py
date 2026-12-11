# SPDX-FileCopyrightText: 2006-present Paulo Henrique Silva <ph.silva@gmail.com>
# SPDX-FileCopyrightText: 2015-present Tiago Ribeiro de Souza <tiago.astro@gmail.com>
# SPDX-License-Identifier: GPL-2.0-or-later

"""ASTELCO focuser/hexapod driver (TSI/TPL2 protocol)."""

import threading
import time

from chimera.core.exceptions import ObjectNotFoundException
from chimera.core.lock import lock
from chimera.instruments.focuser import FocuserBase
from chimera.interfaces.focuser import (
    ControllableAxis,
    FocuserAxis,
    FocuserFeature,
    InvalidFocusPositionException,
)

from chimera_astelco.instruments.astelcoexceptions import AstelcoHexapodException

# TSI FOCUS[] axis index for every focuser axis
AXIS_INDEX = {
    FocuserAxis.X: 0,
    FocuserAxis.Y: 1,
    FocuserAxis.Z: 2,
    FocuserAxis.U: 3,
    FocuserAxis.V: 4,
    FocuserAxis.W: 5,
}

AXIS_STEP = {
    FocuserAxis.X: "step_x",
    FocuserAxis.Y: "step_y",
    FocuserAxis.Z: "step_z",
    FocuserAxis.U: "step_u",
    FocuserAxis.V: "step_v",
    FocuserAxis.W: "step_w",
}

AXIS_UNIT = {
    FocuserAxis.X: "unit_x",
    FocuserAxis.Y: "unit_y",
    FocuserAxis.Z: "unit_z",
    FocuserAxis.U: "unit_u",
    FocuserAxis.V: "unit_v",
    FocuserAxis.W: "unit_w",
}


class AstelcoFocuser(FocuserBase):
    """
    AstelcoFocuser interfaces chimera with TSI system to control focus.
    System can be equipped with hexapod hardware. In this case,
    communication is done in a vector. Temperature compensation can also be
    performed.
    """

    __config__ = {
        "tpl": "/TPL/0",
        "updatetime": 1.0,  # in seconds
        "model": "AstelcoFocuser",
        "hexapod": True,
        "step_x": 0.001,
        "step_y": 0.001,
        "step_z": 0.001,
        "step_u": 0.001,
        "step_v": 0.001,
        "step_w": 0.001,
        "unit_x": "mm",
        "unit_y": "mm",
        "unit_z": "mm",
        "unit_u": "deg",
        "unit_v": "deg",
        "unit_w": "deg",
    }

    def __init__(self):
        FocuserBase.__init__(self)

        self._supports = {
            FocuserFeature.TEMPERATURE_COMPENSATION: False,
            FocuserFeature.POSITION_FEEDBACK: True,
            FocuserFeature.ENCODER: True,
            FocuserFeature.CONTROLLABLE_X: False,
            FocuserFeature.CONTROLLABLE_Y: False,
            FocuserFeature.CONTROLLABLE_U: False,
            FocuserFeature.CONTROLLABLE_V: False,
            FocuserFeature.CONTROLLABLE_W: False,
        }

        self._position = {FocuserAxis.Z: None}
        self._offset = {FocuserAxis.Z: None}
        self._range = {FocuserAxis.Z: [None, None]}
        self._step = {FocuserAxis.Z: None}
        self._last_time_log = None
        self._temperature = 0.0

        self._abort = threading.Event()

        self._error_no = 0
        self._error_string = ""

    def __start__(self):
        tpl = self.get_tpl()
        # range and step setting
        if self["hexapod"]:
            for feature in ControllableAxis:
                axis = ControllableAxis[feature]
                self._supports[feature] = True
                self._position[axis] = None
                self._offset[axis] = None
                self._range[axis] = [None, None]
                self._step[axis] = float(self[AXIS_STEP[axis]])

            for ax in FocuserAxis:
                index = AXIS_INDEX[ax]
                min_ = tpl.getobject(
                    f"POSITION.INSTRUMENTAL.FOCUS[{index}].REALPOS!MIN"
                )
                max_ = tpl.getobject(
                    f"POSITION.INSTRUMENTAL.FOCUS[{index}].REALPOS!MAX"
                )
                self._position[ax] = tpl.getobject(
                    f"POSITION.INSTRUMENTAL.FOCUS[{index}].REALPOS"
                )
                self._offset[ax] = tpl.getobject(
                    f"POSITION.INSTRUMENTAL.FOCUS[{index}].OFFSET"
                )

                try:
                    min_ = float(min_)
                except Exception as e:
                    self.log.debug(f"Could not determine minimum of axis {ax}:\n {e}")
                    min_ = -999
                try:
                    max_ = float(max_)
                except Exception as e:
                    self.log.debug(f"Could not determine maximum of axis {ax}:\n {e}")
                    max_ = 999

                self._range[ax] = (min_, max_)
        else:
            min_ = tpl.getobject("POSITION.INSTRUMENTAL.FOCUS.REALPOS!MIN")
            max_ = tpl.getobject("POSITION.INSTRUMENTAL.FOCUS.REALPOS!MAX")

            self._range[FocuserAxis.Z] = (min_, max_)
            self._step[FocuserAxis.Z] = float(self[AXIS_STEP[FocuserAxis.Z]])
            self._position[FocuserAxis.Z] = tpl.getobject(
                "POSITION.INSTRUMENTAL.FOCUS.REALPOS"
            )

        self.set_hz(1.0 / self["updatetime"])

        return True

    @lock
    def control(self):
        """
        Constantly update focuser positions.

        :return: True
        """

        self.update_position()
        self.update_temperature()

        return True

    @lock
    def move_in(self, n, axis=FocuserAxis.Z):
        target = self.get_offset(axis) - n * self._step[axis]

        self.log.debug(
            f"Setting offset on {axis}-axis to {target:f} {self[AXIS_UNIT[axis]]} ..."
        )

        if self._in_range(target, axis):
            self._set_position(target, axis)
        else:
            raise InvalidFocusPositionException(
                f"{target} is outside focuser boundaries."
            )

    @lock
    def move_out(self, n, axis=FocuserAxis.Z):
        target = self.get_offset(axis) + n * self._step[axis]

        self.log.debug(
            f"Setting offset on {axis}-axis to {target:f} {self[AXIS_UNIT[axis]]} ..."
        )

        if self._in_range(target, axis):
            self._set_position(target, axis)
        else:
            raise InvalidFocusPositionException(
                f"{target} is outside focuser boundaries."
            )

    @lock
    def move_to(self, position, axis=FocuserAxis.Z):
        self.log.debug(
            f"Setting position on {axis}-axis to "
            f"{position * self._step[axis]:f} {self[AXIS_UNIT[axis]]}."
        )

        self.update_position()
        current_position = self.get_position(axis)
        current_offset = self.get_offset(axis)
        zero = current_position - current_offset

        offset = position * self._step[axis] - zero

        self.log.debug(f"current: {zero:f} | Offset: {offset:f}")

        if self._in_range(offset, axis):
            self._set_position(offset, axis)
        else:
            raise InvalidFocusPositionException(
                f"{offset} is outside focuser boundaries."
            )

    def get_position(self, axis=FocuserAxis.Z):
        return self._position[axis]

    def get_range(self, axis=FocuserAxis.Z):
        return self._range[axis]

    def get_temperature(self):
        return self._temperature

    def get_metadata(self, request):
        # Check first if there is metadata from an metadata override method.
        md = self.get_metadata_override(request)
        if md is not None:
            return md
        # If not, just go on with the instrument's default metadata.

        hdr = [
            ("FOCUSER", str(self["model"]), "Focuser Model"),
            (
                "FOCUS",
                self.get_position(FocuserAxis.Z),
                "Focuser position used for this observation",
            ),
            (
                "ZHEX",
                self.get_position(FocuserAxis.Z),
                "Focuser position used for this observation",
            ),
            (
                "DZHEX",
                self.get_offset(FocuserAxis.Z),
                "Focuser offset position used for this observation",
            ),
        ]
        if self["hexapod"]:
            for feature in ControllableAxis:
                axis = ControllableAxis[feature]
                if axis == FocuserAxis.Z:
                    continue  # ZHEX/DZHEX are written above
                hdr.extend(
                    [
                        (
                            f"{axis}HEX",
                            self.get_position(axis),
                            f"Focuser position in {axis} used for this observation",
                        ),
                        (
                            f"D{axis}HEX",
                            self.get_offset(axis),
                            f"Focuser offset position in {axis} used for "
                            "this observation",
                        ),
                    ]
                )
        return hdr

    # utility functions

    def get_offset(self, axis=FocuserAxis.Z):
        return self._offset[axis]

    @lock
    def update_position(self):
        tpl = self.get_tpl()
        for ax in FocuserAxis:
            index = AXIS_INDEX[ax]
            self._position[ax] = tpl.getobject(
                f"POSITION.INSTRUMENTAL.FOCUS[{index}].REALPOS"
            )
            self._offset[ax] = tpl.getobject(
                f"POSITION.INSTRUMENTAL.FOCUS[{index}].OFFSET"
            )

    @lock
    def update_temperature(self):
        pass

    @lock
    def _set_position(self, n, axis=FocuserAxis.Z):
        self.log.info(f"Changing focuser offset to {n}")

        cmdid = None
        tpl = self.get_tpl()
        index = AXIS_INDEX[axis]

        start = time.time()
        if self["hexapod"]:
            cmdid = tpl.set(f"POSITION.INSTRUMENTAL.FOCUS[{index}].OFFSET", n)
        else:
            cmdid = tpl.set("POSITION.INSTRUMENTAL.FOCUS.OFFSET", n)

        if not cmdid:
            msg = (
                f"Could not change focus offset to "
                f"{n * self._step[axis]:f} {self[AXIS_UNIT[axis]]}"
            )
            self.log.error(msg)
            raise InvalidFocusPositionException(msg)

        motion_bitcode = [0, 1, 2, 3, 4]
        motion_messages = [
            "Axis is moving",
            "Trajectory is running",
            "Movement is blocked",
            "Axis reached desired position",
            "Axis moving too fast",
        ]
        moving = True
        self._abort.clear()
        cmd = tpl.get_cmd(cmdid)
        while moving:
            if cmd["complete"]:
                moving = False
                break
            mstate = tpl.getobject(f"POSITION.INSTRUMENTAL.FOCUS[{index}].MOTION_STATE")
            moving = mstate != 0
            msg = ""
            for ib, bit in enumerate(motion_bitcode):
                if (mstate & (1 << bit)) != 0:
                    msg += motion_messages[ib] + "|"
            if len(msg) > 0:
                self.log.info(msg)
            if time.time() > start + self["move_timeout"]:
                raise AstelcoHexapodException("Operation timed out.")
            if self._abort.is_set():
                self.log.info("Operation aborted")
                # Todo: abort operation
                break
            cmd = tpl.get_cmd(cmdid)

        # check limit state
        limit_state = tpl.getobject(f"POSITION.INSTRUMENTAL.FOCUS[{index}].LIMIT_STATE")
        limit_bitcode = [0, 1, 7, 8, 9, 15]
        limit_messages = [
            "MINIMUM HARDWARE LIMIT",
            "MAXIMUM HARDWARE LIMIT",
            "HARDWARE BLOCK",
            "MINIMUM SOFTWARE LIMIT",
            "MAXIMUM SOFTWARE LIMIT",
            "SOFTWARE BLOCK",
        ]
        ok = True
        msg = ""
        for ib, bit in enumerate(limit_bitcode):
            if (limit_state & (1 << bit)) != 0:
                ok = False
                msg += limit_messages[ib] + "|"

        if not ok:
            msg = f"LIMIT STATE [{limit_state}] REACHED on {axis}-axis: {msg}"
            self.log.error(msg)
            raise InvalidFocusPositionException(msg)

        self.update_position()

        return 0

    def _in_range(self, n, axis=FocuserAxis.Z):
        min_pos, max_pos = self.get_range(axis)
        if not min_pos or not max_pos:
            self.log.warning("Minimum and maximum positions not defined...")
            return True
        return min_pos <= n <= max_pos

    def get_tpl(self):
        try:
            p = self.get_proxy(self["tpl"])
            if not p.ping():
                return False
            else:
                return p
        except ObjectNotFoundException:
            return False
