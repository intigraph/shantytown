"""Local gaming hold: read-only Steam observation, independent of usage budgets.

The scheduled probe owns debounce. Consumers never extend a hold by reading it.
Manual holds have no expiry; stale automatic evidence is UNKNOWN, not gaming.
"""
from __future__ import annotations

import fcntl
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

from .files import write_json_atomic
from . import gaming_activity, steam_appinfo

MAX_AGE = 180
LIFT_DELAY = 120
LAUNCH_GRACE = 300

#: Shader replay with no reaper is evidence of an IMMINENT launch only for as
#: long as a player would sit in front of the progress dialog waiting for it.
#: Steam ALSO runs fossilize_replay as background library maintenance — after
#: downloads, game updates and driver changes — with no launch coming at all,
#: and that work is unbounded. Measured on this box 2026-09-15: a maintenance
#: run held the whole crew for 76 minutes, five workers pegged and ~800 forks a
#: second, while `appids` stayed empty from the first probe to the last. Treating
#: shaders as a game with no ceiling means Steam merely being OPEN can hold the
#: town indefinitely. An appid lifts the ceiling: a real game is held as long as
#: it runs, and one that appears after the ceiling expires re-arms the hold.
SHADER_GRACE = 1200

#: The operator's way through a hold, for ONE command. Named here rather than in
#: the CLI so the flag and the text that advertises it cannot drift apart.
OVERRIDE_FLAG = "--despite-hold"


@dataclass(frozen=True)
class Status:
    state: str = "off"
    appids: tuple[str, ...] = ()
    since: float = 0
    observed: float = 0
    error: str = ""
    gpu_busy: float | None = None
    game_cpu: float | None = None
    idle_since: float | None = None
    game_present_idle: bool = False

    @property
    def held(self) -> bool:
        return self.state in {"gaming", "manual", "ending"}

    @property
    def throttled(self) -> bool:
        """CPU slowdown applies: every hold, plus a shader compile with no game.

        `shader` is the SPLIT (aegis-da2tfj). Steam's fossilize_replay competes for
        CPU, so the crew is bounded, but with no game running there is nothing to
        protect by holding dispatch. A bare precompile used to raise the full hold
        and keep it for the whole launch grace after the shaders were gone: 300s of
        held dispatch for a two-minute compile.
        """
        return self.held or self.state == "shader"

    @property
    def refusal(self) -> str:
        return ("GOVERNOR HOLD — gaming; launches, dispatch and respawns held. "
                "Wait for the session to end or clear the manual hold.") if self.held else ""

    def override_lines(self, invocation: str = "") -> tuple[str, ...]:
        """How an OPERATOR gets past this hold — the refusal's own remedy.

        A refusal that states a rule but no way through it sends the reader to
        the source, which is exactly where this one kept sending people. The
        right remedy DEPENDS on which hold is in force: `--clear` removes a
        manual marker and does nothing whatever to an automatic one, because the
        next scheduled probe re-asserts that 60 seconds later. Saying "clear the
        manual hold" to somebody holding an automatic one is worse than silence.

        Deliberately NOT folded into `refusal`: the agent-facing surfaces
        (dispatch, feed_check) quote that string, and an agent must not be handed
        the override for a hold that exists to protect somebody's game. The flag
        is for the person at the keyboard, who can see whether they are playing.
        """
        if not self.held:
            return ()
        retry = f"{invocation or 'st <command>'} {OVERRIDE_FLAG}"
        if self.state == "manual":
            return (f"launch anyway, this once:  {retry}",
                    "lift the hold for good:    st fleet hold gaming --clear")
        return (f"launch anyway, this once:  {retry}",
                "`st fleet hold gaming --clear` will NOT lift this one — the hold is "
                "automatic, and the next probe re-asserts it within a minute.")

    def render(self) -> str:
        if self.held and self.game_present_idle and self.state != "manual":
            minutes = int((self.observed - self.idle_since) / 60)
            return (f"game_present_idle — game present but idle {minutes} min — your call. "
                    "GAMING HOLD remains active; activity telemetry never auto-lifts it.")
        if self.held:
            return self.refusal + " Recommend leads only; defer heavy local work."
        if self.state == "shader":
            return ("SHADER COMPILE — Steam is precompiling with no game running; crew CPU is "
                    "throttled, dispatch is NOT held. A game appearing raises the full hold.")
        if self.state == "clear":
            return "GAMING HOLD LIFTED — resume per the budget governor, not automatically to cap."
        if self.state == "unknown":
            return f"gaming observation UNKNOWN — {self.error}; automatic hold not applied"
        return "gaming detection off"


def game_roots(proc: Path = Path("/proc")) -> dict[int, str]:
    """Match argv tokens, never a shell/pgrep command mentioning the signature."""
    found = {}
    for entry in proc.iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0")
        except (FileNotFoundError, ProcessLookupError):
            continue  # A process exiting during the scan is ordinary.
        except PermissionError:
            continue  # Other users' processes need not be readable.
        if len(argv) < 3 or Path(argv[0].decode(errors="replace")).name != "reaper":
            continue
        if argv[1] != b"SteamLaunch":
            continue
        match = re.fullmatch(rb"AppId=([0-9]+)", argv[2])
        if match:
            found[int(entry.name)] = match[1].decode()
    return found


