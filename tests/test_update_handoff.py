"""Companion self-replacement must never restart the app or restore its data."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from autosign.update_handoff import run
from autosign.updater import Deployment, IMAGE, IMAGE_SOURCE, UpdateError


JOB = "a" * 32
REVISION = "b" * 40
IMAGE_ID = "sha256:" + "c" * 64
PREVIOUS = "sha256:" + "d" * 64
TARGET = IMAGE + "@sha256:" + "e" * 64


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = {"job": JOB, "phase": "success", "target_revision": REVISION,
                      "handoff_image": TARGET, "handoff_pending": True}
        self.write_state()
        self.environment = patch.dict("os.environ", {"AUTOSIGN_UPDATE_DIR": str(self.root),
                                                    "AUTOSIGN_DEPLOY_DIR": "/fixture/install"})
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.deployment = Mock()
        self.deployment.current.return_value = {"healthy": True, "revision": REVISION, "image": IMAGE_ID}
        self.deployment.command.return_value = json.dumps([{
            "Id": IMAGE_ID, "Config": {"Env": ["AUTOSIGN_BUILD_REVISION=" + REVISION,
                                               "AUTOSIGN_UPDATE_PROTOCOL=1"],
                                      "Labels": {"org.opencontainers.image.source": IMAGE_SOURCE}}}])

    def write_state(self):
        (self.root / "state.json").write_text(json.dumps(self.state))

    def execute(self, callback=None):
        with patch("autosign.update_handoff.Deployment", return_value=self.deployment), \
                patch("autosign.update_handoff.call", return_value={"ok": True}) as call:
            if callback:
                call.side_effect = callback
            run([JOB, REVISION, TARGET, PREVIOUS])
            return call

    def test_helper_replaces_only_updater_using_the_already_downloaded_image(self):
        call = self.execute()
        args, kwargs = self.deployment.compose.call_args
        self.assertEqual(args[-1], "updater")
        self.assertIn("--no-deps", args)
        self.assertIn("--no-build", args)
        self.assertEqual(args[args.index("--pull") + 1], "never")
        self.assertEqual(kwargs["image"], TARGET)
        self.deployment.compose.assert_called_once()
        self.deployment.stop.assert_not_called()
        self.deployment.restore.assert_not_called()
        call.assert_called_once_with("handoff_complete", JOB, directory=self.root, timeout=180)

    def test_failed_companion_replacement_restores_only_the_previous_companion(self):
        self.deployment.compose.side_effect = [UpdateError("secret Docker output"), ""]
        with self.assertRaises(SystemExit) as error:
            self.execute()
        self.assertNotIn("secret", str(error.exception))
        calls = self.deployment.compose.call_args_list
        self.assertEqual([item.kwargs["image"] for item in calls], [TARGET, PREVIOUS])
        self.assertTrue(all(item.args[-1] == "updater" for item in calls))
        self.deployment.stop.assert_not_called()
        self.deployment.restore.assert_not_called()

    def test_stale_job_and_unhealthy_or_changed_application_cannot_replace_updater(self):
        for change in ("job", "phase", "pending", "application", "healthy", "metadata"):
            with self.subTest(change=change):
                self.state.update(job=JOB, phase="success", handoff_pending=True)
                self.deployment.reset_mock()
                self.deployment.current.return_value = {"healthy": True, "revision": REVISION, "image": IMAGE_ID}
                if change == "job":
                    self.state["job"] = "f" * 32
                elif change == "phase":
                    self.state["phase"] = "starting"
                elif change == "pending":
                    self.state["handoff_pending"] = False
                elif change == "application":
                    self.deployment.current.return_value["image"] = PREVIOUS
                elif change == "healthy":
                    self.deployment.current.return_value["healthy"] = False
                elif change == "metadata":
                    self.deployment.command.return_value = '[{"Config":{"Env":[],"Labels":{}}}]'
                self.write_state()
                with self.assertRaises(SystemExit):
                    self.execute()
                self.deployment.compose.assert_not_called()

    def test_helper_does_not_undo_a_completed_handoff_if_acknowledgement_is_lost(self):
        def lost_acknowledgement(*args, **kwargs):
            self.state["handoff_pending"] = False
            self.write_state()
            return {"error": "connection interrupted"}
        with self.assertRaises(SystemExit):
            self.execute(lost_acknowledgement)
        self.deployment.compose.assert_called_once()

    def test_invalid_arguments_never_touch_docker_or_state(self):
        for args in ([], [JOB, REVISION, "latest", PREVIOUS], ["../escape", REVISION, TARGET, PREVIOUS],
                     [JOB, REVISION, TARGET, "--force"], [JOB, REVISION, "other/image@sha256:" + "e" * 64, PREVIOUS]):
            with self.subTest(args=args), patch("autosign.update_handoff.Deployment") as deployment:
                with self.assertRaises(SystemExit):
                    run(args)
                deployment.assert_not_called()


class HandoffLaunchTests(unittest.TestCase):
    def deployment(self, updater_image=PREVIOUS):
        deployment = Deployment.__new__(Deployment)
        deployment.current = Mock(return_value={"healthy": True, "revision": REVISION, "image": IMAGE_ID})
        deployment.updater = Mock(return_value={"image": updater_image, "healthy": True})
        deployment.command = Mock(return_value="")
        deployment.compose = Mock(return_value="f" * 64)
        return deployment

    def test_retargets_latest_only_after_health_and_helper_shares_exact_candidate_image(self):
        deployment = self.deployment()
        self.assertTrue(deployment.handoff_updater(TARGET, JOB, REVISION))
        deployment.command.assert_called_once_with(["image", "tag", IMAGE_ID, IMAGE + ":latest"], timeout=15)
        args, kwargs = deployment.compose.call_args
        self.assertEqual(args[:3], ("run", "-d", "--rm"))
        self.assertIn("--no-deps", args)
        self.assertIn("--handoff", args)
        self.assertEqual(args[-4:], (JOB, REVISION, TARGET, PREVIOUS))
        self.assertEqual(kwargs["image"], TARGET)

    def test_already_shared_image_needs_no_extra_container(self):
        deployment = self.deployment(IMAGE_ID)
        self.assertFalse(deployment.handoff_updater(TARGET, JOB, REVISION))
        deployment.compose.assert_not_called()

    def test_unhealthy_app_never_retags_or_launches_helper(self):
        deployment = self.deployment()
        deployment.current.return_value["healthy"] = False
        with self.assertRaises(UpdateError):
            deployment.handoff_updater(TARGET, JOB, REVISION)
        deployment.command.assert_not_called()
        deployment.compose.assert_not_called()


class UpdaterIdentityTests(unittest.TestCase):
    def test_compose_oneoff_helpers_are_excluded_from_service_identity(self):
        deployment = Deployment.__new__(Deployment)
        deployment.compose = Mock(side_effect=[json.dumps({"services": {"updater": {"image": IMAGE + ":latest"}}}),
                                               "1" * 64 + "\n" + "2" * 64 + "\n"])
        service = {"Image": PREVIOUS, "Config": {"Labels": {"com.docker.compose.service": "updater",
                                                          "com.docker.compose.oneoff": "False"}},
                   "State": {"Health": {"Status": "healthy"}}}
        helper = {"Image": IMAGE_ID, "Config": {"Labels": {"com.docker.compose.service": "updater",
                                                         "com.docker.compose.oneoff": "True"}}}
        deployment.command = Mock(return_value=json.dumps([helper, service]))
        self.assertEqual(deployment.updater(), {"image": PREVIOUS, "healthy": True})
        deployment.command.assert_called_once_with(["container", "inspect", "1" * 64, "2" * 64])

    def test_missing_or_multiple_regular_companions_fail_closed(self):
        for count in (0, 2):
            deployment = Deployment.__new__(Deployment)
            deployment.compose = Mock(side_effect=[json.dumps({"services": {"updater": {"image": IMAGE + ":latest"}}}), "1" * 64])
            item = {"Config": {"Labels": {"com.docker.compose.service": "updater", "com.docker.compose.oneoff": "False"}}}
            deployment.command = Mock(return_value=json.dumps([item] * count))
            with self.subTest(count=count), self.assertRaises(UpdateError):
                deployment.updater()

