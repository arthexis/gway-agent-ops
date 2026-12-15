"""Bounded, advisory review of automatic assignment clauses; never authority."""
import json
import os
import re
import subprocess

MAX_COMMENTS = 100
MAX_SOURCE = 65536
MAX_FINDINGS = 32

_RULES = (
    ("execution_actor", "review", r"\b(?:human|operator|manual)[ -]only\b|\b(?:only (?:a |the )?(?:human|operator|person)|(?:solo|s[oó]lo|[uú]nicamente|exclusivamente) (?:un |el |la )?(?:humano|operador|persona))\b|\b(?:must be (?:performed|executed) manually|(?:debe|deber[aá]) (?:ejecutarse|realizarse) manualmente|(?:[uú]nicamente|exclusivamente) manual)\b"),
    ("human_wait", "review", r"\b(?:wait|await|pause|stop) (?:for |until )?(?:the )?(?:human|operator|user|confirmation|approval|clarification|response)\b|\b(?:ask|request) (?:for )?(?:additional |further )?(?:approval|confirmation|clarification|operator input)\b|\b(?:esperar|espera|detenerse|detener) (?:hasta |por )?(?:la |una )?(?:confirmaci[oó]n|respuesta|autorizaci[oó]n|operador)\b|\bsolicitar (?:una )?(?:autorizaci[oó]n adicional|confirmaci[oó]n|aclaraci[oó]n)\b"),
    ("publication", "review", r"\b(?:push (?:the |your )?(?:commit|branch|changes)|publish (?:a |the )?(?:pull request|pr)|merge (?:the |this )?(?:pull request|pr)|(?:publicar|fusionar) (?:el |la |un )?(?:pr|pull request))\b"),
    ("scope", "preserve", r"\b(?:read[ -]only|review only|plan only|do not (?:implement|execute|publish|push|merge|deploy)|no (?:ejecutar|implementar|publicar|fusionar|desplegar)(?: todav[ií]a)?|(?:solo|s[oó]lo) (?:auditor[ií]a|diagn[oó]stico))\b"),
)
_NEGATED = re.compile(r"\b(?:no|not|never|without|sin|nunca|avoid|evitar|prohibido)\b[^.;:!?\n]{0,36}$", re.I)
_CONTEXT = re.compile(r"^\s*(?:>+|#{1,6}\s+)?\s*(?:historical|history|hist[oó]ric[oa]|superseded|obsoleto|previous|anterior|example|ejemplo|quoted|cita|test fixture|negative control)\b", re.I)
_DESIGN = re.compile(r"\b(?:design|document|describe|test|simulate|diseñar|documentar|describir|probar|simular)\b.{0,48}\b(?:feature|workflow|policy|fixture|flujo|funci[oó]n|pol[ií]tica|escenario)\b", re.I)


_HEADING = re.compile(r"^\s*(#{1,6})\s+(.+)$")
_HISTORY = re.compile(r"^(?:historical|history|hist[oó]ric[oa]|superseded|obsoleto|previous|anterior|examples?|ejemplos?|negative controls?)\b", re.I)
_PHASE = re.compile(r"\b(?:before admission|before deployment|after CI|physical|hardware|credential|password|security|scope|revocation|hold|antes de|despu[eé]s de|f[ií]sic[oa]|credencial|contrase[nñ]a|seguridad|permiso)\b", re.I)
_AMENDMENT = re.compile(r"\b(?:supersedes?|replaces?|amends?|sustituye|reemplaza|corrige|rectifica)\b", re.I)
_QUOTED = re.compile(r'`[^`]*`|"[^"]*"|“[^”]*”|«[^»]*»')
_BOUNDARY = re.compile(r"[;.!?]|\b(?:but|however|pero|sin embargo)\b", re.I)
_PREREQUISITE = re.compile(r"\b(?:physical access|physical presence|hardware|credential|password|security denial|owner authorization|acceso f[ií]sico|presencia f[ií]sica|credencial|contrase[nñ]a|autorizaci[oó]n del propietario)\b", re.I)
_REASON = {
    "execution_actor": "Explicit actor/method conflicts with automatic managed execution; retain genuine prerequisites.",
    "human_wait": "Interactive wait conflicts with the managed turn; preserve actual admission and scope boundaries.",
    "publication": "External publication belongs to the authorized coordinator, not the no-push worker.",
    "scope": "Scope restriction remains binding; never expand it from the execution mode.",
}


