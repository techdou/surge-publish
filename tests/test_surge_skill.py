#!/usr/bin/env python3
"""Unit tests for surge-publish skill.

Covers preflight, CLI output parsing, and publish/verify status offline.
All subprocess and network interactions with Surge are mocked.

Run: python -m unittest discover -s tests -v
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

# Do not load the user's skill-local dotenv during offline tests.
with mock.patch.dict(sys.modules, {"dotenv": None}):
    import surge_common as sc
    import surge_cli as cli


SAMPLE_SITE = Path(__file__).resolve().parent.parent / "assets" / "sample-site"


class TestStripAnsi(unittest.TestCase):
    def test_strips_color_codes(self):
        text = "\x1b[34mSurge.sh\x1b[39m \x1b[93mStatic Web Publishing\x1b[39m"
        self.assertEqual(sc._strip_ansi(text), "Surge.sh Static Web Publishing")

    def test_passes_plain_text(self):
        self.assertEqual(sc._strip_ansi("hello"), "hello")

    def test_handles_none(self):
        self.assertEqual(sc._strip_ansi(None), "")


class TestExtractPublishedUrl(unittest.TestCase):
    def test_extracts_url(self):
        out = "Success! - Published to https://shiny-example.surge.sh"
        self.assertEqual(sc.extract_published_url(out), "shiny-example.surge.sh")

    def test_no_url_returns_none(self):
        self.assertIsNone(sc.extract_published_url("no urls here"))

    def test_empty(self):
        self.assertIsNone(sc.extract_published_url(""))


class TestSurgeAvailable(unittest.TestCase):
    """The skill must not crash if surge isn't on PATH; it should report False."""

    def test_returns_bool(self):
        self.assertIsInstance(sc.surge_available(), bool)

    def test_version_is_none_or_string(self):
        with mock.patch.object(sc, "surge_available", return_value=False):
            self.assertIsNone(sc.surge_version())
        result = sc.SurgeResult(["surge", "--version"], 0, "0.31.1\n", "")
        with (mock.patch.object(sc, "surge_available", return_value=True),
              mock.patch.object(sc, "_run_raw", return_value=result)):
            self.assertEqual(sc.surge_version(), "0.31.1")

    def test_raw_command_resolves_on_posix_when_altsep_is_none(self):
        result = subprocess.CompletedProcess([], 0, "\x1b[34m部署\x1b[0m\n", "")
        with (mock.patch.object(sc.os.path, "altsep", None),
              mock.patch.object(sc.shutil, "which", return_value="/usr/bin/surge") as which,
              mock.patch.object(sc.subprocess, "run", return_value=result) as run):
            self.assertEqual(sc._run_raw(["surge", "--version"]).stdout, "部署\n")
        which.assert_called_once_with("surge")
        self.assertEqual(run.call_args.args[0], ["/usr/bin/surge", "--version"])
        self.assertEqual(run.call_args.kwargs["encoding"], "utf-8")


