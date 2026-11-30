"""Real Docker upgrade and failed-migration rollback on isolated CI fixtures.

Registry lookup is replaced by local candidate images; container replacement,
health checks, Compose, database backup and rollback use production code.
"""
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
OLD = "0" * 40
BAD = "f" * 40


def inside(good_image, bad_image, revision, obsolete_image):
    sys.path.insert(0, str(ROOT))
    from autosign.updater import Deployment, Manager

    class LocalCandidate(Deployment):
        candidate = good_image

        def handoff_updater(self, image, job, revision):
            # This transaction fixture owns an in-process Manager, not the
            # socket daemon. Real companion replacement is checked outside.
            return False

        def prepare(self, release):
            # CI has not published these images. Use their immutable local IDs.
            info = json.loads(self.command(["image", "inspect", self.candidate]))[0]
            env = dict(item.split("=", 1) for item in info["Config"]["Env"] if "=" in item)
            assert env["AUTOSIGN_BUILD_REVISION"] == release["revision"]
            return self.candidate

    deployment = LocalCandidate(os.environ["AUTOSIGN_DEPLOY_DIR"], "/data")
    assert deployment.current()["revision"] == OLD
    release = {"revision": revision, "protocol": "1", "digest": "sha256:" + "1" * 64}
    manager = Manager(deployment, "/run/autosign-update", fetch=lambda: dict(release))

    def transact(expected):
        manager.begin(release["revision"])
        deadline = time.monotonic() + 210
        # Success is durably committed before cleanup; maintenance ends only
        # after cleanup finishes. Wait for the complete transaction, not just
        # its already-healthy application replacement.
        while (manager.status()["busy"] or Path("/run/autosign-update/maintenance").exists()) and time.monotonic() < deadline:
            time.sleep(0.2)
        assert manager.status()["phase"] == expected, manager.status()
        with sqlite3.connect("/data/autosign.db") as db:
            assert db.execute("SELECT value FROM update_fixture").fetchone()[0] == "preserved"
        assert not Path("/run/autosign-update/maintenance").exists()

    transact("success")
    assert deployment.current()["revision"] == revision
    remaining = deployment.command(["image", "ls", "--quiet", "--no-trunc"])
    assert obsolete_image not in remaining, "Unused obsolete image was not cleaned"
    assert manager.state["cleaned_images"] >= 1
    release["revision"] = BAD
    deployment.candidate = bad_image
    transact("rolled_back")
    assert deployment.current()["revision"] == revision
    print("Real Docker update, safe old-image cleanup and failed-migration rollback passed.")


