"""Telegram-owned database, credentials and receiver gate deployment."""
import base64
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

from switchboard_shared import deployment as shared


def validate_key(path: Path) -> None:
    key = shared.read_bearer(path)
    # The application accepts existing Fernet keys and managed 64-char seeds.
    if re.fullmatch(r"[A-Za-z0-9_-]{64}", key):
        return
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}=", key) or len(base64.urlsafe_b64decode(key)) != 32:
        raise shared.DeploymentError("Invalid Telegram encryption key")


def deploy(standalone: bool) -> None:
    root = Path(__file__).resolve().parent
    values = shared.read_environment(standalone_name="telegramhub" if standalone else None)
    state = Path(values["SWITCHBOARD_ADDON_STATE_DIR"])
    name, network = values["SWITCHBOARD_ADDON_INSTANCE_NAME"], values["SWITCHBOARD_NETWORK"]
    os.umask(0o077)
    owned = shared.check_namespace(shared.inspect_containers(), name, state, network)
    shared.ensure_network(network, standalone=standalone)
    state.mkdir(parents=True, mode=0o700, exist_ok=True)
    shared.private_directory(state)
    data, secrets = state / "database", state / "secrets"
    key, admin = secrets / "encryptionkey", secrets / "admintoken"
    database, marker = data / "telegram.sqlite3", state / ".initialized"
    if not any(state.iterdir()):
        if owned:
            raise shared.DeploymentError("Retained Telegram state is missing")
        shared.private_directory(data, create=True)
        shared.private_directory(secrets, create=True)
        shared.create_token(key)
        shared.create_token(admin)
    shared.private_directory(data)
    shared.private_directory(secrets)
    validate_key(key)
    shared.read_bearer(admin, min_length=32)
    if marker.exists() or marker.is_symlink():
        if shared.private_file(marker).read_text() != "1\n" or not database.is_file():
            raise shared.DeploymentError("Retained Telegram database missing or invalid marker")
    if database.exists() or database.is_symlink():
        shared.private_file(database)
        # Accept the old schema too; the application owns its migrations.
        with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='bots'").fetchone():
                raise shared.DeploymentError("Invalid retained Telegram database")
    gate = data / "receiver.enabled"
    if gate.exists() or gate.is_symlink():
        shared.private_file(gate)
    # Do not create, remove, or otherwise toggle the receiver gate.
    rendered = shared.single_service_compose(
        (root / "compose.addon.yaml").read_text(), "telegramhub", name,
        standalone_port=8781 if standalone else None)
    shared.compose_up(root, rendered, values)
    shared.private_file(database)
    marker.write_text("1\n")


if __name__ == "__main__":
    try:
        if sys.argv[1:] not in ([], ["--standalone"]):
            raise shared.DeploymentError("Expected no arguments or --standalone")
        deploy(sys.argv[1:] == ["--standalone"])
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(f"Telegram deployment failed: {exc}", file=sys.stderr)
        sys.exit(1)
