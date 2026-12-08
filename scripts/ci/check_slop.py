"""Refuse the slop a lane adds against <base> (MESSAGES says what and what to do instead)."""

import ast
import io
import os
import re
import subprocess
import sys
import tokenize
from pathlib import Path

HISTORY = re.compile(
	r"""(
	\b(19|20)\d\d[-/.](0?[1-9]|1[0-2])\b
	| \b(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\b(?!\s*[%x\u00d7])
	| \blanes?\s+[a-z0-9]+(-[a-z0-9]+)+\b
	| \((lane|wave|ola|spec|audit|ticket|issue)\b
	| \b(wave|ola)\s+\d+\b
	| \bspec\s+\d+(\.\d+)?\b
	| \b(incident|post-?mortem|regression\s+of|bug\s+report)\b
	)""",
	re.X | re.I,
)
NAMES = re.compile(r"\b(Marco|Olga|Andr[eé]s)\b")
BANNER = re.compile(r"^\s*(#|//|/?\*+)\s*([-=─━*#~_]{3,}.*|.*[-=─━]{3,})\s*(\*/)?\s*$")
SWALLOW = re.compile(r"^\s*except\b[^:]*:\s*(pass)?\s*$")
KEPT_MD = {"readme.md", "agents.md", "changelog.md", "architecture.md", "claude.md", "security.md"}
OK = "slop: ok"

MESSAGES = {
	"history": "history in a comment: the code and git log say what changed and when; keep only why the code "
	"is this way, or drop the comment",
	"docstring": "a docstring is one line: what this is for. Put a why the code cannot say in a comment by the line "
	"it explains; the rest belongs in the code or nowhere",
	"banner": "a section banner: let the names of the functions say what follows, or split the module",
	"markdown": "a new .md file: plans, reports and specs go in the planning repo or the PR, not here; a doc the "
	"code reads at run time lives beside that code",
	"swallow": "an exception swallowed with pass hides the failure: let it raise, or handle it (frappe.log_error "
	"with what failed, a fallback the caller can see)",
}


def git(*args):
	return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


def added_lines(base):
	"""{path: set of added line numbers} and the files the lane adds."""
	out, path, new_files = {}, None, set()
	for line in git("diff", "--unified=0", "--diff-filter=AM", f"{base}...HEAD").splitlines():
		if line.startswith("+++ "):
			path = line[6:] if line.startswith("+++ b/") else None
			if path:
				out.setdefault(path, set())
		elif line.startswith("@@") and path:
			m = re.search(r"\+(\d+)(?:,(\d+))?", line)
			start, count = int(m.group(1)), int(m.group(2) or 1)
			out[path].update(range(start, start + count))
	for name in git("diff", "--name-only", "--diff-filter=A", f"{base}...HEAD").splitlines():
		new_files.add(name)
	return out, new_files


def _marked(text):
	text = re.sub(r"`[^`]*`|«[^»]*»", "", text)  # an example in backticks or «quotes» is not history
	return bool(NAMES.search(text) or HISTORY.search(text))


def _history_rows(block):
	"""Rows of a comment block [(row, text)] that carry history, read as one text: an example in
	backticks or «quotes» may wrap across lines."""
	joined, starts = "", []
	for row, text in block:
		starts.append((len(joined), row))
		joined += text + " "
	masked = re.sub(r"`[^`]*`|«[^»]*»", lambda m: " " * len(m.group(0)), joined)
	rows = set()
	for m in [*NAMES.finditer(masked), *HISTORY.finditer(masked)]:
		rows.add(max(row for start, row in starts if start <= m.start()))
	return rows


def _blocks(items):
	"""Consecutive rows into blocks: [(row, text), ...] -> [[(row, text), ...], ...]."""
	out = []
	for row, text in items:
		if out and out[-1][-1][0] == row - 1:
			out[-1].append((row, text))
		else:
			out.append([(row, text)])
	return out


