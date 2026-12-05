# OCI Hunter on GitHub Actions

This guide turns the same `oci_hunter.py` into a cloud version that keeps
trying while your Windows PC is off.

GitHub runs the script continuously. Each run keeps trying for about six
hours: it makes an APPLY attempt, checks the result, waits about 10 minutes,
and tries again. When its six hours are nearly up, it queues the next run
itself, so a late or skipped GitHub schedule cannot stop the hunt.

- If Oracle has no free A1 capacity, the run waits and tries again.
- If a job is already running on the stack, the run waits for it.
- If the server is created, you get a Telegram message and the workflow turns
  itself off.
- If Oracle returns any other error, you get a Telegram message (at most once
  every 6 hours) and the hunt keeps going. It never gives up on its own.
- If the stack already contains a server, the run stops so no second instance
  is created.

A second workflow, **OCI Hunter Watchdog**, is the safety net. It wakes up when
a hunt run finishes and starts a new one if nothing is queued or running. That
covers a run that was killed hard (job timeout, runner or GitHub problem) and
could not queue its own successor. It never restarts the hunt after a real
success, because the hunt disables the workflow when the server exists.

> **Use one hunter at a time.** Stop the Windows PC version before you start
> the GitHub version. Two hunters can race each other and create unnecessary
> jobs.

---

## Before you begin

You need the same eight values that the Windows version uses:

| GitHub secret name | What it is |
| --- | --- |
| `OCI_USER` | Your OCI user OCID (`ocid1.user...`) |
| `OCI_FINGERPRINT` | The API key fingerprint from your OCI config |
| `OCI_TENANCY` | Your tenancy OCID (`ocid1.tenancy...`) |
| `OCI_REGION` | `ap-hyderabad-1` |
| `OCI_PRIVATE_KEY` | The **whole** `.pem` file, including BEGIN and END lines |
| `STACK_OCID` | Your stack OCID (`ocid1.ormstack.oc1..`) |
| `TELEGRAM_BOT_TOKEN` | The token from @BotFather |
| `TELEGRAM_CHAT_ID` | Your numeric chat id, or a group id starting with `-` |

If you have not created the OCI API key or the Telegram bot yet, follow
`README.md` first. The values are the same; only the place you store them
changes.

**Never put these values in a file that you upload to GitHub.** They belong in
GitHub's encrypted Secrets feature, which is covered below.

---

## Step 1 - Create a GitHub account

If you do not have one, sign up at <https://github.com>. A free account is
enough.

---

## Step 2 - Create a public repository

1. Open <https://github.com/new>.
2. **Repository name:** for example `oci-hunter`.
3. **Visibility:** choose **Public**.

   A public repository is required for unlimited free Actions minutes. The
   code is visible to everyone, but the secrets you add later are **not**
   visible. Never upload your `.env`, `.pem`, or OCI config file.

4. Leave "Add a README file" unticked.
5. Click **Create repository**.

You now have an empty repository, for example:

```
https://github.com/your-name/oci-hunter
```

---

## Step 3 - Upload the files

Upload only these files:

```
oci_hunter.py
requirements.txt
.gitignore
README.md
GITHUB_SETUP.md
.github/workflows/oci_hunter.yml
```

**Never upload any of these:**

```
.env
*.pem
oci_config*
.venv/
__pycache__/
*.log
oci_hunter.lock
STOP
DONE
LAST_RESULT.txt
```

The `.gitignore` file already tells Git to ignore them. It only helps when you
use Git; it does **not** protect a file you drag into the browser by hand.

> **Order tip:** the schedule starts as soon as
> `.github/workflows/oci_hunter.yml` reaches the default branch. If you upload
> it before the secrets, the runs fail with "OCI_USER is missing" until you
> finish Step 4. That is harmless. If you prefer, add the secrets first and
> upload the workflow file last.

### Option A - Upload with the GitHub website

1. On the repository page, click **Add file > Upload files**.
2. Drag `oci_hunter.py`, `requirements.txt`, `.gitignore`, `README.md`, and
   `GITHUB_SETUP.md` into the page.
3. Click **Commit changes**.

The workflow file lives inside a hidden `.github` folder, so the normal file
picker may not show it. Create it directly:

1. Click **Add file > Create new file**.
2. In the file name box, type exactly:

   ```
   .github/workflows/oci_hunter.yml
   ```

   Typing `/` creates the folders automatically.
3. Paste the whole contents of your local
   `.github/workflows/oci_hunter.yml` file.
4. Click **Commit changes**.

Windows also hides `.gitignore` because its name starts with a dot. If you
cannot see it in File Explorer, turn on **View > Show > Hidden items**, or
create it the same way with **Add file > Create new file** and paste its
contents.

