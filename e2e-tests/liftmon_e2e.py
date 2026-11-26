#!/usr/bin/env python3
"""liftmon's end-to-end smoke test (standard library only, no third-party deps).

Boots the real liftmon binary inside a pseudo-terminal and drives it through
the workout flows with scripted keystrokes, asserting on both the rendered
screen (replayed from the escape-code stream into a screen grid) and the rows
written to the on-disk database. This is the TUI-level sibling to the unit
tests in src/: it is where menu flow, rendering and cross-process persistence
actually get verified. Run `cargo build` first, then:

    python3 -I e2e-tests/liftmon_e2e.py

Success prints "ALL SCENARIOS PASSED" and exits 0. See e2e-tests/README.md.
"""

import os, pty, re, secrets, select, sqlite3, subprocess, threading, time, fcntl, termios, struct, sys
from datetime import date, datetime, timedelta, timezone

# The debug binary this drives, resolved from this file's own location so the
# harness runs from a checkout on any machine, not just this one.
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(REPO_ROOT, "target", "debug", "liftmon")
# Scratch space: the DB is disposable and rebuilt from scratch at every run.
# The file is named RANDOMLY per run, never a fixed path, so the suite cannot
# predictably target — and wipe — a database that isn't its own. If the
# randomly-chosen name already exists, that is the lockout: some other process
# is using a database at that path (or a crashed run left one), and the suite
# halts with an error instead of deleting it. The app is spawned with
# $LIFTMON_DB_PATH pointing at it (see App.__init__), so its writes always land
# in our scratch file — and the harness can run from any cwd, not just /tmp.
DB = f"/tmp/liftmon-e2e-{secrets.token_hex(8)}.sqlite"
if os.path.exists(DB):
    raise SystemExit(
        f"FAIL: refusing to run — a database already exists at {DB}\n"
        "      The e2e scratch DB is named randomly per run, so nothing in this run\n"
        "      created that file. It is either a leftover from a crashed e2e run\n"
        "      (safe to delete and re-run) or — the case this lockout exists for —\n"
        "      another process's real database at this path (leave it alone).\n"
        "      Investigate, clear the path, then re-run."
    )
os.chdir("/tmp")

# The newest schema version this build knows. seed_db stamps it, and the splash
# path asserts the startup splash reports it, so a schema migration both bumps
# the seed and flips the assertion in the same run.
SCHEMA_VERSION = 11

def seed_db(exercises=(("Bench press","flat barbell press"),("Squat","back squat")),
            refs=(), items=(), composition=(), logs=()):
    """Rebuild the on-disk DB to the exact current schema (delete rules
    included) — mirroring what the app's `upgrade()` produces: the shipped
    migrations' tables (through the weight-measurements table), with the 18
    default muscle groups seeded — with the given exercises and, optionally,
    their muscle-group references as
    (exercise name, muscle group name) pairs, the macros items as
    (name, macros) pairs (macros the six REAL columns in order), item
    compositions as (parent name, ((child name, quantity), ...)) pairs and
    macro logs as (date, ((item name, quantity, created_at), ...)) pairs."""
    if os.path.exists(DB): os.unlink(DB)
    con = sqlite3.connect(DB)
    con.execute("CREATE TABLE app_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    con.execute("CREATE TABLE exercises (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, description TEXT NOT NULL)")
    con.execute("CREATE TABLE sessions (id INTEGER PRIMARY KEY, created_at TEXT NOT NULL)")
    con.execute("""CREATE TABLE exercise_performances (
        id INTEGER PRIMARY KEY,
        session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        exercise_id INTEGER NOT NULL REFERENCES exercises(id) ON DELETE RESTRICT,
        created_at TEXT NOT NULL)""")
    con.execute("""CREATE TABLE sets (
        id INTEGER PRIMARY KEY,
        exercise_performance_id INTEGER NOT NULL REFERENCES exercise_performances(id) ON DELETE CASCADE,
        exercise_id INTEGER NOT NULL REFERENCES exercises(id) ON DELETE RESTRICT,
        created_at TEXT NOT NULL, weight_kg REAL NOT NULL, reps INTEGER NOT NULL,
        difficulty TEXT NOT NULL CHECK (difficulty IN ('easy','hard','failure')), epley_e1rm REAL NOT NULL DEFAULT 0)""")
    con.execute("CREATE INDEX idx_performances_session ON exercise_performances(session_id)")
    con.execute("CREATE INDEX idx_sets_performance ON sets(exercise_performance_id)")
    con.execute("""CREATE TABLE muscle_group (
        id INTEGER PRIMARY KEY,
        name TEXT NOT NULL UNIQUE,
        description TEXT NOT NULL)""")
    con.execute("""CREATE TABLE muscle_group_reference (
        exercise_id INTEGER NOT NULL REFERENCES exercises(id) ON DELETE CASCADE,
        muscle_group_id INTEGER NOT NULL REFERENCES muscle_group(id) ON DELETE RESTRICT,
        stimulus_type TEXT NOT NULL CHECK (stimulus_type IN ('low', 'medium', 'high')),
        PRIMARY KEY (exercise_id, muscle_group_id))""")
    con.execute("""CREATE TABLE items (
        id                    INTEGER PRIMARY KEY,
        name                  TEXT NOT NULL UNIQUE,
        unsaturated_fats      REAL NOT NULL DEFAULT 0.0,
        saturated_fats        REAL NOT NULL DEFAULT 0.0,
        complex_carbohydrates REAL NOT NULL DEFAULT 0.0,
        sugars                REAL NOT NULL DEFAULT 0.0,
        protein               REAL NOT NULL DEFAULT 0.0,
        calories              REAL NOT NULL DEFAULT 0.0)""")
    # The item-composition DAG (migration v8): an item composed of other items
    # with a quantity factor — plus its acyclicity trigger, mirroring the app's
    # schema, so the seed matches exactly what `upgrade()` produces.
    con.execute("""CREATE TABLE item_reference (
        parent_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
        child_id  INTEGER NOT NULL REFERENCES items(id) ON DELETE RESTRICT,
        quantity  REAL NOT NULL,
        PRIMARY KEY (parent_id, child_id))""")
    con.execute("""CREATE TRIGGER item_reference_no_cycles
        BEFORE INSERT ON item_reference
        BEGIN
            WITH RECURSIVE contains(x) AS (
                SELECT NEW.child_id
                UNION
                SELECT child_id FROM item_reference
                JOIN contains ON item_reference.parent_id = contains.x
            )
            SELECT RAISE(ABORT, 'item cannot contain itself, directly or indirectly')
            WHERE NEW.parent_id IN (SELECT x FROM contains);
        END;""")
    # Day-by-day macro logging (migration v9, plus v10's cheat flag): one log
    # per calendar date — carry `is_cheat`, the day's cheat marker added to the
    # v10 migration in place — holding
    # item-use rows — each with its own id (so the same item can be included
    # several times in one log) — recording the log, the item, its quantity
    # factor and the UTC created_at moment, mirroring the app's schema so the
    # seed matches exactly what `upgrade()` produces.
    con.execute("""CREATE TABLE macro_logs (
        id       INTEGER PRIMARY KEY,
        date     TEXT NOT NULL UNIQUE,
        is_cheat INTEGER NOT NULL DEFAULT 0)""")
    con.execute("""CREATE TABLE macro_log_inclusions (
        id           INTEGER PRIMARY KEY,
        macro_log_id INTEGER NOT NULL REFERENCES macro_logs(id) ON DELETE CASCADE,
        item_id      INTEGER NOT NULL REFERENCES items(id) ON DELETE RESTRICT,
        quantity     REAL NOT NULL,
        created_at   TEXT NOT NULL)""")
    con.execute("CREATE INDEX idx_inclusions_log ON macro_log_inclusions(macro_log_id)")
    # Free-text notes on a day's log (migration v10): several per log, each
    # with its own id, text and UTC created_at moment — mirroring the app's
    # schema so the seed matches exactly what `upgrade()` produces.
    con.execute("""CREATE TABLE macro_log_notes (
        id           INTEGER PRIMARY KEY,
        macro_log_id INTEGER NOT NULL REFERENCES macro_logs(id) ON DELETE CASCADE,
        note         TEXT NOT NULL,
        created_at   TEXT NOT NULL)""")
    con.execute("CREATE INDEX idx_notes_log ON macro_log_notes(macro_log_id)")
    # Body-weight measurements (migration v11): one row per weigh-in — its own
    # id, the calendar date it records, the UTC created_at moment and the
    # weight in kg, with an index on the date for the same-day lookups —
    # mirroring the app's schema so the seed matches exactly what `upgrade()`
    # produces.
    con.execute("""CREATE TABLE weight_measurements (
        id         INTEGER PRIMARY KEY,
        date       TEXT NOT NULL,
        created_at TEXT NOT NULL,
        weight_kg  REAL NOT NULL)""")
    con.execute("CREATE INDEX idx_weight_date ON weight_measurements(date)")
    for name, desc in exercises:
        con.execute("INSERT INTO exercises (name, description) VALUES (?, ?)", (name, desc))
    # Optional macros items — (name, macros) pairs, macros the six REAL columns
    # in order (unsaturated_fats, saturated_fats, complex_carbohydrates, sugars,
    # protein, calories); the default-0.0 rows the add-item form produces.
    for name, macros in items:
        con.execute(
            "INSERT INTO items (name, unsaturated_fats, saturated_fats, complex_carbohydrates,"
            " sugars, protein, calories) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (name, *macros))
    # Optional item compositions — (parent name, ((child name, quantity), ...))
    # — inserted after the items exist, resolving both names to ids and writing
    # the item_reference rows through the same no-cycles trigger the app inserts
    # through (the seed's DAG can never contain a cycle the schema would refuse):
    # the style of the `refs=` muscle-group seeding above.
    for parent, children in composition:
        parent_id = con.execute("SELECT id FROM items WHERE name = ?", (parent,)).fetchone()[0]
        for child, quantity in children:
            child_id = con.execute("SELECT id FROM items WHERE name = ?", (child,)).fetchone()[0]
            con.execute("INSERT INTO item_reference (parent_id, child_id, quantity) "
                        "VALUES (?, ?, ?)", (parent_id, child_id, quantity))
    # Optional macro logs — (date, ((item name, quantity, created_at), ...))
    # pairs — written the way the app writes a day's log: one macro_logs row
    # per date (its date UNIQUE), then one inclusion per item at its quantity
    # factor and created_at UTC moment (e.g. "2026-10-02 09:00:00+00:00", the
    # text rusqlite stores a DateTime<Utc> as).
    for date, inclusions in logs:
        con.execute("INSERT INTO macro_logs (date) VALUES (?)", (date,))
        log_id = con.execute("SELECT last_insert_rowid()").fetchone()[0]
        for item_name, quantity, created_at in inclusions:
            item_id = con.execute("SELECT id FROM items WHERE name = ?",
                                  (item_name,)).fetchone()[0]
            con.execute("INSERT INTO macro_log_inclusions"
                        " (macro_log_id, item_id, quantity, created_at) VALUES (?, ?, ?, ?)",
                        (log_id, item_id, quantity, created_at))
    # The 18 default groups, with the descriptions the app's seed const carries
    # (mirroring src/db/muscle_groups.rs' INITIAL_MUSCLE_GROUPS), so the info
    # screen renders a real description.
    for name, desc in (
        ("Pecs", "Chest muscles. Typically divided into upper, middle and lower pecs and trained using pushing/pressing movements."),
        ("Lats", "Large back muscles responsible for the triangular upper body look. Trained with downward pulling movements."),
        ("Traps", "Shoulder/neck muscles responsible for raising and lowering the shoulders. Trained with shrugging movements."),
        ("Spinal erectors", "Muscles which stabilise the spine. Trained by heavy hinge movements like deadlifts."),
        ("Front delts", "Forward shoulder muscles. Trained with forward and overhead pressing movements."),
        ("Side delts", "Side shoulder muscles. Often trained for the big shoulder look using lateral raises."),
        ("Rear delts", "Rear shoulder muscles. Trained using high pulling movements like face-pulls."),
        ("Biceps", "Front upper arm muscles. Comprised of the biceps themselves and also the radialis. Trained using curling movements."),
        ("Triceps", "Rear upper arm muscles. Trained using arm 'uncurling' motions in various positions."),
        ("Forearms", "Gripping/wrist flexing muscles. Trained though gripping exercises and wrist curls."),
        ("Quads", "Muscles of the front thigh. Trained using leg straightening movements."),
        ("Hamstrings", "Muscles of the rear thigh. Trained using leg extension movements."),
        ("Glutes", "Muscles of the ass. Trained using leg straightening and hip extension movements."),
        ("Calves", "Muscles of the rear lower leg. Trained using movements that extend the foot by flexing the ankle."),
        ("Abs", "Muscles of the lower torso. Trained using crunching movements that curve the spine forward."),
        ("Obliques", "Muscles at the side of the torso. Trained with movements that twist the torso."),
        ("Hip adductors", "Muscles of the inside leg and groin. Trained using movements that squeeze the legs together."),
        ("Hip abductors", "Muscles on the outside of the pelvis. Trained using movements that push the legs apart."),
    ):
        con.execute("INSERT INTO muscle_group (name, description) VALUES (?, ?)", (name, desc))
    # Optional muscle-group references — how the session's by-group exercise
    # picker finds an exercise under a group. Each becomes a "high" link.
    for exercise, group in refs:
        con.execute(
            "INSERT INTO muscle_group_reference (exercise_id, muscle_group_id, stimulus_type) "
            "SELECT e.id, g.id, 'high' FROM exercises e, muscle_group g "
            "WHERE e.name = ? AND g.name = ?", (exercise, group))
    con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}"); con.commit(); con.close()

def stored_local_date(s):
    """Parse a stored created_at text (fmt '%F %T%.f%:z', e.g.
    '2026-10-20 09:15:00+00:00', fractional seconds only when non-zero) and
    return its calendar date in the local timezone."""
    s = re.sub(r"\.\d+", "", s)   # drop sub-second digits; fromisoformat caps at 6
    return datetime.fromisoformat(s.replace(" ", "T")).astimezone().date()

# Pacing for the scripted keystrokes. This is a smoke suite, not a benchmark of
# the app's speed, so the delays are tuned to be generous-but-not-wasteful: the
# app processes queued input strictly in order, and every `check()` polls the
# replayed screen for up to 3s, so a short key delay just makes `check()` wait
# out a lagging redraw under load instead of paying a fixed 0.6s per keystroke
# up front.
SPAWN_SETTLE = 0.15   # let the first frame render after spawn (the first check polls anyway)
KEY_DELAY     = 0.02   # gap after writing each keystroke batch, before the next send/check
CHECK_POLL    = 0.05   # how often `check()` re-reads the screen while it waits

class App:
    W = 60
    def __init__(self):
        master, slave = pty.openpty()
        self.master = master
        # Size the pty on the SLAVE before the app spawns: the app asks the
        # terminal its size while it starts up, and an unsized pty can race to
        # report 0x0 (or inherit stale LINES/COLUMNS), making the app draw at
        # the wrong dimensions. Setting it here first, then again on the master
        # after spawn, closes that race.
        winsz = struct.pack("HHHH", 24, self.W, 0, 0)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, winsz)
        # LINES/COLUMNS from the parent shell would override the pty size if a
        # size query ever fails, so drop them and force the exact terminal we
        # set up.
        env = {k: v for k, v in os.environ.items() if k not in ("LINES", "COLUMNS")}
        env["TERM"] = "xterm-256color"
        # The app refuses to start without LIFTMON_DB_PATH; point it straight
        # at our scratch file so the app and the harness inspect the same DB.
        env["LIFTMON_DB_PATH"] = DB
        # Spawn in a fresh session with NO controlling terminal so the app's
        # size queries read the pty we sized: crossterm opens /dev/tty first
        # and only falls back to stdout when that fails, so an inherited
        # controlling terminal (the shell that launched the harness) would make
        # the app draw at the user's real terminal size instead of our 24x60.
        self.proc = subprocess.Popen([BIN], stdin=slave, stdout=slave, stderr=slave,
                                     cwd="/tmp", env=env, start_new_session=True)
        os.close(slave)
        fcntl.ioctl(master, termios.TIOCSWINSZ, winsz)
        self.raw = bytearray(); self.stop = threading.Event()
        threading.Thread(target=self._reader, daemon=True).start()
        time.sleep(SPAWN_SETTLE)
    def _reader(self):
        while not self.stop.is_set():
            try:
                r,_,_ = select.select([self.master], [], [], 0.05)
                if r:
                    d = os.read(self.master, 65536)
                    if not d: break
                    self.raw.extend(d)
            except OSError: break
    def send(self, s, delay=KEY_DELAY):
        os.write(self.master, s.encode()); time.sleep(delay)
    def grid(self):
        stream = bytes(self.raw).decode("utf-8","replace")
        # Generous replay buffer: the app is told 24x60, but if it ever
        # misreads its size (see __init__) it draws wider/taller, and a fixed
        # 24x60 buffer would both clip real content and let a cursor move past
        # the edge crash the replay (IndexError). Clamp every coordinate so the
        # reconstruction is total, and search the whole buffer.
        cols, rows = 160, 80
        g = [[" "]*cols for _ in range(rows)]
        r = c = 0
        i = 0
        n = len(stream)
        while i < n:
            ch = stream[i]
            if ch == "\x1b" and i+1 < n and stream[i+1] == "[":
                m = re.match(r"\x1b\[([0-9;?=<>]*)([A-Za-z])", stream[i:])
                if m:
                    params, cmd = m.group(1), m.group(2)
                    if not any(x in params for x in "?=<>"):
                        ps = [int(p) if p else 1 for p in params.split(";")] if params else [1]
                        if cmd == "H":                         # absolute home
                            r = max(0, min(ps[0]-1, rows-1))
                            c = max(0, min(ps[1]-1, cols-1)) if len(ps) >= 2 else 0
                        elif cmd == "B": r = min(r+ps[0], rows-1)
                        elif cmd == "D": c = max(c-ps[0], 0)
                        elif cmd == "C": c = min(c+ps[0], cols-1)
                        elif cmd == "K":
                            for x in range(c, cols): g[r][x] = " "
                        elif cmd == "J":
                            for y in range(r, rows):
                                for x in (range(c, cols) if y == r else range(cols)): g[y][x] = " "
                    i += m.end(); continue
            if ch == "\b": c = max(c-1, 0); g[r][c] = " "
            elif ch == "\r": c = 0
            elif ch == "\n": r = min(r+1, rows-1)
            else: g[r][c] = ch; c += 1; c %= cols
            i += 1
        return ["".join(row).rstrip() for row in g]
    def snapshot(self):
        print("  ── current screen ──")
        for row in self.grid():
            if row.strip(): print("   ", row)
    def check(self, label, *needles, timeout=3.0):
        # One snapshot can race a redraw: ratatui paints through the pty
        # asynchronously, so under load a freshly printed line can take longer
        # than the send() delay to land. Poll for up to `timeout` seconds — the
        # needles name lines that stay on screen, so a late appearance is still
        # a valid pass — and fail with a screen dump only if they never appear.
        deadline = time.time() + timeout
        while True:
            grid = self.grid()
            missing = [n for n in needles if not any(n in row for row in grid)]
            if not missing:
                break
            if time.time() >= deadline:
                print(f"FAIL {label}: missing {missing}")
                self.diagnose(missing)
                self.snapshot()
                self.close(); sys.exit(1)
            time.sleep(CHECK_POLL)
        print(f"ok   {label}")

    def diagnose(self, missing):
        # Was the expected text written to the pty at all? If yes, the failure
        # is in the grid replay or the assertion; if no, the app never produced
        # it (environment-dependent rendering, or it took another path).
        stream = bytes(self.raw).decode("utf-8", "replace")
        for n in missing:
            print(f"  missing text in raw pty stream: {n in stream}")
        print("  raw pty tail (repr):", repr(stream[-400:]))
        # The app inherits this process's environment; a stray var can change
        # what it draws (locale, size, color), so record the likeliest ones.
        for k in ("TERM", "LANG", "LC_ALL", "LC_CTYPE", "COLUMNS", "LINES", "CI", "TERM_PROGRAM"):
            print(f"  env {k}={os.environ.get(k)!r}")
    def close(self):
        self.stop.set(); self.proc.terminate()
        try: self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired: self.proc.kill()
        try: os.close(self.master)
        except OSError: pass

def db():
    con = sqlite3.connect(DB)
    out = {}
    out["sessions"] = con.execute("SELECT id, created_at FROM sessions ORDER BY id").fetchall()
    out["performances"] = con.execute("""SELECT id, session_id, exercise_id, created_at
                                         FROM exercise_performances ORDER BY id""").fetchall()
    out["sets"] = con.execute("""SELECT id, exercise_performance_id, exercise_id, created_at,
                                 weight_kg, reps, difficulty, epley_e1rm
                                 FROM sets ORDER BY id""").fetchall()
    out["exercises"] = con.execute("SELECT id, name FROM exercises ORDER BY id").fetchall()
    con.close(); return out

def end_path():
    print("=== EXIT PATH: pick, two sets, submenu -> exercises by muscle group, second exercise, exit session ===")
    seed_db(refs=(("Bench press", "Abs"), ("Squat", "Abs")))
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Exit")
    app.send("\x1b[B\r")                                    # -> Sessions
    app.check("session menu", "═[Sessions]", "new session", "back")
    app.send("\x1b[B\r")                                          # new session
    app.check("new session lands on its options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]",
              "begin", "summary", "back")
    app.send("\r")                                          # begin (index 0)
    app.check("submenu", "═[Select exercise]", "all exercises", "exercises by muscle group")
    app.send("\r")                                          # all exercises (index 0)
    app.check("exercise picker", "Select exercise", "type to filter", " Bench press", " Squat")
    app.send("\r")                                          # pick Bench press
    app.check("moved to next exercise logged", "Moved to next exercise 'Bench press'")
    app.check("fresh exercise has no PR yet", "No PR yet")
    app.check("weight prompt", "═[Bench press · Weight (kg)]", "e.g. 100")
    app.send("100\r")
    app.check("reps prompt", "═[Bench press · Reps]", "e.g. 5")
    app.send("5\r")
    app.check("difficulty prompt", "How tough was that?", "· How tough was that?", "could have done more", "pretty tough", "failure")
    app.send("\x1b[B\x1b[B\r")                              # difficulty: failure
    app.check("confirm set 1", "100kg x 5 (failure) - Add to session?", "Yes", "No")
    app.send("\r")                                          # Yes: commit the set
    app.check("performance menu", "next set", "next exercise", "show exercise info", "exit session")
    # "show exercise info" re-frames the current exercise as a section — the
    # same info the per-exercise screen shows (description, muscle groups,
    # personal records) — and re-asks the menu: read-only, so nothing advances
    # and the highlight stays on the option just picked.
    app.send("\x1b[B\x1b[B\r")                              # show exercise info (index 2)
    app.check("exercise info framed in the session", "Bench press:", "flat barbell press",
              "Muscle groups:", " Abs · high", "Personal records:", "100 kg × 5 · set on")
    app.check("info leaves the performance menu up", "next set", "next exercise", "show exercise info", "exit session")
    app.send("\x1b[A\x1b[A\r")                              # next set: back up to index 0 (info stays highlighted)
    app.check("weight prompt (2nd set)", "═[Bench press · Weight (kg)]", "> 100")
    app.send("\x7f" * 3 + "102.5\r")                        # clear the prefilled 100, then the new weight
    app.send("4\r")                                         # reps
    app.send("\x1b[B\r")                                    # difficulty: pretty tough -> hard
    app.check("confirm set 2", "102.5kg x 4 (hard) - Add to session?", "Yes", "No")
    app.send("\r")                                          # Yes: commit the set
    app.check("performance menu (again)", "next set", "next exercise", "show exercise info", "exit session")
    app.send("\x1b[B\r")                                    # next exercise (index 1)
    app.check("submenu (2nd)", "═[Select exercise]", "all exercises", "exercises by muscle group")
    app.send("\x1b[B\r")                                    # exercises by muscle group (index 1)
    app.check("muscle group picker", "Select muscle group", "type to filter",
              " Abs (2 exercises)", "Esc back")
    app.send("\r")                                          # Abs (index 0)
    app.check("exercise picker (2nd)", "Select exercise · Abs", "type to filter", " Bench press", " Squat")
    app.send("\x1b[B\r")                                    # pick Squat
    app.check("moved to Squat logged", "Moved to next exercise 'Squat'")
    app.check("weight prompt (squat)", "═[Squat · Weight (kg)]")
    app.send("60\r")
    app.send("10\r")                                        # reps
    app.send("\x1b[B\x1b[B\r")                              # difficulty: failure
    app.check("confirm squat set", "60kg x 10 (failure) - Add to session?", "Yes", "No")
    app.send("\r")                                          # Yes: commit the set
    app.check("performance menu (squat)", "next set", "next exercise", "show exercise info", "exit session")
    app.send("\x1b[B\x1b[B\x1b[B\r")                                    # exit session (next-exercise stays highlighted; three down)
    app.check("back at the session's options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]",
              "resume", "summary", "back")
    app.send("\x1b")                                        # Esc on options = back to the session list
    app.check("back at the session list", "═[Select session]", "type to filter", "Esc back")
    app.send("\x1b")                                        # Esc on the list = back to the session menu
    app.check("back at session menu", "═[Sessions]", "new session", "back")
    app.close()

    d = db()
    print(f"  sessions     = {d['sessions']}")
    print(f"  performances = {d['performances']}")
    print(f"  sets         = {d['sets']}")
    (sid, created_at), = d["sessions"]
    if stored_local_date(created_at) != date.today():
        raise SystemExit(f"FAIL: session should start today, got {created_at}")
    if len(d["performances"]) != 2: raise SystemExit(f"FAIL: expected 2 performances, got {len(d['performances'])}")
    if len(d["sets"]) != 3: raise SystemExit(f"FAIL: expected 3 sets, got {len(d['sets'])}")
    got = [(s[4], s[5], s[6]) for s in d["sets"]]
    want = [(100.0, 5, "failure"), (102.5, 4, "hard"), (60.0, 10, "failure")]
    if got != want: raise SystemExit(f"FAIL: set rows {got} != {want}")
    print("ok   exit path wrote one session + 2 performances + 3 sets with correct values")
    print()

