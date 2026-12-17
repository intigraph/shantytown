"""Packaged AgentTypes and an explicit governed projection adapter.

The adapter consumes Turtle on stdin. Operators select their graph-extract or
Camayoc publication command; st never substitutes a direct graph write.
"""
import json
import subprocess

from .ephemeral import Refused, VERDICTS

from .deployment_values import ontology_base
JOBS_GRAPH = 'urn:camayoc:jobs-source'
HOSTED = frozenset({'st:review'})


def review_turtle(policy):
    limits = policy.limits.get('review', {})
    turns = limits.get('max_turns', policy.max_turns)
    seconds = 60 * limits.get('lifetime_minutes', policy.lifetime_minutes)
    return (f'@prefix q: <{ontology_base()}> .\n'
            '@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .\n'
            '@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n'
            '<st:review> a q:AgentType ; rdfs:label "Shantytown review" ;\n'
            f' q:harness "codex" ; q:turnBudget "{turns}"^^xsd:positiveInteger ;\n'
            f' q:lifetimeSeconds "{seconds}"^^xsd:positiveInteger ;\n'
            ' q:capabilityProfile <st:review-kit> ; q:verdictShape <st:review-verdict> .\n')


def review_contract_turtle():
    """Local contracts belong in a shapes registry, outside projected data."""
    words = ' '.join(json.dumps(word) for word in VERDICTS)
    return ('@prefix sh: <http://www.w3.org/ns/shacl#> .\n'
            '@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .\n'
            '@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .\n'
            '<st:review-kit> a sh:NodeShape ; rdfs:label "Shantytown review kit" .\n'
            '<st:review-verdict> a sh:NodeShape ; sh:nodeKind sh:Literal ;\n'
            f' sh:datatype xsd:string ; sh:in ( {words} ) .\n')


def read(kind, quipu, *, verdict_words=False, graph=None):
    """Read recruitment fields for one exact supported AgentType."""
    if kind not in ('task', 'review', 'merge', 'triage', 'apply'):
        raise Refused(f'unknown job kind {kind!r}')
    fields = dict(harness='harness', turns='turnBudget', seconds='lifetimeSeconds',
                  profile='capabilityProfile', verdict='verdictShape')
    projection = ' '.join('?' + key for key in fields)
    patterns = ' '.join(f'<st:{kind}> <{ontology_base()}{pred}> ?{key} .'
                        for key, pred in fields.items())
    if verdict_words:
        projection += ' ?word'
        patterns += (' ?verdict <http://www.w3.org/ns/shacl#in>/'
                     '<http://www.w3.org/1999/02/22-rdf-syntax-ns#rest>*/'
                     '<http://www.w3.org/1999/02/22-rdf-syntax-ns#first> ?word .')
    patterns = f'<st:{kind}> a <{ontology_base()}AgentType> . {patterns}'
    if graph is not None:
        patterns = f'GRAPH <{graph}> {{ {patterns} }}'
    return quipu.query(f'SELECT {projection} WHERE {{ {patterns} }} '
                       f'LIMIT {257 if verdict_words else 3}')


def project(policy, *, command, quipu, runner=subprocess.run):
    """No live invocation at task time; deployment supplies a governed writer.

    A successful child exit is insufficient: compare the AgentType's exact
    singleton fields through the same reader used by recruitment.
    """
    if not command:
        raise Refused('AgentType projection requires an explicit governed --project-via command')
    result = runner(command, input=review_turtle(policy), text=True, capture_output=True, timeout=30)
    if result.returncode:
        raise Refused('governed AgentType projection refused; retain its outcome, read before retrying')
    limits = policy.limits.get('review', {})
    expected = dict(harness='codex', turns=str(limits.get('max_turns', policy.max_turns)),
                    seconds=str(60 * limits.get('lifetime_minutes', policy.lifetime_minutes)),
                    profile='st:review-kit', verdict='st:review-verdict')
    rows = read('review', quipu)
    if rows != [expected]:
        raise Refused('AgentType projection write outcome UNKNOWN: exact read-back failed; do not retry blindly')
