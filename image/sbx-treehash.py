#!/usr/bin/python3 -IB
"""sbx-treehash [DIR]: print the manifest hash of the pushed tool set under DIR (default /opt/sbx), the same value the sandbox
box's sbx-install prints after an install. Used by sbx-push-tools to prove the box holds exactly what the core sent."""
import os
import sys

# --- tree manifest: keep byte-identical with image/sbx-treehash.py (image/test_treehash.py compares them) ---
def tree_manifest(root):
    """sha256 over the pushed set under root: tools.list, toollist.py, sbx-run and every regular file under tools/. Each
    line is content hash, whether it is executable, and the relative path; ownership and other mode bits are left out
    because the box changes some (a gate file is root:sbx 0640)."""
    import hashlib
    paths = [p for p in ("tools.list", "toollist.py", "sbx-run") if os.path.isfile(os.path.join(root, p))]
    for d, _dirs, files in os.walk(os.path.join(root, "tools")):
        for f in files:
            full = os.path.join(d, f)
            if os.path.isfile(full) and not os.path.islink(full):
                paths.append(os.path.relpath(full, root))
    lines = []
    for rel in sorted(paths):
        with open(os.path.join(root, rel), "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()
        lines.append("%s %s %s\n" % (digest, "x" if os.stat(os.path.join(root, rel)).st_mode & 0o111 else "-", rel))
    return hashlib.sha256("".join(lines).encode()).hexdigest()
# --- end tree manifest ---


if __name__ == "__main__":
    print(tree_manifest(sys.argv[1] if len(sys.argv) > 1 else "/opt/sbx"))
