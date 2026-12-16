import unittest
from stream_quality.core import Transcript, Utterance
from stream_quality.metrics import compute_stream_metrics


class MetricEdges(unittest.TestCase):
    def test_delivery_windows(self):
        for start, expected in [(370, 'covered_direct'), (371, 'uncovered'),
                                (59, 'forgiven_cooldown'), (58, 'uncovered')]:
            with self.subTest(start=start):
                rows = [Utterance('s', 1, 300, 310, 'host', 'Pregunta'),
                        Utterance('d', 2, start, start + 1, 'host', 'Abre mi perfil')]
                data = Transcript('demo', 'Demo', 0, 400, '', rows)
                events = {'transcript_id': 'demo', 'setups': [{'id':'s', 'rows':['s']}],
                          'deliveries': [{'id':'d', 'rows':['d'], 'verdict':'Частичный'}]}
                result = compute_stream_metrics(data, events)
                self.assertEqual(result['setup_audit'][0]['status'], expected)
