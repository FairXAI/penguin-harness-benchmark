"""Read one explicitly selected Penguin model credential for a launcher's environment."""
import argparse
import sys
import tomllib
from pathlib import Path


def project_key(projects, *, project_id, provider, model_id):
    if Path(project_id).name != project_id or project_id in (".", ".."):
        raise ValueError("project_id must be a single directory name")
    path = Path(projects) / project_id / ".project_config.toml"
    with path.open("rb") as stream:
        models = tomllib.load(stream)["models"]
    keys = [m.get("api_key") for m in models
            if m.get("provider") == provider and m.get("model_id") == model_id]
    if len(keys) != 1 or not isinstance(keys[0], str) or not keys[0].strip():
        raise ValueError("model credential is missing or ambiguous")
    return keys[0]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("projects")
    parser.add_argument("--project-id", default="default_project")
    parser.add_argument("--provider", required=True)
    parser.add_argument("--model-id", required=True)
    args = parser.parse_args()
    sys.stdout.write(project_key(args.projects, project_id=args.project_id,
                                 provider=args.provider, model_id=args.model_id))