def leave_path():
    print("=== LEAVE PATH: escape back through the submenu mid-session leaves the session intact ===")
    seed_db()
    app = App()
    app.send("\x1b[B\r")                                    # -> Sessions
    app.send("\x1b[B\r")                                          # new session
    app.check("new session options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]", "begin", "back")
    app.send("\r")                                          # begin (index 0)
    app.check("submenu", "═[Select exercise]", "all exercises", "exercises by muscle group")
    app.send("\r")                                          # all exercises (index 0)
    app.check("exercise picker", "Select exercise", " Bench press", " Squat")
    app.send("\r")                                          # pick Bench press
    app.send("100\r")                                       # weight
    app.send("5\r")                                         # reps
    app.send("\x1b[B\x1b[B\r")                              # difficulty: failure
    app.check("confirm set", "100kg x 5 (failure) - Add to session?", "Yes", "No")
    app.send("\r")                                          # Yes: commit the set
    app.check("performance menu", "next set", "next exercise", "show exercise info", "exit session")
    app.send("\x1b[B\r")                                    # next exercise (index 1)
    app.check("submenu (2nd)", "═[Select exercise]", "all exercises", "exercises by muscle group")
    app.send("\r")                                          # all exercises (index 0)
    app.check("exercise picker (2nd)", "Select exercise", " Bench press", " Squat")
    app.send("\x1b")                                        # escape the all picker: back to the submenu
    app.check("submenu again", "═[Select exercise]", "all exercises", "exercises by muscle group")
    app.send("\x1b")                                        # escape the submenu: back to the performance menu
    app.check("back on the performance menu (next exercise still highlighted)",
              "═[Bench press]", "next set", "next exercise", "show exercise info", "exit session")
    app.send("\x1b[B\x1b[B\x1b[B\r")                        # exit session (index 4: three down from next exercise)
    app.check("back at the session's options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]",
              "resume", "summary", "back")
    app.send("\x1b")                                        # Esc on options = back to the session list
    app.check("back at the session list", "═[Select session]", "type to filter", "Esc back")
    app.send("\x1b")                                        # Esc on the list = back to the session menu
    app.check("back at session menu", "═[Sessions]", "new session", "back")
    app.close()

    d = db()
    print(f"  sessions     = {d['sessions']}")
    (sid, created_at), = d["sessions"]
    if len(d["performances"]) != 1: raise SystemExit(f"FAIL: expected 1 performance, got {len(d['performances'])}")
    if len(d["sets"]) != 1: raise SystemExit(f"FAIL: expected 1 set, got {len(d['sets'])}")
    print("ok   one session with its performance and set intact")
    print()

def empty_path():
    print("=== EMPTY PATH: no exercises, new session lands on its options (no failed picker) ===")
    seed_db(exercises=())
    app = App()
    app.send("\x1b[B\r")                                    # -> Sessions
    app.send("\x1b[B\r")                                          # new session
    # The user is dropped on the new session's options screen, not into an
    # exercise picker that would immediately fail with no exercises.
    app.check("new session lands on its options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]",
              "begin", "summary", "back")
    app.send("\r")                                          # begin (index 0)
    app.check("hint + back at the session's options", "No exercises yet — add one first",
              "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]", "begin", "summary", "back")
    app.send("\x1b")                                        # Esc on options = back to the session list
    app.check("back at the session list", "═[Select session]", "type to filter", "Esc back")
    app.send("\x1b")                                        # Esc on the list = back to the session menu
    app.check("back at session menu", "═[Sessions]", "new session", "back")
    app.close()
    d = db()
    print(f"  sessions     = {d['sessions']}")
    # One empty session row, created and stamped when "new session" was chosen
    # — visible from its options screen (a deliberate start), not a surprise.
    if len(d["sessions"]) != 1: raise SystemExit(f"FAIL: expected 1 empty session, got {len(d['sessions'])}")
    if stored_local_date(d["sessions"][0][1]) != date.today():
        raise SystemExit("FAIL: the new session must be stamped today")
    if d["performances"] or d["sets"]:
        raise SystemExit("FAIL: no performances or sets may exist with no exercises")
    print("ok   new session lands on its options; the empty row is stamped now and resumable")
    print()

def resume_path():
    print("=== RESUME PATH: leave a session, resume it (within 6h -> no confirm) in a fresh app instance ===")
    seed_db()
    # App #1: Bench press (100/5/Yes), next exercise -> Squat (60/10/Yes),
    # next exercise -> escape the submenu (back to the performance menu),
    # then exit the session, leaving one session with two performances.
    app = App()
    app.send("\x1b[B\r")                                    # -> Sessions
    app.send("\x1b[B\r")                                          # new session
    app.check("new session options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]", "begin", "back")
    app.send("\r")                                          # begin (index 0)
    app.check("submenu", "═[Select exercise]", "all exercises", "exercises by muscle group")
    app.send("\r")                                          # all exercises (index 0)
    app.check("exercise picker", "Select exercise", " Bench press", " Squat")
    app.send("\r")                                          # pick Bench press
    app.send("100\r")                                       # weight
    app.send("5\r")                                         # reps
    app.send("\x1b[B\x1b[B\r")                              # difficulty: failure
    app.check("confirm bench set", "100kg x 5 (failure) - Add to session?", "Yes", "No")
    app.send("\r")                                          # Yes: commit the set
    app.check("performance menu (bench)", "next set", "next exercise", "show exercise info", "exit session")
    app.send("\x1b[B\r")                                    # next exercise (index 1)
    app.check("submenu (2nd)", "═[Select exercise]", "all exercises", "exercises by muscle group")
    app.send("\r")                                          # all exercises (index 0)
    app.check("exercise picker (2nd)", "Select exercise", " Bench press", " Squat")
    app.send("\x1b[B\r")                                    # pick Squat
    app.send("60\r")                                        # weight
    app.send("10\r")                                        # reps
    app.send("\x1b[B\x1b[B\r")                              # difficulty: failure
    app.check("confirm squat set", "60kg x 10 (failure) - Add to session?", "Yes", "No")
    app.send("\r")                                          # Yes: commit the set
    app.check("performance menu (squat)", "next set", "next exercise", "show exercise info", "exit session")
    app.send("\r")                                          # next exercise (still highlighted: stays in place)
    app.check("submenu (3rd)", "═[Select exercise]", "all exercises", "exercises by muscle group")
    app.send("\x1b")                                        # escape the submenu: back to the performance menu
    app.check("performance menu after submenu Esc", "═[Squat]", "next set", "next exercise",
              "show exercise info", "exit session")
    app.send("\x1b[B\x1b[B\x1b[B\r")                        # exit session (three down from next exercise)
    app.check("back at the session's options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]",
              "resume", "summary", "back")
    app.send("\x1b")                                        # Esc on options = back to the session list
    app.check("back at the session list", "═[Select session]", "type to filter", "Esc back")
    app.send("\x1b")                                        # Esc on the list = back to the session menu
    app.check("back at session menu", "═[Sessions]", "show sessions", "back")
    app.close()

    d = db()
    print(f"  after leave-open: sessions = {d['sessions']}")
    print(f"                   performances = {d['performances']}")
    print(f"                   sets = {d['sets']}")
    (sid, created_at), = d["sessions"]
    if len(d["performances"]) != 2: raise SystemExit(f"FAIL: expected 2 performances, got {len(d['performances'])}")
    squat_perf = d["performances"][1][0]                    # second = Squat, insertion order
    if len(d["sets"]) != 2: raise SystemExit(f"FAIL: expected 2 sets, got {len(d['sets'])}")

    # App #2: same DB, show sessions and resume it. It was last exercised just
    # now (well within 6 hours), so no confirmation prompt — it must land
    # straight on the performance menu for the LAST exercise (Squat), not
    # Bench press.
    app = App()
    app.send("\x1b[B\r")                                    # -> Sessions
    app.send("\r")                                    # show sessions
    app.send("\r")                                          # pick the only session
    # The session started today; anchor the options title check on that date.
    app.check("session options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]",
              "resume", "summary", "back")
    app.send("\x1b[B\r")                                    # summary (index 1)
    # Read-only: the summary prints the session into the history area and
    # leaves the options menu up.
    app.check("session summary", "Freeform session on " + date.today().strftime("%Y/%m/%d"),
              "Bench press", "100 kg × 5 · failure", "Squat", "60 kg × 10 · failure")
    app.check("summary leaves the options menu up", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]",
              "resume", "summary", "back")
    app.send("\x1b[A\r")                                    # resume: up to it (summary stays highlighted)
    app.check("resumed on last exercise's menu (no confirm)",
              "Resumed freeform session from " + date.today().strftime("%Y/%m/%d"),
              "Current exercise 'Squat'",
              "═[Squat]", "next set", "next exercise", "show exercise info", "exit session")
    # The resumed exercise's current PR rides under the "Current exercise" line.
    app.check("current PR logged on resume", "Current PR: 60 kg × 10 · set on " + date.today().strftime("%Y/%m/%d"))
    app.send("\r")                                          # next set
    app.check("weight prompt (resumed)", "═[Squat · Weight (kg)]", "> 60")
    app.send("\x7f" * 2 + "70\r")                           # clear the prefilled 60, then the new weight
    app.send("8\r")                                         # reps
    app.send("\x1b[B\x1b[B\r")                              # difficulty: failure
    app.check("confirm resumed set", "70kg x 8 (failure) - Add to session?", "Yes", "No")
    app.send("\r")                                          # Yes: commit the set
    app.check("performance menu (resumed)", "next set", "next exercise", "show exercise info", "exit session")
    app.send("\x1b[B\x1b[B\x1b[B\x1b[B\r")                              # exit session (index 4)
    # Exiting a resumed workout returns to that session's options screen, not
    # the root session menu.
    app.check("back at the session's options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]",
              "resume", "summary", "back")
    app.send("\x1b")                                        # Esc on options = back to the session list
    app.check("back at the session list", "═[Select session]", "type to filter", "Esc back")
    app.send("\x1b")                                        # Esc on the list = back to the session menu
    app.check("back at session menu", "═[Sessions]")
    app.close()

    d = db()
    print(f"  after resume: sessions = {d['sessions']}")
    print(f"                performances = {d['performances']}")
    print(f"                sets = {d['sets']}")
    (id2, created_at2), = d["sessions"]
    if id2 != sid: raise SystemExit("FAIL: resume created a NEW session instead of continuing")
    if len(d["performances"]) != 2: raise SystemExit(f"FAIL: resume should not add performances, got {len(d['performances'])}")
    if len(d["sets"]) != 3: raise SystemExit(f"FAIL: expected 3 sets after resume, got {len(d['sets'])}")
    third = d["sets"][2]
    if third[1] != squat_perf: raise SystemExit(f"FAIL: third set attached to {third[1]}, expected squat performance {squat_perf}")
    if (third[4], third[5], third[6]) != (70.0, 8, "failure"): raise SystemExit(f"FAIL: third set values {third[4:]}")
    print("ok   resume continued the same session at the LAST exercise (no confirm within 6h), then exited it")
    print()

def stale_confirm_path():
    print("=== STALE CONFIRM PATH: a session idle >6h asks before resuming; No stays, Yes resumes it ===")
    seed_db()
    con = sqlite3.connect(DB)
    # The session was created four days and a bit ago, then worked a couple of
    # days later: the picker label reads how long since *creation* ("4 days
    # ago") while the 6-hour resume confirm still anchors on the last set (2
    # days ago). Both are deterministic no matter what time of day the test
    # runs.
    created_at = datetime.now(timezone.utc) - timedelta(days=4, hours=1)
    created_text = created_at.strftime("%Y-%m-%d %H:%M:%S+00:00")
    created_label = created_at.astimezone().date().strftime("%Y/%m/%d")   # the UI writes 2026/10/19
    last_set_at = datetime.now(timezone.utc) - timedelta(days=2, hours=1)
    last_set_text = last_set_at.strftime("%Y-%m-%d %H:%M:%S+00:00")
    last_set_label = last_set_at.astimezone().date().strftime("%Y/%m/%d")  # the PR line's record date
    con.execute("INSERT INTO sessions (created_at) VALUES (?)", (created_text,))
    con.execute("INSERT INTO exercise_performances (session_id, exercise_id, created_at) VALUES (1, 1, ?)", (last_set_text,))
    con.execute("INSERT INTO sets (exercise_performance_id, exercise_id, created_at, weight_kg, reps, difficulty, epley_e1rm) VALUES (1, 1, ?, 100.0, 5, 'failure', ?)", (last_set_text, 100.0 * (1 + 5 / 30.0)))
    con.commit(); con.close()

    app = App()
    app.send("\x1b[B\r")                                    # -> Sessions
    app.send("\r")                                    # show sessions
    app.check("session picker labels by creation, not last set", "Select session", "4 days ago")
    app.send("\r")                                          # pick it
    # The options title is the session's start (creation) date, four days back.
    app.check("session options", "═[" + created_label + " · freeform session]", "resume", "summary", "back")
    app.send("\r")                                          # resume (index 0) -> confirm
    app.check("stale confirm prompt", "That session's last activity was over 6 hours ago.",
              "Resume session from " + created_label + "?", "Yes", "No")
    app.send("\r")                                          # No is the default: stays on the options
    app.check("No stays on session options", "═[" + created_label + " · freeform session]", "resume", "summary", "back")
    app.send("\r")                                          # resume again
    app.check("stale confirm prompt (again)", "Yes", "No")
    app.send("\x1b[A\r")                                    # No is the default; Yes: up to it -> resume
    # The resume lines use the session's start (creation) date, not today's.
    app.check("resumed at its exercise",
              "Resumed freeform session from " + created_label,
              "Current exercise 'Bench press'",
              "═[Bench press]", "next set", "next exercise", "show exercise info", "exit session")
    # The resumed exercise's current PR — the seeded set, dated by its own
    # record day (two days ago), not the resume's today — rides under the
    # "Current exercise" line so the user sees the number to beat.
    app.check("current PR logged on resume", "Current PR: 100 kg × 5 · set on " + last_set_label)
    app.close()

    d = db()
    print(f"  after Yes: sessions = {d['sessions']}")
    (sid, created_at), = d["sessions"]
    if len(d["sets"]) != 1: raise SystemExit("FAIL: the seeded set must be untouched")
    print("ok   a stale session is confirmed; No stays put; Yes resumes it at its last exercise")
    print()

def no_empty_performance_path():
    print("=== NO EMPTY PERFORMANCE PATH: leaving an exercise before any set leaves no empty performance in the session summary ===")
    seed_db()
    app = App()
    app.send("\x1b[B\r")                                    # -> Sessions
    app.send("\x1b[B\r")                                    # new session
    app.check("new session options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]", "begin", "back")
    app.send("\r")                                          # begin (index 0)
    app.check("submenu", "═[Select exercise]", "all exercises", "exercises by muscle group")
    app.send("\r")                                          # all exercises (index 0)
    app.check("exercise picker", "Select exercise", " Bench press", " Squat")
    app.send("\r")                                          # pick Bench press
    app.check("moved to Bench press logged", "Moved to next exercise 'Bench press'")
    app.send("100\r")                                       # weight
    app.send("5\r")                                         # reps
    app.send("\x1b[B\x1b[B\r")                              # difficulty: failure
    app.check("confirm bench set", "100kg x 5 (failure) - Add to session?", "Yes", "No")
    app.send("\r")                                          # Yes: commit the set
    app.check("performance menu (bench)", "next set", "next exercise", "show exercise info", "exit session")
    # Move on to Squat but log nothing: escape the set form and leave the
    # session. With the old behaviour this left an empty Squat performance —
    # created the moment the exercise was picked — visible in the summary as a
    # bare 'Squat' header over no sets. The performance must not exist until the
    # first set is actually completed.
    app.send("\x1b[B\r")                                    # next exercise (index 1)
    app.check("submenu (2nd)", "═[Select exercise]", "all exercises", "exercises by muscle group")
    app.send("\r")                                          # all exercises (index 0)
    app.check("exercise picker (2nd)", "Select exercise", " Bench press", " Squat")
    app.send("\x1b[B\r")                                    # pick Squat
    app.check("moved to Squat logged", "Moved to next exercise 'Squat'")
    app.send("\x1b")                                        # Esc at the weight form cancels the set
    app.check("performance menu (squat)", "next set", "next exercise", "show exercise info", "exit session")
    app.send("\x1b[B\x1b[B\x1b[B\r")                                    # exit session (next-exercise stays highlighted; three down)
    app.check("back at the session's options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]",
              "resume", "summary", "back")
    app.send("\x1b")                                        # Esc on options = back to the session list
    app.check("back at the session list", "═[Select session]", "type to filter", "Esc back")
    app.send("\x1b")                                        # Esc on the list = back to the session menu
    app.check("back at session menu", "═[Sessions]", "new session", "back")
    app.close()

    d = db()
    print(f"  sessions     = {d['sessions']}")
    print(f"  performances = {d['performances']}")
    print(f"  sets         = {d['sets']}")
    (sid, created_at), = d["sessions"]
    if len(d["performances"]) != 1: raise SystemExit(f"FAIL: expected 1 performance (Bench press only), got {len(d['performances'])}")
    bench_id = [i for i, n in d["exercises"] if n == "Bench press"][0]
    if d["performances"][0][2] != bench_id:
        raise SystemExit(f"FAIL: the lone performance should be Bench press, got exercise_id {d['performances'][0][2]}")
    if len(d["sets"]) != 1: raise SystemExit("FAIL: expected 1 set, got " + str(len(d["sets"])))

    # The user-visible proof: a fresh app's summary of the session lists only
    # the exercised Bench press — no empty 'Squat' header for the exercise that
    # was picked but never given a set.
    app = App()
    app.send("\x1b[B\r")                                    # -> Sessions
    app.send("\r")                                    # show sessions
    app.send("\r")                                      # pick the session
    app.check("session options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]",
              "resume", "summary", "back")
    app.send("\x1b[B\r")                                    # summary (index 1)
    app.check("summary lists only the exercised exercise",
              "Freeform session on " + date.today().strftime("%Y/%m/%d"),
              "Bench press", "100 kg × 5 · failure")
    grid = app.grid()
    if any("Squat" in row for row in grid):
        raise SystemExit("FAIL: Squat appears in the summary although it was never given a set")
    print("ok   an exercise picked but left without a set leaves no empty performance in the session summary")
    app.close()
    print()

def duplicate_exercise_path():
    print("=== DUPLICATE EXERCISE PATH: re-picking the current exercise merges into its existing performance, with a note ===")
    seed_db()
    app = App()
    app.send("\x1b[B\r")                                    # -> Sessions
    app.send("\x1b[B\r")                                    # new session
    app.check("new session options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]", "begin", "back")
    app.send("\r")                                          # begin (index 0)
    app.check("submenu", "═[Select exercise]", "all exercises", "exercises by muscle group")
    app.send("\r")                                          # all exercises (index 0)
    app.check("exercise picker", "Select exercise", " Bench press", " Squat")
    app.send("\r")                                          # pick Bench press
    app.check("moved to Bench press", "Moved to next exercise 'Bench press'")
    app.send("100\r")                                       # weight
    app.send("5\r")                                         # reps
    app.send("\x1b[B\x1b[B\r")                              # difficulty: failure
    app.check("confirm bench set", "100kg x 5 (failure) - Add to session?", "Yes", "No")
    app.send("\r")                                          # Yes: commit the set
    app.check("performance menu (bench)", "next set", "next exercise", "show exercise info", "exit session")
    # Try to pick Bench press again: it is already the current exercise, so no
    # new performance starts — a note is printed and the menu is re-asked.
    app.send("\x1b[B\r")                                    # next exercise (index 1)
    app.check("submenu (2nd)", "═[Select exercise]", "all exercises", "exercises by muscle group")
    app.send("\r")                                          # all exercises (index 0)
    app.check("exercise picker (2nd)", "Select exercise", " Bench press", " Squat")
    app.send("\r")                                          # pick Bench press again
    app.check("already selected note", "'Bench press' is already selected",
              "═[Bench press]", "next set", "next exercise", "show exercise info", "exit session")
    # The next set still lands on the SAME performance.
    app.send("\x1b[A\r")                                    # next set: up to it (next-exercise stays highlighted)
    app.check("weight prompt (2nd set)", "═[Bench press · Weight (kg)]", "> 100")
    app.send("\x7f" * 3 + "60\r")                           # clear the prefilled 100, then the new weight
    app.send("8\r")                                         # reps
    app.send("\x1b[B\x1b[B\r")                              # difficulty: failure
    app.check("confirm 2nd bench set", "60kg x 8 (failure) - Add to session?", "Yes", "No")
    app.send("\r")                                          # Yes: commit the set
    app.check("performance menu (again)", "next set", "next exercise", "show exercise info", "exit session")
    app.send("\x1b[B\x1b[B\x1b[B\x1b[B\r")                              # exit session (index 4)
    app.check("back at the session's options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]",
              "resume", "summary", "back")
    app.send("\x1b")                                        # Esc on options = back to the session list
    app.check("back at the session list", "═[Select session]", "type to filter", "Esc back")
    app.send("\x1b")                                        # Esc on the list = back to the session menu
    app.check("back at session menu", "═[Sessions]", "new session", "back")
    app.close()

    d = db()
    print(f"  performances = {d['performances']}")
    print(f"  sets         = {d['sets']}")
    if len(d["performances"]) != 1: raise SystemExit(f"FAIL: expected exactly 1 performance (both sets merged), got {len(d['performances'])}")
    bench_id = [i for i, n in d["exercises"] if n == "Bench press"][0]
    perf = d["performances"][0]
    if perf[2] != bench_id: raise SystemExit(f"FAIL: the lone performance should be Bench press, got exercise_id {perf[2]}")
    if len(d["sets"]) != 2: raise SystemExit(f"FAIL: expected 2 sets, got {len(d['sets'])}")
    if any(s[1] != perf[0] for s in d["sets"]):
        raise SystemExit("FAIL: both sets must attach to the single Bench press performance")
    got = sorted((s[4], s[5], s[6]) for s in d["sets"])
    want = sorted([(100.0, 5, "failure"), (60.0, 8, "failure")])
    if got != want: raise SystemExit(f"FAIL: set rows {got} != {want}")

    # The user-visible proof: the summary shows one 'Bench press' heading with
    # both sets beneath, not two Bench press sections.
    app = App()
    app.send("\x1b[B\r")                                    # -> Sessions
    app.send("\r")                                    # show sessions
    app.send("\r")                                      # pick the session
    app.send("\x1b[B\r")                                    # summary (index 1)
    app.check("summary shows one Bench press section",
              "Freeform session on " + date.today().strftime("%Y/%m/%d"),
              "Bench press", "100 kg × 5 · failure", "60 kg × 8 · failure")
    grid = app.grid()
    bench_headings = [row for row in grid if row.strip() == "Bench press"]
    if len(bench_headings) != 1:
        raise SystemExit(f"FAIL: expected exactly one 'Bench press' heading in the summary, got {len(bench_headings)}")
    print("ok   re-picking the current exercise prints a note, adds sets to the same performance, and shows once in the summary")
    app.close()
    print()

