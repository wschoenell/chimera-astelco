# SPDX-FileCopyrightText: 2015-present Tiago Ribeiro de Souza <tiago.astro@gmail.com>
# SPDX-License-Identifier: GPL-2.0-or-later

from chimera.core.exceptions import ChimeraException


class AstelcoException(ChimeraException):
    pass


class AstelcoTelescopeException(ChimeraException):
    pass


class AstelcoHexapodException(ChimeraException):
    pass


class AstelcoDomeException(ChimeraException):
    pass


class AstelcoTPLException(ChimeraException):
    pass
