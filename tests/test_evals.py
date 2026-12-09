import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from evals import SUITE_ADVERSARIAL, SUITE_CORE, SUITE_EDGE, run_evals


class TestEvalsSuite(unittest.TestCase):
    def test_all_evals_pass_offline(self) -> None:
        report = run_evals()

        self.assertGreaterEqual(report["total"], 18)
        self.assertEqual(report["passed"], report["total"])
        self.assertEqual(
            report["failed"],
            0,
            msg=f"Failed evals: {[r for r in report['results'] if not r['passed']]}",
        )

        suites_seen = {r["suite"] for r in report["results"]}
        self.assertEqual(suites_seen, {SUITE_CORE, SUITE_EDGE, SUITE_ADVERSARIAL})


if __name__ == "__main__":
    unittest.main()
