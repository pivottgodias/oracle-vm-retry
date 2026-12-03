#!/usr/bin/env python3
"""Retry Always Free A1.Flex VM creation. Identifiers come from env/secrets only."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import oci
from oci.core import ComputeClient, VirtualNetworkClient
from oci.core.models import (
    CreateVnicDetails,
    InstanceSourceViaImageDetails,
    LaunchInstanceDetails,
    LaunchInstanceShapeConfigDetails,
)
from oci.exceptions import ServiceError
from oci.pagination import list_call_get_all_results

SHAPE = "VM.Standard.A1.Flex"
ALLOWED_SHAPE = "VM.Standard.A1.Flex"
DISPLAY_NAME = "vm-thomaz"
# Always Free A1 Flex only, descending. Never E2.Micro or any non-A1 shape.
SIZE_STEPS = ((4, 24), (2, 12), (1, 6))
BOOT_GB = 100
SIZE_GAP_SECONDS = 5
RATE_LIMIT_BACKOFF_SECONDS = 120

REQUIRED = (
    "OCI_USER_OCID",
    "OCI_FINGERPRINT",
    "OCI_TENANCY_OCID",
    "OCI_REGION",
    "OCI_API_KEY",
    "OCI_SSH_PUBLIC_KEY",
    "OCI_AD",
    "OCI_SUBNET_OCID",
    "OCI_IMAGE_OCID",
    "GROKBOT_WEBHOOK_URL",
    "GROKBOT_WEBHOOK_SECRET",
)


def log(msg: str) -> None:
    print(msg, flush=True)


def require_env() -> None:
    missing = [name for name in REQUIRED if not os.environ.get(name, "").strip()]
    if missing:
        log("Missing required secrets: " + ", ".join(missing))
        sys.exit(1)
    if SHAPE != ALLOWED_SHAPE or not str(SHAPE).startswith("VM.Standard.A1."):
        log("Refusing to run: shape is not the Always Free A1 Flex shape.")
        sys.exit(1)
    if any(ocpus <= 0 or memory <= 0 or ocpus > 4 or memory > 24 for ocpus, memory in SIZE_STEPS):
        log("Refusing to run: a configured size is outside the Always Free A1 Flex cap (4 OCPU / 24 GB).")
        sys.exit(1)


def write_oci_config(tmpdir: Path) -> dict:
    key_path = tmpdir / "key.pem"
    key_path.write_text(os.environ["OCI_API_KEY"].replace("\r\n", "\n").strip() + "\n")
    key_path.chmod(0o600)
    config_path = tmpdir / "config"
    config_path.write_text(
        "[DEFAULT]\n"
        f"user={os.environ['OCI_USER_OCID'].strip()}\n"
        f"fingerprint={os.environ['OCI_FINGERPRINT'].strip()}\n"
        f"key_file={key_path}\n"
        f"tenancy={os.environ['OCI_TENANCY_OCID'].strip()}\n"
        f"region={os.environ['OCI_REGION'].strip()}\n"
    )
    config_path.chmod(0o600)
    return oci.config.from_file(str(config_path), "DEFAULT")


def is_retryable(status: int | None, code: str | None, message: str | None) -> bool:
    text = f"{code or ''} {message or ''}"
    if status in (429, 500):
        return True
    lowered = text.lower()
    if "out of host capacity" in lowered or "out of capacity" in lowered or "host capacity" in lowered:
        return True
    if code in ("TooManyRequests",) or "too many requests" in lowered:
        return True
    return False


def is_rate_limited(status: int | None, code: str | None, message: str | None) -> bool:
    if status == 429:
        return True
    text = f"{code or ''} {message or ''}".lower()
    return code == "TooManyRequests" or "too many requests" in text


def backoff_after_429() -> None:
    log(f"Hit a rate limit (429); sleeping {RATE_LIMIT_BACKOFF_SECONDS}s before continuing")
    time.sleep(RATE_LIMIT_BACKOFF_SECONDS)


_last_error_post_at = 0.0


def should_post_error() -> bool:
    # At most once per hour, including across attempts in this long-running loop.
    return (time.time() - _last_error_post_at) >= 3600


def post_webhook(payload: dict) -> bool:
    url = os.environ["GROKBOT_WEBHOOK_URL"].strip()
    token = os.environ["GROKBOT_WEBHOOK_SECRET"].strip()
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "oracle-vm-retry",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            log(f"webhook POST status={resp.status}")
            return 200 <= resp.status < 300
    except urllib.error.HTTPError as exc:
        log(f"webhook POST failed status={exc.code}")
        return False
    except Exception:
        log("webhook POST failed (network or timeout)")
        return False


def disable_workflow() -> bool:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not token or not repo:
        log("Cannot disable workflow: missing GITHUB_TOKEN or GITHUB_REPOSITORY")
        return False
    url = f"https://api.github.com/repos/{repo}/actions/workflows/retry.yml/disable"
    req = urllib.request.Request(
        url,
        data=b"",
        method="PUT",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "oracle-vm-retry",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            log(f"workflow disable status={resp.status}")
            return resp.status in (200, 204)
    except urllib.error.HTTPError as exc:
        log(f"workflow disable failed status={exc.code}")
        return False
    except Exception:
        log("workflow disable failed (network or timeout)")
        return False


def extract_shape_config(inst) -> dict:
    cfg = getattr(inst, "shape_config", None)
    ocpus = getattr(cfg, "ocpus", None) if cfg is not None else None
    memory = getattr(cfg, "memory_in_gbs", None) if cfg is not None else None
    return {"ocpus": ocpus, "memory_in_gbs": memory}


def finish_success(
    instance_id: str,
    public_ip: str | None,
    created_at: str | None,
    shape_config: dict | None = None,
) -> None:
    payload = {
        "event": "vm_created",
        "instance_id": instance_id,
        "public_ip": public_ip,
        "created_at": created_at,
        "shape_config": shape_config,
        "run_url": os.environ.get("GITHUB_RUN_URL") or None,
    }
    if not post_webhook(payload):
        log("Webhook failed; leaving workflow enabled so the next run can retry notify.")
        sys.exit(1)
    if not disable_workflow():
        log("Notify succeeded but disable failed; leaving a failed job so this is visible.")
        sys.exit(1)
    set_output("created", "true")
    log("Done: notification sent and workflow disabled.")
    sys.exit(0)


def set_output(name: str, value: str) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    with open(output_path, "a", encoding="utf-8") as handle:
        handle.write(f"{name}={value}\n")


def maybe_error(summary: str) -> None:
    global _last_error_post_at
    log(f"ERROR {summary}")
    if should_post_error():
        post_webhook({"event": "error", "summary": summary})
        _last_error_post_at = time.time()


def list_existing(compute: ComputeClient, tenancy: str):
    result = list_call_get_all_results(
        compute.list_instances,
        compartment_id=tenancy,
        display_name=DISPLAY_NAME,
    )
    return [inst for inst in result.data if inst.lifecycle_state != "TERMINATED"]


def wait_until_running(compute: ComputeClient, instance_id: str):
    created_at = None
    for attempt in range(1, 91):
        try:
            inst = compute.get_instance(instance_id).data
        except ServiceError as exc:
            log(f"WARN get instance failed try={attempt} status={exc.status} code={exc.code}")
            time.sleep(10)
            continue
        created_at = inst.time_created.isoformat() if inst.time_created else created_at
        state = inst.lifecycle_state
        log(f"lifecycle-state={state}")
        if state == "RUNNING":
            return inst, created_at
        if state in ("TERMINATED", "TERMINATING"):
            raise RuntimeError(f"Instance entered {state} while waiting to become RUNNING")
        time.sleep(10)
    raise RuntimeError("Timed out waiting for instance to become RUNNING")


def get_public_ip(compute: ComputeClient, vnet: VirtualNetworkClient, tenancy: str, instance_id: str) -> str | None:
    for attempt in range(1, 31):
        try:
            attachments = list_call_get_all_results(
                compute.list_vnic_attachments,
                compartment_id=tenancy,
                instance_id=instance_id,
            )
            for att in attachments.data:
                if not att.vnic_id:
                    continue
                vnic = vnet.get_vnic(att.vnic_id).data
                if vnic.public_ip:
                    return vnic.public_ip
        except ServiceError as exc:
            log(f"WARN list vnics failed try={attempt} status={exc.status} code={exc.code}")
        time.sleep(5)
    return None


def handle_existing_or_created(compute, vnet, tenancy, instance_id, how: str) -> None:
    log(f"Waiting for instance to become RUNNING ({how})")
    inst, created_at = wait_until_running(compute, instance_id)
    public_ip = get_public_ip(compute, vnet, tenancy, instance_id)
    if public_ip:
        log("Instance is RUNNING and a public IP was assigned.")
    else:
        log("Instance is RUNNING but no public IP was available yet.")
    finish_success(inst.id, public_ip, created_at, extract_shape_config(inst))


def is_limit_try_smaller(status: int | None, code: str | None, message: str | None) -> bool:
    text = f"{code or ''} {message or ''}".lower()
    if code in ("LimitExceeded", "OutOfHostCapacity"):
        return True
    if "limit exceeded" in text or "service limit" in text:
        return True
    return False


def launch(compute: ComputeClient, tenancy: str, ocpus: int, memory_gb: int):
    if SHAPE != ALLOWED_SHAPE or not str(SHAPE).startswith("VM.Standard.A1."):
        raise RuntimeError("Refusing to launch a non-A1 shape")
    if (ocpus, memory_gb) not in SIZE_STEPS:
        raise RuntimeError("Refusing to launch an unexpected shape size")
    details = LaunchInstanceDetails(
        compartment_id=tenancy,
        availability_domain=os.environ["OCI_AD"].strip(),
        display_name=DISPLAY_NAME,
        shape=SHAPE,
        shape_config=LaunchInstanceShapeConfigDetails(ocpus=float(ocpus), memory_in_gbs=float(memory_gb)),
        source_details=InstanceSourceViaImageDetails(
            image_id=os.environ["OCI_IMAGE_OCID"].strip(),
            boot_volume_size_in_gbs=BOOT_GB,
        ),
        create_vnic_details=CreateVnicDetails(
            subnet_id=os.environ["OCI_SUBNET_OCID"].strip(),
            assign_public_ip=True,
        ),
        metadata={"ssh_authorized_keys": os.environ["OCI_SSH_PUBLIC_KEY"].strip()},
    )
    return compute.launch_instance(details).data


def attempt_once(compute: ComputeClient, vnet: VirtualNetworkClient, tenancy: str) -> bool:
    """One list+launch cycle across descending A1 sizes. Returns whether a 429 backoff already ran. Exits on success."""
    log(f"Checking for an existing non-terminated instance named {DISPLAY_NAME}")
    try:
        existing = list_existing(compute, tenancy)
    except ServiceError as exc:
        if is_rate_limited(exc.status, exc.code, exc.message):
            log("Rate limit while listing instances.")
            backoff_after_429()
            return True
        if is_retryable(exc.status, exc.code, exc.message):
            log("Retryable list error (capacity/limit); will try again later.")
            return False
        maybe_error(f"Failed to list instances: status={exc.status} code={exc.code}")
        return False

    if existing:
        inst = sorted(existing, key=lambda i: i.time_created or datetime.min.replace(tzinfo=timezone.utc))[0]
        log("Found existing instance; will not create a duplicate.")
        try:
            handle_existing_or_created(compute, vnet, tenancy, inst.id, "existing")
        except RuntimeError as exc:
            maybe_error(str(exc))
        return False

    log(f"No existing instance. Trying Always Free {SHAPE} sizes in descending order")
    for index, (ocpus, memory_gb) in enumerate(SIZE_STEPS):
        size_msg = f"{DISPLAY_NAME} shape={SHAPE} ocpus={ocpus} memoryInGBs={memory_gb} boot={BOOT_GB}GB"
        log(f"Launching {size_msg}")
        print(f"::notice::Trying {SHAPE} {ocpus} OCPU / {memory_gb} GB", flush=True)
        try:
            inst = launch(compute, tenancy, ocpus, memory_gb)
        except ServiceError as exc:
            if is_rate_limited(exc.status, exc.code, exc.message):
                log(f"Rate limit launching {ocpus} OCPU / {memory_gb} GB; not trying further sizes this cycle.")
                backoff_after_429()
                return True
            if is_retryable(exc.status, exc.code, exc.message) or is_limit_try_smaller(exc.status, exc.code, exc.message):
                log(f"Retryable capacity/limit error for {ocpus} OCPU / {memory_gb} GB; trying the next size if any remain.")
            else:
                maybe_error(f"Launch failed for {ocpus} OCPU / {memory_gb} GB: status={exc.status} code={exc.code}")
                return False
        except Exception as exc:
            maybe_error(f"Launch failed with unexpected error: {type(exc).__name__}")
            return False
        else:
            log(f"Launch accepted for {ocpus} OCPU / {memory_gb} GB.")
            try:
                handle_existing_or_created(compute, vnet, tenancy, inst.id, "created")
            except RuntimeError as exc:
                maybe_error(str(exc))
            return False

        if index < len(SIZE_STEPS) - 1:
            log(f"Sleeping {SIZE_GAP_SECONDS}s before the next size to avoid rate limits")
            time.sleep(SIZE_GAP_SECONDS)

    log("All A1 sizes returned a retryable error this cycle; will try again later.")
    return False


def main() -> None:
    require_env()
    tenancy = os.environ["OCI_TENANCY_OCID"].strip()
    loop_seconds = int(os.environ.get("LOOP_SECONDS", "20400"))
    sleep_seconds = int(os.environ.get("SLEEP_SECONDS", "60"))
    started = time.monotonic()

    with tempfile.TemporaryDirectory(prefix="oci-cfg-") as raw_tmp:
        config = write_oci_config(Path(raw_tmp))
        compute = ComputeClient(config)
        vnet = VirtualNetworkClient(config)

        attempt = 0
        while True:
            attempt += 1
            elapsed = time.monotonic() - started
            log(f"Attempt {attempt} (elapsed {int(elapsed)}s / {loop_seconds}s)")
            already_backed_off = attempt_once(compute, vnet, tenancy)

            elapsed = time.monotonic() - started
            remaining = loop_seconds - elapsed
            if remaining <= sleep_seconds:
                log(f"Loop window ended after {attempt} attempt(s); next run will be chained.")
                sys.exit(0)
            if already_backed_off:
                log("Skipping the regular interval; a 429 backoff just ran.")
                continue
            log(f"Sleeping {sleep_seconds}s before the next attempt")
            time.sleep(sleep_seconds)


if __name__ == "__main__":
    main()
