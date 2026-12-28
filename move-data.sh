#!/usr/bin/env bash
#
# Moves the server's stored files and database to a new folder, e.g. on an
# external drive:
#
#   ./move-data.sh /mnt/mydrive/async-data
#
# It stops the service, copies everything, checks every copied file against the
# original, points server-config.toml at the new folder and starts the service
# again. It also sets require_existing_data, so the server refuses to start
# (instead of starting empty) while the drive is missing.
#
# If anything fails, the server goes back to the old folder. Once the copy is
# checked and the config updated, only a server that can't start there undoes the
# move; a missed password or a closed window doesn't. The old files are only
# deleted at the very end, if you say so.
#
# Run it from the checkout the service runs from, as your normal login user (it
# calls sudo itself, only for the steps that need it).
#
set -euo pipefail

SERVICE_NAME="async-storage-bot.service"
UNIT_DEST="/etc/systemd/system/${SERVICE_NAME}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"

die() { printf 'error: %s\n' "$*" >&2; exit 1; }
say() { printf '%s\n' "$*"; }

confirm() {  # confirm "Question" Y|N — succeeds on yes
  local hint ans
  if [ "$2" = "Y" ]; then hint="Y/n"; else hint="y/N"; fi
  while true; do
    read -r -p "    $1 [$hint] " ans
    case "${ans:-$2}" in
      [Yy]*) return 0 ;;
      [Nn]*) return 1 ;;
    esac
    say "    Please answer y or n."
  done
}

human() { numfmt --to=iec-i --suffix=B "$1" 2>/dev/null || printf '%s bytes' "$1"; }

case "${1:-}" in
  -h|--help) sed -n '3,19s/^# \{0,1\}//p' "${BASH_SOURCE[0]}"; exit 0 ;;
esac
[ $# -le 1 ] || die "give one folder (in quotes if it has spaces): ./move-data.sh /mnt/mydrive/async-data"

[ -d "$SCRIPT_DIR/server" ] || die "can't find the 'server/' package next to this script."
[ "$(uname -s)" = "Linux" ] || die "this script is for the Linux server; elsewhere, move the data folder by hand."
[ -t 0 ] || die "this script asks questions — run it from a terminal."

# A relative folder means relative to where the user is, not to the checkout.
NEW="${1:-}"
if [ -z "$NEW" ]; then
  read -r -p "New folder for the stored files (e.g. /mnt/mydrive/async-data): " NEW
  # Typed at this prompt, the shell hasn't expanded it.
  # shellcheck disable=SC2088
  case "$NEW" in "~"|"~/"*) NEW="$HOME${NEW#\~}" ;; esac
fi
[ -n "$NEW" ] || die "no folder given."
NEW="$(readlink -m -- "$NEW")"
cd "$SCRIPT_DIR"

# --- What the service runs as, and from where --------------------------------
if [ -n "${SUDO_USER:-}" ] && [ "${SUDO_USER}" != "root" ]; then
  TARGET_USER="$SUDO_USER"
else
  TARGET_USER="$(id -un)"
fi
CONFIG="$SCRIPT_DIR/server-config.toml"
HAVE_SERVICE=0

# Every value of a "Key=" line in the unit, with the quoting and escaping
# install-service.sh writes undone (it quotes Environment= lines and doubles %).
unit_setting() {
  sed -n "s/^$1=//p" "$UNIT_DEST" \
    | sed -e 's/^"\(.*\)"$/\1/' -e 's/%%/%/g' -e 's/\\"/"/g' -e 's/\\\\/\\/g'
}
if [ -f "$UNIT_DEST" ] && command -v systemctl >/dev/null 2>&1; then
  HAVE_SERVICE=1
  wd="$(unit_setting WorkingDirectory | head -1)"
  if [ -n "$wd" ] && [ "$(readlink -m -- "$wd")" != "$SCRIPT_DIR" ]; then
    die "the service runs from another checkout. Run the move-data.sh in $wd instead."
  fi
  unit_user="$(unit_setting User | head -1)"
  TARGET_USER="${unit_user:-root}"
  unit_cfg="$(unit_setting Environment | sed -n 's/^STORAGE_SERVER_CONFIG=//p' | head -1)"
  CONFIG="$(readlink -m -- "${unit_cfg:-$CONFIG}")"
