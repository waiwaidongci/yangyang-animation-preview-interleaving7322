"""Team-draft interleaving and guarded attribution of animation preview selections."""
from hashlib import sha256
from math import sqrt

from ..errors import ServiceError
from . import catalog, decisions, revisions, signals

ACTION = "interleave-previews"
OBSERVATIONS = {"preview-click"}
DISPOSITIONS = {"reviewed", "discarded"}
TEAMS = ("editorial", "render-aware")
INTERLEAVE = "interleave"
WINNER = "winner"


def candidate(facets):
    return catalog.require_features(facets, {"editorial": (0, 100), "render_quality": (0, 100),
                                              "duration": (1, 600), "loops": (0, 1)})


def validate(config):
    rules = catalog.require_features(config, {"depth": (2, 20), "click_window": (1, 86400),
                                              "max_duration": (1, 600), "quality_floor": (0, 100),
                                              "minimum_tokens": (1, 5), "balance": (0, 100)})
    return rules


def lexical(query, title):
    q = set(query)
    t = set(catalog.tokens(title))
    if not q or not t:
        return 0.0
    return len(q & t) / sqrt(len(q) * len(t))


def alternatives(entries, query, rules):
    baseline = []
    challenger = []
    for item in entries:
        props = item["facets"]
        if props["duration"] > rules["max_duration"] or props["render_quality"] < rules["quality_floor"]:
            continue
        hits = set(query) & set(catalog.tokens(item["title"]))
        if len(hits) < rules["minimum_tokens"]:
            continue
        relevance = lexical(query, item["title"])
        editorial = props["editorial"] / 100
        rendering = props["render_quality"] / 100
        balance = rules["balance"] / 100
        baseline.append((item["id"], relevance + editorial))
        challenger.append((item["id"], 2 * relevance + balance * rendering + 0.15 * props["loops"]))
    return [[key for key, _ in sorted(ranking, key=lambda pair: (-pair[1], pair[0]))]
            for ranking in (baseline, challenger)]


def draft(first, queues, maximum):
    teams = ("editorial", "render-aware")
    queues = [iter(queue) for queue in queues]
    issued = set()
    slate = []
    for offset in range(maximum):
        team = (offset + first) % 2
        for index in (team, 1 - team):
            chosen = next((key for key in queues[index] if key not in issued), None)
            if chosen is not None:
                issued.add(chosen)
                slate.append({"id": chosen, "team": teams[index], "position": len(slate) + 1})
                break
        else:
            break
    return slate


def lead(counts):
    highest = max(counts.values())
    leaders = [team for team in TEAMS if counts[team] == highest]
    return leaders[0] if len(leaders) == 1 else None


def standings(db, key, generation):
    """Votes earned by each ranking over interleaved slates of one experiment version."""
    counts = {team: 0 for team in TEAMS}
    for row in db.execute(
        "SELECT decision FROM delivered_decision WHERE key=? ORDER BY created ASC, decision ASC",
        (revisions.identifier(key),),
    ):
        record = decisions.read(db, row["decision"])
        if record["sources"][1]["generation"] != generation:
            continue
        body = record["body"]
        basis = body.get("basis", {})
        mode = basis.get("mode", INTERLEAVE)
        if mode != INTERLEAVE or {item["team"] for item in body["ranking"]} != set(TEAMS):
            continue
        first = selection(db, record)
        notional = None if first is None else first["details"].get("team")
        if notional in counts:
            counts[notional] += 1
    return counts


def compute(db, listing, experiment, when, data):
    rules = experiment.content
    visitor = revisions.identifier(data["visitor"])
    query = catalog.expand(data["query"], listing.content["aliases"])
    if not query:
        raise ValueError("An empty animation query cannot enter an interleaving experiment")
    eligible = catalog.qualified(listing, when, data.get("locale"))
    votes = alternatives(eligible, query, rules)
    counts = standings(db, listing.key, experiment.generation)
    leader = lead(counts)
    basis = {"generation": experiment.generation,
             "votes": {team: counts[team] for team in TEAMS}, "leader": leader}
    if leader is not None:
        top = TEAMS.index(leader)
        slate = [{"id": key, "team": leader, "position": position}
                 for position, key in enumerate(votes[top][:rules["depth"]], 1)]
        basis |= {"mode": WINNER}
    else:
        cohort = sha256(f"{visitor}:{experiment.generation}".encode()).digest()[0] % 2
        slate = draft(cohort, votes, rules["depth"])
        basis |= {"mode": INTERLEAVE, "cohort": cohort}
    return {"ranking": slate, "query": list(query), "candidate_count": len(votes[0]),
            "deadline": when + rules["click_window"], "visitor": visitor,
            "eligibility": "sample" if slate else "empty", "basis": basis}


