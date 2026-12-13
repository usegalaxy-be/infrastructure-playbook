# pdg.tiaas_redaction

TIaaS keeps the name and e-mail address of the organiser of each training request. Its own redaction (`TIAAS_GDPR_AUTO_REDACT`) only runs when a page reads a request, and uses 60 days or a number of months depending on the organiser's choice.

This role installs a script and a daily cron that redact every training that ended more than `tiaas_redaction_days` ago. It calls TIaaS's own `_redact()`, which replaces the name with `redacted` and the e-mail address with `redacted@example.com`. The other details of the training stay.

This role is a stopgap. It can go once TIaaS has a management command for scheduled redaction.

Output goes to the journal:

```bash
sudo journalctl -t tiaas-redaction
```

To see what a run would change without changing anything:

```bash
sudo -u tiaas DRY_RUN=1 /usr/local/bin/tiaas-redaction
```

Redaction removes who organised a training. To keep the trainings for reporting, export them first. The export prints every training as CSV, with the organiser's e-mail domain in place of the name and e-mail address:

```bash
ssh usegalaxy.be "sudo -u tiaas /usr/local/bin/tiaas-export" > trainings.csv
```

## Role variables

| Variable | Default | Description |
|----------|---------|-------------|
| `tiaas_redaction_tiaas_dir` | `/opt/tiaas` | TIaaS install directory, with `code/`, `venv/` and `config/`. |
| `tiaas_redaction_user` | `tiaas` | Runs the cron; must be able to read the TIaaS config. |
| `tiaas_redaction_export_script` | `/usr/local/bin/tiaas-export` | Path of the export script. |
| `tiaas_redaction_days` | `365` | Redact trainings that ended more than this many days ago. |
| `tiaas_redaction_cron_enabled` | `true` | Set to `false` to install the script without the cron. |
| `tiaas_redaction_cron_hour` / `_minute` | `3` / `45` | Cron schedule. |
