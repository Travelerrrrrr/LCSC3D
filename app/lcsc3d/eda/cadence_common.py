"""Pure naming and text helpers shared by the Cadence exports."""
from collections import defaultdict
from decimal import Decimal
from hashlib import sha1
import re

from lcsc3d.eda.eda_ir import Pad

CAPTURE_UNIT_MM = Decimal('0.254')

# Only accept conventional supply/ground names. Exclude signal-like suffixes
# even when the rest of the name resembles a supply (e.g. VDD_SENSE).
_POWER_SUFFIX_EXCLUSIONS = ('SENSE', 'REF', 'EN', 'DET', 'OK', 'FB', 'PG')
POWER_NAME = re.compile(
    r'(?:[ADPSE]GND|GND[AD]?|[AD]VSS|VSS(?:A|IO)?|VBUS|VBAT|VEE|'
    r'(?:GND|VSS)(?P<ground_suffix>_[A-Z0-9_]+|[0-9]+)|'
    r'(?:A|D|IO|P)?(?:VDD|VCC)(?P<supply_suffix>[A-Z0-9_]*))',
    re.IGNORECASE | re.ASCII,
)


def is_power_pin_name(name) -> bool:
    """Recognize a conventional supply or ground name as a whole string."""
    match = POWER_NAME.fullmatch(name.strip())
    if match is None:
        return False
    suffix = (match['ground_suffix'] or match['supply_suffix'] or '').upper()
    return not any(signal in suffix for signal in _POWER_SUFFIX_EXCLUSIONS)


def effective_electrical(electrical, name) -> str:
    """Use recognized power names to resolve ambiguous source types."""
    if electrical in ('unspecified', 'bidirectional', 'passive') and is_power_pin_name(name):
        return 'power'
    return electrical


def unique_pin_names(pins) -> tuple[str, ...]:
    """Allocate names across a whole package, including stacked aliases.

    Reserve every original name first. Repeated power names are permitted;
    every non-power name must be distinct, including from power names.
    """
    reserved = {name.casefold() for name, _ in pins}
    seen = {name.casefold() for name, power in pins if power}
    next_suffix = {}
    names = []
    for name, power in pins:
        key = name.casefold()
        if not name or power or key not in seen:
            names.append(name)
            seen.add(key)
            continue
        suffix = next_suffix.get(key, 2)
        while f'{name}_{suffix}'.casefold() in reserved:
            suffix += 1
        alias = f'{name}_{suffix}'
        reserved.add(alias.casefold())
        next_suffix[key] = suffix + 1
        names.append(alias)
    return tuple(names)


def pad_pin_names(footprint) -> tuple[str, ...]:
    """Return one name per Pad in item order, with empty names for skipped pads.

    Reserve all original electrical pad numbers before allocating any aliases.
    Vias and graphics do not occupy positions in the returned tuple.
    """
    if footprint is None:
        return ()
    numbers = [pad.number if not pad.mechanical_hole else ''
               for pad in footprint.items if isinstance(pad, Pad)]
    reserved = set(numbers)
    suffixes = {}
    names = []
    for number in numbers:
        if not number or number not in suffixes:
            names.append(number)
            if number:
                suffixes[number] = 2
            continue
        suffix = suffixes[number]
        while f'{number}_{suffix}' in reserved:
            suffix += 1
        alias = f'{number}_{suffix}'
        reserved.add(alias)
        suffixes[number] = suffix + 1
        names.append(alias)
    return tuple(names)


def pad_number_aliases(footprint) -> dict[str, tuple[str, ...]]:
    """Return the extra pin names needed for each duplicated pad number."""
    if footprint is None:
        return {}
    aliases = defaultdict(list)
    pads = (item for item in footprint.items if isinstance(item, Pad))
    for pad, name in zip(pads, pad_pin_names(footprint)):
        if name and name != pad.number:
            aliases[pad.number].append(name)
    return {number: tuple(names) for number, names in aliases.items()}


def allegro_footprint_name(name, fallback) -> str:
    """Return an Allegro symbol basename, also used as Capture's PCB Footprint."""
    def sanitize(value):
        value = re.sub(r'[^a-z0-9_-]', '_', value.lower())
        return re.sub(r'_+', '_', value).strip('_-')

    name = sanitize(name) or sanitize(fallback) or 'footprint'
    if len(name) > 31:
        return name[:24] + '_' + sha1(name.encode('ascii')).hexdigest()[:6]
    return name


def ascii_safe(value) -> tuple[str, bool]:
    """Drop parenthesized non-ASCII annotations, remaining non-ASCII and extra whitespace."""
    stack, removed = [], []
    brackets = {'(': ')', '（': '）'}
    last_non_ascii = -1
    for index, char in enumerate(value):
        if char in brackets:
            stack.append((index, brackets[char]))
        elif stack and char == stack[-1][1]:
            start, _ = stack.pop()
            if last_non_ascii > start:
                removed.append((start, index + 1))
        if not char.isascii():
            last_non_ascii = index
    pieces, end = [], 0
    for start, stop in sorted(removed):
        if start >= end:
            pieces.append(value[end:start])
        end = max(end, stop)
    pieces.append(value[end:])
    text = ' '.join(''.join(pieces).encode('ascii', 'ignore').decode('ascii').split())
    return text, text != value
