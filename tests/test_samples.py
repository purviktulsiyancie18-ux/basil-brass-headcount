"""Every file in samples/ runs end to end and matches samples/cases.json."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import llm  # noqa: E402
from evals import system  # noqa: E402

_prev = None


def setUpModule():  # system tests check the pipeline, not the model; reader quality lives in evals/
    global _prev
    _prev = llm.set_enabled(False)


def tearDownModule():
    llm.set_enabled(_prev)


class Samples(unittest.TestCase):
    def test_every_sample(self):
        for case in system.cases():
            with self.subTest(case=case["id"]):
                r = system.run_case(case)
                bad = [f"{c['check']}: {c['detail']}" for c in r["checks"] if not c["ok"]]
                self.assertEqual(bad, [], f"{case['id']} {case['title']}")


if __name__ == "__main__":
    unittest.main()
