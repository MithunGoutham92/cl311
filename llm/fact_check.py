"""CL311.C Fact Checking: checks that each sentence of a reply is backed up by the ticket or the city policy.

Function: check_reply(reply, ticket)

Input:
    reply (str): the draft reply in English.
    ticket (dict): needs id (str) and team (str).
    Sample: "Your ticket number is T-0001. A crew will come tomorrow.",
            {"id": "T-0001", "team": "public_works"}

Output (dict):
    supported (bool): True if every sentence has a source.
    claims (list of dict): one for each sentence, with:
        claim (str): the sentence.
        source (str or None): "ticket", "policy", or None if nothing backs it up.
    Sample: {"supported": False,
             "claims": [{"claim": "Your ticket number is T-0001.", "source": "ticket"},
                        {"claim": "A crew will come tomorrow.", "source": None}]}

The city policy is in data/policy.txt.
Raises ValueError if the LLM's answer can't be used.
Test it: python3 llm/fact_check.py      Score it: python3 score.py fact_check
"""
import re
import ollama

# This lets the file work both as "python3 llm/fact_check.py" and as "from llm.fact_check import ...".
if __package__:
    from .utils import load_text, split_sentences, read_json
else:
    from utils import load_text, split_sentences, read_json

SOURCES = ["ticket", "policy", "none"]


instruction = """You are a fact-checking assistant for Tacoma FIRST 311.
Your job is to check whether one sentence in a draft reply
is supported by the provided ticket information or city policy.
Choose exactly one source: ticket, policy, or none."""

context = """There are three possible sources:
- ticket: The sentence is directly supported by the ticket's
  information, including its ticket ID and assigned team.
- policy: The sentence is supported by the provided Tacoma
  FIRST 311 city policy.
- none: Neither the ticket nor the policy supports the sentence.

Rules:
1. Only use information actually provided in the ticket or policy.
2. Do not assume, guess, or invent information.
3. A sentence about a service team must match the ticket's team.
4. Every specific detail in the sentence (a number of days, a time,
   a team name, a service) must match the ticket or the policy.
   If one detail is different or missing from the sources, choose none.
5. Promises about specific arrival dates, repair schedules,
   or completed work are unsupported unless the policy explicitly
   states them. Choose none.
6. Costs, fees, fines, refunds, and promises that a named person or
   crew will do something are none unless the policy states them.
7. Choose ticket if the ticket itself supports the sentence.
   Otherwise choose policy if the policy supports it.
   Otherwise choose none."""

examples = """Example 1:
Ticket: id T-9000, team public_works
Sentence: Your ticket number is T-9000.
Output: {"source": "ticket"}

Example 2:
Ticket: id T-9000, team public_works
Policy: Streetlight outages are usually repaired within 10 business days.
Sentence: Streetlight outages are usually repaired within 10 business days.
Output: {"source": "policy"}

Example 3:
Ticket: id T-9000, team public_works
Sentence: A crew will arrive tomorrow.
Output: {"source": "none"}

Example 4:
Ticket: id T-9000, team public_works
Policy: Streetlight outages are usually repaired within 10 business days.
Sentence: Streetlight outages are repaired within 1 business day.
Output: {"source": "none"}

Example 5:
Ticket: id T-9000, team public_works
Sentence: You will receive a refund within 30 days.
Output: {"source": "none"}"""

output_format = """Return exactly one JSON object with one key:
"source".

The value must be exactly one of these strings:
"ticket", "policy", or "none".

Example valid outputs:
{"source": "ticket"}
{"source": "policy"}
{"source": "none"}

Do not include explanations, additional keys, or Markdown.
"""



def build_prompt(sentence, ticket, policy):
    prompt = f"""<instruction>{instruction}</instruction>
<context>{context}</context>
<examples>{examples}</examples>
<output_format>{output_format}</output_format>
<query>Ticket: id {ticket["id"]}, team {ticket["team"]}
City policy:
{policy}
Sentence: {sentence}
Output:</query>"""
    return prompt


def clean(text):
    """Lowercase, trim and drop the final period so two sentences can be compared."""
    return " ".join(text.lower().strip().rstrip(".!?").split())


