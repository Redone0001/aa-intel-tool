# BeanCursion ShareX integration

This branch includes bounded ESI lookups, saved partial pilot results, and a
ShareX text uploader. It requires Python 3.11–3.14 and Alliance Auth 5.5–5.x.

## Install or update the branch

Activate the virtual environment used by your Auth installation and run:

```sh
python -m pip install --upgrade \
  "aa-intel-tool @ git+https://github.com/Redone0001/aa-intel-tool.git@codex/fork"
python -m pip install --force-reinstall --no-deps \
  "aa-intel-tool @ git+https://github.com/Redone0001/aa-intel-tool.git@codex/fork"
```

The first command resolves required dependencies. The second refreshes the app
code even when its version number matches an installed PyPI release, without
reinstalling the rest of Auth's dependencies. If you maintain an Auth requirements file, replace the existing
`aa-intel-tool` entry with the same Git requirement so a later deployment keeps
using the fork:

```text
aa-intel-tool @ git+https://github.com/Redone0001/aa-intel-tool.git@codex/fork
```

In your Auth `local.py`, enable ShareX and set the canonical site URL:

```python
SITE_URL = "https://aa.beancursion.org"
INTELTOOL_ENABLE_SHAREX = True

# Add aa_intel_tool to this list; preserve any other apps already present.
APPS_WITH_PUBLIC_VIEWS = [
    "aa_intel_tool",
]
```

The public-views setting allows uploads without a browser session and lets people
open the resulting scan links without logging in. The upload endpoint has no
session-based privileges and does not require a CSRF cookie; the browser form
keeps its existing CSRF protection. With the configuration above, anyone who can
reach the upload endpoint can submit a scan. See the optional upload token below
if you want to restrict submissions.

For a first installation, also follow the main README's app setup: add
`eve_sde` and `aa_intel_tool` to `INSTALLED_APPS`, put `modeltranslation` first
in `INSTALLED_APPS`, and configure the SDE update and scan housekeeping tasks.
Do not duplicate entries when updating an existing installation.

From your Auth project directory, run:

```sh
python manage.py migrate
python manage.py collectstatic --noinput
```

For a first installation, load the SDE data before using the parser:

```sh
python manage.py esde_load_sde
```

Restart your Auth web workers using your deployment's normal service or Docker
restart procedure. Celery workers should also be restarted when updating the app.

## Import into ShareX

After deploying, open:

[Download the site-specific ShareX configuration](https://aa.beancursion.org/intel/sharex/config.sxcu)

The Intel Parser page also has a **Download ShareX configuration** button.
Alternatively, use [aa-beancursion-org.sxcu](aa-beancursion-org.sxcu) from this
repository.

1. Save and double-click the `.sxcu` file to import it into ShareX.
2. Select **BeanCursion Intel** (or **aa.beancursion.org Intel** for the downloaded
   configuration) as your custom text uploader. If needed, choose the custom
   uploader under **Destinations → Text uploader**.
3. Enable **After upload tasks → Copy URL to clipboard**.
4. Copy the rows from EVE's D-scan window, then run ShareX's **Upload from
   clipboard** action. You can assign that action a hotkey.
5. ShareX replaces the clipboard contents with the saved scan URL.

ShareX documents `.sxcu` import and JSON response expressions in its
[custom uploader guide](https://getsharex.com/docs/custom-uploader).

The configuration is:

```json
{
  "Version": "16.1.0",
  "Name": "BeanCursion Intel",
  "DestinationType": "TextUploader",
  "RequestMethod": "POST",
  "RequestURL": "https://aa.beancursion.org/intel/sharex/upload/",
  "Body": "FormURLEncoded",
  "Arguments": {
    "paste": "{input}"
  },
  "URL": "{json:url}",
  "ErrorMessage": "{json:error}"
}
```

## What can be uploaded

D-scans, chat lists and fleet composition exports use the same parsers and module
settings as the web form. Chat scanning remains disabled by default. Enable
`INTELTOOL_ENABLE_MODULE_CHATSCAN = True` if you want chat uploads; the pilot cap,
ESI budgets and partial-result notices still apply.

A successful upload returns JSON containing `url`, `scan_type`, `partial` and
`resolution`. Partial scans return a usable URL with `partial: true`; opening the
saved page shows the resolved counts and unresolved names. A successful upload
of an incomplete scan is not a ShareX upload error. Submit it again later to
resolve remaining pilots; the original saved result does not update itself.

Failures return JSON with an `error` message and an appropriate HTTP status:
400 for invalid input or a disabled scan module, 401 for a missing/invalid token,
404 when ShareX is disabled, 405 for an unsupported method, 413 for oversized
input, 415 for an unsupported body format, 429 when the upload quota is reached,
and 500 for unexpected processing failures.

## Limits and optional upload token

The default upload quota is **30 attempts per 60 seconds across all Intel Tool
workers**, separate from the ESI request budget. Attempts that reach the parser
count even if parsing fails. Text is limited to **256 KiB** of UTF-8, with an
additional bound on the encoded request body. HTTP 429 responses include a
`Retry-After` header. The database-backed quotas require MySQL/MariaDB or PostgreSQL
for cross-worker row locking.

To change the quota in `local.py`:

```python
INTELTOOL_SHAREX_UPLOADS_PER_MINUTE = 30
```

To restrict upload access, configure a shared token:

```python
INTELTOOL_SHAREX_UPLOAD_TOKEN = "a-long-random-secret"
```

Then add this header to each user's ShareX configuration, replacing the
placeholder locally:

```json
"Headers": {
  "Authorization": "Bearer YOUR_UPLOAD_TOKEN"
}
```

The config download includes a placeholder header when a token is configured;
it never reveals the server's token. Share the token only with users allowed to
upload. Scan links follow the app's public-view setting, independently of the
upload token.

## Test after deployment

Save a copied D-scan as `dscan.txt`, then run:

```sh
curl --fail-with-body \
  --data-urlencode 'paste@dscan.txt' \
  https://aa.beancursion.org/intel/sharex/upload/
```

Expect JSON containing a URL such as
`https://aa.beancursion.org/intel/scan/<scan-hash>/`. Open that URL to verify the
result. If you enabled the optional token, add
`--header 'Authorization: Bearer YOUR_UPLOAD_TOKEN'` to the curl command.

If ShareX receives a login page, check `APPS_WITH_PUBLIC_VIEWS` and restart the web
workers. If it gets HTTP 404, check that the branch is installed and
`INTELTOOL_ENABLE_SHAREX = True`. A disabled endpoint returns a JSON error; an
HTML 404 can indicate that the deployed version has no ShareX route yet.
