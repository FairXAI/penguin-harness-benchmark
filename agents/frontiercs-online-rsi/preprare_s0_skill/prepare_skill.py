"""Import the declared baseline set and generate the common S_0 exactly once."""
from pathlib import Path

from ..artifacts import conditions, copy_tree, digest, evidence, import_baseline, load_initial, normalize_skill, write_json


def prepare_skill(config, output):
    output = Path(output).resolve()
    if output.exists():
        # Loading a valid existing S_0 is explicit reuse, not another generation call.
        record, _ = load_initial(output, config.identity)
        if record.get("conditions") != conditions(config):
            raise ValueError("S_0 fixed solver inputs differ from configuration")
        return record
    if config.initial_skill and config.initial_skill.resolve() != output:
        record, source = load_initial(config.initial_skill, config.identity)
        if record.get("conditions") != conditions(config):
            raise ValueError("S_0 fixed solver inputs differ from configuration")
        copy_tree(config.initial_skill, output)
        return record
    if not config.baseline:
        raise ValueError("prepare-skill requires explicit completed baseline trials")
    output.mkdir(parents=True)
    config.save(output / "config.json")
    records = []
    for i, trial in enumerate(config.baseline):
        records.append(import_baseline(trial, output / "baseline" / str(i), config))
    write_json(output / "baseline-index.json", records)
    (output / "public-task.md").write_text((config.task / "instruction.md").read_text())
    name = config.initial_skill_name
    generated = output / "generated-skill" / name
    prompt = Path(__file__).with_name("initial_skill.md").read_text().format(
        task=output / "public-task.md", baseline=output / "baseline-index.json", skill=generated, skill_name=name)
    from ..run import native_session
    usage = native_session(config, config.generator or config.native, output / "generation", prompt, workspace=output)
    normalize_skill(generated, output / "skill", name)
    # A single-baseline code start is well-defined. Multiple baselines need an explicit choice
    # before continue_code; fresh experiments do not consume any of these answers.
    if len(records) == 1:
        archived = Path(records[0]["archive"])
        snapshot = archived / "agent/measurement"
        if (snapshot / "snapshot.json").exists():
            snap = evidence.verify_snapshot(snapshot)
            if len(snap["answers"]) == 1 and snap["answers"][0]["sha256"] == records[0]["final_code"]["sha256"]:
                copy_tree(snapshot, output / "baseline-code")
    record = {"schema_version": 1, "identity": config.identity, "conditions": conditions(config), "skill_sha256": digest(output / "skill"),
              "baseline": records, "prompt_sha256": digest(output / "generation/prompt.md"),
              "generation": (config.generator or config.native).model_dump(mode="json"),
              "generation_logs_sha256": digest(output / "generation/logs"),
              "skill_name": name, "raw_skill_sha256": digest(output / "generated-skill"),
              "usage": usage, "cost_scope": "shared_initialization_once"}
    write_json(output / "initial.json", record)
    for p in [output / "skill", *(output / "skill").rglob("*")]:
        p.chmod(0o555 if p.is_dir() or p.stat().st_mode & 0o111 else 0o444)
    return record
