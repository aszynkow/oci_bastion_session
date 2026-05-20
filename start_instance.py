#!/usr/bin/env python3
"""Start an OCI compute instance if it is not already running."""

from __future__ import annotations

import argparse
import os
import time
from pathlib import Path


DEFAULT_PROFILE = "DEFAULT"
DEFAULT_POLL_SECONDS = 10
DEFAULT_TIMEOUT_SECONDS = 900
RUNNING_STATE = "RUNNING"
STARTING_STATE = "STARTING"
STOPPED_STATE = "STOPPED"
STOPPING_STATE = "STOPPING"
TERMINAL_STATES = {"TERMINATED", "TERMINATING"}


def parse_positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{value!r} is not a valid integer") from exc

    if number <= 0:
        raise argparse.ArgumentTypeError("value must be greater than zero")

    return number


def env_positive_int(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        return parse_positive_int(value)
    except argparse.ArgumentTypeError as exc:
        raise SystemExit(f"Invalid {name}: {exc}") from exc


def expanded_path(raw_path: str) -> Path:
    return Path(raw_path).expanduser().resolve()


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


def instance_label(instance) -> str:
    display_name = getattr(instance, "display_name", None)
    instance_id = getattr(instance, "id", None)
    if display_name and instance_id:
        return f"{display_name} ({instance_id})"
    return display_name or instance_id or "instance"


def get_instance(client, instance_id: str):
    try:
        return client.get_instance(instance_id).data
    except Exception as exc:
        raise SystemExit(f"Could not read instance {instance_id}.\n{exc}") from exc


def wait_for_state(
    client,
    instance_id: str,
    target_state: str,
    poll_seconds: int,
    timeout_seconds: int,
) -> None:
    deadline = time.monotonic() + timeout_seconds

    while True:
        instance = get_instance(client, instance_id)
        state = getattr(instance, "lifecycle_state", None)

        if state == target_state:
            print(f"Instance is now {target_state}: {instance_label(instance)}")
            return

        if state in TERMINAL_STATES:
            raise SystemExit(f"Instance reached terminal state {state}: {instance_label(instance)}")

        if time.monotonic() >= deadline:
            raise SystemExit(
                f"Timed out waiting for instance to reach {target_state}. "
                f"Last state: {state}"
            )

        print(f"Current instance state: {state}. Retrying in {poll_seconds} seconds...")
        time.sleep(poll_seconds)


def start_instance(client, instance_id: str) -> None:
    print("Starting instance...")
    try:
        response = client.instance_action(instance_id, "START")
    except Exception as exc:
        raise SystemExit(f"Failed to start instance {instance_id}.\n{exc}") from exc

    state = getattr(response.data, "lifecycle_state", None)
    if state:
        print(f"Start requested. Current instance state: {state}")
    else:
        print("Start requested.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Start an OCI compute instance if it is not already running."
    )
    parser.add_argument(
        "--instance-id",
        "--insatnce-id",
        dest="instance_id",
        default=os.environ.get("OCI_INSTANCE_ID"),
        required=os.environ.get("OCI_INSTANCE_ID") is None,
        help="Target compute instance OCID. Also accepts the typo alias --insatnce-id.",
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
        "--no-wait",
        action="store_true",
        help="Request start and exit without waiting for RUNNING.",
    )
    parser.add_argument(
        "--poll-seconds",
        type=parse_positive_int,
        default=env_positive_int("OCI_INSTANCE_POLL_SECONDS", DEFAULT_POLL_SECONDS),
        help=f"Polling interval while waiting for RUNNING. Default: {DEFAULT_POLL_SECONDS}",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=parse_positive_int,
        default=env_positive_int("OCI_INSTANCE_TIMEOUT_SECONDS", DEFAULT_TIMEOUT_SECONDS),
        help=f"Maximum seconds to wait for RUNNING. Default: {DEFAULT_TIMEOUT_SECONDS}",
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    oci = import_oci_sdk()
    config = load_oci_config(oci, args.config_file, args.profile, args.region)
    client = oci.core.ComputeClient(config)

    instance = get_instance(client, args.instance_id)
    state = getattr(instance, "lifecycle_state", None)
    print(f"Instance state: {state} - {instance_label(instance)}")

    if state == RUNNING_STATE:
        print("Instance is already running. Nothing to do.")
        return 0

    if state == STARTING_STATE:
        print("Instance is already starting.")
        if not args.no_wait:
            wait_for_state(
                client,
                args.instance_id,
                RUNNING_STATE,
                args.poll_seconds,
                args.timeout_seconds,
            )
        return 0

    if state == STOPPING_STATE:
        if args.no_wait:
            raise SystemExit("Instance is STOPPING. Rerun after it reaches STOPPED.")
        print("Instance is stopping. Waiting for STOPPED before starting it...")
        wait_for_state(
            client,
            args.instance_id,
            STOPPED_STATE,
            args.poll_seconds,
            args.timeout_seconds,
        )
        start_instance(client, args.instance_id)
    elif state == STOPPED_STATE:
        start_instance(client, args.instance_id)
    elif state in TERMINAL_STATES:
        raise SystemExit(f"Cannot start an instance in state {state}.")
    else:
        raise SystemExit(
            f"Instance is in state {state}; start is only attempted from {STOPPED_STATE}."
        )

    if not args.no_wait:
        wait_for_state(
            client,
            args.instance_id,
            RUNNING_STATE,
            args.poll_seconds,
            args.timeout_seconds,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
