# oracle-vm-retry

Retries creating an Always Free ARM VM (`VM.Standard.A1.Flex`) when a cloud region is out of host capacity. Each attempt tries 2 OCPU / 12 GB, then 1 OCPU / 6 GB, and stops at the first success (Oracle's current Always Free A1 allowance). It never uses AMD Micro or any non-A1 shape.

Each run loops for about 5 hours 40 minutes: one create attempt (the two A1 sizes, with about 5 seconds between them), a 60-second sleep, then another attempt. After a 429 rate limit it waits 120 seconds before the next cycle. Dependencies are installed once per run. When the window ends without a VM, the job dispatches the next run of this workflow on `main` so retries continue without depending on GitHub's `schedule` cron (kept only as a backup). On success it notifies a webhook, disables the workflow, and does not chain a further run. A concurrency group queues overlapping runs instead of cancelling them, and a run exits early if another is already in progress.

All account identifiers and keys live in GitHub Actions secrets. Do not put credentials in this repository.

## Required Actions secrets

| Secret | Purpose |
| --- | --- |
| `OCI_USER_OCID` | API user OCID |
| `OCI_FINGERPRINT` | API key fingerprint |
| `OCI_TENANCY_OCID` | Tenancy OCID (root compartment) |
| `OCI_REGION` | Region identifier |
| `OCI_API_KEY` | PEM private key for the API user |
| `OCI_SSH_PUBLIC_KEY` | SSH public key installed on the instance |
| `OCI_AD` | Availability domain |
| `OCI_SUBNET_OCID` | Public subnet OCID |
| `OCI_IMAGE_OCID` | Ubuntu aarch64 image OCID |
| `GROKBOT_WEBHOOK_URL` | URL to POST when the VM exists |
| `GROKBOT_WEBHOOK_SECRET` | Bearer token for that webhook |

The launch shape is hardcoded to the Always Free A1 Flex shape (those two sizes only) and is not configurable, so this workflow cannot start a paid shape or an E2 Micro.
