"""Reads the experience a job description asks for."""
import re

WORDS = {w: str(n) for n, w in enumerate(
    "zero one two three four five six seven eight nine ten".split())}
NUMBER = r"(\d{1,2}(?:\.\d)?)"
YEARS = re.compile(
    NUMBER + r"\s*(\+|plus)?\s*(?:(?:-|to|or)\s*" + NUMBER + r"\s*(?:\+|plus)?\s*)?"
    r"\s*(years?|yrs?|yoe|months?)\b", re.I
)
FRESHER = re.compile(r"\bfreshers?\b(?!\s*(?:need not|not|do not|don't|please))|\bno (?:prior |previous )?experience (?:is )?(?:required|needed)", re.I)
# Lines about the company itself, or about nice-to-have skills, are not a requirement
IGNORE = re.compile(
    r"\b(we have|we've|we are|we're|our|founded|preferred|nice to have|bonus|a plus|contract|bond|vesting|history)\b", re.I
)
CONTEXT = re.compile(r"experience|\bexp\b|\byoe\b|hands[- ]on|working (?:with|on|in|as)|background", re.I)


def required_years(text):
    """Lowest experience that is accepted: "1-3 years" = 1, "5+ years" = 5,
    fresher = 0, None = the description does not say."""
    text = re.sub(r"[\u2010-\u2015\u2212~]", "-", text)
    text = re.sub(r"\b(" + "|".join(WORDS) + r")\b(?:\s*\(\d+\))?",
                  lambda m: WORDS[m.group(1).lower()], text, flags=re.I)
    found = []
    for line in re.split(r"[\n;•]|\.\s", text):
        if IGNORE.search(line):
            continue
        for m in YEARS.finditer(line):
            low, plus, _, unit = m.groups()
            years = float(low) / (12 if unit.lower().startswith("month") else 1)
            if years <= 15 and (plus or CONTEXT.search(line)):
                found.append(years)
    if found:
        # "5+ years DevOps, 1+ year Terraform" really needs 5
        return max(found)
    return 0.0 if FRESHER.search(text) else None
