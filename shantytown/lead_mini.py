"""Opt-in lead bindings for the shared native mini lifecycle."""
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess

from . import mini_dispatch as native
from .ephemeral import Refused


def _require(condition, message):
    if not condition:
        raise ValueError(f"lead mini: {message}")


def _directory(root, name):
    _require(re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name), "invalid lead name")
    return Path(root) / "lead-minis" / name


def binding(root, card):
    """Host-local crew card extension, shared by all registry backends."""
    if not (Path(root) / "lead-minis").exists() or card.role != "lead" or card.retired:
        return None
    path = _directory(root, card.name) / "card.json"
    if not path.exists():
        return None
    data = json.loads(path.read_text())
    _require(isinstance(data, dict) and data.get("lead") == card.name
             and data.get("fork") == "lead-" + card.name
             and all(isinstance(data.get(k), str) and data[k] for k in
                     ("main", "primary", "endpoint", "principal", "server"))
             and data["primary"] in (data["main"], data["endpoint"]),
             "foreign card binding")
    return data


def project(kit, root, card):
    data = binding(root, card)
    if data is None:
        return kit
    server = kit["mcpServers"].get(data["server"])
    _require(isinstance(server, dict), "configured MCP server absent")
    # Route hints are never credentials. The proxy authenticates independently
    # and must resolve the endpoint against its own principal allowlist.
    route = dict(primary=data["primary"], main=data["main"], principal=data["principal"],
                 local=["keyword", "query", "ask"], always_main=["semantic", "hybrid"],
                 fallback=["503", "min_source_tx_not_covered", "out_of_slice",
                           "unknown_staleness", "missing_coverage"], visible=True)
    field, key = ("env", "QUIPU_READ_ROUTE") if "command" in server else (
        "headers", "X-Quipu-Read-Route")
    server.setdefault(field, {})[key] = json.dumps(route, separators=(",", ":"))
    return kit


def _settings(root, name):
    cfg = json.loads((Path(root) / "provision/lead-minis.json").read_text())
    leads = cfg["leads"]
    relay = cfg["relay"]
    _require(set(cfg) == {"main", "server", "relay", "leads"}
             and re.fullmatch(r"https://[a-z0-9.-]+(:[0-9]+)?", cfg["main"])
             and isinstance(cfg["server"], str) and cfg["server"] and set(relay) == {"path", "store_id", "log_epoch", "policy",
                                                  "members", "upstream_store_id", "upstream_log_epoch"}
             and all(isinstance(v, str) and v.strip() for k, v in relay.items() if k != "members")
             and isinstance(relay["members"], list) and relay["members"]
             and "urn:quipu:graph:root" not in relay["members"]
             and Path(relay["path"]).is_absolute(), "invalid relay or main")
    for lead, spec in leads.items():
        _directory(root, lead)
        _require(set(spec) == {"port", "principal", "graph", "actions"}
                 and type(spec["port"]) is int and 0 < spec["port"] <= 65535
                 and isinstance(spec["principal"], str) and spec["principal"].strip()
                 and isinstance(spec["actions"], dict) and spec["actions"]
                 and set(spec["actions"].values()) <= {"local", "home_required"}
                 and all(k == "untyped" or re.fullmatch(r"[A-Za-z][A-Za-z0-9+.-]*:[^\s]+", k)
                         for k in spec["actions"])
                 and lead + "-remote" not in leads
                 and spec["graph"] != "urn:quipu:graph:root"
                 and spec["graph"] not in relay["members"], "invalid lead settings")
    for key in ("port", "principal", "graph"):
        _require(len({v[key] for v in leads.values()}) == len(leads), "shared " + key)
    spec = leads[name]
    fork = "lead-" + name
    owners = json.loads(Path(os.environ["QUIPU_MINI_OWNERS"]).read_text())["owners"]
    owner, remote = owners[fork], owners[fork + "-remote"]
    _require(owner["graph"] == remote["graph"] == spec["graph"]
             and owner["promotion"] == dict(owner=fork + "-remote", signer=spec["principal"])
             and owner["mini_directory"] == remote["mini_directory"]
             and isinstance(remote["public_key"], str) and remote["public_key"]
             and remote["home"] == cfg["main"], "owner or archive mismatch")
    policy = native.configuration(dict(enabled=True, owner=fork, directory=owner["mini_directory"],
                                       writable=[spec["graph"]], references=relay["members"]))
    # Relay membership belongs to the endpoint, not the fork's pinned home cut.
    policy["references"] = []
    return dict(spec, lead=name, fork=fork, main=cfg["main"], server=cfg["server"],
                public_key=remote["public_key"],
                endpoint=f"http://127.0.0.1:{spec['port']}", relay=relay), policy


