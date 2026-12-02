"""Shared Cadence naming and property conversion."""
from hashlib import sha1
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lcsc3d.eda.cadence_common import (
    allegro_footprint_name, ascii_safe, effective_electrical, is_power_pin_name,
    pad_number_aliases, pad_pin_names, unique_pin_names,
)
from lcsc3d.eda.eda_ir import Footprint, Graphic, Pad, Via


class CadenceCommonTests(unittest.TestCase):
    def test_power_pin_names(self):
        positive = ('GND', 'AGND', 'DGND', 'PGND', 'SGND', 'EGND', 'GNDA', 'GNDD', 'GND_A', 'GND12',
                    'VSS', 'VSSA', 'VSSIO', 'AVSS', 'DVSS', 'VSS_CORE', 'VSS2',
                    'VDD', 'VCC', 'VDDA', 'VDDIO', 'VDD_CORE', 'VDDS_DDR', 'VDDSHV6', 'VCC3V3', 'VCCIO',
                    'IOVDD', 'DVDD', 'AVDD', 'PVDD', 'AVCC', 'DVCC', 'IOVCC', 'PVCC', 'VBUS', 'VBAT', 'VEE',
                    '  vDdIo\t', 'gnd_1v8', 'pgnd')
        negative = ('', 'VIN', 'VOUT', 'VREF', 'VREFP', 'VREF_N', 'EN', 'SW', 'EH', 'NC', 'N/C',
                    'VDD#', 'GND/AGND', 'VDD CORE', 'VCC-3V3', 'USB_VDD', 'ADC_AVDD', 'SIGNAL_GND',
                    'VDD(OUT)', 'VBUS_EN', 'VDD_SENSE', 'VCCREF', 'VSS_EN', 'GND_DET',
                    'VDD_OK', 'DVDD_FB', 'VCC_PG', 'GND_SENSE_A', 'VDD_中', 'VDD_ſ')
        for expected, names in ((True, positive), (False, negative)):
            for name in names:
                with self.subTest(name=name):
                    self.assertEqual(is_power_pin_name(name), expected)

    def test_effective_electrical_tightens_only_ambiguous_types(self):
        for electrical in ('unspecified', 'bidirectional', 'passive'):
            with self.subTest(electrical=electrical):
                self.assertEqual(effective_electrical(electrical, 'VDD'), 'power')
                self.assertEqual(effective_electrical(electrical, 'EH'), electrical)
        for electrical in ('power', 'power_in', 'power_out', 'input', 'output', 'open_collector', 'open_emitter',
                           'tri_state', 'free', 'no_connect', 'unknown'):
            with self.subTest(electrical=electrical):
                self.assertEqual(effective_electrical(electrical, 'GND'), electrical)
                self.assertEqual(effective_electrical(electrical, 'EH'), electrical)

    def test_unique_pin_names_reserve_originals_and_keep_power_names(self):
        pins = (('EH', False), ('EH', False), ('eh', False), ('EH_2', False),
                ('GND', False), ('gnd', True), ('GND', True), ('gnd_2', True), ('GND', False),
                ('Straße', False), ('STRASSE', False), ('', False), ('', False))
        self.assertEqual(unique_pin_names(pins), ('EH', 'EH_3', 'eh_4', 'EH_2',
                                                'GND_3', 'gnd', 'GND', 'gnd_2', 'GND_4',
                                                'Straße', 'STRASSE_2', '', ''))
        self.assertEqual(unique_pin_names(()), ())

    def test_pad_aliases_reserve_all_original_numbers_and_skip_non_electrical_items(self):
        footprint = Footprint(items=(Pad(number='5'), Via(), Pad(number='5'), Pad(),
                                     Pad(number='5_4', mechanical_hole=True), Graphic(kind='rect'),
                                     Pad(number='5_2'), Pad(number='5'), Pad(number='5_2')))
        self.assertEqual(pad_pin_names(footprint), ('5', '5_3', '', '', '5_2', '5_4', '5_2_2'))
        self.assertEqual(pad_number_aliases(footprint), {'5': ('5_3', '5_4'), '5_2': ('5_2_2',)})
        self.assertEqual(pad_number_aliases(None), {})
        self.assertEqual(pad_pin_names(None), ())
        self.assertEqual(pad_number_aliases(Footprint(items=(Pad(number='1'),))), {})

    def test_allegro_footprint_names(self):
        self.assertEqual(allegro_footprint_name(' --SOIC 增强__8--', 'C1'), 'soic_8')
        self.assertEqual(allegro_footprint_name('___中文--', '-C1-'), 'c1')
        self.assertRegex(allegro_footprint_name('', ''), r'^[a-z0-9][a-z0-9_-]*$')
        sanitized = '1abc_def-' * 4 + '123'
        expected = sanitized[:24] + '_' + sha1(sanitized.encode()).hexdigest()[:6]
        self.assertEqual(allegro_footprint_name(sanitized.upper(), ''), expected)
        self.assertEqual(allegro_footprint_name(sanitized, ''), expected)
        self.assertEqual(allegro_footprint_name('Z' * 31, ''), 'z' * 31)

    def test_ascii_safe(self):
        cases = (
            ('TI(德州仪器)', ('TI', True)),
            ('  OLED（显示屏）\t 128x64 (I2C)  ', ('OLED 128x64 (I2C)', True)),
            ('ABC (this (中文) is removed) μF', ('ABC F', True)),
            ('Analog (DIP)', ('Analog (DIP)', False)),
            ('中文', ('', True)),
        )
        for value, expected in cases:
            with self.subTest(value=value):
                self.assertEqual(ascii_safe(value), expected)
