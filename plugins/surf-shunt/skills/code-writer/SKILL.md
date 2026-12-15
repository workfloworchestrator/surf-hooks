---
name: code-writer
description: "Delegate boilerplate code generation to the on-prem model (gpt-oss-120b by default). Use for tests, config, docstrings, type stubs, or any generation where >80% is predictable from reference files."
---

Replace `<skill-dir>` with the absolute directory containing this `SKILL.md`.
Use the skill tool's base directory in OpenCode or `${CLAUDE_PLUGIN_ROOT}/skills/code-writer`
in Claude Code. Run from your project directory so relative `--reference` and `--target`
paths are resolved there.

```bash
# Generate and write directly to the target file
"<skill-dir>/../../scripts/run-python" "<skill-dir>/../../scripts/shunt.py" code-write --spec "<what to generate>" --reference <ref-file> [<ref-file> ...] --target <output-path>

# Print to stdout instead (omit --target)
"<skill-dir>/../../scripts/run-python" "<skill-dir>/../../scripts/shunt.py" code-write --spec "<what to generate>" --reference <ref-file>
```

- `--reference` is required: pass the file(s) whose patterns the output must follow, plus the code under test when generating tests.
- An existing `--target` is never overwritten unless you pass `--force`.
- Each call is independent. To build on what was just generated, pass that file as a `--reference` for the next call.
- Review the output and make surgical edits for the part that needs real judgment. Run the tests/linters before reporting success.
- If the call fails (model unavailable, request too large), tell the user rather than retrying against another model.
