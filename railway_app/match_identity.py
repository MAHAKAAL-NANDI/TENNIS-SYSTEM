"""Canonical identity rules shared by the tennis watchlist and every source."""
import json
import re
import unicodedata
from pathlib import Path


_ALIAS_PATH = Path(__file__).with_name("source_name_aliases.json")
with _ALIAS_PATH.open(encoding="utf-8") as _handle:
    _SOURCE_ALIASES_RAW = json.load(_handle)


def _normalize_raw(value):
    value = unicodedata.normalize("NFKD", str(value or ""))
    value = value.encode("ascii", "ignore").decode("ascii").lower()
    return " ".join(re.findall(r"[a-z0-9]+", value))


SOURCE_NAME_ALIASES = {
    _normalize_raw(alias): _normalize_raw(canonical)
    for alias, canonical in _SOURCE_ALIASES_RAW.items()
}

# Explicit aliases from older short labels to the verified tournament names.
_TOURNAMENT_ALIASES = {
    _normalize_raw("Angers"): _normalize_raw("Open In Arte Angers Loire"),
    _normalize_raw("Bogota Challenger"): _normalize_raw("Challenger Seguros del Estado (Bogota Challenger)"),
    _normalize_raw("Quito Open"): _normalize_raw("WTA 125 Quito"),
    _normalize_raw("Temuco Challenger"): _normalize_raw("Dove Men+Care Challenger de Temuco"),
    _normalize_raw("Hersonissos Challenger 2026"): _normalize_raw("Hersonissos 5 Challenger"),
    _normalize_raw("Chisinau Challenger 2026"): _normalize_raw("Chisinau 2 Challenger"),
    _normalize_raw("Soma Bay Challenger 2026"): _normalize_raw("Soma Bay 2 Challenger"),
    _normalize_raw("WTA Angers 2026"): _normalize_raw("Open In Arte Angers Loire"),
    _normalize_raw("WTA Quito 2026"): _normalize_raw("WTA 125 Quito"),
    _normalize_raw("Bogota Challenger 2026"): _normalize_raw("Challenger Seguros del Estado (Bogota Challenger)"),
    _normalize_raw("Temuco Challenger 2026"): _normalize_raw("Dove Men+Care Challenger de Temuco"),
    _normalize_raw("Trnava Challenger 2026"): _normalize_raw("Trnava Challenger"),
}

WATCHLIST_DELIMITER = " | "


def normalize_name(value):
    """Normalize a complete name and apply only explicitly listed source aliases."""
    normalized = _normalize_raw(value)
    return SOURCE_NAME_ALIASES.get(normalized, normalized)


def normalize_tournament(value):
    """Normalize a tournament label and apply only explicit known event aliases."""
    normalized = _normalize_raw(value)
    return _TOURNAMENT_ALIASES.get(normalized, normalized)


def same_tournament(wanted, source):
    """Conservative tournament comparison: exact normalized label or full containment."""
    left, right = normalize_tournament(wanted), normalize_tournament(source)
    if not left or not right:
        return False
    if left == right:
        return True
    left_tokens, right_tokens = set(left.split()), set(right.split())
    # Allow provider prefixes/suffixes only when at least two meaningful tokens
    # identify the same event; a city-only match is too weak.
    return (
        min(len(left_tokens), len(right_tokens)) >= 2
        and (left_tokens.issubset(right_tokens) or right_tokens.issubset(left_tokens))
    )


def same_tournament_exact(wanted, source):
    """Match only identical canonical tournament names or explicit aliases."""
    left, right = normalize_tournament(wanted), normalize_tournament(source)
    return bool(left and right and left == right)


def pairs_exact(p1, p2, q1, q2):
    """Order-independent exact canonical player-pair match; no initials or truncation."""
    wanted, candidate = pair_key(p1, p2), pair_key(q1, q2)
    return wanted is not None and candidate is not None and wanted == candidate


def pair_key(p1, p2):
    """Order-independent key made from both complete normalized player names."""
    names = sorted((normalize_name(p1), normalize_name(p2)))
    if not all(names) or names[0] == names[1]:
        return None
    return tuple(names)


