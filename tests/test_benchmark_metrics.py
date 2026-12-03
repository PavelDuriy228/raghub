import unittest

from scripts.validate_enterprise_bench import score_answer, summarize


class BenchmarkMetricTests(unittest.TestCase):
    def test_answer_scores_ignore_citations_and_count_repeated_tokens(self):
        self.assertEqual(score_answer('Limit 10 MiB [1]', 'limit 10 MiB'),
                         {'exact_match': True, 'token_f1': 1.0})
        self.assertAlmostEqual(score_answer('alpha alpha beta', 'alpha beta')['token_f1'], 0.8)
        self.assertEqual(score_answer('', 'alpha')['token_f1'], 0.0)
        self.assertEqual(score_answer('wrong', 'correct')['token_f1'], 0.0)

    def test_summary_excludes_inapplicable_metrics_without_dropping_zero(self):
        rows = [
            dict(hit_at_k=True, recall_at_k=0.5, reciprocal_rank_at_k=0.5,
                 citation_recall=1.0, exact_match=False, token_f1=0.0, abstained=None),
            dict(hit_at_k=None, recall_at_k=None, reciprocal_rank_at_k=None,
                 citation_recall=None, exact_match=None, token_f1=None, abstained=True),
        ]
        metrics = summarize(rows)
        self.assertEqual(metrics['token_f1'], {'mean': 0.0, 'count': 1})
        self.assertEqual(metrics['recall_at_k'], {'mean': 0.5, 'count': 1})
        self.assertEqual(metrics['abstained'], {'mean': 1.0, 'count': 1})
        self.assertTrue(all(value == {'mean': None, 'count': 0}
                            for value in summarize([]).values()))