def check_python(path, source, rows):
	found = []
	lines = source.splitlines()
	try:
		tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
	except (tokenize.TokenError, IndentationError, SyntaxError):
		tokens = []
	standalone, trailing = [], []
	for tok in tokens:
		if tok.type != tokenize.COMMENT or OK in tok.string:
			continue
		alone = not lines[tok.start[0] - 1][: tok.start[1]].strip()
		(standalone if alone else trailing).append((tok.start[0], tok.string.lstrip("#").strip()))
		if tok.start[0] in rows and alone and BANNER.match(tok.string):
			found.append((tok.start[0], "banner"))
	history = set()
	for block in [*_blocks(standalone), *([t] for t in trailing)]:
		history |= _history_rows(block) & rows
	found += [(r, "history") for r in sorted(history) if (r, "banner") not in found]
	try:
		tree = ast.parse(source)
	except SyntaxError:
		return found
	reads_doc = "__doc__" in source or "getdoc(" in source
	for node in ast.walk(tree):
		body = getattr(node, "body", None)
		if not isinstance(body, list) or not body or not isinstance(body[0], ast.Expr):
			continue
		value = body[0].value
		if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
			continue
		span = set(range(value.lineno, (value.end_lineno or value.lineno) + 1))
		if not span & rows or any(OK in lines[r - 1] for r in span if r <= len(lines)):
			continue
		if _marked(value.value):
			found.append((value.lineno, "history"))
		elif not reads_doc and "\n" in value.value.strip() and re.search(r"\n\s*\n", value.value.strip()):
			found.append((value.lineno, "docstring"))
	for r in sorted(rows):
		if r <= len(lines) and SWALLOW.match(lines[r - 1]) and OK not in lines[r - 1]:
			nxt = lines[r - 1].split(":", 1)[1].strip() or (lines[r].strip() if r < len(lines) else "")
			if nxt == "pass":
				found.append((r, "swallow"))
	return found


def check_js(source, rows):
	found, comments = [], []
	for r, line in enumerate(source.splitlines(), 1):
		s = line.strip()
		if OK in line or not s.startswith(("//", "/*", "*")):
			continue
		comments.append((r, re.sub(r"^(//+|/\*+|\*+(?!/))\s?|\s*\*/$", "", s)))
		if r in rows and BANNER.match(s):
			found.append((r, "banner"))
	history = set()
	for block in _blocks(comments):
		history |= _history_rows(block) & rows
	found += [(r, "history") for r in sorted(history) if (r, "banner") not in found]
	return sorted(found)


def restored(base, path):
	"""The doc existed before and was deleted: bringing it back is no new doc."""
	r = subprocess.run(["git", "log", "-1", "--format=%H", "--diff-filter=D", base, "--", path], capture_output=True, text=True)
	return bool(r.stdout.strip())


def new_markdown(path):
	parts = path.split("/")
	name = parts[-1].lower()
	if not name.endswith(".md"):
		return False
	if len(parts) == 1:
		return name not in KEPT_MD and not name.startswith("license")
	return (
		parts[0] == "coordination"
		or "docs" in parts[:-1]
		or any(p.startswith(".") and p != ".github" for p in parts[:-1])
	)


def default_base():
	if os.environ.get("DEVFLOW_CI_BASE"):
		return os.environ["DEVFLOW_CI_BASE"]
	for ref in ("origin/develop", "origin/master", "origin/main"):
		if subprocess.run(["git", "rev-parse", "-q", "--verify", ref], capture_output=True).returncode == 0:
			return ref
	return None


def main():
	base = sys.argv[1] if len(sys.argv) > 1 else default_base()
	if base is None:
		print("slop: no mainline ref to compare with (a shallow checkout); nothing checked")
		return 0
	added, new_files = added_lines(base)
	problems = []
	for path in sorted(new_files):
		if new_markdown(path) and not restored(base, path):
			problems.append((path, 1, "markdown"))
	for path, rows in sorted(added.items()):
		if not rows:
			continue
		try:
			source = Path(path).read_text(encoding="utf-8")
		except (OSError, UnicodeDecodeError):
			continue
		if path.endswith(".py"):
			hits = check_python(path, source, rows)
		elif path.endswith((".js", ".mjs", ".ts", ".vue")) and "/dist/" not in path and "/lib/" not in path:
			hits = check_js(source, rows)
		else:
			continue
		problems += [(path, r, k) for r, k in hits]
	if not problems:
		print("slop: clean")
		return 0
	for path, row, kind in problems:
		print(f"{path}:{row}: {kind}: {MESSAGES[kind]}")
	print(f"slop: {len(problems)} finding(s); a line that must keep one says why on it: «{OK} <reason>»")
	return 1


if __name__ == "__main__":
	sys.exit(main())
