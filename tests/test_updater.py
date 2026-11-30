"""Update transactions, recovery and web authorization without a Docker daemon."""
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet

from autosign.app import create_app
from autosign.update_client import call
from autosign.updater import Deployment, IMAGE, IMAGE_SOURCE, Manager, UpdateError, latest_release, registry_json


OLD = "a" * 40
NEW = "b" * 40
OLD_IMAGE = "sha256:" + "c" * 64
RELEASE = {"revision": NEW, "digest": "sha256:" + "d" * 64, "protocol": "1", "created": "2026-11-28"}


class FakeDeployment:
    def __init__(self, failure="", handoff=False):
        self.failure = failure
        self.calls = []
        self.revision = OLD
        self.pending = handoff

    def current(self):
        return {"revision": self.revision, "image": OLD_IMAGE, "tunnel": True}

    def prepare(self, release):
        self.calls.append("download")
        if self.failure == "download":
            raise UpdateError("secret registry error")
        return IMAGE + "@" + release["digest"]

    def preflight(self, image):
        self.calls.append("preflight")
        if self.failure == "preflight":
            raise UpdateError("secret sandbox path")

    def stop(self, tunnel):
        self.calls.append("stop")

    def backup(self, job):
        self.calls.append("backup")
        if self.failure == "backup":
            raise OSError("disk full")

    def restore(self, job):
        self.calls.append("restore")

    def start(self, image, tunnel):
        self.calls.append("old" if image == OLD_IMAGE else "new")
        if self.failure in ("start", "recovery") and image != OLD_IMAGE or self.failure == "recovery":
            raise UpdateError("secret container env")
        self.revision = OLD if image == OLD_IMAGE else NEW

    def cleanup_images(self):
        self.calls.append("cleanup")
        if self.failure == "cleanup":
            raise UpdateError("secret Docker cleanup error")
        return 2

    def handoff_updater(self, image, job, revision):
        self.calls.append("handoff")
        if self.failure == "handoff":
            raise UpdateError("secret companion configuration")
        return self.pending

    def updater(self):
        return {"image": OLD_IMAGE, "healthy": True}


class UpdateTransactionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def manager(self, failure="", release=None, handoff=False):
        return Manager(FakeDeployment(failure, handoff), self.root, fetch=lambda: dict(release or RELEASE))

    def begin(self, manager):
        # Keep the transaction synchronous while testing all persisted phases.
        with patch("autosign.updater.threading.Thread") as thread:
            manager.begin(NEW)
            thread.return_value.start.assert_called_once()

    def test_success_downloads_before_stopping_and_checks_new_revision(self):
        manager = self.manager(handoff=True)
        self.begin(manager)
        self.assertTrue(manager.status()["busy"])
        self.assertEqual(manager.status()["target_revision"], NEW)
        self.assertEqual(manager.status()["job_id"], manager.state["job"])
        with self.assertRaises(UpdateError):
            manager.begin(NEW)
        manager.run(RELEASE)
        self.assertEqual(manager.deployment.calls, ["download", "preflight", "stop", "backup", "new", "cleanup", "handoff"])
        self.assertTrue(manager.state["handoff_pending"])
        self.assertTrue(manager.status()["busy"])
        manager.deployment.current = lambda: {"image": OLD_IMAGE, "revision": NEW, "healthy": True}
        manager.finish_handoff(manager.state["job"])
        self.assertEqual(manager.status()["phase"], "success")
        self.assertFalse(manager.status()["available"])
        self.assertFalse((self.root / "maintenance").exists())
        self.assertEqual(json.loads((self.root / "state.json").read_text())["previous"], OLD_IMAGE)
        self.assertEqual(json.loads((self.root / "state.json").read_text())["cleaned_images"], 4)

    def test_cleanup_failure_does_not_rollback_a_successful_update(self):
        manager = self.manager("cleanup")
        self.begin(manager)
        manager.run(RELEASE)
        self.assertEqual(manager.status()["phase"], "success")
        self.assertEqual(manager.deployment.revision, NEW)
        self.assertNotIn("restore", manager.deployment.calls)
        self.assertNotIn("old", manager.deployment.calls)
        self.assertNotIn("secret", manager.status()["message"])
        self.assertIn("清理未完成", manager.status()["message"])
        self.assertFalse((self.root / "maintenance").exists())

    def test_handoff_failure_keeps_healthy_app_and_database_and_clears_busy(self):
        manager = self.manager("handoff")
        self.begin(manager)
        manager.run(RELEASE)
        self.assertEqual(manager.status()["phase"], "success")
        self.assertFalse(manager.status()["busy"])
        self.assertIn("同步未完成", manager.status()["message"])
        self.assertNotIn("secret", manager.status()["message"])
        self.assertNotIn("restore", manager.deployment.calls)
        self.assertNotIn("old", manager.deployment.calls)

    def test_pending_handoff_survives_restart_without_rolling_back_application(self):
        manager = self.manager(handoff=True)
        self.begin(manager)
        manager.run(RELEASE)
        restarted = self.manager()
        restarted.recover()
        self.assertEqual(restarted.deployment.calls, [])
        restarted.deployment.current = lambda: {"image": OLD_IMAGE, "revision": NEW, "healthy": True}
        restarted.check()
        self.assertFalse(restarted.status()["busy"])
        self.assertEqual(restarted.state["cleaned_images"], 4)
        self.assertIn("共用同一镜像", restarted.status()["message"])
        self.assertEqual(restarted.deployment.calls, ["cleanup"])

    def test_stalled_handoff_times_out_without_rolling_back_or_deleting_images(self):
        manager = self.manager(handoff=True)
        self.begin(manager)
        manager.run(RELEASE)
        manager.deployment.current = lambda: {"image": OLD_IMAGE, "revision": NEW, "healthy": False}
        with patch("autosign.updater.time.time", return_value=manager.state["handoff_started"] + 601):
            manager.check()
        self.assertFalse(manager.status()["busy"])
        self.assertIn("同步未完成", manager.status()["message"])
        self.assertNotIn("restore", manager.deployment.calls)
        self.assertEqual(manager.deployment.calls.count("cleanup"), 1)

    def test_obsolete_handoff_cannot_finish_or_fail_another_update(self):
        manager = self.manager(handoff=True)
        self.begin(manager)
        manager.run(RELEASE)
        job = manager.state["job"]
        for invalid in ("f" * 32 if job != "f" * 32 else "e" * 32, "../escape", None):
            with self.subTest(invalid=invalid), self.assertRaises(UpdateError):
                manager.finish_handoff(invalid)
        self.assertTrue(manager.state["handoff_pending"])
        manager.finish_handoff(job, failed=True)
        self.assertFalse(manager.status()["busy"])

    def test_restart_after_success_does_not_rollback_to_a_cleaned_image(self):
        manager = self.manager()
        self.begin(manager)
        manager.run(RELEASE)
        second = self.manager()
        second.recover()
        self.assertEqual(second.deployment.calls, [])
        self.assertEqual(second.status()["phase"], "success")

    def test_cleanup_commits_recovery_state_but_keeps_progress_busy_until_writable(self):
        manager = self.manager()
        self.begin(manager)
        entered, release = threading.Event(), threading.Event()
        def cleanup():
            entered.set()
            release.wait(3)
            return 1
        manager.deployment.cleanup_images = cleanup
        worker = threading.Thread(target=manager.run, args=(RELEASE,))
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            self.assertEqual(json.loads((self.root / "state.json").read_text())["phase"], "success")
            self.assertEqual(manager.status()["phase"], "cleaning")
            self.assertTrue(manager.status()["busy"])
            self.assertTrue((self.root / "maintenance").exists())
        finally:
            release.set()
            worker.join(3)
        self.assertFalse(worker.is_alive())
        self.assertEqual(manager.status()["phase"], "success")
        self.assertFalse(manager.status()["busy"])
        self.assertFalse((self.root / "maintenance").exists())

    def test_cleanup_refuses_active_updates_and_pending_recovery(self):
        manager = self.manager()
        for phase in ("downloading", "preflight", "stopping", "backing_up", "starting", "rolling_back", "needs_recovery"):
            manager.save(phase=phase)
            with self.subTest(phase=phase), self.assertRaises(UpdateError):
                manager.cleanup()
        self.assertEqual(manager.deployment.calls, [])
        manager.save(phase="success")
        self.assertEqual(manager.cleanup()["removed"], 2)

    def test_download_and_preflight_failure_do_not_stop_original(self):
        for failure in ("download", "preflight"):
            with self.subTest(failure=failure):
                manager = self.manager(failure)
                self.begin(manager)
                manager.run(RELEASE)
                self.assertNotIn("stop", manager.deployment.calls)
                self.assertEqual(manager.status()["phase"], "failed")
                self.assertNotIn("secret", manager.status()["message"])
                self.assertNotIn("cleanup", manager.deployment.calls)

    def test_new_image_failure_restores_database_before_starting_old_image(self):
        manager = self.manager("start")
        self.begin(manager)
        manager.run(RELEASE)
        self.assertEqual(manager.deployment.calls[-4:], ["new", "stop", "restore", "old"])
        self.assertEqual(manager.status()["phase"], "rolled_back")
        self.assertNotIn("cleanup", manager.deployment.calls)
        self.assertFalse((self.root / "maintenance").exists())

    def test_backup_failure_restarts_old_image_without_restoring_incomplete_backup(self):
        manager = self.manager("backup")
        self.begin(manager)
        manager.run(RELEASE)
        self.assertNotIn("restore", manager.deployment.calls)
        self.assertEqual(manager.deployment.calls[-1], "old")
        self.assertEqual(manager.status()["phase"], "rolled_back")

    def test_failed_recovery_keeps_scheduler_paused(self):
        manager = self.manager("recovery")
        self.begin(manager)
        manager.run(RELEASE)
        self.assertEqual(manager.status()["phase"], "needs_recovery")
        self.assertTrue((self.root / "maintenance").exists())
        self.assertFalse(manager.check()["can_update"])

    def test_explicit_retry_recovers_after_external_failure_is_fixed(self):
        manager = self.manager("recovery")
        self.begin(manager)
        manager.run(RELEASE)
        manager.deployment.failure = ""
        with patch("autosign.updater.threading.Thread") as thread:
            self.assertTrue(manager.retry_recovery()["busy"])
            thread.return_value.start.assert_called_once()
        manager.recover()
        self.assertEqual(manager.status()["phase"], "rolled_back")
        self.assertFalse((self.root / "maintenance").exists())
        with self.assertRaises(UpdateError):
            manager.retry_recovery()

    def test_restart_recovers_persisted_transaction_and_database(self):
        first = self.manager()
        self.begin(first)
        first.save(phase="starting", stopped=True, backed_up=True)
        (self.root / "maintenance").touch()
        second = self.manager()
        second.recover()
        self.assertEqual(second.deployment.calls, ["stop", "restore", "old"])
        self.assertEqual(second.status()["phase"], "rolled_back")
        self.assertFalse((self.root / "maintenance").exists())

    def test_restart_during_download_does_not_touch_live_service(self):
        first = self.manager()
        self.begin(first)
        second = self.manager()
        second.recover()
        self.assertEqual(second.deployment.calls, [])
        self.assertEqual(second.status()["phase"], "failed")

    def test_version_changes_and_future_protocol_cannot_be_applied(self):
        manager = self.manager(release={**RELEASE, "revision": "e" * 40})
        with self.assertRaises(UpdateError):
            manager.begin(NEW)
        manager = self.manager(release={**RELEASE, "protocol": "2"})
        with self.assertRaises(UpdateError):
            manager.begin(NEW)
        for value in ("latest", "../escape", [NEW], NEW + "; shell"):
            with self.assertRaises(UpdateError):
                manager.begin(value)

    def test_status_remains_responsive_during_slow_registry_check(self):
        manager = self.manager()
        entered, release = threading.Event(), threading.Event()
        def slow():
            entered.set()
            release.wait(3)
            return RELEASE
        manager.fetch = slow
        thread = threading.Thread(target=manager.check)
        thread.start()
        try:
            self.assertTrue(entered.wait(1))
            self.assertEqual(manager.status()["phase"], "idle")
        finally:
            release.set()
            thread.join()

    def test_real_sqlite_backup_contains_wal_records_and_restore_is_private(self):
        deployment = Deployment.__new__(Deployment)
        deployment.root = self.root / "install"
        deployment.root.mkdir()
        (deployment.root / ".env").write_text("AUTOSIGN_SECRET_KEY=fixture-key")
        deployment.data = self.root / "data"
        deployment.data.mkdir()
        with sqlite3.connect(deployment.data / "autosign.db") as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE fixture (value TEXT)")
            db.execute("INSERT INTO fixture VALUES ('preserved')")
            db.commit()
            backup = deployment.backup("test-job")
            db.execute("UPDATE fixture SET value='new-migration'")
        with patch("autosign.updater.os.chown"):
            deployment.restore("test-job")
        with sqlite3.connect(deployment.data / "autosign.db") as db:
            self.assertEqual(db.execute("SELECT value FROM fixture").fetchone()[0], "preserved")
        self.assertEqual((backup / "config.env").stat().st_mode & 0o777, 0o600)
        self.assertEqual((deployment.data / "autosign.db").stat().st_mode & 0o777, 0o600)

    def test_candidate_image_is_pinned_and_mismatched_metadata_rejected(self):
        deployment = Deployment.__new__(Deployment)
        with patch.object(deployment, "command", return_value='[{"Config":{"Env":[]}}]') as command:
            with self.assertRaises(UpdateError):
                deployment.prepare(RELEASE)
            self.assertEqual(command.call_args_list[0].args[0], ["pull", IMAGE + "@" + RELEASE["digest"]])

    def test_tunnel_recreation_waits_for_backend_then_restores_and_verifies_https(self):
        deployment = Deployment.__new__(Deployment)
        answers = ["", "", UpdateError("not ready"), '{"BackendState":"Starting"}', '{"BackendState":"Running"}', "", ""]
        with patch.object(deployment, "compose", side_effect=answers) as compose, patch("autosign.updater.time.sleep"):
            deployment.start(OLD_IMAGE, True)
        self.assertIn("--force-recreate", compose.call_args_list[1].args)
        self.assertEqual(compose.call_args_list[-2].args[0:5], ("exec", "-T", "tunnel", "tailscale", "funnel"))
        self.assertEqual(compose.call_args_list[-1].args[-1], "verify-tunnel")

    def test_docker_errors_never_return_output_or_environment(self):
        deployment = Deployment.__new__(Deployment)
        deployment.root = self.root
        with patch("autosign.updater.subprocess.run") as run:
            run.return_value.returncode = 1
            run.return_value.stdout = b"AUTOSIGN_SECRET_KEY=secret"
            with self.assertRaisesRegex(UpdateError, "部署操作未完成") as error:
                deployment.command(["info"])
            self.assertNotIn("secret", str(error.exception))
            self.assertEqual(run.call_args.args[0][:3], ["docker", "--host", "unix:///var/run/docker.sock"])


