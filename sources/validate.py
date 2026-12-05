"""Check that the spec, sources.yaml, facts.yaml, and the snapshots agree.

    uv run python -m sources.validate
    uv run python -m sources.validate --allow-missing   # before every snapshot exists

Checks:

1. The source ids in SPEC.md GROUND-1 match sources.yaml exactly.
2. Every source id cited in facts.yaml exists in sources.yaml, and every cited
   fact has a `verified` date.
3. Every user-facing source URL and every URL in facts.yaml is on a host in
   facts.yaml `link_allowlist` (SEC-1).
4. Every snapshot source has files in data/sources/<id>/ with complete front
   matter, unique section ids, and a body that matches its sha256.
5. Key numbers in facts.yaml appear in the saved source text, so a fact
   cannot drift from its source unnoticed.

Exits 1 if any check fails.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
import urllib.parse
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
FRONT_MATTER_FIELDS = {"source_id", "section_id", "title", "url", "order", "retrieved", "sha256"}


def load_yaml(name: str):
    return yaml.safe_load((REPO_ROOT / name).read_text())


def spec_source_ids() -> set[str]:
    """Source ids from the GROUND-1 table: rows that start with | `id` |."""
    spec = (REPO_ROOT / "SPEC.md").read_text()
    table = spec.split("**GROUND-1.**", 1)[1].split("**GROUND-2.**", 1)[0]
    return set(re.findall(r"^\| `([a-z0-9-]+)` \|", table, re.M))


def cited_sources(node, path=""):
    """Yield (path, block) for every source-citing block in facts.yaml."""
    if isinstance(node, dict):
        if "id" in node and "url" in node:
            yield path, node
        for key, value in node.items():
            yield from cited_sources(value, f"{path}.{key}" if path else key)
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from cited_sources(value, f"{path}[{i}]")


def urls_in(node):
    if isinstance(node, dict):
        for value in node.values():
            yield from urls_in(value)
    elif isinstance(node, list):
        for value in node:
            yield from urls_in(value)
    elif isinstance(node, str) and node.startswith("http"):
        yield node


def read_section(path: Path) -> tuple[dict, str]:
    _, front, body = path.read_text().split("---\n", 2)
    return yaml.safe_load(front), body


def section_text(source_id: str) -> str:
    folder = REPO_ROOT / "data" / "sources" / source_id
    return "\n".join(read_section(p)[1] for p in sorted(folder.glob("*.md")))


def pct(value: float) -> str:
    """Regex for a percentage as the sources print it: 3, 3.0, 4.5, 3.38."""
    # The lookbehind stops 0% from matching inside 10%.
    return r"(?<![\d.])" + re.escape(f"{value:g}") + r"\s*%"


def usd(value: int) -> str:
    return re.escape(f"${value:,}")


def fact_checks(facts: dict) -> list[tuple[str, str, str]]:
    """(description, source_id, regex) for each number checked against its source."""
    checks = []
    for order in facts["rgb_apartment_orders"]:
        for term in ("one_year", "two_year"):
            value = order[f"{term}_lease_increase_percent"]
            checks.append(
                (f"Order #{order['order']} {term} lease {value}%", "rgb-apartment-orders",
                 rf"{term.replace('_', '-')} lease commencing on or after {order['lease_start_from']:%B} [^%]*?{pct(value)}")
            )
    for year in facts["good_cause"]["local_rent_standard"]["published"]:
        # The notice's CPI table has two columns, NYC region first, then the
        # Northeast region, so the NYC figure is the first one after the label.
        checks.append((f"CPI change {year['cpi_change_percent']}% (NYC region)", "dhcr-good-cause",
                       rf"Annual % Change in\s+Consumer Price Index for\s+{pct(year['cpi_change_percent'])}"
                       rf".*?\({re.escape(year['cpi_period'])}\)"))
    lux = facts["good_cause"]["exemptions"]["luxury_threshold_usd_by_unit_size"]
    row = r"\s+".join(usd(lux[k]) for k in ("studio", "one_bedroom", "two_bedroom", "three_bedroom", "four_bedroom"))
    checks.append(("245% FMR row for NYC counties", "dhcr-good-cause", r"Kings County\s+" + row))
    deposit = facts["security_deposit"]
    if deposit["max_months_rent"] == 1:
        checks.append(("deposit cap one month (FAQ)", "rgb-faq-security-deposits", r"no more than one month.s rent"))
        checks.append(("deposit cap one month (statute)", "hstpa-2019", r"shall exceed the amount of one month.s rent"))
    checks.append((f"deposit return {deposit['return_deadline_days']} days", "rgb-faq-security-deposits",
                   r"within (fourteen|14) days"))
    fees = facts["fees"]
    if fees["application_fee_max_usd"] == 20:
        checks.append(("application fee $20", "nys-rpp-a7", r"or\s+twenty\s+dollars,\s+whichever\s+is\s+less"))
    if (fees["late_fee_max_usd"], fees["late_fee_max_percent_of_rent"]) == (50, 5):
        checks.append(("late fee $50 / 5%", "nys-rpp-a7", r"fifty\s+dollars\s+or\s+five\s+percent"))
    lrs = facts["good_cause"]["local_rent_standard"]
    if (lrs["inflation_index_base_percent"], lrs["cap_percent"]) == (5, 10):
        checks.append(("inflation index base 5%", "nys-rpp-a6a", r"five\s+percent\s+plus\s+the\s+annual\s+percentage\s+change"))
        checks.append(("local rent standard cap 10%", "nys-rpp-a6a", r"inflation\s+index\s+or\s+ten\s+percent,\s+whichever\s+is\s+lower"))
    ren = facts["rent_stabilized_renewal"]
    w = ren["nyc_offer_window_days_before_expiration"]
    checks.append((f"NYC renewal offer {w['min']}-{w['max']} days before expiration", "dhcr-fact-sheet-4",
                   rf"not\s+more\s+than\s+{w['max']}\s+days\s+and\s+not\s+less\s+than\s+{w['min']}\s+days"))
    checks.append((f"tenant has {ren['tenant_days_to_accept']} days to accept", "dhcr-fact-sheet-4",
                   rf"tenant\s+has\s+{ren['tenant_days_to_accept']}\s+days\s+to\s+choose"))
    checks.append((f"owner returns signed copy within {ren['owner_returns_signed_copy_days']} days", "dhcr-fact-sheet-4",
                   rf"tenant\s+within\s+{ren['owner_returns_signed_copy_days']}\s+days"))
    checks.append(("late non-renewal notice entitles tenant to renewal", "dhcr-fact-sheet-4",
                   r"Failure\s+to\s+serve\s+this\s+notice.{0,80}entitle\s+the\s+tenant\s+to\s+a\s+renewal\s+lease"))
    lim = ren["owner_use_refusal_limits"]
    if (lim["not_if_household_member_age_at_least"], lim["not_if_tenant_in_building_years_at_least"]) == (62, 15):
        checks.append(("owner-use limits: 62 or older, 15 years", "hstpa-2019",
                       r"sixty-two\s+years\s+of\s+age\s+or\s+older.{0,120}fifteen\s+years\s+or\s+more"))
    if ren["primary_residence_case_notice_days"] == 30:
        checks.append(("primary residence case needs 30 days notice", "hstpa-2019",
                       r"primary\s+residence\s+unless\s+the\s+owner.{0,60}thirty\s+days\s+notice"))
    assets = facts["lottery_assets"]
    for ami, limit in assets["rental_asset_limit_usd_by_ami_percent"].items():
        checks.append((f"rental asset limit at {ami}% AMI", "hdc-asset-limits",
                       rf"(?m)^{ami}%\s+{usd(limit)}\b"))
    checks.append((f"no property within {assets['rental_no_residential_property_within_miles']} miles",
                   "hdc-asset-limits", r"within\s+one\s+hundred\s+\(100\)\s+miles"))
    checks.append(("retirement and college savings excluded", "hdc-asset-limits",
                   r"retirement\s+funds\s+and\s+college\s+savings\s+accounts\s+are\s+not\s+subject"))
    hot = facts["housing_rules"]["hot_water"]
    if (hot["minimum_fahrenheit"], hot["mixing_valve_minimum_fahrenheit"]) == (120, 110):
        checks.append(("hot water 120°F", "nyc-hmc", r"one\s+hundred\s+twenty\s+degrees\s+Fahrenheit"))
        checks.append(("mixing valve not below 110°F", "nyc-hmc", r"one\s+hundred\s+ten\s+degrees"))
        checks.append(("hot water 6 a.m. to midnight", "nyc-hmc", r"six\s+a\.m\.\s+and\s+midnight"))
    if hot["hpd_violation_above_fahrenheit"] == 130:
        checks.append(("HPD hot-water violation above 130°F", "hpd-heat-hot-water",
                       r"below\s+120\s+degrees.{0,80}above\s+130\s+degrees"))
        checks.append(("HPD violation summary says 24 hours", "hpd-heat-hot-water",
                       r"hot\s+water\s+24\s+hours\s+a\s+day"))
    heat = facts["housing_rules"]["heat"]
    if (heat["day_minimum_fahrenheit"], heat["night_minimum_fahrenheit"],
            heat["day_when_outside_below_fahrenheit"]) == (68, 62, 55):
        checks.append(("NYC daytime heat 68°F below 55°F outside", "nyc-hmc",
                       r"sixty-eight\s+degrees\s+Fahrenheit\s+whenever\s+the\s+outside\s+temperature\s+falls\s+below\s+fifty-five"))
        checks.append(("NYC nighttime heat 62°F", "nyc-hmc", r"at\s+least\s+sixty-two\s+degrees\s+Fahrenheit"))
        checks.append(("heat season October 1 through May 31", "nyc-hmc",
                       r"October\s+first\s+through\s+May\s+thirty-first"))
    if (heat["state_floor_night_fahrenheit"], heat["state_floor_night_when_outside_below_fahrenheit"]) == (55, 40):
        checks.append(("MDL nighttime floor 55°F below 40°F outside", "nys-mdw",
                       r"at\s+least\s+fifty-five\s+degrees\s+Fahrenheit.{0,400}below\s+forty\s+degrees"))
    checks.append(("MDL requires hot water at all hours for covered buildings", "nys-mdw",
                   r"hot\s+and\s+cold\s+water\s+at\s+all\s+times\s+of\s+the\s+year,\s+during\s+all\s+hours"))
    repairs = facts["housing_rules"]["repairs"]
    if (repairs["non_hazardous_correction_days"], repairs["hazardous_correction_days"],
            repairs["immediately_hazardous_correction_hours"]) == (90, 30, 24):
        checks.append(("non-hazardous correction 90 days", "nyc-hmc",
                       r"ninety\s+days\s+from\s+the\s+date\s+of\s+mailing.{0,40}non-hazardous"))
        checks.append(("hazardous correction 30 days", "nyc-hmc",
                       r"thirty\s+days\s+from\s+the\s+date\s+of\s+mailing.{0,40}hazardous"))
        checks.append(("immediately hazardous correction 24 hours", "nyc-hmc",
                       r"twenty-four\s+hours\s+in\s+the\s+case\s+of\s+immediately\s+hazardous"))
    checks.append(("owner keeps the premises in good repair", "nyc-hmc",
                   r"keep\s+the\s+premises\s+in\s+good\s+repair"))
    checks.append(("mold work includes correcting a leak", "nyc-hmc", r"moisture\s+or\s+leak\s+conditions"))
    mold = facts["housing_rules"]["mold_pests"]
    if (mold["mold_non_hazardous_under_square_feet"], mold["mold_hazardous_through_square_feet"],
            mold["immediately_hazardous_mold_or_pest_correction_days"]) == (10, 30, 21):
        checks.append(("mold under 10 square feet is non-hazardous", "nyc-hmc",
                       r"less\s+than\s+ten\s+square\s+feet"))
        checks.append(("mold of 10 to 30 square feet is hazardous", "nyc-hmc",
                       r"ten\s+square\s+feet\s+and\s+thirty\s+square\s+feet"))
        checks.append(("immediately hazardous mold corrected in 21 days", "nyc-hmc",
                       r"immediately\s+hazardous\s+violation.{0,240}twenty-one\s+days\s+after\s+service"))
    if mold["building_apartments_minimum"] == 3:
        checks.append(("Local Law 55 covers buildings of 3 or more apartments", "hpd-indoor-allergens",
                       r"three\s+or\s+more\s+apartments"))
    lead = facts["housing_rules"]["lead_paint"]
    if (lead["applicable_age_under_years"], lead["resides_hours_per_week"]) == (6, 10):
        checks.append(("child of applicable age is under six", "nyc-health-code-173",
                       r"less\s+than\s+six\s+years\s+of\s+age"))
        checks.append(("resides means 10 or more hours a week", "nyc-hmc",
                       r"10\s+or\s+more\s+hours\s+per\s+week"))
        checks.append(("HPD states under six and 10 hours", "hpd-lead",
                       r"under\s+the\s+age\s+of\s+six\s+years\s+old\s+routinely\s+spending\s+10\s+or\s+more\s+hours"))
    if lead["presumption_if_erected_before_year"] == 1960:
        checks.append(("lead investigation in pre-1960 buildings", "nyc-hmc",
                       r"erected\s+prior\s+to\s+January\s+first,\s+nineteen\s+hundred\s+sixty"))
    if str(lead["child_in_occupancy_abatement_deadline"]) == "2027-07-01":
        checks.append(("lead abatement deadline July 1, 2027", "nyc-hmc", r"July\s+1,\s+2027"))
    household = facts["housing_rules"]["household"]
    if household["separation_absence_months"] == 6:
        checks.append(("separation needs one of the handbook proofs", "hpd-marketing-handbook",
                       r"separation\s+agreement\s+filed\s+with\s+the\s+county\s+clerk"))
        checks.append(("judgment of separation is a proof", "hpd-marketing-handbook",
                       r"judgment\s+of\s+separation\s+granted\s+by\s+the\s+New\s+York\s+Supreme"))
        checks.append(("filed summons, complaint, and affidavit of service", "hpd-marketing-handbook",
                       r"Summons\s+and\s+Complaint\s+and\s+an\s+Affidavit\s+of\s+Service"))
        checks.append(("six months' documented absence", "hpd-marketing-handbook", r"six\s+months"))
        checks.append(("a self-statement alone is not enough", "hpd-marketing-handbook",
                       r"self-statement\s+alone\s+is\s+not\s+sufficient"))
    if household["minor_under_years"] == 18:
        checks.append(("a minor is under 18", "hpd-marketing-handbook", r"under\s+the\s+age\s+of\s+18\s+years"))
        checks.append(("adults' employment income is documented", "hpd-marketing-handbook",
                       r"all\s+adult\s+household\s+members\s+reporting"))
    return checks


# Flat fields that sources.validate already checks, and the labeled figure that
# must carry the same value. (topic, figure id, flat field, source id, governs in NYC)
LABELED_FIGURES = (
    ("hot_water", "code_temperature", "minimum_fahrenheit", "nyc-hmc", True),
    ("hot_water", "mixing_valve_floor", "mixing_valve_minimum_fahrenheit", "nyc-hmc", True),
    ("hot_water", "code_hours", "code_hours", "nyc-hmc", True),
    ("hot_water", "hpd_hours", "hpd_violation_summary_hours", "hpd-heat-hot-water", False),
    ("hot_water", "hpd_violation_above", "hpd_violation_above_fahrenheit", "hpd-heat-hot-water", False),
    ("heat", "nyc_day_temperature", "day_minimum_fahrenheit", "nyc-hmc", True),
    ("heat", "nyc_day_outdoor", "day_when_outside_below_fahrenheit", "nyc-hmc", True),
    ("heat", "nyc_night_temperature", "night_minimum_fahrenheit", "nyc-hmc", True),
    ("heat", "mdl_night_floor", "state_floor_night_fahrenheit", "nys-mdw", False),
    ("heat", "mdl_night_outdoor", "state_floor_night_when_outside_below_fahrenheit", "nys-mdw", False),
)


def housing_label_errors(facts: dict) -> list[str]:
    """The prompt does not carry these figures. The labeled copies must match the checked fields,
    name a real source, and mark exactly one side of each discrepancy as governing in NYC."""
    errors = []
    rules = facts["housing_rules"]
    for topic, fid, field, source_id, governs in LABELED_FIGURES:
        block = rules[topic]
        figures = {f["id"]: f for f in block.get("figures", [])}
        fig = figures.get(fid)
        if fig is None:
            errors.append(f"housing_rules.{topic} has no figure {fid}")
            continue
        if fig.get("value") != block.get(field):
            errors.append(f"housing_rules.{topic} figure {fid} is {fig.get('value')!r}, not the checked field {field}")
        if fig.get("source_id") != source_id:
            errors.append(f"housing_rules.{topic} figure {fid} cites {fig.get('source_id')}, not {source_id}")
        if fig.get("governs_in_nyc") is not governs:
            errors.append(f"housing_rules.{topic} figure {fid} governs_in_nyc is {fig.get('governs_in_nyc')}")
        if not fig.get("jurisdiction"):
            errors.append(f"housing_rules.{topic} figure {fid} has no jurisdiction")
    for topic in ("hot_water", "heat"):
        figures = {f["id"]: f for f in rules[topic].get("figures", [])}
        for disc in rules[topic].get("discrepancies", []):
            gov = figures.get(disc.get("governing_figure"))
            other = figures.get(disc.get("other_figure"))
            label = f"housing_rules.{topic} discrepancy {disc.get('id')}"
            if gov is None or other is None:
                errors.append(f"{label} names a figure that is not defined")
                continue
            if not gov.get("governs_in_nyc") or other.get("governs_in_nyc"):
                errors.append(f"{label} must mark only the governing figure as governs_in_nyc")
            if not disc.get("say"):
                errors.append(f"{label} has no say text")
    handbook = section_text("hpd-marketing-handbook")
    for rule in rules["household"].get("do_not_apply", []):
        if rule.get("source_id") != "hpd-marketing-handbook":
            errors.append(f"do_not_apply {rule.get('id')} is not tied to the Marketing Handbook")
        if not rule.get("claim") or not rule.get("reason"):
            errors.append(f"do_not_apply {rule.get('id')} needs a claim and a reason")
    if re.search(r"50\s*%|percent of the time|half the time", handbook, re.I):
        errors.append("Marketing Handbook snapshot states a percent-of-time custody test; update do_not_apply")
    if re.search(r"10\s+or\s+more\s+hours\s+per\s+week", handbook, re.I):
        errors.append("Marketing Handbook snapshot uses the lead-paint hours test; update do_not_apply")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--allow-missing", action="store_true",
                        help="warn instead of fail when a snapshot source has no files yet")
    args = parser.parse_args(argv)

    errors: list[str] = []
    warnings: list[str] = []
    registry = {s["id"]: s for s in load_yaml("sources.yaml")["sources"]}
    facts = load_yaml("facts.yaml")
    allow = set(facts["link_allowlist"])

    # 1. Spec and registry agree.
    spec_ids = spec_source_ids()
    for sid in sorted(spec_ids - registry.keys()):
        errors.append(f"SPEC.md lists {sid!r} but sources.yaml does not")
    for sid in sorted(registry.keys() - spec_ids):
        errors.append(f"sources.yaml lists {sid!r} but SPEC.md GROUND-1 does not")

    # 2. Facts cite known sources and are verified.
    for path, block in cited_sources(facts):
        if block["id"] not in registry:
            errors.append(f"facts.yaml {path} cites unknown source {block['id']!r}")
        if not block.get("verified"):
            errors.append(f"facts.yaml {path} has no verified date")

    # 3. Links stay on allowlisted hosts.
    user_urls = [s["url"] for s in registry.values() if s.get("user_facing", True)]
    fact_urls = [u for u in urls_in(facts) if u != facts["lottery_sync"]["api_base_url"]]
    for url in user_urls + fact_urls:
        host = urllib.parse.urlparse(url).hostname
        if host not in allow:
            errors.append(f"{url} is on {host}, which is not in link_allowlist")

    # 4. Snapshots are complete and intact.
    missing: set[str] = set()
    for sid, source in registry.items():
        if source["kind"] != "snapshot":
            continue
        files = sorted((REPO_ROOT / "data" / "sources" / sid).glob("*.md"))
        if not files:
            missing.add(sid)
            (warnings if args.allow_missing else errors).append(
                f"no snapshot for {sid!r}; run: uv run python -m sources.snapshot --only {sid}")
            continue
        seen: set[str] = set()
        for f in files:
            front, body = read_section(f)
            if lacking := FRONT_MATTER_FIELDS - front.keys():
                errors.append(f"{f.name}: missing front matter {sorted(lacking)}")
                continue
            if front["source_id"] != sid:
                errors.append(f"{f.name}: source_id {front['source_id']!r} is in folder {sid!r}")
            if front["section_id"] in seen:
                errors.append(f"{f.name}: duplicate section_id {front['section_id']!r}")
            seen.add(front["section_id"])
            text = body.split("\n", 3)[3].rstrip("\n") if body.count("\n") >= 3 else ""
            if hashlib.sha256(text.encode()).hexdigest() != front["sha256"]:
                errors.append(f"{f.name}: body does not match sha256 (edited by hand?)")

    # 4b. Labeled housing figures match the checked fields and mark who governs.
    for message in housing_label_errors(facts):
        errors.append(message)

    # 5. Numbers in facts.yaml appear in their sources.
    checked = 0
    for desc, sid, pattern in fact_checks(facts):
        if sid in missing:
            warnings.append(f"not checked, no snapshot for {sid}: {desc}")
            continue
        if re.search(pattern, section_text(sid), re.I | re.S):
            checked += 1
        else:
            errors.append(f"fact not found in {sid} snapshot: {desc}")

    for w in warnings:
        print(f"warning  {w}")
    for e in errors:
        print(f"ERROR    {e}")
    print(f"{len(errors)} errors, {len(warnings)} warnings, {checked} facts matched their sources")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
