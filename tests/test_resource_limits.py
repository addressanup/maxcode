import contextlib
import copy
import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import jsonschema
import harness_runtime
from harness_state import IdempotencyConflict, InvalidSnapshot
from harness_runtime.cli import dispatch, main, parser
from harness_runtime.control import Runtime, child_environment
from harness_runtime.resource_limits import (
    MAX_VALUE, ResourceLimitUnavailable, capability, parse_required_limits,
    require_limits, validate_required_limits,
)
from harness_runtime.store import TaskStore, fixture_config
from harness_runtime.terminal_state import terminal_config
from session_assertions import assert_session_history


CONTROLS = ("cpu_time_ms", "memory_bytes", "disk_bytes", "processes")
ENFORCED = ("memory_bytes", "processes", "cpu_time_ms")
BACKEND = "harness_runtime.resource_limits.linux_limits.enforceable"
DISK = "harness_runtime.resource_limits.disk_capability"


def _patched(cgroup, disk_reason):
    stack = contextlib.ExitStack()
    stack.enter_context(patch(BACKEND, return_value=cgroup))
    stack.enter_context(patch(DISK, return_value={
        "schema_version": 1, "mechanism": "sandbox_tmpfs_size_cap",
        "available": disk_reason is None, "reason_code": disk_reason}))
    return stack


def no_backend():
    return _patched(dict.fromkeys(ENFORCED, "systemd_user_manager_unavailable"),
                    "disk_enforcement_unavailable")


def backend(disk_reason="disk_enforcement_unavailable", **reasons):
    return _patched(dict(dict.fromkeys(ENFORCED), **reasons), disk_reason)


def schema_validator():
    schema = json.loads(Path(harness_runtime.__file__).with_name("diagnostic-cli.v1.schema.json").read_text())
    return jsonschema.Draft202012Validator(schema)


