"""Run: python clean_flow.py  - removes duplicate content from FLOW.md."""
from pathlib import Path

p = Path(__file__).parent / "FLOW.md"
text = p.read_text(encoding="utf-8")

marker = "## YCloud webhook signature"
first = text.find(marker)
if first == -1:
    print("No marker - file may already be clean.")
    raise SystemExit(0)

# Everything from the FIRST marker onward: keep the marker + its paragraph,
# drop all subsequent duplicate blocks (they all start with 4-space indent
# mermaid lines or repeat "## " headers).
tail = text[first:]
lines = tail.splitlines()

# Find where the real content ends: first line that is a 4-space-indented
# mermaid leftover OR a second "## " section header (other than the marker).
cut = len(lines)
for i, line in enumerate(lines):
    if i <= 3:
        continue
    if line.startswith("    "):
        cut = i
        break
    if line.startswith("## ") and marker not in line:
        cut = i
        break

clean_tail = "\n".join(lines[:cut])

# Make sure it ends with the expected paragraph.
expected_para = (
    "## YCloud webhook signature\n\n"
    "`REQUIRE_SIGNATURE` is currently a no-op placeholder. When YCloud's "
    "signature scheme is confirmed in the console, implement it in "
    "`receive_webhook()` before the `payload` is accepted. Until then, the "
    "warning in the log is expected."
)
if not clean_tail.rstrip().endswith("warning in the log is expected."):
    clean_tail = expected_para

new_content = text[:first] + clean_tail + "\n"
p.write_text(new_content, encoding="utf-8")
print(f"FLOW.md cleaned: {len(new_content.splitlines())} lines (was {len(text.splitlines())})")
