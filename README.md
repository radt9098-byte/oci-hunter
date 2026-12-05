# OCI Hunter — keep trying until your Oracle server exists

A beginner-friendly tool for **Windows 11**. It keeps running Apply jobs on your
existing Oracle Cloud Resource Manager stack (`revo-server`) until the
`VM.Standard.A1.Flex` server is created, then sends you a Telegram message.

You do **not** need to write or edit Python code. You only fill in one file
(`.env`) and run two commands.

> **Want it to run while your PC is off?** The same program also runs on GitHub
> Actions, retrying every 10 minutes around the clock. See
> [`GITHUB_SETUP.md`](GITHUB_SETUP.md). Use one version at a time, not both.

---

## What it does — and what it never does

Every round it:

1. checks whether a Resource Manager job is already running on the stack;
2. if not, creates a new **APPLY** job with **automatic approval**
   (`AUTO_APPROVED`);
3. waits for the job to finish;
4. reads the job result, error details, and logs;
5. if the error is **"Out of host capacity"** (or similar capacity wording),
   waits a random **5–10 minutes** and tries again;
6. if the job succeeds, sends the server details to Telegram and exits;
7. if it fails for any **other** reason (permissions, quota, bad
   configuration, ...), sends the full error to Telegram and **stops**;
8. sends a short **"still trying, X attempts so far"** message every
   **3 hours**;
9. backs off **30 minutes** if Oracle returns **HTTP 429** (too many requests);
10. logs every attempt with a timestamp to `oci_hunter.log`.

It **never**:

- updates, deletes, or re-creates the stack or its Terraform configuration;
- destroys or changes any resource directly;
- cancels a running job;
- prints or logs your Telegram token or API private key.

> Each attempt is a normal Apply of the stack **as it already exists**. If the
> stack itself has pending changes, those changes will be applied — exactly as
> if you clicked Apply in the OCI Console. The tool does not edit the stack.

---

## Files in this folder

| File | What it is |
|---|---|
| `oci_hunter.py` | The main program. Don't edit it. |
| `.env` | **Your settings and secrets.** You edit this. |
| `.env.example` | A backup copy of the settings template. |
| `requirements.txt` | The Python libraries to install. |
| `run_oci_hunter.bat` | Double-click / run to start in a window. |
| `install_startup.ps1` | Installs the automatic start-at-logon task. |
| `uninstall_startup.ps1` | Stops the task and removes auto-start. |
| `README.md` | This guide. |
| `GITHUB_SETUP.md` | How to run the hunt on GitHub Actions while the PC is off. |
| `.github/workflows/oci_hunter.yml` | The GitHub Actions schedule and steps. |
| `CHECKLIST.md` | A short list of what to prepare. |
| `oci_hunter.log` | Created automatically. Your progress log. |
| `LAST_RESULT.txt` | Created on success or a fatal error, as a backup copy. |
| `STOP` | You create this file to stop the tool safely. |
| `DONE` | Created automatically after success, so it won't run again. |

---

## Quick start (once you have everything ready)

In PowerShell:

```powershell
cd D:\oci_hunter
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
notepad .env
.\run_oci_hunter.bat
```

The detailed steps below explain every one of those commands and how to get the
values for `.env`.

---

## Before you begin

Use `CHECKLIST.md` while you prepare these four things:

1. **OCI API key + config file** — so the script can talk to your Oracle account.
2. **Stack OCID** — the ID of your existing `revo-server` stack.
3. **Telegram bot token** — from `@BotFather`.
4. **Telegram chat ID** — your numeric ID, or a negative group ID.

Also make sure:

- this Windows PC stays **on and awake** while the hunt runs;
- it has an internet connection;
- your Oracle account has permission to create Resource Manager jobs.

---

## Step 1 — Install Python on Windows 11

1. Open <https://www.python.org/downloads/windows/> in your browser.
2. Download the latest **Python 3.12** (or newer) 64-bit installer.
3. Run the installer.
4. On the first screen, tick **Add python.exe to PATH**.
5. Click **Install Now** and wait for it to finish.

Open a **new** PowerShell window (the PATH change only applies to new windows)
and check:

```powershell
python --version
```

You should see something like `Python 3.12.x`. If Windows opens the Microsoft
Store instead, install Python from python.org, or turn off the `python.exe`
App Execution Alias in **Settings → Apps → Advanced app settings → App execution
aliases**.