def no_sessions_path():
    print("=== NO SESSIONS PATH: no sessions at all, list is a no-op ===")
    seed_db()
    app = App()
    app.send("\x1b[B\r")                                    # -> Sessions
    app.send("\r")                                    # show sessions
    app.check("nothing to list", "No sessions yet — start one first",
              "═[Sessions]", "new session", "back")
    app.close()
    d = db()
    if d["sessions"]: raise SystemExit(f"FAIL: expected no sessions, got {d['sessions']}")
    print("ok   show sessions with none just reports and returns to the session menu")
    print()

def esc_shortcut_path():
    print("=== ESC SHORTCUT PATH: Escape acts as back wherever there is a back option ===")
    seed_db()
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Exit")
    app.send("\x1b")                                    # main has no back: stays put
    app.check("main unchanged after Esc", "═[Main menu]", "Exercises")

    app.send("\x1b[B\r")                                # -> Sessions
    app.check("session menu", "═[Sessions]", "show sessions", "new session", "back")
    app.send("\x1b")                                    # Esc = back
    app.check("Esc backs from sessions menu", "═[Main menu]", "Exercises")

    app.send("\r")                                      # -> Exercises
    app.check("exercise menu", "═[Exercises]", "Browse exercises", "Add exercise", "Back")
    app.send("\x1b")                                    # Esc = back
    app.check("Esc backs from exercises menu", "═[Main menu]", "Sessions")

    # Per-exercise menu: Esc = back; Esc on the delete confirm = No.
    app.send("\r")                                      # -> Exercises
    app.send("\r\r")                              # Browse exercises -> submenu -> all exercises
    app.send("\r")                                      # pick Bench press
    app.check("exercise options", "═[Bench press]", "info", "edit name", "edit description", "edit muscle groups", "delete", "back")
    app.send("\x1b")                                    # Esc = back
    app.check("Esc backs from exercise options", "═[Exercises]", "Add exercise")
    app.send("\r\r")                              # Browse exercises -> submenu -> all exercises
    app.send("\r")                                      # pick Bench press
    app.check("exercise options (2nd)", "═[Bench press]", "info", "edit name", "edit description", "edit muscle groups", "delete", "back")
    app.send("\x1b[B" * 4 + "\r")                       # delete (index 4, after muscle groups)
    app.check("delete confirm", "Delete exercise 'Bench press'?", "Yes", "No")
    app.send("\x1b")                                    # Esc = No: keep the exercise
    app.check("delete cancelled", "═[Bench press]", "info", "edit name", "edit description", "edit muscle groups", "delete", "back")
    app.send("\x1b")                                    # Esc = back to exercises menu
    app.check("back at exercises", "═[Exercises]")
    app.send("\x1b")                                    # Esc = back to main menu
    app.check("back at main", "═[Main menu]")

    # Freeform set form: Esc on the difficulty ask cancels the set; the performance
    # menu has no back option, so Esc just stays on it; escaping the submenu
    # mid-session re-asks the performance menu — it does not leave the workout.
    app.send("\x1b[B\r")                                # -> Sessions
    app.send("\x1b[B\r")                                      # new session
    app.check("new session options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]", "begin", "back")
    app.send("\r")                                      # begin (index 0)
    app.check("submenu", "═[Select exercise]", "all exercises", "exercises by muscle group")
    app.send("\r")                                      # all exercises (index 0)
    app.check("exercise picker", "Select exercise", " Bench press", " Squat")
    app.send("\r")                                      # pick Bench press
    app.send("100\r")                                   # weight
    app.send("5\r")                                     # reps
    app.check("difficulty prompt", "How tough was that?", "· How tough was that?", "could have done more", "pretty tough", "failure")
    app.send("\x1b")                                    # Esc cancels the set
    app.check("set cancelled", "next set", "next exercise", "show exercise info", "exit session")
    app.send("\x1b")                                    # Esc is a no-op here
    app.check("still on performance menu", "next set", "next exercise", "show exercise info", "exit session")
    app.send("\x1b[B\r")                                # next exercise (index 1) -> submenu
    app.check("submenu (2nd)", "═[Select exercise]", "all exercises", "exercises by muscle group")
    app.send("\r")                                      # all exercises (index 0)
    app.check("exercise picker (2nd)", "Select exercise", " Bench press", " Squat")
    app.send("\x1b")                                    # escape the all picker: back to the submenu
    app.check("submenu again", "═[Select exercise]", "all exercises", "exercises by muscle group")
    app.send("\x1b")                                    # escape the submenu: back to the performance menu
    app.check("performance menu after submenu Esc (2nd)", "═[Bench press]", "next set", "next exercise",
              "show exercise info", "exit session")
    app.send("\x1b[B\x1b[B\x1b[B\r")                    # exit session (three down from next exercise)
    app.check("back at the session's options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]",
              "begin", "summary", "back")
    app.send("\x1b")                                    # Esc on options = back to the session list
    app.check("back at the session list", "═[Select session]", "type to filter", "Esc back")
    app.send("\x1b")                                    # Esc on the list = back to the session menu
    app.check("back at sessions menu", "═[Sessions]", "show sessions")
    app.close()

    d = db()
    print(f"  after cancel+leave: exercises = {d['exercises']}  sessions = {d['sessions']}  performances = {d['performances']}  sets = {d['sets']}")
    if len(d["exercises"]) != 2: raise SystemExit("FAIL: Esc on the delete confirm must not delete")
    if len(d["sessions"]) != 1: raise SystemExit("FAIL: escaping the picker must keep exactly one session")
    if len(d["performances"]) != 0: raise SystemExit(f"FAIL: cancelling the only set must leave no performance, got {d['performances']}")
    if len(d["sets"]) != 0: raise SystemExit("FAIL: Esc at the difficulty ask must cancel the set")

    # Session picker: Escape leaves back to the session menu.
    app = App()
    app.send("\x1b[B\r")                                # -> Sessions
    app.send("\r")                                # show sessions
    app.check("session picker", "Select session", date.today().strftime("%Y/%m/%d"),
              "freeform session")
    app.send("\x1b")                                    # Esc leaves the picker
    app.check("Esc leaves session picker", "═[Sessions]", "new session")
    app.send("\x1b")                                    # Esc = back to main
    app.check("Esc to main", "═[Main menu]")
    app.close()

    # Recovery after the cancels: with nothing logged the session is empty, so a
    # fresh instance begins it (its options read "begin", not "resume") and
    # lands on the picker — no performance exists to resume onto. A set
    # completed after entering creates the performance on the spot, through the
    # same deferred-creation path the normal flow uses.
    app = App()
    app.send("\x1b[B\r")                                # -> Sessions
    app.send("\r")                                # show sessions
    app.send("\r")                                      # pick the session
    app.check("session options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]", "begin", "back")
    app.send("\x1b")                                    # Esc on options = back to the session list
    app.check("Esc leaves session options -> session list", "═[Select session]", "type to filter", "Esc back")
    app.send("\x1b")                                    # Esc on the list = back to the session menu
    app.check("Esc leaves session list", "═[Sessions]", "new session")
    app.send("\r")                                # show sessions again
    app.send("\r")                                      # pick the session
    app.check("session options (2nd)", "begin", "summary", "back")
    app.send("\r")                                      # begin (index 0)
    app.check("submenu after begin", "═[Select exercise]", "all exercises", "exercises by muscle group")
    app.send("\r")                                      # all exercises (index 0)
    app.check("exercise picker", "Select exercise", " Bench press", " Squat")
    app.send("\r")                                      # pick Bench press
    app.check("moved to Bench press", "Moved to next exercise 'Bench press'")
    app.check("weight prompt", "═[Bench press · Weight (kg)]", "e.g. 100")
    app.send("\x1b")                                    # Esc at the weight form cancels the set
    app.check("set cancelled back to menu", "next set", "next exercise", "show exercise info", "exit session")
    app.send("\x1b")                                    # Esc on the menu: no back — re-asks
    app.check("still on performance menu", "next set", "next exercise", "show exercise info", "exit session")
    app.send("\r")                                      # next set
    app.check("weight prompt (2nd)", "═[Bench press · Weight (kg)]", "e.g. 100")
    app.send("60\r")                                    # weight
    app.send("8\r")                                     # reps
    app.send("\x1b[B\x1b[B\r")                          # difficulty: failure
    app.check("confirm set", "60kg x 8 (failure) - Add to session?", "Yes", "No")
    app.send("\r")                                      # Yes: commit the set
    app.check("performance menu", "next set", "next exercise", "show exercise info", "exit session")
    app.send("\x1b[B\x1b[B\x1b[B\x1b[B\r")                          # exit session (index 4)
    # Exiting the resumed workout lands back on that session's options screen.
    app.check("back at the session's options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]",
              "resume", "summary", "back")
    app.send("\x1b")                                    # Esc on options = back to the session list
    app.check("back at the session list", "═[Select session]", "type to filter", "Esc back")
    app.send("\x1b")                                    # Esc on the list = back to the session menu
    app.check("back at sessions", "═[Sessions]")
    app.close()

    d = db()
    print(f"  final: sessions = {d['sessions']}  performances = {d['performances']}  sets = {d['sets']}")
    (sid, created_at), = d["sessions"]
    if len(d["performances"]) != 1: raise SystemExit(f"FAIL: expected exactly 1 performance, got {len(d['performances'])}")
    if len(d["sets"]) != 1: raise SystemExit(f"FAIL: expected exactly 1 set, got {len(d['sets'])}")
    if (d["sets"][0][4], d["sets"][0][5], d["sets"][0][6]) != (60.0, 8, "failure"):
        raise SystemExit(f"FAIL: set values {d['sets'][0][4:]}")
    print("ok   Esc = back on every back page; Esc cancels the set form and the delete confirm; flow recovers")
    print()

def delete_session_path():
    print("=== DELETE SESSION PATH: a session deletes with its history after a Yes; No keeps it ===")
    seed_db()
    con = sqlite3.connect(DB)
    # Two sessions: an older one with a performance and a set (the doomed one)
    # and an empty one that must survive. Both stamped a bit more than a whole
    # number of days back, so their picker labels read a deterministic "N days
    # ago".
    doomed_at = datetime.now(timezone.utc) - timedelta(days=4, hours=1)
    doomed_text = doomed_at.strftime("%Y-%m-%d %H:%M:%S+00:00")
    doomed_label = doomed_at.astimezone().date().strftime("%Y/%m/%d")
    survivor_at = datetime.now(timezone.utc) - timedelta(days=1, hours=1)
    survivor_text = survivor_at.strftime("%Y-%m-%d %H:%M:%S+00:00")
    survivor_label = survivor_at.astimezone().date().strftime("%Y/%m/%d")
    con.execute("INSERT INTO sessions (created_at) VALUES (?)", (doomed_text,))
    con.execute("INSERT INTO exercise_performances (session_id, exercise_id, created_at) VALUES (1, 1, ?)",
                (doomed_text,))
    con.execute("INSERT INTO sets (exercise_performance_id, exercise_id, created_at, weight_kg, reps, difficulty) "
                "VALUES (1, 1, ?, 80.0, 6, 'failure')", (doomed_text,))
    con.execute("INSERT INTO sessions (created_at) VALUES (?)", (survivor_text,))
    con.commit(); con.close()

    app = App()
    app.send("\x1b[B\r")                                    # -> Sessions
    app.send("\r")                                    # show sessions
    app.check("session picker (both listed)", "Select session", doomed_label, survivor_label)
    app.send("\x1b[B\r")                                    # pick the doomed session (index 1)
    app.check("doomed session options", "═[" + doomed_label + " · freeform session]", "resume", "summary", "delete", "back")
    app.send("\x1b[B\x1b[B\r")                              # delete (index 2)
    app.check("delete confirm", "Delete session from " + doomed_label + "?", "Yes", "No")
    app.send("\r")                                          # No is the default: keeps the session
    app.check("No keeps the session", "═[" + doomed_label + " · freeform session]", "resume", "summary", "delete", "back")
    app.send("\r")                                          # delete again (still highlighted: stays in place)
    app.check("delete confirm (again)", "Delete session from " + doomed_label + "?", "Yes", "No")
    app.send("\x1b[A\r")                                    # Yes: up to it, delete it
    app.check("deleted + back at the session list", "Deleted session from " + doomed_label,
              "═[Select session]", "type to filter", "Esc back")
    app.check("the survivor is still listed", survivor_label)
    app.send("\x1b")                                        # Esc on the list = back to the session menu
    app.check("back at session menu", "═[Sessions]", "show sessions")
    app.close()

    d = db()
    print(f"  after delete: sessions = {d['sessions']}  performances = {d['performances']}  sets = {d['sets']}")
    if len(d["sessions"]) != 1: raise SystemExit(f"FAIL: expected just the surviving session, got {d['sessions']}")
    if d["sessions"][0][1] != survivor_text: raise SystemExit(f"FAIL: wrong session survived ({d['sessions'][0][1]})")
    if d["performances"] or d["sets"]:
        raise SystemExit("FAIL: deleting a session must cascade away its performances and sets")
    if len(d["exercises"]) != 2: raise SystemExit("FAIL: exercises must survive session deletion")
    print("ok   a session deletes with its performances/sets on Yes; No keeps it; the survivor and exercises remain")
    print()

def personal_record_path():
    print("=== PERSONAL RECORD PATH: a set beating the exercise's prior Epley e1RM is a PR at set time; info frames the last three personal records ===")
    seed_db()
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Exit")
    app.send("\x1b[B\r")                                    # -> Sessions
    app.check("session menu", "═[Sessions]", "new session", "back")
    app.send("\x1b[B\r")                                          # new session
    app.check("new session lands on its options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]",
              "begin", "summary", "delete", "back")
    app.send("\r")                                          # begin (index 0)
    app.check("submenu", "═[Select exercise]", "all exercises", "exercises by muscle group")
    app.send("\r")                                          # all exercises (index 0)
    app.check("exercise picker", "Select exercise", " Bench press", " Squat")
    app.send("\r")                                          # pick Bench press
    app.check("weight prompt", "═[Bench press · Weight (kg)]", "e.g. 100")

    # Set 1: 100 × 5 — the exercise's first set, so a personal record.
    app.send("100\r")
    app.check("reps prompt", "═[Bench press · Reps]", "e.g. 5")
    app.send("5\r")
    app.check("difficulty prompt", "How tough was that?", "· How tough was that?", "could have done more", "pretty tough", "failure")
    app.send("\x1b[B\r")                                    # difficulty: pretty tough -> hard
    app.check("confirm set 1", "100kg x 5 (hard) - Add to session?", "Yes", "No")
    app.send("\r")                                          # Yes: commit the set
    app.check("first set is a personal record", "100 kg × 5 · hard · New PR!", "next set")

    # Set 2: 102.5 × 3 — heavier but a lower e1RM (112.75 < 116.67), so NOT a PR.
    app.send("\r")                                          # next set
    app.check("weight prompt (2nd set)", "═[Bench press · Weight (kg)]")
    app.send("\x7f" * 3 + "102.5\r")                        # clear the prefilled 100, then the new weight
    app.send("3\r")                                         # reps
    app.send("\x1b[B\r")                                    # difficulty: pretty tough -> hard
    app.check("confirm set 2", "102.5kg x 3 (hard) - Add to session?", "Yes", "No")
    app.send("\r")                                          # Yes: commit the set
    app.check("102.5 kg × 3 logged", "102.5 kg × 3 · hard", "next set")
    grid = app.grid()
    if any("102.5 kg × 3 · New PR!" in row for row in grid):
        raise SystemExit("FAIL: 102.5×3 ranks lower (e1RM 112.75) than the prior best 100×5 (e1RM 116.67), so it must not log a personal record")

    # Set 3: 100 × 6 — same weight, more reps → e1RM 120, a new best.
    app.send("\r")                                          # next set
    app.send("\x7f" * 5 + "100\r")                          # clear the prefilled 102.5, then the weight
    app.send("6\r")                                         # reps
    app.send("\x1b[B\r")                                    # difficulty: pretty tough -> hard
    app.check("confirm set 3", "100kg x 6 (hard) - Add to session?", "Yes", "No")
    app.send("\r")                                          # Yes: commit the set
    app.check("100 kg × 6 is a personal record", "100 kg × 6 · hard · New PR!", "next set")

    # Set 4: 110 × 5 — e1RM 128.33, the best yet.
    app.send("\r")                                          # next set
    app.send("\x7f" * 3 + "110\r")                          # clear the prefilled 100, then the weight
    app.send("5\r")                                         # reps
    app.send("\x1b[B\r")                                    # difficulty: pretty tough -> hard
    app.check("confirm set 4", "110kg x 5 (hard) - Add to session?", "Yes", "No")
    app.send("\r")                                          # Yes: commit the set
    app.check("110 kg × 5 is a personal record", "110 kg × 5 · hard · New PR!", "next set")

    app.send("\x1b[B\x1b[B\x1b[B\x1b[B\r")                              # exit session (index 4)
    app.check("back at the session's options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]",
              "resume", "summary", "delete", "back")
    app.send("\x1b")                                        # Esc on options = back to the session list
    app.check("back at the session list", "═[Select session]", "type to filter", "Esc back")
    app.send("\x1b")                                        # Esc on the list = back to the session menu
    app.check("back at session menu", "═[Sessions]", "new session", "back")
    app.close()

    # Each set stores its own Epley e1RM, and the at-the-time personal-best
    # property is derivable from it: a set that strictly beats every earlier
    # set of the exercise (sets 1, 3, 4 here) was a best when it was done.
    d = db()
    print(f"  sets = {d['sets']}")
    if len(d["sets"]) != 4: raise SystemExit(f"FAIL: expected 4 sets, got {len(d['sets'])}")
    got = [(s[4], s[5], round(s[7], 2)) for s in d["sets"]]
    want = [(100.0, 5, round(100.0 * (1 + 5/30), 2)),
            (102.5, 3, round(102.5 * (1 + 3/30), 2)),
            (100.0, 6, round(100.0 * (1 + 6/30), 2)),
            (110.0, 5, round(110.0 * (1 + 5/30), 2))]
    if got != want: raise SystemExit(f"FAIL: stored e1RM values {got} != {want}")
    values = [s[7] for s in d["sets"]]
    prs = [i for i, v in enumerate(values) if v > max(values[:i] or [0.0])]
    if prs != [0, 2, 3]: raise SystemExit(f"FAIL: expected sets 1, 3, 4 to be the personal records, got {prs}")

    # A fresh app over the same DB: the exercise's info screen frames the
    # exercise as a section — bold name, indented description, a "Personal
    # records:" list inside the same frame — newest first, weight × reps · set
    # on date (seconds ago, so "just now"), no difficulty marker, no e1RM.
    # All three PRs (110×5, 100×6, 100×5) were logged today.
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Exit")
    app.send("\r")                                          # -> Exercises
    app.check("exercise menu", "═[Exercises]", "Browse exercises", "Add exercise", "Back")
    app.send("\r\r")                              # Browse exercises -> submenu -> all exercises
    app.send("\r")                                          # pick Bench press
    app.check("exercise options", "═[Bench press]", "info", "delete")
    app.send("\r")                                          # info
    app.check("info frames the section with the last three personal records",
              "Personal records:", "flat barbell press",
              f"110 kg × 5 · set on {date.today().strftime('%Y/%m/%d')} (just now)")
    app.close()

    print("ok   PRs logged at set time, e1RM stored per set (1, 3, 4 beat the rest), and info frames the last three (110×5, 100×6, 100×5)")
    print()

def delete_path():
    print("=== DELETE PATH: a used exercise can't be deleted (with its session count), an unused one can ===")
    seed_db()
    con = sqlite3.connect(DB)
    con.execute("INSERT INTO sessions (created_at) VALUES ('2026-10-19 09:00:00+00:00')")
    con.execute("INSERT INTO exercise_performances (session_id, exercise_id, created_at) VALUES (1, 1, '2026-10-19 09:00:00+00:00')")
    con.execute("INSERT INTO sets (exercise_performance_id, exercise_id, created_at, weight_kg, reps, difficulty) VALUES (1, 1, '2026-10-19 09:00:00+00:00', 100.0, 5, 'failure')")
    con.commit(); con.close()

    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Exit")
    app.send("\r")                                      # -> Exercises
    app.check("exercise menu", "═[Exercises]", "Browse exercises", "Add exercise", "Back")
    app.send("\r\r")                              # Browse exercises -> submenu -> all exercises
    app.send("\r")                                      # pick Bench press
    app.check("exercise options", "═[Bench press]", "edit muscle groups", "delete")
    app.send("\x1b[B" * 4 + "\r")                       # delete (index 4, after muscle groups)
    app.check("delete confirm", "Delete exercise 'Bench press'?", "Yes", "No")
    app.send("\x1b[A\r")                                   # Yes: up to it (default is No)
    # The app must refuse (not crash): stays on the per-exercise menu with a
    # friendly history line naming how many sessions hold the exercise.
    app.check("delete refused", "Can't delete exercise 'Bench press' — it's used in 1 session",
              "═[Bench press]", "delete")
    app.send("\x1b")                                    # Esc = back to exercises menu
    app.check("back at exercises", "═[Exercises]")

    # Deleting the unused Squat succeeds and returns to the exercises menu.
    app.send("\r\r")                              # Browse exercises -> submenu -> all exercises
    app.send("\x1b[B\r")                                # pick Squat
    app.check("squat options", "═[Squat]", "edit muscle groups", "delete")
    app.send("\x1b[B" * 4 + "\r")                       # delete (index 4, after muscle groups)
    app.check("delete confirm", "Delete exercise 'Squat'?", "Yes", "No")
    app.send("\x1b[A\r")                                   # Yes: up to it (default is No)
    app.check("deleted", "Deleted exercise 'Squat'", "═[Exercises]")
    app.close()

    d = db()
    print(f"  final: exercises = {d['exercises']}  sessions = {d['sessions']}  sets = {d['sets']}")
    if d["exercises"] != [(1, "Bench press")]: raise SystemExit(f"FAIL: expected only Bench press left, got {d['exercises']}")
    if len(d["sessions"]) != 1 or len(d["sets"]) != 1: raise SystemExit("FAIL: workouts must survive exercise deletions")
    print("ok   a used exercise is refused with its session count; an unused one is deleted; history untouched")
    print()

def macros_path():
    print("=== MACROS PATH: enter the macros menu, back out ===")
    seed_db()
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Macros",
              "Muscle groups", "Weight", "Exit")
    app.send("\x1b[B\x1b[B\r")                 # Macros (index 2, below Sessions, above Muscle groups)
    app.check("macros menu", "═[Macros]", "items", "logs", "back")
    app.send("\x1b[B" * 2 + "\r")                # back (index 2) -> main menu
    app.check("back at main after macros", "═[Main menu]", "Macros")
    app.close()
    print("ok   the macros screen is reachable from the main menu and its back option returns to it")
    print()

