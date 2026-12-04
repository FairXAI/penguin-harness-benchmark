Review the task requirements in {task} and the explicitly supplied baseline evidence indexed
by {baseline}: final code, optimization trajectory, scores, and feedback. Read the original
files referenced by that index, not just their summaries. Online scores belong to their own
submitted code; final-code scores and Harbor aggregate rewards are distinct.

From that evidence, write an initial Skill: reusable procedures that explain successful
approaches and address observed failures. The Skill should guide the solver to understand
the task, plan, act, check the result against the task's own requirements, and finish.
Ground the procedures in the evidence; do not invent outcomes. Output the initial Skill,
rather than solving the task again. Do not run the solver, grader, or an RSI optimizer.

Write the complete Skill folder at {skill}, with SKILL.md at its root and all supporting
files it needs. Use YAML front matter with name: {skill_name} and a concise description
stating what the Skill does and which task it applies to. Keep this name stable during training.
Keep instance answers and raw trajectories in the evidence archive, outside the Skill.
Do not read unrelated experiments, secrets or private grader files. Stop after writing
this one Skill. The caller validates and freezes the folder; it does not measure it here.