> You do not need the OCI CLI. The script uses the official OCI Python SDK.

---

## Step 2 — Put the files in `D:\oci_hunter`

Keep the folder simple and local:

- **Good:** `D:\oci_hunter`
- **Avoid:** OneDrive, Desktop, or a network drive (sync and permissions can
  interfere with the background task).

If you downloaded the files as a ZIP, extract them so that
`D:\oci_hunter\oci_hunter.py` exists.

Open PowerShell in that folder:

```powershell
cd D:\oci_hunter
dir
```

---

## Step 3 — Install the Python libraries

In PowerShell, inside `D:\oci_hunter`:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

What this does:

- `venv` creates a private Python environment in `.venv` — a separate copy of
  the libraries that will not break other Python programs on your PC.
  If `.venv` is already present in this copy, you can skip that one line.
- `pip install -r requirements.txt` installs `oci`, `python-dotenv`, and
  `requests` into that environment.

You do **not** need to "activate" the environment. The startup script and
`run_oci_hunter.bat` call `.venv\Scripts\python.exe` directly.

If `python -m venv` is not recognised, Python is not on PATH; go back to Step 1.

---

## Step 4 — Prepare Oracle Cloud

### 4a. Create an API key

1. Sign in to the Oracle Cloud Console.
2. Click your **profile icon** (top right) → **My profile**.
3. Open **API keys** → **Add API key**.
4. Choose **Generate API key pair** and click **Download private key**.
5. Click **Add**.

Save the downloaded private key as:

```text
C:\Users\YourName\.oci\oci_api_key.pem
```

(Replace `YourName` with your Windows user name. Create the `.oci` folder if it
does not exist.)

> The private key is like a password. Never email it, upload it, or share it.

### 4b. Create the OCI config file

After you add the key, the Console shows a **Configuration File Preview**. Copy
its contents into a new file:

```text
C:\Users\YourName\.oci\config
```

It looks roughly like this (your values will be different):

```ini
[DEFAULT]
user=ocid1.user.oc1..aaaa...
fingerprint=aa:bb:cc:...
tenancy=ocid1.tenancy.oc1..aaaa...
region=ap-hyderabad-1
key_file=C:\Users\YourName\.oci\oci_api_key.pem
```

Important checks:

- `region` must be **`ap-hyderabad-1`**, because that is where your stack is.
  If the preview shows another region, edit it to `ap-hyderabad-1`.
- `key_file` must point to the `.pem` file you saved.
- Keep the `[DEFAULT]` section and all values exactly as the Console gave them,
  except the region/path if needed.

You can test the config quickly (optional) with:

```powershell
.\.venv\Scripts\python.exe -c "import oci; c=oci.config.from_file(r'C:\Users\YourName\.oci\config'); print(c['region'])"
```

### 4c. Copy the stack OCID

1. In the OCI Console, open **Developer Services → Resource Manager → Stacks**.
2. Click your stack **`revo-server`**.
3. On the Stack details page, copy the **OCID**. It starts with
   `ocid1.ormstack.oc1..`.
4. Do not confuse it with a compartment OCID or an instance OCID.

### 4d. Permissions

The API key acts as **your user**. If you can open the stack and click Apply in
the Console, you can normally do the same through the API.

The script only needs to read the stack and its state/resources, and create and
read jobs and job logs. If you see `NotAuthorizedOrNotFound`, your user is
missing Resource Manager permissions; ask your tenancy administrator.

---

## Step 5 — Prepare Telegram

### 5a. Create a bot

1. In Telegram, search for **`@BotFather`** (the one with the blue tick).
2. Send `/newbot`.
3. Give it a name and a username ending in `bot` (for example
   `my_oci_hunter_bot`).
4. BotFather replies with a **token** like
   `123456789:AAH...`. That is your `TELEGRAM_BOT_TOKEN`.

### 5b. Start a chat with your bot

Open the link to your new bot and press **Start** (or send it any message).
A bot cannot message you until you have started the chat.

For a **group**: add the bot to the group and send a message in the group.

### 5c. Find your chat ID

The easiest way is to message **`@userinfobot`**; it replies with your numeric
ID. That number is your `TELEGRAM_CHAT_ID`.

