# Astelco

Chimera plugin for ASTELCO telescope systems (TPL2 protocol)

This is a plugin for the [Chimera observatory control system](https://github.com/astroufsc/chimera).
It provides telescope, dome and focuser (hexapod) drivers for ASTELCO
telescope systems controlled through the TSI software using the TPL2
protocol over TCP.

## Usage

Each driver opens its own TPL2 session with TSI, configured with the
`tpl_*` keys below. There is no separate TPL instrument to define.

## Installation

```bash
pip install -U chimera_astelco
```

Or install from source:

```bash
pip install -U git+https://github.com/astroufsc/chimera-astelco.git
```

## Configuration Example

Add the following to your `chimera.config` file:


```yaml
instruments:
    - name: MyTelescope
      type: AstelcoTelescope
      tpl_host: 127.0.0.1 # TSI host
      tpl_port: 65432 # TSI port
      tpl_user: admin
      tpl_password: admin
      tpl_timeout: 10 # seconds to wait for a reply, unless a command sets its own

    - name: MyFocuser
      type: AstelcoFocuser
      tpl_host: 127.0.0.1
      tpl_port: 65432
      tpl_user: admin
      tpl_password: admin

    - name: MyDome
      type: AstelcoDome
      tpl_host: 127.0.0.1
      tpl_port: 65432
      tpl_user: admin
      tpl_password: admin
```

Notes:

- The telescope honours core's `pier_flip_ha` and reads the site from the
  manager's `Site`.
- In Track mode (TSI `POINTING.SETUP.DOME.SYNCMODE` not 0) AsTelOS moves the
  dome itself; the driver's control loop does not queue dome slews.
- Every TPL call has a timeout. When the connection drops, the commands in
  flight fail and none is sent again; the next call logs in again, no more
  often than every 5 seconds while TSI is down.
- TSI's error values (`FAILED n`, `UNKNOWN`, `DIMENSION`) read as `None`, so
  `get_sensors()` leaves out sensors TSI does not have. A SET that TSI answers
  with an error raises.
- A hexapod move returns when TSI completes the offset SET, that is when the
  hexapod has stopped, or raises after the focuser's `move_timeout`.
- The telescope's `set()` and `get_commands_sent()` return plain dicts, so
  they work over the bus.
- Logging at level 5, below DEBUG, records every TPL line, with the password
  masked.




## Development

### Setup Development Environment

```bash
# Clone the repository
git clone https://github.com/astroufsc/chimera-astelco.git
cd chimera-astelco

# Install dependencies
uv sync

# Install pre-commit hooks
uv run pre-commit install --install-hooks
```

### Running Tests

```bash
uv run pytest
```

### Code Quality

This project uses:
- [Ruff](https://docs.astral.sh/ruff/) for linting and formatting
- [pre-commit](https://pre-commit.com/) for automated checks

```bash
# Run linter
uv run ruff check

# Run formatter
uv run ruff format

# Run all pre-commit hooks
uv run pre-commit run --all-files
```

## License

GPL-2.0-or-later

## Contact

For more information, contact us on chimera's discussion list:
https://groups.google.com/forum/#!forum/chimera-discuss

Bug reports and patches are welcome and can be sent over our GitHub page:
https://github.com/astroufsc/chimera-astelco
