# OCI Bastion Login

Create an OCI Bastion port-forwarding session, wait until it is active, and
open an SSH tunnel to the target private IP.

This small utility automates the common OCI Bastion workflow for private
instances: it creates a Bastion session, resolves the target private IP when
possible, waits for the session to become active, and then opens a local SSH
tunnel to the target port.

Use it when you need secure access to a private instance behind an OCI Bastion
without manually managing session creation and SSH command construction.

## Cross-Platform

This is an **OS-agnostic** way to run an OCI Bastion session. The same
`bastion_login.py` script works on **macOS, Linux, and Windows** with no
platform-specific changes — only Python 3 and an `ssh` client on `PATH` are
required. Setup commands for each platform are shown in
[Virtual Environment](#virtual-environment) below.

## Virtual Environment

Create the venv, then install the required packages with the venv's Python:

```sh
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

If macOS reports `externally-managed-environment`, your shell is using the
system Python instead of the venv Python. Run pip through the venv path directly:

```sh
.venv/bin/python -m pip install -r requirements.txt
```

On Windows PowerShell:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

## Quick Start

Create a Bastion session, auto-resolve the instance primary private IP, and open
the local tunnel:

```sh
python bastion_login.py \
  --profile doci \
  --region ap-sydney-1 \
  --bastion-id <bastion_ocid> \
  --instance-id <target_instance_ocid>
```

Start a stopped OCI compute instance by OCID:

```sh
python start_instance.py \
  --profile doci \
  --region ap-sydney-1 \
  --instance-id <target_instance_ocid>
```

The script exits without action if the instance is already `RUNNING`. It also
accepts `--insatnce-id` as a typo-compatible alias for `--instance-id`.

## Sample Run

A typical successful run looks like this:

```sh
$ python bastion_login.py \
  --bastion-id ocid1.bastion.oc1.ap-sydney-1.aaaaaaa... \
  --region ap-sydney-1 \
  --instance-id ocid1.instance.oc1.ap-sydney-1.bbbbbbb...

Creating Bastion session...
Using target private IP 10.0.1.45 from instance primary VNIC
Waiting for Bastion session to become ACTIVE...
Bastion session is ACTIVE
Starting SSH tunnel: localhost:5000 -> 10.0.1.45:3389
SSH tunnel established successfully: localhost:5000 -> 10.0.1.45:3389
```

To stop the tunnel, terminate the script with `Ctrl+C` or close the SSH process.

Replace the OCIDs and ports with the values for your environment.

Override ports when needed:

```sh
python bastion_login.py \
  --bastion-id <bastion_ocid> \
  --instance-id <target_instance_ocid> \
  --local-port 5001 \
  --remote-port 3389
```

Force a specific target private IP instead of auto-lookup:

```sh
python bastion_login.py \
  --bastion-id <bastion_ocid> \
  --instance-id <target_instance_ocid> \
  --target-private-ip <target_private_ip>
```

Create the OCI Bastion session and print the SSH command without opening the
tunnel:

```sh
python bastion_login.py \
  --bastion-id <bastion_ocid> \
  --instance-id <target_instance_ocid> \
  --no-connect
```

## IAM Permissions

The user running this script must belong to an OCI IAM group with permission to
create and read Bastion sessions, read the target instance, and read the VNIC
information used for automatic private IP lookup.

Replace `BastionUsers` and `SalesApps` with your group and compartment names.
If the Bastion, instance, VCN, or subnet are in different compartments, add the
same relevant policy statements in each compartment.

Compartment-scoped policy for this script:

```text
Allow group BastionUsers to use bastion in compartment SalesApps
Allow group BastionUsers to manage bastion-session in compartment SalesApps
Allow group BastionUsers to read instances in compartment SalesApps
Allow group BastionUsers to read vcn in compartment SalesApps
Allow group BastionUsers to read subnets in compartment SalesApps
Allow group BastionUsers to read vnic-attachments in compartment SalesApps
Allow group BastionUsers to read vnics in compartment SalesApps
```

Tenancy-wide version:

```text
Allow group BastionUsers to use bastions in tenancy
Allow group BastionUsers to manage bastion-session in tenancy
Allow group BastionUsers to read instances in tenancy
Allow group BastionUsers to read vcn in tenancy
Allow group BastionUsers to read subnets in tenancy
Allow group BastionUsers to read vnic-attachments in tenancy
Allow group BastionUsers to read vnics in tenancy
```

For a specific Bastion and target instance, scope session creation with policy
conditions:

```text
Allow group BastionUsers to use bastion in compartment SalesApps where target.bastion.ocid = '<bastion_ocid>'
Allow group BastionUsers to manage bastion-session in compartment SalesApps where target.resource.ocid = '<target_instance_ocid>'
Allow group BastionUsers to read instances in compartment SalesApps
Allow group BastionUsers to read vcn in compartment SalesApps
Allow group BastionUsers to read subnets in compartment SalesApps
Allow group BastionUsers to read vnic-attachments in compartment SalesApps
Allow group BastionUsers to read vnics in compartment SalesApps
```

Why these are needed:

| Script action | OCI API operation | Permission/resource need |
| --- | --- | --- |
| Reuse an existing session | `ListSessions` | `read bastion` plus `inspect bastion-session`, covered by `use bastion` and `manage bastion-session`. |
| Create a new port-forwarding session | `CreateSession` | `use bastion`, `manage bastion-session`, `read instances`, `read subnets`, `read vcn`, `read vnic-attachments`, and `read vnics`. |
| Wait for the session to become active | `GetSession` | `read/manage bastion-session`. |
| Auto-resolve `--target-private-ip` | `GetInstance`, `ListVnicAttachments`, `GetVnic` | `read instances`, `read vnic-attachments`, and `read vnics`. |

Oracle's examples include `read instance-agent-plugins` because Managed SSH
sessions need Oracle Cloud Agent plugin reads. This script creates SSH port
forwarding sessions, so that permission is usually not required unless your team
also uses Managed SSH sessions.

## Options

| Option | Default | Environment variable | Description |
| --- | --- | --- | --- |
| `--bastion-id` | Required | None | OCI Bastion OCID. |
| `--profile` | `DEFAULT` | `OCI_PROFILE` | OCI config profile to use. |
| `--config-file` | `~/.oci/config` | `OCI_CONFIG_FILE` | OCI config file path. |
| `--region` | OCI profile region | `OCI_REGION` | OCI region override, for example `ap-sydney-1`. |
| `--instance-id`, `--target-resource-id` | Required | `OCI_BASTION_INSTANCE_ID`, fallback `OCI_BASTION_TARGET_RESOURCE_ID` | Target compute instance OCID. |
| `--target-private-ip` | Auto-resolved from instance primary VNIC | `OCI_BASTION_TARGET_PRIVATE_IP` | Target private IP. If passed, auto-lookup is skipped. |
| `--ssh-public-key` | `~/.ssh/id_rsa_rove.pub` | `OCI_BASTION_SSH_PUBLIC_KEY` | Public key sent to OCI Bastion session creation. |
| `--ssh-private-key` | `~/.ssh/id_rsa_rove` | `OCI_BASTION_SSH_PRIVATE_KEY` | Private key used by local `ssh`. |
| `--local-port` | `5000` | `OCI_BASTION_LOCAL_PORT` | Local port to listen on. |
| `--remote-port` | `3389` | `OCI_BASTION_REMOTE_PORT` | Target private port, such as `3389` for RDP or `22` for SSH. |
| `--session-ttl` | `10800` | `OCI_BASTION_SESSION_TTL` | Bastion session TTL in seconds. |
| `--poll-seconds` | `10` | `OCI_BASTION_POLL_SECONDS` | Seconds between session state checks while waiting for `ACTIVE`. |
| `--display-name` | `ScriptedSession<timestamp>` | None | OCI Bastion session display name. |
| `--ssh-executable` | `ssh` from `PATH` | `SSH_EXE` | Path to SSH executable. |
| `--bastion-host` | `host.bastion.<region>.oci.oraclecloud.com` | None | Override Bastion SSH host. |
| `--bastion-ssh-port` | `22` | `OCI_BASTION_SSH_PORT` | Bastion SSH port. |
| `--no-connect` | `false` | None | Create session and print SSH command without starting the tunnel. |
| `--force-new-session` | `false` | None | Skip reusable session lookup and always create a new Bastion session. |
| `--ssh-connect-retries` | `3` | `OCI_BASTION_SSH_CONNECT_RETRIES` | Retry count for quick SSH failures, useful while Bastion propagates the session key. Use `0` to disable. |
| `--ssh-retry-seconds` | `5` | `OCI_BASTION_SSH_RETRY_SECONDS` | Seconds to wait between SSH retries. |

## Behavior Notes

If `--target-private-ip` is omitted, the script looks up the instance, finds its
attached VNICs, and uses the primary VNIC private IP. If `--target-private-ip`
is passed, that lookup does not run.

Before creating a new Bastion session, the script checks for an existing
`ACTIVE` or `CREATING` session on the same Bastion with the same instance OCID,
target private IP, and remote target port. If it finds one, it reuses that
session and starts SSH with its session OCID instead of creating a duplicate.
OCI sessions do not store your local port, so the reuse check is based on the
remote target port, not `--local-port`.

Use `--force-new-session` if you need the script to create a fresh session,
especially after changing SSH keys. Reusing an older session created with a
different public key can produce `Permission denied (publickey)` even when your
current private key is correct.

After the Bastion session becomes `ACTIVE`, OCI can still take a few seconds to
accept the session public key over SSH. The script retries quick SSH failures by
default so you do not have to copy and paste the printed command manually. Once
the SSH process stays up, it prints a success message like
`SSH tunnel established successfully: localhost:5000 -> 10.200.0.146:3389`.

Use `python bastion_login.py --help` to see the current CLI help.
