"""100-mil Capture pin alignment over integer 10-mil coordinates."""
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, replace

from lcsc3d.core.errors import DownloadError

GRID = 10
PIN_GEOMETRY_ERROR = 'Capture 引脚仅支持非零的水平或垂直线段'


@dataclass(frozen=True)
class UnitPin:
    """An original pin's integer hot/start coordinates before or after grid alignment."""
    number: str
    hot: tuple[int, int]
    start: tuple[int, int]

    @property
    def axis(self):
        if self.hot == self.start or all(h != s for h, s in zip(self.hot, self.start)):
            raise DownloadError(PIN_GEOMETRY_ERROR)
        return int(self.hot[0] == self.start[0])


@dataclass(frozen=True)
class UnitAlignment:
    shift: tuple[int, int]
    pins: tuple[UnitPin, ...]
    lengthened: tuple[tuple[str, int], ...]
    jogs: tuple[tuple[str, int, tuple[int, int], tuple[int, int]], ...]
    off_grid: tuple[str, ...]


def _move(point, axis, offset):
    return (point[0], point[1] + offset) if axis else (point[0] + offset, point[1])


def align_unit(pins: tuple[UnitPin, ...]) -> UnitAlignment:
    """Align one unit without changing the inputs. Offsets are in Capture units.

    Each jog records the pin number, perpendicular offset, new start and old start.
    """
    axes = [pin.axis for pin in pins]
    # Grid residues suffice to score every shift, even in a large unit.
    along = [Counter(), Counter()]
    across = [Counter(), Counter()]
    for pin, axis in zip(pins, axes):
        along[axis][pin.hot[axis] % GRID] += 1
        across[1 - axis][pin.hot[1 - axis] % GRID] += 1
    offsets = range(-GRID // 2, GRID // 2)
    _, _, _, sx, sy = min((-across[0][-x % GRID] - across[1][-y % GRID],
                           -along[0][-x % GRID] - along[1][-y % GRID], abs(x) + abs(y), x, y)
                          for x in offsets for y in offsets)
    aligned, lengthened, jogs, off_grid = [], [], [], []
    groups = defaultdict(list)
    for pin, axis in zip(pins, axes):
        start = (pin.start[0] + sx, pin.start[1] + sy)
        hot = (pin.hot[0] + sx, pin.hot[1] + sy)
        sign = 1 if hot[axis] > start[axis] else -1
        length = (-sign * hot[axis]) % GRID
        if length:
            hot = _move(hot, axis, sign * length)
            lengthened.append((pin.number, length))
        groups[axis, sign, hot[axis]].append(len(aligned))
        aligned.append(UnitPin(pin.number, hot, start))
    occupied = Counter(pin.hot for pin in aligned)
    for (axis, _, _), indices in groups.items():
        perpendicular = 1 - axis
        indices.sort(key=lambda i: aligned[i].hot[perpendicular])
        fixed = deque(aligned[i].hot[perpendicular] for i in indices if aligned[i].hot[perpendicular] % GRID == 0)
        previous = float('-inf')
        for i in indices:
            pin = aligned[i]
            coordinate = pin.hot[perpendicular]
            remainder = coordinate % GRID
            if remainder == 0:
                previous = fixed.popleft()
                continue
            following = fixed[0] if fixed else float('inf')
            for delta in sorted((-remainder, GRID - remainder), key=abs):
                target = coordinate + delta
                hot = _move(pin.hot, perpendicular, delta)
                if previous < target < following and not occupied[hot]:
                    start = _move(pin.start, perpendicular, delta)
                    aligned[i] = replace(pin, hot=hot, start=start)
                    occupied[pin.hot] -= 1
                    occupied[hot] += 1
                    jogs.append((pin.number, delta, start, pin.start))
                    coordinate = target
                    break
            else:
                off_grid.append(pin.number)
            previous = coordinate
    return UnitAlignment((sx, sy), tuple(aligned), tuple(lengthened), tuple(jogs), tuple(off_grid))
