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
from harness_state import InvalidSnapshot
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

    def test_all_requested_controls_fail_and_diagnostics_cannot_enable_them(self):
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
        for config in (fixture_config(), terminal_config()):
            for key in ("new", "existing"):
                for name in CONTROLS:
                    with self.subTest(fixture=config["fixture"], key=key, name=name):
                        with patch.object(self.store.database, "_transaction") as transaction, \
                                patch("harness_runtime.store.normalize_workspace_request") as workspace, \
                                patch.object(self.store, "_request") as receipt:
                            with self.assertRaises(ResourceLimitUnavailable):
                                self.store.submit(config, idempotency_key=key, required_limits={name: 1},
                                                  workspace_request={"repository": "/absent", "base_revision": None})
                            transaction.assert_not_called()
                            workspace.assert_not_called()
                            receipt.assert_not_called()
        self.assertEqual(self.dump(), before)
        assert_session_history(self, self.store, original["snapshot"]["task_id"])

    def test_empty_requests_preserve_historical_fingerprints_and_receipts(self):
        for index, config in enumerate((fixture_config(), terminal_config())):
            key = "original-%d" % index
            receipt = self.store.submit(config, idempotency_key=key)
            task = receipt["snapshot"]["task_id"]
            self.store.cancel(task, idempotency_key="cancel-%d" % index)
            before = self.dump()
            reopened = TaskStore(self.runtime.directory / "state.sqlite3")
            self.assertEqual(reopened.submit(config, idempotency_key=key, required_limits={}), receipt)
            self.assertEqual(reopened.submit(config, idempotency_key=key, required_limits=None), receipt)
            with self.assertRaises(ResourceLimitUnavailable):
                reopened.submit(config, idempotency_key=key, required_limits={"memory_bytes": 1})
            self.assertEqual(self.dump(), before)
            assert_session_history(self, self.store, task)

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
        schema = json.loads(Path(harness_runtime.__file__).with_name("diagnostic-cli.v1.schema.json").read_text())
        self.validator = jsonschema.Draft202012Validator(schema)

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

    def test_cli_denies_each_control_for_both_fixtures_and_dispatch_modes(self):
        for fixture in ("counter", "terminal"):
            for enqueue in ([], ["--enqueue"]):
                for name in CONTROLS:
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
        for version in (8, 7, 999):
            with runtime.store.database._transaction(write=True) as db:
                db.execute("UPDATE runtime_format SET version = ?", (version,))
            before = {path.name: path.read_bytes() for path in self.directory.iterdir()}
            for raw, code in (('{"memory_bytes":1}', 8), ('{"disk_bytes":0}', 2)):
                actual, response = self.cli("run", "--fixture", "counter", "--idempotency-key", "existing",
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
        code, response = self.cli(*args, "--require-limits", '{"cpu_time_ms":1}')
        self.assertEqual(code, 8)
        self.assertIsNone(response["result"])
        with store.database._transaction() as db:
            self.assertEqual(list(db.iterdump()), before)
        assert_session_history(self, store, receipt["snapshot"]["task_id"])

    def test_doctor_reports_strict_versioned_limits_and_preserves_older_schema_responses(self):
        code, response = self.cli("doctor")
        self.assertEqual(code, 0)
        self.assertEqual(response["result"]["resource_limits"], capability())
        self.assertFalse(response["result"]["capabilities"]["resource_limits"])
        self.assertTrue(response["result"]["capabilities"]["run_concurrency_limit"])
        self.assertFalse((self.directory / "state.sqlite3").exists())
        historical = copy.deepcopy(response)
        del historical["result"]["resource_limits"]
        self.validator.validate(historical)
        for name in CONTROLS:
            for field, value in (("supported", True), ("unit", "unknown"), ("requested_scope", "one_process"),
                                 ("reason_code", None), ("unexpected", 1)):
                changed = copy.deepcopy(response)
                changed["result"]["resource_limits"]["controls"][name][field] = value
                with self.subTest(name=name, field=field), self.assertRaises(jsonschema.ValidationError):
                    self.validator.validate(changed)
            changed = copy.deepcopy(response)
            del changed["result"]["resource_limits"]["controls"][name]
            with self.assertRaises(jsonschema.ValidationError):
                self.validator.validate(changed)


if __name__ == "__main__":
    unittest.main()