fi

# Run as the user the server runs as, so the copy is theirs to read and write.
as_user() {
  if [ "$(id -un)" = "$TARGET_USER" ]; then "$@"; else sudo -H -u "$TARGET_USER" "$@"; fi
}
as_root() {
  if [ "$(id -u)" -eq 0 ]; then "$@"; else sudo "$@"; fi
}

# sudo forgets the password during a long copy, and gives up if nobody answers
# its prompt in time. Wait here for as long as it takes, then let it ask. Fails
# only when nobody can answer any more (the window was closed).
wait_for_sudo() {
  [ "$(id -u)" -ne 0 ] || return 0
  # -v as well: sudoers may allow only some commands, and not "true".
  if sudo -n true 2>/dev/null || sudo -n -v 2>/dev/null; then return 0; fi
  while true; do
    read -r -p "    Your password is needed to continue. Press Enter when you're ready: " _ || return 1
    if sudo -v; then return 0; fi
    say "    That didn't work. Nothing is lost; try again."
  done
}

PYTHON="$SCRIPT_DIR/venv/bin/python"
[ -x "$PYTHON" ] || PYTHON="$(command -v python3 || true)"
[ -n "$PYTHON" ] && "$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 11))' \
  || die "Python 3.11+ not found."

as_user test -f "$CONFIG" || die "no config file at $CONFIG."

# An environment override beats the config file, so editing the file would do
# nothing. The running process also shows what came from an EnvironmentFile.
if [ "$HAVE_SERVICE" -eq 1 ]; then
  pid="$(systemctl show -p MainPID --value "$SERVICE_NAME" 2>/dev/null || true)"
  overrides="$(systemctl show -p Environment --value "$SERVICE_NAME" 2>/dev/null | tr ' ' '\n' || true)"
  if [ "${pid:-0}" -gt 0 ]; then
    overrides+=$'\n'"$(as_user cat "/proc/$pid/environ" 2>/dev/null | tr '\0' '\n' || true)"
  fi
  if grep -qE '^"?STORAGE_(DATA_DIR|REQUIRE_EXISTING_DATA)=.' <<<"$overrides"; then
    die "the service sets STORAGE_DATA_DIR or STORAGE_REQUIRE_EXISTING_DATA in its environment, which overrides $CONFIG. Remove that first."
  fi
fi

# --- Check the move before touching anything ----------------------------------
# Prints OLD, SIZE, FREE, COUNT, SAME_DISK and HEALTH_URL as shell assignments.
plan="$(as_user "$PYTHON" - "$CONFIG" "$SCRIPT_DIR" "$NEW" <<'PY'
import os, pathlib, shlex, stat, sys, tomllib

config, base, new = map(pathlib.Path, sys.argv[1:])
try:
    server = tomllib.loads(config.read_text(encoding="utf-8")).get("server") or {}
except (OSError, ValueError) as exc:
    sys.exit(f"error: can't read {config}: {exc}")
old = pathlib.Path(str(server.get("data_dir") or "./data")).expanduser()
old = (base / old).resolve()

if not os.path.isfile(old / "manifest.db"):
    sys.exit(f"error: no manifest.db in the current data folder {old}. Is its drive connected?")
if new == old:
    sys.exit(f"error: the files are already in {old}.")
if old in new.parents or new in old.parents:
    sys.exit("error: the new folder can't be inside the current one, or contain it.")
if not new.parent.is_dir():
    sys.exit(f"error: {new.parent} doesn't exist. Is the drive connected and mounted there?")
if os.path.lexists(new):
    if not new.is_dir():
        sys.exit(f"error: {new} is a file.")
    try:
        filled = any(new.iterdir())
    except OSError as exc:
        sys.exit(f"error: can't read {new}: {exc}")
    if filled:
        sys.exit(f"error: {new} isn't empty. Give a new folder, e.g. {new / 'async-data'}")
