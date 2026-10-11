import json
import os
import shutil
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import eval_tasks
from eval_tasks import OPT_IN, TASK_COUNT, TaskError, check_command, files, grade, load, overlay, task_directories


class MacEvalTaskSetTests(unittest.TestCase):
    def test_task_set_is_complete_and_valid(self):
        directories = task_directories()
        self.assertEqual(len(directories), TASK_COUNT)
        manifests = [load(directory) for directory in directories]
        self.assertEqual(len({manifest["id"] for manifest in manifests}), TASK_COUNT)
        self.assertEqual({manifest["category"] for manifest in manifests}, set(eval_tasks.CATEGORIES))
        self.assertGreaterEqual(sum(manifest["toolchain"] == "xcodebuild" for manifest in manifests), 4)

    def test_hidden_checks_stay_out_of_the_agent_repository(self):
        for directory in task_directories():
            with self.subTest(task=directory.name):
                repository = set(files(directory / "repo"))
                self.assertFalse(repository & set(files(directory / "checks")))
                self.assertNotIn("Hidden", " ".join(repository))


class MacEvalTaskValidationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.task = Path(temporary.name) / "sample-task"
        source = next(directory for directory in task_directories() if load(directory)["toolchain"] == "swiftpm")
        shutil.copytree(source, self.task)
        self.manifest = json.loads((self.task / "task.json").read_text(encoding="utf-8"))
        self.manifest["id"] = "sample-task"
        self.write()

    def write(self, **changes):
        manifest = dict(self.manifest, **changes)
        (self.task / "task.json").write_text(json.dumps(manifest), encoding="utf-8")

    def rejects(self):
        with self.assertRaises(TaskError):
            load(self.task)

    def test_accepts_a_valid_copy(self):
        self.assertEqual(load(self.task)["id"], "sample-task")

    def test_rejects_bad_manifest_fields(self):
        for changes in ({"id": "Sample"}, {"category": "style"}, {"toolchain": "make"},
                        {"timeout_seconds": 10}, {"timeout_seconds": True}, {"title": " padded"},
                        {"instruction": ""}, {"schema_version": 2}, {"extra": 1}):
            with self.subTest(changes=changes):
                self.write(**changes)
                self.rejects()

    def test_xcodebuild_needs_a_scheme_and_swiftpm_rejects_one(self):
        self.write(toolchain="xcodebuild")
        self.rejects()
        self.write(toolchain="xcodebuild", scheme="lower case")
        self.rejects()
        self.write(toolchain="xcodebuild", scheme="Sample")
        self.assertEqual(load(self.task)["scheme"], "Sample")
        self.write(scheme="Sample")
        self.rejects()

    def test_rejects_unsafe_layouts(self):
        hidden = files(self.task / "checks")[0]
        shutil.copyfile(self.task / "checks" / hidden, self.task / "repo" / hidden)
        self.rejects()
        (self.task / "repo" / hidden).unlink()
        (self.task / "solution" / hidden).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.task / "checks" / hidden, self.task / "solution" / hidden)
        self.rejects()
        (self.task / "solution" / hidden).unlink()
        (self.task / "repo" / ".build").mkdir()
        (self.task / "repo" / ".build" / "cache").write_text("x")
        self.rejects()
        shutil.rmtree(self.task / "repo" / ".build")
        package = self.task / "repo" / "Package.swift"
        package.write_text(package.read_text() + '\n// .package(url: "https://example.com/x")\n')
        self.rejects()

    def test_overlay_and_fixed_commands(self):
        target = self.task.parent / "copy"
        shutil.copytree(self.task / "repo", target)
        overlay(self.task / "checks", target)
        self.assertTrue(set(files(self.task / "checks")) <= set(files(target)))
        scratch = self.task.parent / "scratch"
        self.assertEqual(check_command({"toolchain": "swiftpm"}, target, scratch)[:2], ["/usr/bin/swift", "test"])
        command = check_command({"toolchain": "xcodebuild", "scheme": "Sample"}, target, scratch)
        self.assertEqual(command[0], "/usr/bin/xcodebuild")
        self.assertIn(str(scratch), command)

    def test_grading_requires_macos(self):
        with mock.patch.object(eval_tasks.sys, "platform", "linux"):
            with self.assertRaises(TaskError):
                grade(self.task, with_solution=True)


@unittest.skipUnless(os.environ.get(OPT_IN) == "1" and sys.platform == "darwin",
                     "Native Mac task grading is opt-in")
class MacEvalReferenceTests(unittest.TestCase):
    def test_originals_fail_and_reference_solutions_pass(self):
        # Visible tests pass before a logic fix; other categories start unbuildable.
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = {(directory.name, mode): pool.submit(grade, directory, with_solution=mode == "solution",
                                                        with_checks=mode != "visible")
                    for directory in task_directories() for mode in ("visible", "original", "solution")}
        for (name, mode), job in sorted(jobs.items()):
            with self.subTest(task=name, mode=mode):
                passed, log = job.result()
                expected = (mode == "solution" or
                            (mode == "visible" and load(eval_tasks.ROOT / name)["category"] == "logic"))
                self.assertEqual(passed, expected, log)


if __name__ == "__main__":
    unittest.main()
