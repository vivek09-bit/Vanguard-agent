"""One-shot: clean up FLOW.md by removing all duplicate/leftover content.

Run from the personal-bot directory:
    python clean_flow.py
Then delete this file.
"""
from pathlib import Path

p = Path(__file__).parent / "FLOW.md"
text = p.read_text(encoding="utf-8")

# The file currently has the correct content up to (and including) the
# "YCloud webhook signature" paragraph. Everything after that is leftover
# duplicate mermaid/legend content from the old file. Truncate at the last
# occurrence of the signature paragraph.

marker = "## YCloud webhook signature"
idx = text.find(marker)
if idx != -1:
    tail = text[idx:]
    lines = tail.splitlines()
    # Keep lines up to the 4-space-indented leftover OR a second "## " header.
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
    # Ensure the expected closing paragraph is present.
    expected = (
        "## YCloud webhook signature\n\n"
        "`REQUIRE_SIGNATURE` is currently a no-op placeholder. When YCloud's "
        "signature scheme is confirmed in the console, implement it in "
        "`receive_webhook()` before the `payload` is accepted. Until then, the "
        "warning in the log is expected."
    )
    if not clean_tail.rstrip().endswith("warning in the log is expected."):
        clean_tail = expected
    clean = text[:idx] + clean_tail + "\n"
    p.write_text(clean, encoding="utf-8")
    print(f"FLOW.md cleaned: {len(clean.splitlines())} lines (was {len(text.splitlines())})")
else:
    print("Marker not found - file may already be clean.")
    print("Last 5 lines:")
    for line in text.splitlines()[-5:]:
        print(f"  {line}")