def clauses(source, text):
    """Review clauses in context, without deciding authorization or amendments."""
    fenced = False
    sections = []
    for line_no, line in enumerate(text[:MAX_SOURCE].splitlines(), 1):
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced or line.lstrip().startswith(">"):
            continue
        heading = _HEADING.match(line)
        if heading:
            level = len(heading[1])
            sections = [(n, historic) for n, historic in sections if n < level]
            sections.append((level, bool(_HISTORY.match(heading[2]))))
        if any(historic for _, historic in sections) or _CONTEXT.search(line):
            continue
        quoted = list(_QUOTED.finditer(line))
        bounds = [(m.start(), m.end()) for m in _BOUNDARY.finditer(line)]
        for offset, end in zip([0] + [b for _, b in bounds], [a for a, _ in bounds] + [len(line)]):
            part = line[offset:end]
            for code, disposition, pattern in _RULES:
                for m in re.finditer(pattern, part, re.I):
                    if any(q.start() <= offset + m.start() < q.end() for q in quoted):
                        continue
                    if disposition == "review" and (_NEGATED.search(part[:m.start()]) or _DESIGN.search(part)):
                        continue
                    prerequisite = bool(_PREREQUISITE.search(part))
                    context = ("possible_prerequisite" if prerequisite else
                               "phase_specific" if _PHASE.search(part) else
                               "amendment_candidate" if _AMENDMENT.search(part) else "operative_candidate")
                    yield {**source, "line": line_no, "column": offset + m.start() + 1,
                           "clause": m.group(), "category": code,
                           "disposition": disposition,
                           "context": context,
                           "scope": "phase/prerequisite" if context in ("possible_prerequisite", "phase_specific") else "local managed assignment",
                           "reason": _REASON[code]}


def owner_comments(issue, *, runner=subprocess.run):
    """Read at most one bounded page, never treat comments as new grants."""
    count = issue.get("comments")
    if count == 0:
        return [], "complete"
    identity = issue.get("creator_id")
    if type(count) is not int or count < 0 or type(identity) is not int or not issue.get("creator"):
        return [], "unavailable"
    if count > MAX_COMMENTS:
        return [], "budget_exceeded"
    endpoint = f"repos/{issue['repository']}/issues/{issue['number']}/comments"
    try:
        result = runner(["gh", "api", "--hostname", "github.com", f"{endpoint}?per_page={MAX_COMMENTS}&page=1"],
                        capture_output=True, text=True, timeout=10, check=False,
                        env={k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN")})
        if result.returncode or len(result.stdout) > 2_000_000:
            return [], "unavailable"
        rows = json.loads(result.stdout)
        if type(rows) is not list or len(rows) != count:
            return [], "incomplete"
        comments, seen = [], set()
        for row in rows:
            if (type(row) is not dict or type(row.get("id")) is not int
                    or row["id"] <= 0 or row["id"] in seen
                    or row.get("issue_url") != f"https://api.github.com/repos/{issue['repository']}/issues/{issue['number']}"
                    or type(row.get("user")) is not dict or type(row.get("body")) is not str):
                return [], "invalid"
            seen.add(row["id"])
            user = row["user"]
            if user.get("id") == identity and str(user.get("login", "")).casefold() == issue["creator"].casefold():
                if len(row["body"]) > MAX_SOURCE:
                    return [], "budget_exceeded"
                comments.append(({"source": "owner_comment", "comment_id": row["id"],
                                  "url": f"{issue['url']}#issuecomment-{row['id']}"}, row["body"]))
        return comments, "complete"
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return [], "unavailable"


def review(issue, *, comment_reader=None):
    sources = [({"source": key, "url": issue["url"]}, issue.get(key, ""))
               for key in ("title", "body")]
    comments, coverage = comment_reader(issue) if comment_reader else ([], "not_checked")
    sources.extend(comments)
    results = []
    truncated = any(len(body) > MAX_SOURCE for _, body in sources)
    for source, body in sources:
        for finding in clauses(source, body):
            if len(results) >= MAX_FINDINGS:
                truncated = True
                break
            results.append(finding)
    return {"mode": "automatic", "schema": 2, "advisory": True, "comments": coverage,
            "truncated": truncated, "findings": results,
            "decision": "review_candidates" if any(x["disposition"] == "review" for x in results)
                        else "no_explicit_candidate" if coverage == "complete" and not truncated else "coverage_incomplete",
            "limitations": "Bounded contextual clause review; amendments are candidates, not changes to authority. "
                           "Absence of candidates is not admission or proof of compatibility."}