def macros_log_item_path():
    print("=== MACROS LOG-ITEM PATH: log a use on the spot — no date ask, straight from the item picker, against today ===")
    seed_db(items=(
        ("Chicken breast", (4.0, 1.0, 0.0, 0.0, 30.0, 160.0)),
        ("Whole milk", (4.0, 2.0, 5.0, 5.0, 3.0, 60.0)),
    ))
    today_slashed = date.today().strftime("%Y/%m/%d")
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Macros", "Muscle groups", "Weight", "Exit")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros (index 2)
    app.check("macros menu", "═[Macros]", "items", "logs", "back")
    app.send("\x1b[B\r")                       # -> Macro logs (index 1)
    app.send("\r")                             # log item (index 0)
    # The on-the-spot log asks no date — the item picker comes straight up.
    app.check("log item goes straight to the item picker", "═[Select item]", "type to filter", " Chicken breast", " Whole milk")
    if "Log date (YYYY/MM/DD)" in "\n".join(app.grid()):
        raise SystemExit("FAIL: 'log item' must not ask for a date — it logs against today")
    app.send("breast\r")                       # filter to Chicken breast, pick it
    app.check("quantity field defaults to one", "═[Chicken breast · Quantity]", "1")
    app.send("\x7f0\r")                        # clear the prefilled 1; a factor an entry can't have
    app.check("zero quantity refused", "Enter a number greater than 0", "═[Chicken breast · Quantity]", "> 0")
    app.send("\x7f2\r")                        # clear the refused 0, then fix it
    app.check("logged for today", f"Logged 2 × 'Chicken breast' on {today_slashed}.", "═[Macro logs]", "log item", "log cheat", "create log", "history", "back")
    app.close()
    con = sqlite3.connect(DB)
    today_logs = con.execute("SELECT COUNT(*) FROM macro_logs WHERE date = ?",
                             (date.today().isoformat(),)).fetchone()[0]
    today_quantity = con.execute(
        "SELECT mi.quantity FROM macro_log_inclusions mi"
        " JOIN macro_logs ml ON ml.id = mi.macro_log_id"
        " JOIN items i ON i.id = mi.item_id"
        " WHERE ml.date = ? AND i.name = 'Chicken breast'",
        (date.today().isoformat(),)).fetchone()[0]
    con.close()
    if today_logs != 1:
        raise SystemExit(f"FAIL: expected one log row for today, got {today_logs}")
    if today_quantity != 2.0:
        raise SystemExit(f"FAIL: the corrected factor should be stored, got {today_quantity}")
    print("ok   'log item' records the use straight against today, creating its log row on demand")
    print()

def macros_create_log_path():
    print("=== MACROS CREATE-LOG PATH: a date (default today, backdatable, the future-date confirm) makes or opens that day's log and lands on its options ===")
    seed_db(items=(
        ("Chicken breast", (4.0, 1.0, 0.0, 0.0, 30.0, 160.0)),
        ("Whole milk", (4.0, 2.0, 5.0, 5.0, 3.0, 60.0)),
    ))
    today_slashed = date.today().strftime("%Y/%m/%d")

    # Backdating a brand-new date creates the log and lands on its options,
    # where "add item" extends it — the historical-log use case end to end.
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Macros", "Muscle groups", "Weight", "Exit")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros (index 2)
    app.check("macros menu", "═[Macros]", "items", "logs", "back")
    app.send("\x1b[B\r")                       # -> Macro logs (index 1)
    app.send("\x1b[B\x1b[B\r")                     # create log (index 2)
    app.check("create-log date field defaults to today", "═[Log date (YYYY/MM/DD)]", today_slashed)
    app.send("\x7f" * 10 + "2026/10/01\r")     # clear the prefilled date (10 chars), then backdate
    app.check("created a backdated log", "Created a macro log for 2026/10/01.", "═[Macro log for 2026/10/01]", "info", "add item", "new item", "delete item", "add note", "show notes", "mark as cheat", "delete log", "back")
    app.send("\x1b[B\r")                       # add item (index 1) on the log options
    app.send("milk\r")                         # filter to Whole milk, pick it
    app.check("quantity field defaults to one", "═[Whole milk · Quantity]", "1")
    app.send("\r")                             # accept the default: one whole milk
    app.check("added to the created log", "Logged 1 × 'Whole milk' on 2026/10/01.", "═[Macro log for 2026/10/01]")
    app.send("\x1b")                           # Escape: back out to the date picker
    app.check("back at the date picker", "═[Select date]", "type to filter")
    app.send("\x1b")                           # Escape: back out to the log submenu
    app.check("back at the log submenu", "═[Macro logs]", "log item", "log cheat", "create log", "history", "back")
    app.close()
    con = sqlite3.connect(DB)
    if con.execute("SELECT COUNT(*) FROM macro_logs WHERE date = '2026-10-01'").fetchone()[0] != 1:
        raise SystemExit("FAIL: creating the backdated log should write exactly one macro_logs row")
    milk_qty = con.execute(
        "SELECT mi.quantity FROM macro_log_inclusions mi"
        " JOIN macro_logs ml ON ml.id = mi.macro_log_id"
        " JOIN items i ON i.id = mi.item_id"
        " WHERE ml.date = '2026-10-01' AND i.name = 'Whole milk'").fetchone()
    con.close()
    if milk_qty != (1.0,):
        raise SystemExit(f"FAIL: the created log's added item should be quantity 1, got {milk_qty}")
    print("ok   a backdated create makes the day's log and its options add item to it")

    # The same date again opens the existing log rather than creating a second
    # one (a date holds one log) — and the console says so.
    app = App()
    app.check("main menu (2nd)", "═[Main menu]")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros
    app.send("\x1b[B\r")                       # -> Macro logs (index 1)
    app.send("\x1b[B\x1b[B\r")                     # create log (index 2)
    app.send("\x7f" * 10 + "2026/10/01\r")     # clear the prefilled date, then the same backdate
    app.check("existing log is announced", "Opening existing log for 2026/10/01.", "═[Macro log for 2026/10/01]")
    app.send("\x1b")                           # Escape: back to the date picker
    app.send("\x1b")                           # Escape: back to the log submenu
    app.close()
    con = sqlite3.connect(DB)
    rows = con.execute("SELECT COUNT(*) FROM macro_logs WHERE date = '2026-10-01'").fetchone()[0]
    con.close()
    if rows != 1:
        raise SystemExit(f"FAIL: opening an existing date must not add a second log row, got {rows}")
    print("ok   an already-logged date is opened without a duplicate row, with a distinct message")

    # Accepting the default date creates an empty log for today.
    app = App()
    app.check("main menu (3rd)", "═[Main menu]")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros
    app.send("\x1b[B\r")                       # -> Macro logs (index 1)
    app.send("\x1b[B\x1b[B\r")                     # create log (index 2)
    app.check("create-log date field (3rd)", "═[Log date (YYYY/MM/DD)]", today_slashed)
    app.send("\r")                             # accept the default: today
    app.check("created today's empty log", f"Created a macro log for {today_slashed}.", f"═[Macro log for {today_slashed}]")
    app.send("\r")                             # info (index 0) on the empty log
    # An empty log's info says no items rather than printing zeroed macros
    # under an empty Items list.
    app.check("empty log info says no items", "No items logged yet.")
    grid = "\n".join(app.grid())
    if "Calories:" in grid or "Items:" in grid:
        raise SystemExit("FAIL: an empty log's info should print no macros and no Items list")
    app.send("\x1b")                           # Escape: back out to the date picker
    app.check("empty log listed as nothing recorded", "═[Select date]", f"{today_slashed} · nothing recorded")
    app.send("\x1b")                           # Escape: back out to the log submenu
    app.check("back at the log submenu", "═[Macro logs]", "log item", "log cheat", "create log", "history", "back")
    app.close()
    con = sqlite3.connect(DB)
    today_rows = con.execute("SELECT COUNT(*) FROM macro_logs WHERE date = ?",
                             (date.today().isoformat(),)).fetchone()[0]
    today_inclusions = con.execute(
        "SELECT COUNT(*) FROM macro_log_inclusions mi"
        " JOIN macro_logs ml ON ml.id = mi.macro_log_id"
        " WHERE ml.date = ?", (date.today().isoformat(),)).fetchone()[0]
    con.close()
    if today_rows != 1:
        raise SystemExit(f"FAIL: accepting the default should create today's log row, got {today_rows}")
    if today_inclusions != 0:
        raise SystemExit(f"FAIL: the created log should be empty, got {today_inclusions} inclusions")
    print("ok   the default date creates today's (empty) log row on demand")

    # A future date is confirmed, not refused — the default No keeps the typed
    # text on the field and creates nothing.
    app = App()
    app.check("main menu (4th)", "═[Main menu]")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros
    app.send("\x1b[B\r")                       # -> Macro logs (index 1)
    app.send("\x1b[B\x1b[B\r")                     # create log (index 2)
    app.send("\x7f" * 10 + "2099/12/31\r")     # clear the prefilled date, then a far-future date
    app.check("future date asks before creating", "2099/12/31 is a future date — log anyway?", "Yes", "No")
    app.send("\r")                             # No is the highlighted default: decline
    app.check("declined, date text kept", "═[Log date (YYYY/MM/DD)]", "> 2099/12/31")
    app.send("\x1b")                           # Escape: cancel the create
    app.check("cancelled back at the log submenu", "═[Macro logs]", "log item", "log cheat", "create log", "history", "back")
    app.close()
    con = sqlite3.connect(DB)
    future_rows = con.execute("SELECT COUNT(*) FROM macro_logs WHERE date = '2099-12-31'").fetchone()[0]
    con.close()
    if future_rows != 0:
        raise SystemExit(f"FAIL: a declined future date must not have created a log row, got {future_rows}")
    print("ok   the future date's confirm defaults to No, keeping the text and creating nothing")

    # An explicit Yes at the confirm still creates the future date's log.
    app = App()
    app.check("main menu (5th)", "═[Main menu]")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros
    app.send("\x1b[B\r")                       # -> Macro logs (index 1)
    app.send("\x1b[B\x1b[B\r")                     # create log (index 2)
    app.send("\x7f" * 10 + "2099/12/31\r")     # clear the prefilled date, then a far-future date
    app.check("future date asks (yes path)", "2099/12/31 is a future date — log anyway?", "Yes", "No")
    app.send("\x1b[A\r")                       # Yes: insist (No is the default)
    app.check("confirmed future date creates the log", "Created a macro log for 2099/12/31.", "═[Macro log for 2099/12/31]")
    app.send("\x1b")                           # Escape: back to the date picker
    app.send("\x1b")                           # Escape: back to the log submenu
    app.close()
    con = sqlite3.connect(DB)
    future_rows = con.execute("SELECT COUNT(*) FROM macro_logs WHERE date = '2099-12-31'").fetchone()[0]
    con.close()
    if future_rows != 1:
        raise SystemExit(f"FAIL: the confirmed future date should have one log row, got {future_rows}")
    print("ok   an explicit Yes creates the future date's log row")

    # An unparseable date is refused and re-asks with what was typed; Escape
    # cancels before anything is created.
    app = App()
    app.check("main menu (6th)", "═[Main menu]")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros
    app.send("\x1b[B\r")                       # -> Macro logs (index 1)
    app.send("\x1b[B\x1b[B\r")                     # create log (index 2)
    app.send("\x7f" * 10 + "abc\r")            # clear the prefilled date, then a date that can't parse
    app.check("invalid date refused", "Enter a date as YYYY/MM/DD.", "═[Log date (YYYY/MM/DD)]", "> abc")
    app.send("\x1b")                           # Escape: cancel the create
    app.check("cancelled back at the log submenu", "═[Macro logs]", "log item", "log cheat", "create log", "history", "back")
    app.close()
    print("ok   an unparseable date re-asks with the text kept, and Escape cancels to the log submenu")
    print()


def macros_log_new_item_path():
    print("=== MACROS LOG NEW-ITEM PATH: 'new item' on a log's options — create the item there, then log it to that date straight away ===")
    seed_db(items=(
        ("Chicken breast", (4.0, 1.0, 0.0, 0.0, 30.0, 160.0)),
        ("Whole milk", (4.0, 2.0, 5.0, 5.0, 3.0, 60.0)),
    ))
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Macros", "Muscle groups", "Weight", "Exit")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros (index 2)
    app.check("macros menu", "═[Macros]", "items", "logs", "back")
    app.send("\x1b[B\r")                       # -> Macro logs (index 1)
    app.send("\x1b[B\x1b[B\r")                     # create log (index 2)
    app.send("\x7f" * 10 + "2026/10/01\r")     # clear the prefilled date, then backdate
    app.check("log options for the backdate", "═[Macro log for 2026/10/01]", "info", "add item", "new item", "delete item", "add note", "show notes", "mark as cheat", "delete log", "back")
    # "new item" runs the items submenu's add-item flow (plain/recipe chooser)
    # from here, and lands back on this date's log options.
    app.send("\x1b[B\x1b[B\r")                 # new item (index 2)
    app.check("add item type menu", "═[Create new item]", "plain item", "recipe item")
    app.send("\r")                             # plain item (index 0)
    app.check("item name prompt", "═[Item name]", "e.g. Milk")
    app.send("Egg\r")                          # the new plain item's name
    app.send("\r" * 6)                         # six macro fields, all blank (0)
    app.check("added the item, back at the log options", "Added item 'Egg'", "═[Macro log for 2026/10/01]", "new item")
    # The fresh item is one "add item" from being logged — the highlight is
    # held on "new item" (index 2), so add item (index 1) is one up.
    app.send("\x1b[A\r")                       # add item (index 1)
    app.check("item picker now offers the new item", "═[Select item]", " Egg", " Chicken breast", " Whole milk")
    app.send("egg\r")                          # filter to the new Egg, pick it
    app.check("quantity field defaults to one", "═[Egg · Quantity]", "1")
    app.send("\r")                             # accept the default: one egg
    app.check("logged the just-created item straight to the date", "Logged 1 × 'Egg' on 2026/10/01.", "═[Macro log for 2026/10/01]")
    app.close()
    con = sqlite3.connect(DB)
    egg_count = con.execute("SELECT COUNT(*) FROM items WHERE name = 'Egg'").fetchone()[0]
    inclusions = con.execute(
        "SELECT mi.quantity, i.name FROM macro_log_inclusions mi"
        " JOIN macro_logs ml ON ml.id = mi.macro_log_id"
        " JOIN items i ON i.id = mi.item_id"
        " WHERE ml.date = '2026-10-01'").fetchall()
    con.close()
    if egg_count != 1:
        raise SystemExit(f"FAIL: 'new item' on the log options should have created the Egg item, got {egg_count}")
    if inclusions != [(1.0, "Egg")]:
        raise SystemExit(f"FAIL: 2026-10-01 should hold exactly the new Egg at qty 1, got {inclusions}")
    print("ok   a log's 'new item' creates the item in place, and one 'add item' later it is logged to the date")
    print()


def macros_show_logs_path():
    print("=== MACROS SHOW-LOGS PATH: browse logs newest-first; a log's options show its totals and items, extend it, and delete the whole day (No-defaulted) ===")
    seed_db(items=(
        ("Chicken breast", (4.0, 1.0, 0.0, 0.0, 30.0, 160.0)),
        ("Whole milk", (4.0, 2.0, 5.0, 5.0, 3.0, 60.0)),
    ), logs=(
        ("2026-10-02", (("Chicken breast", 2.0, "2026-10-02 09:00:00+00:00"),)),
        ("2026-10-01", (("Whole milk", 1.0, "2026-10-01 08:00:00+00:00"),
                        ("Chicken breast", 1.0, "2026-10-01 10:00:00+00:00"),)),
    ))
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Macros", "Muscle groups", "Weight", "Exit")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros (index 2)
    app.check("macros menu", "═[Macros]", "items", "logs", "back")
    app.send("\x1b[B\r")                       # -> Macro logs (index 1)
    app.send("\x1b[B\x1b[B\x1b[B\r")               # history (index 3)
    # Each date row carries its day's resolved calories and protein — bare
    # quantities, calories first — so the totals are legible before opening
    # the log.
    app.check("log picker", "═[Select date]", "type to filter",
              "2026/10/02 · 320kcal | 60g protein",
              "2026/10/01 · 220kcal | 33g protein")
    # The picker lists the most recent log at the top — the show-sessions
    # order, not the oldest-first the domain returns.
    rows = [row.strip() for row in app.grid()]
    if rows.index("2026/10/02 · 320kcal | 60g protein") > rows.index("2026/10/01 · 220kcal | 33g protein"):
        raise SystemExit("FAIL: the log picker should list the newest date first")
    app.send("2026/10/02\r")                   # filter to the newest log, pick it
    app.check("log options", "═[Macro log for 2026/10/02]", "info", "add item", "new item", "delete item", "add note", "show notes", "mark as cheat", "delete log", "back")
    app.send("\r")                             # info (index 0)
    app.check("info: totals then items",
              "Macro log for 2026/10/02:",
              "  Fat: 10 g (of which saturates: 2 g)",
              "  Carbs: 0 g (of which sugars: 0 g)",
              "  Protein: 60 g",
              "  Calories: 320 kcal",
              "Items:", "  2 × Chicken breast")
    app.send("\x1b[B\r")                       # add item (index 1)
    app.check("add item reuses the item picker", "═[Select item]", "type to filter")
    app.send("milk\r")                         # filter to Whole milk, pick it
    app.check("quantity field (show logs)", "═[Whole milk · Quantity]", "1")
    app.send("\r")                             # accept the default: one whole milk
    app.check("added onto the same date",
              "Logged 1 × 'Whole milk' on 2026/10/02.",
              "═[Macro log for 2026/10/02]", "info")
    app.send("\x1b[A\r")                       # info (index 0) again
    app.check("info: new items listed in creation order",
              "  Fat: 16 g (of which saturates: 4 g)",
              "  Carbs: 10 g (of which sugars: 5 g)",
              "  Protein: 63 g",
              "  Calories: 380 kcal",
              "  2 × Chicken breast",          # logged at 09:00 ...
              "  1 × Whole milk")              # ... before the milk just added
    app.send("\x1b[B\x1b[B\x1b[B\x1b[B\x1b[B\x1b[B\x1b[B\r")   # delete log (index 7, below mark as cheat)
    app.check("delete prompt defaults to No", "Delete macro log for 2026/10/02?", "Yes", "No")
    app.send("\r")                             # No (the default): the log stays
    app.check("declined delete keeps the log", "═[Macro log for 2026/10/02]", "info", "delete")
    app.send("\r")                             # delete again (highlight held on it)
    app.check("delete prompt (2nd)", "Delete macro log for 2026/10/02?", "Yes", "No")
    app.send("\x1b[A\r")                       # Yes: up to it, delete the log
    app.check("deleted, back at the picker",
              "Deleted macro log for 2026/10/02",
              "═[Select date]", "2026/10/01 · 220kcal | 33g protein")
    # The deleted date is gone as a picker row — earlier history lines about
    # it remain, so compare the row's whole text rather than substring.
    rows = [row.strip() for row in app.grid()]
    if any(row.startswith("2026/10/02") for row in rows):
        raise SystemExit("FAIL: a deleted log's date should leave the picker")
    app.close()

    con = sqlite3.connect(DB)
    gone = con.execute("SELECT COUNT(*) FROM macro_logs WHERE date = '2026-10-02'").fetchone()[0]
    gone_inclusions = con.execute(
        "SELECT COUNT(*) FROM macro_log_inclusions mi"
        " JOIN macro_logs ml ON ml.id = mi.macro_log_id WHERE ml.date = '2026-10-02'").fetchone()[0]
    survivor = con.execute("SELECT COUNT(*) FROM macro_logs WHERE date = '2026-10-01'").fetchone()[0]
    survivor_inclusions = con.execute(
        "SELECT COUNT(*) FROM macro_log_inclusions mi"
        " JOIN macro_logs ml ON ml.id = mi.macro_log_id WHERE ml.date = '2026-10-01'").fetchone()[0]
    items_left = con.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    con.close()
    if gone != 0 or gone_inclusions != 0:
        raise SystemExit(f"FAIL: deleting the log should take its row and inclusions, got {gone}/{gone_inclusions}")
    if survivor != 1 or survivor_inclusions != 2:
        raise SystemExit(f"FAIL: the other day's log should survive untouched, got {survivor}/{survivor_inclusions}")
    if items_left != 2:
        raise SystemExit(f"FAIL: deleting a log must not touch its items, got {items_left}")
    print("ok   a log's info shows totals then items in creation order; add item extends the day; delete (No by default) removes only that log and its inclusions")
    print()

def macros_log_alignment_path():
    print("=== MACROS LOG ALIGNMENT: the history picker's protein readouts line up on one column whatever the day's calorie width ===")
    # Three days whose resolved calories labels differ in width — 1234kcal is
    # four digits wide, 320.25kcal is fractional, 60kcal is narrow. The field
    # holding calories is as wide as the longest of them (320.25kcal, 10
    # chars), then a ` | ` separates the pair, so every row's protein quantity
    # starts at the same column.
    seed_db(items=(
        ("Big meal", (0.0, 0.0, 0.0, 0.0, 90.0, 1234.0)),
        ("Weighted dip", (0.0, 0.0, 0.0, 0.0, 12.5, 320.25)),
        ("Egg", (0.0, 0.0, 0.0, 0.0, 5.0, 60.0)),
    ), logs=(
        ("2026-10-03", (("Big meal", 1.0, "2026-10-03 09:00:00+00:00"),)),
        ("2026-10-02", (("Weighted dip", 1.0, "2026-10-02 09:00:00+00:00"),)),
        ("2026-10-01", (("Egg", 1.0, "2026-10-01 09:00:00+00:00"),)),
    ))
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Macros", "Muscle groups", "Weight", "Exit")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros (index 2)
    app.check("macros menu", "═[Macros]", "items", "logs", "back")
    app.send("\x1b[B\r")                       # -> Macro logs (index 1)
    app.send("\x1b[B\x1b[B\x1b[B\r")               # history (index 3)
    # Each row's calories are right-aligned into a field as wide as the
    # longest of them, then a pipe — the "g protein" suffix starts on the
    # same column on every row.
    app.check("wide calories", "2026/10/03 ·   1234kcal | 90g protein")
    app.check("fractional calories", "2026/10/02 · 320.25kcal | 12.5g protein")
    app.check("narrow calories", "2026/10/01 ·     60kcal | 5g protein")
    # The visible proof of alignment: whichever row, the protein quantity
    # (the trailing "N...g protein") starts at the same column — locating the
    # quantity proper, not the "g protein" suffix, which each value's own
    # width shifts.
    rows = [row.strip() for row in app.grid()]
    protein_start = None
    for date in ("2026/10/03", "2026/10/02", "2026/10/01"):
        row = next(r for r in rows if r.startswith(date))
        col = re.search(r"[0-9.]*g protein$", row).start()
        if protein_start is None:
            protein_start = col
        elif col != protein_start:
            raise SystemExit(f"FAIL: {date}'s protein readout starts at column {col}, other rows at {protein_start}")
    app.close()
    print("ok   the picker's protein readouts share one column across differently wide calorie totals")
    print()

