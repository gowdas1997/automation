"""Checks company career pages and emails new Cloud/DevOps jobs in Karnataka.

Uses only the public job APIs of Greenhouse, Lever, Ashby and SmartRecruiters.
companies.json = companies found by discover.py. config.json = your own extra
companies, job titles, skills, experience and locations.
"""
import html
import json
import os
import re
import smtplib
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

from experience import required_years

BASE = Path(__file__).resolve().parent
CONFIG_FILE = BASE / "config.json"
SEEN_FILE = BASE / "seen.json"
COMPANIES_FILE = BASE / "companies.json"

URLS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{}/jobs",
    "lever": "https://api.lever.co/v0/postings/{}?mode=json",
    "lever_eu": "https://api.eu.lever.co/v0/postings/{}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{}",
    # India jobs only, 100 per page
    "smartrecruiters": "https://api.smartrecruiters.com/v1/companies/{}/postings?country=in&limit=100",
}
REQUESTS_PER_SECOND = 5  # to each website, so that it does not block us
WORKERS_PER_SOURCE = 8
_lock = threading.Lock()
_next_time = {}  # website -> earliest time of the next request

SENIOR = re.compile(
    r"\b(senior|sr|staff|principal|lead|manager|director|head|architect|vp|avp|chief|expert|distinguished|iii|iv)\b", re.I
)

REMOTE = re.compile(r"\b(remote|work from home|wfh|home[- ]based|distributed)\b", re.I)
# Words that do not tie a remote job to any country
NOT_A_PLACE = re.compile(
    r"\b(remote|remotely|work from home|wfh|home[- ]based|distributed|worldwide|anywhere|global|globally"
    r"|any location|fully|only|first|job|role|position|in the world|100)\b|[^\w]|_", re.I
)


def read_jobs(source, data):
    """Convert each API's format into (id, title, locations, is_remote, url, description, posted date).

    description is None when the list does not contain it."""
    if source == "greenhouse":
        for j in data["jobs"]:
            # Greenhouse has no remote field, only the location text and the title
            remote = bool(REMOTE.search(j["title"]))
            yield j["id"], j["title"], [(j.get("location") or {}).get("name")], remote, j["absolute_url"], None, j.get("first_published")
    elif source in ("lever", "lever_eu"):
        for j in data:
            cat = j.get("categories") or {}
            places = [cat.get("location"), *(cat.get("allLocations") or [])]
            lists = [f"{x.get('text')}\n{x.get('content')}" for x in j.get("lists") or []]
            text = "\n".join([j.get("descriptionPlain") or "", *lists, j.get("additionalPlain") or ""])
            yield j["id"], j["text"], places, j.get("workplaceType") == "remote", j["hostedUrl"], text, j.get("createdAt")
    elif source == "ashby":
        for j in data["jobs"]:
            if j.get("isListed") is False:
                continue
            extra = [s.get("location") for s in j.get("secondaryLocations") or []]
            kind = j.get("workplaceType")
            remote = kind == "Remote" if kind else bool(j.get("isRemote"))
            yield j["id"], j["title"], [j.get("location"), *extra], remote, j["jobUrl"], j.get("descriptionPlain"), j.get("publishedAt")
    elif source == "smartrecruiters":
        for j in data["content"]:
            loc = j.get("location") or {}
            parts = [loc.get("city"), loc.get("region"), "India"]
            url = f"https://jobs.smartrecruiters.com/{j['company']['identifier']}/{j['id']}"
            yield j["id"], j["name"], [", ".join(p for p in parts if p)], bool(loc.get("remote")), url, None, j.get("releasedDate")


def days_old(posted):
    """Days since posting. None = the date is missing or not readable."""
    try:
        if isinstance(posted, (int, float)):  # Lever gives milliseconds
            date = datetime.fromtimestamp(posted / 1000, timezone.utc)
        else:
            date = datetime.fromisoformat(posted)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return max(0.0, (datetime.now(timezone.utc) - date).total_seconds() / 86400)


def wait_for_turn(host):
    """Space out the requests to one website."""
    with _lock:
        turn = max(time.monotonic(), _next_time.get(host, 0))
        _next_time[host] = turn + 1 / REQUESTS_PER_SECOND
    time.sleep(max(0, turn - time.monotonic()))


