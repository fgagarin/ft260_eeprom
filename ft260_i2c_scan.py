#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "click>=8.2",
#     "hidapi>=0.14",
#     "nanoid>=2.0",
# ]
# ///
"""Scan the I2C bus behind an FT260 and draw a map of the addresses that answer.

Every address gets two probes: a one-byte write and a one-byte read.  The map
shows which of them the device ACKed, so write-only and read-only devices stand
out.  The FT260 cannot send the zero-length write `i2cdetect` uses, so a device
that ACKs the write probe also receives its byte (--write-byte, 0x00): a
register pointer for most chips, but output levels for a PCF8574-style port
expander.  Use --probe read where that matters.  A device that ACKs its address
but NACKs the byte (an unknown command, for example) counts as answering.

Other errors the FT260 reports (arbitration lost, bus busy, ...) show as `!!`,
with the status bits listed under the map.

TCA9548A multiplexers can be nested: a multiplexer at 0x70 may have another one
at 0x71 behind any of its channels, that one a multiplexer at 0x72, and so on up
to 0x7F.  The tree is found first, by switching on each channel and looking for
the next address.  Its channels get indexes, [0]-[7] for 0x70, then the nested
ones, and --channel picks them by index.  Then the main bus is scanned with
every channel off, and each channel with only the route to it switched on.  A
channel map shows only the devices that appeared with that channel; addresses
that also answer upstream (main bus or the channel above) are marked `==`.  A
channel with no devices of its own gets one line instead of a map.  A
multiplexer's address is never probed while scanning, since a byte written to
it selects the channels.  All channels are switched off at the end.

Shares the FT260 driver with ft260_eeprom.py; `ft260-eeprom udev-rule` sets up
device access on Linux.
"""

from dataclasses import dataclass, replace

import click

from ft260_eeprom import (
    FT260,
    HEX8,
    HEX16,
    DeviceConfig,
    FT260Error,
    I2CError,
    __version__,
    describe_status,
    open_bus,
)

MUX_NAME = "TCA9548A"
MUX_CHANNELS = 8
MUX_LAST = 0x7F  # nested multiplexers are looked for up to this address
PROBE_NAMES = {"R": "read", "W": "write"}
CELLS = {
    "RW": ("RW", "green"),
    "R": ("R-", "yellow"),
    "W": ("-W", "yellow"),
    "": ("--", None),
}
ERROR_CELL = ("!!", "red")
UPSTREAM_CELL = ("==", "bright_black")
LEGEND = "RW read and write ACK   R- read only   -W write only   -- no answer   !! bus error, see below the map"
LEGEND_CHANNEL = LEGEND + "   == answers upstream too"


@dataclass(frozen=True)
class Answer:
    acks: str = ""  # probes the address ACKed: "R", "W", "RW" or ""
    error: str = ""  # FT260 status of the probes that failed with a bus error
    upstream: bool = False  # answers upstream too, shown in the map above

    @property
    def cell(self) -> tuple[str, str | None]:
        if self.upstream:
            return UPSTREAM_CELL
        return ERROR_CELL if self.error else CELLS[self.acks]

    @property
    def new(self) -> bool:
        """A device of this bus: it answers here and not upstream."""
        return bool(self.acks or self.error) and not self.upstream


Scan = dict[int, Answer]
Route = tuple[tuple[int, int], ...]  # (multiplexer address, channel) from the main bus down


def route_name(route: Route) -> str:
    return " > ".join(f"0x{a:02X}:{ch}" for a, ch in route)


@dataclass
class Mux:
    bus: FT260
    addr: int

    def select(self, mask: int) -> None:
        self.bus.write(self.addr, bytes([mask]))
        if (got := self.bus.read(self.addr, 1)[0]) != mask:
            raise FT260Error(f"{MUX_NAME} at 0x{self.addr:02X} reads back 0x{got:02X} after writing 0x{mask:02X}")