def macros_log_notes_path():
    print("=== MACROS LOG NOTES PATH: add a note, see it in the info, edit it in its note options, then delete it (No-defaulted) ===")
    seed_db(items=(
        ("Chicken breast", (4.0, 1.0, 0.0, 0.0, 30.0, 160.0)),
    ), logs=(
        ("2026-10-02", (("Chicken breast", 1.0, "2026-10-02 09:00:00+00:00"),)),
    ))
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Macros", "Muscle groups", "Weight", "Exit")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros (index 2)
    app.check("macros menu", "═[Macros]", "items", "logs", "back")
    app.send("\x1b[B\r")                       # -> Macro logs (index 1)
    app.send("\x1b[B\x1b[B\x1b[B\r")               # history (index 3)
    app.send("2026/10/02\r")                   # filter to the day, pick it
    app.check("log options with the note actions",
              "═[Macro log for 2026/10/02]",
              "info", "add item", "new item", "delete item", "add note", "show notes", "mark as cheat", "delete log", "back")

    # Add a note: down four from info to "add note" (index 4), type the text.
    app.send("\x1b[B\x1b[B\x1b[B\x1b[B\r")
    app.check("add note prompt", "═[Add note]")
    app.send("Slept well\r")
    app.check("added, back on the log options", "Added note", "═[Macro log for 2026/10/02]")

    # The info now carries the note under its own Notes: heading, after the items.
    app.send("\x1b[A\x1b[A\x1b[A\x1b[A\r")           # info (index 0): up four from add note
    app.check("info shows the note",
              "Macro log for 2026/10/02:",
              "  Protein: 30 g", "  Calories: 160 kcal",
              "Items:", "  1 × Chicken breast",
              "Notes:", "  - Slept well")

    # Show notes: a filter picker over the day's notes; picking one opens the
    # note's own options screen (edit / delete / back), titled by its text.
    app.send("\x1b[B\x1b[B\x1b[B\x1b[B\x1b[B\r")     # show notes (index 5)
    app.check("notes picker", "═[Select note]", "type to filter", "Slept well")
    app.send("\r")                             # pick the note
    app.check("note options", "═[Slept well]", "edit", "delete", "back")

    # Edit it: clear the prefilled current text, type the new wording; the
    # prompt re-titles to the new text.
    app.send("\r")                             # edit (index 0)
    app.check("edit prompt prefilled", "═[Edit note]", "Slept well")
    app.send("\x7f" * 10 + "Slept badly\r")    # clear 'Slept well' (10 chars), rewrite it
    app.check("edited, re-titled", "Updated note", "═[Slept badly]", "edit", "delete", "back")

    # Back out, and the info reflects the edited wording.
    app.send("\x1b[B\x1b[B\r")                 # back (index 2) -> log options
    app.check("back at the log options", "═[Macro log for 2026/10/02]")
    app.send("\r")                             # info (index 0)
    app.check("info shows the edited note", "Notes:", "  - Slept badly")

    # Delete it: show notes again, pick, then a No-defaulted confirm that
    # leaves the note on "No" and removes it on an explicit "Yes".
    app.send("\x1b[B\x1b[B\x1b[B\x1b[B\x1b[B\r")     # show notes (index 5)
    app.check("notes picker (2nd)", "═[Select note]", "Slept badly")
    app.send("\r")                             # pick the edited note
    app.check("note options (2nd)", "═[Slept badly]", "edit", "delete", "back")
    app.send("\x1b[B\r")                       # delete (index 1)
    app.check("delete note confirm defaults to No", "Delete this note?", "Yes", "No")
    app.send("\r")                             # No (the default): the note stays
    app.check("declined delete stays on the note", "═[Slept badly]", "edit", "delete", "back")
    app.send("\r")                             # delete again (highlight held on it)
    app.check("delete note confirm (2nd)", "Delete this note?", "Yes", "No")
    app.send("\x1b[A\r")                       # Yes: up to it, delete the note
    app.check("deleted, back on the log options", "Deleted note", "═[Macro log for 2026/10/02]")

    # The info still renders (its notes are simply gone — the DB check below
    # proves it), and "show notes" now reports there are none rather than
    # opening an empty list.
    app.send("\r")                             # info (index 0)
    app.check("info after the delete", "Macro log for 2026/10/02:", "  Calories: 160 kcal")
    app.send("\x1b[B\x1b[B\x1b[B\x1b[B\x1b[B\r")     # show notes (index 5)
    app.check("show notes reports none left", "No notes on this date yet", "═[Macro log for 2026/10/02]")
    app.close()

    con = sqlite3.connect(DB)
    notes = con.execute("SELECT COUNT(*) FROM macro_log_notes").fetchone()[0]
    log_row = con.execute("SELECT COUNT(*) FROM macro_logs WHERE date = '2026-10-02'").fetchone()[0]
    inclusions = con.execute(
        "SELECT COUNT(*) FROM macro_log_inclusions mi"
        " JOIN macro_logs ml ON ml.id = mi.macro_log_id WHERE ml.date = '2026-10-02'").fetchone()[0]
    con.close()
    if notes != 0:
        raise SystemExit(f"FAIL: deleting the note should leave no macro_log_notes rows, got {notes}")
    if log_row != 1 or inclusions != 1:
        raise SystemExit(f"FAIL: deleting a note must not touch its log or items, got {log_row}/{inclusions}")
    print("ok   a note adds to the info's Notes: section, edits in place from its note options, and a No-defaulted delete removes it (and only it)")
    print()

def macros_log_delete_item_path():
    print("=== MACROS LOG DELETE-ITEM PATH: a filter picker removes one recorded use (duplicates by id); a day emptied of items keeps its row ===")
    # Two of the same item on one day — the table-exists-for-duplicates shape —
    # distinguishable only by quantity. Totals for the day: 3 × Chicken breast
    # + 1 × Whole milk.
    seed_db(items=(
        ("Chicken breast", (4.0, 1.0, 0.0, 0.0, 30.0, 160.0)),
        ("Whole milk", (4.0, 2.0, 5.0, 5.0, 3.0, 60.0)),
    ), logs=(
        ("2026-10-02", (("Chicken breast", 2.0, "2026-10-02 09:00:00+00:00"),
                        ("Whole milk", 1.0, "2026-10-02 10:00:00+00:00"),
                        ("Chicken breast", 1.0, "2026-10-02 18:00:00+00:00"),)),
    ))
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Macros", "Muscle groups", "Weight", "Exit")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros (index 2)
    app.check("macros menu", "═[Macros]", "items", "logs", "back")
    app.send("\x1b[B\r")                       # -> Macro logs (index 1)
    app.send("\x1b[B\x1b[B\x1b[B\r")               # history (index 3)
    app.check("date picker with the day's totals", "═[Select date]",
              "2026/10/02 · 540kcal | 93g protein")
    app.send("2026/10/02\r")                   # filter to the day, pick it
    app.check("log options", "═[Macro log for 2026/10/02]", "info", "add item", "new item", "delete item", "add note", "show notes", "mark as cheat", "delete log", "back")
    app.send("\x1b[B\x1b[B\x1b[B\r")           # delete item (index 3)
    # The picker rows read exactly like the info's "Items:" list, in creation
    # order — 2 × chicken at 09:00, milk at 10:00, then the second chicken at
    # 18:00.
    app.check("delete-item picker", "═[Select item to remove]", "type to filter",
              "2 × Chicken breast", "1 × Whole milk", "1 × Chicken breast")
    rows = [row.strip() for row in app.grid()]
    if not (rows.index("2 × Chicken breast") < rows.index("1 × Whole milk") < rows.index("1 × Chicken breast")):
        raise SystemExit("FAIL: the delete-item picker should list the day's items in creation order")
    app.send("1 × Chicken breast\r")           # filter to the qty-1 use, pick it
    app.check("remove confirm defaults to No", "Remove 1 × Chicken breast from 2026/10/02?", "Yes", "No")
    app.send("\r")                             # No (the default): the use stays
    app.check("declined removal keeps the item", "═[Macro log for 2026/10/02]", "delete item")
    app.send("\r")                             # delete item again (highlight held on it)
    app.check("delete-item picker (2nd)", "═[Select item to remove]", "1 × Chicken breast")
    app.send("1 × Chicken breast\r")
    app.check("remove confirm (2nd)", "Remove 1 × Chicken breast from 2026/10/02?", "Yes", "No")
    app.send("\x1b[A\r")                       # Yes: up to it, remove the use
    app.check("removed, back on the options",
              "Removed 1 × Chicken breast from 2026/10/02",
              "═[Macro log for 2026/10/02]")
    app.send("\x1b[A\x1b[A\x1b[A\r")           # info (index 0) — up three from delete item
    app.check("info reflects the removal: the qty-2 chicken and the milk survive",
              "  Fat: 16 g (of which saturates: 4 g)",
              "  Carbs: 10 g (of which sugars: 5 g)",
              "  Protein: 63 g",
              "  Calories: 380 kcal",
              "Items:",
              "  2 × Chicken breast",          # the 09:00 use ...
              "  1 × Whole milk")              # ... then the milk; the 18:00 use is gone
    rows = [row.strip() for row in app.grid()]
    if any(row == "1 × Chicken breast" for row in rows):
        raise SystemExit("FAIL: removing one use must not touch the other use of the same item")
    # Empty the day as far as removals will go, then prove the guard: a day
    # emptied of items keeps its log row, its picker row reading "nothing
    # recorded" — whole-day "delete" is the way to remove the date.
    app.send("\x1b[B\x1b[B\x1b[B\r")           # delete item again (index 3)
    app.send("Whole milk\r")                   # filter to the milk, pick it
    app.check("remove milk confirm", "Remove 1 × Whole milk from 2026/10/02?", "Yes", "No")
    app.send("\x1b[A\r")                       # Yes
    app.check("removed the milk", "Removed 1 × Whole milk from 2026/10/02", "═[Macro log for 2026/10/02]")
    app.send("\r")                             # delete item (highlight held on it)
    app.send("2 × Chicken breast\r")
    app.check("remove last item confirm", "Remove 2 × Chicken breast from 2026/10/02?", "Yes", "No")
    app.send("\x1b[A\r")                       # Yes
    app.check("removed the last item", "Removed 2 × Chicken breast from 2026/10/02", "═[Macro log for 2026/10/02]")
    app.send("\r")                             # delete item again: nothing left to remove
    app.check("empty day guard", "No items logged on this date yet", "═[Macro log for 2026/10/02]")
    app.send("\x1b")                           # Escape: back out to the date picker
    app.check("back at the picker", "═[Select date]", "2026/10/02 · nothing recorded")
    app.close()

    con = sqlite3.connect(DB)
    left = con.execute(
        "SELECT COUNT(*) FROM macro_log_inclusions mi"
        " JOIN macro_logs ml ON ml.id = mi.macro_log_id WHERE ml.date = '2026-10-02'").fetchone()[0]
    log_row = con.execute("SELECT COUNT(*) FROM macro_logs WHERE date = '2026-10-02'").fetchone()[0]
    items_left = con.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    con.close()
    if left != 0:
        raise SystemExit(f"FAIL: removing every item should empty the day, got {left} inclusions")
    if log_row != 1:
        raise SystemExit(f"FAIL: an emptied day keeps its log row, got {log_row}")
    if items_left != 2:
        raise SystemExit(f"FAIL: removing uses must not touch items, got {items_left}")
    print("ok   delete item removes exactly the picked use (duplicates by id, No by default); an emptied day keeps its row (listed as 'nothing recorded') and guards 'No items logged on this date yet'")
    print()

def macros_log_cheat_path():
    print("=== MACROS LOG CHEAT PATH: 'log cheat' describes and flags today; the log options toggle 'mark as cheat'/'mark as clean'; info and history show a red CHEAT ===")
    seed_db(items=(
        ("Chicken breast", (4.0, 1.0, 0.0, 0.0, 30.0, 160.0)),
    ))
    today_iso = date.today().isoformat()
    today_slashed = date.today().strftime("%Y/%m/%d")

    # "log cheat" (index 1, directly below "log item") asks for the cheat's
    # words — the blank answer is refused — then notes the description against
    # today and flags the day, both in one go, with no date ask (like "log
    # item", it targets today).
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Macros", "Muscle groups", "Weight", "Exit")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros (index 2)
    app.check("macros menu", "═[Macros]", "items", "logs", "back")
    app.send("\x1b[B\r")                       # -> Macro logs (index 1)
    app.send("\x1b[B\r")                       # log cheat (index 1, below log item)
    app.check("cheat description prompt", "═[Describe the cheat]")
    app.send("\r")                             # blank: a cheat needs words
    app.check("blank cheat refused", "The cheat needs a description", "═[Describe the cheat]")
    app.send("Slipped up\r")                   # describe it
    app.check("logged the cheat", "Logged cheat", "═[Macro logs]", "log item", "log cheat", "create log", "history", "back")
    app.close()

    con = sqlite3.connect(DB)
    cheat = con.execute("SELECT is_cheat FROM macro_logs WHERE date = ?", (today_iso,)).fetchone()
    notes = con.execute(
        "SELECT ml.is_cheat, mn.note FROM macro_logs ml"
        " JOIN macro_log_notes mn ON mn.macro_log_id = ml.id WHERE ml.date = ?",
        (today_iso,)).fetchall()
    con.close()
    if cheat != (1,):
        raise SystemExit(f"FAIL: logging a cheat should mark today's log is_cheat=1, got {cheat}")
    if notes != [(1, "Slipped up")]:
        raise SystemExit(f"FAIL: logging a cheat should note exactly its description against the flagged day, got {notes}")
    print("ok   'log cheat' refuses a blank description, notes it against today, and flags the day")

    # The history picker shows the cheat day as just CHEAT; picking it opens
    # the log options, whose toggle now reads "mark as clean", and whose info
    # heads with a red [CHEAT] after the date.
    app = App()
    app.check("main menu (2nd)", "═[Main menu]")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros
    app.send("\x1b[B\r")                       # -> Macro logs (index 1)
    app.send("\x1b[B\x1b[B\x1b[B\r")           # history (index 3)
    app.check("cheat day's row reads CHEAT", "═[Select date]", f"{today_slashed} · CHEAT")
    app.send(f"{today_slashed}\r")             # filter to today, pick it
    app.check("log options show the clean toggle",
              f"═[Macro log for {today_slashed}]",
              "info", "add item", "new item", "delete item", "add note", "show notes",
              "mark as clean", "delete log", "back")
    app.send("\r")                             # info (index 0)
    app.check("info heads with the cheat marker", f"Macro log for {today_slashed}: [CHEAT]")
    app.close()
    print("ok   a cheat day's history row reads CHEAT; its options toggle reads 'mark as clean'; its info heads [CHEAT]")

    # "mark as clean" clears the flag with no text ask; the picker row loses
    # its CHEAT (today has no items, so it reads "nothing recorded"), and the
    # toggle flips back to "mark as cheat".
    app = App()
    app.check("main menu (3rd)", "═[Main menu]")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros
    app.send("\x1b[B\r")                       # -> Macro logs (index 1)
    app.send("\x1b[B\x1b[B\x1b[B\r")           # history (index 3)
    app.send(f"{today_slashed}\r")             # pick today
    app.send("\x1b[B\x1b[B\x1b[B\x1b[B\x1b[B\x1b[B\r")  # mark as clean (index 6)
    app.check("cleared, back on the options", "Marked as clean", f"═[Macro log for {today_slashed}]", "mark as cheat")
    app.send("\x1b")                           # Escape: back to the date picker
    app.check("clean day reads nothing recorded", "═[Select date]", f"{today_slashed} · nothing recorded")
    app.close()

    con = sqlite3.connect(DB)
    cheat = con.execute("SELECT is_cheat FROM macro_logs WHERE date = ?", (today_iso,)).fetchone()
    con.close()
    if cheat != (0,):
        raise SystemExit(f"FAIL: 'mark as clean' should clear the cheat flag, got {cheat}")
    print("ok   'mark as clean' clears the flag with no text ask, and the picker row reverts")

    # "mark as cheat" from the options works exactly like "log cheat": a
    # required description noted and the flag set, so the day reads CHEAT again.
    app = App()
    app.check("main menu (4th)", "═[Main menu]")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros
    app.send("\x1b[B\r")                       # -> Macro logs (index 1)
    app.send("\x1b[B\x1b[B\x1b[B\r")           # history (index 3)
    app.send(f"{today_slashed}\r")             # pick today
    app.send("\x1b[B\x1b[B\x1b[B\x1b[B\x1b[B\x1b[B\r")  # mark as cheat (index 6)
    app.check("mark-as-cheat asks for words", "═[Describe the cheat]")
    app.send("Ate the cake\r")
    app.check("re-flagged, back on the options", "Marked as cheat", f"═[Macro log for {today_slashed}]", "mark as clean")
    app.send("\x1b")                           # Escape: back to the date picker
    app.check("cheat again on the history row", "═[Select date]", f"{today_slashed} · CHEAT")
    app.close()

    con = sqlite3.connect(DB)
    cheat = con.execute("SELECT is_cheat FROM macro_logs WHERE date = ?", (today_iso,)).fetchone()
    noted = con.execute(
        "SELECT COUNT(*) FROM macro_log_notes mn"
        " JOIN macro_logs ml ON ml.id = mn.macro_log_id"
        " WHERE ml.date = ? AND mn.note = 'Ate the cake'",
        (today_iso,)).fetchone()[0]
    con.close()
    if cheat != (1,):
        raise SystemExit(f"FAIL: re-flagging from the options should set is_cheat=1, got {cheat}")
    if noted != 1:
        raise SystemExit(f"FAIL: 'mark as cheat' should note the description like 'log cheat', got {noted}")
    print("ok   'mark as cheat' on the options notes the description and flags the day, like 'log cheat'")
    print()

def macros_add_item_path():
    print("=== MACROS ADD-ITEM PATH: create an item; blanks default to 0; duplicates refused ===")
    seed_db()
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Macros", "Muscle groups", "Weight", "Exit")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros (index 2)
    app.check("macros menu", "═[Macros]", "items", "logs", "back")
    app.send("\r")                             # -> Macro items (index 0)
    app.send("\x1b[B\r")                       # new item (index 1)
    app.check("add item type menu", "═[Create new item]", "plain item", "recipe item")
    app.send("\r")                             # plain item (index 0)
    app.check("item name prompt", "═[Item name]", "e.g. Milk")
    app.send("Whole milk\r")                   # name
    # Macros are entered the way a label lists them — totals first, then the
    # "of which" part: Total fat (g), Saturated fats (g), Total carbs (g),
    # Sugars (g).
    app.check("fat prompt", "═[Total fat (g)]", "blank = 0")
    app.send("5.9\r")                          # total fat
    app.check("saturated fats prompt", "═[Saturated fats (g)]", "blank = 0")
    app.send("2.3\r")                          # of which saturates
    app.check("carbs prompt with blank = 0 hint", "═[Total carbs (g)]", "blank = 0")
    app.send("\r")                             # carbs: blank default -> 0
    app.check("sugars prompt", "═[Sugars (g)]", "blank = 0")
    app.send("\r")                             # sugars: blank default -> 0
    app.check("protein prompt", "═[Protein (g)]", "blank = 0")
    app.send("3.3\r")                          # protein
    app.check("calories prompt", "═[Calories (kcal)]", "blank = 0")
    app.send("64\r")                           # calories
    app.check("added item, back at the items submenu", "Added item 'Whole milk'", "═[Macro items]", "show items", "new item", "back")
    # Esc from the items submenu backs up to the macros menu, and again
    # returns to the main menu, so the launched history holds the add as a
    # normal (non-framed) line.
    app.send("\x1b")
    app.check("items Esc backs to Macros", "═[Macros]", "items", "logs", "back")
    app.send("\x1b")
    app.check("macros Esc backs to main", "═[Main menu]")
    app.close()

    con = sqlite3.connect(DB)
    row = con.execute(
        "SELECT name, unsaturated_fats, saturated_fats, complex_carbohydrates,"
        " sugars, protein, calories"
        " FROM items WHERE name = 'Whole milk'").fetchone()
    con.close()
    # The unsaturated column stores the residual (fat − saturates); the exact
    # f64 difference matches the same Python subtraction, bit for bit.
    if row != ("Whole milk", 5.9 - 2.3, 2.3, 0.0, 0.0, 3.3, 64.0):
        raise SystemExit(f"FAIL: item row {row} != the entered macros with the unsaturated residual stored")
    print("ok   an item is created with the entered macros (total fat/carbs with their parts) and blanks stored as 0.0")

    # Part 2: a duplicate name is refused at the name field — before any macro
    # prompts — and abandoning the retry leaves the first item alone.
    app = App()
    app.check("main menu (2nd)", "═[Main menu]")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros
    app.check("macros menu (2nd)", "═[Macros]", "items", "logs", "back")
    app.send("\r")                             # -> Macro items (index 0)
    app.send("\x1b[B\r")                       # new item (index 1)
    app.check("add item type menu (2nd)", "═[Create new item]", "plain item", "recipe item")
    app.send("\r")                             # plain item (index 0)
    app.send("Whole milk\r")                   # the taken name
    app.check("duplicate refused at the name", "An item named 'Whole milk' already exists", "═[Item name]", "> Whole milk")
    app.send("\x1b")                           # Esc: abandon the retry
    app.check("abandon confirm", "Cancel adding this item?", "Yes", "No")
    app.send("\x1b[A\r")                       # Yes: up to it, cancel the add
    app.check("cancelled add, back at the items submenu", "═[Macro items]", "show items", "new item", "back")
    app.close()

    count = sqlite3.connect(DB).execute("SELECT COUNT(*) FROM items").fetchone()[0]
    if count != 1:
        raise SystemExit(f"FAIL: expected 1 item, got {count}")
    print("ok   a duplicate is refused before the macros, and cancelling the retry leaves one item")
    print()

def macros_add_recipe_item_path():
    print("=== MACROS ADD-RECIPE-ITEM PATH: compose an item from existing items; info mirrors a leaf with an ingredients list ===")
    seed_db(items=(
        ("Chicken breast", (4.0, 1.0, 0.0, 0.0, 30.0, 160.0)),
        ("Whole milk", (4.0, 2.0, 5.0, 5.0, 3.0, 60.0)),
    ))
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Macros", "Muscle groups", "Weight", "Exit")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros (index 2)
    app.check("macros menu", "═[Macros]", "items", "logs", "back")
    app.send("\r")                             # -> Macro items (index 0)
    app.send("\x1b[B\r")                       # new item (index 1)
    app.check("add item type menu", "═[Create new item]", "plain item", "recipe item")
    app.send("\x1b[B\r")                       # recipe item (index 1)
    app.check("recipe name prompt", "═[Recipe name]", "e.g. Sandwich")
    app.send("Chicken sandwich\r")             # name
    app.check("component picker", "═[Select item]", "type to filter",
              " Chicken breast", " Whole milk")
    app.send("\r")                             # pick Chicken breast (index 0)
    app.check("chicken quantity", "═[Chicken breast · Quantity]", "e.g. 0.5")
    app.send("2\r")                            # quantity factor
    app.check("add another prompt", "Add another item?", "Yes", "No")
    app.send("\r")                             # Yes (default): add another component
    app.check("second picker drops the chosen item", "═[Select item]", "type to filter", " Whole milk")
    app.send("\r")                             # pick Whole milk (index 0)
    app.check("milk quantity", "═[Whole milk · Quantity]", "e.g. 0.5")
    app.send("0.5\r")                          # quantity factor
    app.check("final add another prompt", "Add another item?", "Yes", "No")
    app.send("\x1b[B\r")                       # No: down to it, finish the recipe
    app.check("recipe created, lands on its options",
              "Added item 'Chicken sandwich'", "═[Chicken sandwich]",
              "info", "edit name", "edit ingredients", "add ingredient", "delete", "back")
    app.send("\r")                             # info (index 0)
    app.check("composite info mirrors a leaf, ingredients listed beneath",
              "Chicken sandwich:",
              "Fat: 13 g (of which saturates: 3 g)",
              "Carbs: 5 g (of which sugars: 2.5 g)",
              "Protein: 61.5 g", "Calories: 350 kcal",
              "Ingredients:", "2 × Chicken breast", "0.5 × Whole milk")
    app.send("\x1b[B\x1b[B\x1b[B\x1b[B\x1b[B\r")       # back (index 5, after add ingredient) -> macros menu
    app.check("back at the items submenu after recipe", "═[Macro items]", "show items", "new item", "back")
    app.close()

    con = sqlite3.connect(DB)
    # A composite's stored macros are all zero — its values are derived.
    row = con.execute(
        "SELECT unsaturated_fats, saturated_fats, complex_carbohydrates, sugars,"
        " protein, calories FROM items WHERE name = 'Chicken sandwich'").fetchone()
    if row != (0.0, 0.0, 0.0, 0.0, 0.0, 0.0):
        raise SystemExit(f"FAIL: composite row {row} != all-zero stored macros (derived-only)")
    rows = con.execute(
        "SELECT i.name, ri.quantity FROM item_reference ri"
        " JOIN items i ON i.id = ri.child_id"
        " JOIN items p ON p.id = ri.parent_id"
        " WHERE p.name = 'Chicken sandwich' ORDER BY i.name").fetchall()
    con.close()
    if rows != [("Chicken breast", 2.0), ("Whole milk", 0.5)]:
        raise SystemExit(f"FAIL: composition rows {rows} != [('Chicken breast', 2.0), ('Whole milk', 0.5)]")
    print("ok   a recipe stores zero macros and two quantity-scaled references, and info shows its resolved totals")

    # With nothing to compose yet, the recipe flow explains why up front.
    seed_db(items=())
    app = App()
    app.check("main menu (2nd)", "═[Main menu]")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros
    app.check("macros menu (2nd)", "═[Macros]", "items", "logs", "back")
    app.send("\r")                             # -> Macro items (index 0)
    app.send("\x1b[B\r")                       # new item (index 1)
    app.check("add item type menu (2nd)", "═[Create new item]", "plain item", "recipe item")
    app.send("\x1b[B\r")                       # recipe item
    app.check("recipe name prompt (2nd)", "═[Recipe name]", "e.g. Sandwich")
    app.send("Sandwich\r")                     # name
    app.check("no items to compose", "No items yet — add a plain item first", "═[Macro items]")
    app.close()
    print("ok   with no plain items stored, the recipe flow explains why it can't compose")
    print()

