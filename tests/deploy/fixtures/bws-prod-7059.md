# Protected PROD predecessor

The synthetic source installation reads these two public files as before-state bytes.
The post-merge deployment suite uses a depth-one checkout, so its Git database lacks
the predecessor. The fixture contains no host inputs. The rehearsal checks the pair
against the installer's own allowlist and never imports the archived code.

To regenerate from a full checkout at the repository root, run the following.

```python
import subprocess
import zipfile

commit = "2f878c95bf04aa1675c698e3f8a89586c51b94de"
with zipfile.ZipFile("tests/deploy/fixtures/bws-prod-7059.zip", "w") as archive:
    for name in ("scripts/postgres_deploy_service.py", "app/ops/bws_installation_admission.py"):
        raw = subprocess.check_output(["git", "show", f"{commit}:{name}"])
        archive.writestr(zipfile.ZipInfo(name), raw, compress_type=zipfile.ZIP_DEFLATED)
```

| Member | SHA-256 of Git blob contents |
| --- | --- |
| `scripts/postgres_deploy_service.py` | `7753dde4aedd9222cb87215f096e2f1b608ea3e034e59bd6362121159fc53691` |
| `app/ops/bws_installation_admission.py` | `3589c7dd2333e5a3d367b4b733c8a2a60e90d1936716f669258274effe5524d0` |
