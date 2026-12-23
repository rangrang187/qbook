import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from transport_analysis import clusters, tail_indices, validate


class TransportTest(unittest.TestCase):
    def test_overlapping_calls(self):
        # 两个进程可以在对方调用尚未结束时继续执行。
        validate(np.array([[5, 10], [11, 20]]), np.array([8, 25]), np.array([1, 12]))

    def test_bad_stamps(self):
        send = np.array([[5, 10], [11, 20]])
        for recv, entry in [([4, 25], None), ([8, 25], [1, 7]),
                            ([8, 25], [1, 26]), ([8, 25], [1]), ([8], None)]:
            with self.assertRaises(ValueError):
                validate(send, np.array(recv), None if entry is None else np.array(entry))

    def test_segments(self):
        self.assertEqual(clusters(np.array([100001, 150000, 100000, 100001])).tolist(),
                         [[0, 2], [3, 4]])
        self.assertEqual(clusters(np.array([100000])).shape, (0, 2))

    def test_tail_tie(self):
        x = np.zeros(2000)
        x[[0, 9, 80]] = [3, 3, 8]
        self.assertEqual(tail_indices(x).tolist(), [0, 80])
