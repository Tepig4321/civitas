"""Runs every state's data script (<State>Data.py) and then its build (build_all.py, which loads <State>Main.py), state by state.

    python run_all_states.py                   both steps for all 14 states
    python run_all_states.py --data-only       only the <State>Data.py scripts
    python run_all_states.py --main-only       only the build_all.py runs (the old behaviour)
    python run_all_states.py --force           the builds also redo the data of states that look up to date
    python run_all_states.py --redo-data       the Data scripts run even when their inputs are unchanged
    python run_all_states.py --everything      rebuild literally everything, in case something is stale: the Data scripts, the
                                               overlay memo and the other caches, the map data, the block layer and the presets
    python run_all_states.py georgia utah      only these states (combine with any flag above)

A Data script is skipped when nothing it reads has changed since its last successful run (its code, civitas_common.py, the state's
raw election files, the Census shape and block files) and its formatted output is still there; --redo-data or --everything runs it anyway.

A state whose Data script fails is not built (its build would use the old formatted data), but the other states
still run. The list at the end says what failed; the exit code is 1 if anything did.

What you see: every line the scripts print, prefixed with the state, the step and the time since that step began.
When a script prints nothing for HEARTBEAT seconds, a "still running" line says how long it has been quiet and
repeats its last line, so a slow step (a big download, a long geometry or block-layer pass) is told apart from a hang.
"""
import hashlib
import json
import os
import queue
import subprocess
import sys
import threading
import time

STATES = {"alaska": "Alaska", "arizona": "Arizona", "california": "California", "colorado": "Colorado", "florida": "Florida", "georgia": "Georgia",
          "idaho": "Idaho", "montana": "Montana", "nevada": "Nevada", "new_mexico": "NewMexico", "oregon": "Oregon", "south_carolina": "SouthCarolina",
          "south_dakota": "SouthDakota", "utah": "Utah", "washington": "Washington", "wyoming": "Wyoming"}   # keep in step with build_all.py
OWN_FLAGS = ("--data-only", "--main-only", "--redo-data", "--everything")
STATE_KEYS = {"alaska": "AK", "arizona": "AZ", "california": "CA", "colorado": "CO", "florida": "FL", "georgia": "GA", "idaho": "ID", "montana": "MT", "nevada": "NV", "new_mexico": "NM",
              "oregon": "OR", "south_carolina": "SC", "south_dakota": "SD", "utah": "UT", "washington": "WA", "wyoming": "WY"}   # the data/<KEY> folders; keep in step with build_all.py
HEARTBEAT = 30   # seconds of silence before a "still running" line


