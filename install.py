#!/usr/bin/env python3
"""Install the local command and the Codex / AGY skills from this checkout."""
import argparse
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys


def install_agy_skill(root, agy_home):
    source = root / "skill/agy/SKILL.md"
    if not source.is_file():
        raise RuntimeError("The AGY skill source is absent.")
    skill_dir = agy_home / "skills/dsh-handoff"
    skill_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, skill_dir / "SKILL.md")
    return skill_dir


def install_files(root, bin_dir, codex_home, host_socket=None, agy_home=None):
    python = root / ".venv/bin/python"
    if not python.is_file():
        raise RuntimeError("The project virtual environment is absent. Install the dependencies first.")
    if codex_home is not None and agy_home is not None and Path(codex_home).resolve() == Path(agy_home).resolve():
        raise ValueError("codex_home and agy_home must be distinct directories.")
    bin_dir.mkdir(parents=True, exist_ok=True)
    command = bin_dir / "dsh-handoff"
    endpoint = "" if host_socket is None else "export DSH_HANDOFF_HOST_SOCKET=" + shlex.quote(str(host_socket)) + "\n"
    command.write_text("#!/bin/sh\n" + endpoint + "exec " + shlex.quote(str(python)) + " "
                       + shlex.quote(str(root / "handoff.py")) + ' "$@"\n')
    command.chmod(0o755)
    skill_dir = None
    if codex_home is not None:
        skill_dir = codex_home / "skills/dsh-handoff"
        skill_dir.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / "skill/SKILL.md", skill_dir / "SKILL.md")
    if agy_home is not None:
        agy_skill_dir = install_agy_skill(root, agy_home)
        return command, skill_dir, agy_skill_dir
    return command, skill_dir


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bin-dir", type=Path, default=Path.home() / ".local/bin")
    parser.add_argument("--codex-home", type=Path,
                        default=Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))))
    parser.add_argument("--agy-home", type=Path,
                        default=Path(os.environ.get("ANTIGRAVITY_CONFIG_HOME", str(Path.home() / ".gemini/config"))))
    parser.add_argument("--skip-codex-skill", action="store_true", help="Do not install the Codex skill.")
    parser.add_argument("--skip-agy-skill", action="store_true", help="Do not install the AGY skill.")
    parser.add_argument("--skip-deps", action="store_true", help="Use the existing project virtual environment.")
    parser.add_argument("--host-socket", type=Path, help="Select a side-by-side Web Host plugin socket for this command.")
    args = parser.parse_args()
    if sys.version_info < (3, 10) or os.name != "posix":
        raise SystemExit("Use Python 3.10 or later on Linux or WSL.")
    root = Path(__file__).resolve().parent
    python = root / ".venv/bin/python"
    if not args.skip_deps:
        uv = shutil.which("uv")
        if not python.exists():
            subprocess.run([uv, "venv", str(root / ".venv")] if uv else
                           [sys.executable, "-m", "venv", str(root / ".venv")], check=True)
        if uv:
            subprocess.run([uv, "pip", "install", "--python", str(python), "-r", str(root / "requirements.txt")], check=True)
        else:
            subprocess.run([str(python), "-m", "ensurepip"], check=True)
            subprocess.run([str(python), "-m", "pip", "install", "-r", str(root / "requirements.txt")], check=True)
    subprocess.run([str(python), "-c", "import yaml; from websockets.sync.client import unix_connect"], check=True)
    codex_home = None if args.skip_codex_skill else args.codex_home.expanduser().resolve()
    agy_home = None if args.skip_agy_skill else args.agy_home.expanduser().resolve()
    host_socket = args.host_socket.expanduser().resolve() if args.host_socket else None
    installed = install_files(root, args.bin_dir.expanduser().resolve(), codex_home, host_socket, agy_home=agy_home)
    command = installed[0]
    codex_skill = installed[1]
    agy_skill = installed[2] if len(installed) > 2 else None
    lines = [f"Command: {command}"]
    if codex_skill is not None:
        lines.append(f"Codex skill: {codex_skill}")
    if agy_skill is not None:
        lines.append(f"AGY skill: {agy_skill}")
    lines.append("Keep this checkout at its current path.")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
