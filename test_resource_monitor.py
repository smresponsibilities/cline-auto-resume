import json
import subprocess
import unittest
from unittest.mock import patch
from resource_monitor import ResourceMonitor, ResourceTrend, parse_sample, sample_windows

def payload(count=24, windows=3, free=1000):
    return json.dumps(dict(chrome_processes=count, chrome_window_processes=windows,
                           chrome_working_set_bytes=2*1024**3 if count else 0,
                           free_ram_kib=free*1024, total_ram_kib=8192*1024))

class ResourceTests(unittest.TestCase):
    def test_counts_not_windows(self):
        s = parse_sample(payload())
        self.assertEqual((s.chrome_processes, s.chrome_window_processes, s.chrome_mib), (24,3,2048))

    def test_private_groups_and_details(self):
        data = json.loads(payload())
        data["top_private"] = [{"name":"node","private_bytes":1024**3}]
        sample = parse_sample(json.dumps(data))
        self.assertEqual(sample.top_private, (("node",1024**3),))
        events = []
        monitor = ResourceMonitor(lambda k,v: events.append((k,v)), sampler=lambda: sample)
        monitor.poll_once()
        detail = next(v for k,v in events if k=="resource_details")
        self.assertIn("node 1024 MiB", detail)
        self.assertIn("not physical RAM", detail)

    def test_invalid_private_group(self):
        data = json.loads(payload())
        data["top_private"] = [{"name":"node","private_bytes":-1}]
        with self.assertRaises(ValueError):
            parse_sample(json.dumps(data))

    def test_no_chrome(self):
        self.assertEqual(parse_sample(payload(0,0)).chrome_processes, 0)
        events = []
        monitor = ResourceMonitor(lambda k,v: events.append((k,v)), sampler=lambda: parse_sample(payload(0,0)))
        monitor.poll_once()
        monitor.poll_once()
        text, low = [v for k,v in events if k=="resources"][-1]
        warn = next(v for k,v in events if k=="resource_warning")
        self.assertTrue(low)
        self.assertIn("check heavy desktop apps", text)
        self.assertNotIn("JobScraper", warn)
        events2 = []
        m2 = ResourceMonitor(lambda k,v: events2.append((k,v)), sampler=lambda: parse_sample(payload()), warning_text="Custom low RAM note")
        m2.poll_once()
        m2.poll_once()
        self.assertEqual(next(v for k,v in events2 if k=="resource_warning"), "Custom low RAM note")

    def test_reject_bad_values(self):
        for raw in ('{}', 'null', 'bad', payload(1,3), payload(free=9000), payload(-1,0)):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                parse_sample(raw)

    def test_warning_requires_two(self):
        t = ResourceTrend()
        self.assertFalse(t.update(parse_sample(payload()))[1])
        self.assertTrue(t.update(parse_sample(payload()))[1])
        self.assertFalse(t.update(parse_sample(payload(free=2000)))[1])

    def test_missing_sample_not_zero(self):
        t = ResourceTrend()
        self.assertIn("unavailable", t.update(None)[0])
        t.update(parse_sample(payload()))
        t.update(None)
        self.assertFalse(t.update(parse_sample(payload()))[1])

    def test_delta_and_recovery(self):
        t = ResourceTrend()
        t.update(parse_sample(payload()))
        self.assertIn("+6 since start", t.update(parse_sample(payload(30)))[0])
        self.assertIn("-4 since start", t.update(parse_sample(payload(20)))[0])

    def test_poll_timeout(self):
        events = []
        def timeout():
            raise subprocess.TimeoutExpired("powershell", 8)
        monitor = ResourceMonitor(lambda k,v: events.append((k,v)), sampler=timeout)
        monitor.poll_once()
        self.assertIn("unavailable", events[0][1][0])

    def test_no_events_after_stop(self):
        events = []
        monitor = ResourceMonitor(lambda k,v: events.append((k,v)), sampler=lambda: parse_sample(payload()))
        monitor.shutdown()
        monitor.poll_once()
        self.assertEqual(events, [])

    def test_deduplicated_warning(self):
        events = []
        monitor = ResourceMonitor(lambda k,v: events.append((k,v)), sampler=lambda: parse_sample(payload()))
        for _ in range(5):
            monitor.poll_once()
        self.assertEqual(sum(k=="resource_warning" for k,v in events),1)

    @patch("resource_monitor.subprocess.run")
    def test_read_only_command(self, run):
        run.return_value.stdout = payload()
        self.assertEqual(sample_windows().chrome_processes,24)
        args, kw = run.call_args
        self.assertEqual(kw["timeout"],8)
        command = args[0][-1].lower()
        for forbidden in ("stop-process","taskkill","terminate","commandline"):
            self.assertNotIn(forbidden,command)

if __name__ == "__main__":
    unittest.main()
