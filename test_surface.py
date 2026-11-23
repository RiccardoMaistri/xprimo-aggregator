#!/usr/bin/env python3
"""Verifica la distinzione tra campi all'aperto e indoor."""
import unittest

import app


class TestSurfaceFromGroup(unittest.TestCase):
    def test_ata_groups(self):
        self.assertEqual(app.surface_from_group("Campi all'aperto"), "outdoor")
        self.assertEqual(app.surface_from_group("Campi Indoor"), "indoor")
        self.assertEqual(app.surface_from_group("TENNIS"), None)
        self.assertEqual(app.surface_from_group(None), None)

    def test_generic_groups(self):
        self.assertEqual(app.surface_from_group("Padel indoor"), "indoor")
        self.assertEqual(app.surface_from_group("Pickleball all'aperto"), "outdoor")
        self.assertEqual(app.surface_from_group("Campi coperti"), "indoor")


class TestCourtBadges(unittest.TestCase):
    def test_ata_plain_court_names_use_group(self):
        self.assertEqual(
            app.clean_court_name("Campo 01", "Campi all'aperto"),
            ("Campo 1", "", "outdoor"),
        )
        self.assertEqual(
            app.clean_court_name("Campo 08", "Campi Indoor"),
            ("Campo 8", " • Coperto", "indoor"),
        )

    def test_court_name_wins_over_group(self):
        self.assertEqual(
            app.clean_court_name("Campo 3 tennis Scoperto", "Campi Indoor"),
            ("Campo 3", "", "outdoor"),
        )
        self.assertEqual(
            app.clean_court_name("Campo 5 tennis Coperto", "Campi all'aperto"),
            ("Campo 5", " • Coperto", "indoor"),
        )

    def test_unknown_surface_has_no_badge(self):
        self.assertEqual(app.clean_court_name("Campo 1", "TENNIS"), ("Campo 1", "", None))
        self.assertEqual(app.surface_badge("outdoor"), "")


if __name__ == "__main__":
    unittest.main()