class ResourceLimitContractTests(unittest.TestCase):
    def test_validated_requirements_are_exact_positive_integers(self):
        request = dict.fromkeys(CONTROLS, MAX_VALUE)
        result = validate_required_limits(request)
        self.assertEqual(result, request)
        result["processes"] = 1
        self.assertEqual(request["processes"], MAX_VALUE)
        self.assertEqual(parse_required_limits('{"processes": 1}'), {"processes": 1})
        self.assertEqual(parse_required_limits("{}"), {})
        self.assertIsNone(require_limits(None))
        self.assertIsNone(require_limits({}))

    def test_invalid_requirement_shapes_and_values_fail(self):
        invalid = [None, [], ["cpu_time_ms"], "{}", True, 1, {"unknown": 1}, {1: 1}]
        for name in CONTROLS:
            invalid.extend({name: value} for value in (
                None, True, False, 0, -1, MAX_VALUE + 1, 1.0, "1", [], {}, float("nan"), float("inf")))
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(InvalidSnapshot):
                validate_required_limits(value)

    def test_json_rejects_duplicates_nonobjects_nonfinite_and_excessive_input(self):
        invalid = [
            "null", "[]", '"{}"', "true", "", "{", '{"processes":1,}',
            '{"processes":1,"processes":2}', '{"processes":1,"proce\\u0073ses":2}',
            '{"processes":NaN}', '{"memory_bytes":Infinity}', '{"cpu_time_ms":1e999}',
            '{"processes":true}', '{"processes":1.0}', '{"processes":0}',
            '{"memory_bytes": {"x":1,"x":2}}', '{"processes":' + "9" * 4096 + "}",
            " " * 4095 + "{}", "[" * 1500 + "]" * 1500,
        ]
        for raw in invalid:
            with self.subTest(raw=raw[:60]), self.assertRaises(InvalidSnapshot):
                parse_required_limits(raw)

    def test_without_a_backend_every_control_fails_and_diagnostics_cannot_enable_them(self):
        with no_backend():
            report = capability()
            self.assertEqual(set(report["controls"]), set(CONTROLS))
            for name in CONTROLS:
                self.assertFalse(report["controls"][name]["supported"])
                report["controls"][name]["supported"] = True
                with self.subTest(name=name), self.assertRaises(ResourceLimitUnavailable) as caught:
                    require_limits({name: 1})
                self.assertIn(name, str(caught.exception))
                self.assertFalse(capability()["controls"][name]["supported"])
            with self.assertRaises(ResourceLimitUnavailable) as caught:
                require_limits(dict.fromkeys(CONTROLS, 987654321))
        self.assertNotIn("987654321", str(caught.exception))
        self.assertIn(", ".join(sorted(CONTROLS)), str(caught.exception))

    def test_a_backend_enforces_memory_processes_and_cpu_time_for_the_counter(self):
        with backend():
            request = {"memory_bytes": 64 << 20, "processes": 16, "cpu_time_ms": 1500}
            self.assertEqual(require_limits(request), request)
            self.assertEqual(require_limits(request, fixture="counter"), request)
            with self.assertRaises(ResourceLimitUnavailable) as caught:
                require_limits(dict(request, disk_bytes=5))
            self.assertIn("disk_bytes", str(caught.exception))
            self.assertNotIn("memory_bytes", str(caught.exception))
            for fixture in ("terminal", None):
                with self.subTest(fixture=fixture), self.assertRaises(ResourceLimitUnavailable):
                    require_limits({"processes": 4}, fixture=fixture)
            report = capability()
        for name in CONTROLS:
            control = report["controls"][name]
            self.assertEqual(control["supported"], name in ENFORCED)
            self.assertEqual(control["fixtures"], ["counter"] if name in ENFORCED else [])
            self.assertEqual(control["reason_code"] is None, name in ENFORCED)
            self.assertEqual(control["mechanism"] is None, name not in ENFORCED)
        self.assertEqual(report["controls"]["disk_bytes"]["reason_code"], "disk_enforcement_unavailable")

    def test_disk_bounds_a_workless_counter_run_where_the_sandbox_supports_it(self):
        with backend(disk_reason=None):
            request = {"disk_bytes": 8 << 20}
            self.assertEqual(require_limits(request, fixture="counter"), request)
            for fixture in ("terminal", None):
                with self.subTest(fixture=fixture), self.assertRaises(ResourceLimitUnavailable) as caught:
                    require_limits(request, fixture=fixture)
                self.assertIn("disk_bytes", str(caught.exception))
            report = capability()
        control = report["controls"]["disk_bytes"]
        self.assertTrue(control["supported"])
        self.assertEqual(control["mechanism"], "sandbox_tmpfs_size_cap")
        self.assertEqual(control["fixtures"], ["counter"])
        self.assertIsNone(control["reason_code"])
        schema = json.loads(Path(harness_runtime.__file__).with_name(
            "diagnostic-cli.v1.schema.json").read_text())
        jsonschema.Draft202012Validator(
            {"$ref": "#/$defs/resourceLimits", "$defs": schema["$defs"]}).validate(report)

    def test_cpu_time_needs_cgroup_kill(self):
        with backend(cpu_time_ms="cgroup_kill_unavailable"):
            self.assertEqual(require_limits({"memory_bytes": 1 << 26}), {"memory_bytes": 1 << 26})
            with self.assertRaises(ResourceLimitUnavailable) as caught:
                require_limits({"memory_bytes": 1 << 26, "cpu_time_ms": 10})
            report = capability()
        self.assertIn("cpu_time_ms", str(caught.exception))
        self.assertNotIn("memory_bytes", str(caught.exception))
        self.assertEqual(report["controls"]["cpu_time_ms"]["reason_code"], "cgroup_kill_unavailable")
        self.assertFalse(report["controls"]["cpu_time_ms"]["supported"])
        self.assertTrue(report["controls"]["memory_bytes"]["supported"])


class ResourceLimitStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.runtime = Runtime(self.temp.name)
        self.store = self.runtime.store

    def dump(self):
        with self.store.database._transaction() as db:
            return list(db.iterdump())

    def test_store_rejects_before_transaction_workspace_or_receipt_lookup(self):
        original = self.store.submit(fixture_config(), idempotency_key="existing")
        before = self.dump()
        for available in (False, True):
            for config in (fixture_config(), terminal_config()):
                for key in ("new", "existing"):
                    for name in CONTROLS:
                        if available and config["fixture"] == "counter" and name in ENFORCED:
                            continue
                        with self.subTest(available=available, fixture=config["fixture"], key=key, name=name):
                            with (backend() if available else no_backend()), \
                                    patch.object(self.store.database, "_transaction") as transaction, \
                                    patch("harness_runtime.store.normalize_workspace_request") as workspace, \
                                    patch.object(self.store, "_request") as receipt:
                                with self.assertRaises(ResourceLimitUnavailable):
                                    self.store.submit(config, idempotency_key=key, required_limits={name: 1},
                                                      workspace_request={"repository": "/absent",
                                                                         "base_revision": None})
                                transaction.assert_not_called()
                                workspace.assert_not_called()
                                receipt.assert_not_called()
        self.assertEqual(self.dump(), before)
        assert_session_history(self, self.store, original["snapshot"]["task_id"])

    def test_empty_requests_preserve_historical_fingerprints_and_receipts(self):
        for index, config in enumerate((fixture_config(), terminal_config())):
            key = "original-%d" % index
            receipt = self.store.submit(config, idempotency_key=key)
            self.assertNotIn("resource_limits", receipt["snapshot"])
            task = receipt["snapshot"]["task_id"]
            self.store.cancel(task, idempotency_key="cancel-%d" % index)
            before = self.dump()
            reopened = TaskStore(self.runtime.directory / "state.sqlite3")
            self.assertEqual(reopened.submit(config, idempotency_key=key, required_limits={}), receipt)
            self.assertEqual(reopened.submit(config, idempotency_key=key, required_limits=None), receipt)
            with no_backend(), self.assertRaises(ResourceLimitUnavailable):
                reopened.submit(config, idempotency_key=key, required_limits={"memory_bytes": 1})
            self.assertEqual(self.dump(), before)
            assert_session_history(self, self.store, task)

    def test_admitted_limits_are_stored_fingerprinted_and_schema_valid(self):
        limits = {"memory_bytes": 128 << 20, "processes": 32}
        with backend():
            receipt = self.store.submit(fixture_config(), idempotency_key="limited", required_limits=limits)
            snapshot = receipt["snapshot"]
            self.assertEqual(snapshot["resource_limits"], limits)
            self.assertEqual(self.store.get(snapshot["task_id"])["resource_limits"], limits)
            self.assertEqual(self.store.submit(fixture_config(), idempotency_key="limited",
                                               required_limits=dict(reversed(list(limits.items())))), receipt)
            for changed in ({"memory_bytes": 128 << 20}, {"memory_bytes": 64 << 20, "processes": 32}, None):
                with self.subTest(changed=changed), self.assertRaises(IdempotencyConflict):
                    self.store.submit(fixture_config(), idempotency_key="limited", required_limits=changed)
            plain = self.store.submit(fixture_config(), idempotency_key="plain")
            with self.assertRaises(IdempotencyConflict):
                self.store.submit(fixture_config(), idempotency_key="plain", required_limits=limits)
        self.assertNotIn("resource_limits", plain["snapshot"])
        with sqlite3.connect(str(self.runtime.directory / "state.sqlite3")) as db:
            stored = dict(db.execute("SELECT task_id, resource_limits FROM runtime_tasks"))
        self.assertEqual(json.loads(stored[snapshot["task_id"]]), limits)
        self.assertIsNone(stored[plain["snapshot"]["task_id"]])
        validator = schema_validator()
        validator.validate({"schema_version": 1, "command": "status", "operation_id": None,
                            "result": {"snapshot": snapshot}, "error": None})
        for invalid in ({}, {"memory_bytes": 0}, {"memory_bytes": "1"}, {"threads": 1}):
            changed = dict(snapshot, resource_limits=invalid)
            with self.subTest(invalid=invalid), self.assertRaises(jsonschema.ValidationError):
                validator.validate({"schema_version": 1, "command": "status", "operation_id": None,
                                    "result": {"snapshot": changed}, "error": None})
        assert_session_history(self, self.store, snapshot["task_id"])

    def test_invalid_api_requests_never_open_a_submission_transaction(self):
        for request in ([], {"processes": True}, {"disk_bytes": 0}, {"cpu": 1}):
            with self.subTest(request=request), patch.object(self.store.database, "_transaction") as transaction:
                with self.assertRaises(InvalidSnapshot):
                    self.store.submit(fixture_config(), idempotency_key="invalid", required_limits=request)
                transaction.assert_not_called()


class ResourceLimitCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / "unopened"
        self.validator = schema_validator()

    def cli(self, *args):
        result = subprocess.run(
            [sys.executable, "-m", "harness_runtime", "--state-dir", str(self.directory), *args],
            cwd="/", env=child_environment(), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.stderr, "")
        response = json.loads(result.stdout)
        self.validator.validate(response)
        return result.returncode, response

    def invoke(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["--state-dir", str(self.directory), *args])
        response = json.loads(output.getvalue())
        self.validator.validate(response)
        return code, response

    def test_cli_denies_each_unenforced_control_for_both_fixtures_and_dispatch_modes(self):
        # The subprocess sees this host's real backend; skip only what it enforces.
        enforced = {name for name, control in capability()["controls"].items() if control["supported"]}
        for fixture in ("counter", "terminal"):
            for enqueue in ([], ["--enqueue"]):
                for name in CONTROLS:
                    if fixture == "counter" and name in enforced:
                        continue
                    with self.subTest(fixture=fixture, enqueue=enqueue, control=name):
                        code, response = self.cli(
                            "run", "--fixture", fixture, "--idempotency-key", "uncreated",
                            "--require-limits", json.dumps({name: 1}), *enqueue)
                        self.assertEqual(code, 8)
                        self.assertEqual(response["error"]["code"], "resource_limit_unavailable")
                        self.assertIsNone(response["operation_id"])
                        self.assertIsNone(response["result"])
                        self.assertFalse(self.directory.exists())

    def test_denial_precedes_scope_pty_git_state_and_dispatch_effects(self):
        for fixture in ("counter", "terminal"):
            args = parser().parse_args([
                "--state-dir", str(self.directory), "run", "--fixture", fixture,
                "--idempotency-key", "uncreated", "--repository", "/absent",
                "--process-scope", "linux-subreaper", "--require-limits", '{"processes":1}',
            ])
            with contextlib.ExitStack() as stack:
                stack.enter_context(no_backend())
                guards = [stack.enter_context(patch("harness_runtime.cli." + name)) for name in (
                    "Runtime", "require_available", "require_terminal", "workspace_request")]
                with self.assertRaises(ResourceLimitUnavailable):
                    dispatch(args)
                for guard in guards:
                    guard.assert_not_called()
            self.assertFalse(self.directory.exists())

    def test_bad_or_repeated_options_return_json_error_without_echoing_payload(self):
        base = ["run", "--fixture", "counter", "--idempotency-key", "uncreated", "--require-limits"]
        cases = [
            ['{"secret-payload":1}'], ['{"memory_bytes":"secret-payload"}'], ["null"],
            ['{"processes":1,"processes":2}'], ['{"processes":true}'],
            ['{"memory_bytes":NaN}'], ["[" * 1500 + "]" * 1500], [" " * 4096 + "{}"],
            ['{"processes":1}', "--require-limits", "{}"],
            ["{}", "--require-limits", '{"processes":1}'],
        ]
        for extra in cases:
            with self.subTest(extra=str(extra)[:70]):
                code, response = self.invoke(*base, *extra)
                self.assertEqual(code, 2)
                self.assertEqual(response["error"]["code"], "invalid_snapshot")
                self.assertNotIn("secret-payload", response["error"]["message"])
                self.assertIsNone(response["operation_id"])
                self.assertFalse(self.directory.exists())
        code, _ = self.cli(*base, '{"processes":1,"processes":2}')
        self.assertEqual(code, 2)
        self.assertFalse(self.directory.exists())

    def test_rejection_preserves_current_legacy_and_future_databases(self):
        runtime = Runtime(self.directory)
        receipt = runtime.store.submit(fixture_config(), idempotency_key="existing")
        for version in (10, 9, 8, 7, 999):
            with runtime.store.database._transaction(write=True) as db:
                db.execute("UPDATE runtime_format SET version = ?", (version,))
            before = {path.name: path.read_bytes() for path in self.directory.iterdir()}
            # disk_bytes is refused on every host for the terminal fixture;
            # its valid-value request must still exit 8 without touching state.
            for raw, code in (('{"disk_bytes":1}', 8), ('{"disk_bytes":0}', 2)):
                actual, response = self.cli("run", "--fixture", "terminal", "--idempotency-key", "existing",
                                             "--require-limits", raw)
                self.assertEqual(actual, code)
                self.assertIsNone(response["result"])
                self.assertEqual({path.name: path.read_bytes() for path in self.directory.iterdir()}, before)
            with sqlite3.connect("file:%s?mode=ro" % (self.directory / "state.sqlite3"), uri=True) as db:
                self.assertEqual(db.execute("SELECT version FROM runtime_format").fetchone()[0], version)
                self.assertEqual(json.loads(db.execute("SELECT receipt FROM runtime_requests WHERE key='existing'")
                                            .fetchone()[0]), receipt)

    def test_empty_request_runs_and_retry_with_limits_cannot_dispatch_old_receipt(self):
        args = ["run", "--fixture", "counter", "--steps", "1", "--interval-ms", "1", "--idempotency-key", "one"]
        code, response = self.cli(*args, "--require-limits", "{}", "--wait-seconds", "30")
        self.assertEqual(code, 3)
        receipt = response["result"]["receipt"]
        code, response = self.cli(*args, "--enqueue")
        self.assertEqual(code, 0)
        self.assertEqual(response["result"]["receipt"], receipt)
        store = Runtime(self.directory).store
        with store.database._transaction() as db:
            before = list(db.iterdump())
        code, response = self.cli(*args, "--require-limits", '{"disk_bytes":1}')
        if capability()["controls"]["disk_bytes"]["supported"]:
            self.assertEqual((code, response["error"]["code"]), (11, "idempotency_conflict"))
        else:
            self.assertEqual(code, 8)
        self.assertIsNone(response["result"])
        with store.database._transaction() as db:
            self.assertEqual(list(db.iterdump()), before)
        assert_session_history(self, store, receipt["snapshot"]["task_id"])

    def test_doctor_reports_strict_versioned_limits_and_preserves_older_schema_responses(self):
        code, response = self.cli("doctor")
        self.assertEqual(code, 0)
        self.assertEqual(response["result"]["resource_limits"], capability())
        self.assertEqual(response["result"]["resource_limits"]["schema_version"], 2)
        self.assertEqual(response["result"]["capabilities"]["resource_limits"],
                         any(control["supported"] for control in
                             capability()["controls"].values()))
        self.assertTrue(response["result"]["capabilities"]["run_concurrency_limit"])
        self.assertFalse((self.directory / "state.sqlite3").exists())
        historical = copy.deepcopy(response)
        del historical["result"]["resource_limits"]
        self.validator.validate(historical)
        legacy = copy.deepcopy(response)
        legacy["result"]["resource_limits"] = {
            "schema_version": 1, "profile": "trusted_diagnostic",
            "controls": {name: {"supported": False, "unit": control["unit"],
                                "requested_scope": control["requested_scope"],
                                "reason_code": "resource_limit_backend_unavailable"}
                         for name, control in response["result"]["resource_limits"]["controls"].items()}}
        self.validator.validate(legacy)
        for name in CONTROLS:
            control = response["result"]["resource_limits"]["controls"][name]
            flipped = {"supported": not control["supported"]}
            for changes in (flipped, {"unit": "unknown"}, {"requested_scope": "one_process"}, {"unexpected": 1},
                            {"reason_code": None if control["reason_code"] else "x"},
                            {"mechanism": None if control["mechanism"] else "x"},
                            {"fixtures": [] if control["fixtures"] else ["counter"]}):
                changed = copy.deepcopy(response)
                changed["result"]["resource_limits"]["controls"][name].update(changes)
                with self.subTest(name=name, changes=changes), self.assertRaises(jsonschema.ValidationError):
                    self.validator.validate(changed)
            changed = copy.deepcopy(response)
            del changed["result"]["resource_limits"]["controls"][name]
            with self.assertRaises(jsonschema.ValidationError):
                self.validator.validate(changed)


if __name__ == "__main__":
    unittest.main()