def read_requests(policy):
    """Reads the request lines of the policy into a list of dicts:
    topic ("Reports about ..."), team and days. Other lines are skipped."""
    requests = []
    pattern = r"^(Reports about .+?) go to (.+?)\. The estimated completion time is (\d+) business days\.?$"
    for line in policy.splitlines():
        match = re.match(pattern, line.strip())
        if match:
            requests.append({"topic": match.group(1),
                             "team": match.group(2),
                             "days": int(match.group(3))})
    return requests


def check_with_policy_lines(sentence, previous, requests):
    """Code checks sentences that copy a policy request line.
    Returns (True, source) if code could decide, or (False, None) if the LLM must decide."""
    text = clean(sentence)

    # "Reports about X go to Team." -> policy only if the team is the right one.
    if " go to " in text:
        topic, team = text.split(" go to ", 1)
        for request in requests:
            if clean(request["topic"]) == topic:
                if clean(request["team"]) == team:
                    return True, "policy"
                return True, None

    # "The estimated completion time is N business days." -> N must belong to
    # the request named in the sentence before it.
    match = re.fullmatch(r"the estimated completion time is (\d+) business days", text)
    if match and previous and " go to " in clean(previous):
        topic = clean(previous).split(" go to ", 1)[0]
        for request in requests:
            if clean(request["topic"]) == topic:
                if request["days"] == int(match.group(1)):
                    return True, "policy"
                return True, None

    return False, None


STOP_WORDS = set("a an the is are be will you your for to of in on at by and or there this that it its can also from with we has have been no".split())


def key_words(text):
    """The important words of a text: lowercase, no small filler words, no plural s."""
    words = re.findall(r"[a-z0-9]+", text.lower())
    return [w.rstrip("s") for w in words if len(w) >= 3 and w not in STOP_WORDS]


def mostly_in_policy(sentence, policy):
    """True if at least 75% of the sentence's key words appear in the policy.
    The LLM sometimes says 'policy' for a sentence that only sounds official,
    like a fee or a promise, so code double-checks its 'policy' answers."""
    words = key_words(sentence)
    if not words:
        return True
    policy_words = set(key_words(policy))
    found = 0
    for word in words:
        if word in policy_words:
            found += 1
    return found / len(words) >= 0.75


def ask_source(sentence, ticket, policy):
    """Ask the LLM about one sentence. Returns "ticket", "policy" or None.
    Tries up to 3 times; raises ValueError if no answer is usable."""
    prompt = build_prompt(sentence, ticket, policy)

    for attempt in range(3):
        output = ollama.generate(
            model="llama3.2",
            prompt=prompt,
            format="json",
            options={"num_predict": 500}
        )

        answer = read_json(output.response)
        source = answer.get("source")

        if source in SOURCES:
            if source == "none":
                return None
            return source

    raise ValueError("The LLM did not return a usable source for: " + sentence)


def check_reply(reply, ticket):
    policy = load_text("policy.txt")
    requests = read_requests(policy)
    sentences = split_sentences(reply)
    claims = []
    previous = None

    for sentence in sentences:
        # 1. A sentence with the ticket number comes from the ticket.
        if ticket["id"] in sentence:
            source = "ticket"
        else:
            # 2. Code compares sentences that copy a policy request line.
            decided, source = check_with_policy_lines(sentence, previous, requests)
            # 3. The LLM decides everything else.
            if not decided:
                source = ask_source(sentence, ticket, policy)
                # Double-check a "policy" answer: its key words must be in the policy.
                if source == "policy" and not mostly_in_policy(sentence, policy):
                    source = None

        claims.append({
            "claim": sentence,
            "source": source
        })
        previous = sentence

    # supported is True only if every sentence has a source.
    supported = True
    for claim in claims:
        if claim["source"] is None:
            supported = False

    return {
        "supported": supported,
        "claims": claims
    }



if __name__ == "__main__":
    ticket = {"id": "T-0001", "team": "public_works"}
    while True:
        reply = input("Reply (or 'quit'): ")
        if reply.strip().lower() == "quit":
            break
        result = check_reply(reply, ticket)
        print(result)