class TestCheckProject(unittest.TestCase):
    def test_sample_site_passes(self):
        chk = sc.check_project(SAMPLE_SITE)
        self.assertEqual(chk.issues, [], f"sample site should have no issues, got: {chk.issues}")
        self.assertTrue(chk.has_index)
        self.assertTrue(chk.has_404)
        self.assertTrue(chk.has_surgeignore)

    def test_missing_path(self):
        chk = sc.check_project(Path("/no/such/path/xyz"))
        self.assertTrue(any("does not exist" in i for i in chk.issues))

    def test_empty_dir_no_index(self):
        with tempfile.TemporaryDirectory() as d:
            chk = sc.check_project(Path(d))
            self.assertTrue(any("index.html" in i and "200.html" in i for i in chk.issues))

    def test_200_shell_substitutes_for_index(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "200.html").write_text("<html></html>")
            chk = sc.check_project(Path(d))
            self.assertFalse(any("index.html" in i for i in chk.issues))

    def test_cname_read(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "index.html").write_text("<html></html>")
            (Path(d) / "CNAME").write_text("example.com\n")
            chk = sc.check_project(Path(d))
            self.assertEqual(chk.cname, "example.com")

    def test_empty_cname_flagged(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "index.html").write_text("<html></html>")
            (Path(d) / "CNAME").write_text("")
            chk = sc.check_project(Path(d))
            self.assertTrue(any("CNAME" in i and "empty" in i for i in chk.issues))

    def test_sensitive_env_flagged(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "index.html").write_text("<html></html>")
            (Path(d) / ".env").write_text("SECRET=abc")
            chk = sc.check_project(Path(d))
            self.assertTrue(any(".env" in i for i in chk.issues))

    def test_sensitive_env_covered_by_surgeignore(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "index.html").write_text("<html></html>")
            (Path(d) / ".env").write_text("SECRET=abc")
            (Path(d) / ".surgeignore").write_text(".env\n")
            chk = sc.check_project(Path(d))
            self.assertFalse(any(".env" in i for i in chk.issues))

    def test_sensitive_nested_files_are_flagged_without_reading_contents(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "index.html").touch()
            nested = root / "assets" / "private"
            nested.mkdir(parents=True)
            for name in (".env", ".env.production", "tls.key"):
                (nested / name).touch()
            issues = sc.check_project(root).issues
            for name in (".env", ".env.production", "tls.key"):
                self.assertTrue(any(f"assets/private/{name} " in issue for issue in issues))
            (root / ".surgeignore").write_text("assets/private/\n", encoding="utf-8")
            self.assertEqual(sc.check_project(root).issues, [])
            (root / ".surgeignore").write_text("assets/private/\n!assets/private/tls.key\n", encoding="utf-8")
            self.assertTrue(any("tls.key" in issue for issue in sc.check_project(root).issues))

    def test_double_slash_surgeignore_does_not_exempt_private_key(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "index.html").touch()
            assets = root / "assets"
            assets.mkdir()
            (assets / "private.key").touch()
            for rule in ("//assets/private.key\n", "//assets/\n", "assets//private.key\n"):
                with self.subTest(rule=rule.strip()):
                    (root / ".surgeignore").write_text(rule, encoding="utf-8")
                    issues = sc.check_project(root).issues
                    self.assertTrue(any("assets/private.key" in issue for issue in issues), issues)
            (root / ".surgeignore").write_text("/assets/private.key\n", encoding="utf-8")
            self.assertEqual(sc.check_project(root).issues, [])

    def test_node_modules_warning_without_surgeignore(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "index.html").write_text("<html></html>")
            (Path(d) / "node_modules").mkdir()
            chk = sc.check_project(Path(d))
            self.assertTrue(any("node_modules" in n for n in chk.notes))


