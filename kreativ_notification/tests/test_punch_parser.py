"""Tests for the WhatsApp punch parser.

The shapes in these tests are the REAL ones from the OpenWA message log
(Oct-Dec 2026), not invented ones. Each of them used to be dropped on the
floor, which cost HR-EMP-8 two whole shifts in November 2026.
"""
import unittest

from kreativ_notification.notification.punch_parser import (
    parse_punch_message,
    parse_punches,
)


class TestPunchParser(unittest.TestCase):
    # --- the shapes that worked before -------------------------------------

    def test_bare_keyword(self):
        self.assertEqual(
            parse_punches("in"),
            [{"direction": "IN", "hour": None, "minute": None, "meridian": None, "date": None}],
        )
        self.assertEqual(parse_punches("Out")[0]["direction"], "OUT")
        self.assertEqual(parse_punches("IN")[0]["direction"], "IN")

    def test_keyword_then_time(self):
        p = parse_punches("in 8:20")[0]
        self.assertEqual((p["direction"], p["hour"], p["minute"]), ("IN", 8, 20))
        p = parse_punches("out 3:50pm")[0]
        self.assertEqual((p["direction"], p["hour"], p["minute"], p["meridian"]),
                         ("OUT", 3, 50, "pm"))

    def test_time_only(self):
        p = parse_punches("8:20")[0]
        self.assertIsNone(p["direction"])
        self.assertEqual((p["hour"], p["minute"]), (8, 20))

    def test_bare_digits(self):
        self.assertEqual((parse_punches("820")[0]["hour"], parse_punches("820")[0]["minute"]),
                         (8, 20))
        self.assertEqual((parse_punches("1550")[0]["hour"], parse_punches("1550")[0]["minute"]),
                         (15, 50))

    def test_not_a_punch(self):
        self.assertEqual(parse_punches("Bank - 1,61,525.93"), [])
        self.assertEqual(parse_punches("invoice KG/2627/307"), [])
        self.assertEqual(parse_punches(""), [])
        self.assertEqual(parse_punches(None), [])

    # --- the shapes that used to be dropped --------------------------------

    def test_combined_in_and_out_in_one_message(self):
        """HR-EMP-8, 2026-11-02: In time :10:05 am Out time :08:10 pm."""
        punches = parse_punches("In time :10:05 am \n\n\nOut time :08:10 pm")
        self.assertEqual(len(punches), 2)
        self.assertEqual((punches[0]["direction"], punches[0]["hour"], punches[0]["minute"]),
                         ("IN", 10, 5))
        self.assertEqual(punches[0]["meridian"], "am")
        self.assertEqual((punches[1]["direction"], punches[1]["hour"], punches[1]["minute"]),
                         ("OUT", 8, 10))
        self.assertEqual(punches[1]["meridian"], "pm")

    def test_in_time_with_colon(self):
        """HR-EMP-85, 2026-10-27: In time 7:38."""
        p = parse_punches("In time 7:38")[0]
        self.assertEqual((p["direction"], p["hour"], p["minute"]), ("IN", 7, 38))

    def test_out_time_with_double_space(self):
        """HR-EMP-85, 2026-10-28: Out  time  4.35 (dot separator)."""
        p = parse_punches("Out  time  4.35")[0]
        self.assertEqual((p["direction"], p["hour"], p["minute"]), ("OUT", 4, 35))

    def test_out_with_dash_and_pm(self):
        """HR-EMP-8, 2026-10-28: out :- 08:46 pm  28.10.2026."""
        punches = parse_punches("out :- 08:46 pm  28.10.2026")
        self.assertEqual(len(punches), 1)
        p = punches[0]
        self.assertEqual((p["direction"], p["hour"], p["minute"], p["meridian"]),
                         ("OUT", 8, 46, "pm"))
        self.assertEqual(p["date"], "2026-10-28")

    def test_out_time_with_date_label(self):
        """HR-EMP-8, 2026-10-27: OUT TIME :- 20.20 PM DATE :- 27.10.2026."""
        p = parse_punches("OUT TIME :- 20.20 PM DATE :- 27.10.2026")[0]
        self.assertEqual((p["direction"], p["hour"], p["minute"], p["meridian"]),
                         ("OUT", 20, 20, "pm"))
        self.assertEqual(p["date"], "2026-10-27")

    def test_time_first_with_dot(self):
        """HR-EMP-25, 2026-10-26: 6.52 In."""
        p = parse_punches("6.52 In")[0]
        self.assertEqual((p["direction"], p["hour"], p["minute"]), ("IN", 6, 52))

    def test_time_first_with_dot_no_space(self):
        """HR-EMP-29, 2026-10-24: 8.54.in."""
        p = parse_punches("8.54.in")[0]
        self.assertEqual((p["direction"], p["hour"], p["minute"]), ("IN", 8, 54))

    def test_time_first_with_dot_and_space(self):
        """HR-EMP-25, 2026-10-28: 6.55 .in."""
        p = parse_punches("6.55 .in")[0]
        self.assertEqual((p["direction"], p["hour"], p["minute"]), ("IN", 6, 55))

    def test_time_first_with_minutes_dot(self):
        """HR-EMP-9, 2026-10-13: 17.35 out."""
        p = parse_punches("17.35 out")[0]
        self.assertEqual((p["direction"], p["hour"], p["minute"]), ("OUT", 17, 35))

    def test_time_first_am_in(self):
        """HR-EMP-9, 2026-10-14: 9.20 am in."""
        p = parse_punches("9.20 am in")[0]
        self.assertEqual((p["direction"], p["hour"], p["minute"], p["meridian"]),
                         ("IN", 9, 20, "am"))

    def test_time_first_pm_out(self):
        """HR-EMP-9, 2026-10-16: 18.25pm out."""
        p = parse_punches("18.25pm out")[0]
        self.assertEqual((p["direction"], p["hour"], p["minute"], p["meridian"]),
                         ("OUT", 18, 25, "pm"))

    def test_gujarati_prefix_with_two_punches(self):
        """HR-EMP-29, 2026-10-24: શુક્રવાર.... In. 8.30 Out.. 5.33."""
        punches = parse_punches("શુક્રવાર.... In. 8.30\n                Out.. 5.33")
        self.assertEqual(len(punches), 2)
        self.assertEqual((punches[0]["direction"], punches[0]["hour"], punches[0]["minute"]),
                         ("IN", 8, 30))
        self.assertEqual((punches[1]["direction"], punches[1]["hour"], punches[1]["minute"]),
                         ("OUT", 5, 33))

    def test_in_with_dot_time(self):
        """HR-EMP-101, 2026-10-17: In 8.50."""
        p = parse_punches("In 8.50")[0]
        self.assertEqual((p["direction"], p["hour"], p["minute"]), ("IN", 8, 50))

    def test_in_time_colon(self):
        """HR-EMP-65, 2026-10-17: In time: 8:51."""
        p = parse_punches("In time: 8:51")[0]
        self.assertEqual((p["direction"], p["hour"], p["minute"]), ("IN", 8, 51))

    def test_date_slash_prefix(self):
        """HR-EMP-89, 2026-10-28: 27/10:-Out time 6:00."""
        p = parse_punches("27/10:-Out time 6:00")[0]
        self.assertEqual((p["direction"], p["hour"], p["minute"]), ("OUT", 6, 0))
        self.assertEqual(p["date"], "2026-10-27")

    def test_dt_on_two_digit_year(self):
        """HR-EMP-8, 2026-10-25: Out :- 05:06 pm  dt on :- 25.10.26."""
        p = parse_punches("Out :- 05:06 pm  dt on :- 25.10.26")[0]
        self.assertEqual((p["direction"], p["hour"], p["minute"], p["meridian"]),
                         ("OUT", 5, 6, "pm"))
        self.assertEqual(p["date"], "2026-10-25")

    def test_out_with_colon_time(self):
        """HR-EMP-8, 2026-10-29: Out :08:09 pm."""
        p = parse_punches("Out :08:09 pm")[0]
        self.assertEqual((p["direction"], p["hour"], p["minute"], p["meridian"]),
                         ("OUT", 8, 9, "pm"))

    def test_in_time_dash_am(self):
        """HR-EMP-8, 2026-10-27: In time :- 10:28 am."""
        p = parse_punches("In time :- 10:28 am")[0]
        self.assertEqual((p["direction"], p["hour"], p["minute"], p["meridian"]),
                         ("IN", 10, 28, "am"))

    def test_out_time_with_trailing_dot(self):
        """HR-EMP-8, 2026-10-30: Out time :08:30 pm ."""
        p = parse_punches("Out time :08:30 pm .")[0]
        self.assertEqual((p["direction"], p["hour"], p["minute"]), ("OUT", 8, 30))

    def test_parse_punch_message_backwards_compatible(self):
        p = parse_punch_message("out 3:50pm")
        self.assertEqual(p["direction"], "OUT")
        self.assertIsNone(parse_punch_message("no punch here"))


if __name__ == "__main__":
    unittest.main()