def macros_edit_item_name_path():
    print("=== MACROS EDIT-ITEM-NAME PATH: rename an item in place; a taken name is refused; the prompt tracks it ===")
    seed_db(items=(
        ("Milk", (3.6, 2.3, 4.7, 4.7, 3.3, 64.0)),
        ("Egg", (9.5, 3.1, 0.7, 0.7, 12.6, 143.0)),
    ))
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Macros", "Muscle groups", "Weight", "Exit")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros (index 2)
    app.check("macros menu", "═[Macros]", "items", "logs", "back")
    app.send("\r")                             # -> Macro items (index 0)
    app.send("\r")                             # show items (index 0)
    app.check("item picker", "Select item", "type to filter", " Egg", " Milk")
    app.send("\x1b[B\r")                       # pick Milk (index 1)
    app.check("item options", "═[Milk]", "info", "edit name", "delete", "back")
    app.send("\x1b[B\r")                       # edit name (index 1)
    app.check("new name prompt", "═[New name]", "> Milk")
    # Clear the prefilled current name (four Backspaces), then type a taken one.
    app.send("\x7f" * 4)
    app.send("Egg\r")
    app.check("duplicate refused on rename",
              "An item named 'Egg' already exists", "═[New name]", "> Egg")
    # Clear the retried name, then type a fresh one.
    app.send("\x7f" * 3)
    app.send("Cream\r")
    app.check("renamed, prompt tracks it",
              "Updated name of 'Milk' to 'Cream'", "═[Cream]", "info", "edit name", "delete", "back")
    # The re-ask keeps the highlight on "edit name" (where the rename was), so
    # move up to "info".
    app.send("\x1b[A\r")                       # info (index 0) under the new name
    app.check("info under new name", "Cream:",
              "Fat: 5.9 g (of which saturates: 2.3 g)")
    app.send("\x1b[B" * 9 + "\r")              # back (index 9, after the six macro edits) -> macros menu
    app.check("back at the items submenu after rename", "═[Macro items]", "show items", "new item", "back")
    app.close()

    con = sqlite3.connect(DB)
    names = [row[0] for row in con.execute("SELECT name FROM items ORDER BY name").fetchall()]
    con.close()
    if names != ["Cream", "Egg"]:
        raise SystemExit(f"FAIL: items {names} != renamed 'Milk'->'Cream' plus untouched 'Egg'")
    print("ok   an item renames in place, a duplicate is refused before any write, and the prompt tracks it")
    print()

def macros_edit_ingredients_path():
    print("=== MACROS EDIT-INGREDIENTS PATH: a composite's ingredients edit in place — quantity then delete; the last delete turns it back into a leaf ===")
    seed_db(items=(
        ("Chicken breast", (4.0, 1.0, 0.0, 0.0, 30.0, 160.0)),
        ("Whole milk", (4.0, 2.0, 5.0, 5.0, 3.0, 60.0)),
        ("Chicken sandwich", (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)),
    ), composition=(
        ("Chicken sandwich", (("Chicken breast", 2.0), ("Whole milk", 0.5))),
    ))
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Macros", "Muscle groups", "Weight", "Exit")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros (index 2)
    app.check("macros menu", "═[Macros]", "items", "logs", "back")
    app.send("\r")                             # -> Macro items (index 0)
    app.send("\r")                             # show items (index 0)
    app.check("item picker", "Select item", "type to filter",
              " Chicken breast", " Chicken sandwich", " Whole milk")
    app.send("\x1b[B\r")                       # pick Chicken sandwich (index 1)
    app.check("composite options offer edit ingredients", "═[Chicken sandwich]",
              "info", "edit name", "edit ingredients", "add ingredient", "delete", "back")
    grid = app.grid()
    if any("edit protein" in row for row in grid):
        raise SystemExit("FAIL: a composite's macros are derived-only, so it must not offer per-macro edits")
    app.send("\x1b[B\x1b[B\r")                 # edit ingredients (index 2)
    app.check("ingredient picker lists both", "═[Select ingredient]", "type to filter",
              " Chicken breast", " Whole milk")
    app.send("\r")                             # pick Chicken breast (index 0)
    app.check("ingredient menu", "═[Chicken breast]", "edit quantity", "delete", "back")
    app.send("\r")                             # edit quantity (index 0)
    app.check("quantity field prefilled with the current factor",
              "═[Chicken breast · Quantity]", "> 2")
    app.send("\x7f\x7f")                       # clear the prefilled "2"
    app.send("3\r")                            # the new factor
    app.check("quantity updated, back at the picker",
              "Updated 3 × Chicken breast in 'Chicken sandwich'",
              "═[Select ingredient]", " Chicken breast", " Whole milk")
    app.send("\x1b[B\r")                       # pick Whole milk (index 1)
    app.check("milk ingredient menu", "═[Whole milk]", "edit quantity", "delete", "back")
    app.send("\x1b[B\r")                       # delete (index 1)
    app.check("delete confirm", "Remove Whole milk from 'Chicken sandwich'?", "Yes", "No")
    app.send("\x1b[A\r")                       # Yes: up to it (default No)
    app.check("ingredient removed, picker re-lists the rest",
              "Removed Whole milk from 'Chicken sandwich'",
              "═[Select ingredient]", " Chicken breast")
    grid = app.grid()
    if any(row.strip() == "Whole milk" for row in grid):
        raise SystemExit("FAIL: the deleted ingredient must not remain in the picker")
    app.send("\x1b")                           # Esc: back to the item options
    app.check("back on the composite options", "═[Chicken sandwich]", "edit ingredients")
    # The re-ask keeps the highlight on "edit ingredients" (where the flow
    # returned), so move up two to "info".
    app.send("\x1b[A\x1b[A\r")                 # info (index 0)
    app.check("composite info reflects the edits",
              "Chicken sandwich:",
              "Fat: 15 g (of which saturates: 3 g)",
              "Carbs: 0 g (of which sugars: 0 g)",
              "Protein: 90 g", "Calories: 480 kcal",
              "Ingredients:", "3 × Chicken breast")
    app.send("\x1b[B\x1b[B\x1b[B\x1b[B\x1b[B\r")       # back (index 5, after add ingredient) -> macros menu
    app.check("back at the items submenu after edits", "═[Macro items]", "show items", "new item", "back")
    app.close()

    con = sqlite3.connect(DB)
    rows = con.execute(
        "SELECT i.name, ri.quantity FROM item_reference ri"
        " JOIN items i ON i.id = ri.child_id"
        " JOIN items p ON p.id = ri.parent_id"
        " WHERE p.name = 'Chicken sandwich' ORDER BY i.name").fetchall()
    con.close()
    if rows != [("Chicken breast", 3.0)]:
        raise SystemExit(f"FAIL: composition rows {rows} != [('Chicken breast', 3.0)]")
    print("ok   quantity edits a factor in place and delete drops one ingredient — the DB holds exactly the 3 × Chicken breast that info displays")

    # Part 2: delete the final ingredient — the composite turns back into a
    # leaf, its options re-ask without "edit ingredients", and the DB holds no
    # references at all (the harness's absence proof, since check is presence
    # only).
    seed_db(items=(
        ("Chicken breast", (4.0, 1.0, 0.0, 0.0, 30.0, 160.0)),
        ("Whole milk", (4.0, 2.0, 5.0, 5.0, 3.0, 60.0)),
        ("Chicken sandwich", (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)),
    ), composition=(
        ("Chicken sandwich", (("Chicken breast", 2.0),)),
    ))
    app = App()
    app.check("main menu (2nd)", "═[Main menu]")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros
    app.send("\r")                             # -> Macro items (index 0)
    app.send("\r")                             # show items (index 0)
    app.check("item picker (2nd)", "Select item", "type to filter", " Chicken sandwich")
    app.send("\x1b[B\r")                       # pick Chicken sandwich (index 1)
    app.check("composite options (2nd)", "═[Chicken sandwich]", "edit ingredients")
    app.send("\x1b[B\x1b[B\r")                 # edit ingredients (index 2)
    app.check("ingredient picker (2nd)", "═[Select ingredient]", " Chicken breast")
    app.send("\r")                             # pick Chicken breast (index 0)
    app.check("ingredient menu (2nd)", "═[Chicken breast]", "edit quantity", "delete", "back")
    app.send("\x1b[B\r")                       # delete (index 1)
    app.check("delete confirm (2nd)", "Remove Chicken breast from 'Chicken sandwich'?", "Yes", "No")
    app.send("\x1b[A\r")                       # Yes: up to it (default No)
    app.check("last delete logs no ingredients left and re-asks as a leaf",
              "Removed Chicken breast from 'Chicken sandwich'",
              "No ingredients left",
              "═[Chicken sandwich]", "info", "edit name", "edit protein", "delete", "back")
    grid = app.grid()
    if any("edit ingredients" in row for row in grid):
        raise SystemExit("FAIL: a leaf must not offer 'edit ingredients' after its last ingredient is deleted")
    # The re-ask kept the highlight where the flow left (index 2, once "edit
    # ingredients"); in the shrunken-to-leaf list that index now sits on "edit
    # saturated fats" (the third option), so move up two to "info".
    app.send("\x1b[A\x1b[A\r")                 # info (index 0)
    app.check("the now-leaf shows its stored (zero) macros", "Chicken sandwich:",
              "Fat: 0 g (of which saturates: 0 g)", "Protein: 0 g", "Calories: 0 kcal")
    app.send("\x1b[B" * 9 + "\r")              # back (index 9, leaf options) -> macros menu
    app.check("back at the items submenu (2nd)", "═[Macro items]")
    app.close()

    con = sqlite3.connect(DB)
    count = con.execute(
        "SELECT COUNT(*) FROM item_reference ir JOIN items p ON p.id = ir.parent_id"
        " WHERE p.name = 'Chicken sandwich'").fetchone()[0]
    con.close()
    if count != 0:
        raise SystemExit(f"FAIL: deleting the last ingredient must clear the item's references, got {count} rows")
    print("ok   deleting the final ingredient returns the item to a leaf: no refs in the DB, no 'edit ingredients' option, info shows the stored zero macros")
    print()

def macros_add_ingredient_path():
    print("=== MACROS ADD-INGREDIENT PATH: a composite folds a new item into its recipe — pick, quantity, added; only items not already inside are offered ===")
    # A composite plus two leaves not yet in it, and one item already inside —
    # the already-inside one and the composite itself must not be offered.
    seed_db(items=(
        ("Chicken breast", (4.0, 1.0, 0.0, 0.0, 30.0, 160.0)),
        ("Whole milk", (4.0, 2.0, 5.0, 5.0, 3.0, 60.0)),
        ("Sandwich", (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)),
        ("Egg", (9.5, 3.1, 0.7, 0.7, 12.6, 143.0)),
    ), composition=(
        # The recipe Chicken sandwich is already made of Chicken breast.
        ("Sandwich", (("Chicken breast", 2.0),)),
    ))
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Macros", "Muscle groups", "Weight", "Exit")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros (index 2)
    app.check("macros menu", "═[Macros]", "items", "logs", "back")
    app.send("\r")                             # -> Macro items (index 0)
    app.send("\r")                             # show items (index 0)
    app.check("item picker", "Select item", "type to filter",
              " Chicken breast", " Egg", " Sandwich", " Whole milk")
    app.send("Sandwich\r")                     # filter to it, pick it
    app.check("sandwich options carry add ingredient", "═[Sandwich]",
              "info", "edit name", "edit ingredients", "add ingredient", "delete", "back")

    # 1. Add Whole milk at 0.5. The picker offers only the two items not yet in
    # the recipe — the existing ingredient (Chicken breast) and the item itself
    # (Sandwich) are absent, proved by exact grid rows.
    app.send("\x1b[B" * 3 + "\r")              # add ingredient (index 3)
    app.check("add ingredient picker", "═[Select item]", "type to filter",
              " Egg", " Whole milk")
    grid = app.grid()
    if any(row.strip() == "Chicken breast" or row.strip() == "Sandwich" for row in grid):
        raise SystemExit("FAIL: the add picker must not offer the item itself or an existing ingredient")
    app.send("\x1b[B\r")                       # pick Whole milk (index 1)
    app.check("milk quantity", "═[Whole milk · Quantity]", "e.g. 0.5")
    app.send("0.5\r")
    app.check("whole milk folded in, back at the options",
              "Added 0.5 × Whole milk to 'Sandwich'", "═[Sandwich]", "add ingredient")

    # 2. Escape in the add picker adds nothing.
    app.send("\r")                             # add ingredient again (highlight held on it)
    app.check("add picker now offers only Egg", "═[Select item]", "type to filter", " Egg")
    app.send("\x1b")                           # Esc: back to the options
    app.check("escaped add, nothing written", "═[Sandwich]", "add ingredient")

    def composition_rows():
        con = sqlite3.connect(DB)
        rows = con.execute(
            "SELECT i.name, ri.quantity FROM item_reference ri"
            " JOIN items i ON i.id = ri.child_id"
            " JOIN items p ON p.id = ri.parent_id"
            " WHERE p.name = 'Sandwich' ORDER BY i.name").fetchall()
        con.close()
        return rows

    if composition_rows() != [("Chicken breast", 2.0), ("Whole milk", 0.5)]:
        raise SystemExit(f"FAIL: escaping the add must leave the recipe as-is, got {composition_rows()}")

    # 3. Add Egg: a blank quantity is refused with the add form's message, then
    # a valid factor lands it.
    app.send("\r")                             # add ingredient again
    app.send("\r")                             # pick Egg (the only row, index 0)
    app.check("egg quantity", "═[Egg · Quantity]", "e.g. 0.5")
    app.send("\r")                             # blank: refused
    app.check("blank quantity refused", "Enter a number greater than 0",
              "═[Egg · Quantity]")
    app.send("1\r")
    app.check("egg folded in", "Added 1 × Egg to 'Sandwich'", "═[Sandwich]", "add ingredient")

    # 4. Info shows the grown recipe — its resolved totals and all three
    # ingredients — then leave via back (index 5, after add ingredient).
    app.send("\x1b[A\x1b[A\x1b[A\r")           # info (index 0)
    app.check("info lists the new ingredient",
              "Sandwich:",
              "  Fat: 25.6 g (of which saturates: 6.1 g)",
              "  Carbs: 6.4 g (of which sugars: 3.2 g)",
              "  Protein: 74.1 g",
              "  Calories: 493 kcal",
              "Ingredients:", "  2 × Chicken breast", "  0.5 × Whole milk", "  1 × Egg")
    app.send("\x1b[B" * 5 + "\r")              # back (index 5, after add ingredient) -> macros menu
    app.check("back at the items submenu after adding", "═[Macro items]", "show items", "new item", "back")
    app.close()

    if composition_rows() != [("Chicken breast", 2.0), ("Egg", 1.0), ("Whole milk", 0.5)]:
        raise SystemExit(f"FAIL: composition rows {composition_rows()} != the three expected ingredients")
    print("ok   a composite folds in a new item (pick, quantity, added); the picker never offers the item itself or an existing ingredient, and info reflects the grown recipe")
    print()

def macros_edit_macros_path():
    print("=== MACROS EDIT-MACROS PATH: a leaf's fat/carbs edit as totals with their parts kept in step; protein/calories edit directly ===")
    seed_db(items=(
        ("Milk", (3.6, 2.3, 4.7, 4.7, 3.3, 64.0)),
        ("Chicken breast", (4.0, 1.0, 0.0, 0.0, 31.0, 165.0)),
    ))
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Macros", "Muscle groups", "Weight", "Exit")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros (index 2)
    app.check("macros menu", "═[Macros]", "items", "logs", "back")
    app.send("\r")                             # -> Macro items (index 0)
    app.send("\r")                             # show items (index 0)
    app.check("item picker", "Select item", "type to filter", " Chicken breast", " Milk")
    app.send("\x1b[B\r")                       # pick Milk (index 1)
    # A leaf edits its complementary pairs as totals with the "of which" part
    # beside them (the label convention), then protein and calories alone.
    app.check("leaf options pair up fat and carbs", "═[Milk]",
              "info", "edit name", "edit fat", "edit saturated fats",
              "edit carbs", "edit sugars", "edit protein",
              "edit calories", "back")

    # 1. "edit fat" is prefilled with the current total (3.6 + 2.3). A total
    # below the stored part is refused, then a valid one derives the residual.
    app.send("\x1b[B\x1b[B\r")                 # edit fat (index 2)
    app.check("fat field prefilled with the total", "═[Total fat (g)]", "> 5.9")
    app.send("\x7f" * 3)                       # clear the prefilled "5.9"
    app.send("1\r")                            # less than the stored saturated fats
    app.check("a part over its total is refused",
              "Saturated fats can't be more than total fat", "═[Total fat (g)]", "> 1")
    app.send("\x7f")                           # clear the "1"
    app.send("6\r")
    app.check("fat updated, back on the options",
              "Updated fat of 'Milk' to 6", "═[Milk]", "back")

    # 2. "edit saturated fats" keeps the total and re-derives the residual.
    app.send("\x1b[B\r")                       # edit saturated fats (index 3)
    app.check("saturates field prefilled", "═[Saturated fats (g)]", "> 2.3")
    app.send("\x7f" * 3)                       # clear the prefilled "2.3"
    app.send("2\r")
    app.check("saturates updated in step with the total",
              "Updated saturated fats of 'Milk' to 2", "═[Milk]", "back")

    # 3. The carb pair likewise: total, then its part.
    app.send("\x1b[B\r")                       # edit carbs (index 4)
    app.check("carbs field prefilled with the total", "═[Total carbs (g)]", "> 9.4")
    app.send("\x7f" * 3)                       # clear the prefilled "9.4"
    app.send("10\r")
    app.check("carbs updated, back on the options",
              "Updated carbs of 'Milk' to 10", "═[Milk]", "back")
    app.send("\x1b[B\r")                       # edit sugars (index 5)
    app.check("sugars field prefilled", "═[Sugars (g)]", "> 4.7")
    app.send("\x7f" * 3)                       # clear the prefilled "4.7"
    app.send("5\r")
    app.check("sugars updated in step with the total",
              "Updated sugars of 'Milk' to 5", "═[Milk]", "back")

    # 4. Protein edits directly; a malformed entry is refused and re-asks.
    app.send("\x1b[B\r")                       # edit protein (index 6)
    app.check("protein field prefilled with the current value",
              "═[Protein (g)]", "> 3.3")
    app.send("\x7f" * 3)                       # clear the prefilled "3.3"
    app.send("abc\r")                          # not a number
    app.check("malformed macro refused", "Enter a number, or leave blank for 0",
              "═[Protein (g)]", "> abc")
    app.send("\x7f" * 3)                       # clear "abc"
    app.send("15\r")
    app.check("protein updated, back on the options",
              "Updated protein of 'Milk' to 15", "═[Milk]", "back")

    # 5. A cleared calories field reads as zero — the add form's "blank = 0"
    # convenience carried into a single-column editor (a cleared pair total
    # would instead be refused as a part over its total).
    app.send("\x1b[B\r")                       # edit calories (index 7)
    app.check("calories field prefilled", "═[Calories (kcal)]", "> 64")
    app.send("\x7f\x7f")                       # clear the prefilled "64"
    app.send("\r")                             # blank: default to 0
    app.check("blank reads as zero, back on the options",
              "Updated calories of 'Milk' to 0", "═[Milk]", "back")

    # 6. Info shows the pairs as totals with their parts (6 = 4 unsat + 2 sat,
    # 10 = 5 complex + 5 sugars), the edited protein, the zeroed calories.
    app.send("\x1b[A" * 7 + "\r")              # info (index 0): up from edit calories
    app.check("info reflects the edited pairs, the rest untouched",
              "Milk:",
              "Fat: 6 g (of which saturates: 2 g)",
              "Carbs: 10 g (of which sugars: 5 g)",
              "Protein: 15 g", "Calories: 0 kcal")
    app.send("\x1b[B" * 9 + "\r")              # back (index 9) -> macros menu
    app.check("back at the items submenu after edits", "═[Macro items]", "show items", "new item", "back")
    app.close()

    con = sqlite3.connect(DB)
    rows = {
        name: tuple(macros)
        for name, *macros in con.execute(
            "SELECT name, unsaturated_fats, saturated_fats, complex_carbohydrates,"
            " sugars, protein, calories FROM items")
    }
    con.close()
    # The residuals derive from the pairs (4 = 6 − 2, 5 = 10 − 5); round off the
    # float-subtraction tails when comparing.
    milk = tuple(round(x, 2) for x in rows["Milk"])
    if milk != (4.0, 2.0, 5.0, 5.0, 15.0, 0.0):
        raise SystemExit(f"FAIL: Milk row {milk} != (4.0, 2.0, 5.0, 5.0, 15.0, 0.0)")
    if rows["Chicken breast"] != (4.0, 1.0, 0.0, 0.0, 31.0, 165.0):
        raise SystemExit(f"FAIL: Chicken breast must be untouched, got {rows['Chicken breast']}")
    print("ok   fat/carbs edit as totals with their parts kept in step (a part over its total refused), blanks clear single macros to zero, the rest untouched")
    print()

def macros_show_items_path():
    print("=== MACROS SHOW-ITEMS PATH: browse items in the filter picker, view one's info, back out ===")
    seed_db(items=(
        ("Whole milk", (3.6, 2.3, 4.7, 4.7, 3.3, 64.0)),
        ("Chicken breast", (3.6, 1.0, 0.0, 0.0, 31.0, 165.0)),
    ))
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Macros", "Muscle groups", "Weight", "Exit")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros (index 2)
    app.check("macros menu", "═[Macros]", "items", "logs", "back")
    app.send("\r")                             # -> Macro items (index 0)
    app.send("\r")                             # show items (index 0)
    app.check("item picker", "Select item", "type to filter", " Chicken breast", " Whole milk")
    # Typing filters the list down like the exercise picker.
    app.send("milk")
    app.check("picker filters to milk", "> milk", " Whole milk")
    app.send("\r")                             # pick Whole milk
    app.check("item options", "═[Whole milk]", "info", "edit name", "delete", "back")
    app.send("\r")                             # info (index 0)
    app.check("item info framed", "Whole milk:",
              "  Fat: 5.9 g (of which saturates: 2.3 g)",
              "  Carbs: 9.4 g (of which sugars: 4.7 g)",
              "  Protein: 3.3 g", "  Calories: 64 kcal")
    app.send("\x1b[B" * 9 + "\r")              # back (index 9, after the six macro edits) -> macros menu
    app.check("back at the items submenu after info", "═[Macro items]", "show items", "new item", "back")
    app.close()
    print("ok   the picker lists the stored items, filters them, and the per-item info logs the totals in a box")

    # An empty items table offers no picker: a plain log line says so and the
    # screen stays put.
    seed_db(items=())
    app = App()
    app.check("main menu (2nd)", "═[Main menu]")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros
    app.send("\r")                             # -> Macro items (index 0)
    app.send("\r")                             # show items (index 0)
    app.check("no items yet", "No items yet — add one first", "═[Macro items]")
    app.close()
    print("ok   with no items stored, show items logs a hint and stays on the macros screen")
    print()

