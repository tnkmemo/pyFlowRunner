"""Run a pyTaskFlow project with isolated working directories and JSON results."""
import argparse
import json
import math
import os
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from .runner_config import ConfigError, load_project

LOG_FILES = {
    "command_stdout": "command.stdout.log",
    "command_stderr": "command.stderr.log",
    "checker_report": "checker.report.txt",
    "checker_stderr": "checker.stderr.log",
}


def local_time():
    return datetime.now().astimezone()


def json_text(data):
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def save_result(path, data):
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False
    ) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(json_text(data))
            stream.close()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def create_run(root):
    root.mkdir(parents=True, exist_ok=True)
    while True:
        directory = root / f"{local_time():%Y%m%d_%H%M%S}_{secrets.token_hex(4)}"
        try:
            directory.mkdir()
        except FileExistsError:
            continue
        return directory


def terminate_group(process):
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    deadline = time.monotonic() + 5
    while True:
        process.poll()
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            break
        time.sleep(min(0.05, remaining))
    return process.wait()


def inspect_artifact(path, artifact, missing_status):
    try:
        mode = path.stat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return missing_status, "artifact_missing"
    matches = stat.S_ISREG(mode) if artifact.type == "file" else stat.S_ISDIR(mode)
    if not matches:
        return "error", "artifact_type_mismatch"
    return "pass", "completed"


def import_artifact(source, destination, artifact):
    try:
        status, reason = inspect_artifact(source, artifact, "fail")
        if reason == "artifact_missing":
            return "fail", "source_missing", None
        if status != "pass":
            return status, reason, None
        if artifact.type == "file":
            shutil.copy2(source, destination)
        else:
            # A directory source may contain the runs directory itself.
            # Prune this run so the copy cannot recurse into its own destination.
            def ignore(directory, names):
                return [
                    name for name in names
                    if (Path(directory) / name).resolve() == destination.parents[2]
                ]

            shutil.copytree(source, destination, ignore=ignore)
        # A failed post-copy check is an import failure.
        status, reason = inspect_artifact(destination, artifact, "error")
        return status, "copy_failed" if reason == "artifact_missing" else reason, None
    except (OSError, ValueError) as exc:
        return "error", "copy_failed", str(exc)


