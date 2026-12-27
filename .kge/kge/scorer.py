"""Deterministic lexical salience over the repository vocabulary."""

from collections import Counter
import math
import re

PATH = r"(?:[\w.\[\]@()+-]+[/\\])+[\w.\[\]@()+-]+(?::\d+)?|[\w-]+\.(?:py|js|ts|jsx|tsx|rs|go|sql|json|toml|md|java|rb|yaml|yml|sh|css|html)(?::\d+)?"
CODE = re.compile(rf"^(?:{PATH}|[\w]+_[\w]+|[a-zA-Z][\da-z]*[A-Z]\w*|[A-Z][A-Z0-9_]+|[1-5]\d{{2}})$")
TERM = re.compile(rf"{PATH}|#[\w:-]+|@[\w]+|[\w]+(?:[-:][\w]+)*")
STOP = frozenset("a an and are as at be but by can did do for from had has have how i in is it just me my no of on or our please so that the their them this to up us use was we what when where who will with would you your".split())
VERBS = frozenset("add build compile debug deprecate extract fix hydrate implement index migrate parse refactor remove repair retry revert ship test validate verify".split())


def extract(text):
    return tuple(dict.fromkeys(TERM.findall(text)))


def ast_symbols(source):
    import ast

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return ()
    return tuple(dict.fromkeys(node.name for node in ast.walk(tree)
                               if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))))


def code_gravity(term):
    if CODE.fullmatch(term) or term.startswith(("#", "@")) or term.lower() in VERBS:
        return 1.0
    return 0.0 if term.lower() in STOP or len(term) < 3 else 0.5


def salience(gravity, idf, centrality, recency):
    return 0.35 * gravity + 0.30 * idf + 0.20 * centrality + 0.15 * recency


def tier(score):
    return 1 if score >= 0.8 else 2 if score >= 0.4 else 3


def score_terms(terms, nodes, turn, degree):
    vocabulary = Counter()
    matches = {}
    for node in nodes:
        slug = node["slug"]
        terms_for_node = {slug, "#" + slug, *extract(node["where_ref"])}
        terms_for_node.update(re.split(r"[-:]", slug))
        identities = {part.casefold() for part in terms_for_node if part}
        vocabulary.update(identities)
        for identity in identities:
            matches.setdefault(identity, []).append(node)
    count = len(nodes)
    max_idf = math.log(count + 2)
    scores = {}
    for term in terms:
        key = term.casefold()
        relevant = matches.get(key, ())
        gravity = code_gravity(term)
        idf = math.log((count + 2) / (vocabulary[key] + 1)) / max_idf if gravity else 0
        centrality = max((min(1.0, degree.get(n["slug"], 0) / 8) for n in relevant), default=0.0)
        recency = max((math.exp(-0.04 * max(0, turn - n["last_hit_turn"]))
                       for n in relevant), default=1.0)
        scores[term] = salience(gravity, idf, centrality, recency)
    return scores