def clock(seconds):
    seconds = int(seconds)
    return "%d:%02d:%02d" % (seconds // 3600, seconds // 60 % 60, seconds % 60) if seconds >= 3600 else "%d:%02d" % (seconds // 60, seconds % 60)


def run_step(label, command, cwd, extra_env=None):
    """Runs one script, printing its output live with `label` and the step's elapsed time in front of each line. Returns the exit code."""
    env = dict(os.environ, PYTHONUNBUFFERED="1", **(extra_env or {}))   # so the script's own prints arrive as they happen, not in one lump at the end
    t0 = time.time()
    proc = subprocess.Popen(command, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", bufsize=1)
    lines = queue.Queue()

    def reader():
        for line in proc.stdout:
            lines.put(line.rstrip("\r\n"))
        lines.put(None)

    threading.Thread(target=reader, daemon=True).start()
    last_line, last_time, done = "", t0, False
    while not done:
        try:
            line = lines.get(timeout=HEARTBEAT)
        except queue.Empty:
            quiet = time.time() - last_time
            print("[%s %s] ... still running, no output for %s%s" % (label, clock(time.time() - t0), clock(quiet),
                  (" (last line: %s)" % last_line[:110]) if last_line else " (nothing printed yet)"), flush=True)
            continue
        if line is None:
            done = True
        elif line.strip():
            last_line, last_time = line, time.time()
            print("[%s %s] %s" % (label, clock(time.time() - t0), line), flush=True)
    return proc.wait()


def _display(name):
    """'SouthCarolina' -> 'South Carolina' (the folder names under Election Info and Demographic Info)."""
    out = ""
    for ch in STATES[name]:
        out += (" " + ch) if ch.isupper() and out else ch
    return out


def _stat_tree(root, only=None):
    items = []
    for folder, _, files in os.walk(root):
        for f in sorted(files):
            if only and not only(f):
                continue
            path = os.path.join(folder, f)
            try:
                st = os.stat(path)
            except OSError:
                continue
            items.append("%s|%d|%d" % (os.path.relpath(path, root), st.st_size, st.st_mtime_ns))
    return sorted(items)


def data_stamp(here, root, name):
    """Hash of everything a state's Data script reads: its code and the shared code, the state's raw election files, and the
    Census shape and block files (not the demographic CSVs the build downloads, which would make every build look like a change)."""
    h = hashlib.sha256()
    for fn in (STATES[name] + "Data.py", "civitas_common.py", "nevada_parties.py", "oregon_openelections_clean.py"):
        path = os.path.join(here, fn)
        if os.path.exists(path):
            with open(path, "rb") as f:
                h.update(f.read())
    disp = _display(name)
    h.update("\n".join(_stat_tree(os.path.join(root, "Election Info", "Raw Data", disp))).encode("utf-8"))
    h.update("\n".join(_stat_tree(os.path.join(root, "Demographic Info", disp),
                                  lambda f: f.startswith("tl_") or "block_vap" in f)).encode("utf-8"))
    return h.hexdigest()


def _stamp_path(root, name):
    return os.path.join(root, "data", ".cache", "run_stamps", name + ".data.json")


def data_is_current(here, root, name):
    out_dir = os.path.join(root, "Election Info", "Formatted Data", _display(name))
    if not (os.path.isdir(out_dir) and any(os.scandir(out_dir))):
        return False
    try:
        with open(_stamp_path(root, name), encoding="utf-8") as f:
            return json.load(f).get("stamp") == data_stamp(here, root, name)
    except (OSError, ValueError):
        return False


def save_data_stamp(here, root, name):
    os.makedirs(os.path.dirname(_stamp_path(root, name)), exist_ok=True)
    with open(_stamp_path(root, name), "w", encoding="utf-8") as f:
        json.dump({"stamp": data_stamp(here, root, name)}, f)


def wipe_for_everything(root, name):
    """--everything: forget every saved result of one state, so nothing is trusted: the data stamp, the per-state caches (dasymetric
    points, overlays, 2010 block groups), the block layer's state file (so every block is cut again) and the preset stamps."""
    key = STATE_KEYS[name]
    gone = 0
    paths = [_stamp_path(root, name)]
    cache = os.path.join(root, "data", ".cache")
    if os.path.isdir(cache):
        paths += [os.path.join(cache, f) for f in os.listdir(cache) if f.endswith("_%s.npz" % key)]
    for k in (key, key + "-BG"):
        paths.append(os.path.join(root, "data", k, "blocks", "build_state.json"))
        pre = os.path.join(root, "data", k, "presets")
        if os.path.isdir(pre):
            paths += [os.path.join(pre, f) for f in os.listdir(pre) if f.endswith(".stamp")]
    for p in paths:
        try:
            os.remove(p)
            gone += 1
        except OSError:
            pass
    print("-- %s: --everything cleared %d saved results" % (name, gone), flush=True)


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    args = sys.argv[1:]
    data_only, main_only = "--data-only" in args, "--main-only" in args
    if data_only and main_only:
        raise SystemExit("--data-only and --main-only cannot be combined")
    everything, redo_data = "--everything" in args, "--redo-data" in args or "--everything" in args
    build_flags = [a for a in args if a.startswith("--") and a not in OWN_FLAGS]   # e.g. --force: for build_all.py only
    if everything and "--force" not in build_flags:
        build_flags.append("--force")
    root = os.path.dirname(here)
    step_env = {"CIVITAS_REFRESH_OVERLAY_MEMO": "1"} if everything else {}   # recompute every overlay and overwrite its saved result
    chosen = [a.lower() for a in args if not a.startswith("--")] or list(STATES)
    unknown = [s for s in chosen if s not in STATES]
    if unknown:
        raise SystemExit("unknown state(s): %s (known: %s)" % (", ".join(unknown), ", ".join(STATES)))

    results = []   # (state, step, exit code or None when skipped, seconds)
    t_all = time.time()
    for n, name in enumerate(chosen, 1):
        header = "state %d of %d: %s" % (n, len(chosen), name)
        print("\n" + "=" * 70 + "\n%s   (%s elapsed so far)\n" % (header, clock(time.time() - t_all)) + "=" * 70, flush=True)
        data_ok = True
        if everything:
            wipe_for_everything(root, name)
        if not main_only and not redo_data and data_is_current(here, root, name):
            print("-- %s: %sData.py skipped, nothing it reads has changed since its last run (--redo-data runs it anyway)" % (name, STATES[name]), flush=True)
            results.append((name, "data", None, 0.0))
        elif not main_only:
            print("-- %s: running %sData.py (formats the raw election files)" % (name, STATES[name]), flush=True)
            t0 = time.time()
            code = run_step("%s data" % name, [sys.executable, "-u", os.path.join(here, STATES[name] + "Data.py")], here, step_env)
            results.append((name, "data", code, time.time() - t0))
            data_ok = code == 0
            if data_ok:
                save_data_stamp(here, root, name)
            print("-- %s: data script %s after %s" % (name, "finished" if data_ok else "FAILED (exit code %d)" % code, clock(time.time() - t0)), flush=True)
        if not data_only:
            if not data_ok:
                print("-- %s: build skipped because its data script failed" % name, flush=True)
                results.append((name, "build", None, 0.0))
                continue
            print("-- %s: running build_all.py (map data, cities, block layer, presets, page)" % name, flush=True)
            t0 = time.time()
            code = run_step("%s build" % name, [sys.executable, "-u", os.path.join(here, "build_all.py"), "--state=" + name] + build_flags, here, step_env)
            results.append((name, "build", code, time.time() - t0))
            print("-- %s: build %s after %s" % (name, "finished" if code == 0 else "FAILED (exit code %d)" % code, clock(time.time() - t0)), flush=True)
        print("-- progress: %d of %d states done, %s elapsed" % (n, len(chosen), clock(time.time() - t_all)), flush=True)

    print("\n" + "=" * 70 + "\nsummary (%s total)\n" % clock(time.time() - t_all) + "=" * 70)
    for name, step, code, secs in results:
        status = "skipped" if code is None else "ok" if code == 0 else "FAILED (exit code %d)" % code
        print("%-15s %-6s %-24s %s" % (name, step, status, clock(secs)))
    raise SystemExit(1 if any(code for _, _, code, _ in results) else 0)


if __name__ == "__main__":
    main()
