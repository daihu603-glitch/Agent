"""Acceptance must prove the right test, scope and exact code/artifact version."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

import yaml

from execution_policy import authorization_scope
import tools
import tools_requirements as req
from tools_delivery import check_delivery_gate


class AcceptanceEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="evidence-tests-", dir=tools.WORKSPACE)
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.enterContext(authorization_scope(lambda operation: True))
        (self.root / "src").mkdir()
        (self.root / "src/main.c").write_text("int version = 1;\n", encoding="utf-8")
        (self.root / "src/helper.c").write_text("int helper = 1;\n", encoding="utf-8")
        (self.root / "firmware.bin").write_bytes(b"MOCK UNIT TEST FIRMWARE")
        self.path = self.root / "requirements.yaml"
        self.evidence = self.root / "evidence.json"
        self.spec = {"schema_version": 1, "baseline_status": "approved",
                     "project": {"name": "unit-fixture", "platform": "stm32", "requirement_baseline": "1.0",
                                 "source_dir": "src", "artifacts": ["firmware.bin"]},
                     "requirements": [{"id": "FR-001", "title": "版本检查", "acceptance": "100 次检查无错误", "method": "hil_test",
                                       "trace": {"design": ["design.md"], "code": ["src/main.c"], "tests": ["test-version"]}}]}
        self.save_spec()

    def save_spec(self):
        self.path.write_text(yaml.safe_dump(self.spec, allow_unicode=True), encoding="utf-8")

    def document(self, **overrides):
        document = req.build_evidence_document(self.path, self.spec, ["FR-001"], scope="device", reporter="unit-fixture-only",
                    run_id="unit-001", checks=[{"name": "version checks", "status": "PASS"}],
                    identity={"device_id": "MOCK-DEVICE-NOT-HARDWARE", "source_revision": "unit-revision-1"},
                    evidence_paths=[str(self.evidence)])
        document.update(overrides)
        return document

    def record(self, document=None):
        self.evidence.write_text(json.dumps(document if document is not None else self.document(), ensure_ascii=False), encoding="utf-8")
        return req.record_acceptance_result(str(self.path), "FR-001", "pass", str(self.evidence))

    def test_physical_fixture_with_version_binding_is_valid(self):
        self.assertIn("已记录", self.record())
        self.assertTrue(check_delivery_gate(str(self.path)).startswith("DELIVERY_PASS"))

    def test_fail_report_cannot_be_recorded_as_pass(self):
        self.assertIn("不是 PASS", self.record(self.document(status="FAIL")))
        self.assertFalse((self.root / "acceptance_results.yaml").exists())

    def test_local_simulation_cannot_prove_hil(self):
        self.assertIn("不能证明 hil_test", self.record(self.document(scope="local_simulation")))

    def test_local_simulation_cannot_prove_customer(self):
        self.spec["requirements"][0]["method"] = "customer_test"
        self.save_spec()
        self.assertIn("不能证明 customer_test", self.record(self.document(scope="local_simulation")))

    def test_local_bench_is_allowed_with_explicit_scope(self):
        self.spec["requirements"][0]["method"] = "bench_test"
        self.spec["project"]["artifacts"] = []
        self.save_spec()
        self.assertIn("已记录", self.record(self.document(scope="local_simulation", identity={})))

    def test_missing_device_identity_rejected(self):
        self.assertIn("identity.device_id", self.record(self.document(identity={})))

    def test_physical_without_artifacts_rejected(self):
        self.spec["project"]["artifacts"] = []
        self.save_spec()
        self.assertIn("project.artifacts", self.record())

    def test_wrong_requirement_or_method_rejected(self):
        for override in ({"requirement_ids": ["FR-999"]}, {"method": "analysis"}):
            with self.subTest(override=override):
                self.assertNotIn("已记录", self.record(self.document(**override)))

    def test_checks_must_be_nonempty_and_all_pass(self):
        for checks in ([], [{"name": "version", "status": "FAIL"}], [{"name": "version", "status": "SKIP"}]):
            with self.subTest(checks=checks):
                self.assertIn("checks", self.record(self.document(checks=checks)))

    def test_old_or_incomplete_metadata_rejected(self):
        for field in ("schema_version", "source_sha256", "artifact_sha256", "requirement_sha256", "reporter", "run_id", "recorded_at"):
            with self.subTest(field=field):
                document = self.document()
                document.pop(field)
                self.assertNotIn("已记录", self.record(document))

    def test_plain_log_cannot_prove_acceptance(self):
        self.evidence.write_text("PASS 100 tests\n", encoding="utf-8")
        result = req.record_acceptance_result(str(self.path), "FR-001", "pass", str(self.evidence))
        self.assertIn("结构化 JSON", result)

    def test_source_edit_invalidates_and_stale_report_cannot_be_rerecorded(self):
        original = self.document()
        self.assertIn("已记录", self.record(original))
        (self.root / "src/main.c").write_text("int version = 2;\n", encoding="utf-8")
        self.assertIn("内容已变化", check_delivery_gate(str(self.path)))
        self.assertIn("未绑定当前源码", self.record(original))

    def test_untraced_source_edit_is_detected(self):
        self.assertIn("已记录", self.record())
        (self.root / "src/helper.c").write_text("int helper = 2;\n", encoding="utf-8")
        self.assertIn("内容已变化", check_delivery_gate(str(self.path)))

    def test_new_source_file_is_detected(self):
        original = self.document()
        self.assertIn("已记录", self.record(original))
        (self.root / "src/new.c").write_text("int new_feature = 1;\n", encoding="utf-8")
        self.assertIn("文件清单已变化", check_delivery_gate(str(self.path)))
        self.assertNotIn("已记录", self.record(original))

    def test_deleted_untraced_source_cannot_reuse_report(self):
        original = self.document()
        self.assertIn("已记录", self.record(original))
        (self.root / "src/helper.c").unlink()
        self.assertIn("文件清单已变化", check_delivery_gate(str(self.path)))
        self.assertIn("源码快照清单已变化", self.record(original))

    def test_firmware_edit_invalidates_acceptance(self):
        original = self.document()
        self.assertIn("已记录", self.record(original))
        (self.root / "firmware.bin").write_bytes(b"CHANGED MOCK FIRMWARE")
        self.assertIn("artifact:firmware.bin", check_delivery_gate(str(self.path)))
        self.assertIn("未绑定当前源码/产物版本", self.record(original))

    def test_missing_source_file_is_rejected(self):
        (self.root / "src/main.c").unlink()
        self.evidence.write_text("{}", encoding="utf-8")
        result = req.record_acceptance_result(str(self.path), "FR-001", "pass", str(self.evidence))
        self.assertIn("绑定文件不存在", result)

    def test_portable_validation_uses_bundled_bytes_only(self):
        self.assertIn("已记录", self.record())
        result = req._load_results(self.path)["results"]["FR-001"]
        assets = {key: path.read_bytes() for key, path in req.acceptance_assets(self.path, self.spec, self.spec["requirements"][0], result).items()}
        self.assertEqual(req.portable_acceptance_issues(self.spec, self.spec["requirements"][0], result, assets), [])
        damaged = dict(assets)
        damaged["artifact:firmware.bin"] = b"wrong image"
        self.assertTrue(req.portable_acceptance_issues(self.spec, self.spec["requirements"][0], result, damaged))
        del assets["source:src/main.c"]
        self.assertTrue(req.portable_acceptance_issues(self.spec, self.spec["requirements"][0], result, assets))

    def test_explicit_evidence_scope_is_enforced(self):
        self.spec["requirements"][0].update(method="bench_test", evidence_scope="device")
        self.save_spec()
        self.assertIn("evidence_scope", self.record(self.document(scope="local_simulation")))

    def test_source_references_can_include_symbols(self):
        self.spec["requirements"][0]["trace"]["code"] = ["src/main.c#version", "src/helper.c::helper"]
        self.save_spec()
        self.assertIn("已记录", self.record())

    def test_invalid_scope_object_fails_closed(self):
        self.assertNotIn("已记录", self.record(self.document(scope=["device"])))


if __name__ == "__main__":
    unittest.main(verbosity=2)