class Runner:
    def __init__(self, project, cwd, root, timeout):
        self.project = project
        self.cwd = cwd
        self.directory = create_run(root)
        self.timeout = timeout
        self.tty = sys.stderr.isatty()
        self.progress_width = 0
        self.started = time.monotonic()
        self.summary = {
            "run_id": self.directory.name, "status": "running", "exit_code": None,
            "started_at": local_time().isoformat(), "ended_at": None,
            "elapsed_seconds": None, "external_artifacts": [], "tasks": [],
        }
        self.paths = {
            aid: self.directory / "artifacts" / aid / artifact.basename
            for aid, artifact in project.artifacts.items()
        }
        self.external = {}
        self.tasks = {}

    def save_summary(self):
        save_result(self.directory / "summary.json", self.summary)

    def execute(self):
        self.save_summary()
        print(self.directory, flush=True)
        for name in ("artifacts", "checks", "tasks"):
            (self.directory / name).mkdir()
        for path in self.paths.values():
            path.parent.mkdir()
        for aid, artifact in self.project.artifacts.items():
            if artifact.source is not None:
                self.external[aid] = self.check_source(artifact)
        for index, tid in enumerate(self.project.order, 1):
            self.tasks[tid] = self.run_task(index, self.project.tasks[tid])
        statuses = {result["status"] for result in (*self.external.values(), *self.tasks.values())}
        code = 2 if "error" in statuses else int(bool(statuses - {"pass"}))
        self.finish(code)
        return code

    def finish(self, code):
        self.summary.update(
            status=("pass", "fail", "error")[code], exit_code=code,
            ended_at=local_time().isoformat(), elapsed_seconds=time.monotonic() - self.started,
        )
        self.save_summary()

    def result(self, directory, aid, *, task_id=None):
        directory.mkdir()
        result = {
            "artifact_id": aid, "artifact_path": str(self.paths[aid]),
            "started_at": local_time().isoformat(), "checker_exit_code": None,
            "logs": dict.fromkeys(LOG_FILES if task_id is not None else ("checker_report", "checker_stderr")),
        }
        if task_id is not None:
            result.update(task_id=task_id, command_exit_code=None,
                          blocked_by_tasks=[], blocked_by_artifacts=[])
        return result, time.monotonic()

    def record(self, directory, result, started):
        result.update(ended_at=local_time().isoformat(), elapsed_seconds=time.monotonic() - started)
        path = directory / "result.json"
        save_result(path, result)
        key = "task_id" if "task_id" in result else "artifact_id"
        section = "tasks" if key == "task_id" else "external_artifacts"
        self.summary[section].append({
            key: result[key], "status": result["status"], "reason": result["reason"],
            "result_path": path.relative_to(self.directory).as_posix(),
        })
        self.save_summary()
        return result

    def context(self, directory, task_id, inputs, output):
        path = directory / "context.json"
        path.write_text(json_text({
            "task_id": task_id,
            "inputs": {aid: str(self.paths[aid]) for aid in inputs},
            "outputs": {output: str(self.paths[output])},
        }), encoding="utf-8")
        return path

    def invoke(self, arguments, context, result, kind):
        argv = [*arguments, str(context)]
        directory = context.parent
        output_key = "command_stdout" if kind == "command" else "checker_report"
        error_key = f"{kind}_stderr"
        output_path = directory / LOG_FILES[output_key]
        error_path = directory / LOG_FILES[error_key]
        with output_path.open("wb") as stdout, error_path.open("wb") as stderr:
            try:
                process = subprocess.Popen(
                    argv, shell=False, cwd=directory,
                    env={**os.environ, "RUNNER_CONTEXT": str(context)},
                    stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                    start_new_session=True,
                )
            except (OSError, ValueError) as exc:
                result["diagnostic"] = str(exc)
            else:
                for key, path in ((output_key, output_path), (error_key, error_path)):
                    result["logs"][key] = path.relative_to(self.directory).as_posix()
                try:
                    return process.wait(timeout=self.timeout), False
                except subprocess.TimeoutExpired:
                    return terminate_group(process), True
                except KeyboardInterrupt:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGTERM)
                    raise
        output_path.unlink()
        error_path.unlink()
        return None, False

    def command(self, arguments, context, result):
        code, timed_out = self.invoke(arguments, context, result, "command")
        result["command_exit_code"] = code
        if timed_out:
            result.update(status="error", reason="command_timeout")
        elif code != 0:
            result.update(status="error", reason="command_failed")
        else:
            return True
        return False

    def checker(self, executable, context, result):
        code, timed_out = self.invoke([str(executable)], context, result, "checker")
        result["checker_exit_code"] = code
        if timed_out:
            status, reason = "error", "checker_timeout"
        elif code == 0:
            status, reason = "pass", "checker_passed"
        elif code == 1:
            status, reason = "fail", "checker_failed"
        else:
            status, reason = "error", "checker_error"
        result.update(status=status, reason=reason)

    def check_source(self, artifact):
        aid = artifact.id
        directory = self.directory / "checks" / aid
        result, started = self.result(directory, aid)
        status, reason, diagnostic = import_artifact(self.cwd / artifact.source, self.paths[aid], artifact)
        result.update(status=status, reason=reason)
        if diagnostic is not None:
            result["diagnostic"] = diagnostic
        if status == "pass" and artifact.checker is not None:
            self.checker(artifact.checker, self.context(directory, None, [], aid), result)
        if result["status"] != "pass":
            print(f"Source {aid} {result['status']} ({result['reason']})", file=sys.stderr)
        return self.record(directory, result, started)

    def input_passes(self, aid):
        if aid in self.external:
            return self.external[aid]["status"] == "pass"
        return self.tasks[self.project.producers[aid]]["status"] == "pass"

    def progress(self, label, state, *, final=False):
        line = f"{label} {state}"
        if self.tty:
            print("\r" + line.ljust(self.progress_width), end="\n" if final else "",
                  file=sys.stderr, flush=True)
            self.progress_width = 0 if final else len(line)
        elif final:
            print(line, file=sys.stderr, flush=True)

    def run_task(self, index, task):
        directory = self.directory / "tasks" / task.id
        artifact = self.project.artifacts[task.output]
        result, started = self.result(directory, task.output, task_id=task.id)
        label = f"[{index}/{len(self.project.tasks)}] {task.id}"
        if task.name:
            label += " " + " ".join(task.name.splitlines())
        blocked_tasks = [tid for tid in self.project.predecessors[task.id] if self.tasks[tid]["status"] != "pass"]
        blocked_inputs = [aid for aid in task.inputs if not self.input_passes(aid)]
        if blocked_tasks or blocked_inputs:
            result.update(
                status="skipped",
                reason="dependency_not_passed" if blocked_tasks else "input_artifact_not_passed",
                blocked_by_tasks=blocked_tasks, blocked_by_artifacts=blocked_inputs,
            )
        else:
            self.progress(label, "RUN")
            self.evaluate_task(task, artifact, directory, result, label)
        self.record(directory, result, started)
        self.progress(label, f"{result['status']} ({result['reason']})", final=True)
        return result

    def evaluate_task(self, task, artifact, directory, result, label):
        if artifact.id in self.external:
            prior = self.external[artifact.id]
            result.update(status=prior["status"], reason=prior["reason"])
            return
        context = None
        if task.command is not None:
            context = self.context(directory, task.id, task.inputs, task.output)
            if not self.command(task.command, context, result):
                return
        missing_status = "error" if task.command is not None else "fail"
        status, reason = inspect_artifact(self.paths[task.output], artifact, missing_status)
        result.update(status=status, reason=reason)
        if status == "pass" and artifact.checker is not None:
            if context is None:
                context = self.context(directory, task.id, task.inputs, task.output)
            self.progress(label, "CHECK")
            self.checker(artifact.checker, context, result)


def positive_timeout(value):
    try:
        timeout = float(value)
    except ValueError:
        timeout = 0
    if not math.isfinite(timeout) or timeout <= 0:
        raise argparse.ArgumentTypeError("timeout must be a finite positive number")
    return timeout


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="action", required=True)
    validate = subcommands.add_parser("validate")
    validate.add_argument("project", type=Path)
    run = subcommands.add_parser("run")
    run.add_argument("project", type=Path)
    run.add_argument("--runs-dir", type=Path, default=Path("runs"))
    run.add_argument("--timeout", type=positive_timeout, default=600)
    args = parser.parse_args(argv)
    runner = None
    try:
        cwd = Path.cwd()
        project = load_project(cwd / args.project)
        if args.action == "validate":
            print(f"Validation passed. {len(project.tasks)} Tasks, {len(project.artifacts)} Artifacts.")
            return 0
        runner = Runner(project, cwd, (cwd / args.runs_dir).resolve(), args.timeout)
        return runner.execute()
    except ConfigError as exc:
        print(f"Validation failed: {len(exc.errors)} errors", file=sys.stderr)
        for location, message in exc.errors:
            print(f"\n[ERROR] {location}\n  {message}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Runner error: {exc}", file=sys.stderr)
        if runner is not None:
            with suppress(OSError):
                runner.finish(2)
        return 2


if __name__ == "__main__":
    sys.exit(main())