### Option B - Upload with GitHub Desktop (easier for folders)

1. Install GitHub Desktop and sign in.
2. Choose **File > Add local repository** and select `D:\oci_hunter`.
3. When it asks to create a repository, say yes.
4. Review the changed files. Make sure `.env`, `*.pem`, `oci_config*`,
   `.venv`, logs, and lock files are **not** in the list.
5. Commit and push.

If a secret file was already committed, stop and rotate that credential before
continuing. Deleting the file in a later commit does not remove it from Git
history.

---

## Step 4 - Add the eight secrets

1. Open your repository on GitHub.
2. Click **Settings**.
3. In the left sidebar, click **Secrets and variables > Actions**.
4. Click **New repository secret**.
5. Add each row from the table below.

| Name | Value |
| --- | --- |
| `OCI_USER` | Paste your user OCID |
| `OCI_FINGERPRINT` | Paste the fingerprint exactly as it appears in the OCI config |
| `OCI_TENANCY` | Paste your tenancy OCID |
| `OCI_REGION` | `ap-hyderabad-1` |
| `OCI_PRIVATE_KEY` | Open the `.pem` file in Notepad, copy **everything**, and paste it |
| `STACK_OCID` | Paste your stack OCID |
| `TELEGRAM_BOT_TOKEN` | Paste the bot token |
| `TELEGRAM_CHAT_ID` | Paste the numeric chat id |

### Notes for `OCI_PRIVATE_KEY`

- Include the `-----BEGIN PRIVATE KEY-----` line.
- Include the `-----END PRIVATE KEY-----` line.
- Do not add quotation marks.
- Keep the line breaks. If you paste it as one long line with `\n` in it, the
  script also accepts that, but the normal multi-line paste is best.
- After saving, GitHub will not show the value again. That is normal.

### Notes for `OCI_FINGERPRINT`

It looks like four pairs of hexadecimal characters separated by colons, for
example:

```
12:34:56:78:90:ab:cd:ef:12:34:56:78:90:ab:cd:ef
```

Copy it from the OCI config file or from the OCI Console under
**Identity > Users > your user > API keys**.

---

## Step 5 - Check that Actions is enabled

1. Click the **Actions** tab.
2. If GitHub asks you to enable workflows, click **I understand my workflows,
   go ahead and enable them**.
3. You should see **OCI Hunter** in the left sidebar.

If the workflow is missing, make sure the file is at exactly:

```
.github/workflows/oci_hunter.yml
```

and that you are looking at the default branch (`main`).

---

## Step 6 - Run it once by hand

Do not wait for the schedule yet. Test it manually first.

1. Click the **Actions** tab.
2. Click **OCI Hunter** in the left sidebar.
3. Click **Run workflow**.
4. Leave the branch as `main` and click the green **Run workflow** button.
5. Refresh the page after a few seconds. A new run appears.
6. Click the run, then click the **hunt** job, then expand
   **Run OCI Hunter**.

The log shows what happened, for example:

```
OCI Hunter --loop running...
This run will keep trying every 10 minutes for up to 345 minutes.
Attempt 1: creating an APPLY job with AUTO_APPROVED plan.
Job ... is now IN_PROGRESS.
Job ... is now FAILED.
Capacity is full. The next attempt will try again.
```

A capacity failure is **success for the workflow**: the run stays green and
keeps trying every 10 minutes. You may receive one "still trying" Telegram
message, but never more than one every 6 hours.

### What the first run should do

| Result | What you should see |
| --- | --- |
| No capacity | Green run, keeps retrying. At most one "still trying" message every 6 hours |
| Job already running | The run waits for that job, then checks the result |
| Server created | Telegram success message, workflow becomes disabled |
| Any other error | Telegram error message (at most once every 6 hours), hunt keeps going |
| Stack already has a server | Telegram notice, workflow becomes disabled |

If Telegram is not configured correctly, the error is written to the run log.
The workflow stays enabled and keeps trying, so fix the secrets and it will
recover on its own.

---

## Step 7 - Let it run

Nothing else is needed. Each run hunts for about 6 hours, then queues the next
run itself. The schedule is only a backup.

Things to know:

- **A run lasts about 6 hours.** It tries every 10 minutes. GitHub stops a
  hosted job after 6 hours, so the script stops at 5h45m and queues the next
  run first.
- **The run queues its own successor.** GitHub's schedule can be late or
  skipped; the queued run is what keeps the hunt going. You may see runs
  started by "workflow_dispatch" in addition to "schedule".
- **Only the default branch is scheduled.** Keep the workflow file on `main`.
- **One run at a time.** The workflow uses a concurrency group, so a new run
  waits for the previous one.