@dataclass
class Router:
    """Switches on the channels along one route; every multiplexer off the route stays off."""

    bus: FT260
    route: Route = ()

    def go(self, route: Route) -> None:
        keep = 0
        while keep < min(len(route), len(self.route)) and route[keep] == self.route[keep]:
            keep += 1
        while len(self.route) > keep:  # deepest first, so nothing behind them stays connected
            Mux(self.bus, self.route[-1][0]).select(0)
            self.route = self.route[:-1]
        for addr, ch in route[keep:]:
            Mux(self.bus, addr).select(1 << ch)
            self.route += ((addr, ch),)


@dataclass(frozen=True)
class Channel:
    route: Route  # the last hop is this channel
    mux: int | None = None  # nested multiplexer behind it, left off

    @property
    def muxes(self) -> dict[int, str]:
        """Multiplexers this channel's bus reaches: the route's and the nested one."""
        addrs = [a for a, _ in self.route] + ([self.mux] if self.mux is not None else [])
        return dict.fromkeys(addrs, MUX_NAME)


def is_mux(bus: FT260, addr: int) -> bool:
    """True if a TCA9548A answers at `addr`; its channels are left off."""
    try:
        if not bus.probe(addr, b"\0"):  # 0x00: all channels off
            return False
        Mux(bus, addr).select(0)
    except FT260Error:  # a bus error, or not a multiplexer: it does not read 0x00 back
        return False
    return True


def discover(router: Router, root: int) -> tuple[list[Channel], list[str]]:
    """Channels of the multiplexer tree at `root` (which must be off), parents first; and notes."""
    channels, notes = [], []

    def walk(route: Route, addr: int) -> None:
        child = addr + 1
        look = child <= MUX_LAST
        if look:
            router.go(route)  # `addr` is off: anything at `child` now is upstream
            try:
                upstream = router.bus.probe(child, b"\0")
            except I2CError as e:
                upstream, why = True, describe_status(e.status)
            else:
                why = "it answers"
            if upstream:
                where = route_name(route) or "the main bus"
                notes.append(f"0x{child:02X} on {where}: {why}, so no multiplexer is looked for behind 0x{addr:02X}")
                look = False
        for ch in range(MUX_CHANNELS):
            here = route + ((addr, ch),)
            nested = None
            if look:
                router.go(here)
                nested = child if is_mux(router.bus, child) else None
            channels.append(Channel(here, nested))
            if nested is not None:
                walk(here, nested)

    walk((), root)
    router.go(())
    return sorted(channels, key=lambda c: (len(c.route), c.route)), notes


def probe(bus: FT260, addr: int, probes: str, write_byte: int) -> Answer:
    acks, errors = "", []
    for code in probes:
        try:
            if bus.probe(addr, None if code == "R" else bytes([write_byte])):
                acks += code
        except I2CError as e:
            errors.append(f"{PROBE_NAMES[code]}: {describe_status(e.status)}")
    return Answer(acks, "; ".join(errors))


def scan(bus: FT260, addrs: range, probes: str, write_byte: int, known: Scan) -> Scan:
    """Probe `addrs`, except those in `known`, whose answer is given."""
    return {a: known[a] if a in known else probe(bus, a, probes, write_byte) for a in addrs}


def only_new(found: Scan, upstream: Scan) -> Scan:
    """Mark the addresses that answer upstream too."""

    def answers(a: Answer | None) -> bool:
        return a is not None and bool(a.acks or a.error)

    return {a: replace(r, upstream=True) if answers(r) and answers(upstream.get(a)) else r for a, r in found.items()}


def render(found: Scan) -> str:
    lines = ["    " + " ".join(f"{c:2x}" for c in range(16))]
    for row in range(0, 0x80, 16):
        cells = []
        for a in range(row, row + 16):
            if a not in found:
                cells.append("  ")
            else:
                text, color = found[a].cell
                cells.append(click.style(text, fg=color, bold=color not in (None, "bright_black")))
        lines.append((f"{row:02x}: " + " ".join(cells)).rstrip())
    return "\n".join(lines)