class TestMergeIgnoreFiles(unittest.TestCase):
    def test_merges_gitignore_and_surgeignore(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / ".gitignore").write_text("node_modules/\n*.log\n")
            (Path(d) / ".surgeignore").write_text(".env\n")
            body = sc.merge_ignore_files(Path(d))
            self.assertIn("node_modules/", body)
            self.assertIn("*.log", body)
            self.assertIn(".env", body)

    def test_dedupes(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / ".gitignore").write_text("foo\nbar\n")
            (Path(d) / ".surgeignore").write_text("bar\nbaz\n")
            body = sc.merge_ignore_files(Path(d))
            # "bar" should appear only once
            self.assertEqual(body.count("bar"), 1)
            self.assertIn("foo", body)
            self.assertIn("baz", body)

    def test_empty_when_neither_exists(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(sc.merge_ignore_files(Path(d)), "")


class TestAuthFailFast(unittest.TestCase):
    """When unauthenticated and no token, run_surge must raise immediately
    rather than letting surge hang on an interactive prompt."""

    def test_run_surge_raises_without_auth(self):
        with (mock.patch.dict(os.environ, {}),
              mock.patch.object(sc, "surge_available", return_value=True),
              mock.patch.object(sc, "whoami", return_value=sc.AuthState(False)),
              mock.patch.object(sc, "_run_raw") as run):
            for key in ("SURGE_TOKEN", "SURGE_LOGIN"):
                os.environ.pop(key, None)
            with self.assertRaisesRegex(sc.SurgeError, "Not authenticated"):
                sc.run_surge(["list"], require_auth=True)
            run.assert_not_called()


class TestPublishStatus(unittest.TestCase):
    def publish(self, output, *, rc=0, marker=None, body=None, sensitive=False):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "index.html").touch()
            if sensitive:
                (root / "nested").mkdir()
                (root / "nested" / "tls.key").touch()
            argv = ["publish", d, "--format", "json"]
            if marker is not None:
                argv += ["--verify-contains", marker]
            args = cli.build_parser().parse_args(argv)
            result = sc.SurgeResult(["surge"], rc, output, "")
            with (mock.patch.object(sc, "run_surge", return_value=result) as run,
                  mock.patch("urllib.request.urlopen") as fetch,
                  redirect_stdout(io.StringIO()) as stdout):
                response = fetch.return_value.__enter__.return_value
                response.status = 200
                response.read.return_value = body
                code = cli.cmd_publish(args)
            self.assertEqual(run.call_count, 0 if sensitive else 1)
            return code, json.loads(stdout.getvalue()), fetch

    def test_publish_blocks_before_invoking_cli_when_nested_key_is_present(self):
        code, payload, fetch = self.publish("", sensitive=True)
        self.assertEqual(code, 1)
        self.assertFalse(payload["cli_accepted"])
        self.assertIn("nested/tls.key", payload["blocked_by"][0])
        fetch.assert_not_called()

    def test_unsuccessful_and_incidental_url_do_not_confirm(self):
        code, payload, fetch = self.publish("Publish unsuccessful; see https://docs.surge.sh", marker="new")
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertFalse(payload["cli_accepted"])
        self.assertIsNone(payload["content_verified"])
        self.assertIsNone(payload["url"])
        fetch.assert_not_called()

    def test_explicit_acceptance_is_not_live_verification(self):
        code, payload, fetch = self.publish("Success! - Published to example.surge.sh")
        self.assertEqual(code, 0)
        self.assertTrue(payload["cli_accepted"])
        self.assertIsNone(payload["content_verified"])
        fetch.assert_not_called()

    def test_nonzero_exit_cannot_report_acceptance_even_with_marker(self):
        code, payload, fetch = self.publish("Success! - Published to example.surge.sh", rc=1, marker="new")
        self.assertEqual(code, 1)
        self.assertFalse(payload["cli_accepted"])
        fetch.assert_not_called()

    def test_live_status_reports_marker_match_or_mismatch_separately(self):
        for body, verified in ((b"old revision", False), (b"new revision", True)):
            with self.subTest(verified=verified):
                code, payload, fetch = self.publish("Success! - Published to example.surge.sh",
                                                    marker="new revision", body=body)
                self.assertEqual(code, 0 if verified else 2)
                self.assertEqual(payload["ok"], verified)
                self.assertTrue(payload["cli_accepted"])
                self.assertEqual(payload["content_verified"], verified)
                self.assertEqual(payload["verification"]["http_status"], 200)
                req = fetch.call_args.args[0]
                self.assertTrue(req.full_url.startswith("https://example.surge.sh?_v="))


class TestSurgeResult(unittest.TestCase):
    def test_ok_property(self):
        r = sc.SurgeResult(command=["x"], returncode=0, stdout="", stderr="")
        self.assertTrue(r.ok)
        r2 = sc.SurgeResult(command=["x"], returncode=1, stdout="", stderr="")
        self.assertFalse(r2.ok)


if __name__ == "__main__":
    unittest.main()