def outside():
    image = os.environ["AUTOSIGN_IMAGE"]
    revision = os.environ["GITHUB_SHA"]
    fixture_id = secrets.token_hex(4)
    baseline = "ghcr.io/mini3535/multi-site-checkin:latest"
    bad_tag = "autosign-bad-update:" + fixture_id
    env = {key: value for key, value in os.environ.items() if key not in ("AUTOSIGN_IMAGE", "COMPOSE_FILE", "COMPOSE_PROFILES", "COMPOSE_PROJECT_NAME")}
    with tempfile.TemporaryDirectory(prefix="autosign-update-") as directory:
        root = Path(directory)
        env["PWD"] = str(root)

        def run(args, timeout=240):
            result = subprocess.run(args, cwd=root, env=env, capture_output=True, timeout=timeout)
            if result.returncode:
                # Only fixed Docker commands are run; never display Compose config.
                raise RuntimeError(result.stderr.decode()[-5000:])
            return result.stdout.decode().strip()

        def compose(*args):
            return run(["docker", "compose", "--project-directory", str(root), "-f", str(root / "compose.yaml"), *args])

        for name in ("compose.yaml", "seccomp_profile.json"):
            shutil.copyfile(ROOT / name, root / name)
        source_id = run(["docker", "image", "inspect", "--format", "{{.Id}}", image])
        baseline_file = root / "Baseline.Dockerfile"
        baseline_file.write_text("FROM " + image + "\nENV AUTOSIGN_BUILD_REVISION=" + OLD + "\n")
        # Fixtures extend a locally loaded, deliberately unpublished image.
        # The daemon builder can resolve it; the isolated cache builder cannot.
        run(["docker", "buildx", "build", "--builder", "default", "--load", "--build-arg", "SOURCE_DATE_EPOCH=1",
             "-f", str(baseline_file), "-t", baseline, "."])
        bad_file = root / "Bad.Dockerfile"
        bad_command = "import sqlite3; c=sqlite3.connect('/data/autosign.db'); c.execute(\"UPDATE update_fixture SET value='bad-migration'\"); c.commit(); raise SystemExit(1)"
        bad_file.write_text("FROM " + image + "\nENV AUTOSIGN_BUILD_REVISION=" + BAD + "\nCMD " + json.dumps(["python", "-c", bad_command]) + "\n")
        run(["docker", "buildx", "build", "--builder", "default", "--load", "-f", str(bad_file), "-t", bad_tag, "."])
        bad_id = run(["docker", "image", "inspect", "--format", "{{.Id}}", bad_tag])
        obsolete_file = root / "Obsolete.Dockerfile"
        obsolete_file.write_text("FROM " + image + "\nENV AUTOSIGN_BUILD_REVISION=" + "e" * 40 + "\n")
        obsolete_id = run(["docker", "buildx", "build", "--builder", "default", "--load", "--quiet", "--build-arg", "SOURCE_DATE_EPOCH=1",
                           "-f", str(obsolete_file), "."])
        config = run(["docker", "run", "--rm", image, "python", "init_config.py"])
        (root / ".env").write_text(config + "\nCOMPOSE_PROJECT_NAME=autosign-update-" + fixture_id + "\nPORT=18080\n")
        os.chmod(root / ".env", 0o600)
        try:
            compose("up", "-d", "--no-build", "--pull", "never", "--wait", "--wait-timeout", "90")
            compose("exec", "-T", "app", "python", "-c", "import sqlite3; c=sqlite3.connect('/data/autosign.db'); c.execute('CREATE TABLE update_fixture(value TEXT)'); c.execute(\"INSERT INTO update_fixture VALUES ('preserved')\"); c.commit()")
            # The isolated helper replaces the normal companion during this test.
            compose("stop", "updater")
            output = compose("run", "--rm", "--no-deps", "--pull", "never", "-T", "updater", "python", "tools/smoke_update.py", "--inside", source_id, bad_id, revision, obsolete_id)
            print(output)

            # Mirror an upgraded app with a still-running old companion. The
            # detached helper must replace that companion, share the app image,
            # and free the old full image without touching app identity/data.
            old_id = run(["docker", "image", "inspect", "--format", "{{.Id}}", baseline])
            app_id = compose("ps", "-q", "app")
            before_env = (root / ".env").read_bytes()
            job = secrets.token_hex(16)
            state = {"phase": "success", "message": "Fixture companion synchronization.",
                     "job": job, "target_revision": revision, "handoff_image": source_id,
                     "handoff_pending": True, "handoff_started": int(time.time()), "cleaned_images": 0}
            write_state = ("import os; from pathlib import Path; "
                           "p=Path('/run/autosign-update/state.json'); "
                           "p.write_text(" + repr(json.dumps(state)) + "); os.chmod(p,0o600)")
            compose("run", "--rm", "--no-deps", "--pull", "never", "-T", "updater", "python", "-c", write_state)
            compose("up", "-d", "--no-deps", "--no-build", "--pull", "never", "--wait", "--wait-timeout", "90", "updater")
            schedule = ("from autosign.updater import Deployment; "
                        "d=Deployment(" + repr(str(root)) + ",'/data'); "
                        "assert d.handoff_updater(" + repr(source_id) + "," + repr(job) + "," + repr(revision) + ")")
            compose("run", "--rm", "--no-deps", "--pull", "never", "-T", "updater", "python", "-c", schedule)
            deadline = time.monotonic() + 210
            while True:
                status = json.loads(compose("exec", "-T", "app", "python", "-c",
                                           "import json; from autosign.update_client import call; print(json.dumps(call('status')))") or "{}")
                if not status.get("busy") and status.get("phase") == "success" and status.get("current_revision") == revision:
                    break
                if time.monotonic() >= deadline:
                    raise AssertionError("Companion did not finish sharing the app image: " + repr(status))
                time.sleep(1)
            updater_id = compose("ps", "-q", "updater")
            assert run(["docker", "inspect", "--format", "{{.Image}}", updater_id]) == source_id
            assert compose("ps", "-q", "app") == app_id, "Companion synchronization restarted the app"
            assert (root / ".env").read_bytes() == before_env, "Companion synchronization changed secrets"
            compose("exec", "-T", "app", "python", "-c",
                    "import sqlite3; c=sqlite3.connect('/data/autosign.db'); assert c.execute('SELECT value FROM update_fixture').fetchone()[0]=='preserved'")
            assert old_id not in run(["docker", "image", "ls", "--quiet", "--no-trunc"]), "The old companion image is still pinned"
            assert run(["docker", "image", "inspect", "--format", "{{.Id}}", baseline]) == source_id
            print("Real companion self-replacement, single shared image, safe cleanup and unchanged app/data passed.")
        finally:
            compose("down", "--volumes", "--remove-orphans")
            run(["docker", "image", "rm", bad_tag, baseline])
            subprocess.run(["docker", "image", "rm", obsolete_id], cwd=root, env=env,
                           capture_output=True, timeout=30)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--inside"]:
        inside(*sys.argv[2:])
    else:
        outside()