Alternative method:

1. Send a message to your bot.
2. Open this URL in your browser, replacing the token:

   ```text
   https://api.telegram.org/bot<YOUR_TOKEN>/getUpdates
   ```

3. Find `"chat":{"id":123456789,...}` in the response. Use that number.

A group chat ID is negative (for example `-1001234567890`). Keep the minus sign.

> The URL above contains your bot token. Do not share the page or the URL.

---

## Step 6 — Fill in `.env`

Open the file in Notepad:

```powershell
cd D:\oci_hunter
notepad .env
```

It currently contains placeholder values. Replace them:

```text
OCI_CONFIG_FILE=C:/Users/YourName/.oci/config
OCI_CONFIG_PROFILE=DEFAULT
STACK_OCID=ocid1.ormstack.oc1..your-stack-id
TELEGRAM_BOT_TOKEN=123456789:AAH-your-token
TELEGRAM_CHAT_ID=123456789
```

Rules:

- No spaces around `=`.
- Use **forward slashes** in the config path
  (`C:/Users/YourName/.oci/config`). Windows backslashes also work, but forward
  slashes avoid escaping confusion.
- Keep the quotes off (not needed).
- Leave `OCI_CONFIG_PROFILE=DEFAULT` unless you deliberately created another
  profile in the config file.
- Do not put `replace_me` anywhere.

Save the file. **Never share `.env`** — it contains your bot token.

---

## Step 7 — First run in a window

In PowerShell:

```powershell
cd D:\oci_hunter
.\run_oci_hunter.bat
```

or:

```powershell
.\.venv\Scripts\python.exe oci_hunter.py
```

What should happen:

1. The script checks your config and logs in.
2. It finds the stack and sends a **"🔎 OCI Hunter is running"** message to
   Telegram. Receiving this message proves your token and chat ID work.
3. It starts an Apply attempt.
4. If capacity is full, it waits 5–10 minutes and tries again. **You will not
   get a message for every failed capacity attempt** — only every 3 hours and on
   success/failure. This is intentional, so you are not spammed.
5. On success, you get a detailed message and the script exits.

Watch the log in another PowerShell window:

```powershell
Get-Content .\oci_hunter.log -Tail 30 -Wait
```

Press `Ctrl+C` in that window to stop following the log; it does not stop the
hunter.

### Stop the first run

- Press `Ctrl+C` in the hunter window, **or**
- create the stop file from another window:

  ```powershell
  New-Item -ItemType File -Path D:\oci_hunter\STOP -Force
  ```

Either way, the script stops **without canceling** any Oracle job. If an Apply
was already running, it continues in Oracle Cloud and may still create the
server; the script just stops watching it. You can check the result in the OCI
Console later.

### If the first run fails

Read the last lines of the log:

```powershell
Get-Content .\oci_hunter.log -Tail 60
```

The script logs a clear message for configuration, Telegram, and Oracle errors.
See **Troubleshooting** below.

---

## Step 8 — Run automatically in the background

When the first run works, install the startup task:

```powershell
cd D:\oci_hunter
powershell -ExecutionPolicy Bypass -File .\install_startup.ps1
```

This registers a Windows Scheduled Task named **`OCIHunter`** that:

- starts when **you log in** to Windows (including after a reboot);
- runs with `pythonw.exe`, so there is **no black window**;
- starts only one copy at a time;
- has no run-time limit.

Administrator rights are not required for a task that runs at your own logon.

Start it immediately without waiting for the next logon:

```powershell
Start-ScheduledTask -TaskName OCIHunter
```

Check that it is running:

```powershell
Get-ScheduledTask -TaskName OCIHunter | Select-Object TaskName, State
```

Because it runs hidden, use the log and Telegram to see progress:

```powershell
Get-Content D:\oci_hunter\oci_hunter.log -Tail 40 -Wait
```

### Keep the PC awake

A sleeping PC does not run the retry loop. In **Settings → System → Power &
battery → Screen and sleep**, set **"When plugged in, put my device to sleep
after"** to **Never**. Keep the laptop plugged in. If you close the lid, set the
lid action to **Do nothing** (Control Panel → Power Options).

Optional PowerShell equivalent:

```powershell
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
```

After a reboot, Windows starts the task when you log in. It does not start
before anyone logs in.

