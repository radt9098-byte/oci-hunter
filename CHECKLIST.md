# OCI Hunter — preparation checklist

Tick every box before the first run. If something is missing, the log will tell
you, but preparing this first saves time.

---

## 1. Windows

- [ ] Windows 11 PC that can stay **on and awake** (sleep disabled while plugged
      in).
- [ ] Python 3.12 (or newer) installed from python.org.
- [ ] **Add python.exe to PATH** was ticked during installation.
- [ ] A new PowerShell window accepts:

      python --version

- [ ] The OCI Hunter files are in `D:\oci_hunter`
      (`D:\oci_hunter\oci_hunter.py` exists).
- [ ] The Python environment and libraries are installed:

      cd D:\oci_hunter
      python -m venv .venv
      .\.venv\Scripts\python.exe -m pip install -r requirements.txt

- [ ] The PC does not sleep: Settings → System → Power & battery → Screen and
      sleep → "When plugged in, put my device to sleep after" = **Never**.
- [ ] If you use a laptop, closing the lid does not sleep it (or leave it open).

---

## 2. Oracle Cloud account

- [ ] You can sign in to the OCI Console.
- [ ] The stack **`revo-server`** exists in region **`ap-hyderabad-1`**.
- [ ] You can open the stack's details page in the Console.
- [ ] Your user is allowed to use Resource Manager (create/read jobs, read the
      stack and its logs). If you can click Apply in the Console, this is
      normally fine.

### API key and config file

- [ ] Created an API key: profile → **My profile** → **API keys** →
      **Add API key** → **Generate API key pair**.
- [ ] Downloaded the private key and saved it as:

      C:\Users\YourName\.oci\oci_api_key.pem

- [ ] Created the config file from the Console's **Configuration File Preview**:

      C:\Users\YourName\.oci\config

- [ ] The config file has a `[DEFAULT]` section with `user`, `fingerprint`,
      `tenancy`, `region`, and `key_file`.
- [ ] `region=ap-hyderabad-1` (change it if the preview used another region).
- [ ] `key_file` points to the `.pem` file that actually exists.
- [ ] I have not shared the `.pem` file or the config file with anyone.

### Stack OCID

- [ ] Opened **Developer Services → Resource Manager → Stacks → revo-server**.
- [ ] Copied the **Stack OCID** (starts with `ocid1.ormstack.oc1..`).
- [ ] Pasted it into `STACK_OCID` in `.env`.
- [ ] I did not use the compartment OCID or an instance OCID by mistake.

---

## 3. Telegram

- [ ] Created a bot with **@BotFather** (`/newbot`).
- [ ] Copied the **bot token** (looks like `123456789:AAH...`).
- [ ] Opened the bot chat and pressed **Start** (or sent it a message).
- [ ] For a group: added the bot to the group and sent a message in the group.
- [ ] Got my **chat ID**:
  - private chat: from **@userinfobot**, or from `getUpdates`;
  - group: the negative ID (for example `-1001234567890`).
- [ ] Pasted the token into `TELEGRAM_BOT_TOKEN` and the ID into
      `TELEGRAM_CHAT_ID` in `.env`.
- [ ] I have not shared the bot token with anyone.

---

## 4. The `.env` file

- [ ] `D:\oci_hunter\.env` exists (copy `.env.example` if it is missing).
- [ ] `OCI_CONFIG_FILE` points to the real config file, for example:

      OCI_CONFIG_FILE=C:/Users/YourName/.oci/config

- [ ] `OCI_CONFIG_PROFILE=DEFAULT` (unless you really use another profile).
- [ ] `STACK_OCID` starts with `ocid1.ormstack.oc1..`.
- [ ] `TELEGRAM_BOT_TOKEN` is the real token.
- [ ] `TELEGRAM_CHAT_ID` is the numeric ID (keep a leading minus for groups).
- [ ] There are **no spaces** around `=`.
- [ ] No value still contains `replace_me`.
- [ ] Saved the file.
- [ ] `.env` is not shared, uploaded, or screenshotted.

---

## 5. First test run

- [ ] Ran:

      cd D:\oci_hunter
      .\run_oci_hunter.bat

- [ ] Received the Telegram message **"🔎 OCI Hunter is running."**
- [ ] `oci_hunter.log` shows the stack name and the first attempt.
- [ ] I know how to stop it:
      - foreground: `Ctrl+C`;
      - background: create `D:\oci_hunter\STOP`.
- [ ] I understand that a capacity failure is retried silently every 5–10
      minutes, with a status message every 3 hours.
- [ ] I know that stopping does **not** cancel an Oracle job that is already
      running.

---

## 6. Background / after reboot

Only do this after the first run works.

- [ ] Ran:

      powershell -ExecutionPolicy Bypass -File .\install_startup.ps1

- [ ] The task exists:

      Get-ScheduledTask -TaskName OCIHunter

- [ ] Started it now (optional):

      Start-ScheduledTask -TaskName OCIHunter

- [ ] I understand it starts when **I log in** after a reboot, not before login.
- [ ] The PC stays awake and online.
- [ ] I know how to remove auto-start:

      powershell -ExecutionPolicy Bypass -File .\uninstall_startup.ps1

- [ ] After a success, the `DONE` file stops future runs. I know I must delete
      `DONE` if I ever want to hunt again.

---

## 7. If something goes wrong

- [ ] Read the last log lines:

      Get-Content D:\oci_hunter\oci_hunter.log -Tail 60

- [ ] Check `D:\oci_hunter\LAST_RESULT.txt` for the last success/failure text.
- [ ] Check the Telegram message (it includes the error for fatal failures).
- [ ] Use the **Troubleshooting** section in `README.md`.

---

## Safety reminder

The script only:

- creates **APPLY** jobs on the existing stack;
- reads the stack, job results, logs, resources, and outputs;
- sends Telegram messages.

It does **not** change the stack or its Terraform configuration, delete
resources, or cancel jobs.
