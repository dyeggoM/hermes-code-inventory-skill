"""Batch analyzer tests.

The stub `dotnet` (from test_coordinator) supports `analyze-project`: these tests assert the
coordinator calls it once per sync, applies every emitted file, and falls back to the per-file
path — losing nothing — when the batch fails whole or part-way through its JSONL output.
"""
import glob
import json
import os
import tempfile
import unittest

from test_coordinator import Base, SCRIPT

LOG = None


class BatchAnalyzer(Base):
    def setUp(self):
        super().setUp()
        self.log = os.path.join(self._tmp.name, "invocations.log")
        self.env["FAKE_DOTNET_LOG"] = self.log

    def calls(self):
        with open(self.log) as f:
            return [l.strip() for l in f if l.strip()]

    def manifest_leftovers(self):
        return glob.glob(os.path.join(tempfile.gettempdir(), "cs-manifest-*.txt"))

    def test_batch_runs_once_and_applies_every_file(self):
        self.write("Services/Callee.cs", "class Callee { void Run() {} }")
        self.write("Services/Caller.cs", "class Caller { void Run() { Callee(); } }")
        self.init()
        out = self.sync()
        self.assertEqual(out["analyzer_status"], "ok", out["warnings"])
        self.assertEqual([c for c in self.calls() if c == "analyze-project"], ["analyze-project"],
                         "the coordinator must call analyze-project exactly once")
        self.assertNotIn("analyze-file", self.calls())
        keys = {r[0] for r in self.q("select symbol_key from functions")}
        self.assertIn("M:Stub.Callee.Run()", keys)
        self.assertIn("M:Stub.Caller.Run()", keys)
        edges = self.q("select caller_symbol_key, callee_symbol_key from calls")
        self.assertIn(("M:Stub.Caller.Run()", "M:Stub.Callee.Run()"), edges)
        self.assertEqual(self.q("select semantic_status from file_state where path='Services/Caller.cs'")[0][0], "ok")
        self.assertEqual(self.manifest_leftovers(), [], "the manifest must be deleted even on success")

    def test_batch_failure_falls_back_to_per_file(self):
        self.write("Services/Callee.cs", "class Callee { void Run() {} }")
        self.write("Services/Caller.cs", "class Caller { void Run() { Callee(); } }")
        self.init()
        self.env["FAKE_DOTNET_BATCH_FAIL"] = "1"
        out = self.sync()
        self.assertEqual(out["analyzer_status"], "partial", out["warnings"])
        self.assertTrue(any("falling back to per-file" in w for w in out["warnings"]),
                        "the batch failure must be reported even though the fallback recovered")
        self.assertIn("analyze-file", self.calls(), "a failed batch must fall back to per-file analysis")
        keys = {r[0] for r in self.q("select symbol_key from functions")}
        self.assertIn("M:Stub.Callee.Run()", keys)
        self.assertIn("M:Stub.Caller.Run()", keys)
        self.assertEqual(self.manifest_leftovers(), [], "the manifest must be deleted even on failure")

    def test_partial_batch_keeps_emitted_files_and_recovers_the_rest(self):
        self.write("Services/Callee.cs", "class Callee { void Run() {} }")
        self.write("Services/Caller.cs", "class Caller { void Run() { Callee(); } }")
        self.init()
        self.env["FAKE_DOTNET_BATCH_PARTIAL"] = "1"
        out = self.sync()
        keys = {r[0] for r in self.q("select symbol_key from functions")}
        self.assertEqual(keys, {"M:Stub.Callee.Run()", "M:Stub.Caller.Run()"},
                         "emitted entries must be kept and missing ones re-analyzed per file")
        self.assertEqual(self.q("select count(*) from calls")[0][0], 1)
        self.assertTrue(any("falling back to per-file" in w for w in out["warnings"]),
                        "the partial batch failure must be reported")
        self.assertEqual(self.manifest_leftovers(), [])

    def test_garbage_batch_output_fails_the_chunk(self):
        self.write("A.cs", "class A { void Run() {} }")
        self.init()
        self.env["FAKE_DOTNET_BATCH_GARBAGE"] = "1"
        out = self.sync()
        self.assertTrue(any("invalid analyzer JSONL" in w for w in out["warnings"]))
        self.assertEqual(len(self.q("select * from functions")), 1,
                         "garbage output must fall back to the per-file path, not lose the file")

    def test_batch_size_one_chunks_per_file(self):
        self.write("A.cs", "class A { void Run() {} }")
        self.write("B.cs", "class B { void Run() {} }")
        self.init()
        self.env["CODE_INVENTORY_ANALYZER_BATCH"] = "1"
        out = self.sync()
        self.assertEqual(out["analyzer_status"], "ok", out["warnings"])
        self.assertEqual([c for c in self.calls() if c == "analyze-project"].count("analyze-project"), 2,
                         "each chunk of one file is its own analyze-project call")
        self.assertNotIn("analyze-file", self.calls())
        self.assertEqual(len(self.q("select * from functions")), 2)


if __name__ == "__main__":
    unittest.main()
