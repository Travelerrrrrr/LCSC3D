"""Shared Cadence naming and property conversion."""
from hashlib import sha1
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lcsc3d.eda.cadence_common import allegro_footprint_name, ascii_safe, pad_number_aliases, pad_pin_names
from lcsc3d.eda.eda_ir import Footprint, Graphic, Pad, Via


class CadenceCommonTests(unittest.TestCase):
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