def names_compatible(left, right):
    """Conservative provider-name match; never match on surname alone."""
    a, b = normalize_name(left).split(), normalize_name(right).split()
    if not a or not b:
        return False
    if a == b or sorted(a) == sorted(b):
        return True
    # Provider truncation is accepted only for a substantial leading token sequence.
    shorter, longer = (a, b) if len(a) < len(b) else (b, a)
    if len(shorter) >= 3 and longer[:len(shorter)] == shorter:
        return True
    # Initial + exact surname is useful for common tennis feed abbreviations.
    if len(a) >= 2 and len(b) >= 2 and a[-1] == b[-1]:
        if len(a[0]) == 1 and b[0].startswith(a[0]):
            return a[1:-1] == b[1:-1]
        if len(b[0]) == 1 and a[0].startswith(b[0]):
            return a[1:-1] == b[1:-1]
    return False


def pairs_compatible(p1, p2, q1, q2):
    """Compare both players order-independently using conservative name rules."""
    return (
        names_compatible(p1, q1) and names_compatible(p2, q2)
    ) or (
        names_compatible(p1, q2) and names_compatible(p2, q1)
    )


def parse_watchlist_line(line):
    """Parse legacy two-column player rows."""
    value = str(line or "").strip()
    parts = [part.strip() for part in value.split("|")]
    if len(parts) != 2 or not all(parts):
        return None
    p1, p2 = parts
    if pair_key(p1, p2) is None:
        return None
    return p1, p2


def parse_rows(lines, source_name="match list", reject_duplicates=True):
    """Parse legacy rows, explicit Tournament | Player | Player rows and tournament sections.

    Section syntax: === Tournament Name === followed by Player One | Player Two.
    A three-column row can appear anywhere and overrides the current section.
    """
    rows = []
    current_tournament = ""
    for line_number, raw in enumerate(lines, start=1):
        line = str(raw).strip()
        if not line or line.startswith("#"):
            continue
        section = re.fullmatch(r"===\s*(.*?)\s*===", line)
        if section:
            current_tournament = section.group(1).strip()
            if not current_tournament:
                raise ValueError(f"Empty tournament section in {source_name} row {line_number}.")
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) == 3 and [p.casefold() for p in parts] == [
            "tournament name", "player one", "player two"
        ]:
            continue
        if len(parts) == 3 and all(parts):
            tournament, p1, p2 = parts
        elif len(parts) == 2 and all(parts):
            p1, p2 = parts
            tournament = current_tournament
        else:
            raise ValueError(
                f"Invalid {source_name} row {line_number}: {line!r}. "
                "Expected Player One | Player Two or Tournament | Player One | Player Two."
            )
        key = pair_key(p1, p2)
        tournament_key = normalize_tournament(tournament)
        if key is None:
            raise ValueError(f"Invalid or identical player names in {source_name} row {line_number}.")
        rows.append({
            "line": line,
            "tournament": tournament,
            "tournament_key": tournament_key,
            "p1": p1,
            "p2": p2,
            "key": key,
        })
    identities = [(row["tournament_key"], row["key"]) for row in rows]
    if reject_duplicates and len(identities) != len(set(identities)):
        raise ValueError(f"{source_name} contains duplicate tournament/player-pair entries.")
    return rows


def load_watchlist(path="Matches.txt"):
    """Load valid watchlist entries and fail closed on malformed nonblank rows."""
    with open(path, encoding="utf-8") as handle:
        rows = parse_rows(handle, source_name=str(path))
    if not rows:
        raise ValueError(f"{path} contains no valid match rows.")
    return rows


def merge_new_matches(existing_lines, incoming_lines):
    """Append unique tournament/player identities; preserve original row order."""
    existing = parse_rows(existing_lines, source_name="Matches.txt")
    incoming = parse_rows(incoming_lines, source_name="NewMatches.txt", reject_duplicates=False)
    existing_by_identity = {(row["tournament_key"], row["key"]): row for row in existing}
    seen = set(existing_by_identity)
    additions = []
    duplicates = 0
    for row in incoming:
        identity = (row["tournament_key"], row["key"])
        if identity in seen:
            prior = existing_by_identity.get(identity)
            if prior and row.get("tournament") and row["tournament"] != prior.get("tournament"):
                prior["tournament"] = row["tournament"]
                prior["tournament_key"] = row["tournament_key"]
                prior["line"] = row["line"]
            duplicates += 1
            continue
        additions.append(row)
        seen.add(identity)
    return existing, additions, duplicates


def same_match(p1, p2, q1, q2):
    """The only allowed cross-source match comparison rule."""
    wanted = pair_key(p1, p2)
    return wanted is not None and wanted == pair_key(q1, q2)