def check_signal(db, data):
    click = signals.Observation.parse(data)
    if click.kind != "preview-click":
        raise ValueError("Only preview selection signals belong to this service")
    decision = decisions.read(db, click.subject)
    if not decision["created"] <= click.time <= decision["body"]["deadline"]:
        raise ServiceError(409, "attribution_expired", "Click is outside the issued preview window")
    matched = slot_for(decision, {"value": click.value, "details": click.details})
    if matched is None:
        raise ServiceError(422, "selection_mismatch", "Click does not match the issued preview and visitor")


def slot_for(issue, click):
    """Return the issued slot a stored click selects, or None when it is not valid."""
    slot = next((row for row in issue["body"]["ranking"] if row["position"] == click["value"]), None)
    if (slot is None or click["details"].get("id") != slot["id"]
            or click["details"].get("visitor") != issue["body"]["visitor"]
            or click["details"].get("team") != slot["team"]):
        return None
    return slot


def selection(db, issue):
    """The earliest valid click on an interleaved slate, ordered by event time then receipt."""
    basis = issue["body"].get("basis", {})
    if basis.get("mode", INTERLEAVE) != INTERLEAVE:
        return None
    start, end = issue["created"], issue["body"]["deadline"]
    for click in signals.ordered(db, issue["decision"], "preview-click", start, end):
        if slot_for(issue, click) is not None:
            return click
    return None


def credit(db, data):
    issue = decisions.read(db, data["decision"])
    basis = issue["body"].get("basis", {})
    chosen = selection(db, issue)
    return {"decision": issue["decision"], "assigned": len(issue["body"]["ranking"]),
            "mode": basis.get("mode", INTERLEAVE),
            "credited_team": chosen["details"]["team"] if chosen else None,
            "selection": chosen["details"]["id"] if chosen else None,
            "receipt": chosen["event"] if chosen else None,
            "counted": bool(chosen),
            "votes": dict(basis.get("votes", {})),
            "basis": basis,
            "policy_generation": issue["sources"][1]["generation"]}


def diagnostics(db, data):
    issued = decisions.read(db, data["decision"])
    slate = issued["body"]["ranking"]
    basis = issued["body"].get("basis", {})
    counts = {team: len([row for row in slate if row["team"] == team])
              for team in TEAMS}
    return {"decision": issued["decision"], "first_team": slate[0]["team"] if slate else None,
            "mode": basis.get("mode", INTERLEAVE), "votes": dict(basis.get("votes", {})),
            "allocations": counts, "rendered": len(slate), "depth": len(slate)}


EXTRA_ACTIONS = {"read-preview-credit": credit, "preview-team-exposure": diagnostics}


def experiment_summary(db, data):
    key = revisions.identifier(data["key"])
    after = revisions.number(data.get("since", 0))
    generation = revisions.number(data["generation"], 1)
    stats = {team: {"impressions": 0, "selections": 0} for team in TEAMS}
    decisions_page = decisions.list_recent(db, {"key": key, "since": after, "limit": 100})
    comparable = 0
    for row in decisions_page["decisions"]:
        record = decisions.read(db, row["decision"])
        if record["sources"][1]["generation"] != generation:
            continue
        if record["body"].get("basis", {}).get("mode", INTERLEAVE) != INTERLEAVE:
            continue
        if {item["team"] for item in record["body"]["ranking"]} != set(stats):
            continue
        comparable += 1
        for item in record["body"]["ranking"]:
            stats[item["team"]]["impressions"] += 1
        team = credit(db, {"decision": record["decision"]})["credited_team"]
        if team:
            stats[team]["selections"] += 1
    votes = standings(db, key, generation)
    return {"generation": generation, "comparable": comparable, "teams": stats,
            "votes": votes, "leader": lead(votes)}


EXTRA_ACTIONS["summarize-preview-experiment"] = experiment_summary