def macros_delete_item_path():
    print("=== MACROS DELETE-ITEM PATH: a lone item and a recipe delete; items used as ingredients or in logs are refused (with their use) until freed ===")
    # One lone leaf, one item referenced as a recipe's ingredient, one
    # unreferenced recipe, one item with a day's log on it. All four are seeds
    # the app can browse; the proof queries run with raw sqlite (db() only
    # exposes the workout tables).
    seed_db(items=(
        ("Alone", (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)),
        ("Ingredient", (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)),
        ("Recipe", (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)),
        ("Logged", (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)),
    ), composition=(
        ("Recipe", (("Ingredient", 2.0),)),
    ), logs=(
        ("2026-10-29", (("Logged", 1.0, "2026-10-29 09:00:00+00:00"),)),
    ))

    def items_left():
        con = sqlite3.connect(DB)
        names = [r[0] for r in con.execute("SELECT name FROM items ORDER BY name").fetchall()]
        refs  = con.execute("SELECT COUNT(*) FROM item_reference").fetchone()[0]
        incs  = con.execute("SELECT COUNT(*) FROM macro_log_inclusions").fetchone()[0]
        con.close()
        return names, refs, incs

    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Macros", "Muscle groups", "Weight", "Exit")
    app.send("\x1b[B\x1b[B\r")                 # -> Macros (index 2)
    app.check("macros menu", "═[Macros]", "items", "logs", "back")
    app.send("\r")                             # -> Macro items (index 0)
    app.send("\r")                             # show items (index 0)

    # 1. Delete the lone leaf "Alone": confirmed, gone, back on the macros menu.
    app.check("item picker", "Select item", "type to filter", " Alone",
              " Ingredient", " Logged", " Recipe")
    app.send("Alone\r")
    app.check("alone options", "═[Alone]", "info", "edit name", "delete", "back")
    app.send("\x1b[B" * 8 + "\r")              # delete (index 8, after the six macro edits)
    app.check("delete confirm", "Delete item 'Alone'?", "Yes", "No")
    app.send("\x1b[A\r")                       # Yes: up to it (default is No)
    app.check("deleted lone item", "Deleted item 'Alone'", "═[Macro items]", "show items", "new item", "back")
    names, refs, incs = items_left()
    if names != ["Ingredient", "Logged", "Recipe"] or refs != 1 or incs != 1:
        raise SystemExit(f"FAIL: deleting 'Alone' should leave the other three, got names={names} refs={refs} incs={incs}")

    # 2. "Ingredient" refuses: the recipe still holds it, so the app stays on
    # its options with a friendly line naming the only use.
    app.send("\r")                             # show items (index 0) again
    app.send("Ingredient\r")
    app.check("ingredient options", "═[Ingredient]", "info", "edit name", "delete", "back")
    app.send("\x1b[B" * 8 + "\r")              # delete (index 8)
    app.check("delete confirm (2nd)", "Delete item 'Ingredient'?", "Yes", "No")
    app.send("\x1b[A\r")
    app.check("ingredient refused",
              # The line wraps in the terminal, so assert its two fragments.
              "Can't delete item 'Ingredient' — it's used as an ingredient",
              "in 1 other item",
              "═[Ingredient]", "delete")
    app.send("\x1b")                           # Esc: back to the macros menu
    app.check("back at the items submenu after refusal", "═[Macro items]", "show items", "new item", "back")
    names, refs, incs = items_left()
    if names != ["Ingredient", "Logged", "Recipe"] or refs != 1:
        raise SystemExit(f"FAIL: refusal must not change anything, got names={names} refs={refs}")

    # 3. Delete the composite "Recipe": its own composition cascades away, and
    # that frees "Ingredient" for deletion later.
    app.send("\r")                             # show items (index 0) again
    app.send("Recipe\r")
    app.check("recipe options", "═[Recipe]", "info", "edit name", "edit ingredients", "add ingredient", "delete", "back")
    app.send("\x1b[B" * 4 + "\r")              # delete (index 4, after add ingredient)
    app.check("delete confirm (3rd)", "Delete item 'Recipe'?", "Yes", "No")
    app.send("\x1b[A\r")
    app.check("deleted recipe", "Deleted item 'Recipe'", "═[Macro items]", "show items", "new item", "back")
    names, refs, incs = items_left()
    if names != ["Ingredient", "Logged"] or refs != 0 or incs != 1:
        raise SystemExit(f"FAIL: deleting the recipe should cascade its composition, got names={names} refs={refs} incs={incs}")

    # 4. "Logged" refuses: a day's log still holds it.
    app.send("\r")                             # show items (index 0) again
    app.send("Logged\r")
    app.check("logged options", "═[Logged]", "info", "edit name", "delete", "back")
    app.send("\x1b[B" * 8 + "\r")              # delete (index 8)
    app.check("delete confirm (4th)", "Delete item 'Logged'?", "Yes", "No")
    app.send("\x1b[A\r")
    app.check("logged refused",
              "Can't delete item 'Logged' — it's used in 1 log",
              "═[Logged]", "delete")
    app.send("\x1b")                           # Esc: back to the macros menu
    app.check("back at the items submenu after log refusal", "═[Macro items]", "show items", "new item", "back")
    names, refs, incs = items_left()
    if names != ["Ingredient", "Logged"] or incs != 1:
        raise SystemExit(f"FAIL: refusal must not change anything, got names={names} incs={incs}")

    # 5. With the recipe gone, "Ingredient" is no longer referenced and now
    # deletes cleanly — only "Logged" (still in its day's log) remains.
    app.send("\r")                             # show items (index 0) again
    app.send("Ingredient\r")
    app.check("ingredient options (2nd)", "═[Ingredient]", "delete")
    app.send("\x1b[B" * 8 + "\r")              # delete (index 8)
    app.check("delete confirm (5th)", "Delete item 'Ingredient'?", "Yes", "No")
    app.send("\x1b[A\r")
    app.check("ingredient deleted once freed", "Deleted item 'Ingredient'", "═[Macro items]", "show items", "new item", "back")
    app.close()
    names, refs, incs = items_left()
    if names != ["Logged"] or refs != 0 or incs != 1:
        raise SystemExit(f"FAIL: only the logged item should remain, got names={names} refs={refs} incs={incs}")
    print("ok   lone leaves and recipes delete (the cascade freeing their ingredients); items used as ingredients or in logs are refused until freed")
    print()

def muscle_groups_path():
    print("=== MUSCLE GROUPS PATH: browse the seeded groups, view one's info, back out ===")
    seed_db()
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Macros", "Muscle groups", "Weight", "Exit")
    app.send("\x1b[B\x1b[B\x1b[B\x1b[B\r")           # Muscle groups (index 4, below Weight)
    # The plain (non-filtering) list: the 9-row Choice box shows the seeded
    # groups in name order; "Pecs" (index 11) starts below the fold, so assert
    # only what is visible initially — a top, middle and bottom row — and,
    # crucially, not "Pecs" yet (nor "Lats"/"Obliques", now also below the
    # fold).
    app.check("select muscle group", "═[Select muscle group]", "Abs", "Biceps",
              "Glutes", "Hip abductors", "Hip adductors", "Esc back")
    # The dedicated "Muscle groups" picker stays plain — no exercise counts.
    # (Only the exercise-selection pickers carry them.)
    grid = app.grid()
    if any("(" in row and "exercise" in row for row in grid):
        raise SystemExit("FAIL: the main muscle-groups picker must not show exercise counts")
    app.send("\x1b[B" * 11 + "\r")             # scroll down to Pecs (index 11)
    app.check("muscle group options", "═[Pecs]", "info", "back")
    app.send("\r")                             # info
    # The info section frames "Pecs:" over its description; the text wraps at
    # 60 columns, so assert the description's leading words, not the sentence.
    app.check("muscle group info", "Pecs:", "Chest muscles.")
    app.send("\x1b[B\r")                       # back -> group list
    app.check("back at group list", "═[Select muscle group]")
    app.send("\x1b")                           # Esc: back to the main menu
    app.check("back at main", "═[Main menu]", "Muscle groups")
    app.close()

    con = sqlite3.connect(DB)
    count = con.execute("SELECT COUNT(*) FROM muscle_group").fetchone()[0]
    con.close()
    if count != 18: raise SystemExit(f"FAIL: expected 18 seeded muscle groups, got {count}")
    print("ok   the list is browsable, info shows a group's name and description, and the rows are untouched")
    print()

def refs_for(exercise_id):
    """The exercise's muscle-group references as (name, stimulus), by id order —
    mirroring `MuscleGroupReference::for_exercise`'s ordering."""
    con = sqlite3.connect(DB)
    rows = con.execute(
        "SELECT g.name, r.stimulus_type FROM muscle_group_reference r"
        " JOIN muscle_group g ON g.id = r.muscle_group_id"
        " WHERE r.exercise_id = ? ORDER BY r.muscle_group_id", (exercise_id,)).fetchall()
    con.close()
    return rows

def exercise_muscle_groups_path():
    print("=== MUSCLE-GROUP REFERENCES PATH: cycle-pick an exercise's groups in the create flow and via options ===")
    # Part 1: create an exercise, cycle its muscle groups (Abs -> low,
    # Biceps -> medium), and try to save. A selection with no 'high' group is
    # refused — the error is logged and the picker re-asks with the selection
    # kept — so only a save with a primary mover succeeds.
    seed_db()
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Exit")
    app.send("\r")                                      # -> Exercises
    app.check("exercise menu", "═[Exercises]", "Browse exercises", "Add exercise", "Back")
    app.send("\x1b[B\r")                                    # Add exercise (index 1)
    app.send("Deadlift\r")                              # name
    app.send("hinge\r")                                 # description
    # The cycle picker appears after the description; Abs and Biceps are both
    # inside the 9 visible rows (groups are sorted by name).
    app.check("muscle group picker", "═[Muscle groups]", "type to filter", " Abs", " Biceps", "Space cycle")
    app.send(" ")                                       # Abs: unselected -> low
    app.check("abs low", "· low")
    app.send("\x1b[B")                                  # -> Biceps
    app.send(" ")                                       # Biceps: unselected -> low
    app.send(" ")                                       # Biceps: low -> medium
    app.check("biceps medium", "· medium")
    app.send("\r")                                      # try to save: no high group
    app.check("no high refused with a log line", "Must assign at least one 'high' stimulus muscle group")
    app.check("picker re-asks with the selection kept", "═[Muscle groups]", "· low", "· medium")
    app.send(" ")                                       # Biceps (the highlight was kept, not reset): medium -> high
    app.check("biceps raised to high", "· high")
    app.send("\r")                                      # save: now has a primary mover
    app.check("saved refs, back at exercises", "Saved 2 muscle group(s) for 'Deadlift'", "═[Exercises]")
    app.close()

    d = db()
    if "Deadlift" not in [n for _, n in d["exercises"]]:
        raise SystemExit("FAIL: Deadlift was not created")
    deadlift_id = [i for i, n in d["exercises"] if n == "Deadlift"][0]
    # One space on Biceps — the row the save was refused on — instead of on Abs
    # proves the highlight was kept: a reset-to-top cursor would have cycled Abs
    # (still no high, so the save below would have been refused again).
    if sorted(refs_for(deadlift_id)) != sorted([("Abs", "low"), ("Biceps", "high")]):
        raise SystemExit(f"FAIL: Deadlift refs are {refs_for(deadlift_id)}, expected Abs=low + Biceps=high")
    print("ok   create flow: a save with no 'high' group is refused with a log line and re-asks on the same row (Biceps), and one Space saves Abs=low + Biceps=high")

    # Part 2: Escape at the picker asks to cancel the whole add; No keeps the
    # in-progress selection, Yes deletes the fresh row and leaves nothing behind.
    seed_db()
    app = App()
    app.send("\r")                                      # -> Exercises
    app.send("\x1b[B\r")                                    # Add exercise (index 1)
    app.send("Row\r")                                   # name
    app.send("\r")                                      # empty description
    app.check("muscle group picker (2nd)", "═[Muscle groups]", "type to filter", " Abs", "Space cycle")
    app.send(" ")                                       # Abs: unselected -> low
    app.check("abs low (2nd)", "· low")
    app.send("\x1b")                                    # Esc: ask whether to cancel the add
    app.check("abandon confirm", "Cancel adding this exercise?", "Yes", "No")
    app.send("\r")                                      # No is the default: keep editing
    app.check("picker re-seeded with progress", "═[Muscle groups]", "· low")
    app.send("\x1b")                                    # Esc again
    app.check("abandon confirm (2nd)", "Cancel adding this exercise?", "Yes", "No")
    app.send("\x1b[A\r")                                # Yes: up to it, cancel the whole add
    app.check("cancelled add, back at exercises", "═[Exercises]")
    app.close()

    d = db()
    if any(n == "Row" for _, n in d["exercises"]):
        raise SystemExit("FAIL: cancelling the add must not leave the Row exercise behind")
    if sqlite3.connect(DB).execute("SELECT COUNT(*) FROM muscle_group_reference").fetchone()[0] != 0:
        raise SystemExit("FAIL: cancelling the add must not leave muscle_group_reference rows")
    print("ok   Esc at the picker: No preserves the selection, Yes cancels the whole add cleanly")

    # Part 3: amend via the per-exercise options menu (muscle groups, index 3) —
    # the same high rule as the create flow applies: a save with no 'high'
    # group is refused (log line, re-ask on the same row), then saving writes
    # the references, re-opening prefills them, and a later save replaces the
    # earlier selection (not appends to it).
    seed_db()
    app = App()
    app.send("\r")                                      # -> Exercises
    app.send("\r\r")                              # Browse exercises -> submenu -> all exercises
    app.send("\r")                                      # pick Bench press (index 0)
    app.check("exercise options", "═[Bench press]", "edit muscle groups", "delete")
    app.send("\r")                                      # info: no refs yet
    app.check("info shows none assigned", "Muscle groups:", "none assigned")
    app.send("\x1b[B" * 3 + "\r")                       # muscle groups (index 3)
    app.check("muscle group picker (3rd)", "═[Muscle groups]", "type to filter", " Abs", "Space cycle")
    app.send(" ")                                       # Abs: unselected -> low
    app.send("\r")                                      # try to save: no high group
    app.check("edit refused with a log line", "Must assign at least one 'high' stimulus muscle group")
    app.check("edit picker re-asks on the row", "═[Muscle groups]", "· low")
    app.send("  ")                                      # Abs (the row the save was refused on): low -> medium -> high
    app.check("abs high via edit", "· high")
    app.send("\r")                                      # save
    app.check("saved via options", "Saved 1 muscle group(s) for 'Bench press'")
    app.send("\r")                                      # edit muscle groups again (still highlighted)
    app.check("picker prefilled from the saved refs", "· high")
    app.send("\x1b[B")                                  # -> Biceps
    app.send("   ")                                     # Biceps: unselected -> low -> medium -> high
    app.send("\x1b[A")                                  # -> Abs (back up)
    app.send(" ")                                       # Abs: high -> None (removed)
    app.send("\r")                                      # save (replaces the previous selection: Biceps only)
    app.check("saved replaced selection", "Saved 1 muscle group(s) for 'Bench press'")
    app.send("\x1b[A" * 3 + "\r")                       # info: up to it (edit muscle groups stays highlighted)
    app.check("info lists the replaced group", "Muscle groups:", " Biceps", "· high")
    app.close()

    if sorted(refs_for(1)) != [("Biceps", "high")]:
        raise SystemExit(f"FAIL: Bench press refs are {refs_for(1)}, expected only Biceps=high")
    print("ok   options menu: a no-'high' edit save is refused and re-asks on the row, then Abs=high saves, prefills, and is replaced by Biceps=high (not appended) — info lists the assigned groups ('none assigned' when none)")
    print()

    # Part 4: browse exercises by muscle group. Bench press (id 1) references
    # Lats (id 2, high); Squat (id 2) references Pecs (id 1, high) — group ids
    # match the seed's insertion order. The picker lists only groups that an
    # exercise trains as a primary mover, each with its count, so a group with
    # no exercises — like Abs — never appears. Row (id 3) has no references at
    # all, so it lands under the synthetic "Unassigned" row with its own count.
    seed_db(exercises=(("Bench press", "flat barbell press"), ("Squat", "back squat"),
                       ("Row", "bent over row")))
    con = sqlite3.connect(DB)
    con.execute(
        "INSERT INTO muscle_group_reference (exercise_id, muscle_group_id, stimulus_type) "
        "VALUES (1, 2, 'high'), (2, 1, 'high')"
    )
    con.commit(); con.close()
    app = App()
    app.send("\r")                                      # -> Exercises
    app.check("exercise menu (by-group)", "═[Exercises]", "Browse exercises", "Add exercise", "Back")
    app.send("\r")                                      # Browse exercises (index 0) -> submenu
    app.check("submenu in the exercises flow", "═[Select exercise]", "all exercises",
              "exercises by muscle group")
    app.send("\x1b")                                    # Esc off the submenu: back to the exercises menu
    app.check("esc drops back to the exercises menu", "═[Exercises]", "Browse exercises", "Back")
    app.send("\r\x1b[B\r")                              # Browse -> submenu -> exercises by muscle group (index 1)
    app.check("group picker lists groups with exercises and Unassigned",
              "═[Select muscle group]", "type to filter", " Lats (1 exercise)",
              " Pecs (1 exercise)", " Unassigned (1 exercise)", "Esc back")
    grid = app.grid()
    if any(" Abs" in row for row in grid):
        raise SystemExit("FAIL: a group no exercise trains as a primary mover must not appear in the picker")
    app.send("\r")                                      # Lats (index 0)
    app.check("filtered exercise list", "Select exercise · Lats", "type to filter", " Bench press")
    app.send("\r")                                      # pick Bench press
    app.check("landed on Bench press options", "═[Bench press]", "edit muscle groups", "delete")
    app.send("\x1b")                                    # Esc off the options: back to the exercises menu
    app.check("back at the exercises menu (by-group)", "═[Exercises]", "Browse exercises", "Back")
    app.send("\r\x1b[B\r")                              # Browse -> submenu -> exercises by muscle group
    app.send("un")                                      # the category step filters like the exercise step
    app.check("typing narrows the categories", "═[Select muscle group]", "> un",
              " Unassigned (1 exercise)")
    grid = app.grid()
    if any(" Lats" in row or " Pecs" in row for row in grid):
        raise SystemExit("FAIL: filtering the categories must hide the non-matching rows")
    app.send("\r")                                      # pick Unassigned
    app.check("unassigned exercise list", "Select exercise · Unassigned", "type to filter", " Row")
    app.send("\r")                                      # pick Row
    app.check("landed on Row options", "═[Row]", "edit muscle groups", "delete")
    app.close()
    print("ok   by muscle group: the picker lists groups with exercises (with their counts) and the unassigned row (only when it holds an exercise), the category lists filter, and picking one opens its options")
    print()

def weight_path():
    print("=== WEIGHT PATH: log a weigh-in (and a backdate), same-day warning, show logs, modify, delete, 7-day graph ===")
    seed_db()
    today_slashed = date.today().strftime("%Y/%m/%d")
    today_dashed = date.today().strftime("%Y-%m-%d")
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Macros", "Muscle groups", "Weight", "Exit")
    app.send("\x1b[B" * 3 + "\r")                     # Weight (index 3, above Muscle groups)
    app.check("weight menu", "═[Weight]", "log weight", "show logs", "show graph", "back")
    # show logs with nothing yet says so and returns to the weight menu
    app.send("\x1b[B\r")                              # show logs (index 1)
    app.check("no weigh-ins", "No weigh-ins yet — log one first", "═[Weight]")
    # with nothing stored, show graph explains before even asking the span
    app.send("\x1b[B\x1b[B\r")                        # show graph (index 2)
    app.check("graph empty before any weigh-in", "No weigh-ins yet — log one first",
              "═[Weight]", "log weight", "show logs", "show graph", "back")
    # log today's weigh-in: date prefilled, Enter accepts it, then the weight
    app.send("\r")                                    # log weight (index 0)
    app.check("log-date field", "Log date (YYYY/MM/DD)", today_slashed)
    app.send("\r")                                    # accept today's date
    app.check("weight field", "Weight (kg)", "e.g. 82.5")
    app.send("82.25\r")
    app.check("logged today", f"Logged 82.25 kg on {today_slashed}", "═[Weight]", "log weight", "show logs", "show graph", "back")
    # log again today -> warning; No (the default) records nothing
    app.send("\r")                                    # log weight
    app.send("\r")                                    # accept today's date
    app.send("82.2\r")
    app.check("same-day warning declines", f"A weight log already exists for {today_slashed}. Log anyway?", "No")
    app.send("\r")                                    # No (the default): nothing recorded
    app.check("nothing recorded", "═[Weight]", "log weight", "show logs", "show graph", "back")
    # log again today -> an explicit Yes records a second entry
    app.send("\r")                                    # log weight
    app.send("\r")                                    # accept today's date
    app.send("82.5\r")
    app.check("same-day warning accepts", "Log anyway?")
    app.send("\x1b[A\r")                              # Yes: record it anyway
    app.check("logged again", f"Logged 82.5 kg on {today_slashed}")
    # a backdated weigh-in: clear the prefilled date (10 chars) and type an old day
    app.send("\r")                                    # log weight
    app.send("\x7f" * 10 + "2020/06/15\r")            # clear the prefilled date, then backdate
    app.send("83.25\r")
    app.check("logged backdate", "Logged 83.25 kg on 2020/06/15")
    # show logs: newest first — today's two entries, then the older backdate
    app.send("\x1b[B\r")                              # show logs (index 1)
    app.check("logs picker", "═[Select weigh-in]", today_slashed, "82.5 kg", "82.25 kg")
    app.check("history backdate", "2020/06/15", "83.25 kg")
    app.send("\r")                                    # pick the top row: today's latest (82.5)
    app.check("entry options", "═[Weight log ", "· 82.5 kg", "modify weight", "delete", "back")
    # modify the weight: clear the prefilled 82.5 and type a correction
    app.send("\r")                                    # modify weight (index 0)
    app.check("modify prefilled", "Weight (kg)", "82.5")
    app.send("\x7f" * 4 + "81.75\r")
    app.check("modified", "Updated weight to 81.75 kg.", "· 81.75 kg")
    # delete it: No-defaulted confirm, then an explicit Yes
    app.send("\x1b[B\r")                              # delete (index 1)
    app.check("delete confirm", "Delete", "81.75 kg", "No")
    app.send("\x1b[A\r")                              # Yes: delete it
    app.check("deleted", "Deleted the weight log.")
    app.check("back at the picker", "═[Select weigh-in]", "82.25 kg", "83.25 kg")
    # (The deleted 81.75 kg can't be asserted absent from the grid: the
    # history area above the picker still shows the "Updated/Delete … 81.75 kg"
    # log lines. The DB assertions at the end prove the row is gone.)
    app.send("\x1b")                                  # Esc: back to the weight menu
    app.check("back at weight menu", "═[Weight]", "log weight", "show logs", "show graph", "back")
    # the weight-over-time graph: the span field defaults to the data's span
    # (the backdate makes it far longer than the row), capped by the row width,
    # and Enter accepts it
    app.send("\x1b[B\x1b[B\r")                        # show graph (index 2)
    app.check("graph span field", "Graph span (days)")
    app.send("\r")                                    # accept the prefilled default
    graph_days = min(App.W - 7, (date.today() - date(2020, 6, 15)).days + 1)
    app.check("graph title", f"Weight over last {graph_days} days (kg) - 7 day average")
    app.check("graph bar drawn", "█")
    # The only in-window weigh-in is today's, so every other plotted day draws
    # the red missing-day marker (`░`, the ASCII-176 light shade) at full plot
    # height — the forgot-to-weigh indicator renders into the history area.
    app.check("graph missing-day markers", "░")
    # Only today's 82.25 falls in the window — the 2020/06/15 backdate is far
    # outside it — so today's trailing-7-day average (82.25) is the one bar,
    # and the axis caption spans the window's first date to today.
    window_start = (date.today() - timedelta(days=graph_days - 1)).strftime("%Y/%m/%d")
    app.check("graph axis caption", window_start, today_slashed)
    app.check("graph axis tick markers", "┬")
    app.check("back at weight menu after graph", "═[Weight]", "log weight", "show logs", "show graph", "back")
    app.send("\x1b")                                  # Esc: back to the main menu
    app.check("back at main", "═[Main menu]", "Weight")
    app.close()

    con = sqlite3.connect(DB)
    rows = con.execute("SELECT date, weight_kg FROM weight_measurements ORDER BY date").fetchall()
    count = con.execute("SELECT COUNT(*) FROM weight_measurements").fetchone()[0]
    con.close()
    if rows != [("2020-06-15", 83.25), (today_dashed, 82.25)]:
        raise SystemExit(f"FAIL: unexpected weight_measurements rows {rows}")
    if count != 2:
        raise SystemExit(f"FAIL: the declined duplicate and the deleted entry must leave exactly the two kept rows, got {count}")
    print("ok   weigh-ins log against a date and time, warn once per day, backdate, and modify/delete individually")
    print()

