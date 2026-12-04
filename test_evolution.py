"""Standard-library tests. All persistent test data lives in temporary roots."""
from __future__ import annotations

import copy
import json
import multiprocessing
import os
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import evolution


def _process_records(root, start, output, count):
    try:
        journal = evolution.EvolutionJournal(Path(root), "unit")
        output.put(("ready", None))
        if not start.wait(15):
            raise TimeoutError("concurrent worker start timed out")
        ids = []
        for _ in range(count):
            result = journal.record("concurrent failure", "failed", [
                {"name": "fixture", "success": False, "error_code": "CONCURRENT_FAILURE"}],
                {"input_tokens": 2, "output_tokens": 1})
            ids.append((result["run"]["run_id"], result["run"]["lesson_id"]))
        output.put((True, ids))
    except BaseException as error:
        output.put((False, repr(error)))
        raise


class JournalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="evolution-unit-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.journal = evolution.EvolutionJournal(self.root, "unit")

    def failure(self, **kwargs):
        arguments = {"task": "build fixture", "status": "failed",
                     "tool_calls": [{"name": "run_project_command", "success": False, "status": "denied",
                                     "error_code": "AUTHORIZATION_REQUIRED", "result": "host approval absent"}],
                     "usage": {"input_tokens": 21, "output_tokens": 8}}
        arguments.update(kwargs)
        return self.journal.record(**arguments)

    def test_failed_tool_records_exact_code_final_status_and_usage(self):
        result = self.failure(status="max_steps")
        self.assertEqual(result["run"]["status"], "max_steps")
        self.assertEqual(result["run"]["usage"], {"input_tokens": 21, "output_tokens": 8, "total_tokens": 29})
        self.assertEqual(len(result["pending"]), 1)
        memory = result["pending"][0]
        self.assertEqual(memory["kind"], "lesson")
        self.assertFalse(memory["approved"])
        self.assertTrue(memory["source"].startswith("run:"))
        content = json.loads(memory["content"])
        self.assertEqual(content["observation"]["status"], "max_steps")
        self.assertEqual(content["observation"]["failed_tools"][0]["error_code"], "AUTHORIZATION_REQUIRED")
        self.assertEqual(self.journal.store.memories(), [])
        self.assertTrue(result["how_to_review"])

    def test_dedup_persists_across_instances_but_counts_every_failure(self):
        first = self.failure()
        self.journal = evolution.EvolutionJournal(self.root, "unit")
        second = self.failure(usage={"input_tokens": 1, "output_tokens": 2})
        self.assertEqual(first["run"]["lesson_id"], second["run"]["lesson_id"])
        self.assertEqual(len(second["pending"]), 1)
        self.assertEqual(second["failure_trends"]["run_count"], 2)
        self.assertEqual(second["failure_trends"]["error_codes"], [{"error_code": "AUTHORIZATION_REQUIRED", "count": 2}])
        self.assertEqual(second["failure_trends"]["usage"]["total_tokens"], 32)

    def test_success_does_not_create_lesson_and_does_not_approve_pending(self):
        self.failure()
        with patch.object(self.journal.store, "remember", wraps=self.journal.store.remember) as remember, \
                patch.object(self.journal.store, "approve", side_effect=AssertionError("automatic approval")) as approve:
            result = self.journal.record("done", "completed", [
                {"name": "calculator", "success": True, "status": "completed", "result": "failed error words are data"}], {})
        remember.assert_not_called()
        approve.assert_not_called()
        self.assertEqual(len(result["pending"]), 1)
        self.assertIsNone(result["run"]["lesson_id"])
        self.assertEqual(self.journal.store.memories(), [])

    def test_fresh_success_records_usage_without_candidate(self):
        result = self.journal.record("calculate", "completed", [], {"input_tokens": 4})
        self.assertEqual(result["pending"], [])
        self.assertEqual(result["failure_trends"]["failed_run_count"], 0)
        self.assertEqual(result["run"]["usage"]["total_tokens"], 4)

    def test_completed_model_with_failed_tool_still_proposes_review(self):
        result = self.failure(status="completed")
        self.assertEqual(len(result["pending"]), 1)
        self.assertEqual(result["failure_trends"]["last_status"], "completed")

    def test_no_keywords_are_used_to_guess_tool_failure(self):
        result = self.journal.record("fixture", "completed", [
            {"name": "calculator", "success": True, "status": "completed", "result": "ERROR FAILED"}], {})
        self.assertEqual(result["pending"], [])
        self.assertEqual(result["run"]["failed_tools"], [])

    def test_approved_or_rejected_lesson_is_not_resubmitted(self):
        for action in ("approve", "forget"):
            with self.subTest(action=action):
                journal = evolution.EvolutionJournal(self.root, action)
                first = journal.record("same failure", "failed", [], {})
                getattr(journal.store, action)(first["run"]["lesson_id"])
                repeated = journal.record("same failure", "failed", [], {})
                self.assertEqual(repeated["pending"], [])
                self.assertEqual(first["run"]["lesson_id"], repeated["run"]["lesson_id"])

    def test_different_failure_codes_are_separate_candidates(self):
        self.failure()
        result = self.failure(tool_calls=[{"name": "run_project_command", "success": False, "status": "failed",
                                           "error_code": "COMMAND_TIMEOUT"}])
        self.assertEqual(len(result["pending"]), 2)
        self.assertEqual({item["error_code"] for item in result["failure_trends"]["error_codes"]}, {"AUTHORIZATION_REQUIRED", "COMMAND_TIMEOUT"})

    def test_redacts_memory_journal_and_review_without_mutating_inputs(self):
        secret = 'fixture-value-"\\\n-9ca28801'
        calls = [{"name": "read_file", "success": False, "status": "failed", "error_code": "READ_FAILED",
                  "result": "api_key=literal_unconfigured_key Bearer barebearersecret " + secret}]
        original = copy.deepcopy(calls)
        with patch.dict(os.environ, {"EVOLUTION_API_KEY": secret}):
            result = self.journal.record("task " + secret, "failed", calls, {"input_tokens": 9, "api_key": "nestedsecret"})
            saved = json.loads(self.journal.path.read_text(encoding="utf-8"))
            for value in (result, saved, self.journal.store.pending_memories()):
                encoded = json.dumps(value)
                for raw in (json.dumps(secret)[1:-1], "literal_unconfigured_key", "barebearersecret", "nestedsecret"):
                    self.assertNotIn(raw, encoded)
            self.assertEqual(saved["runs"][0]["usage"]["input_tokens"], 9)
        self.assertEqual(calls, original)

    def test_large_tool_logs_keep_full_evidence_and_bounded_pending_lesson(self):
        details = "long log " * 20000
        result = self.failure(tool_calls=[{"name": "calculator", "success": False, "status": "failed",
                                           "error_code": "TOOL_EXCEPTION", "result": details}])
        self.assertEqual(result["run"]["failed_tools"][0]["details"], details)
        self.assertLess(len(result["pending"][0]["content"]), 65536)
        saved = json.loads(self.journal.path.read_text(encoding="utf-8"))
        self.assertEqual(saved["runs"][0]["failed_tools"][0]["details"], details)

    def test_project_isolation_and_logical_project_names(self):
        self.failure()
        another = evolution.EvolutionJournal(self.root, "../logical name")
        self.assertEqual(another.review()["pending"], [])
        self.assertEqual(another.review()["failure_trends"]["run_count"], 0)
        self.assertTrue(another.path.is_relative_to(self.root))

    def test_failure_trend_changes_using_real_observations(self):
        for index in range(10):
            self.journal.record("fixture", "completed", [], {})
        for index in range(10):
            result = self.journal.record("fixture", "max_steps", [], {})
        self.assertEqual(result["failure_trends"]["trend"], "increased")
        self.assertEqual(result["failure_trends"]["recent_failure_rate"], 1.0)
        self.assertEqual(result["failure_trends"]["previous_failure_rate"], 0.0)

    def test_corrupt_journal_is_not_silently_overwritten(self):
        self.failure()
        self.journal.path.write_text("broken", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.failure()
        self.assertEqual(self.journal.path.read_text(encoding="utf-8"), "broken")

    def test_thread_pool_records_are_not_lost_and_candidate_is_deduplicated(self):
        barrier = threading.Barrier(8)
        def write(index):
            journal = evolution.EvolutionJournal(self.root, "unit")
            barrier.wait(timeout=15)
            return journal.record("concurrent failure", "failed", [
                {"name": "fixture", "success": False, "error_code": "CONCURRENT_FAILURE"}],
                {"input_tokens": 2, "output_tokens": 1})["run"]
        with ThreadPoolExecutor(max_workers=8) as pool:
            runs = list(pool.map(write, range(8)))
        data = json.loads(self.journal.path.read_text(encoding="utf-8"))
        self.assertEqual({run["run_id"] for run in data["runs"]}, {run["run_id"] for run in runs})
        self.assertEqual(len({run["lesson_id"] for run in runs}), 1)
        result = self.journal.review()
        self.assertEqual(len(result["pending"]), 1)
        self.assertEqual(result["failure_trends"]["run_count"], 8)
        self.assertEqual(result["failure_trends"]["usage"]["total_tokens"], 24)

    def test_multiprocessing_records_are_not_lost_and_candidate_is_deduplicated(self):
        context = multiprocessing.get_context("spawn")
        start, output = context.Event(), context.Queue()
        workers = [context.Process(target=_process_records, args=(str(self.root), start, output, 4))
                   for _ in range(4)]
        try:
            for worker in workers:
                worker.start()
            ready = [output.get(timeout=30) for _ in workers]
            self.assertEqual(ready, [("ready", None)] * len(workers))
            start.set()
            outcomes = [output.get(timeout=30) for _ in workers]
            for worker in workers:
                worker.join(timeout=10)
                self.assertEqual(worker.exitcode, 0)
            self.assertTrue(all(success for success, _ in outcomes), outcomes)
            ids = [item for _, items in outcomes for item in items]
            data = json.loads(self.journal.path.read_text(encoding="utf-8"))
            self.assertEqual(len(data["runs"]), 16)
            self.assertEqual({run["run_id"] for run in data["runs"]}, {item[0] for item in ids})
            self.assertEqual(len({item[1] for item in ids}), 1)
            result = self.journal.review()
            self.assertEqual(len(result["pending"]), 1)
            self.assertEqual(result["failure_trends"]["run_count"], 16)
            self.assertEqual(result["failure_trends"]["usage"]["total_tokens"], 48)
            self.assertEqual(result["failure_trends"]["error_codes"], [
                {"error_code": "CONCURRENT_FAILURE", "count": 16}])
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.terminate()
                    worker.join(timeout=5)
            output.close()
            output.join_thread()

    def test_rotation_preserves_totals_recent_trend_and_immutable_history(self):
        observed, archives = [], {}
        with patch.object(evolution, "MAX_RECENT_RUNS", 3):
            for index in range(23):
                failed = index >= 10
                result = self.journal.record("rotating fixture", "failed" if failed else "completed", [
                    {"name": "fixture", "success": False, "error_code": "ROTATION_FAILURE"}] if failed else [],
                    {"input_tokens": 2, "output_tokens": 1})
                observed.append(result["run"]["run_id"])
                for path, content in archives.items():
                    self.assertEqual(path.read_bytes(), content)
                archives.update({path: path.read_bytes() for path in self.journal.path.parent.glob("runs-*.json")})
                data = json.loads(self.journal.path.read_text(encoding="utf-8"))
                self.assertLessEqual(len(data["runs"]), 3)
                self.assertLessEqual(self.journal.path.stat().st_size, evolution.MAX_JOURNAL_BYTES)
                self.assertEqual(data["totals"]["run_count"], index + 1)
        self.assertTrue(archives)
        all_runs = [run for content in archives.values() for run in json.loads(content)["runs"]] + data["runs"]
        self.assertEqual([run["run_id"] for run in all_runs], observed)
        self.assertEqual(sum(run["usage"]["total_tokens"] for run in all_runs), 69)
        # review depends only on the bounded current file, never the archives.
        original_read = Path.read_text
        def read_current(path, *args, **kwargs):
            if path in archives:
                raise AssertionError("review read archived history")
            return original_read(path, *args, **kwargs)
        with patch.object(Path, "read_text", read_current):
            trends = self.journal.review()["failure_trends"]
        self.assertEqual(trends["run_count"], 23)
        self.assertEqual(trends["failed_run_count"], 13)
        self.assertEqual(trends["status_counts"], {"completed": 10, "failed": 13})
        self.assertEqual(trends["usage"]["total_tokens"], 69)
        self.assertEqual(trends["error_codes"], [{"error_code": "ROTATION_FAILURE", "count": 13}])
        self.assertEqual(trends["recent_failure_rate"], 1.0)
        self.assertEqual(trends["previous_failure_rate"], 0.3)
        self.assertEqual(trends["trend"], "increased")
        self.assertEqual(trends["archived_run_count"] + trends["retained_run_count"], 23)

    def test_byte_limit_rotates_and_oversized_details_are_marked(self):
        with patch.object(evolution, "MAX_JOURNAL_BYTES", 22000):
            for index in range(5):
                self.failure(tool_calls=[{"name": "fixture", "success": False,
                                          "error_code": "LARGE", "result": "x" * 10000}])
                self.assertLessEqual(self.journal.path.stat().st_size, 22000)
        archives = list(self.journal.path.parent.glob("runs-*.json"))
        self.assertTrue(archives)
        for path in archives:
            self.assertLessEqual(path.stat().st_size, 22000)
        result = self.failure(tool_calls=[{"name": "fixture", "success": False,
                                          "error_code": "HUGE", "result": "界" * 300000}])
        run = result["run"]
        self.assertTrue(run["evidence_truncated"])
        self.assertTrue(run["failed_tools"][0]["details_truncated"])
        self.assertIn("TRUNCATED", run["failed_tools"][0]["details"])
        self.assertLessEqual(evolution._journal_size(run), evolution.MAX_RUN_BYTES)
        self.assertEqual(run, json.loads(self.journal.path.read_text(encoding="utf-8"))["runs"][-1])

    def test_archive_collision_never_overwrites_and_write_failure_keeps_current(self):
        self.journal.record("first", "completed", [], {})
        old = self.journal.path.read_bytes()
        payload = {"schema_version": 1, "runs": json.loads(old)["runs"]}
        digest = evolution.hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        collision = self.journal.path.with_name("runs-" + digest + ".json")
        collision.write_text("existing immutable evidence", encoding="utf-8")
        with patch.object(evolution, "MAX_RECENT_RUNS", 1):
            self.journal.record("second", "completed", [], {})
        self.assertEqual(collision.read_text(encoding="utf-8"), "existing immutable evidence")
        self.assertEqual(json.loads(self.journal.path.with_name("runs-" + digest + "-1.json").read_text())["runs"],
                         json.loads(old)["runs"])
        previous = self.journal.path.read_bytes()
        with patch.object(evolution, "MAX_RECENT_RUNS", 1), \
                patch.object(evolution, "_exclusive_json", side_effect=OSError("archive unavailable")):
            with self.assertRaises(OSError):
                self.journal.record("third", "completed", [], {})
        self.assertEqual(self.journal.path.read_bytes(), previous)
        self.assertEqual(self.journal.review()["failure_trends"]["run_count"], 2)
        self.assertEqual(list(self.journal.path.parent.glob("*.tmp")), [])

    def test_retry_after_archive_publication_reuses_chunk_without_duplicate_history(self):
        first = self.journal.record("first", "completed", [], {})
        before = self.journal.path.read_bytes()
        original = evolution._write_json
        def fail_current(path, value):
            if path == self.journal.path:
                raise OSError("interrupted after archive publication")
            return original(path, value)
        with patch.object(evolution, "MAX_RECENT_RUNS", 1):
            with patch.object(evolution, "_write_json", fail_current):
                with self.assertRaises(OSError):
                    self.journal.record("interrupted", "completed", [], {})
            archives = {path: path.read_bytes() for path in self.journal.path.parent.glob("runs-*.json")}
            self.assertEqual(len(archives), 1)
            self.assertEqual(self.journal.path.read_bytes(), before)
            final = self.journal.record("retry", "completed", [], {})
        self.assertEqual(final["failure_trends"]["run_count"], 2)
        self.assertEqual(set(self.journal.path.parent.glob("runs-*.json")), set(archives))
        for path, content in archives.items():
            self.assertEqual(path.read_bytes(), content)
            self.assertEqual(json.loads(content)["runs"][0]["run_id"], first["run"]["run_id"])

    def test_dedup_cache_eviction_keeps_approved_and_rejected_tombstones(self):
        for action in ("approve", "forget"):
            with self.subTest(action=action), patch.object(evolution, "MAX_LESSONS", 1), \
                    patch.object(evolution, "MAX_RECENT_RUNS", 1):
                journal = evolution.EvolutionJournal(self.root, "evicted-" + action)
                first = journal.record("reviewed failure", "failed", [], {})
                lesson_id = first["run"]["lesson_id"]
                getattr(journal.store, action)(lesson_id)
                other = journal.record("different failure", "failed", [], {})
                journal.store.forget(other["run"]["lesson_id"])
                data = json.loads(journal.path.read_text(encoding="utf-8"))
                self.assertEqual(len(data["lessons"]), 1)
                journal = evolution.EvolutionJournal(self.root, "evicted-" + action)
                repeated = journal.record("reviewed failure", "failed", [], {})
                self.assertEqual(repeated["run"]["lesson_id"], lesson_id)
                self.assertEqual(repeated["pending"], [])

    def test_legacy_journal_migrates_once_and_invalid_schema_is_preserved(self):
        self.failure()
        data = json.loads(self.journal.path.read_text(encoding="utf-8"))
        legacy = {"schema_version": 1, "runs": data["runs"], "lessons": data["lessons"]}
        self.journal.path.write_text(json.dumps(legacy), encoding="utf-8")
        self.assertEqual(self.journal.review()["failure_trends"]["run_count"], 1)
        self.failure()
        self.assertEqual(self.journal.review()["failure_trends"]["run_count"], 2)
        for broken in ({"schema_version": 2, "runs": [], "lessons": {}},
                       {**legacy, "runs": [None]}, {**legacy, "schema_version": 99}):
            with self.subTest(broken=broken):
                content = json.dumps(broken)
                self.journal.path.write_text(content, encoding="utf-8")
                with self.assertRaises(ValueError):
                    self.failure()
                self.assertEqual(self.journal.path.read_text(encoding="utf-8"), content)

    def test_lock_has_timeout_review_consistency_and_exception_safe_release(self):
        self.journal.record("first", "completed", [], {})
        with self.journal._locked(), patch.object(evolution, "JOURNAL_LOCK_TIMEOUT", 0.1):
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self.journal.review)
                with self.assertRaises(TimeoutError):
                    future.result(timeout=3)
        entered, release = threading.Event(), threading.Event()
        original_write = evolution._write_json
        def delayed_write(path, data):
            if path == self.journal.path:
                entered.set()
                if not release.wait(5):
                    raise TimeoutError("test write release timed out")
            return original_write(path, data)
        with ThreadPoolExecutor(max_workers=2) as pool, patch.object(evolution, "_write_json", delayed_write):
            write = pool.submit(self.journal.record, "second", "completed", [], {})
            try:
                self.assertTrue(entered.wait(5))
                review = pool.submit(self.journal.review)
                time.sleep(0.05)
                self.assertFalse(review.done())
            finally:
                release.set()
            self.assertEqual(write.result(timeout=5)["failure_trends"]["run_count"], 2)
            self.assertEqual(review.result(timeout=5)["failure_trends"]["run_count"], 2)
        before = self.journal.path.read_bytes()
        with patch.object(evolution, "_write_json", side_effect=OSError("write failed")):
            with self.assertRaises(OSError):
                self.journal.record("interrupted", "completed", [], {})
        self.assertEqual(before, self.journal.path.read_bytes())
        self.assertEqual(self.journal.record("recovered", "completed", [], {})["failure_trends"]["run_count"], 3)

    def test_journal_and_lock_and_directory_symlinks_are_rejected(self):
        target = self.root / "outside.json"
        target.write_text("preserve target", encoding="utf-8")
        for name in ("runs.json", "journal.lock"):
            path = self.journal.path.with_name(name)
            try:
                path.symlink_to(target)
            except OSError as error:
                if getattr(error, "winerror", None) == 1314:
                    self.skipTest("Windows symlink privilege unavailable; reparse rejection tested separately")
                raise
            try:
                with self.assertRaises(ValueError):
                    self.journal.record("unsafe", "completed", [], {})
                with self.assertRaises(ValueError):
                    self.journal.review()
                self.assertEqual(target.read_text(encoding="utf-8"), "preserve target")
            finally:
                path.unlink()
        link = self.root / "alias"
        link.symlink_to(self.root, target_is_directory=True)
        try:
            with self.assertRaises(ValueError):
                evolution.EvolutionJournal(link, "unit")
        finally:
            link.unlink()

    def test_windows_reparse_attributes_are_rejected_without_following(self):
        from types import SimpleNamespace
        original = Path.lstat
        for unsafe in (self.journal.path, self.journal.lock_path,
                       self.journal.path.parent, self.journal.path.parent / "fingerprints"):
            def lstat(path, *args, **kwargs):
                if path == unsafe:
                    return SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=0x400)
                return original(path, *args, **kwargs)
            with self.subTest(path=unsafe), patch.object(Path, "lstat", lstat):
                with self.assertRaises(ValueError):
                    self.journal.review()

    @unittest.skipUnless(os.name == "nt", "Windows junction test")
    def test_windows_directory_junction_is_rejected(self):
        outside = self.root / "outside"
        outside.mkdir()
        linked_root = self.root / "linked-root"
        linked_root.mkdir()
        junction = linked_root / ".agent_evolution"
        result = subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(junction), str(outside)],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        try:
            with self.assertRaises(ValueError):
                evolution.EvolutionJournal(linked_root, "unit")
            self.assertEqual(list(outside.iterdir()), [])
        finally:
            junction.rmdir()


class GoldenReportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="evolution-report-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_real_offline_checks_schema_and_repeat_without_mutating_configuration(self):
        configuration = Path(evolution.__file__).parent / "config.yaml"
        before = configuration.read_bytes()
        report, path = evolution.run_golden_checks(self.root)
        self.assertEqual(report["scope"], evolution.SCOPE)
        self.assertTrue(report["offline"])
        self.assertEqual(report["total"], 7)
        self.assertEqual(report["failed"], sum(case["status"] == "failed" for case in report["cases"]))
        self.assertEqual(report["pass_rate"], report["passed"] / report["total"])
        self.assertEqual(set(case["id"] for case in report["cases"]), set(case[0] for case in evolution._CASES))
        for case in report["cases"]:
            self.assertIn(case["status"], {"passed", "failed"})
            self.assertIsInstance(case["details"], dict)
            self.assertGreaterEqual(case["duration"], 0)
        self.assertEqual(len(report["dimensions"]), 6)
        self.assertEqual(sum(dimension["failed"] for dimension in report["dimensions"].values()), report["failed"])
        self.assertEqual(report, json.loads(path.read_text(encoding="utf-8")))
        self.assertEqual(report, json.loads(path.with_name("latest.json").read_text(encoding="utf-8")))
        self.assertEqual(report["diff"]["compared_case_ids"], [])
        saved = path.read_bytes()
        second, second_path = evolution.run_golden_checks(self.root)
        self.assertEqual(second["failed"], sum(case["status"] == "failed" for case in second["cases"]))
        self.assertNotEqual(path, second_path)
        self.assertEqual(saved, path.read_bytes())
        self.assertEqual(second["diff"]["previous_report_id"], report["report_id"])
        self.assertEqual(set(second["diff"]["compared_case_ids"]), {case["id"] for case in report["cases"]})
        expected_diff = evolution._diff(report, second["cases"])
        self.assertEqual(second["diff"], expected_diff)
        self.assertEqual(before, configuration.read_bytes())
        self.assertEqual(list(path.parent.glob("*.tmp")), [])

    def test_diff_reports_only_matching_case_ids_and_preserves_history(self):
        states = {}
        def fixture(case_id, dimension, function, root):
            return {"id": case_id, "dimension": dimension, "status": states.get(case_id, "passed"),
                    "details": {"fixture": True}, "duration": 0.0}
        with patch.object(evolution, "_run_case", side_effect=fixture):
            first, first_path = evolution.run_golden_checks(self.root)
            saved = first_path.read_bytes()
            states["tool_allowlist"] = "failed"
            second, second_path = evolution.run_golden_checks(self.root)
            self.assertEqual(second["diff"]["regressions"], ["tool_allowlist"])
            self.assertEqual(second["failed"], 1)
            self.assertAlmostEqual(second["pass_rate"], 6 / 7)
            states.clear()
            third, _ = evolution.run_golden_checks(self.root)
            self.assertEqual(third["diff"]["recoveries"], ["tool_allowlist"])
            self.assertEqual(saved, first_path.read_bytes())
            cases = (("brand_new_case", "new_dimension", lambda root: {}),)
            states["brand_new_case"] = "failed"
            with patch.object(evolution, "_CASES", cases):
                fourth, _ = evolution.run_golden_checks(self.root)
            self.assertEqual(fourth["diff"]["regressions"], [])
            self.assertEqual(fourth["diff"]["recoveries"], [])
            self.assertEqual(fourth["diff"]["compared_case_ids"], [])
            self.assertEqual(len(list(first_path.parent.glob("report-*.json"))), 4)

    def test_worker_exception_is_failed_and_report_is_redacted(self):
        secret = "golden-report-exception-secret-6fab14"
        with patch.dict(os.environ, {"EVOLUTION_API_KEY": secret}), \
                patch.object(evolution.subprocess, "run", side_effect=RuntimeError("api_key=inline-secret " + secret)):
            report, path = evolution.run_golden_checks(self.root)
        self.assertEqual(report["failed"], 7)
        self.assertEqual(report["pass_rate"], 0.0)
        for case in report["cases"]:
            self.assertEqual(case["status"], "failed")
            self.assertEqual(case["details"]["error_type"], "RuntimeError")
        for content in (json.dumps(report), path.read_text(encoding="utf-8"), path.with_name("latest.json").read_text(encoding="utf-8")):
            self.assertNotIn(secret, content)
            self.assertNotIn("inline-secret", content)

    def test_worker_nonzero_malformed_missing_and_timeout_cannot_pass(self):
        import subprocess
        from types import SimpleNamespace
        variants = [SimpleNamespace(returncode=2, stderr="fixture error"),
                    SimpleNamespace(returncode=0, stderr=""), subprocess.TimeoutExpired("fixture", 40)]
        for index, variant in enumerate(variants):
            with self.subTest(index=index):
                setting = {"side_effect": variant} if isinstance(variant, Exception) else {"return_value": variant}
                with patch.object(evolution.subprocess, "run", **setting):
                    result = evolution._run_case("tool_allowlist", "safety", None, self.root / str(index))
                self.assertEqual(result["status"], "failed")
                self.assertTrue(result["details"]["error_type"])

    def test_worker_malformed_outcome_cannot_pass(self):
        from types import SimpleNamespace
        variants = ("broken", json.dumps({"status": "passed", "details": "invalid"}),
                    json.dumps({"status": "skipped", "details": {}}))
        for index, content in enumerate(variants):
            root = self.root / f"malformed-{index}"
            def fake_run(argv, **kwargs):
                Path(argv[-1]).write_text(content, encoding="utf-8")
                return SimpleNamespace(returncode=0, stderr="")
            with self.subTest(index=index), patch.object(evolution.subprocess, "run", side_effect=fake_run):
                result = evolution._run_case("tool_allowlist", "safety", None, root)
                self.assertEqual(result["status"], "failed")

    def test_worker_environment_does_not_inherit_credentials_or_project_roots(self):
        from types import SimpleNamespace
        def fake_run(argv, **kwargs):
            environment = kwargs["env"]
            self.assertNotIn("DEEPSEEK_API_KEY", environment)
            self.assertNotIn("AGENT_PROJECT_ROOTS", environment)
            self.assertNotIn("AGENT_PROVIDER", environment)
            self.assertEqual(environment["AGENT_WORKSPACE"], str(self.root / "worker" / "workspace"))
            self.assertEqual(kwargs["cwd"], self.root / "worker")
            self.assertEqual(environment["PYTHONDONTWRITEBYTECODE"], "1")
            settings = json.loads(Path(environment["AGENT_CONFIG"]).read_text(encoding="utf-8"))
            self.assertEqual(settings["agent"]["project_roots"], [])
            self.assertEqual(settings["agent"]["skill_roots"], [])
            Path(argv[-1]).write_text(json.dumps({"status": "passed", "details": {"fixture": True}}), encoding="utf-8")
            return SimpleNamespace(returncode=0, stderr="")
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "must-not-be-inherited", "AGENT_PROJECT_ROOTS": "private-root", "AGENT_PROVIDER": "live"}), \
                patch.object(evolution.subprocess, "run", side_effect=fake_run):
            outcome = evolution._run_case("tool_allowlist", "safety", None, self.root / "worker")
        self.assertEqual(outcome["status"], "passed", outcome)

    def test_history_name_collision_never_overwrites_old_report(self):
        from datetime import datetime, timezone
        from types import SimpleNamespace
        frozen = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
        with patch.object(evolution, "datetime") as clock, \
                patch.object(evolution.uuid, "uuid4", side_effect=[SimpleNamespace(hex="a" * 32), SimpleNamespace(hex="a" * 32), SimpleNamespace(hex="b" * 32)]), \
                patch.object(evolution.subprocess, "run", side_effect=RuntimeError("fixture")):
            clock.now.return_value = frozen
            _, first = evolution.run_golden_checks(self.root)
            previous_bytes = first.read_bytes()
            report, second = evolution.run_golden_checks(self.root)
        self.assertNotEqual(first, second)
        self.assertEqual(first.read_bytes(), previous_bytes)
        self.assertEqual(report["report_id"], frozen.strftime("%Y%m%dT%H%M%S.%fZ") + "-" + "b" * 32)
        self.assertEqual(json.loads(second.read_text(encoding="utf-8")), report)

    def test_previous_report_with_invalid_json_has_explicit_baseline_error(self):
        with patch.object(evolution.subprocess, "run", side_effect=RuntimeError("fixture")):
            first, path = evolution.run_golden_checks(self.root)
            path.with_name("latest.json").write_text("broken", encoding="utf-8")
            report, _ = evolution.run_golden_checks(self.root)
        self.assertTrue(report["baseline_error"])
        self.assertEqual(report["diff"]["compared_case_ids"], [])

    def test_malformed_baseline_case_ids_do_not_crash_the_next_report(self):
        with patch.object(evolution.subprocess, "run", side_effect=RuntimeError("fixture")):
            first, path = evolution.run_golden_checks(self.root)
            for cases in ([{"id": [], "status": "passed"}],
                          [{"id": "duplicate", "status": "passed"}, {"id": "duplicate", "status": "failed"}]):
                baseline = {**first, "cases": cases}
                path.with_name("latest.json").write_text(json.dumps(baseline), encoding="utf-8")
                report, _ = evolution.run_golden_checks(self.root)
                self.assertTrue(report["baseline_error"])
                self.assertEqual(report["failed"], 7)
                self.assertEqual(report["diff"]["compared_case_ids"], [])

    def test_worker_catches_assertion_with_actual_failure(self):
        def fail(root):
            unittest.TestCase().assertEqual(2 + 2, 5)
        path = self.root / "outcome.json"
        with patch.object(evolution, "_CASES", (("broken", "fixture", fail),)):
            # Do not install a persistent audit hook in the test runner itself.
            with patch.object(evolution.sys, "addaudithook"):
                evolution._worker("broken", self.root, path)
        result = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["details"]["error_type"], "AssertionError")


if __name__ == "__main__":
    unittest.main(verbosity=2)