def pause(host, seconds):
    """The website says it is busy: hold back all requests to it."""
    with _lock:
        _next_time[host] = max(_next_time.get(host, 0), time.monotonic() + seconds)


def get_json(url):
    """GET with up to 3 tries when the server is busy."""
    request = urllib.request.Request(url, headers={"User-Agent": "career-watch/1.0"})
    host = urllib.parse.urlsplit(url).netloc
    for attempt in range(3):
        wait_for_turn(host)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            if error.code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise
            wait = error.headers.get("Retry-After") or ""
            pause(host, min(int(wait), 30) if wait.isdigit() else 5 * (attempt + 1))


def get_pages(source, company):
    url = URLS[source].format(urllib.parse.quote(company, safe="%"))
    data = get_json(url)
    yield data
    if source == "smartrecruiters":
        for offset in range(100, min(data["totalFound"], 2000), 100):
            yield get_json(f"{url}&offset={offset}")


def fetch(source, company, name=None):
    jobs = []
    for data in get_pages(source, company):
        for job_id, title, places, remote, url, text, posted in read_jobs(source, data):
            # dict.fromkeys removes duplicate locations but keeps their order
            places = list(dict.fromkeys(p.strip() for p in places if p))
            jobs.append({
                "key": f"{source}:{company}:{job_id}",
                "company": name or company,
                "title": " ".join(title.split()),
                "places": places,
                "location": "; ".join(places) or "Location not given",
                "remote": remote,
                "url": url,
                "text": text,
                "age": days_old(posted),
            })
    return jobs


def get_text(job):
    """Plain description. Greenhouse and SmartRecruiters need one more request."""
    text = job["text"]
    if text is None:
        source, company, job_id = job["key"].split(":", 2)
        company = urllib.parse.quote(company, safe="%")
        if source == "greenhouse":
            text = get_json(f"{URLS[source].format(company)}/{job_id}").get("content")
        elif source == "smartrecruiters":
            url = f"https://api.smartrecruiters.com/v1/companies/{company}/postings/{job_id}"
            sections = (get_json(url).get("jobAd") or {}).get("sections") or {}
            text = "\n".join((x or {}).get("text") or "" for x in sections.values() if isinstance(x, dict))
    text = html.unescape(html.unescape(text or ""))
    text = re.sub(r"</?(?:p|li|ul|ol|br|div|h\d)\b[^>]*>", "\n", text)
    return re.sub(r"<[^>]+>", "", text).replace("\xa0", " ")


def contains(text, words):
    """True if any word starts at a word boundary in text."""
    return any(re.search(r"(?<![a-z])" + re.escape(w.lower()), text.lower()) for w in words)


def has_place(place, names):
    """Whole words only, so that "india" does not match "Indiana"."""
    return any(re.search(r"(?<![a-z])" + re.escape(n) + r"(?![a-z])", place.lower()) for n in names)


def area(job, config):
    """"karnataka" = any job there (onsite too), "remote" = remote job that is
    open to India or to anywhere, None = not wanted."""
    if any(has_place(p, config["locations"]) for p in job["places"]):
        return "karnataka"
    if job["remote"] and not job["places"]:
        return "remote"
    for place in job["places"]:
        if "hybrid" in place.lower() or not (job["remote"] or REMOTE.search(place)):
            continue
        # Nothing left after removing the general words = no country is named
        if has_place(place, config["remote_locations"]) or not NOT_A_PLACE.sub("", place):
            return "remote"
    return None


def is_candidate(job, config):
    """Check date, title and place only; the description is read later."""
    title = job["title"]
    if job["age"] is not None and job["age"] > config.get("max_age_days", 7):
        return False
    return (
        not SENIOR.search(title)
        and contains(title, config["job_titles"] + config["other_titles"])
        and area(job, config) is not None
    )


def is_suitable(job, config):
    """Read the description: check experience, and skills for general titles."""
    try:
        text = get_text(job)
    except Exception as error:  # better to mail it than to miss it
        print(f"No description for {job['key']}: {error}")
        text = ""
    job["years"] = required_years(text)
    job["skills"] = [name for name, words in config["skills"].items() if has_place(text, words)]
    if job["years"] is not None and job["years"] > config["max_experience_years"]:
        return False
    if text and not contains(job["title"], config["job_titles"]):
        return len(job["skills"]) >= config["min_skills_for_other_titles"]
    return True