target = new if new.is_dir() else new.parent
if not os.access(target, os.W_OK | os.X_OK):
    import getpass
    sys.exit(f"error: the server's user ({getpass.getuser()}) can't write to {target}. "
             "Fix the drive's permissions or mount options first.")

size = count = 0
def fail(exc):
    raise exc
def check(path):
    global size, count
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        sys.exit(f"error: {path} is a link or special file, which this script doesn't move.")
    size += st.st_size
    count += 1
try:
    for name in ("manifest.db", "manifest.db-journal", "manifest.db-wal", "manifest.db-shm"):
        if os.path.lexists(old / name):
            check(old / name)
    storage = old / "storage"
    if storage.is_symlink():
        sys.exit(f"error: {storage} is a link, which this script doesn't move.")
    if storage.exists():
        for root, dirs, files in os.walk(storage, onerror=fail):
            for d in dirs:
                if os.path.islink(os.path.join(root, d)):
                    sys.exit(f"error: {os.path.join(root, d)} is a link, which this script doesn't move.")
            for f in files:
                check(os.path.join(root, f))
except OSError as exc:
    sys.exit(f"error: can't read the current files: {exc}")

vfs = os.statvfs(target)
dev = os.stat(target).st_dev
host = str(server.get("host") or "127.0.0.1")
host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
if ":" in host:
    host = f"[{host}]"
for key, value in {
    "OLD": old, "SIZE": size, "COUNT": count, "FREE": vfs.f_bavail * vfs.f_frsize,
    "SAME_DISK": int(dev in (os.stat("/").st_dev, os.stat(old).st_dev)),
    "HEALTH_URL": f"http://{host}:{server.get('port') or 8000}/health",
}.items():
    print(f"{key}={shlex.quote(str(value))}")
PY
)" || exit 1
OLD=""; SIZE=0; COUNT=0; FREE=0; SAME_DISK=0; HEALTH_URL=""
eval "$plan"

# Leave some room: small files take up more on a drive with large blocks.
[ "$FREE" -gt $((SIZE + SIZE / 20)) ] \
  || die "not enough space: the files need $(human "$SIZE") (plus a little), and $NEW has $(human "$FREE") free."

say "Move the stored files"
say "    from:     $OLD"
say "    to:       $NEW"
say "    size:     $(human "$SIZE") in $COUNT files ($(human "$FREE") free there)"
say "    config:   $CONFIG (old one saved as .bak)"
if [ "$SAME_DISK" -eq 1 ]; then
  say "    ! The new folder is on this machine's own disk (or the one the files are"
  say "      already on). If you meant an external drive, it isn't mounted there."
  confirm "Use this folder anyway?" N || { say "Stopped. Nothing was changed."; exit 0; }
fi
say "    The server is offline until the copy is done and checked. Come back then: it"
say "    may need your password again to start."
if [ -n "${SSH_CONNECTION:-}" ] && [ -z "${TMUX:-}${STY:-}" ]; then
  say "    ! You're connected over SSH: if the connection drops, the copy is cancelled."
  say "      To avoid that, answer n, run 'tmux', and start this again inside it."
fi
confirm "Go ahead?" Y || { say "Stopped. Nothing was changed."; exit 0; }

# --- Undo, for anything that stops the script part-way ------------------------
WAS_ACTIVE=0      # the service was running, so start it again
COPYING=0         # NEW holds an unfinished copy
SWITCHED=0        # the config points (or is being pointed) at NEW
COMMITTED=0       # copy checked and config updated: nothing left but to start
NEW_EXISTED=0; [ -d "$NEW" ] && NEW_EXISTED=1

# Delete only what this script copies, never anything else in the folder.
remove_data() {  # $1 = data folder
  as_user rm -rf -- "$1/storage" "$1/manifest.db" "$1/manifest.db-journal" \
    "$1/manifest.db-wal" "$1/manifest.db-shm"
}

