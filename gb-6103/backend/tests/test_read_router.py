"""读路由纯逻辑测试：LSN 解析、会话水位解析与节点决策矩阵。

运行方式（backend 目录下）：python -m unittest tests.test_read_router -v
"""

import os
import unittest

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://localhost:1/unused")
os.environ.setdefault("JWT_SECRET", "unit-test")
os.environ.setdefault("DEMO_PASSWORD", "unit-test")

from src.config.read_router import decide, format_lsn, parse_lsn, parse_mark  # noqa: E402


class LsnTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_lsn("0/0"), 0)
        self.assertEqual(parse_lsn("0/1800A40"), 0x1800A40)
        self.assertEqual(parse_lsn("1/0"), 1 << 32)
        self.assertEqual(parse_lsn("2/10"), (2 << 32) | 0x10)

    def test_format_roundtrip(self):
        for value in (0, 1, 0x1800A40, 1 << 32, (3 << 32) | 0xFF00FF):
            self.assertEqual(parse_lsn(format_lsn(value)), value)

    def test_ordering_matches_text_form(self):
        self.assertLess(parse_lsn("0/FFFFFF"), parse_lsn("1/0"))


class ParseMarkTest(unittest.TestCase):
    def test_missing_or_invalid_defaults_to_zero(self):
        self.assertEqual(parse_mark(None), 0)
        self.assertEqual(parse_mark(""), 0)
        self.assertEqual(parse_mark("not-an-lsn"), 0)

    def test_valid_mark(self):
        self.assertEqual(parse_mark(" 0/1800A40 "), 0x1800A40)


class DecideTest(unittest.TestCase):
    def test_prefer_standby_when_caught_up(self):
        self.assertEqual(decide(0, 100, 200), "standby")
        self.assertEqual(decide(100, 100, 200), "standby")

    def test_fall_back_to_primary_when_standby_lags(self):
        self.assertEqual(decide(150, 100, 200), "primary")

    def test_standby_unavailable_uses_primary(self):
        self.assertEqual(decide(0, None, 50), "primary")

    def test_primary_down_and_standby_behind_cannot_confirm(self):
        self.assertIsNone(decide(150, 100, None))

    def test_both_down_cannot_serve(self):
        self.assertIsNone(decide(0, None, None))

    def test_primary_down_but_standby_fresh_enough(self):
        self.assertEqual(decide(0, 90, None), "standby")
        self.assertEqual(decide(90, 90, None), "standby")

    def test_monotonic_never_serves_older_than_seen(self):
        for required in (0, 50, 100, 150, 200):
            for standby_lsn in (None, 0, 100, 200):
                choice = decide(required, standby_lsn, 300)
                if choice == "standby":
                    self.assertGreaterEqual(standby_lsn, required)


if __name__ == "__main__":
    unittest.main()
