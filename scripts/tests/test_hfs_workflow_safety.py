from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
FORMAL_WORKFLOW = REPO_ROOT / ".github/workflows/deploy-hfs-formal.yml"
ARTIFACT_WORKFLOW = REPO_ROOT / ".github/workflows/publish-dify-runtime-artifact.yml"
PRODUCER_WORKFLOW = REPO_ROOT / ".github/workflows/produce-dify-runtime.yml"
OFFICIAL_PRODUCER_WORKFLOW = REPO_ROOT / ".github/workflows/produce-dify-runtime-official.yml"
OFFICIAL_OVERLAY_PATCH = REPO_ROOT / "docker/patches/legacy-wrapper-official-images.patch"


class WorkflowSafetyContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.formal = FORMAL_WORKFLOW.read_text(encoding="utf-8")
        cls.artifact = ARTIFACT_WORKFLOW.read_text(encoding="utf-8")
        cls.producer = PRODUCER_WORKFLOW.read_text(encoding="utf-8")
        cls.official_producer = OFFICIAL_PRODUCER_WORKFLOW.read_text(encoding="utf-8")

    def test_formal_requires_independent_factory_reboot_confirmation(self) -> None:
        self.assertIn("confirm_factory_reboot:", self.formal)
        self.assertIn(
            "CONFIRM_FACTORY_REBOOT: ${{ inputs.confirm_factory_reboot }}", self.formal
        )
        self.assertIn('[[ "$CONFIRM_FACTORY_REBOOT" == FACTORY_REBOOT ]]', self.formal)

    def test_formal_requires_verified_artifact_binding_before_reboot(self) -> None:
        self.assertIn("confirm_artifact_binding:", self.formal)
        self.assertIn('[[ "$CONFIRM_ARTIFACT_BINDING" == BIND_ARTIFACT ]]', self.formal)
        binding = self.formal.index("scripts/deploy_hfs_formal.py bind-artifact")
        reboot = self.formal.index("scripts/deploy_hfs_formal.py reboot")
        self.assertLess(binding, reboot)
        self.assertIn('--artifact-ref "$ARTIFACT_REF"', self.formal[binding:])

    def test_formal_upload_uses_cas_helper_instead_of_unconditional_cli_upload(
        self,
    ) -> None:
        self.assertIn("scripts/deploy_hfs_formal.py upload", self.formal)
        self.assertIn("scripts/deploy_hfs_formal.py bind-artifact", self.formal)
        self.assertIn("scripts/deploy_hfs_formal.py reboot", self.formal)
        self.assertNotIn("huggingface_hub.cli.hf upload", self.formal)

    def test_artifact_publication_requires_exact_main_checkout(self) -> None:
        for expected in (
            '[[ "$GITHUB_REF" == refs/heads/main ]]',
            '[[ "$(git rev-parse HEAD)" == "$GITHUB_SHA" ]]',
            '[[ "$(git rev-parse origin/main)" == "$GITHUB_SHA" ]]',
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, self.artifact)

    def test_runtime_producer_is_a_pinned_reusable_workflow(self) -> None:
        self.assertIn("workflow_call:", self.producer)
        self.assertNotIn("workflow_dispatch:", self.producer)
        for input_name in (
            "source_repository:",
            "upstream_base_ref:",
            "contract_ref:",
        ):
            with self.subTest(input_name=input_name):
                self.assertIn(input_name, self.producer)
        self.assertIn("ref: ${{ inputs.contract_ref }}", self.producer)
        self.assertNotIn("secrets: inherit", self.producer)

    def test_runtime_producer_binds_caller_main_and_contract_commit(self) -> None:
        for expected in (
            "github.repository == inputs.source_repository",
            'test "$GITHUB_SHA" = "$ARTIFACT_REF"',
            'test "$(git -C consumer rev-parse HEAD)" = "$CONTRACT_REF"',
            'merge-base --is-ancestor "$DIFY_UPSTREAM_BASE_REF" "$ARTIFACT_REF"',
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, self.producer)

    def test_runtime_producer_validates_before_creating_release(self) -> None:
        package = self.producer.index("Package and execute the complete consumer contract")
        release = self.producer.index("gh release create")
        readback = self.producer.index("Read back every Release asset")
        self.assertLess(package, release)
        self.assertLess(release, readback)


class OfficialProducerWorkflowSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.official = OFFICIAL_PRODUCER_WORKFLOW.read_text(encoding="utf-8")

    def test_official_producer_is_an_explicit_dispatch_workflow(self) -> None:
        self.assertIn("workflow_dispatch:", self.official)
        self.assertNotIn("workflow_call:", self.official)
        self.assertNotIn("secrets: inherit", self.official)
        self.assertIn('inputs.confirm_publish == \'PUBLISH_DIFY_HFS_RUNTIME\'', self.official)

    def test_official_producer_binds_consumer_main_and_official_tag(self) -> None:
        for expected in (
            "github.ref == 'refs/heads/main'",
            'test "$GITHUB_SHA" = "$CONTRACT_REF"',
            'test "$(git -C consumer-contract rev-parse origin/main)" = "$GITHUB_SHA"',
            "OFFICIAL_SOURCE_REPOSITORY: https://github.com/langgenius/dify.git",
        ):
            with self.subTest(expected=expected):
                self.assertIn(expected, self.official)

    def test_official_producer_overlays_retained_assembly_and_pins_images(self) -> None:
        self.assertIn(
            "consumer-contract/docker/patches/legacy-wrapper-official-images.patch",
            self.official,
        )
        self.assertIn(
            'test "$(git -C legacy-wrapper rev-parse HEAD)" = "$LEGACY_BUILD_COMMIT"',
            self.official,
        )
        for image in ("dify-api", "dify-web", "dify-agent-backend", "dify-agent-local-sandbox"):
            with self.subTest(image=image):
                self.assertIn(f"resolve_official_image langgenius/{image}", self.official)
        self.assertIn('--source-repository "$OFFICIAL_SOURCE_REPOSITORY"', self.official)
        self.assertIn("--no-web-vinext", self.official)

    def test_official_overlay_patch_is_reviewable_and_bounded(self) -> None:
        patch = OFFICIAL_OVERLAY_PATCH.read_text(encoding="utf-8")
        self.assertIn('RUN test -z "${COMMIT_SHA:-}" || test "${COMMIT_SHA}" = "${DIFY_SOURCE_MAIN_REF}"', patch)
        self.assertIn("+ARG BASE_IMAGE_REF=python:3.13-slim-bookworm", patch)
        self.assertIn("+ARG UV_VERSION=0.13.4", patch)
        self.assertIn(" RUN test -d /app/targets/next \\", patch)
        self.assertIn('-    && test -d /app/targets/vinext \\', patch)
        self.assertNotIn("+    && test -d /app/targets/vinext \\", patch)
        self.assertIn('")" -le 8; \\', patch)
        self.assertIn("agent_pip_check=/tmp/dify-agent-uv-pip-check.txt", patch)
        self.assertIn('")" -le 2; \\', patch)
        self.assertFalse(
            [line for line in patch.splitlines() if line.startswith("+") and "-eq 3" in line],
            "overlay must not add the fork-specific exact pip-check count",
        )

    def test_consumer_base_matches_official_python_uv_and_node(self) -> None:
        dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("ARG BASE_IMAGE_REF=python:3.13-slim-bookworm", dockerfile)
        self.assertIn("ARG UV_VERSION=0.13.4", dockerfile)
        self.assertIn("deb.nodesource.com/node_24.x", dockerfile)
        self.assertIn("deb.nodesource.com/node_24.x", OFFICIAL_OVERLAY_PATCH.read_text())

    def test_discovery_endpoints_route_to_the_api(self) -> None:
        nginx = (REPO_ROOT / "docker/nginx.conf").read_text(encoding="utf-8")
        for endpoint in ("oauth-protected-resource", "oauth-authorization-server"):
            self.assertRegex(nginx, rf"location /\.well-known/{endpoint} \{{\s+proxy_pass http://127\.0\.0\.1:5001;")

    def test_shellctl_probe_accepts_only_supported_help_responses(self) -> None:
        patch = OFFICIAL_OVERLAY_PATCH.read_text(encoding="utf-8")
        lines = patch[patch.index("+    && shellctl_help="):].splitlines()
        end = lines.index('+    && rm -f "$shellctl_help" \\')
        probe = "true " + "\n".join(line[1:] for line in lines[:end + 1]) + "\n    && true"
        # Go flag.ExitOnError exits 0 for help. Since 1.21, the CLI reports ErrHelp as exit 1.
        flags = "Usage of serve:\n  -listen string\n  -state-dir string\n"
        help_error = "shellctl: flag: help requested\n"
        with tempfile.TemporaryDirectory() as tmpdir:
            probe = probe.replace("/usr/local/bin/shellctl", "shellctl").replace("/tmp/shellctl-help.txt", "help.txt")
            for status, output, expected in (
                (0, flags, True),
                (1, flags + help_error, True),
                (1, flags + "unexpected failure\n", False),
                (2, flags + help_error, False),
                (1, help_error, False),
                (0, "  -listen string\n", False),
            ):
                with self.subTest(status=status, output=output):
                    result = subprocess.run(
                        ["sh", "-c", 'set -eu; shellctl() { printf "%s" "$OUTPUT" >&2; return "$STATUS"; }\n' + probe],
                        cwd=tmpdir, env={"OUTPUT": output, "STATUS": str(status)}, capture_output=True,
                    )
                    self.assertEqual(result.returncode == 0, expected, result.stderr)

    def test_official_producer_validates_before_creating_release(self) -> None:
        package = self.official.index("Package and execute the complete consumer contract")
        release = self.official.index("gh release create")
        readback = self.official.index("Read back every Release asset")
        self.assertLess(package, release)
        self.assertLess(release, readback)


if __name__ == "__main__":
    unittest.main()
