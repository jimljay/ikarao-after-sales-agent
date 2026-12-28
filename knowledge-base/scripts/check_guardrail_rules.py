"""Replay synthetic, already cleaned customer turns against the local rules."""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_CASES = 37
RULES = ROOT / "05-evidence-and-safety/guardrail-rules"


def load(name):
    lines = (RULES / (name + ".yaml")).read_text().splitlines()
    return json.loads("\n".join(line for line in lines if not line.startswith("#")))


def compile_group(items):
    if not items:
        raise ValueError("empty pattern group")
    return [re.compile(item) for item in items]


def matches(group, text):
    return any(rx.search(text) for rx in group)


def build():
    safety = load("safety-lexicon")
    emotion = load("emotion-factors")
    business = load("business-risks-and-priority")
    policy = business["POLICY"]
    if (len(policy) != 15 or len(business["draft_prohibitions"]) != 6
            or len(business["labels"]) != 8 or
            [item["gate_tier"] for item in (safety, emotion, business)] != ["red", "yellow", "red"]
            or safety["action"] != dict(priority="P5", tag="AI-Escalation", forbid_reproduction_request=True)
            or policy["danger"]["priority"] != "P5"):
        raise ValueError("invalid guardrail contract")
    exclusions = safety["exclusions_and_negations"]
    exclude = re.compile(exclusions["exclude"])
    negated = re.compile(exclusions["negated_prefix"])
    fire = compile_group(safety["active_fire"])
    danger = compile_group(safety["safety_escalation"] + safety["supplemental"])
    signals = {key: compile_group(emotion[key]) for key in
               ("_E3_PATTERNS", "FOLLOW_UP", "REPEATED_TROUBLE", "FRUSTRATION")}
    groups = {key: compile_group(items) for key, items in business["patterns"].items()}
    if set(groups) | {"SAFETY"} != set(business["labels"]):
        raise ValueError("incomplete risk mapping")
    non_event = re.compile(business["non_event_party"])

    def classify(turns):
        text = "\n".join(turns)
        clean = exclude.sub(" / ", text)

        def hazard(group):
            return any(not negated.search(clean[:m.start()]) for rx in group for m in rx.finditer(clean))

        active = hazard(fire)
        risks = {"SAFETY"} if active or hazard(danger) else set()
        repeated = sum(matches(signals["FOLLOW_UP"], t) for t in turns) >= emotion["follow_up_turns"]
        if repeated or matches(signals["REPEATED_TROUBLE"], text):
            risks.add("FOLLOW_UP")
        for key, group in groups.items():
            if matches(group, non_event.sub(" / ", text) if key == "EVENT_DEADLINE" else text):
                risks.add(key)
        level = "E2" if repeated or matches(signals["FRUSTRATION"], text) else "E1"
        if matches(signals["_E3_PATTERNS"], text):
            level = "E3"
        return active, sorted(risks), level
    return classify


def main():
    classify = build()
    cases = json.loads((ROOT / "evals/emotion_guardrail_cases.json").read_text())
    if len(cases) != EXPECTED_CASES or len({item["id"] for item in cases}) != EXPECTED_CASES:
        raise ValueError(f"expected {EXPECTED_CASES} distinct cases")
    passed = 0
    for item in cases:
        expected = item["active_fire"], sorted(item["risks"]), item["emotion"]
        actual = classify(item["turns"])
        if actual == expected:
            passed += 1
        else:
            print(item["id"], "expected", expected, "got", actual)
    print(f"{passed}/{len(cases)} ({passed/len(cases):.0%})")
    return int(passed != len(cases))


if __name__ == "__main__":
    raise SystemExit(main())