class ImageCleanupTests(unittest.TestCase):
    active = "sha256:" + "1" * 64
    obsolete = "sha256:" + "2" * 64

    def image(self, image=None, **fields):
        return {"Id": image or self.obsolete, "Created": "2026-11-29T00:00:00Z", "RepoTags": [],
                "RepoDigests": [IMAGE + "@sha256:" + "9" * 64],
                "Config": {"Labels": {"org.opencontainers.image.source": IMAGE_SOURCE},
                           "Env": ["AUTOSIGN_BUILD_REVISION=" + OLD]}, **fields}

    def deployment(self, images, used=(), healthy=True):
        deployment = Deployment.__new__(Deployment)
        deployment.current = lambda: {"image": self.active, "revision": NEW, "healthy": healthy}
        records = {self.active: self.image(self.active, Created="2026-11-30T00:00:00Z"),
                   **{item["Id"]: item for item in images}}

        def command(args, **kwargs):
            if args[:2] == ["image", "ls"]:
                self.assertIn("label=org.opencontainers.image.source=" + IMAGE_SOURCE, args)
                return "\n".join(item["Id"] for item in images)
            if args[:2] == ["image", "inspect"]:
                return json.dumps([records[image] for image in args[2:]])
            if args[0] == "ps":
                self.assertIn("--all", args)
                return "stopped-container-in-other-project" if args[-1].split("=", 1)[1] in used else ""
            if args[:2] == ["image", "rm"]:
                self.assertEqual(len(args), 3)  # No --force or global prune.
                return ""
            raise AssertionError(args)

        deployment.command = unittest.mock.Mock(side_effect=command)
        return deployment

    def test_deletes_digest_only_old_image_but_preserves_running_tagged_newer_and_local_images(self):
        images = [self.image(), self.image(self.active, Created="2026-11-30T00:00:00Z")]
        used = "sha256:" + "3" * 64
        images += [self.image(used)]
        images += [self.image("sha256:" + "4" * 64, RepoTags=[IMAGE + ":saved-version"])]
        images += [self.image("sha256:" + "5" * 64, Created="2026-12-01T00:00:00Z")]
        foreign = self.image("sha256:" + "6" * 64)
        foreign["Config"]["Labels"]["org.opencontainers.image.source"] = "https://example.com/other"
        images.append(foreign)
        local = self.image("sha256:" + "7" * 64)
        local["Config"]["Env"] = ["AUTOSIGN_BUILD_REVISION=local"]
        images += [local, self.image("sha256:" + "8" * 64, Created="invalid")]
        deployment = self.deployment(images, used={used})
        self.assertEqual(deployment.cleanup_images(), 1)
        removals = [entry.args[0] for entry in deployment.command.call_args_list
                    if entry.args[0][:2] == ["image", "rm"]]
        self.assertEqual(removals, [["image", "rm", self.obsolete]])

    def test_unhealthy_service_never_removes_recovery_images(self):
        deployment = self.deployment([self.image()], healthy=False)
        with self.assertRaises(UpdateError):
            deployment.cleanup_images()
        deployment.command.assert_not_called()

    def test_docker_failure_never_falls_back_to_force_or_global_prune(self):
        deployment = self.deployment([self.image()])
        original = deployment.command.side_effect
        def fail_remove(args, **kwargs):
            if args[:2] == ["image", "rm"]:
                raise UpdateError("container appeared after inspection")
            return original(args, **kwargs)
        deployment.command.side_effect = fail_remove
        with self.assertRaises(UpdateError):
            deployment.cleanup_images()
        self.assertEqual(deployment.command.call_args.args[0], ["image", "rm", self.obsolete])

    def test_empty_official_image_list_does_not_invoke_removal(self):
        deployment = self.deployment([])
        self.assertEqual(deployment.cleanup_images(), 0)
        self.assertEqual(len(deployment.command.call_args_list), 2)

    def test_digest_references_in_containerd_repo_tags_do_not_pin_unused_official_images(self):
        image = self.image(RepoTags=[IMAGE + "@sha256:" + "9" * 64])
        deployment = self.deployment([image])
        self.assertEqual(deployment.cleanup_images(), 1)
        deployment.command.assert_called_with(["image", "rm", self.obsolete], timeout=30)
        image["RepoTags"] = ["example.com/custom@sha256:" + "9" * 64]
        deployment = self.deployment([image])
        self.assertEqual(deployment.cleanup_images(), 0)

    def test_invalid_image_identifiers_fail_before_any_removal(self):
        deployment = self.deployment([self.image("--force")])
        with self.assertRaises(UpdateError):
            deployment.cleanup_images()
        self.assertEqual(len(deployment.command.call_args_list), 2)


class UpdateWebTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.control = Path(self.temp.name) / "control"
        self.control.mkdir()
        self.app = create_app({"DATA_DIR": str(Path(self.temp.name) / "data"), "UPDATE_DIR": str(self.control),
                               "ADMIN_PASSWORD": "fixture-long-password", "ENCRYPTION_KEY": Fernet.generate_key().decode(), "TESTING": True})
        self.client = self.app.test_client()

    def login(self):
        self.client.get("/login")
        with self.client.session_transaction() as session:
            csrf = session["csrf"]
        self.client.post("/login", data={"csrf_token": csrf, "password": "fixture-long-password"})
        self.client.get("/system/update")
        with self.client.session_transaction() as session:
            return session["csrf"]

    def test_endpoints_require_login_and_csrf_before_requesting_updater(self):
        with patch("autosign.app.update_client.call") as request:
            for path in ("/system/update", "/system/update/status"):
                self.assertEqual(self.client.get(path).status_code, 302)
            for path in ("/system/update/check", "/system/update/apply"):
                self.assertEqual(self.client.post(path).status_code, 302)
            csrf = self.login()
            self.assertEqual(self.client.post("/system/update/apply", data={"revision": NEW}).status_code, 400)
            self.assertEqual(self.client.get("/system/update/apply").status_code, 405)
            request.assert_not_called()
            request.return_value = {"supported": True, "busy": True}
            self.assertEqual(self.client.post("/system/update/apply", data={"csrf_token": csrf, "revision": NEW, "image": "attacker"}).status_code, 202)
            request.assert_called_once_with("apply", NEW, str(self.control))

    def test_missing_companion_shows_manual_bootstrap_instead_of_fake_success(self):
        self.login()
        result = self.client.get("/system/update/status")
        self.assertFalse(result.json["supported"])
        page = self.client.get("/system/update").get_data(as_text=True)
        self.assertIn("首次启用", page)
        self.assertIn("data-update-apply disabled", page)
        self.assertEqual(call("status", directory=str(self.control))["phase"], "unavailable")

    def test_maintenance_stops_writes_while_status_and_login_remain_available(self):
        csrf = self.login()
        (self.control / "maintenance").touch()
        with patch("autosign.app.update_client.call", return_value={"busy": True}):
            self.assertEqual(self.client.get("/system/update/status").status_code, 200)
        self.assertEqual(self.client.post("/tasks/new", data={"csrf_token": csrf}).status_code, 503)
        self.assertEqual(self.client.get("/healthz").status_code, 200)
        self.assertEqual(self.app.extensions["store"].list_tasks(), [])


if __name__ == "__main__":
    unittest.main()