---

## Stopping safely at any time

### Foreground run

Press `Ctrl+C` in the hunter window, or close the window. No Oracle job is
canceled.

### Background / scheduled task (recommended method)

Create the `STOP` file:

```powershell
New-Item -ItemType File -Path D:\oci_hunter\STOP -Force
```

The script notices it within a few seconds (or at the next check) and exits
cleanly. The scheduled task will not restart it.

To **resume** later, delete `STOP` and start the task again:

```powershell
Remove-Item D:\oci_hunter\STOP
Start-ScheduledTask -TaskName OCIHunter
```

### Stop immediately

```powershell
Stop-ScheduledTask -TaskName OCIHunter
```

This kills the task immediately. The current Oracle job is **not** canceled; it
continues in Oracle Cloud. Prefer the `STOP` file when possible.

### Remove auto-start completely

```powershell
powershell -ExecutionPolicy Bypass -File .\uninstall_startup.ps1
```

It asks the script to stop, removes the scheduled task, and removes the `STOP`
file. A copy you started manually in a console window is not affected; press
`Ctrl+C` there.

### After a successful creation

The script writes a file named **`DONE`**. Future logons see it, do nothing, and
exit quietly — so the task does not create more Apply jobs or send duplicate
success messages.

To arm the hunt again later (for example, if you delete the server), delete
`DONE`:

```powershell
Remove-Item D:\oci_hunter\DONE
```

---

## What the Telegram messages mean

| Message | Meaning |
|---|---|
| `🔎 OCI Hunter is running.` | Setup works; the hunt has started. |
| `⏳ Still trying. N attempt(s) so far.` | Sent every 3 hours while retrying. |
| `⏳ Oracle asked me to slow down (HTTP 429).` | Rate limited; pausing 30 minutes. |
| `✅ SUCCESS — your Oracle server has been created!` | The Apply job succeeded. Instance details and non-sensitive stack outputs follow. |
| `❌ ... stopped ...` | A non-capacity error stopped the script. The message includes the error. |
| `⚠️ ... canceled ...` | The Apply job was canceled; the script did not retry. |

No public IP in the success message is normal. You can attach a reserved public
IP later in the OCI Console.

---

## How errors are classified

| Oracle result | What the script does |
|---|---|
| Job `SUCCEEDED` | Sends instance details + stack outputs, writes `DONE`, exits. |
| `Out of host capacity` / `Insufficient capacity` / `No capacity` | Random 5–10 minute wait, then a new Apply. |
| `QuotaExceeded`, `LimitExceeded`, service limits | Stops and sends the error. Does not retry. |
| `NotAuthenticated`, `NotAuthorizedOrNotFound` | Stops and sends the error. Fix API key/permissions/OCID/region. |
| Terraform configuration error | Stops and sends the error. Fix the stack in OCI, then restart. |
| Job `CANCELED` | Stops and sends a notice. Does not retry. |
| HTTP 429 | Waits 30 minutes, then continues. |
| A job is already running | Waits for it to finish; does not start a second one. |
| 5xx / temporary network problem | Retries a few times; if it still fails, stops and reports. |

Exit codes (mainly for troubleshooting): `0` = success or user-requested stop;
`1` = a job/API problem; `2` = setup/configuration/Telegram/stack problem.

---

## Troubleshooting

