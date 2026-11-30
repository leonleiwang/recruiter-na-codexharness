from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_SKILLS = {
    "hiring-request",
    "my-hiring-progress",
}

def test_codex_repo_skills_live_in_documented_agents_root():
    root = ROOT / ".agents" / "skills"
    found = {p.parent.name for p in root.glob("*/SKILL.md")} if root.exists() else set()
    assert found == EXPECTED_SKILLS


def test_no_duplicate_top_level_active_skills_tree():
    assert not (ROOT / "skills").exists()


def test_all_skill_frontmatter_names_match_directory_names():
    root = ROOT / ".agents" / "skills"
    for skill_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
        assert text.startswith("---\n")
        head = text.split("---", 2)[1]
        assert f"name: {skill_dir.name}" in head


def test_smoke_uses_the_configured_isolated_codex_binary(tmp_path):
    import os
    import subprocess

    pin = (ROOT / "config" / "CODEX_VERSION").read_text().strip()
    bin_path = tmp_path / "isolated codex"
    bin_path.write_text(
        '#!/bin/sh\n'
        f'if [ "$1" = "--version" ]; then echo "codex-cli {pin}"; exit 0; fi\n'
        '[ "$1" = "exec" ] || exit 91\n'
        'read -r prompt\n'
        'case "$prompt" in *RECRUITER_NA_CODEX_READY*) echo isolated-cli-invoked;; *) exit 92;; esac\n',
        encoding="utf-8",
    )
    bin_path.chmod(0o700)
    default = tmp_path / "codex"
    default.write_text("#!/bin/sh\nexit 93\n", encoding="utf-8")
    default.chmod(0o700)
    env = {**os.environ, "CODEX_HOME": str(tmp_path), "CODEX_BIN": str(bin_path), "PATH": f"{tmp_path}:/bin:/usr/bin"}
    result = subprocess.run(
        ["bash", str(ROOT / "scripts" / "smoke-codex.sh")], env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "isolated-cli-invoked"