def shader_pids(proc: Path = Path("/proc")) -> tuple[int, ...]:
    """Shader replay precedes the game reaper; argv mentions are not evidence."""
    found = []
    for entry in proc.iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            executable = (entry / "cmdline").read_bytes().split(b"\0", 1)[0]
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        if Path(executable.decode(errors="replace")).name == "fossilize_replay":
            found.append(int(entry.name))
    return tuple(sorted(found))


def game_appids(proc: Path = Path("/proc")) -> tuple[str, ...]:
    return tuple(sorted(set(game_roots(proc).values())))


def read(root: Path, *, now: float | None = None, spec=None) -> Status:
    folder = Path(root) / "gaming"
    now = time.time() if now is None else now
    try:
        if (folder / "manual").exists():
            return Status("manual", since=(folder / "manual").stat().st_mtime, observed=now)
        if not detection_enabled(folder, spec):
            return Status()
        data = json.loads((folder / "state.json").read_text())
        observed = float(data["observed"])
        if not 0 <= now - observed <= MAX_AGE:
            raise ValueError("scheduled probe is stale or future-dated")
        if data["state"] not in {"gaming", "ending", "shader", "clear", "unknown"}:
            raise ValueError("invalid probe state")
        return Status(data["state"], tuple(data["appids"]), float(data["since"]),
                      observed, data.get("error", ""), data.get("gpu_busy"),
                      data.get("game_cpu"), data.get("idle_since"),
                      bool(data.get("game_present_idle", False)))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return Status("unknown", error=str(exc))


def manual(root: Path, *, clear: bool = False) -> None:
    folder = Path(root) / "gaming"
    folder.mkdir(parents=True, exist_ok=True)
    if clear:
        (folder / "manual").unlink(missing_ok=True)
    else:
        (folder / "manual").touch()