| Symptom | What to do |
|---|---|
| `python` is not recognized | Reinstall Python from python.org and tick **Add python.exe to PATH**, then open a new PowerShell. |
| `No module named oci` | Run the commands with `.\.venv\Scripts\python.exe`, and re-run the `pip install -r requirements.txt` command. |
| `Configuration problem: ... still has the placeholder value` | Open `.env` in Notepad and replace every `replace_me`. |
| `The OCI config file was not found` | Fix `OCI_CONFIG_FILE` in `.env`; use forward slashes. |
| `The key_file in the OCI config does not exist` | Fix the `key_file=` line in the OCI config; it must point to your `.pem`. |
| `HTTP 401` / `NotAuthenticated` | The API key, fingerprint, or user does not match. Generate a new API key in the Console and update the config file. |
| `HTTP 404` / `NotAuthorizedOrNotFound` | Wrong `STACK_OCID`, wrong region, or no permission. Check that the stack is in `ap-hyderabad-1`. |
| Telegram `401 Unauthorized` | Wrong bot token. Copy it again from BotFather. |
| Telegram `400 ... chat not found` | Send `/start` to your bot, or fix the chat ID. For a group, add the bot to the group. |
| `Another copy of OCI Hunter is already running` | You have two copies. Create `STOP`, run `Stop-ScheduledTask -TaskName OCIHunter`, check Task Manager for `pythonw.exe`, then start one copy. |
| No messages for hours | Normal while capacity is full. Check `oci_hunter.log`; a message arrives every 3 hours or on success/failure. |
| It stopped with a quota/limit error | Free-tier or tenancy limits are reached. The script will not retry this; fix the limit, then delete `DONE`/start again. |
| It stopped after the PC slept or the internet dropped | Start it again (`Start-ScheduledTask -TaskName OCIHunter`) and keep the PC awake. |
| The task is "Ready" but nothing happens | Check `DONE` (success marker) and `STOP`. Delete them if you want to run again. |
| I need to see the full failure | Read `LAST_RESULT.txt` and `oci_hunter.log`; the Telegram failure message also contains the error details. |

Logs rotate automatically: `oci_hunter.log`, then `.log.1`–`.log.3`, up to about
20 MB total.

---

## Security notes

- `.env` contains your Telegram bot token. Never share, screenshot, or upload it.
- Your OCI private key (`.pem`) is a password equivalent. Keep it in
  `C:\Users\YourName\.oci` and nowhere else.
- The script redacts the bot token and common secret-looking values from its log
  output. It does not log the contents of `.env` or the private key.
- The success/failure messages contain stack/job/instance OCIDs and resource
  attributes. They are sent only to your configured Telegram chat.
- If the bot token leaks, open `@BotFather` → `/revoke` and create a new token.
  If the API key leaks, delete it in the OCI Console and create a new one.
- `.gitignore` excludes `.env`, the lock file, `STOP`, `DONE`, logs, and the
  saved result, in case you ever put this folder in a Git repository.

---

## FAQ

**Will it create lots of servers?**
No. Each Apply is for the same stack. Once one succeeds, the script exits and
writes `DONE`, so the task does nothing on later logins. A stack Apply does not
create a second copy of the same instance.

**Does it modify my stack or Terraform configuration?**
No. It only creates Apply jobs and reads their results, logs, resources, and
outputs. It never calls update/delete APIs.

**Does it need the OCI CLI?**
No. It uses the official `oci` Python SDK.

**Does it need Administrator rights on Windows?**
No, not for the at-logon task. Oracle permissions are separate and depend on
your OCI user's IAM policies.

**Can I use a Telegram group?**
Yes. Add the bot to the group, send a message, and use the negative group chat
ID. The bot must be allowed to post.

**Can I change the 5–10 minute wait or the 3-hour message interval?**
Those are at the top of `oci_hunter.py`. If you are not a programmer, leave them
alone; the defaults match the request.

**What happens if I stop in the middle of an Apply?**
The script stops watching, but the Oracle job keeps running. It may still create
the server. Check the OCI Console; if it succeeded, you can create a `DONE` file
manually or just leave the startup task removed.

**What if the success message never arrives but the server exists?**
Check `LAST_RESULT.txt`, `oci_hunter.log`, and the OCI Console. If Telegram was
temporarily down, the log records the send failure.

**Can I hunt a different stack?**
Yes: change `STACK_OCID` in `.env`, delete `DONE` if it exists, and start again.
Use one folder per stack to avoid mixing logs.

---

## Final checklist

Use `CHECKLIST.md` before the first run. At a glance:

- [ ] Python installed and `python --version` works.
- [ ] `D:\oci_hunter` contains these files.
- [ ] `.venv` created and `requirements.txt` installed.
- [ ] OCI API key saved and config file `region = ap-hyderabad-1`.
- [ ] `STACK_OCID` copied from the `revo-server` stack.
- [ ] Telegram bot created, you sent it `/start`, and you have the chat ID.
- [ ] `.env` filled in with no `replace_me`.
- [ ] First run in a window works and the start message arrives.
- [ ] PC sleep disabled; startup task installed if you want background running.

Good luck — A1 capacity is popular, so it may take many attempts. The script is
designed to keep trying quietly until it succeeds.
