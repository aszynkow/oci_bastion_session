#!/usr/bin/env python3
"""Create an OCI Bastion port-forwarding session and open the SSH tunnel."""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path


DEFAULT_PROFILE = "DEFAULT"
DEFAULT_SSH_PUBLIC_KEY = "~/.ssh/id_rsa_rove.pub"
DEFAULT_SSH_PRIVATE_KEY = "~/.ssh/id_rsa_rove"
DEFAULT_LOCAL_PORT = 5000
DEFAULT_REMOTE_PORT = 3389
DEFAULT_SESSION_TTL_SECONDS = 10800
DEFAULT_POLL_SECONDS = 10
DEFAULT_BASTION_SSH_PORT = 22
DEFAULT_SSH_CONNECT_RETRIES = 3
DEFAULT_SSH_RETRY_SECONDS = 5
FAILED_STATES = {"FAILED", "DELETING", "DELETED"}
REUSABLE_SESSION_STATES = {"ACTIVE", "CREATING"}


def parse_port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{value!r} is not a valid port number") from exc

    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")

    return port


def parse_positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{value!r} is not a valid integer") from exc

    if number <= 0:
        raise argparse.ArgumentTypeError("value must be greater than zero")

    return number


def parse_non_negative_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{value!r} is not a valid integer") from exc

    if number < 0:
        raise argparse.ArgumentTypeError("value must be zero or greater")

    return number


