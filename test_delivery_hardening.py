"""Delivery packages must be portable, complete, version-bound and credential-free."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest.mock import patch

import yaml

import tools
import tools_delivery as delivery
import tools_requirements as requirements
from execution_policy import authorization_scope


class DeliveryHardeningTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="delivery-tests-", dir=tools.WORKSPACE)
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "main.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")
        self.spec_path = self.root / "requirements.yaml"
        self.spec = {"schema_version": 1, "baseline_status": "approved",
                     "project": {"name": "audit", "platform": "stm32", "requirement_baseline": "1.0", "source_dir": "source"},
                     "requirements": [{"id": "FR-001", "title": "Protocol bench", "acceptance": "100 checks with 0 errors", "method": "bench_test",
                                       "trace": {"design": ["design.md"], "code": ["source/main.c"], "tests": ["TEST-100"]}}]}
        self.evidence = self.root / "bench.json"
        self.refresh_acceptance()
        self.authorization = authorization_scope(lambda operation: True)
        self.authorization.__enter__()
        self.addCleanup(self.authorization.__exit__, None, None, None)

    def refresh_acceptance(self):
        self.spec_path.write_text(yaml.safe_dump(self.spec, allow_unicode=True), encoding="utf-8")
        report = requirements.build_evidence_document(self.spec_path, self.spec, ["FR-001"], scope="local_simulation",
                                                      reporter="offline-test", run_id="test-run", checks=[{"name": "100 checks", "status": "PASS"}],
                                                      evidence_paths=[str(self.evidence)])
        self.evidence.write_text(json.dumps(report), encoding="utf-8")
        with authorization_scope(lambda operation: True):
            recorded = requirements.record_acceptance_result(str(self.spec_path), "FR-001", "pass", str(self.evidence))
        self.assertIn("已记录", recorded)

    def package(self, version="1.2.3", source=None, **options):
        output = self.root / "release"
        def safe_path(relative):
            path = (self.root / relative).resolve()
            if not path.is_relative_to(self.root):
                raise ValueError("outside test root")
            return path
        with patch.object(delivery, "_safe_path", side_effect=safe_path):
            result = delivery.package_delivery(str(self.spec_path), version, str(source or self.source), output_dir=str(output), **options)
        return result, output / f"audit-{version}.zip"

    def rewrite(self, path, mutate):
        with zipfile.ZipFile(path) as archive:
            entries = {name: archive.read(name) for name in archive.namelist()}
        root = next(name.split("/", 1)[0] for name in entries)
        manifest = json.loads(entries[root + "/manifest.json"])
        mutate(entries, manifest, root)
        for item in manifest["files"]:
            data = entries.get(root + "/" + item["path"])
            if data is not None:
                item.update(bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
        manifest["total_bytes"] = sum(item["bytes"] for item in manifest["files"])
        entries[root + "/manifest.json"] = json.dumps(manifest).encode()
        checksums = {item["path"]: item["sha256"] for item in manifest["files"]}
        checksums["manifest.json"] = hashlib.sha256(entries[root + "/manifest.json"]).hexdigest()
        entries[root + "/SHA256SUMS.txt"] = "\n".join(f"{digest}  {name}" for name, digest in checksums.items()).encode() + b"\n"
        with zipfile.ZipFile(path, "w") as archive:
            for name, data in entries.items():
                archive.writestr(name, data)
        path.with_suffix(".zip.sha256").write_text(delivery._sha256(path) + "  " + path.name, encoding="utf-8")

    def test_patch_versions_create_distinct_archives(self):
        result, first = self.package("1.2.3")
        self.assertIn("交付包已生成", result)
        result, second = self.package("1.2.4")
        self.assertIn("交付包已生成", result)
        self.assertNotEqual(first, second)
        self.assertTrue(first.is_file() and second.is_file())

    def test_portable_verification_does_not_need_original_files(self):
        result, path = self.package()
        self.assertIn("交付包已生成", result)
        self.source.rename(self.root / "moved-source")
        self.evidence.unlink()
        self.spec_path.unlink()
        self.assertIn("校验通过", delivery.verify_delivery_package(str(path)))

    def test_excludes_env_private_keys_and_vcs(self):
        (self.source / ".env").write_text("UNSHIPPABLE=example", encoding="utf-8")
        (self.source / ".env.production").write_text("UNSHIPPABLE=example", encoding="utf-8")
        (self.source / "private.key").write_text("not-a-real-key", encoding="utf-8")
        (self.source / ".git").mkdir()
        (self.source / ".git" / "config").write_text("private remote", encoding="utf-8")
        result, path = self.package()
        self.assertIn("交付包已生成", result)
        with zipfile.ZipFile(path) as archive:
            self.assertFalse(any(any(part in {".env", ".env.production", "private.key", ".git"} for part in Path(name).parts) for name in archive.namelist()))

    def test_secret_content_blocks_package_without_echoing_secret(self):
        secret = "sk-" + "z" * 24
        (self.source / "settings.txt").write_text(secret, encoding="utf-8")
        result, path = self.package()
        self.assertIn("敏感内容", result)
        self.assertNotIn(secret, result)
        self.assertFalse(path.exists())

    def test_sensitive_only_payload_rejected(self):
        source = self.root / "sensitive"
        source.mkdir()
        (source / ".env").write_text("dummy", encoding="utf-8")
        result, path = self.package(source=source)
        self.assertIn("payload 为空", result)
        self.assertFalse(path.exists())

    def test_output_nested_inside_source_rejected(self):
        with patch.object(delivery, "_safe_path", return_value=self.source / "release" / "audit-1.2.3"):
            result = delivery.package_delivery(str(self.spec_path), "1.2.3", str(self.source))
        self.assertIn("不得位于", result)

    def test_reparse_directory_rejected(self):
        linked = self.source / "linked-dir"
        linked.mkdir()
        with patch.object(delivery, "_is_reparse", side_effect=lambda path: path == linked):
            result, path = self.package()
        self.assertIn("junction", result)
        self.assertFalse(path.exists())

    def test_unverified_binary_payload_rejected(self):
        binary = self.root / "unknown.bin"
        binary.write_bytes(b"unverified-firmware")
        result, path = self.package(source=binary)
        self.assertIn("没有绑定已验收版本", result)
        self.assertFalse(path.exists())

    def test_verifier_rejects_empty_old_manifest(self):
        path = self.root / "empty.zip"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("audit/manifest.json", json.dumps({"files": [], "delivery_gate": "PASS"}))
        path.with_suffix(".zip.sha256").write_text(delivery._sha256(path) + "  " + path.name, encoding="utf-8")
        self.assertIn("校验失败", delivery.verify_delivery_package(str(path)))

    def test_unlisted_extra_file_rejected_even_with_fresh_outer_hash(self):
        result, path = self.package()
        self.assertIn("交付包已生成", result)
        self.rewrite(path, lambda entries, manifest, root: entries.update({root + "/payload/extra.txt": b"not in manifest"}))
        self.assertIn("未列入清单", delivery.verify_delivery_package(str(path)))

    def test_evidence_failure_rejected_after_all_checksums_recomputed(self):
        result, path = self.package()
        self.assertIn("交付包已生成", result)
        def mutate(entries, manifest, root):
            mapping = manifest["verification_assets"]["FR-001"]
            relative = next(value for key, value in mapping.items() if key.startswith("evidence:"))
            document = json.loads(entries[root + "/" + relative])
            document["status"] = "FAIL"
            entries[root + "/" + relative] = json.dumps(document).encode()
        self.rewrite(path, mutate)
        self.assertIn("校验失败", delivery.verify_delivery_package(str(path)))

    def test_missing_source_asset_rejected(self):
        result, path = self.package()
        self.assertIn("交付包已生成", result)
        def mutate(entries, manifest, root):
            mapping = manifest["verification_assets"]["FR-001"]
            relative = next(value for key, value in mapping.items() if key.startswith("source:"))
            del entries[root + "/" + relative]
            manifest["files"] = [item for item in manifest["files"] if item["path"] != relative]
        self.rewrite(path, mutate)
        self.assertIn("校验失败", delivery.verify_delivery_package(str(path)))

    def test_duplicate_zip_entries_rejected(self):
        result, path = self.package()
        self.assertIn("交付包已生成", result)
        with warnings.catch_warnings(), zipfile.ZipFile(path, "a") as archive:
            warnings.simplefilter("ignore", UserWarning)
            archive.writestr("audit-1.2.3/payload/source/main.c", b"duplicate")
        path.with_suffix(".zip.sha256").write_text(delivery._sha256(path) + "  " + path.name, encoding="utf-8")
        self.assertIn("重复文件", delivery.verify_delivery_package(str(path)))

    def test_debug_package_cannot_pass_formal_verification(self):
        (self.root / "acceptance_results.yaml").write_text("results: {}", encoding="utf-8")
        result, path = self.package(allow_incomplete=True)
        self.assertIn("交付包已生成", result)
        self.assertIn("非正式交付门禁", delivery.verify_delivery_package(str(path)))

    def test_verifier_streams_source_snapshots(self):
        result, path = self.package()
        self.assertIn("交付包已生成", result)
        original_read = zipfile.ZipFile.read
        def bounded_read(archive, member, *args, **kwargs):
            name = member.filename if isinstance(member, zipfile.ZipInfo) else member
            if str(name).endswith("/main.c"):
                raise AssertionError("source snapshot must use streaming digest")
            return original_read(archive, member, *args, **kwargs)
        with patch.object(zipfile.ZipFile, "read", new=bounded_read):
            self.assertIn("校验通过", delivery.verify_delivery_package(str(path)))

    def test_apk_embedded_sensitive_asset_rejected(self):
        apk = self.root / "application.apk"
        with zipfile.ZipFile(apk, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("assets/.env", "DUMMY=value")
        self.spec["project"]["artifacts"] = ["application.apk"]
        self.refresh_acceptance()
        result, path = self.package(source=apk)
        self.assertIn("应用包包含敏感文件", result)
        self.assertFalse(path.exists())

    def test_valid_bound_apk_is_scanned_and_verifiable(self):
        apk = self.root / "application.apk"
        with zipfile.ZipFile(apk, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("assets/config.json", '{"name":"demo"}')
            archive.writestr("classes.dex", b"safe-test-placeholder")
        self.spec["project"]["artifacts"] = ["application.apk"]
        self.refresh_acceptance()
        result, path = self.package(source=apk)
        self.assertIn("交付包已生成", result)
        self.assertIn("校验通过", delivery.verify_delivery_package(str(path)))

    def test_public_pem_certificate_can_be_delivered(self):
        (self.source / "public.pem").write_text("-----BEGIN CERTIFICATE-----\nPUBLIC-TEST-PLACEHOLDER\n-----END CERTIFICATE-----\n", encoding="utf-8")
        result, path = self.package()
        self.assertIn("交付包已生成", result)
        self.assertIn("校验通过", delivery.verify_delivery_package(str(path)))

    def test_pem_private_key_content_is_rejected(self):
        (self.source / "client.pem").write_text("-----BEGIN PRIVATE KEY-----\nPRIVATE-TEST-PLACEHOLDER\n-----END PRIVATE KEY-----\n", encoding="utf-8")
        result, path = self.package()
        self.assertIn("敏感内容", result)
        self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