def _manifest(directory, spec, journal, fenced):
    relay = dict(spec["relay"], kind="relay", id="relay", actions={})
    mini = dict(journal["identity"], kind="bound_mini", id="work",
                policy=journal["base"]["policy_revision"], path=journal["file"],
                members=journal["writable"], references=relay["members"], actions=spec["actions"])
    grants = [dict(principal=spec["principal"], graph=g, mode="read") for g in relay["members"]]
    if not fenced:
        grants.append(dict(principal=spec["principal"], graph=spec["graph"], mode="write"))
    return dict(generation=2 if fenced else 1, state_dir=str(directory / "state"),
                sets=[relay, mini], grants=grants)


def _status(journal, run, retired=False):
    code, result = native._call(journal, "status", run=run)
    native._result(result, journal, "status")
    state = result["state"]
    _require(not code and result["outcome"] == "OK" and result.get("error") is None
             and state["registry"] == ("retired" if retired else "open")
             and state["mini_fenced"] is retired
             and native._cursor(result["mini_head"], journal["identity"])
             and result["mini_head"] == result["descriptor"]["mini_head"],
             "registry or fence unproven")
    return result


def _verify_promotion(journal, spec, response):
    remote = spec["fork"] + "-remote"
    head = journal["selected_head"]
    _require(isinstance(response, dict) and response.get("schema") == "quipu-mini-result/v1"
             and response["verb"] == "promote" and response["owner"] == remote
             and response["fork_name"] == spec["fork"] and response["outcome"] == "ACCEPTED"
             and type(response["mini_head"]["tx"]) is int
             and response["mini_head"] == dict(name=spec["fork"], log_epoch=head["log_epoch"], tx=head["tx"])
             and not response.get("holds") and response.get("remainder") is None
             and response.get("error") is None, "promotion refused or foreign")
    receipt = response["receipt"]
    _require(receipt["public_key"] == spec["public_key"]
             and receipt["verdict"] == "accepted" and receipt["signer"] == spec["principal"]
             and all(isinstance(receipt.get(k), str) and receipt[k] for k in
                     ("operation_id", "fingerprint", "post_state_hash", "key_id", "public_key", "accepted_at"))
             and receipt["operation_id"] == response["merge_id"]
             and all(receipt[k] == v for k, v in journal["home"].items())
             and type(receipt["accepted_tx"]) is int
             and receipt["accepted_tx"] > journal["base"]["local_tx"]
             and all(isinstance(response["readback"][k], list)
                     and all(isinstance(row, str) for row in response["readback"][k])
                     for k in ("inserted", "deleted")),
             "promotion receipt unproven")


def _same_json(left, right):
    # Python equality would accept true or 1.0 in place of transaction 1.
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def _proposal_digest(journal):
    path = Path(journal["file"] + ".promotion.json")
    _require(os.path.lexists(path) and stat.S_ISREG(path.lstat().st_mode),
             "missing signed proposal")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _retain_promotion(journal):
    path = Path(journal["file"] + ".receipt.json")
    # A crash can leave a decided journal on either side of the atomic save.
    # Never replace conflicting evidence or recreate it after retirement.
    if journal["phase"] == "decided" and not os.path.lexists(path):
        native._save(path, journal["receipt"])
    _require(os.path.lexists(path) and path.lstat().st_mode == stat.S_IFREG | 0o600
             and _same_json(json.loads(path.read_text()), journal["receipt"]),
             "missing or conflicting promotion evidence")


def _close(path, journal, spec, action, tx, run):
    head = journal["selected_head"]
    _require(type(tx) is int and head["tx"] == tx, "explicit fenced transaction required")
    reason = "promoted" if action == "promote" else "abandoned"
    if action == "promote":
        # Native status reads the ledger offline and cannot detect replacement
        # of the signed file after the authenticated retirement lookup.
        if journal["phase"] == "fenced":
            journal["proposal_digest"] = _proposal_digest(journal)
        else:
            _require(journal.get("proposal_digest") == _proposal_digest(journal),
                     "signed proposal changed")
    discard = dict(decision="discard", principal=spec["principal"], head=head, fork=spec["fork"])
    if journal["phase"] == "fenced":
        _require(_status(journal, run)["mini_head"] == head, "head moved after fence")
        journal.update(phase="deciding", decision=action)
        native._save(path, journal)
        receipt = discard
        if action == "promote":
            remote = dict(journal, owner=spec["fork"] + "-remote")
            code, receipt = native._call(remote, "promote", run=run)
            _require(not code, "promotion refused or uncertain")
            _verify_promotion(journal, spec, receipt)
            _require(journal["proposal_digest"] == _proposal_digest(journal),
                     "signed proposal changed during promotion")
        journal.update(phase="decided", receipt=receipt)
        native._save(path, journal)
    _require(journal.get("decision") == action and journal.get("receipt"),
             "decision differs or acknowledgement unknown")
    if action == "promote":
        _verify_promotion(journal, spec, journal["receipt"])
        _retain_promotion(journal)
    else:
        _require(journal["receipt"] == discard, "discard receipt mismatch")
    if journal["phase"] == "decided":
        _require(_status(journal, run)["mini_head"] == head, "head moved before retirement")
        journal.update(phase="retiring", timestamp=datetime.now(timezone.utc).isoformat())
        native._save(path, journal)
        code, result = native._call(journal, "retire", "--reason", reason,
                                    "--timestamp", journal["timestamp"], run=run)
        journal["retire_reply"] = result
        native._save(path, journal)
        _require(not code and result.get("outcome") == "OK", "retirement unknown")
    if journal["phase"] in ("retiring", "retired"):
        status = _status(journal, run, retired=True)
        retirement = dict(name=spec["fork"], store_id=head["store_id"],
                          fenced_head=tx, last_merge=reason)
        _require(_same_json(status["retirement"], retirement)
                 and status["mini_head"] == head, "retirement receipt mismatch")
        if action == "promote":
            accepted = journal["receipt"]
            promotion = status["promotion"]
            _require(promotion["outcome"] == "accepted"
                     and _same_json(promotion["receipt"], accepted["receipt"])
                     and all(promotion[k] == accepted["readback"][k] for k in ("inserted", "deleted")),
                     "native promotion evidence mismatch")
        else:
            _require(status.get("promotion") is None, "unexpected promotion on discard")
        if journal["phase"] == "retired":
            return
        journal.update(phase="retired", retirement=status)
        native._save(path, journal)
    _require(journal["phase"] == "retired", "unresolved retirement")


