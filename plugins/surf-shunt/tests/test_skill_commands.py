import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(("skill", "subcommand"), [("bulk-reader", "bulk-read"), ("code-writer", "code-write")])
def test_skill_commands_start_from_project_directory(tmp_path: Path, skill: str, subcommand: str) -> None:
    plugin_dir = tmp_path / "installed plugin"
    skill_dir = plugin_dir / "skills" / skill
    skill_dir.mkdir(parents=True)
    scripts_dir = plugin_dir / "scripts"
    scripts_dir.mkdir()
    for script in ("run-python", "shunt.py"):
        shutil.copy2(PLUGIN_ROOT / "scripts" / script, scripts_dir)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python3").symlink_to(sys.executable)
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    instructions = (PLUGIN_ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8")
    command_block = instructions.split("```bash\n", 1)[1].split("```", 1)[0]
    commands = []
    for line in command_block.splitlines():
        argv = shlex.split(line.replace("<skill-dir>", str(skill_dir)), comments=True)
        if argv:
            commands.append(argv)
    assert commands

    # --help exercises the documented entry point without contacting the model.
    for launcher, script, command, *_ in commands:
        result = subprocess.run(
            [launcher, script, command, "--help"],
            cwd=project_dir,
            env={"PATH": str(bin_dir)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.startswith(f"usage: shunt.py {subcommand} ")
