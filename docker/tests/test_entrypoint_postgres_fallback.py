import gzip
import hashlib
import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
ENTRYPOINT = ROOT / "docker" / "entrypoint.sh"
DIFY_VERSION = "1.17.0"


def run_entrypoint_function(script: str, *, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-c", f'source "{ENTRYPOINT}"\n{script}'],
        text=True,
        capture_output=True,
        check=False,
        env=env,
    )


class PostgresRuntimeFallbackTests(unittest.TestCase):
    def test_explicit_restore_skips_stale_cluster_only_with_persistent_backups(self):
        script = textwrap.dedent("""
            postgres_on_bucket_path() { return 0; }
            persist_mounted() { test "$MOUNTED" = yes; }
            switch_postgres_to_runtime_fallback() { echo switched; }
            prepare_postgres_backup_restore
        """)
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            env = dict(os.environ, POSTGRES_BACKUP_DIR=tmpdir, POSTGRES_BACKUP_ENABLED="auto",
                       POSTGRES_BUCKET_FAILURE_MODE="restore-from-backup", MOUNTED="yes")
            for missing in ("latest.sql.gz", "latest.sha256"):
                with self.subTest(missing=missing):
                    result = run_entrypoint_function(script, env=env)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn("switched", result.stdout)
                    (root / missing).write_bytes(b"present")
            for override in ({"MOUNTED": "no"}, {"POSTGRES_BACKUP_ENABLED": "false"}):
                with self.subTest(override=override):
                    result = run_entrypoint_function(script, env={**env, **override})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn("switched", result.stdout)
            result = run_entrypoint_function(script, env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "switched")
            for mode in ("exit", "fallback-to-runtime"):
                result = run_entrypoint_function(script, env={**env, "POSTGRES_BUCKET_FAILURE_MODE": mode})
                self.assertEqual(result.returncode, 0)
                self.assertNotIn("switched", result.stdout)

    def test_explicit_restore_validates_dump_and_both_databases(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            # Redirect the container log to the test directory. No real database is opened.
            entrypoint = root / "entrypoint.sh"
            entrypoint.write_text(ENTRYPOINT.read_text().replace("/data/logs", tmpdir))
            script = textwrap.dedent("""
                source "$POSTGRES_BACKUP_DIR/entrypoint.sh"
                source_runtime_env() { :; }
                postgres_on_bucket_path() { return 1; }
                psql() {
                  case "$*" in
                    *public.dify_setups*) test "$SETUP" = yes && echo 1 ;;
                    *public.plugin_installations*) test "$PLUGINS" = yes ;;
                    *"-d postgres "*) cat > "$POSTGRES_BACKUP_DIR/import.sql" ;;
                    *) return 1 ;;
                  esac
                }
                restore_postgres_backup_if_needed
            """)
            env = dict(os.environ, POSTGRES_BACKUP_DIR=tmpdir, DB_PORT="5432", DB_DATABASE="dify",
                       DB_PLUGIN_DATABASE="dify_plugin", POSTGRES_BUCKET_FAILURE_MODE="restore-from-backup",
                       SETUP="yes", PLUGINS="yes")
            dump = gzip.compress(b"SELECT 1;\n")
            (root / "latest.sql.gz").write_bytes(dump)
            checksum = root / "latest.sha256"
            for value in (None, "0" * 64):
                if value:
                    checksum.write_text(value)
                result = run_entrypoint_function(script, env=env)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((root / "import.sql").exists())
            checksum.write_text(hashlib.sha256(dump).hexdigest())
            for key in ("SETUP", "PLUGINS"):
                with self.subTest(missing=key):
                    result = run_entrypoint_function(script, env={**env, key: "no"})
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("initialized Dify workspace", result.stdout)
            result = run_entrypoint_function(script, env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual((root / "import.sql").read_text(), "SELECT 1;\n")

    def test_recreates_stale_runtime_postgres_without_touching_persist(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            runtime_root = root / "runtime"
            runtime_postgres = runtime_root / "postgres"
            persist_root = root / "persist"
            persist_postgres = persist_root / "postgres"

            runtime_postgres.mkdir(parents=True)
            (runtime_postgres / "PG_VERSION").write_text("15\n", encoding="utf-8")
            (runtime_postgres / "stale-wal").write_text("stale\n", encoding="utf-8")
            persist_postgres.mkdir(parents=True)
            sentinel = persist_postgres / "bucket-sentinel"
            sentinel.write_text("keep\n", encoding="utf-8")

            env = os.environ.copy()
            env["RUNTIME_ROOT"] = str(runtime_root)
            env["PERSIST_ROOT"] = str(persist_root)
            result = run_entrypoint_function("recreate_runtime_postgres_fallback_dir", env=env)

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(runtime_postgres.is_dir())
            self.assertEqual(list(runtime_postgres.iterdir()), [])
            self.assertEqual(runtime_postgres.stat().st_mode & 0o777, 0o700)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep\n")

    def test_rejects_runtime_postgres_inside_persist_root(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            persist_root = Path(tmpdir) / "persist"
            runtime_root = persist_root / "runtime"
            runtime_postgres = runtime_root / "postgres"
            runtime_postgres.mkdir(parents=True)
            sentinel = runtime_postgres / "must-not-delete"
            sentinel.write_text("keep\n", encoding="utf-8")

            env = os.environ.copy()
            env["RUNTIME_ROOT"] = str(runtime_root)
            env["PERSIST_ROOT"] = str(persist_root)
            result = run_entrypoint_function("recreate_runtime_postgres_fallback_dir", env=env)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("overlaps persistent storage", result.stdout + result.stderr)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep\n")

    def test_rejects_symlink_runtime_postgres_target(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            runtime_root = root / "runtime"
            persist_root = root / "persist"
            persist_postgres = persist_root / "postgres"
            runtime_root.mkdir(parents=True)
            persist_postgres.mkdir(parents=True)
            sentinel = persist_postgres / "must-not-delete"
            sentinel.write_text("keep\n", encoding="utf-8")
            (runtime_root / "postgres").symlink_to(persist_postgres, target_is_directory=True)

            env = os.environ.copy()
            env["RUNTIME_ROOT"] = str(runtime_root)
            env["PERSIST_ROOT"] = str(persist_root)
            result = run_entrypoint_function("recreate_runtime_postgres_fallback_dir", env=env)

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("must not be a symlink", result.stdout + result.stderr)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep\n")


class ArtifactRuntimeMetadataTests(unittest.TestCase):
    def test_binds_dify_version_from_validated_runtime(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            runtime_root = Path(tmpdir) / "runtime"
            api_root = runtime_root / "app/api"
            api_root.mkdir(parents=True)
            (api_root / "pyproject.toml").write_text(
                f'[project]\nname = "dify-api"\nversion = "{DIFY_VERSION}"\n',
                encoding="utf-8",
            )
            (runtime_root / "runtime-lock.json").write_text(
                '{"dify_version":"1.17.0"}\n', encoding="utf-8"
            )

            env = os.environ.copy()
            env["PYTHONPATH"] = str(ROOT / "docker")
            result = run_entrypoint_function(
                f'bind_artifact_runtime_metadata "{runtime_root}"\nprintf "%s\\n" "$DIFY_VERSION"',
                env=env,
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), DIFY_VERSION)


if __name__ == "__main__":
    unittest.main()
