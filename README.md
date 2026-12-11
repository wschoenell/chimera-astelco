# Astelco

Chimera plugin for ASTELCO telescope systems (TPL2 protocol)

This is a plugin for the [Chimera observatory control system](https://github.com/astroufsc/chimera).
It provides telescope, dome and focuser (hexapod) drivers for ASTELCO
telescope systems controlled through the TSI software using the TPL2
protocol over telnet.

## Usage

The ASTELCO drivers come with a new type of instrument, `TPL`, which is
responsible for the communication with the TSI system. In order for the
drivers to work, at least one TPL instrument must be defined. The user may
either use one TPL for all instruments or a TPL for each instrument (see
below how to configure them). The latter may be useful to avoid the single
point of failure, though experience shows that when one fails, all fails.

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
    - name: TPLConn01
      type: TPL
      user: admin
      password: admin
      tpl_host: 127.0.0.1 # Host IP
      tpl_port: 65432 # Host port

    - name: TPLConn02
      type: TPL
      user: admin
      password: admin
      tpl_host: 127.0.0.1 # Host IP
      tpl_port: 65432 # Host port

    - name: MyTelescope
      type: AstelcoTelescope
      tpl: /TPL/TPLConn01

    - name: MyFocuser
      type: AstelcoFocuser
      tpl: /TPL/TPLConn01 # uses same TPL as the telescope

    - name: MyDome
      type: AstelcoDome
      tpl: /TPL/TPLConn02 # uses a different TPL
```

Notes:

- The telescope honours core's `pier_flip_ha` and reads the site from the
  manager's `Site`.
- In Track mode (TSI `POINTING.SETUP.DOME.SYNCMODE` not 0) AsTelOS moves the
  dome itself; the driver's control loop does not queue dome slews.
- `TPL.get_cmd(cmdid)` returns a plain dict (`complete`, `ok`, `status`,
  `data`, ...), so it works over the bus.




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
