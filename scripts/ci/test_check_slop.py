"""check_slop's refusals on the lines a lane adds, without git."""

import importlib.util
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("check_slop", Path(__file__).with_name("check_slop.py"))
C = importlib.util.module_from_spec(spec)
spec.loader.exec_module(C)


def kinds(source, rows=None, js=False):
	rows = set(range(1, source.count("\n") + 2)) if rows is None else rows
	hits = C.check_js(source, rows) if js else C.check_python("x.py", source, rows)
	return [k for _r, k in hits]


PYTHON = [
	("x = 1  # set after the 2026-11-27 incident\n", ["history"]),
	("# Marco wants this green\nx = 1\n", ["history"]),
	("# keep the order: Meta rejects a reply before its template\nx = 1\n", []),
	("# ------------------------------------------------------------ #\nx = 1\n", ["banner"]),
	('def f():\n\t"""What f is for.\n\n\tA story about f.\n\t"""\n', ["docstring"]),
	('def f():\n\t"""What f is for."""\n', []),
	('"""Usage.\n\nLong help.\n"""\nimport sys\nprint(__doc__)\n', []),
	("try:\n\tx()\nexcept Exception:\n\tpass\n", ["swallow"]),
	("try:\n\tx()\nexcept KeyError: pass\n", ["swallow"]),
	("try:\n\tx()\nexcept Exception:\n\tlog()\n", []),
	("x = 1  # slop: ok the SAT rule of 2026-01-01 names this date\n", []),
	("ts = 1  # `2026-09-12T23:18:45.820Z` form\n", []),
	("t = 1  # a civil time, «2026-10-20 16:20:00»\n", []),
	("# the row reads `creation = 2026-08-29\n# 12:17:52` while the next is earlier\nx = 1\n", []),
	("# why the order matters,\n# set after the 2026-11-27 incident\nx = 1\n", ["history"]),
]

JS = [
	("// see lane decidir-puerta\nconst a = 1\n", ["history"]),
	("// ── the gesture ──────────\nconst a = 1\n", ["banner"]),
	("// a service worker has no CSRF token\nconst a = 1\n", []),
	("const a = 1 // 2026-11-02\n", []),
	("/**\n * reads `2026-08-29\n * 12:17` as a time\n */\nconst a = 1\n", []),
]

MARKDOWN = [
	("docs/PLAN.md", True),
	("PLAN.md", True),
	(".audit/readers.md", True),
	("coordination/inquiries/STATUS.md", True),
	("README.md", False),
	("CHANGELOG.md", False),
	("doco/docoutils/assistant/playbooks/ronda.md", False),
	(".github/pull_request_template.md", False),
]


class TestCheckSlop(unittest.TestCase):
	def test_python(self):
		for source, expected in PYTHON:
			with self.subTest(source=source):
				self.assertEqual(kinds(source), expected)

	def test_only_what_the_lane_adds_counts(self):
		self.assertEqual(kinds("# set after the 2026-11-27 incident\nx = 1\n", rows={2}), [])
		self.assertEqual(
			kinds("# why the order matters,\n# set after the 2026-11-27 incident\nx = 1\n", rows={1}), []
		)

	def test_js(self):
		for source, expected in JS:
			with self.subTest(source=source):
				self.assertEqual(kinds(source, js=True), expected)

	def test_new_markdown(self):
		for path, refused in MARKDOWN:
			with self.subTest(path=path):
				self.assertIs(C.new_markdown(path), refused)

	def test_devflow_base_wins(self):
		saved = C.os.environ.get("DEVFLOW_CI_BASE")
		C.os.environ["DEVFLOW_CI_BASE"] = "abc123"
		try:
			self.assertEqual(C.default_base(), "abc123")
		finally:
			if saved is None:
				del C.os.environ["DEVFLOW_CI_BASE"]
			else:
				C.os.environ["DEVFLOW_CI_BASE"] = saved


if __name__ == "__main__":
	unittest.main()