- **"Still trying" messages are limited.** You get at most one every 6 hours.
  The timestamp is stored in the Actions cache between runs.
- **Public repositories can have scheduled workflows paused after 60 days with
  no repository activity.** If the hunt runs longer than that, open the
  repository occasionally, make a small commit, or run the workflow manually
  once to keep it active.
- **Actions minutes are free for public repositories** on standard GitHub-hosted
  runners.

---

## Ask the bot for an update

Send any message to your bot on Telegram (for example `status`). The hunt
answers within about a minute with:

- how long the current run has been going,
- how many attempts it has made,
- the last result (for example "out of host capacity"),
- when the next attempt will start.

Only the chat in `TELEGRAM_CHAT_ID` gets an answer, so nobody else can query
the bot. If you set a webhook on the bot, message reading is turned off and the
log says so; remove the webhook to use status requests.

---

## Stopping the GitHub version

### Stop it now

1. Open the **Actions** tab.
2. Click **OCI Hunter**.
3. Click the **...** menu on the right and choose **Disable workflow**.

A run that is already in progress continues until it finishes or hits the
6-hour limit. Disabling the workflow does not cancel the Oracle job. Any run
that was already queued checks the disabled state and exits without creating a
job.

To cancel the current run only, open the run and click **Cancel workflow**.
The Oracle job keeps running in OCI.

### After a successful creation

The script disables the workflow for you after sending the success Telegram
message. Check the OCI Console to confirm the instance exists, then stop the
Windows PC version too if it is still running.

### Turn it back on

1. **Actions** tab > **OCI Hunter**.
2. Click **Enable workflow**.
3. Use **Run workflow** for an immediate test, or wait for the next schedule.

If you want to hunt for a second server later, make sure the first server is
what you want, then re-enable the workflow. The stack must still be the same
stack you configured in `STACK_OCID`.

---

## Troubleshooting

| Symptom | Likely cause and fix |
| --- | --- |
| No **OCI Hunter** workflow in Actions | The file is not at `.github/workflows/oci_hunter.yml`, or it is not on the default branch |
| No **Run workflow** button | The workflow is disabled. Click **Enable workflow** |
| `Configuration problem: OCI_USER is missing` | A secret is missing or has a different name. Re-add it under Settings > Secrets and variables > Actions |
| `Configuration problem: OCI_PRIVATE_KEY does not look like a PEM private key` | The key was cut off, or the BEGIN/END lines were not included |
| `OCI configuration problem: The OCI config is incomplete` | `OCI_USER`, `OCI_FINGERPRINT`, `OCI_TENANCY`, or `OCI_REGION` is wrong |
| `HTTP 401` or `NotAuthenticated` | The fingerprint does not match the private key. Create a new API key in OCI and update both secrets |
| `HTTP 404` or `NotAuthorizedOrNotFound` | Wrong `STACK_OCID`, wrong region, or the API key user cannot see the stack |
| Telegram message never arrives | Open Telegram and send `/start` to your bot. Check the bot token and chat id |
| `could not disable its GitHub workflow` message | The workflow's `permissions` block is missing `actions: write`, or an organization policy blocks it. Disable the workflow by hand |
| Errors repeat every 6 hours | Read the Telegram message and the run log, fix the problem. The hunt keeps trying by itself |
| Run stopped at 6 hours | Normal. The run queued the next one before exiting. Look for a new run started by `workflow_dispatch` |
| No run has started for over 6 hours | Open **Actions** and click **Run workflow** once. That restarts the self-queuing chain |

---

## Security notes

- A public repository exposes the **code**, not the **secret values**.
- GitHub hides secret values in run logs. The script also removes known
  secrets before writing its own log lines.
- The private key and OCI config are written to a temporary folder on the
  runner and deleted when the run ends. They are never printed.
- Never commit `.env`, `*.pem`, `oci_config*`, or a log that contains secrets.
- If a key or token is ever exposed, rotate it immediately:
  - Delete the API key in OCI and create a new one. Update `OCI_FINGERPRINT`
    and `OCI_PRIVATE_KEY`.
  - Create a new Telegram bot token with @BotFather and update
    `TELEGRAM_BOT_TOKEN`.
- The workflow only creates APPLY jobs on your existing stack. It does not
  create, change, or delete any other Oracle resource.

---

## Quick checklist

- [ ] Public GitHub repository created
- [ ] `oci_hunter.py`, `requirements.txt`, `.gitignore`, and docs uploaded
- [ ] `.github/workflows/oci_hunter.yml` created
- [ ] All eight secrets added
- [ ] Actions enabled
- [ ] First manual run checked
- [ ] Telegram message received (or a quiet capacity run in the log)
- [ ] Windows PC version stopped
- [ ] Workflow disabled after success only
