"""Replace the updater from an ephemeral container using the same app image."""
import json
import os
from pathlib import Path
import time

from .update_client import CONTROL_DIR, call
from .updater import Deployment, DIGEST, IMAGE, IMAGE_SOURCE, JOB, REVISION, UpdateError


def run(arguments):
    if len(arguments) != 4:
        raise SystemExit("Invalid updater handoff.")
    job, revision, image, previous = arguments
    if (not JOB.fullmatch(job) or not REVISION.fullmatch(revision)
            or not DIGEST.fullmatch(previous)
            or not (DIGEST.fullmatch(image) or image.startswith(IMAGE + "@")
                    and DIGEST.fullmatch(image[len(IMAGE) + 1:]))):
        raise SystemExit("Invalid updater handoff.")
    directory = Path(os.environ.get("AUTOSIGN_UPDATE_DIR", CONTROL_DIR))
    deployment = Deployment(os.environ["AUTOSIGN_DEPLOY_DIR"], "/data")

    def authorized():
        raw = (directory / "state.json").read_bytes()
        if len(raw) > 32768:
            raise UpdateError("Invalid updater state.")
        state = json.loads(raw)
        if (state.get("job") != job or state.get("phase") != "success"
                or state.get("target_revision") != revision or state.get("handoff_image") != image
                or not state.get("handoff_pending")):
            raise UpdateError("Updater handoff is no longer current.")

    def replace(target):
        deployment.compose("up", "-d", "--no-deps", "--no-build", "--pull", "never",
                           "--wait", "--wait-timeout", "90", "updater", image=target, timeout=130)

    replaced = False
    try:
        deadline = time.monotonic() + 60
        while True:
            authorized()
            if not (directory / "maintenance").exists():
                break
            if time.monotonic() >= deadline:
                raise UpdateError("Application maintenance has not finished.")
            time.sleep(0.5)
        config = json.loads(deployment.command(["image", "inspect", image]))[0]
        env = dict(item.split("=", 1) for item in config["Config"].get("Env", []) if "=" in item)
        if (env.get("AUTOSIGN_BUILD_REVISION") != revision or env.get("AUTOSIGN_UPDATE_PROTOCOL") != "1"
                or config["Config"].get("Labels", {}).get("org.opencontainers.image.source") != IMAGE_SOURCE):
            raise UpdateError("Updater image metadata mismatch.")
        current = deployment.current()
        if not current["healthy"] or current["revision"] != revision or current["image"] != config["Id"]:
            raise UpdateError("Application changed before updater handoff.")
        authorized()
        replaced = True
        replace(image)
        result = call("handoff_complete", job, directory=directory, timeout=180)
        if not result.get("ok"):
            raise UpdateError("Updater handoff was not acknowledged.")
        print("Application and updater now share one image.", flush=True)
    except Exception:
        # Never restore the application or database after its committed update.
        # If companion replacement failed, bring back only that companion.
        if replaced:
            try:
                authorized()
                replace(previous)
            except Exception:
                pass
        call("handoff_failed", job, directory=directory, timeout=15)
        raise SystemExit("Application is healthy; updater synchronization needs a full terminal update.") from None
