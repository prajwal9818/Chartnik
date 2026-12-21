"""Saves the watchlist sent by the chart page into docs/watchlist.json (env WL_LIST = JSON text)."""
import json
import os
import re
import subprocess


def main():
    items = json.loads(os.environ.get("WL_LIST") or "[]")
    out, seen = [], set()
    for it in items[:60]:
        sym = str(it.get("s", "")).upper().strip()
        if not re.fullmatch(r"[A-Z0-9&_.-]{1,20}", sym) or sym in seen:
            continue
        seen.add(sym)
        out.append({"sym": sym, "name": str(it.get("n") or sym)[:60]})
    os.makedirs("docs", exist_ok=True)
    with open("docs/watchlist.json", "w") as f:
        json.dump(out, f, indent=1, ensure_ascii=False)
    print(f"Watchlist now has {len(out)} stock(s)")

    def run(*cmd):
        subprocess.run(cmd, check=True, capture_output=True, text=True)

    run("git", "config", "user.name", "github-actions[bot]")
    run("git", "config", "user.email", "github-actions[bot]@users.noreply.github.com")
    run("git", "add", "docs/watchlist.json")
    if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode == 0:
        return
    run("git", "commit", "-m", "Update watchlist")
    run("git", "pull", "--rebase")
    run("git", "push")


if __name__ == "__main__":
    main()