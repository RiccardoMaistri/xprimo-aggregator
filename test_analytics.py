#!/usr/bin/env python3
import json
import os
import tempfile
import unittest
from unittest.mock import patch
import http.client
import threading
import time

import app

class TestAnalyticsModule(unittest.TestCase):
    def setUp(self):
        # Create a temp directory for test analytics.json
        self.test_dir = tempfile.TemporaryDirectory()
        self.test_json_file = os.path.join(self.test_dir.name, "test_analytics.json")
        self.patcher = patch.object(app, "ANALYTICS_FILE", self.test_json_file)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.test_dir.cleanup()

    def test_load_and_save_analytics(self):
        data = app.load_analytics()
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["visitors"], {})
        self.assertEqual(data["sessions"], [])
        self.assertEqual(data["daily_stats"], {})

        data["visitors"]["test_visitor"] = {"first_seen": "2026-10-21T08:00:00", "last_seen": "2026-10-21T08:00:00"}
        app.save_analytics(data)

        self.assertTrue(os.path.exists(self.test_json_file))
        loaded = app.load_analytics()
        self.assertIn("test_visitor", loaded["visitors"])

    def test_corrupt_json_recovery(self):
        with open(self.test_json_file, "w") as f:
            f.write("{invalid json content...")
        data = app.load_analytics()
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["visitors"], {})

    def test_track_visit_and_stats(self):
        # First track
        res1 = app.track_visit("v1", "s1")
        self.assertTrue(res1)

        # Same session track (page re-render or tab switch)
        res2 = app.track_visit("v1", "s1")
        self.assertTrue(res2)

        stats = app.get_analytics_stats("7")
        self.assertEqual(stats["total_visits"], 1)
        self.assertEqual(stats["total_unique_visitors"], 1)

        # Second session for same visitor v1
        res3 = app.track_visit("v1", "s2")
        self.assertTrue(res3)

        stats2 = app.get_analytics_stats("7")
        self.assertEqual(stats2["total_visits"], 2)
        self.assertEqual(stats2["total_unique_visitors"], 1)

        # Third session for new visitor v2
        res4 = app.track_visit("v2", "s3")
        self.assertTrue(res4)

        stats3 = app.get_analytics_stats("7")
        self.assertEqual(stats3["total_visits"], 3)
        self.assertEqual(stats3["total_unique_visitors"], 2)

    def test_invalid_track_payload(self):
        self.assertFalse(app.track_visit("", "s1"))
        self.assertFalse(app.track_visit("v1", None))
        self.assertFalse(app.track_visit("x" * 200, "s1"))

class TestAnalyticsHttpApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.port = 8899
        cls.server_thread = threading.Thread(
            target=app.run_server,
            args=(cls.port,),
            daemon=True
        )
        cls.server_thread.start()
        time.sleep(1)

    def test_http_track_and_stats_auth(self):
        conn = http.client.HTTPConnection("localhost", self.port)

        # 1. Track endpoint
        payload = json.dumps({"visitor_id": "test_v1", "session_id": "test_s1"})
        conn.request("POST", "/api/analytics/track", body=payload, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        data = json.loads(resp.read().decode())
        self.assertEqual(data.get("status"), "ok")

        # 2. Stats without auth -> 401
        conn.request("GET", "/api/analytics/stats?period=7")
        resp_unauth = conn.getresponse()
        self.assertEqual(resp_unauth.status, 401)

        # 3. Stats with valid auth token -> 200
        conn.request("GET", "/api/analytics/stats?period=7", headers={"X-Admin-Token": app.ADMIN_TOKEN})
        resp_auth = conn.getresponse()
        self.assertEqual(resp_auth.status, 200)
        stats = json.loads(resp_auth.read().decode())
        self.assertIn("total_unique_visitors", stats)
        self.assertIn("total_visits", stats)
        self.assertIn("daily", stats)

if __name__ == "__main__":
    unittest.main()