def wrap_path():
    print("=== WRAP PATH: a long description wraps word-aware, every row indented, the over-wide word hyphenated ===")
    # The description is long enough to fill several 60-column rows, and ends
    # with a single word (68 chars) wider than the row's 58 content columns —
    # so a real run must wrap it at word boundaries, keep the two-space indent
    # on every wrapped row, and break the over-wide word with a trailing
    # hyphen at the end of the row that splits it.
    long_word = "supercalifragilisticexpialidocious" * 2
    desc = ("This description is long enough to wrap onto several rows at the "
            "sixty-column test terminal, and it ends with one word wider than "
            "the row: " + long_word)
    seed_db(exercises=(("Bench press", desc),))
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Exit")
    app.send("\r")                                     # Exercises (index 0)
    app.check("exercises menu", "═[Exercises]", "Browse exercises", "Add exercise", "Back")
    app.send("\r")                                     # Browse exercises (index 0)
    app.check("submenu", "═[Select exercise]", "all exercises", "exercises by muscle group")
    app.send("\r")                                     # all exercises (index 0)
    app.check("exercise picker", "Select exercise", "Bench press")
    app.send("\r")                                     # pick Bench press
    app.check("exercise options", "═[Bench press]", "info", "edit name", "delete", "back")
    app.send("\r")                                     # info (index 0)
    app.check("info frames the wrapped description", "Bench press:", "  This description is long enough to wrap",
              "Muscle groups:", "  none assigned", "Personal records:", "  none yet")
    # The wrap invariants, asserted on the replayed grid directly rather than
    # whole-line needles, so a drift is caught as a real change: (1) every row
    # of the description — between the "Bench press:" and "Muscle groups:"
    # headings — keeps the two-space indent, never a flush-left continuation;
    # (2) the over-wide single word forces a break, so the row that splits it
    # ends with the trailing hyphen; (3) the word's tail sits on its own
    # further-indented row.
    lines = app.grid()
    try:
        start = next(i for i, r in enumerate(lines) if r.startswith("Bench press:"))
        end = next(i for i in range(start + 1, len(lines)) if "Muscle groups:" in lines[i])
        desc_rows = lines[start + 1:end]
    except StopIteration:
        app.diagnose(["Bench press:", "Muscle groups:"]); app.close(); sys.exit(1)
    if len(desc_rows) < 2:
        print(f"FAIL: the description should wrap onto several rows, got {desc_rows!r}")
        app.close(); sys.exit(1)
    stray = [row for row in desc_rows if not row.startswith("  ")]
    if stray:
        print(f"FAIL: description rows lost their indent: {stray!r}")
        app.close(); sys.exit(1)
    split_rows = [row for row in desc_rows if row.endswith("-")]
    if not split_rows:
        print(f"FAIL: the over-wide word should end a row with a hyphen, got {desc_rows!r}")
        app.close(); sys.exit(1)
    # The tail of the split word is a further wrapped row, still indented.
    if desc_rows[-1] == split_rows[-1] or not desc_rows[-1].startswith("  "):
        print(f"FAIL: the split word's tail should continue on an indented row, got {desc_rows!r}")
        app.close(); sys.exit(1)
    print(f"ok   description wraps onto {len(desc_rows)} indented rows; the over-wide word splits with a hyphen ({split_rows[-1]!r})")
    app.check("info leaves the options up", "═[Bench press]", "info", "edit name")
    app.send("\x1b")                                    # Esc: back to the exercise menu
    app.check("back at the exercises menu", "═[Exercises]", "Browse exercises", "Add exercise", "Back")
    app.close()
    print()

def text_edit_keys_path():
    print("=== TEXT EDIT KEYS PATH: Home/End move the caret in entry fields (front-insert and append) ===")
    seed_db()
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Exit")
    app.send("\r")                                      # -> Exercises
    app.check("exercise menu", "═[Exercises]", "Browse exercises", "Add exercise", "Back")
    app.send("\x1b[B\r")                                    # Add exercise (index 1)
    # The name is typed tail-first; Home then jumps the caret to the start so
    # "Dea" lands in front. Only a working Home yields "Deadlift" (a broken one
    # leaves "dliftDea").
    app.send("dlift")                                   # the tail of the name
    app.send("\x1b[H")                                  # Home: caret to the start
    app.send("Dea\r")                                   # front-insert -> "Deadlift"
    # The description is typed, then Home (to the start) and End (back past the
    # text): only a working End lets "!" append instead of front-inserting.
    app.send("hinge")                                   # description
    app.send("\x1b[H")                                  # Home: caret to the start
    app.send("\x1b[F")                                  # End: caret past the text
    app.send("!\r")                                     # append -> "hinge!"
    app.check("muscle group picker after the fields", "═[Muscle groups]", " Abs", "Space cycle")
    app.send("   ")                                     # Abs: unselected -> low -> medium -> high (a save needs a primary mover)
    app.send("\r")                                      # save the selection
    app.check("exercise saved with the edited name", "Saved 1 muscle group(s) for 'Deadlift'",
              "Deadlift:", "hinge!")
    app.close()

    con = sqlite3.connect(DB)
    row = con.execute("SELECT name, description FROM exercises WHERE name = 'Deadlift'").fetchone()
    con.close()
    if row != ("Deadlift", "hinge!"):
        raise SystemExit(f"FAIL: expected ('Deadlift', 'hinge!'), got {row}")
    print("ok   Home front-inserts in the name and End appends in the description")
    print()

def weight_default_path():
    print("=== WEIGHT DEFAULT PATH: the weight field prefills with the last weight used for that exercise ===")
    seed_db()
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Exit")
    app.send("\x1b[B\r")                                    # -> Sessions
    app.check("session menu", "═[Sessions]", "new session", "back")
    app.send("\x1b[B\r")                                          # new session
    app.check("new session lands on its options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]",
              "begin", "summary", "back")
    app.send("\r")                                          # begin (index 0)
    app.check("submenu", "═[Select exercise]", "all exercises", "exercises by muscle group")
    app.send("\r")                                          # all exercises (index 0)
    app.check("exercise picker", "Select exercise", " Bench press", " Squat")
    app.send("\r")                                          # pick Bench press
    # First set of the exercise: no last weight yet, so the field is empty
    # (the suggestion shows) and the weight still has to be typed.
    app.check("weight prompt", "═[Bench press · Weight (kg)]", "e.g. 100")
    app.send("100\r")                                       # weight
    app.send("5\r")                                         # reps
    app.send("\r")                                          # difficulty: easy (index 0)
    app.check("confirm set 1", "100kg x 5 (easy) - Add to session?", "Yes", "No")
    app.send("\r")                                          # Yes: commit the set
    app.check("first set logged", "100 kg × 5 · easy", "next set")
    app.send("\r")                                          # next set
    # The weight field now defaults to 100 — the last weight used — and Enter
    # accepts it without any typing.
    app.check("weight prefilled with the last weight", "═[Bench press · Weight (kg)]", "> 100")
    app.send("\r")                                          # accept the default weight
    app.send("6\r")                                         # reps
    app.send("\r")                                          # difficulty: easy (index 0)
    app.check("confirm set 2", "100kg x 6 (easy) - Add to session?", "Yes", "No")
    app.send("\r")                                          # Yes: commit the set
    app.check("second set accepted the default", "100 kg × 6 · easy", "exit session")
    # Backspace on the default edits it a character at a time: the right-most
    # digit goes first, leaving the rest to type onto — not a wholesale wipe.
    app.send("\r")                                          # next set
    app.check("weight prefilled again", "═[Bench press · Weight (kg)]", "> 100")
    app.send("\x7f")                                        # drop the trailing 0 -> "10"
    app.check("backspace drops one digit, not the default", "> 10")
    app.send("5\r")                                         # append to what remains: 105
    app.send("6\r")                                         # reps
    app.send("\r")                                          # difficulty: easy (index 0)
    app.check("confirm set 3", "105kg x 6 (easy) - Add to session?", "Yes", "No")
    app.send("\r")                                          # Yes: commit the set
    app.check("third set used the backspaced-and-typed weight", "105 kg × 6 · easy", "exit session")
    app.send("\x1b[B\x1b[B\x1b[B\x1b[B\r")                              # exit session (index 4)
    app.close()

    d = db()
    weights_reps = sorted((s[4], s[5]) for s in d["sets"])
    if weights_reps != [(100.0, 5), (100.0, 6), (105.0, 6)]:
        raise SystemExit(f"FAIL: expected the two 100 kg sets plus the backspaced-and-typed 105 kg one, got {weights_reps}")
    print("ok   the weight field prefills with the last weight: Enter accepts it, and Backspace edits it one digit at a time")
    print()

def confirm_set_path():
    print("=== CONFIRM SET PATH: a set is shown back and committed only on Yes; No re-enters the whole set ===")
    seed_db()
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Exit")
    app.send("\x1b[B\r")                                    # -> Sessions
    app.check("session menu", "═[Sessions]", "new session", "back")
    app.send("\x1b[B\r")                                          # new session
    app.check("new session lands on its options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]",
              "begin", "summary", "back")
    app.send("\r")                                          # begin (index 0)
    app.check("submenu", "═[Select exercise]", "all exercises", "exercises by muscle group")
    app.send("\r")                                          # all exercises (index 0)
    app.check("exercise picker", "Select exercise", " Bench press", " Squat")
    app.send("\r")                                          # pick Bench press
    # Set A typed but not confirmed: "No" must not write it.
    app.check("weight prompt", "═[Bench press · Weight (kg)]", "e.g. 100")
    app.send("100\r")                                       # weight
    app.send("5\r")                                         # reps
    app.check("difficulty prompt", "How tough was that?", "· How tough was that?", "could have done more", "pretty tough", "failure")
    app.send("\x1b[B\x1b[B\r")                              # difficulty: failure
    app.check("confirm set A", "100kg x 5 (failure) - Add to session?", "Yes", "No")
    app.send("\x1b[B\r")                                    # No: back to the beginning
    # Back at the start of the set form — and since nothing was committed, the
    # weight field has no default to show.
    app.check("re-entered at the weight", "═[Bench press · Weight (kg)]", "e.g. 100")
    app.send("110\r")                                       # the corrected weight
    app.send("5\r")                                         # reps
    app.send("\x1b[B\x1b[B\r")                              # difficulty: failure
    app.check("confirm set B", "110kg x 5 (failure) - Add to session?", "Yes", "No")
    app.send("\r")                                          # Yes: commit the set
    app.check("set logged", "110 kg × 5 · failure", "exit session")
    # Escape on the confirmation also cancels (nothing written): a second set
    # is entered but Esc'd at the confirmation.
    app.send("\r")                                          # next set
    app.check("weight prefilled", "═[Bench press · Weight (kg)]", "> 110")
    app.send("\x7f" * 3 + "120\r")                          # clear the prefilled 110, then the new weight
    app.send("6\r")                                         # reps
    app.send("\x1b[B\x1b[B\r")                              # difficulty: failure
    app.check("confirm set C", "120kg x 6 (failure) - Add to session?", "Yes", "No")
    app.send("\x1b")                                        # Esc cancels the set
    app.check("esc cancelled back at menu", "next set", "next exercise", "show exercise info", "exit session")
    app.send("\x1b[B\x1b[B\x1b[B\x1b[B\r")                              # exit session (index 4)
    app.close()

    d = db()
    sets = sorted((s[4], s[5], s[6]) for s in d["sets"])   # weight, reps, difficulty
    if sets != [(110.0, 5, "failure")]:
        raise SystemExit(f"FAIL: only the confirmed 110x5 set should exist, got {sets}")
    print("ok   No re-enters the set, Yes commits, Esc cancels — nothing unconfirmed is written")
    print()

def session_create_path():
    print("=== SESSION CREATE PATH: the performance menu's 'new exercise' adds an exercise mid-session and moves straight onto it ===")
    seed_db()
    app = App()
    app.check("main menu", "═[Main menu]", "Exercises", "Sessions", "Exit")
    app.send("\x1b[B\r")                                # -> Sessions
    app.check("session menu", "═[Sessions]", "new session", "back")
    app.send("\x1b[B\r")                                # new session
    app.check("new session options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]",
              "begin", "summary", "back")
    app.send("\r")                                      # begin (index 0)
    app.check("submenu", "═[Select exercise]", "all exercises", "exercises by muscle group")
    app.send("\r")                                      # all exercises (index 0)
    app.check("exercise picker", "Select exercise", " Bench press", " Squat")
    app.send("\r")                                      # pick Bench press
    # Log one set so the performance menu is up — the menu offers "new
    # exercise" right under "next exercise", to add one mid-workout.
    app.send("100\r")                                   # weight
    app.send("5\r")                                     # reps
    app.send("\x1b[B\x1b[B\r")                          # difficulty: failure
    app.check("confirm the first set", "100kg x 5 (failure) - Add to session?", "Yes", "No")
    app.send("\r")                                      # Yes: commit the set
    app.check("performance menu offers new exercise", "═[Bench press]",
              "next set", "next exercise", "new exercise", "show exercise info", "exit session")
    app.send("\x1b[B\x1b[B\x1b[B\r")                          # new exercise (index 3, below show exercise info)
    app.check("exercise name prompt", "═[Exercise name]", "e.g. Bench press")
    app.send("Shoulder press\r")                        # name
    app.send("standing barbell press\r")                # description
    app.check("muscle group picker (in-session)", "═[Muscle groups]", "type to filter",
              " Abs", "Space cycle")
    app.send("a")                                       # the assignment picker filters like the exercise picker
    app.check("picker filters to abs", "═[Muscle groups]", "> a", " Abs")
    grid = app.grid()
    if any(" Biceps" in row or " Pecs" in row for row in grid):
        raise SystemExit("FAIL: filtering the assignment picker must hide the other groups")
    app.send("   ")                                     # Abs (the filtered row): unselected -> low -> medium -> high
    app.check("abs raised via the filter", "· high")
    app.send("\r")                                      # save the whole selection (hidden rows keep their levels)
    app.check("saved refs", "Saved 1 muscle group(s) for 'Shoulder press'")
    # Creating does NOT move the flow: the current exercise stays put (moving
    # onto the new one is the user's "next exercise" pick), and the menu
    # re-asks — with no "Moved to next exercise" line and no framed section.
    app.check("stays on the current exercise", "═[Bench press]",
              "next set", "next exercise", "show exercise info", "new exercise", "exit session")
    if any("Moved to next exercise 'Shoulder press'" in row or "Shoulder press:" in row
           for row in app.grid()):
        raise SystemExit("FAIL: creating an exercise must not move the flow onto it (no moved-to line, no framed section)")
    # "next exercise" then picks the new one up — now that it exists it is in
    # the all-exercises list (name order: Bench press, Shoulder press, Squat).
    app.send("\x1b[A\x1b[A\r")                          # next exercise: up to it (new exercise stays highlighted)
    app.check("submenu after create", "═[Select exercise]", "all exercises", "exercises by muscle group")
    app.send("\r")                                      # all exercises (index 0)
    app.check("exercise picker includes the new one", "Select exercise",
              " Bench press", " Shoulder press", " Squat")
    app.send("\x1b[B\r")                                # pick Shoulder press (index 1)
    app.check("moved onto the new exercise", "Moved to next exercise 'Shoulder press'")
    # The set form shows the cue — the exercise name prefixes the field titles.
    app.check("weight prompt for the new exercise", "═[Shoulder press · Weight (kg)]", "e.g. 100")
    app.send("77.5\r")                                  # weight
    app.send("6\r")                                     # reps
    app.check("difficulty cue on the new exercise", "· How tough was that?")
    app.send("\x1b[B\r")                                # difficulty: pretty tough -> hard
    app.check("confirm the new exercise's set", "77.5kg x 6 (hard) - Add to session?", "Yes", "No")
    app.send("\r")                                      # Yes: commit the set
    app.check("set logged for the new exercise", "77.5 kg × 6 · hard")
    app.check("performance menu on the new exercise", "═[Shoulder press]",
              "next set", "next exercise", "show exercise info", "new exercise", "exit session")
    app.send("\x1b[B\x1b[B\x1b[B\r")                    # exit session (next-exercise stays highlighted; three down)
    app.check("back at the session's options", "═[" + date.today().strftime("%Y/%m/%d") + " · freeform session]",
              "resume", "summary", "back")
    app.close()

    d = db()
    if "Shoulder press" not in [n for _, n in d["exercises"]]:
        raise SystemExit("FAIL: Shoulder press was not created")
    new_id = [i for i, n in d["exercises"] if n == "Shoulder press"][0]
    if sorted(refs_for(new_id)) != [("Abs", "high")]:
        raise SystemExit(f"FAIL: Shoulder press refs are {refs_for(new_id)}, expected Abs=high")
    if len(d["sessions"]) != 1:
        raise SystemExit(f"FAIL: expected one session, got {len(d['sessions'])}")
    if len(d["performances"]) != 2 or new_id not in [p[2] for p in d["performances"]]:
        raise SystemExit(f"FAIL: expected performances for Bench press and the new exercise, got {d['performances']}")
    if len(d["sets"]) != 2:
        raise SystemExit(f"FAIL: expected two sets, got {len(d['sets'])}")
    got = sorted((s[4], s[5], s[6]) for s in d["sets"])
    if got != [(77.5, 6, "hard"), (100.0, 5, "failure")]:
        raise SystemExit(f"FAIL: set rows {got} != the bench set plus one 77.5x6 hard set")
    print("ok   the performance menu's 'new exercise' adds one mid-session (refs saved, 'Moved to next exercise', no framed section) and a set logs against it in the same session")
    print()

def splash_path():
    print("=== SPLASH PATH: the startup history opens with the brand — version and schema version ===")
    seed_db()
    app = App()
    # Every launch's first history lines are the splash: the all-caps title
    # with the build version (must match Cargo.toml byte-for-byte) and the
    # dumbbell, plus the database's schema version (must match what seed_db
    # stamped — the SCHEMA_VERSION constant). The main menu beneath proves the
    # app booted past the splash into the TUI.
    app.check(
        "startup splash",
        f"LIFTMON v{cargo_pkg_version()}",
        "||-||",
        f"Database schema v{SCHEMA_VERSION}.",
        "═[Main menu]",
    )
    app.close()
    print(f"ok   splash shows LIFTMON v{cargo_pkg_version()} and schema v{SCHEMA_VERSION} on startup")
    print()

def cargo_pkg_version():
    """The version Cargo.toml declares. `liftmon --version` is wired to
    CARGO_PKG_VERSION at compile time, so the harness asserts exact parity."""
    with open(os.path.join(REPO_ROOT, "Cargo.toml")) as f:
        m = re.search(r"^version = \"([^\"]+)\"", f.read(), re.M)
    if not m:
        raise SystemExit("FAIL: could not find a version line in Cargo.toml")
    return m.group(1)

def cli_path():
    print("=== CLI PATH: --version prints the build version; -h/--help print usage, all without LIFTMON_DB_PATH ===")
    # The flags must work before any database work, so run without the env var.
    env = {k: v for k, v in os.environ.items() if k != "LIFTMON_DB_PATH"}
    proc = subprocess.run([BIN, "--version"], cwd="/tmp", env=env,
                          capture_output=True, text=True, timeout=10)
    version = cargo_pkg_version()
    if proc.returncode != 0 or proc.stdout.strip() != version:
        raise SystemExit(f"FAIL: --version printed {proc.stdout.strip()!r} (exit {proc.returncode}); expected {version!r}\nstderr: {proc.stderr!r}")
    print(f"ok   --version prints {version!r}")
    for flag in ("-h", "--help"):
        proc = subprocess.run([BIN, flag], cwd="/tmp", env=env,
                              capture_output=True, text=True, timeout=10)
        if proc.returncode != 0:
            raise SystemExit(f"FAIL: {flag} exited {proc.returncode}\nstdout: {proc.stdout!r}\nstderr: {proc.stderr!r}")
        if "Usage:" not in proc.stdout or "--version" not in proc.stdout:
            raise SystemExit(f"FAIL: {flag} printed a usage without 'Usage:'/'--version':\n{proc.stdout!r}")
    print("ok   -h/--help print the usage and exit 0")
    # An unknown flag is a usage error (exit 1) — the TUI only launches on a
    # valid, empty invocation.
    proc = subprocess.run([BIN, "--nonexistent"], cwd="/tmp", env=env,
                          capture_output=True, text=True, timeout=10)
    if proc.returncode == 0:
        raise SystemExit("FAIL: an unknown flag must be a usage error, not a launch")
    print("ok   unknown flags are a usage error (exit 1)")
    print()

def missing_env_path():
    print("=== MISSING ENV PATH: without LIFTMON_DB_PATH the app refuses to start ===")
    env = {k: v for k, v in os.environ.items() if k != "LIFTMON_DB_PATH"}
    proc = subprocess.run([BIN], cwd="/tmp", env=env, capture_output=True, text=True, timeout=10)
    if proc.returncode == 0:
        raise SystemExit("FAIL: the app started without LIFTMON_DB_PATH set")
    if "LIFTMON_DB_PATH" not in proc.stderr:
        raise SystemExit(f"FAIL: expected a LIFTMON_DB_PATH prompt on stderr, got {proc.stderr!r}")
    print("ok   refused to start; stderr prompts to set LIFTMON_DB_PATH")
    print()

splash_path()
end_path()
leave_path()
empty_path()
resume_path()
stale_confirm_path()
no_empty_performance_path()
duplicate_exercise_path()
no_sessions_path()
esc_shortcut_path()
delete_session_path()
personal_record_path()
delete_path()
macros_path()
macros_log_item_path()
macros_create_log_path()
macros_log_new_item_path()
macros_show_logs_path()
macros_log_alignment_path()
macros_log_notes_path()
macros_log_delete_item_path()
macros_log_cheat_path()
macros_add_item_path()
macros_add_recipe_item_path()
macros_edit_item_name_path()
macros_edit_ingredients_path()
macros_add_ingredient_path()
macros_edit_macros_path()
macros_show_items_path()
macros_delete_item_path()
muscle_groups_path()
exercise_muscle_groups_path()
weight_path()
wrap_path()
weight_default_path()
confirm_set_path()
session_create_path()
text_edit_keys_path()
cli_path()
missing_env_path()
print("ALL SCENARIOS PASSED")
# A successful run removes its own scratch DB, so nothing accumulates in /tmp
# and the lockout above can never trip on this run's file. A failing or crashed
# run exits before this line, leaving the DB in place for post-mortem.
try:
    os.unlink(DB)
except FileNotFoundError:
    pass
