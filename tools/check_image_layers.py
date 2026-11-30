"""Prove a changed app/revision reuses the real image's dependency layers in CI."""
import json
import os
from pathlib import Path
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[1]


def run(*args):
    result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, timeout=300)
    if result.returncode:
        raise RuntimeError(result.stderr[-6000:])
    return result.stdout.strip()


def inspect(image):
    return json.loads(run("docker", "image", "inspect", image))[0]


def main():
    image = os.environ["AUTOSIGN_IMAGE"]
    original = inspect(image)
    fixture = "autosign-layer-check:" + os.environ.get("ARCH", "local")
    # A new source file changes COPY, while the new revision changes ENV. Both
    # must leave the expensive dependency layers byte-for-byte identical.
    with tempfile.NamedTemporaryFile(prefix=".image-layer-probe-", dir=ROOT / "autosign") as marker:
        marker.write(b"code-only update fixture\n")
        marker.flush()
        try:
            run("docker", "buildx", "build", "--load", "--build-arg",
                "AUTOSIGN_BUILD_REVISION=" + "0" * 40, "--tag", fixture, ".")
            candidate = inspect(fixture)
            before, after = original["RootFS"]["Layers"], candidate["RootFS"]["Layers"]
            assert len(before) > 1 and len(before) == len(after), (before, after)
            assert before[:-1] == after[:-1], "A code-only change rebuilt runtime layers"
            assert before[-1] != after[-1], "The fixture did not change the application layer"
            history = [json.loads(line) for line in run(
                "docker", "history", "--no-trunc", "--format", "{{json .}}", image).splitlines()]
            application = next(row["Size"] for row in history if row["CreatedBy"].startswith("COPY"))
            run("docker", "run", "--rm", image, "python", "-c",
                "from pathlib import Path; p=Path('/ms-playwright'); "
                "assert list(p.glob('chromium_headless_shell-*')); "
                "assert not list(p.glob('chromium-*')), 'unused full Chromium installed'")
            print(f"Image size: {original['Size'] / 1_000_000:.1f} MB")
            print(f"Code-only update shares {len(before) - 1} runtime layers; app layer: {application}")
            print("Only the required Chromium headless shell is installed.")
        finally:
            subprocess.run(["docker", "image", "rm", fixture], cwd=ROOT,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)


if __name__ == "__main__":
    main()
