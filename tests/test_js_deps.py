"""JS analyzer dependency preflight tests.

The skill's JS analyzer needs `@babel/parser` in `analyzers/js/node_modules`. These tests run a
copy of the coordinator from a temporary skill tree, shadow `node` with a stub that emits
analyzer JSON and shadow `npm` with a stub that creates the dependency marker, so the preflight
is deterministic even when the real node_modules is installed.
"""
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
SCRIPT = SKILL / "scripts" / "inventory.py"
JS_DIR = SKILL / "analyzers" / "js"

FAKE_NODE = textwrap.dedent('''\
    #!{python}
    import json, os, sys
    args = sys.argv[1:]
    log = os.environ.get("FAKE_NODE_LOG")
    if log:
        with open(log, "a") as f:
            f.write(" ".join(args) + "\\n")
    root = args[args.index("--root") + 1]
    files = []
    for base, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in (".git", ".code-inventory", "node_modules")]
        for name in names:
            if not name.endswith((".js", ".jsx", ".ts", ".tsx", ".vue", ".mjs", ".cjs")):
                continue
            rel = os.path.relpath(os.path.join(base, name), root).replace(os.sep, "/")
            stem = os.path.splitext(os.path.basename(rel))[0]
            files.append({{"path": rel,
                          "declarations": [{{"kind": "function", "name": "Run",
                                            "symbol_key": "js:" + stem + ":Run",
                                            "parent_symbol_key": None,
                                            "signature": "function Run()", "line": 1}}],
                          "calls": [], "diagnostics": []}})
    print(json.dumps({{"files": files}}))
''')

FAKE_NPM = textwrap.dedent('''\
    #!{python}
    import os, sys
    args = sys.argv[1:]
    log = os.environ.get("FAKE_NPM_LOG")
    if log:
        with open(log, "a") as f:
            f.write(" ".join(args) + "\\n")
    if os.environ.get("FAKE_NPM_FAIL"):
        sys.stderr.write("stub npm cannot reach registry\\n")
        sys.exit(1)
    prefix = args[args.index("--prefix") + 1]
    parser = os.path.join(prefix, "node_modules", "@babel", "parser")
    os.makedirs(parser, exist_ok=True)
    with open(os.path.join(parser, "package.json"), "w") as f:
        f.write('{{"name": "@babel/parser", "version": "0.0.0"}}\\n')
''')


class JsDepsPreflight(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.skill = self.tmp / "skill"
        scripts = self.skill / "scripts"
        scripts.mkdir(parents=True)
        source = SCRIPT.read_text()
        (scripts / "inventory.py").write_text(source)
        js = self.skill / "analyzers" / "js"
        js.mkdir(parents=True)
        for name in ("analyze.js", "package.json", "package-lock.json"):
            src = JS_DIR / name
            if src.exists():
                (js / name).write_text(src.read_text())
        self.root = self.tmp / "proj"
        (self.root / "src").mkdir(parents=True)
        (self.root / "src" / "a.ts").write_text("export function Run() { return 1; }\n")
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.log = self.tmp / "npm.log"
        self.node_log = self.tmp / "node.log"
        self.write_tool("node", FAKE_NODE)
        self.env = dict(os.environ, PATH=str(self.bin), HOME=str(self.home),
                        FAKE_NPM_LOG=str(self.log), FAKE_NODE_LOG=str(self.node_log))
        self.env.pop("DOTNET_ROOT", None)
        self.cli("init")

    def tearDown(self):
        self._tmp.cleanup()

    def write_tool(self, name, source):
        p = self.bin / name
        p.write_text(source.format(python=sys.executable))
        p.chmod(0o755)

    def cli(self, *args, expect=0):
        p = subprocess.run([sys.executable, str(self.skill / "scripts" / "inventory.py"),
                            *args, "--root", str(self.root)],
                           capture_output=True, text=True, env=self.env)
        self.assertEqual(p.returncode, expect, p.stderr)
        return p

    def sync(self):
        return json.loads(self.cli("sync", "--lang", "js").stdout)

    def statuses(self):
        import sqlite3
        con = sqlite3.connect(self.root / ".code-inventory" / "inventory.sqlite3")
        try:
            return dict(con.execute("select path, semantic_status from file_state"))
        finally:
            con.close()

    def npm_calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_fake_npm_installs_once_then_indexes(self):
        self.write_tool("npm", FAKE_NPM)
        out = self.sync()
        self.assertEqual(out["analyzer_status"], "ok", out["warnings"])
        self.assertEqual(len(self.npm_calls()), 1, self.npm_calls())
        self.assertIn("ci", self.npm_calls()[0])
        self.assertIn("--prefix", self.npm_calls()[0])
        self.assertTrue(any("installed" in w and "@babel/parser" in w
                            for w in out["warnings"]), out["warnings"])
        self.assertEqual(self.statuses(), {"src/a.ts": "ok"})
        self.assertTrue(self.node_log.exists())

    def test_missing_npm_marks_files_unavailable_with_actionable_warning(self):
        out = self.sync()
        self.assertEqual(out["analyzer_status"], "unavailable", out["warnings"])
        self.assertEqual(self.statuses(), {"src/a.ts": "unavailable"})
        self.assertTrue(any("@babel/parser" in w and "npm ci" in w
                            for w in out["warnings"]), out["warnings"])
        self.assertFalse(self.node_log.exists(), "analyzer must not run without dependencies")

    def test_existing_node_modules_skips_npm(self):
        self.write_tool("npm", FAKE_NPM)
        parser = self.skill / "analyzers" / "js" / "node_modules" / "@babel" / "parser"
        parser.mkdir(parents=True)
        (parser / "package.json").write_text('{"name": "@babel/parser"}\n')
        out = self.sync()
        self.assertEqual(out["analyzer_status"], "ok", out["warnings"])
        self.assertEqual(self.npm_calls(), [], "npm must not be called when dependencies exist")
        self.assertFalse(any("installed" in w for w in out["warnings"]), out["warnings"])
        self.assertEqual(self.statuses(), {"src/a.ts": "ok"})

    def test_failed_npm_install_marks_files_unavailable(self):
        self.write_tool("npm", FAKE_NPM)
        self.env["FAKE_NPM_FAIL"] = "1"
        out = self.sync()
        self.assertEqual(out["analyzer_status"], "unavailable", out["warnings"])
        self.assertEqual(self.statuses(), {"src/a.ts": "unavailable"})
        self.assertTrue(any("npm ci" in w and "install failed" in w for w in out["warnings"]),
                        out["warnings"])
        self.assertEqual(len(self.npm_calls()), 1, "a failed install must not be retried in the same sync")


if __name__ == "__main__":
    unittest.main()
