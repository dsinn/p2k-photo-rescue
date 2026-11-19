# Releasing

Releases are built by `.github/workflows/release.yml` on a Windows runner. The
workflow calls `build.ps1`, the same script you run locally.

## Making a release

```
git tag v1.0.0
git push origin v1.0.0
```

The workflow runs the tests and builds the release. It publishes it on GitHub, with notes
generated from the commits since the last tag. A tag with a hyphen, such as `v1.0.0-rc1`, is
published as a pre-release, so it doesn't become the release marked **Latest**.

Each release has one file, `P2K-Photo-Rescue-<version>.zip`, containing:

| File | What it is |
|---|---|
| `P2K-Photo-Rescue.exe` | The tool. A PyInstaller single-file build that reports `<version>` on screen and in its log. |
| `zadig-2.9.exe` | Zadig, unmodified, from its official release (SHA-256 checked by `build.ps1`). |
| `READ ME FIRST.txt` | Generated from the "Using it" section of `README.md`. |
| `source/` | The source, as GPL-2.0 requires. |

To build without releasing, run the workflow by hand: **Actions → Release → Run workflow**. The
zip is uploaded as a workflow artifact, versioned `dev-<commit>`.

## Building locally

```
powershell -ExecutionPolicy Bypass -File build.ps1 [-Version 1.0.0]
```

Without `-Version`, the version comes from `git describe`, or is `dev` outside a git checkout.
The zip goes to `release\`. Python packages are pinned in `build.ps1`; update them there.

## Known gaps

- **Not code-signed.** Windows SmartScreen warns on first run ("More info > Run anyway").
  Antivirus programs sometimes flag PyInstaller single-file builds too.
- **64-bit Windows only.** That's what the runner and the bundled libusb build for.
- **Tested on one phone.** A GSM RAZR V3 (firmware R374) on Windows 10. The P2K05 (bulk endpoint)
  path has never run on real hardware.
