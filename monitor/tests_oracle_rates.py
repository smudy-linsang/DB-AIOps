from django.test import SimpleTestCase, tag

from monitor.oracle_rates import oracle_rates


@tag('unit')
class OracleRateTests(SimpleTestCase):
    def setUp(self):
        self.before = {
            'scope': [1, 2, '3', 'boot'], 'sampled_at': '2026-11-30T00:00:00',
            'execute count': 50, 'user calls': 500, 'user commits': 70, 'user rollbacks': 3,
        }
        self.after = self.before | {
            'sampled_at': '2026-11-30T00:00:12.500000', 'execute count': 75,
            'user calls': 525, 'user commits': 82, 'user rollbacks': 6,
        }

    def test_uses_real_elapsed_time_and_distinct_counters(self):
        self.after['user calls'] = 550
        self.assertEqual(oracle_rates(self.before, self.after, 30), {
            'qps': 2.0, 'oracle_user_calls_per_sec': 4.0, 'tps': 1.2,
        })

    def test_skips_switch_restart_stale_and_reversed_samples(self):
        for change in ({'scope': [1, 2, '3', 'new boot']},
                       {'scope': [1, 4, '3', 'boot']},
                       {'sampled_at': '2026-11-30T00:00:45'},
                       {'sampled_at': '2026-11-29T23:59:59'}):
            self.assertEqual(oracle_rates(self.before, self.after | change, 30), {})

    def test_missing_counter_or_reset_is_absent_and_real_zero_is_retained(self):
        sample = self.after | {'user calls': 500, 'user rollbacks': 1, 'execute count': None}
        self.assertEqual(oracle_rates(self.before, sample, 30), {'oracle_user_calls_per_sec': 0.0})