def check_company(source, company, name, config, seen):
    """Return (suitable new jobs, keys of all new jobs that were looked at)."""
    new = [j for j in fetch(source, company, name) if j["key"] not in seen and is_candidate(j, config)]
    return [j for j in new if is_suitable(j, config)], [j["key"] for j in new]


def send_mail(jobs, config):
    user = os.environ["MAIL_USER"]
    password = os.environ["MAIL_PASSWORD"].replace(" ", "")
    # Karnataka first, then remote; newest first in each group
    jobs = sorted(jobs, key=lambda j: (
        area(j, config) == "remote", 99 if j["age"] is None else j["age"]
    ))

    text, rows = [], []
    for j in jobs:
        tag = "[Remote] " if area(j, config) == "remote" else "[Karnataka] "
        years = "not given, check the job page" if j["years"] is None else f"from {j['years']:.1f} years"
        age = None if j["age"] is None else int(j["age"])
        posted = {None: "date not given", 0: "today", 1: "1 day ago"}.get(age, f"{age} days ago")
        info = f"Posted: {posted} | Experience: {years} | Skills: {', '.join(j['skills']) or 'not found'}"
        text.append(f"{tag}{j['title']}\n{j['company']} | {j['location']}\n{info}\n{j['url']}\n")
        rows.append(
            f"<p>{tag}<b><a href=\"{html.escape(j['url'])}\">{html.escape(j['title'])}</a></b>"
            f"<br>{html.escape(j['company'])} | {html.escape(j['location'])}"
            f"<br>{html.escape(info)}</p>"
        )

    message = EmailMessage()
    first = f"{jobs[0]['title']} - {jobs[0]['company']}"
    more = f" (+{len(jobs) - 1} more)" if len(jobs) > 1 else ""
    message["Subject"] = f"New job: {first}{more}"
    message["From"] = user
    message["To"] = os.environ.get("MAIL_TO") or user
    message.set_content("\n".join(text))
    message.add_alternative("".join(rows), subtype="html")

    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as smtp:
        smtp.login(user, password)
        smtp.send_message(message)


def load_targets(config):
    """Discovered companies plus the ones added by hand in config.json."""
    found = json.loads(COMPANIES_FILE.read_text()) if COMPANIES_FILE.exists() else {}
    targets = {(s, slug): name for s, names in found.items() for slug, name in names.items()}
    for source, slugs in config["companies"].items():
        for slug in slugs:
            targets.setdefault((source, slug), slug)
    return targets


def main():
    missing = [n for n in ("MAIL_USER", "MAIL_PASSWORD") if not os.environ.get(n)]
    if missing:
        sys.exit("Missing GitHub secret: " + ", ".join(missing))

    config = json.loads(CONFIG_FILE.read_text())
    seen = set(json.loads(SEEN_FILE.read_text())) if SEEN_FILE.exists() else set()
    targets = load_targets(config)

    new, looked_at, failed = [], [], 0
    # One pool per source, so a slow website does not hold up the others
    pools = {source: ThreadPoolExecutor(WORKERS_PER_SOURCE) for source, _ in targets}
    futures = [(s, c, pools[s].submit(check_company, s, c, n, config, seen)) for (s, c), n in targets.items()]
    for source, company, future in futures:
        try:
            jobs, keys = future.result()
        except Exception as error:  # one broken company must not stop the others
            failed += 1
            print(f"SKIP {source}/{company}: {error}")
            continue
        new += jobs
        looked_at += keys

    if targets and failed == len(targets):
        sys.exit("Every company failed, check the log above")

    if new:
        send_mail(new, config)
    if looked_at:
        # Reached only if the mail was sent, so a failed mail is retried next run
        seen.update(looked_at)
        SEEN_FILE.write_text(json.dumps(sorted(seen), indent=1) + "\n")
    print(f"{len(targets)} companies checked, {failed} failed, {len(new)} new job(s) mailed")


if __name__ == "__main__":
    main()
