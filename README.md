# oracle-vm-retry

Retries creating an Always Free ARM VM (`VM.Standard.A1.Flex`, 4 OCPU / 24 GB) when a cloud region is out of host capacity.

The workflow runs every 5 minutes (and can be started manually). On success it notifies a webhook and disables itself so it stops.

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

The launch shape is hardcoded to the Always Free A1 Flex shape and is not configurable, so this workflow cannot start a paid shape.