def describe(found: Scan, names: dict[int, str]) -> list[str]:
    """Devices found on one line, then a line per address with a bus error."""
    devices = [
        f"0x{a:02X} {r.cell[0]}" + (f" ({names[a]})" if a in names else "")
        for a, r in found.items()
        if r.new and not r.error
    ]
    lines = [", ".join(devices) or "nothing"]
    for a, r in found.items():
        if r.new and r.error:
            acked = f"; {' and '.join(PROBE_NAMES[c] for c in r.acks)} ACK" if r.acks else ""
            lines.append(f"0x{a:02X} {ERROR_CELL[0]} {r.error}{acked}")
    return lines


def show(found: Scan, names: dict[int, str]) -> None:
    """Finish the title line already printed: `empty`, or the map and the devices under it."""
    if not any(r.new for r in found.values()):
        click.echo(" empty")
        return
    click.echo()
    click.echo(render(found))
    click.echo("".join(f"  {line}\n" for line in describe(found, names)))


def spans(indexes: list[int]) -> str:
    """[0]-[3], [5], [7]-[8] for 0, 1, 2, 3, 5, 7, 8."""
    out: list[list[int]] = []
    for i in indexes:
        if out and out[-1][1] == i - 1:
            out[-1][1] = i
        else:
            out.append([i, i])
    return ", ".join(f"[{a}]" if a == b else f"[{a}]-[{b}]" for a, b in out)


def parse_channels(ctx: click.Context, param: click.Parameter, values: tuple[str, ...]) -> list[int]:
    """`-c 0 -c 3`, `-c 0,3,5`, `-c "[0, 3, 5]"` and ranges `-c 8-15`."""
    out: set[int] = set()
    for value in values:
        for part in value.translate(str.maketrans("[],", "   ")).split():
            lo, dash, hi = part.partition("-")
            try:
                first, last = int(lo), int(hi if dash else lo)
            except ValueError:
                raise click.BadParameter(f"{part!r} is not a channel index or a range like 8-15") from None
            if first > last:
                raise click.BadParameter(f"empty range {part!r}")
            out.update(range(first, last + 1))
    return sorted(out)


@click.command(context_settings={"help_option_names": ["-h", "--help"], "show_default": True})
@click.version_option(__version__)
@click.option("--vid", type=HEX16, default="0x0403", help="VID the FT260 currently enumerates with.")
@click.option("--pid", type=HEX16, default="0x6030", help="PID the FT260 currently enumerates with.")
@click.option("--path", help="Device path of the I2C interface (see `ft260-eeprom list`), for several FT260.")
@click.option("--i2c-khz", type=click.IntRange(60, 3400), default=100, help="I2C clock.")
@click.option("--first", type=HEX8, default="0x08", help="First address to probe.")
@click.option("--last", type=HEX8, default="0x77", help="Last address to probe.")
@click.option(
    "--probe",
    "probes",
    type=click.Choice(["both", "write", "read"]),
    default="both",
    help="Probes to send: one-byte write, one-byte read, or both.",
)
@click.option(
    "--write-byte",
    type=HEX8,
    default="0x00",
    help="Byte the write probe sends; a device that ACKs receives it.",
)
@click.option(
    "--mux-addr",
    type=HEX8,
    default="0x70",
    help="Address of the TCA9548A on the main bus; a nested one is looked for one address higher, up to 0x7F.",
)
@click.option("--no-mux", is_flag=True, help="Do not look for a multiplexer, scan the main bus only.")
@click.option(
    "-c",
    "--channel",
    "channels",
    multiple=True,
    callback=parse_channels,
    help="Channel indexes to scan, as listed after the multiplexer tree: 3, 0,3,5, '[0, 3, 5]' or 8-15; "
    "repeatable.  The channels on the route to a nested one are scanned too.  Default: all.",
)
def cli(
    vid: int,
    pid: int,
    path: str | None,
    i2c_khz: int,
    first: int,
    last: int,
    probes: str,
    write_byte: int,
    mux_addr: int,
    no_mux: bool,
    channels: list[int],
) -> None:
    """Map the I2C devices behind an FT260, including each channel of nested TCA9548A multiplexers."""
    if not first <= last <= 0x7F:
        raise click.UsageError("need --first <= --last <= 0x7F")
    addrs = range(first, last + 1)
    probes = {"both": "RW", "write": "W", "read": "R"}[probes]

    with open_bus(DeviceConfig(vid, pid, path, i2c_khz)) as (_, bus):
        router = None
        if not no_mux:
            if bus.probe(mux_addr, b"\0"):  # 0x00: all channels off
                Mux(bus, mux_addr).select(0)
                router = Router(bus)
            else:
                click.echo(f"No {MUX_NAME} at 0x{mux_addr:02X}, scanning the main bus only.\n")

        if router is None:
            click.echo(f"{LEGEND}\n")
            click.echo(click.style("Main bus:", bold=True), nl=False)
            show(scan(bus, addrs, probes, write_byte, {}), {})
            return

        found: dict[Route, Scan] = {}
        try:
            tree, notes = discover(router, mux_addr)
            todo = pick(tree, channels)
            print_tree(tree, todo, notes)

            click.echo(f"{LEGEND_CHANNEL}\n")
            names = {mux_addr: MUX_NAME}
            found[()] = scan(bus, addrs, probes, write_byte, {a: Answer(probes) for a in names})
            click.echo(click.style("Main bus, multiplexer channels off:", bold=True), nl=False)
            show(found[()], names)

            width = len(str(len(todo)))
            for n, i in enumerate(todo, 1):
                ch = tree[i]
                click.echo(click.style(f"{n:>{width}}/{len(todo)} [{i}] {route_name(ch.route)}:", bold=True), nl=False)
                router.go(ch.route)
                known = {a: Answer(probes) for a in ch.muxes}
                found[ch.route] = only_new(scan(bus, addrs, probes, write_byte, known), found[ch.route[:-1]])
                show(found[ch.route], ch.muxes)
        finally:
            try:
                router.go(())
                Mux(bus, mux_addr).select(0)  # also when switching it failed half way
            except FT260Error as e:
                click.echo(f"Could not switch the multiplexer channels off: {e.message}", err=True)

    summary(tree, found, mux_addr)