def manage(root, card, action, tx=None, *, run=None):
    """Serialize lifecycle changes with the supervisor's shared writer lease."""
    _require(card.role == "lead" and not card.retired, "requires a current lead")
    _require(action in ("main", "provision", "fence", "promote", "discard"), "unknown action")
    directory = _directory(root, card.name)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with (directory.parent / "control.lock").open("a") as control, (directory / "writer.lock").open("a") as lock:
            fcntl.flock(control, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if action == "main":
                data = binding(root, card)
                _require(data is not None, "no binding to roll back")
                data["primary"] = data["main"]
                native._save(directory / "card.json", data)
                return dict(card=data, route="main")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return _manage(root, card, directory, action, tx, run)
    except (Refused, subprocess.SubprocessError, KeyError, TypeError, BlockingIOError) as exc:
        raise ValueError("lead mini: busy, incomplete or unverified lifecycle evidence") from exc


def _manage(root, card, directory, action, tx, run):
    spec, policy = _settings(root, card.name)
    fork = spec["fork"]
    path = directory / "minis" / fork / "journal.json"
    if not path.exists():
        _require(action == "provision", "no registration")
        # A removed config row does not revoke the previous principal or
        # release its endpoint. Retained bindings still reserve both.
        for other in directory.parent.glob("*/card.json"):
            saved = json.loads(other.read_text())
            _require(all(saved[k] != spec[k] for k in ("principal", "graph", "endpoint")),
                     "binding already in use")
        rec = dict(name=fork, item=card.name)
        enrolled = native.enroll(directory, rec, policy, run=run)
        journal = json.loads(path.read_text())
        journal.update(spec=spec, file=enrolled["file"])
        native._save(path, journal)
    journal = json.loads(path.read_text())
    _require(journal.get("spec") == spec and journal["name"] == journal["owner"] == fork
             and journal["filename"] == fork + ".db"
             and journal["file"] == str(Path(policy["directory"]) / (fork + ".db"))
             and journal["writable"] == policy["writable"], "binding changed or registration uncertain")
    card_path = directory / "card.json"
    manifest = directory / "endpoint.json"
    data = dict(lead=card.name, principal=spec["principal"], fork=fork, identity=journal["identity"],
                endpoint=spec["endpoint"], main=spec["main"], server=spec["server"],
                primary=spec["main"], graph=spec["graph"])
    if action == "provision":
        _require(journal["phase"] == "active", "cannot reopen a fenced mini")
        _status(journal, run)
        _require(journal["identity"]["store_id"] != spec["relay"]["store_id"]
                 and journal["file"] != spec["relay"]["path"], "relay aliases writable mini")
        (directory / "state").mkdir(mode=0o700, exist_ok=True)
        native._save(manifest, _manifest(directory, spec, journal, False))
        data["primary"] = spec["endpoint"]
        native._save(card_path, data)
    elif action == "fence":
        _require(journal["phase"] in ("active", "fencing", "fenced"), "cannot refence")
        journal.update(phase="fencing")
        native._save(path, journal)
        native._save(card_path, data)
        native._save(manifest, _manifest(directory, spec, journal, True))
        head = _status(journal, run)["mini_head"]
        _require(journal.get("selected_head", head) == head, "fenced head changed")
        journal.update(phase="fenced", selected_head=head)
        native._save(path, journal)
    else:
        _require(action in ("discard", "promote") and "selected_head" in journal
                 and json.loads(manifest.read_text()) == _manifest(directory, spec, journal, True)
                 and card.lead_mini(root) == data, "fence required before decision")
        _close(path, journal, spec, action, tx, run)
    return dict(phase=journal["phase"], head=journal.get("selected_head"), card=data,
                decision=journal.get("decision"))