# Reached through the EXIT trap.
# shellcheck disable=SC2329
undo() {
  local code=$?
  trap - EXIT
  trap '' INT TERM HUP
  [ "$code" -eq 0 ] && exit 0
  set +e
  echo >&2
  if [ "$COMMITTED" -eq 1 ]; then
    say "The files were moved to $NEW, and the config points there," >&2
    say "but the script stopped before it saw the server running. Start it with:" >&2
    say "    sudo systemctl start $SERVICE_NAME" >&2
    say "The old copy is still in $OLD. Check your files from a client before deleting it." >&2
    exit "$code"
  fi
  if [ "$SWITCHED" -eq 1 ]; then
    say "==> Going back to the old folder" >&2
    [ "$HAVE_SERVICE" -eq 1 ] && as_root systemctl stop "$SERVICE_NAME"
    as_user cp -p -- "$CONFIG.bak" "$CONFIG" \
      || say "    ! Couldn't restore $CONFIG: copy $CONFIG.bak over it by hand." >&2
    say "    The copy in $NEW was left there; delete it before trying again." >&2
  elif [ "$COPYING" -eq 1 ]; then
    say "==> Removing the unfinished copy" >&2
    remove_data "$NEW"
    [ "$NEW_EXISTED" -eq 1 ] || as_user rmdir -- "$NEW" 2>/dev/null
  fi
  if [ "$WAS_ACTIVE" -eq 1 ]; then
    say "==> Starting the server again" >&2
    # Everything is back in place, so this may be interrupted.
    trap 'echo >&2; not_moved stopped; exit "$code"' INT TERM HUP
    if ! { wait_for_sudo && as_root systemctl start "$SERVICE_NAME"; }; then
      not_moved stopped
      exit "$code"
    fi
  fi
  not_moved
  exit "$code"
}
not_moved() {  # $1 = "stopped" if the server couldn't be started again
  if [ "${1:-}" = "stopped" ]; then
    say "    ! The server is still stopped: sudo systemctl start $SERVICE_NAME" >&2
  fi
  say "The move did not happen. Your files are still in $OLD." >&2
}
trap undo EXIT
trap 'exit 130' INT
trap 'exit 143' TERM HUP

# --- Stop the server ----------------------------------------------------------
if [ "$HAVE_SERVICE" -eq 1 ]; then
  # "activating" too: a service that keeps failing is between two restarts.
  case "$(systemctl is-active "$SERVICE_NAME" 2>/dev/null || true)" in
    active|activating|reloading)
      say "==> Stopping $SERVICE_NAME"
      WAS_ACTIVE=1
      as_root systemctl stop "$SERVICE_NAME"
      ;;
  esac
fi
# A server started by hand would keep writing to the old folder.
as_user "$PYTHON" - "$OLD/manifest.db" <<'PY' || exit 1
import glob, os, sys
db = os.stat(sys.argv[1])
for fd in glob.glob("/proc/[0-9]*/fd/*"):
    try:
        st = os.stat(fd)
    except OSError:
        continue
    if (st.st_dev, st.st_ino) == (db.st_dev, db.st_ino):
        sys.exit(f"error: process {fd.split('/')[2]} is still using the database. "
                 "Stop the server (or whatever has it open), then try again.")
PY

# --- Copy and check -----------------------------------------------------------
say "==> Copying (this can take a while)"
# Checked again before COPYING is set: undo deletes the copy, which must never be
# files that turned up in NEW since (say, a drive mounted there meanwhile).
if as_user test -d "$NEW" && [ -n "$(as_user ls -A -- "$NEW")" ]; then
  die "$NEW isn't empty any more. Give a new folder, e.g. $NEW/async-data"
fi
COPYING=1
as_user "$PYTHON" - "$OLD" "$NEW" <<'PY' || exit 1
import contextlib, errno, hashlib, os, pathlib, sqlite3, sys, time

old, new = map(pathlib.Path, sys.argv[1:])
CHUNK = 4 * 1024 * 1024
hashes = {}          # relative path -> sha256 of the bytes read from the original
folders = []

def fail(exc):
    raise exc

def keep_attributes(src, dst):
    # FAT/exFAT drives can't hold permissions; the server doesn't need them.
    st = os.stat(src)
    with contextlib.suppress(OSError):
        os.chmod(dst, st.st_mode & 0o777)
    with contextlib.suppress(OSError):
        os.utime(dst, ns=(st.st_atime_ns, st.st_mtime_ns))

