# BlazeMeter CSV file rotation: several applications per repository

Each performance test run tests **one application** and uses **one CSV test data file** taken from that application's own BlazeMeter shared folder.
- A file used by a successful test is deleted from BlazeMeter.
- A file from a failed or cancelled test is kept there for troubleshooting.

Use the same files in each of your repositories. Only the application folders differ.

## Repository layout

```
<repository>/
├── .github/workflows/orchestrator.yml   # one workflow for all apps; "app" input picks the app
├── scripts/
│   ├── blazemeter_pool.py               # list / select / finish / upload / release  (--app <name>)
│   └── notify.py                        # emails (subject starts with [<app>])
├── performance-test2/                   # one folder per application
│   ├── pool.json                        # this app's BlazeMeter shared folder
│   ├── test-config.yml                  # Taurus: project ID, load profile, pass/fail
│   ├── performance-test.jmx             # JMeter script
│   ├── data/csv-state.json              # this app's set-aside files       (workflow commits it)
│   ├── data/selected_users.csv          # written each run, never committed
│   └── logs/csv-rotation-log.csv        # this app's execution log        (workflow commits it)
├── mcat-mrs3/
│   └── … same files …
├── .gitignore
└── README.md
```

## BlazeMeter: one shared folder per application

In BlazeMeter, go to Settings → Workspace → Shared Folders → **+ New Folder**:
- Create one folder per application, in the workspace where that app's project lives.
- Name it with underscores, no spaces: `PERFORMANCE_TEST2_CSV_POOL`, `MCAT_MRS3_CSV_POOL`, …
- Keep **Readonly** off, so the workflow can delete used files.
- **Don't** add the folder to the BlazeMeter test. The workflow downloads one file per run itself.

Upload the app's CSV files to its folder. Each file needs:
- a name that sorts in the order you want: `users_001.csv`, `users_002.csv`, …
- a header line with the names the `.jmx` uses, for example `USERNAME`
- at least `concurrency` data lines (from the app's `test-config.yml`)

You can also upload from your computer:
```
export BZM_API_KEY_ID=... BZM_API_KEY_SECRET=...
python3 scripts/blazemeter_pool.py upload --app mcat-mrs3 users_001.csv users_002.csv
python3 scripts/blazemeter_pool.py list   --app mcat-mrs3
```

## Per-application settings: `<app>/pool.json`

```json
{
  "workspace_id": 2285612,
  "folder_name": "MCAT_MRS3_CSV_POOL",
  "pattern": "*.csv",
  "low_threshold": 2,
  "mail_to": "mrs3-team@example.com"
}
```

| Key | Required | Meaning |
|---|---|---|
| `folder_name` + `workspace_id` | yes (or `folder_id`) | The app's shared folder. `workspace_id` can come from the repository variable `BZM_WORKSPACE_ID` instead. |
| `folder_id` | instead of the two above | The folder's ID from the BlazeMeter API. |
| `pattern` | no | Which files in the folder to use; default `*.csv`. |
| `low_threshold` | no | Warn in the email when this many unused files or fewer are left; default 2. |
| `mail_to` | no | Recipients for this app. Default: the repository variable `PTEST_MAIL_TO`. |

In `<app>/test-config.yml`, set `modules.cloud.project` and `modules.blazemeter.project` to the app's BlazeMeter project ID. It's the number after `/projects/` in a BlazeMeter report link. A run stops before taking a CSV file if the placeholder `1234567` is still there.

## Repository settings (same for every app): Settings → Secrets and variables → Actions

| Kind | Name | Value |
|---|---|---|
| secret | `BLAZEMETER_API_KEY_ID` / `BLAZEMETER_API_KEY_SECRET` | BlazeMeter API key; it must see every workspace the apps use |
| variable | `BZM_WORKSPACE_ID` | optional default workspace for apps whose pool.json has none |
| variable | `PTEST_SMTP_HOST` / `PTEST_SMTP_PORT` | `smtp.gmail.com` / `587` (or `465` with `PTEST_SMTP_SECURITY=ssl`) |
| variable | `PTEST_MAIL_FROM` / `PTEST_MAIL_TO` | Gmail address / default recipients |
| secret | `PTEST_SMTP_USERNAME` / `PTEST_SMTP_PASSWORD` | Gmail address / Google app password |
| variable | `PTEST_POOL_LOW` | optional default for `low_threshold` |

## Running

Go to Actions → **Performance Test Orchestrator (CSV pool)** → Run workflow and fill in:
- `app`: which application to test
- `provisioning`: `cloud` (BlazeMeter engines) or `local` (the GitHub runner)
- `release_file` (optional): a set-aside file of this app to put back before the run

The workflow file must be on the default branch for the Run button to appear.

**Concurrency:** runs are grouped per application.
- The same app never runs twice at once, so it can never take the same CSV file twice.
- Different apps can test at the same time.
- GitHub keeps only one waiting run per group, so a newer waiting run of the same app replaces an older waiting one.

**From another workflow in the same repository:**
```yaml
jobs:
  performance-test:
    uses: ./.github/workflows/orchestrator.yml
    with:
      app: performance-test2
      provisioning: cloud
    secrets: inherit
```

## How one run works

1. **select**: the first unused CSV file (in name order) in the app's folder is downloaded to `<app>/data/selected_users.csv`.
   - If no unused file is left, the run stops with a clear error, a log line and a "Rotation stopped" email.
   - An unusable file (no data, too few rows) is kept in BlazeMeter, set aside and emailed about.
2. **test**: Taurus runs `<app>/test-config.yml` from inside the app folder.
   - In cloud runs the CSV file is uploaded to every engine.
   - All threads read it through the CSV Data Set Config `${__P(users_file,selected_users.csv)}` (sharing mode "All threads").
   - The report is named `<app>_<csv file name>`.
3. **finish**:
   - success: the file is deleted from BlazeMeter
   - failure or cancelled: the file is kept and set aside
   - a delete call that fails: the file is kept and never reused
4. **log + email**: a line is added to `<app>/logs/csv-rotation-log.csv` and committed with `<app>/data/csv-state.json`. The email subject starts with `[<app>]`.

## Add an application

1. Copy an existing app folder, for example `performance-test2/`, to `new-app/`.
2. In the copy:
   - Replace the `.jmx`.
   - Set the project ID in `test-config.yml`.
   - Set `folder_name` in `pool.json`.
   - Reset `data/csv-state.json` to `{"application": "new-app", "set_aside": {}, "consumed_not_deleted": {}, "runs": 0}`.
   - Reset `logs/csv-rotation-log.csv` to its header line.
3. Add `new-app` to the `app` options at the top of `.github/workflows/orchestrator.yml`.
4. Create `NEW_APP_CSV_POOL` in BlazeMeter and upload the CSV files.

## After a failed run

- The file stays in the app's BlazeMeter folder and is listed under `set_aside` in `<app>/data/csv-state.json`.
- To reuse it, run with `release_file: users_00N.csv` (same `app`).
- If you delete it in BlazeMeter, the next run removes it from the state by itself.
