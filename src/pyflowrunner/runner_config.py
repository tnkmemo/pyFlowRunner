"""Static validation and deterministic dependency ordering."""
import heapq
import json
import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path


@dataclass
class Task:
    id: str
    name: str
    inputs: list[str]
    output: str
    command: list[str] | None


@dataclass
class Artifact:
    id: str
    basename: str
    type: str
    source: str | None
    checker: Path | None


@dataclass
class Project:
    tasks: dict[str, Task]
    artifacts: dict[str, Artifact]
    predecessors: dict[str, list[str]]
    producers: dict[str, str]
    order: list[str]


class ConfigError(Exception):
    def __init__(self, errors):
        self.errors = errors


def invalid_constant(value):
    raise ValueError(f"Invalid JSON constant {value}")


def load_project(path: Path) -> Project:
    try:
        data = json.loads(path.read_text(encoding="utf-8"), parse_constant=invalid_constant)
    except (OSError, ValueError, RecursionError) as exc:
        raise ConfigError([("$", str(exc))]) from exc
    return Validator(path.absolute().parent).validate(data)


class Validator:
    def __init__(self, project_dir: Path):
        self.project_dir = project_dir
        self.errors = []

    def error(self, where, message):
        self.errors.append((where, message))

    def field(self, obj, key, expected, where, *, default=None, required=False):
        if key not in obj:
            if required:
                self.error(f"{where}.{key}", "Required field is missing.")
            return default
        value = obj[key]
        if not isinstance(value, expected):
            kind = {list: "an array", dict: "an object", str: "a string"}[expected]
            self.error(f"{where}.{key}", f"Expected {kind}.")
            return default
        return value

    def identifier(self, value, where):
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
            self.error(where, "Expected an ID matching [A-Za-z0-9_-]+.")
            return None
        return value

    def text(self, obj, key, where, *, required=False):
        value = self.field(obj, key, str, where, required=required)
        if value is not None and (not value or "\0" in value):
            self.error(f"{where}.{key}", "Expected a nonempty string without NUL.")
            return None
        return value

    def executable(self, obj, key, where):
        path = self.text(obj, key, where)
        return self.project_dir / path if path is not None else None

    def command(self, obj, where):
        value = self.text(obj, "command", where)
        if value is None:
            return None

        local_path = self.project_dir / value
        if os.path.isfile(local_path):
            return [str(local_path)]

        try:
            argv = shlex.split(value)
        except ValueError as exc:
            self.error(f"{where}.command", str(exc))
            return None
        if not argv or not argv[0]:
            self.error(f"{where}.command", "Expected a command with an executable.")
            return None

        executable = self.project_dir / argv[0]
        if "/" in argv[0] or os.path.isfile(executable):
            argv[0] = str(executable)
        if Path(argv[0]).name == "bash" and len(argv) > 1 and argv[1] and not argv[1].startswith("-"):
            argv[1] = str(self.project_dir / argv[1])
        return argv

    def objects(self, root, key, *, required=False):
        values = self.field(root, key, list, "$", required=required)
        if values is None:
            return
        if key == "tasks" and not values:
            self.error("tasks", "Expected at least one Task.")
        for index, value in enumerate(values):
            where = f"{key}[{index}]"
            if isinstance(value, dict):
                yield where, value
            else:
                self.error(where, "Expected an object.")

    def validate(self, root):
        if not isinstance(root, dict):
            raise ConfigError([("$", "Expected an object.")])
        self.field(root, "project_name", str, "$")
        artifacts = {}
        artifact_locations = {}
        for where, spec in self.objects(root, "artifacts", required=True):
            aid = self.identifier(spec.get("id"), f"{where}.id")
            link = self.text(spec, "link", where, required=True)
            basename = link.replace(chr(92), "/").split("/")[-1] if link else ""
            if link and (basename in {"", ".", ".."} or re.match(r"^[A-Za-z]:", basename)):
                self.error(f"{where}.link", "Expected a safe basename.")
            kind = self.field(spec, "type", str, where, default="file")
            if kind not in {"file", "directory"}:
                self.error(f"{where}.type", "Expected file or directory.")
            source = self.text(spec, "source", where)
            checker = self.executable(spec, "checker", where)
            if aid in artifacts:
                self.error(f"{where}.id", f"Duplicate Artifact ID {aid!r}.")
            elif aid is not None:
                artifacts[aid] = Artifact(aid, basename, kind, source, checker)
                artifact_locations[aid] = where

        tasks = {}
        producers = {}
        for where, spec in self.objects(root, "tasks", required=True):
            tid = self.identifier(spec.get("id"), f"{where}.id")
            name = self.field(spec, "name", str, where, default="")
            command = self.command(spec, where)
            references = {}
            for key in ("inputs", "outputs"):
                values = self.field(spec, key, list, where, required=True)
                references[key] = []
                if values is None:
                    continue
                if key == "outputs" and len(values) != 1:
                    self.error(f"{where}.outputs", "Expected exactly one output.")
                for index, value in enumerate(values):
                    location = f"{where}.{key}[{index}]"
                    aid = self.identifier(value, location)
                    if aid is None:
                        continue
                    if aid not in artifacts and isinstance(root.get("artifacts"), list):
                        self.error(location, f"Artifact {aid!r} is not defined.")
                    if key == "inputs" and aid in references[key]:
                        self.error(location, f"Duplicate input {aid!r}.")
                    references[key].append(aid)

            inputs = references["inputs"]
            output = references["outputs"][0] if len(references["outputs"]) == 1 else None
            if output in inputs:
                self.error(f"{where}.outputs", "An output cannot also be an input.")
            if tid in tasks:
                self.error(f"{where}.id", f"Duplicate Task ID {tid!r}.")
            elif tid is not None:
                tasks[tid] = Task(tid, name, inputs, output, command)
                if output in artifacts:
                    if output in producers:
                        self.error(f"{where}.outputs", f"Artifact {output!r} has multiple producers.")
                    else:
                        producers[output] = tid
                    if artifacts[output].source is not None and command is not None:
                        self.error(f"{where}.outputs", f"Command output {output!r} cannot have a source.")

        if isinstance(root.get("tasks"), list):
            for aid, artifact in artifacts.items():
                if aid not in producers and artifact.source is None:
                    self.error(f"{artifact_locations[aid]}.source", "An Artifact without a producer requires a source.")

        predecessors = {tid: set() for tid in tasks}
        for where, spec in self.objects(root, "dependencies"):
            upstream = self.identifier(spec.get("from"), f"{where}.from")
            downstream = self.identifier(spec.get("to"), f"{where}.to")
            for key, tid in (("from", upstream), ("to", downstream)):
                if tid is not None and tid not in tasks and isinstance(root.get("tasks"), list):
                    self.error(f"{where}.{key}", f"Task {tid!r} is not defined.")
            if upstream is not None and upstream == downstream:
                self.error(where, "A Task cannot depend on itself.")
            elif upstream in tasks and downstream in tasks:
                predecessors[downstream].add(upstream)

        for tid, task in tasks.items():
            predecessors[tid].update(
                producers[aid] for aid in task.inputs
                if aid in producers and producers[aid] != tid
            )
        rank = {tid: index for index, tid in enumerate(tasks)}
        ordered_predecessors = {
            tid: sorted(upstream, key=rank.__getitem__) for tid, upstream in predecessors.items()
        }
        order = topological_order(predecessors, rank)
        if len(order) != len(tasks):
            scheduled = set(order)
            blocked = ", ".join(tid for tid in tasks if tid not in scheduled)
            self.error("dependencies", f"Dependency cycle prevents scheduling: {blocked}.")
        if self.errors:
            raise ConfigError(self.errors)
        return Project(tasks, artifacts, ordered_predecessors, producers, order)


def topological_order(predecessors, rank):
    successors = {tid: [] for tid in predecessors}
    pending = {tid: len(upstream) for tid, upstream in predecessors.items()}
    for tid, upstream in predecessors.items():
        for parent in upstream:
            successors[parent].append(tid)
    ready = [(rank[tid], tid) for tid, count in pending.items() if count == 0]
    heapq.heapify(ready)
    order = []
    while ready:
        _, tid = heapq.heappop(ready)
        order.append(tid)
        for child in successors[tid]:
            pending[child] -= 1
            if pending[child] == 0:
                heapq.heappush(ready, (rank[child], child))
    return order