def copy(rel):
    digest = hashlib.sha256()
    # "x": on a drive that ignores case, a second name for the same file must
    # stop the move, not overwrite the first.
    opener = lambda p, flags: os.open(p, flags, 0o600)
    with open(old / rel, "rb") as src, open(new / rel, "xb", opener=opener) as dst:
        while chunk := src.read(CHUNK):
            digest.update(chunk)
            dst.write(chunk)
            progress(len(chunk))
    keep_attributes(old / rel, new / rel)
    hashes[rel] = digest.hexdigest()

done, total, shown = 0, 0, 0.0
def progress(n, final=False):
    global done, shown
    done += n
    if final or time.monotonic() - shown > 0.5:
        shown = time.monotonic()
        pct = 100 if not total else min(100, done * 100 // total)
        print(f"\r    {pct}% ({done / 1024**3:.2f} GiB)", end="\n" if final else "", flush=True)

try:
    new.mkdir(mode=0o700, exist_ok=True)
    if any(new.iterdir()):
        sys.exit(f"error: {new} isn't empty any more.")
    rels = [pathlib.Path(p.name) for p in sorted(old.glob("manifest.db*"))
            if p.name in ("manifest.db", "manifest.db-journal", "manifest.db-wal", "manifest.db-shm")]
    if (old / "storage").is_dir():
        for root, dirs, files in os.walk(old / "storage", onerror=fail):
            rel_root = pathlib.Path(root).relative_to(old)
            folders.append(rel_root)
            rels += [rel_root / f for f in files]
    total = sum(os.path.getsize(old / r) for r in rels)
    for rel in folders:
        (new / rel).mkdir()
    for rel in rels:
        copy(rel)
    for rel in reversed(folders):
        keep_attributes(old / rel, new / rel)
    progress(0, final=True)
    print("    Writing to the drive ...", flush=True)
    os.sync()

    print("==> Checking every copied file", flush=True)
    done = 0
    for rel, expected in hashes.items():
        digest = hashlib.sha256()
        with open(new / rel, "rb") as fh:
            os.fsync(fh.fileno())  # reports a write that failed after the copy
            # Drop the cached copy, so this reads what the drive really holds.
            with contextlib.suppress(OSError):
                os.posix_fadvise(fh.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            while chunk := fh.read(CHUNK):
                digest.update(chunk)
                progress(len(chunk))
        if digest.hexdigest() != expected:
            sys.exit(f"\nerror: {new / rel} doesn't match the original. The drive may be faulty.")
    progress(0, final=True)

    db = sqlite3.connect(new / "manifest.db")
    result = db.execute("PRAGMA integrity_check").fetchone()[0]
    db.close()
    if result != "ok":
        sys.exit(f"error: the database is damaged: {result}")
except FileExistsError as exc:
    sys.exit(f"\nerror: {exc.filename} already exists there. The drive ignores upper/lower case, "
             "and two of your files differ only by that: rename one and try again.")
except OSError as exc:
    hint = ""
    if exc.errno == errno.EFBIG:
        hint = " (a FAT32 drive can't hold files of 4 GiB or more: format it as ext4 or exFAT)"
    elif exc.errno == errno.EINVAL:
        hint = " (the drive's format may not allow that file name)"
    sys.exit(f"\nerror: {exc}{hint}")
except sqlite3.Error as exc:
    sys.exit(f"error: the copied database can't be read: {exc}")
except KeyboardInterrupt:
    sys.exit(130)
PY

# --- Point the config at the new folder ---------------------------------------
[ "$(id -un)" = "$TARGET_USER" ] || wait_for_sudo   # as_user goes through sudo then
say "==> Updating $CONFIG"
as_user cp -p -- "$CONFIG" "$CONFIG.bak"
# Set first: a config half-way through the switch is restored all the same.
SWITCHED=1
as_user "$PYTHON" - "$CONFIG" "$NEW" <<'PY' || exit 1
import json, os, pathlib, re, sys, tempfile, tomllib

path = pathlib.Path(sys.argv[1])
settings = {"data_dir": sys.argv[2], "require_existing_data": True}
text = path.read_bytes().decode("utf-8")
eol = "\r\n" if "\r\n" in text else "\n"
lines = text.splitlines(keepends=True)

# Only these two lines change; comments and everything else stay as they are.
header = next((i for i, l in enumerate(lines) if re.match(r"\s*\[\s*server\s*\]", l)), None)
if header is None:
    sys.exit(f"error: no [server] section in {path}")
if not lines[header].endswith("\n"):
    lines[header] += eol
end = next((i for i in range(header + 1, len(lines)) if re.match(r"\s*\[", lines[i])), len(lines))
insert_at = header + 1
for key, value in settings.items():
    # A JSON string or boolean is also a valid TOML one.
    line = f"{key} = {json.dumps(value, ensure_ascii=False)}{eol}"
    at = next((i for i in range(header + 1, end) if re.match(rf"\s*{key}\s*=", lines[i])), None)
    if at is None:
        at = insert_at
        lines.insert(at, line)
        end += 1
    else:
        lines[at] = line
    insert_at = at + 1  # a new require_existing_data goes right below data_dir
new_text = "".join(lines)

expected = tomllib.loads(text)
expected["server"].update(settings)
try:
    ok = tomllib.loads(new_text) == expected
except tomllib.TOMLDecodeError:
    ok = False
if not ok:
    sys.exit(f"error: couldn't edit {path} safely. Set data_dir in it by hand.")

fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name)  # mode 600: it holds the key
try:
    with os.fdopen(fd, "wb") as fh:
        fh.write(new_text.encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
except BaseException:
    os.unlink(tmp)
    raise
PY

COMMITTED=1

# --- Start and check ----------------------------------------------------------
if [ "$WAS_ACTIVE" -eq 0 ]; then
  trap - EXIT INT TERM HUP
  echo
  say "✓ Moved to $NEW. The server wasn't running, so it wasn't started."
  say "  Once it runs and your files are there, you can delete the old copy: $OLD"
  exit 0
fi

say "==> Starting $SERVICE_NAME"
wait_for_sudo
as_root systemctl start "$SERVICE_NAME"
healthy=0
for _ in $(seq 1 15); do
  if "$PYTHON" -c "import urllib.request, sys; urllib.request.urlopen(sys.argv[1], timeout=2)" "$HEALTH_URL" >/dev/null 2>&1; then
    healthy=1; break
  fi
  sleep 1
done
# A server that fails at every start counts as active for a moment each time
# systemd restarts it, so a restart since the start above means it failed too.
restarts="$(systemctl show -p NRestarts --value "$SERVICE_NAME" 2>/dev/null || true)"
if [ "$healthy" -eq 0 ] \
  && { [ "${restarts:-0}" -gt 0 ] || ! systemctl is-active --quiet "$SERVICE_NAME"; }; then
  say "✗ The server doesn't start with the new folder. Recent logs:" >&2
  as_root journalctl -u "$SERVICE_NAME" -n 20 --no-pager >&2 || true
  COMMITTED=0
  exit 1   # undo goes back to the old folder
fi
# From here on the server may be taking uploads into the new folder, so going
# back would lose them.
trap - EXIT INT TERM HUP

echo
if [ "$healthy" -eq 0 ]; then
  say "! The server is running from $NEW but didn't answer $HEALTH_URL yet."
  say "  Check it (journalctl -u $SERVICE_NAME) before deleting the old copy: $OLD"
  exit 1
fi
say "✓ The server is running from $NEW"
say "  It won't start while that folder is missing; it retries until the drive is back."
say "  Stop the service before unplugging the drive: sudo systemctl stop $SERVICE_NAME"
echo
say "The old copy is still in $OLD ($(human "$SIZE"))."
if confirm "Delete the old copy now? This can't be undone." N; then
  remove_data "$OLD"
  as_user rmdir -- "$OLD" 2>/dev/null || true   # only when nothing else is in it
  say "    Deleted."
else
  say "    Kept. Check your files from a client, then delete it when you like."
fi
