# Hardware compatibility

Offline, opt-in hardware and distro compatibility reports for `imessage-box`.
Nothing is ever transmitted over the network or committed automatically.

## Browse reports locally

```sh
./compat.sh list
./compat.sh list --vendor amd --disk-bus nvme
./compat.sh list --distro ubuntu --status working
./compat.sh list -q epyc --json
```

## Contribute a report by pull request

1. **Preview your anonymized report** (writes nothing):
   ```sh
   ./compat.sh collect --status working --stage complete --preview
   ```
   Or for a failure:
   ```sh
   ./compat.sh collect --status failed --stage macos-install --preview
   ```

2. **Save locally** (explicit opt-in; writes outside git into `state/compat-report.json`):
   ```sh
   ./compat.sh collect --status working --stage complete --write
   ```

3. **Validate offline**:
   ```sh
   ./compat.sh validate state/compat-report.json
   ```

4. **Import into your fork branch and open a PR**:
   ```sh
   ./compat.sh import state/compat-report.json
   ./compat.sh validate
   ```
   One JSON file per report under `compatibility/reports/` avoids merge conflicts across PRs.

## What a report contains

Strict flat JSON object (`schema_version: 1`). Unknown/extra fields are rejected.
The collector doesn't request hostnames, usernames, emails, IPs, paths, serials, machine IDs,
UUIDs or free-form notes. Review the preview before sharing, especially on custom distros
or virtual machines. A distinctive hardware combination or your GitHub account may identify you.

| Field | Allowed values |
|---|---|
| `schema_version` | `1` |
| `date` | `YYYY-MM-DD` (UTC) |
| `cpu_vendor` | `intel`, `amd`, `other`, `unknown` |
| `cpu_model` | Sanitized CPU model string (max 80 chars, no paths/IPs/IDs) |
| `distro` | Lowercase distro ID slug (e.g. `arch`, `ubuntu`, `fedora`, `unknown`) |
| `distro_version` | Numeric version (`24.04`, `41`), `rolling`, or `unknown` |
| `kernel` | Numeric `X.Y` or `X.Y.Z` (local tags stripped) or `unknown` |
| `qemu_version` | Numeric `X.Y` or `X.Y.Z` or `unknown` |
| `ram_bucket` | `<4gb`, `4-7gb`, `8-15gb`, `16-31gb`, `32-63gb`, `64gb+`, `unknown` |
| `disk_bus` | `nvme`, `sata`, `unknown` |
| `nested` | `true`, `false`, or `null` |
| `status` | `working` or `failed` |
| `stage` | `preflight`, `download`, `vm-build`, `smoke-test`, `macos-install`, `provision`, `firstboot`, `snapshot`, `service`, `signin`, `complete` |
| `source` | `REPORT.md[#section]`, `README.md[#section]`, or `community-pr` |