def probe(root: Path, *, proc: Path = Path("/proc"), now: float | None = None, spec=None) -> Status:
    folder = Path(root) / "gaming"
    folder.mkdir(parents=True, exist_ok=True)
    now = time.time() if now is None else now
    launch_grace = spec.grace if spec else LAUNCH_GRACE
    lift_delay = spec.lift_delay if spec else LIFT_DELAY
    shader_grace = spec.options.get('shader_grace', SHADER_GRACE) if spec else SHADER_GRACE
    # A delayed cron and an operator probe must not overwrite newer debounce state.
    with (folder / "probe.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = read(root, now=now, spec=spec)
        if not detection_enabled(folder, spec):
            return old
        try:
            if spec is None or not spec.options:
                roots = game_roots(proc)
                shaders = shader_pids(proc)
            else:
                from .quiet_detectors import processes
                opts = spec.options
                roots = {pid: fields['appid'] for pid, fields in processes(
                    proc, opts.get('game_executable', 'reaper'),
                    opts.get('game_arguments', ['SteamLaunch', r'AppId=(?P<appid>[0-9]+)'])).items()
                         if re.fullmatch(r'[0-9]+', fields.get('appid') or '')}
                shaders = tuple(sorted(processes(proc, opts.get('shader_executable', 'fossilize_replay'))))
            # Steam launches tools and applications through the same reaper as games
            # (aegis-syw2fv: Aseprite held the fleet 19 h). Drop an AppId only on a
            # positive answer — a named lift type or a named AppId. Any other type,
            # and an unreadable one, keeps holding (sattler-rev-127).
            opts = spec.options if spec else {}
            lift_types = {t.lower() for t in opts.get('lift_app_types', steam_appinfo.LIFT_TYPES)}
            lift_appids = {str(a) for a in opts.get('lift_appids', steam_appinfo.LIFT_APPIDS)}
            types = steam_appinfo.app_types(set(roots.values()),
                                            opts.get('steam_appinfo', steam_appinfo.DEFAULT_PATH))
            not_games = {a: (t or 'unknown') for a, t in types.items()
                         if a in lift_appids or (t is not None and t in lift_types)}
            roots = {pid: a for pid, a in roots.items() if a not in not_games}
            appids = tuple(sorted(set(roots.values())))
            try:
                previous = json.loads((folder / "state.json").read_text())
            except (OSError, ValueError):
                previous = {}
            absent = previous.get("absent_since")
            automatic = previous.get("state") if 0 <= now - previous.get("observed", 0) <= MAX_AGE else None
            since = previous.get("since", now) if automatic in {"gaming", "ending"} else now
            launch_until = previous.get("launch_until", since + launch_grace)
            if automatic not in {"gaming", "ending"} or (appids and not previous.get("appids")):
                launch_until = now + launch_grace
            # Shader-only evidence ages out; an appid never does. The clock starts
            # when a shader phase begins with no game and is dropped the moment one
            # appears, so a launch that follows a long precompile is still held.
            shader_since = previous.get("shader_since") if automatic else None
            shader_absent_since = previous.get("shader_absent_since") if automatic else None
            if appids:
                shader_since = shader_absent_since = None
            elif shaders:
                shader_absent_since = None
                if shader_since is None:
                    shader_since = now
            else:
                # Steam precompiles in BATCHES with gaps between them. Clearing the
                # ceiling clock the instant a batch ended let the NEXT batch restart
                # it, so the 20-minute ceiling never elapsed and the hold stood for
                # 22 h after play ended (aegis-6ikuk8). Only a SUSTAINED absence ends
                # the phase; a gap shorter than the lift delay keeps the clock running,
                # while a genuinely new precompile later still earns its own ceiling.
                shader_absent_since = (now if shader_absent_since is None
                                       else float(shader_absent_since))
                if now - shader_absent_since > lift_delay:
                    shader_since = None
            fresh_shaders = bool(shaders) and (
                shader_since is None or now - float(shader_since) <= shader_grace)
            in_session = automatic in {"gaming", "ending"}
            if appids or (fresh_shaders and in_session):
                # A game, or shaders inside a game session (the aegis-yyyez0 launch
                # fix: a brief reaper gap during a precompile must not release).
                state, absent = "gaming", None
            elif fresh_shaders or (automatic == "shader" and not shaders
                                   and shader_since is not None):
                # No game: throttle only. The second arm keeps the state across a
                # gap between precompile batches until the lift delay has passed, so
                # the slowdown does not flap on and off with each batch.
                state, absent = "shader", None
            elif in_session:
                absent = now if absent is None else float(absent)
                # Brief reaper disappearance during launch must not release workers.
                if now < launch_until:
                    state = "gaming"
                else:
                    state = "ending" if now - absent <= lift_delay else "clear"
            else:
                state = "clear"
            data = dict(state=state, appids=appids, since=since if state != "clear" else 0,
                        observed=now, absent_since=absent, shader_pids=shaders,
                        launch_until=launch_until, shader_since=shader_since,
                        shader_absent_since=shader_absent_since,
                        not_games=dict(sorted(not_games.items())))
            try:
                data.update(gaming_activity.observe(proc, set(roots) | set(shaders), previous, now))
            except (OSError, ValueError, TypeError):
                pass  # Corroboration cannot turn a known game into signal loss.
        except (OSError, ValueError, TypeError) as exc:
            data = dict(state="unknown", appids=[], since=0, observed=now, error=str(exc))
        write_json_atomic(folder / "state.json", data)
        return read(root, now=now, spec=spec)


def metrics(status: Status, prefix=None) -> str:
    from .deployment_values import metrics_prefix
    p = prefix or metrics_prefix()
    # Bounded labels: app IDs are reported separately, never retained as inactive
    # per-game series. The alert consumes the single unlabeled hold gauge.
    base = (f"# HELP {p}_gaming_session_active Local gaming hold including manual override.\n"
            f"# TYPE {p}_gaming_session_active gauge\n"
            f"{p}_gaming_session_active {int(status.held)}\n"
            f"# HELP {p}_gaming_probe_ok Whether current automatic evidence is readable.\n"
            f"# TYPE {p}_gaming_probe_ok gauge\n"
            f"{p}_gaming_probe_ok {int(status.state not in {'unknown', 'off'})}\n"
            f"# HELP {p}_gaming_probe_timestamp_seconds Last scheduled observation.\n"
            f"# TYPE {p}_gaming_probe_timestamp_seconds gauge\n"
            f"{p}_gaming_probe_timestamp_seconds {status.observed}\n"
            f"# HELP {p}_gaming_session_start_timestamp_seconds Current hold start.\n"
            f"# TYPE {p}_gaming_session_start_timestamp_seconds gauge\n"
            f"{p}_gaming_session_start_timestamp_seconds {status.since}\n")

    extra = (f"# HELP {p}_gaming_present_idle Weak idle advisory; never lifts the hold.\n"
             f"# TYPE {p}_gaming_present_idle gauge\n"
             f"{p}_gaming_present_idle {int(status.game_present_idle)}\n")
    for name, value in [('gpu_busy_percent', status.gpu_busy), ('tree_cpu_percent', status.game_cpu)]:
        if value is not None:
            extra += f"# TYPE {p}_gaming_{name} gauge\n{p}_gaming_{name} {value}\n"
    for appid in status.appids:
        if re.fullmatch(r'[0-9]+', appid):
            extra += f'{p}_gaming_app_present{{appid="{appid}"}} 1\n'
    return base + extra


def detection_enabled(folder: Path, spec=None) -> bool:
    if (folder / 'disabled').exists():
        return False
    if spec is not None and spec.enabled is not None:
        return spec.enabled
    return (folder / 'enabled').exists()