def pick(tree: list[Channel], wanted: list[int]) -> list[int]:
    """Indexes of `wanted` channels, and of those on the route to them, in scan order."""
    if not wanted:
        return list(range(len(tree)))
    if bad := [i for i in wanted if i >= len(tree)]:
        raise click.BadParameter(
            f"no channel {spans(bad)}, the multiplexers have {spans(list(range(len(tree))))}",
            param_hint="'-c' / '--channel'",
        )
    index = {c.route: i for i, c in enumerate(tree)}
    return sorted({index[tree[i].route[:k]] for i in wanted for k in range(1, len(tree[i].route) + 1)})


def print_tree(tree: list[Channel], todo: list[int], notes: list[str]) -> None:
    groups: dict[tuple[Route, int], list[int]] = {}
    for i, c in enumerate(tree):
        groups.setdefault((c.route[:-1], c.route[-1][0]), []).append(i)
    muxes = len(groups)
    click.echo(f"{muxes} {MUX_NAME}{'s' if muxes > 1 else ''}, {len(tree)} channels:")
    for (parent, addr), indexes in groups.items():
        click.echo(f"  {spans(indexes):<10} {route_name(parent) + ' > ' if parent else ''}0x{addr:02X}")
    for note in notes:
        click.echo(f"  {note}")
    if len(todo) < len(tree):
        click.echo(f"Scanning {len(todo)} of them: {spans(todo)}")
    click.echo()


def summary(tree: list[Channel], found: dict[Route, Scan], root: int) -> None:
    rows = [("main bus", describe(found[()], {root: MUX_NAME}))]
    empty = []
    for i, c in enumerate(tree):
        if (f := found.get(c.route)) is None:
            continue
        if any(r.new for r in f.values()):
            rows.append((f"[{i}] {route_name(c.route)}", describe(f, c.muxes)))
        else:
            empty.append(i)
    width = max(len(title) for title, _ in rows)
    click.echo(click.style("\nSummary", bold=True))
    for title, (line, *errors) in rows:
        click.echo(f"  {title:<{width}}  {line}")
        for error in errors:
            click.echo(f"  {'':<{width}}  {error}")
    if empty:
        click.echo(f"  empty: {spans(empty)}")


if __name__ == "__main__":
    cli()
