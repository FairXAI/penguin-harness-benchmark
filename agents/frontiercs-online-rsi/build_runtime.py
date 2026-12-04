"""Build the native method's source version once; measurements install that exact build."""
import json
import subprocess
import uuid
from pathlib import Path

from .artifacts import archive_fingerprint, copy_tree, digest, freeze, write_json


def build_runtime(config, run_dir, request):
    if config.algorithm != "rrsi" or config.source is None:
        raise ValueError("source evolution is not configured")
    run_dir = Path(run_dir).resolve()
    out = run_dir / "runtime-builds" / uuid.uuid4().hex
    out.mkdir(parents=True)
    record = {"status": "building", "harness_version": request["harness_version"],
              "recipe": config.source_build_command}
    try:
        record["source"] = freeze(Path(request["source"]), run_dir / "artifacts", "source")
        copy_tree(record["source"]["path"], out / "source")
        bundle = out / "runtime.tar.gz"
        command = [arg.replace("{source}", str(out / "source")).replace("{bundle}", str(bundle))
                   for arg in config.source_build_command]
        write_json(out / "command.json", command)
        with (out / "build.log").open("w") as log:
            subprocess.run(command, cwd=out / "source", stdout=log, stderr=subprocess.STDOUT, check=True)
        initial = json.loads((run_dir / "versions/initial.json").read_text())
        if record["source"]["sha256"] == initial["source"]["sha256"]:
            if archive_fingerprint(bundle) != archive_fingerprint(config.install_bundle):
                raise ValueError("initial source build differs from the fixed baseline runtime")
        record["build"] = freeze(bundle, run_dir / "artifacts", "builds")
        record["status"] = "ok"
    except Exception as exc:
        record.update(status="failed", error=f"{type(exc).__name__}: {exc}")
        raise
    finally:
        write_json(out / "result.json", record)
    return {**record, "build_record": str(out / "result.json")}


def recorded_build(config, run_dir, request, source):
    path = Path(request.build_record).resolve()
    if (Path(run_dir).resolve() / "runtime-builds") not in path.parents:
        raise ValueError("build record must belong to this run")
    record = json.loads(path.read_text())
    if (record["status"] != "ok" or record["source"]["sha256"] != source["sha256"]
            or record["recipe"] != config.source_build_command
            or record["harness_version"] != request.harness_version):
        raise ValueError("candidate source/build binding differs")
    build = record["build"]
    if digest(build["path"]) != build["sha256"] or digest(request.install_bundle) != build["sha256"]:
        raise ValueError("candidate bundle is not the recorded source build")
    return build