def env_port(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        return parse_port(value)
    except argparse.ArgumentTypeError as exc:
        raise SystemExit(f"Invalid {name}: {exc}") from exc


def env_positive_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        return parse_positive_int(value)
    except argparse.ArgumentTypeError as exc:
        raise SystemExit(f"Invalid {name}: {exc}") from exc


def env_non_negative_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        return parse_non_negative_int(value)
    except argparse.ArgumentTypeError as exc:
        raise SystemExit(f"Invalid {name}: {exc}") from exc


def expanded_path(raw_path: str) -> Path:
    return Path(raw_path).expanduser().resolve()


def require_file(raw_path: str, label: str) -> Path:
    path = expanded_path(raw_path)
    if not path.is_file():
        raise SystemExit(f"{label} not found: {path}")
    return path


def import_oci_sdk():
    try:
        import oci  # type: ignore[import-not-found]
    except ImportError as exc:
        raise SystemExit(
            "OCI Python SDK is not installed in this Python environment.\n"
            "Create and activate the venv first, then install requirements:\n"
            "  python -m venv .venv\n"
            "  source .venv/bin/activate\n"
            "  python -m pip install -r requirements.txt"
        ) from exc

    return oci


def load_oci_config(oci, config_file: str, profile: str, region: str | None) -> dict:
    config_path = str(expanded_path(config_file))
    try:
        config = oci.config.from_file(file_location=config_path, profile_name=profile)
    except Exception as exc:
        raise SystemExit(
            f"Could not load OCI profile {profile!r} from {config_path}.\n{exc}"
        ) from exc

    if region:
        config["region"] = region

    try:
        oci.config.validate_config(config)
    except Exception as exc:
        raise SystemExit(
            f"OCI profile {profile!r} is incomplete or invalid in {config_path}.\n{exc}"
        ) from exc

    return config


def resolve_target_private_ip(oci, config: dict, instance_id: str) -> str:
    compute_client = oci.core.ComputeClient(config)
    network_client = oci.core.VirtualNetworkClient(config)

    print("Resolving target private IP from instance primary VNIC...")
    try:
        instance = compute_client.get_instance(instance_id).data
        attachments = oci.pagination.list_call_get_all_results(
            compute_client.list_vnic_attachments,
            compartment_id=instance.compartment_id,
            instance_id=instance_id,
        ).data

        vnics = []
        for attachment in attachments:
            if getattr(attachment, "lifecycle_state", None) != "ATTACHED":
                continue
            vnic_id = getattr(attachment, "vnic_id", None)
            if not vnic_id:
                continue
            vnic = network_client.get_vnic(vnic_id).data
            if getattr(vnic, "lifecycle_state", None) == "AVAILABLE":
                vnics.append(vnic)
    except Exception as exc:
        raise SystemExit(
            "Could not resolve target private IP from --instance-id. "
            "Pass --target-private-ip explicitly or check compute/VNIC permissions.\n"
            f"{exc}"
        ) from exc

    if not vnics:
        raise SystemExit(
            "Could not find an attached VNIC for --instance-id. "
            "Pass --target-private-ip explicitly."
        )

    target_vnic = next((vnic for vnic in vnics if getattr(vnic, "is_primary", False)), vnics[0])
    private_ip = getattr(target_vnic, "private_ip", None)
    if not private_ip:
        raise SystemExit(
            "The selected VNIC does not have a private IP. "
            "Pass --target-private-ip explicitly."
        )

    print(f"Resolved target private IP: {private_ip}")
    return private_ip


def session_target_matches(session, args: argparse.Namespace) -> bool:
    details = getattr(session, "target_resource_details", None)
    if details is None:
        return False

    try:
        target_port = int(getattr(details, "target_resource_port", ""))
    except (TypeError, ValueError):
        return False

    return (
        getattr(details, "target_resource_id", None) == args.instance_id
        and getattr(details, "target_resource_private_ip_address", None) == args.target_private_ip
        and target_port == args.remote_port
    )


def session_sort_key(session) -> tuple[int, float]:
    state_rank = 1 if getattr(session, "lifecycle_state", None) == "ACTIVE" else 0
    time_created = getattr(session, "time_created", None)
    timestamp = time_created.timestamp() if hasattr(time_created, "timestamp") else 0.0
    return state_rank, timestamp


def find_existing_session(oci, client, args: argparse.Namespace) -> str | None:
    print("Checking for an existing matching Bastion session...")
    try:
        sessions = oci.pagination.list_call_get_all_results(
            client.list_sessions,
            args.bastion_id,
        ).data
    except Exception as exc:
        print(f"Could not list existing Bastion sessions; creating a new one. {exc}")
        return None

    matches = [
        session
        for session in sessions
        if getattr(session, "lifecycle_state", None) in REUSABLE_SESSION_STATES
        and session_target_matches(session, args)
    ]
    if not matches:
        print("No existing matching Bastion session found.")
        return None

    selected = sorted(matches, key=session_sort_key, reverse=True)[0]
    session_id = getattr(selected, "id", None)
    state = getattr(selected, "lifecycle_state", "UNKNOWN")
    if not session_id:
        return None

    print(
        "Reusing existing Bastion session: "
        f"{session_id} (state: {state}, target: {args.target_private_ip}:{args.remote_port})"
    )
    return session_id


def create_session(oci, client, args: argparse.Namespace, public_key_path: Path) -> str:
    public_key_content = public_key_path.read_text(encoding="utf-8").strip()
    display_name = args.display_name or f"ScriptedSession{datetime.now():%Y%m%d%H%M%S}"

    target_details = oci.bastion.models.CreatePortForwardingSessionTargetResourceDetails(
        target_resource_id=args.instance_id,
        target_resource_private_ip_address=args.target_private_ip,
        target_resource_port=args.remote_port,
    )
    key_details = oci.bastion.models.PublicKeyDetails(
        public_key_content=public_key_content,
    )
    create_details = oci.bastion.models.CreateSessionDetails(
        bastion_id=args.bastion_id,
        display_name=display_name,
        key_type="PUB",
        key_details=key_details,
        target_resource_details=target_details,
        session_ttl_in_seconds=args.session_ttl,
    )

    print("Creating OCI Bastion port-forwarding session...")
    try:
        response = client.create_session(create_details)
    except Exception as exc:
        raise SystemExit(f"Failed to create bastion session.\n{exc}") from exc

    session_id = getattr(response.data, "id", None)
    if not session_id:
        raise SystemExit("OCI did not return a bastion session OCID.")

    print(f"Bastion session created: {session_id}")
    return session_id


def wait_for_active(client, session_id: str, poll_seconds: int) -> None:
    print("Waiting for the session to become ACTIVE...")
    while True:
        try:
            response = client.get_session(session_id)
        except Exception as exc:
            raise SystemExit(f"Failed to read bastion session state.\n{exc}") from exc

        state = getattr(response.data, "lifecycle_state", None)
        details = getattr(response.data, "lifecycle_details", None)

        if state == "ACTIVE":
            print("Session is now ACTIVE.")
            return

        if state in FAILED_STATES:
            suffix = f" Details: {details}" if details else ""
            raise SystemExit(f"Session reached terminal state {state}.{suffix}")

        print(f"Current session state: {state}. Retrying in {poll_seconds} seconds...")
        time.sleep(poll_seconds)


def bastion_host(args: argparse.Namespace, region: str) -> str:
    if args.bastion_host:
        return args.bastion_host
    return f"host.bastion.{region}.oci.oraclecloud.com"


def ssh_command(
    args: argparse.Namespace,
    session_id: str,
    region: str,
    private_key_path: Path,
    ssh_executable: str,
) -> list[str]:
    local_forward = f"{args.local_port}:{args.target_private_ip}:{args.remote_port}"
    return [
        ssh_executable,
        "-i",
        str(private_key_path),
        "-N",
        "-L",
        local_forward,
        "-p",
        str(args.bastion_ssh_port),
        f"{session_id}@{bastion_host(args, region)}",
    ]


def printable_command(command: list[str]) -> str:
    if os.name == "nt":
        return subprocess.list2cmdline(command)
    return " ".join(shlex.quote(part) for part in command)


def tunnel_description(command: list[str]) -> str:
    try:
        local_forward = command[command.index("-L") + 1]
    except (ValueError, IndexError):
        return "local SSH port forwarding is active"

    parts = local_forward.split(":", 2)
    if len(parts) != 3:
        return local_forward

    local_port, target_ip, remote_port = parts
    return f"localhost:{local_port} -> {target_ip}:{remote_port}"


def stop_process(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return

    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def run_ssh(command: list[str], connect_retries: int, retry_seconds: int) -> int:
    print("Starting SSH port forwarding. Press Ctrl+C to stop the tunnel.")
    total_attempts = connect_retries + 1
    for attempt in range(1, total_attempts + 1):
        process = None
        try:
            process = subprocess.Popen(command)
            time.sleep(3)
            status = process.poll()
            if status is None:
                print(f"SSH tunnel established successfully: {tunnel_description(command)}")
                return process.wait()
        except KeyboardInterrupt:
            if process is not None:
                stop_process(process)
            print("\nTunnel stopped.")
            return 130

        if status != 255 or attempt == total_attempts:
            return status

        print(
            "SSH exited before the tunnel was established. "
            f"Retrying in {retry_seconds} seconds "
            f"({attempt}/{connect_retries})..."
        )
        time.sleep(retry_seconds)

    return 255


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Create an OCI Bastion port-forwarding session and open an SSH tunnel "
            "to the target private IP."
        )
    )
    parser.add_argument(
        "--bastion-id",
        required=True,
        help="OCI Bastion OCID. This replaces the hardcoded BASTION_ID from the shell script.",
    )
    parser.add_argument(
        "--profile",
        default=os.environ.get("OCI_PROFILE", DEFAULT_PROFILE),
        help=f"OCI config profile to use. Default: {DEFAULT_PROFILE}",
    )
    parser.add_argument(
        "--config-file",
        default=os.environ.get("OCI_CONFIG_FILE", "~/.oci/config"),
        help="Path to OCI config file. Default: ~/.oci/config",
    )
    parser.add_argument(
        "--region",
        default=os.environ.get("OCI_REGION"),
        help="OCI region override. Defaults to the region from the OCI profile.",
    )
    parser.add_argument(
        "--instance-id",
        "--target-resource-id",
        dest="instance_id",
        default=os.environ.get(
            "OCI_BASTION_INSTANCE_ID",
            os.environ.get("OCI_BASTION_TARGET_RESOURCE_ID"),
        ),
        help="Target compute instance OCID. Required unless OCI_BASTION_INSTANCE_ID is set.",
    )
    parser.add_argument(
        "--target-private-ip",
        default=os.environ.get("OCI_BASTION_TARGET_PRIVATE_IP"),
        help="Target private IP address. If omitted, the primary VNIC private IP is resolved from --instance-id.",
    )
    parser.add_argument(
        "--ssh-public-key",
        default=os.environ.get("OCI_BASTION_SSH_PUBLIC_KEY", DEFAULT_SSH_PUBLIC_KEY),
        help=f"Public SSH key path. Default: {DEFAULT_SSH_PUBLIC_KEY}",
    )
    parser.add_argument(
        "--ssh-private-key",
        default=os.environ.get("OCI_BASTION_SSH_PRIVATE_KEY", DEFAULT_SSH_PRIVATE_KEY),
        help=f"Private SSH key path. Default: {DEFAULT_SSH_PRIVATE_KEY}",
    )
    parser.add_argument(
        "--local-port",
        type=parse_port,
        default=env_port("OCI_BASTION_LOCAL_PORT", DEFAULT_LOCAL_PORT),
        help=f"Local listen port. Default: {DEFAULT_LOCAL_PORT}",
    )
    parser.add_argument(
        "--remote-port",
        type=parse_port,
        default=env_port("OCI_BASTION_REMOTE_PORT", DEFAULT_REMOTE_PORT),
        help=f"Target port. Default: {DEFAULT_REMOTE_PORT}",
    )
    parser.add_argument(
        "--session-ttl",
        type=parse_positive_int,
        default=env_positive_int("OCI_BASTION_SESSION_TTL", DEFAULT_SESSION_TTL_SECONDS),
        help=f"Session TTL in seconds. Default: {DEFAULT_SESSION_TTL_SECONDS}",
    )
    parser.add_argument(
        "--poll-seconds",
        type=parse_positive_int,
        default=env_positive_int("OCI_BASTION_POLL_SECONDS", DEFAULT_POLL_SECONDS),
        help=f"Polling interval while waiting for ACTIVE. Default: {DEFAULT_POLL_SECONDS}",
    )
    parser.add_argument(
        "--display-name",
        help="Optional OCI Bastion session display name.",
    )
    parser.add_argument(
        "--ssh-executable",
        default=os.environ.get("SSH_EXE"),
        help="Path to ssh executable. Defaults to the ssh found on PATH.",
    )
    parser.add_argument(
        "--bastion-host",
        help="Override bastion SSH host. Defaults to host.bastion.<region>.oci.oraclecloud.com.",
    )
    parser.add_argument(
        "--bastion-ssh-port",
        type=parse_port,
        default=env_port("OCI_BASTION_SSH_PORT", DEFAULT_BASTION_SSH_PORT),
        help=f"Bastion SSH port. Default: {DEFAULT_BASTION_SSH_PORT}",
    )
    parser.add_argument(
        "--no-connect",
        action="store_true",
        help="Create the bastion session and print the SSH command without running it.",
    )
    parser.add_argument(
        "--force-new-session",
        action="store_true",
        help="Skip reusable session lookup and create a new Bastion session.",
    )
    parser.add_argument(
        "--ssh-connect-retries",
        type=parse_non_negative_int,
        default=env_non_negative_int("OCI_BASTION_SSH_CONNECT_RETRIES", DEFAULT_SSH_CONNECT_RETRIES),
        help=f"SSH retry count after quick connection failures. Default: {DEFAULT_SSH_CONNECT_RETRIES}",
    )
    parser.add_argument(
        "--ssh-retry-seconds",
        type=parse_positive_int,
        default=env_positive_int("OCI_BASTION_SSH_RETRY_SECONDS", DEFAULT_SSH_RETRY_SECONDS),
        help=f"Seconds to wait between SSH retries. Default: {DEFAULT_SSH_RETRY_SECONDS}",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    oci = import_oci_sdk()

    if not args.instance_id:
        raise SystemExit(
            "Target compute instance OCID is required. "
            "Pass --instance-id or set OCI_BASTION_INSTANCE_ID."
        )

    private_key_path = require_file(args.ssh_private_key, "SSH private key")

    ssh_executable = args.ssh_executable or shutil.which("ssh")
    if not ssh_executable and not args.no_connect:
        raise SystemExit(
            "Could not find ssh on PATH. Install OpenSSH or pass --ssh-executable."
        )
    if not ssh_executable:
        ssh_executable = "ssh"

    config = load_oci_config(oci, args.config_file, args.profile, args.region)
    region = args.region or config.get("region")
    if not region:
        raise SystemExit("No OCI region found. Add region to the OCI profile or pass --region.")

    if not args.target_private_ip:
        args.target_private_ip = resolve_target_private_ip(oci, config, args.instance_id)

    client = oci.bastion.BastionClient(config)
    session_id = None
    if args.force_new_session:
        print("Skipping reusable session lookup; creating a new Bastion session.")
    else:
        session_id = find_existing_session(oci, client, args)

    if session_id is None:
        public_key_path = require_file(args.ssh_public_key, "SSH public key")
        session_id = create_session(oci, client, args, public_key_path)
    wait_for_active(client, session_id, args.poll_seconds)

    command = ssh_command(args, session_id, region, private_key_path, ssh_executable)
    print("SSH command:")
    print(f"  {printable_command(command)}")

    if args.no_connect:
        return 0

    return run_ssh(command, args.ssh_connect_retries, args.ssh_retry_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
