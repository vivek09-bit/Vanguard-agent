"""One-shot script: deduplicate .env.example and append Google Sheets section.

Run from the personal-bot directory:
    python fix_env_example.py
Then delete this file.
"""
from pathlib import Path

p = Path(__file__).parent / ".env.example"
lines = p.read_text(encoding="utf-8").splitlines()

# Find the second occurrence of the header comment and truncate from there.
marker = "# Copy this file to `.env` and fill in the required values."
indices = [i for i, line in enumerate(lines) if line.startswith(marker)]
if len(indices) > 1:
    lines = lines[: indices[1]]

# Strip any trailing blank lines.
while lines and not lines[-1].strip():
    lines.pop()

# Append the Google Sheets section.
lines.append("")
lines.append("# --- Google Sheets sync (optional) -----------------------------------------")
lines.append("# Leave GOOGLE_SHEETS_SPREADSHEET_ID blank to disable the sync loop entirely.")
lines.append("#")
lines.append("# Setup (one-time):")
lines.append("# 1. GCP Console -> IAM & Admin -> Service Accounts -> Create Service Account.")
lines.append('# 2. Enable the "Google Sheets API" for that project.')
lines.append("# 3. Credentials -> Keys -> Add Key -> Create new key -> JSON. Save it to this")
lines.append("#    host, e.g. data/sheets-sa.json.")
lines.append('# 4. In Google Sheets, create two tabs: "Leads" and "Conversations".')
lines.append("#    Add the header row (id, sender, business_name, ...) to each tab.")
lines.append("# 5. Share the sheet with the service account email")
lines.append("#    (xxxx@project-name.iam.gserviceaccount.com) as an *editor*.")
lines.append("# 6. Copy the spreadsheet ID from the URL and fill it in below.")
lines.append("#")
lines.append("# GOOGLE_SHEETS_SPREADSHEET_ID=your_spreadsheet_id_here")
lines.append("# GOOGLE_SHEETS_SA_PATH=data/sheets-sa.json")
lines.append("# SHEETS_SYNC_INTERVAL=60")

p.write_text("\n".join(lines) + "\n", encoding="utf-8")
print(f"Deduplicated .env.example -> {len(lines)} lines")
