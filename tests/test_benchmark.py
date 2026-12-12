import unittest

from benchmarks.report import compare


class ThresholdTest(unittest.TestCase):
    def setUp(self):
        self.cell = dict(workload="short", concurrency=8, requests=48, timing_complete=True,
                         output_tokens_per_second=71, ttft_p95_ms=1780, tpot_p95_ms=35, e2e_p95_ms=2350,
                         quality_goodput=3.67, success_rate=1, quality_rate=1, slo_attainment=.95)
        self.target = dict(workload="short", concurrency=8, output_tokens_per_second_min=71,
                           ttft_p95_ms_max=1780, tpot_p95_ms_max=35, e2e_p95_ms_max=2350,
                           quality_goodput_min=3.67, success_rate_min=.99, quality_rate_min=.99, slo_attainment_min=.95)
        self.config = dict(status="calibrated", calibration={"independent_confirmation": {"passed": True}},
                           targets=[self.target])

    def test_missing_threshold_and_unconfirmed_version_remain_pending(self):
        self.assertIsNone(compare(self.cell, {**self.config, "targets": None}))
        self.assertIsNone(compare(self.cell, {**self.config, "status": "uncalibrated"}))
        self.assertIsNone(compare(self.cell, {**self.config, "calibration": {}}))
        self.target["quality_goodput_min"] = None
        self.assertIsNone(compare(self.cell, self.config))

    def test_all_eight_bounds_and_complete_timing_required(self):
        result = compare(self.cell, self.config)
        self.assertEqual(len(result["metrics"]), 8)
        self.assertTrue(result["all_met"])
        self.assertFalse(compare({**self.cell, "quality_rate": 47/48}, self.config)["all_met"])
        self.assertFalse(compare({**self.cell, "tpot_p95_ms": None}, self.config)["all_met"])
        self.assertFalse(compare({**self.cell, "timing_complete": False}, self.config)["all_met"])
        self.assertIsNone(compare({**self.cell, "requests": 47}, self.config))
