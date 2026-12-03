"""Build SSH commands for recording-rig diagnostics and sound control."""
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[2] / ".env")


def ssh_command(remote_command):
    host = os.environ["PEPPER_SSH_HOST"]
    user = os.getenv("PEPPER_SSH_USER", "nao")
    command = ["ssh", "-o", "ConnectTimeout=5", f"{user}@{host}", remote_command]
    if os.getenv("SSHPASS"):
        return ["sshpass", "-e", *command]
    return command
