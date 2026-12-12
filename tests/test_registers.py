"""Offline checks of the recovered register tables (no hardware needed)."""
import unittest

from filmscan.registers import (
    COLOR_MATRICES,
    MODE_BRIDGE_TABLES,
    MODE_TABLES,
    SENSOR_INIT,
    STREAM_USB_SETTING,
    FilmMode,
)


class RegisterTableTests(unittest.TestCase):
    def test_sensor_init_size(self):
        self.assertEqual(len(SENSOR_INIT), 101)

    def test_mode_table_sizes(self):
        self.assertEqual(len(MODE_TABLES[FilmMode.NEGATIVE]), 10)
        self.assertEqual(len(MODE_TABLES[FilmMode.SLIDE]), 11)
        self.assertEqual(len(MODE_TABLES[FilmMode.BW]), 7)

    def test_all_values_are_bytes(self):
        tables = [SENSOR_INIT, STREAM_USB_SETTING] + list(MODE_TABLES.values())
        for table in tables:
            for addr, value in table:
                self.assertGreaterEqual(addr, 0)
                self.assertLessEqual(addr, 0xFF)
                self.assertGreaterEqual(value, 0)
                self.assertLessEqual(value, 0xFF)

    def test_bridge_tables(self):
        for mode in FilmMode:
            self.assertIn(mode, MODE_BRIDGE_TABLES)
            for reg in MODE_BRIDGE_TABLES[mode]:
                self.assertLessEqual(reg, 0xFF)

    def test_color_matrices(self):
        for mode in FilmMode:
            matrix = COLOR_MATRICES[mode]
            self.assertEqual(len(matrix), 3)
            self.assertTrue(all(len(row) == 3 for row in matrix))


if __name__ == "__main__":
    unittest.main()
