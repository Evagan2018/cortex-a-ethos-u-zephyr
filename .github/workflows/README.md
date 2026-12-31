# Run the DK-E8 workflows in a fork

The two workflows use the fork that runs them. You can change both the owner
and the repository name. No owner variable or personal access token is needed.

## Build on GitHub

1. In **your fork**, enable Actions and allow the actions used by the workflows.
   Keep the trusted deployment branch named `main` and put the workflows there.
2. Put your changes on that branch. Open **Actions → Alif E8 Zephyr firmware →
   Run workflow** and select `main`. This build uses a GitHub-hosted runner.
3. Wait for the entire run to pass. Check for `alif-e8-dk-apss-dynamic` under
   **Artifacts**. Copy the number after `/actions/runs/` in the build URL.
   A build from the upstream repository or a pull request cannot be deployed.

## Prepare a dedicated hardware runner

The [deployment workflow](alif-e8-deploy.yml) needs a self-hosted Linux ARM64
runner assigned to your repository. The runner name and installation directory
are local choices. Assign the custom label `dk-e8-apss` only to the intended
board runner. Restrict access to trusted operators and the deployment workflow.
Do not run untrusted pull-request code on a machine with hardware or signing
access. Keep one repository per board to avoid overlapping deployments.

The runner host must already have the matching DK-E8 LS0 A0 setup.
See the [hardware guide](../../alif-e8-apss-mpipe/docs/hardware.md) and
[deployment checks](../scripts/e8_deploy.py). On the runner:

- Provide `/var/lib/alif-e8-ci/venv/bin/python` with PyUSB, pyserial and
  system libusb. The helper creates `$HOME/packages` on first use. Allow the
  service account to write there.
- Provide the approved SETOOLS 1.112.00 tree at `/opt/alif-e8-ci/setools`,
  J-Link at `/opt/alif-e8-ci/JLink/JLinkExe` and the matching boot inputs
  in `/opt/alif-e8-ci/inputs`. Set `inputs/probe-serial` to your own DevKit's
  decimal J-Link serial without leading zeros. Keep signing material local.
- A runner start hook is host configuration. Configure its trusted repository
  independently of the job. For example, set `allowed_repo` in a file owned
  by the runner administrator, then apply these checks in the Bash hook:

  ```bash
  set -eu
  allowed_repo=$(cat /etc/alif-e8-ci/allowed-repository)
  [[ -n "$allowed_repo" && "$GITHUB_REPOSITORY" == "$allowed_repo" ]] || exit 1
  [[ "$GITHUB_EVENT_NAME" == workflow_dispatch && "$GITHUB_REF" == refs/heads/main ]] || exit 1
  [[ "$GITHUB_WORKFLOW_REF" == "$allowed_repo/.github/workflows/alif-e8-deploy.yml@refs/heads/main" ]] || exit 1
  ```

  The example file contains one line with your fork's exact `OWNER/REPOSITORY`.
  Keep the hook and its configuration outside the checkout and read-only to
  the runner. A fork does not inherit another repository's runner access.

## Package first, then program

1. In the same fork, open **Actions → DK-E8 APSS package and program**.
   Select `main`, enter your build run ID, choose `package` and leave
   confirmation empty. Review the summary. No board is needed for this step.
2. For a physical test, connect both data cables and the camera. Set SW3 to
   EN and SW4 to U2. Close other UART and camera clients. Confirm the board
   identity and backup before writing. Start a fresh run with `program` and
   enter `PROGRAM <build_run_id>` using the same number. This writes MRAM.
3. Download the verification ZIP from the deployment run. The UART log and
   JSON report are visible to people with repository read access. Keep
   secrets out of terminal output.

The build and verifier target the dynamic APSS face demo. If your changes
alter the board, boot layout, startup messages, fixture or USB protocol,
review [the verifier](../scripts/e8_verify.py) and its tests before deploying.
