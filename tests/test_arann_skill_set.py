"""A5: the arann install set — every name is a skill here, `bundle arann` lists it, and
`ops/install-skills.sh --arann` installs exactly that set (nothing hosted-only)."""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills"))
import exposure  # noqa: E402


def test_every_skill_in_the_arann_set_exists():
    present = {d.name for d in exposure.skill_dirs()}
    assert exposure.ARANN <= present, sorted(exposure.ARANN - present)


def test_the_arann_set_holds_the_front_door_and_the_chain_skills():
    for name in ("mnem-arann", "mnem-archivist-operator", "metarium-chain-operator", "metarium-chain-deployment"):
        assert name in exposure.ARANN
    for hosted_only in ("mnem-concierge", "mnem-directory", "mnem-custodian-console-testing", "mnem-rebrand"):
        assert hosted_only not in exposure.ARANN


def test_bundle_arann_lists_the_set(capsys):
    assert exposure.bundle("arann") == 0
    assert set(capsys.readouterr().out.split()) == exposure.ARANN


def test_install_arann_installs_exactly_the_set(tmp_path):
    env = {**os.environ, "CLAUDE_SKILLS_DIR": str(tmp_path)}
    r = subprocess.run(["bash", str(ROOT / "ops" / "install-skills.sh"), "--arann"], env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    installed = {p.name for p in tmp_path.iterdir()}
    assert installed == exposure.ARANN
    assert all((tmp_path / n).is_symlink() for n in installed)


def test_install_refuses_an_unknown_flag(tmp_path):
    r = subprocess.run(["bash", str(ROOT / "ops" / "install-skills.sh"), "--everything"],
                       env={**os.environ, "CLAUDE_SKILLS_DIR": str(tmp_path)}, capture_output=True, text=True)
    assert r.returncode == 2 and not any(tmp_path.iterdir())
