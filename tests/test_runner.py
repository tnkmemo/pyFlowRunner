"""Acceptance tests for the Runner CLI and its on-disk results."""
import errno
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from pyflowrunner import runner

READ_CONTEXT = """
import json, os, sys
from pathlib import Path
context_path = Path(sys.argv[1])
assert context_path.is_absolute() and context_path.parent == Path.cwd()
assert not sys.stdin.read()
context = json.loads(context_path.read_text())
output = Path(next(iter(context['outputs'].values())))
assert output.is_absolute()
"""
WRITE = READ_CONTEXT + "output.write_text('generated'); print('command output')"


def task(tid, output, inputs=(), **fields):
    return {"id": tid, "inputs": list(inputs), "outputs": [output], **fields}


def artifact(aid, **fields):
    return {"id": aid, "link": aid, **fields}


class RunnerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "config").mkdir()
        self.project = self.root / "config" / "project.json"

    def executable_script(self, code=WRITE):
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.project.parent,
            prefix="test command ", suffix=".py", delete=False,
        ) as script:
            script.write(f"#!{sys.executable}\n")
            script.write("import os, sys\n")
            script.write("assert len(sys.argv) == 2\n")
            script.write("assert sys.argv[1] == os.environ['RUNNER_CONTEXT']\n")
            script.write(code + "\n")
        path = Path(script.name)
        path.chmod(0o755)
        return f"./{path.name}"

    def write(self, tasks, artifacts, dependencies=(), **fields):
        self.project.write_text(json.dumps(dict(
            tasks=tasks, artifacts=artifacts, dependencies=list(dependencies), **fields
        )), encoding="utf-8")

    def cli(self, *args):
        return ["pyflowrunner", *args, str(self.project.relative_to(self.root))]

    def invoke(self, action, *options):
        command = self.cli(action) + list(options)
        return subprocess.run(command, cwd=self.root, capture_output=True, text=True, timeout=15)

    def run_project(self, code, *options):
        proc = self.invoke("run", *options)
        self.assertEqual(proc.returncode, code, proc.stderr)
        self.directory = Path(proc.stdout.strip())
        self.assertTrue(self.directory.is_absolute())
        self.assertRegex(self.directory.name, r"^\d{8}_\d{6}_[0-9a-f]{8}$")
        self.summary = self.read("summary.json")
        self.assertEqual(self.summary["exit_code"], code)
        self.assertEqual(self.summary["status"], ("pass", "fail", "error")[code])
        return proc

    def read(self, relative):
        return json.loads((self.directory / relative).read_text(encoding="utf-8"))

    def result(self, tid):
        return self.read(f"tasks/{tid}/result.json")

    def test_validation_collects_errors_and_has_no_side_effects(self):
        self.write(
            [
                task("bad/id", "a", ["a", "a", "unknown"], command={"exec": "", "args": [5]}),
                dict(task("T", "a"), outputs=[]),
                dict(task("U", "a"), outputs=["a", "b"]),
                task("P", "a", command=self.executable_script()),
                task("Q", "a"),
                task("Q", "b"),
            ],
            [artifact("a", source="missing"), artifact("b", type=True, checker={"exec": "legacy"}),
             {"id": "c", "link": "../.."}],
            [{"from": "P", "to": "P"}, {"from": "unknown", "to": "U"},
             {"from": "P", "to": "Q"}, {"from": "Q", "to": "P"}],
            project_name=9,
        )
        for action in ("validate", "run"):
            proc = self.invoke(action)
            self.assertEqual(proc.returncode, 2)
            for message in ("project_name", "tasks[0].id", "Duplicate input", "unknown",
                            "also be an input", "exactly one output", "multiple producers",
                            "cannot have a source", "requires a source", "Duplicate Task ID",
                            "depend on itself", "cycle", "safe basename", "artifacts[1].type",
                            "tasks[0].command", "artifacts[1].checker"):
                self.assertIn(message, proc.stderr)
        self.assertFalse((self.root / "runs").exists())

    def test_static_validation_does_not_touch_paths_or_programs(self):
        self.write([task("same", "same", ["input"], command="/missing", status=99)],
                   [artifact("input", source="missing", name=False), artifact("same")])
        self.assertEqual(self.invoke("validate").returncode, 0)
        self.assertFalse((self.root / "runs").exists())

    def test_topological_order_copy_context_and_checker_reuse(self):
        (self.root / "source.txt").write_text("source")
        (self.root / "tree").mkdir()
        (self.root / "tree" / "data").write_text("nested")
        checker = self.executable_script(READ_CONTEXT + """
assert context == {'task_id': None, 'inputs': {}, 'outputs': {'source': str(output)}}
assert output.read_text() == 'source'
print('external report')
""")
        consumer = self.executable_script(READ_CONTEXT + """
assert os.environ['RUNNER_TEST_PARENT'] == 'inherited'
assert Path(context['inputs']['source']).name == 'source.txt'
assert Path(context['inputs']['source']).read_text() == 'source'
assert (Path(context['inputs']['tree']) / 'data').read_text() == 'nested'
output.write_text('generated')
""")
        task_checker = self.executable_script(READ_CONTEXT + """
assert context['task_id'] == 'first'
assert output.read_text() == 'generated'
print('task report')
""")
        self.write(
            [task("first", "a", ["source", "tree"], command=consumer),
             task("manual", "source"), task("second", "b", ["source", "tree"], command=consumer),
             task("last", "c", command=self.executable_script())],
            [artifact("source", link=r"C:\Project\source.txt", source="source.txt", checker=checker),
             artifact("tree", type="directory", source="tree"),
             artifact("a", checker=task_checker), artifact("b"), artifact("c")],
            [{"from": "manual", "to": "first"}] * 2,
        )
        with patch.dict(os.environ, {"RUNNER_TEST_PARENT": "inherited"}):
            proc = self.run_project(0, "--runs-dir", "results")
            original = self.directory
            self.run_project(0, "--runs-dir", "results")
        self.assertNotEqual(original, self.directory)
        self.assertEqual(self.directory.parent, self.root / "results")
        self.assertEqual([t["task_id"] for t in self.summary["tasks"]], ["manual", "first", "second", "last"])
        self.assertEqual(len(proc.stderr.splitlines()), 4)
        self.assertEqual(self.result("manual")["reason"], "checker_passed")
        self.assertIsNone(self.result("manual")["checker_exit_code"])
        self.assertEqual(self.result("first")["checker_exit_code"], 0)
        self.assertEqual((self.directory / "checks/source/checker.report.txt").read_text(), "external report\n")
        self.assertEqual((self.directory / "tasks/first/checker.report.txt").read_text(), "task report\n")
        self.assertEqual(len(list(self.directory.glob("*/**/checker.report.txt"))), 2)

    def test_status_and_skip_causes(self):
        (self.root / "present").touch()
        self.write(
            [task("blocked", "out", ["missing", "one", "two"], command=self.executable_script()),
             task("producer1", "one", command=self.executable_script()),
             task("producer2", "two"), task("independent", "done", command=self.executable_script()),
             task("missing_only", "out2", ["missing"], command=self.executable_script())],
            [artifact("missing", source="does-not-exist", type="directory"),
             artifact("unused", source="present", checker=self.executable_script("raise SystemExit(1)")),
             artifact("one", checker=self.executable_script("raise SystemExit(1)")),
             *[artifact(aid) for aid in ("two", "out", "done", "out2")]],
            [{"from": "producer2", "to": "blocked"}],
        )
        self.run_project(1)
        self.assertEqual([t["task_id"] for t in self.summary["tasks"]],
                         ["producer1", "producer2", "blocked", "independent", "missing_only"])
        blocked = self.result("blocked")
        self.assertEqual(blocked["blocked_by_tasks"], ["producer1", "producer2"])
        self.assertEqual(blocked["blocked_by_artifacts"], ["missing", "one", "two"])
        self.assertEqual(blocked["reason"], "dependency_not_passed")
        self.assertTrue(all(value is None for value in blocked["logs"].values()))
        self.assertEqual(self.result("producer2")["reason"], "artifact_missing")
        self.assertEqual(self.result("missing_only")["reason"], "input_artifact_not_passed")
        self.assertEqual(self.result("independent")["status"], "pass")
        self.assertEqual(self.read("checks/missing/result.json")["reason"], "source_missing")

    def test_unused_source_controls_exit_code(self):
        (self.root / "file").touch()
        for kind, code in (("file", 1), ("directory", 2)):
            with self.subTest(kind=kind):
                self.write([task("ok", "out", command=self.executable_script())],
                           [artifact("out"), artifact("unused", type=kind, source="file",
                                                     checker=self.executable_script("raise SystemExit(1)"))])
                self.run_project(code)
                self.assertEqual(self.result("ok")["status"], "pass")
                expected = "checker_failed" if code == 1 else "artifact_type_mismatch"
                self.assertEqual(self.read("checks/unused/result.json")["reason"], expected)

    def test_copy_io_failure(self):
        (self.root / "file").touch()
        self.write([task("manual", "out")], [artifact("out", source=str(self.root / "file"))])
        with patch.object(runner.shutil, "copy2", side_effect=PermissionError(errno.EACCES, "denied")):
            with patch("sys.stdout", new_callable=io.StringIO) as stdout, redirect_stderr(io.StringIO()):
                self.assertEqual(runner.main(["run", str(self.project), "--runs-dir", str(self.root / "runs")]), 2)
        self.directory = Path(stdout.getvalue().strip())
        self.assertEqual(self.read("checks/out/result.json")["reason"], "copy_failed")
        self.assertEqual(self.result("manual")["reason"], "copy_failed")

    def test_bash_command_appends_context_after_configured_arguments(self):
        script = self.project.parent / "run script.sh"
        script.write_text(
            '#!/usr/bin/env bash\n'
            'set -euo pipefail\n'
            '[[ $# == 3 && $1 == "two words" && -z $2 && $3 == "$RUNNER_CONTEXT" ]]\n'
            'output=$(python3 -c \'import json, sys; print(json.load(sys.stdin)["outputs"]["out"])\' < "$3")\n'
            'printf "%s\\n" "$1" > "$output"\n',
            encoding="utf-8",
        )
        self.write([task("T", "out", command="""bash "run script.sh" "two words" ''""")],
                   [artifact("out")])
        self.run_project(0)

    def test_command_and_checker_errors(self):
        cases = [
            (self.executable_script("raise SystemExit(3)"), self.executable_script(), "file", "command_failed", 3, None),
            ("/missing", self.executable_script(), "file", "command_failed", None, None),
            (self.executable_script("pass"), self.executable_script(), "file", "artifact_missing", 0, None),
            (self.executable_script(), self.executable_script(), "directory", "artifact_type_mismatch", 0, None),
            (self.executable_script(), self.executable_script("raise SystemExit(2)"), "file", "checker_error", 0, 2),
            (self.executable_script(), "/missing", "file", "checker_error", 0, None),
        ]
        tasks, artifacts = [], []
        for i, (command, checker, kind, *_expected) in enumerate(cases):
            aid = f"A{i}"
            tasks.append(task(f"T{i}", aid, command=command))
            artifacts.append(artifact(aid, checker=checker, type=kind))
        self.write(tasks, artifacts)
        self.run_project(2)
        for i, (_, _, _, reason, command_code, checker_code) in enumerate(cases):
            with self.subTest(i=i):
                result = self.result(f"T{i}")
                self.assertEqual(result["reason"], reason)
                self.assertEqual(result["command_exit_code"], command_code)
                self.assertEqual(result["checker_exit_code"], checker_code)
                if i < 4:
                    self.assertIsNone(result["logs"]["checker_report"])
                if command_code is None:
                    self.assertIsNone(result["logs"]["command_stdout"])
                if checker_code is None:
                    self.assertFalse((self.directory / f"tasks/T{i}/checker.report.txt").exists())

    def test_manual_output_can_use_task_context_for_checker(self):
        prepare = self.executable_script(READ_CONTEXT + """
output.touch()
manual = output.parents[1] / 'manual' / 'manual'
manual.mkdir()
""")
        checker = self.executable_script(READ_CONTEXT + """
assert context['task_id'] == 'manual'
assert context['inputs'] == {}
assert output.is_dir()
""")
        self.write(
            [task("prepare", "prepared", command=prepare), task("manual", "manual")],
            [artifact("prepared"), artifact("manual", type="directory", checker=checker)],
            [{"from": "prepare", "to": "manual"}],
        )
        self.run_project(0)
        self.assertEqual(self.result("manual")["reason"], "checker_passed")
        self.assertIsNone(self.result("manual")["command_exit_code"])

    def test_timeout_preserves_streamed_logs_and_stops_group(self):
        sleepy = """
import signal, subprocess, sys, time
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
def stop(*_):
    child.wait(timeout=2)
    print('group terminated', flush=True)
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
print('partial output', flush=True)
time.sleep(30)
"""
        self.write([task("command", "a", command=self.executable_script(sleepy)), task("checker", "b", command=self.executable_script())],
                   [artifact("a"), artifact("b", checker=self.executable_script(sleepy))])
        self.run_project(2, "--timeout", "0.5")
        for kind, key in (("command", "command_stdout"), ("checker", "checker_report")):
            result = self.result(kind)
            self.assertEqual(result["reason"], f"{kind}_timeout")
            self.assertEqual((self.directory / result["logs"][key]).read_text(),
                             "partial output\ngroup terminated\n")

    def test_interrupt_leaves_incremental_summary(self):
        started = self.root / "started"
        waiting = self.executable_script(f"from pathlib import Path; import time; Path({str(started)!r}).touch(); time.sleep(30)")
        self.write([task("first", "a", command=self.executable_script()), task("waiting", "b", command=waiting)],
                   [artifact("a"), artifact("b")])
        with subprocess.Popen(self.cli("run"), cwd=self.root, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as proc:
            try:
                deadline = time.monotonic() + 5
                while not started.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(started.exists())
                self.directory = next((self.root / "runs").iterdir())
                summary = self.read("summary.json")
                self.assertEqual(summary["status"], "running")
                self.assertEqual([row["task_id"] for row in summary["tasks"]], ["first"])
                proc.send_signal(signal.SIGINT)
                proc.communicate(timeout=3)
                self.assertEqual(proc.returncode, 130)
                self.assertEqual(self.read("summary.json"), summary)
            finally:
                if proc.poll() is None:
                    proc.send_signal(signal.SIGINT)
                    proc.communicate(timeout=3)

    def test_atomic_save_and_exclusive_run_id(self):
        with patch.object(runner.secrets, "token_hex", side_effect=["11111111", "11111111", "22222222"]):
            with patch.object(runner, "local_time", return_value=runner.local_time()):
                first = runner.create_run(self.root)
                second = runner.create_run(self.root)
        self.assertNotEqual(first, second)
        target = first / "result.json"
        with patch.object(runner.os, "replace", wraps=os.replace) as replace:
            runner.save_result(target, {"value": "日本語"})
        source, destination = replace.call_args.args
        self.assertEqual(source.parent, target.parent)
        self.assertEqual(destination, target)
        self.assertIn("日本語", target.read_text(encoding="utf-8"))
        self.assertFalse(source.exists())

    def test_tty_progress(self):
        self.write([task("T", "a", name="生成", command=self.executable_script())], [artifact("a", checker=self.executable_script("pass"))])
        with patch("sys.stdout", new_callable=io.StringIO):
            with patch("sys.stderr", new_callable=io.StringIO) as stderr:
                stderr.isatty = lambda: True
                self.assertEqual(runner.main(["run", str(self.project), "--runs-dir", str(self.root / "runs")]), 0)
        self.assertEqual(re.findall(r"\r\[1/1\] T 生成 (\w+)", stderr.getvalue()),
                         ["RUN", "CHECK", "pass"])


if __name__ == "__main__":
    unittest.main()
