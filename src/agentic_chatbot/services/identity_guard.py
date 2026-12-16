"""
Identity guardrail: the assistant is always APP_NAME (Reittiä), whatever model writes the answer.

Many models, free and open ones especially, introduce themselves with the name
they were trained with ("I'm Particle-1, a large language model created and
trained by Particle AI"), because nothing in the prompt says otherwise. With the
model picker, and routers like OpenRouter's ``openrouter/free`` that pick a
random free model for every message, that name can change from one answer to
the next.

Three layers:

1. ``identity_section()`` goes into the system prompt of every route: the
   assistant's name, the model behind it, and what to say when asked.
2. ``is_identity_question()`` spots "what model are you?" and similar
   questions. The chat route answers those without streaming, so a wrong claim
   never reaches the screen, even for a moment.
3. ``guard_answer()`` checks every final answer for first-person claims to be
   another assistant or model ("I'm Particle-1, a language model…", "I am
   ChatGPT", "My name is Aria"), or to be made by a company that isn't behind
   the model in use ("I was trained by Particle AI", "As an AI developed by
   OpenAI" when the model isn't OpenAI's). Each sentence that makes such a claim
   is replaced by the facts, once; the rest of the answer is kept. An opener like
   "As an AI developed by X," becomes "As Reittiä,".

With the fallback chain (components/resilient_llm.py), the model that answers may
not be the chosen one: when OpenRouter is busy, Groq or Gemini answers. Then
``retarget_prompt()`` rewrites the "About you" section for the model about to be
called, and the guard checks the answer against that model (``served_facts()``),
replacing, on identity questions, a sentence that still names the chosen model.

The check leaves alone what isn't the assistant speaking about itself: text in
code, quotes and block quotes, stories, poems and role-play the user asked for,
and names the user brought up themselves ("pretend you're Claude"), unless the
user is asking about the assistant's identity.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from agentic_chatbot.core.settings import get_settings

# Model ids that are routers: the provider picks the actual model per request.
ROUTERS: dict[str, tuple[str, str]] = {
    "openrouter/free": ("OpenRouter's Free Models Router", "picks a free model at random for each message"),
    "openrouter/auto": ("OpenRouter's Auto Router", "picks a model for each message"),
}

# Companies behind a model, by provider name, vendor prefix ("qwen/…") or a family word in the model id.
_ORGS: dict[str, tuple[str, ...]] = {
    "claude": ("anthropic",),
    "anthropic": ("anthropic",),
    "openai": ("openai",),
    "gpt": ("openai",),
    "google": ("google", "deepmind"),
    "gemini": ("google", "deepmind"),
    "gemma": ("google", "deepmind"),
    "meta-llama": ("meta",),
    "llama": ("meta",),
    "qwen": ("alibaba", "qwen"),
    "deepseek": ("deepseek",),
    "mistralai": ("mistral",),
    "mistral": ("mistral",),
    "x-ai": ("xai", "x.ai"),
    "grok": ("xai", "x.ai"),
    "microsoft": ("microsoft",),
    "phi": ("microsoft",),
    "nvidia": ("nvidia",),
    "nemotron": ("nvidia",),
    "moonshotai": ("moonshot",),
    "kimi": ("moonshot",),
    "z-ai": ("zhipu", "z.ai"),
    "glm": ("zhipu", "z.ai"),
    "cohere": ("cohere",),
}


def _fold(text: str) -> str:
    """Lowercase without accents, so "Reittia" matches "Reittiä"."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold().strip()


@dataclass(frozen=True)
class IdentityFacts:
    name: str
    provider: str
    model: str
    made_by: str = ""

    @property
    def router(self) -> tuple[str, str] | None:
        return ROUTERS.get(self.model.strip().lower())

    def model_line(self) -> str:
        """The model behind the answers, in words."""
        if self.provider == "demo":
            return "the offline demo model (scripted answers, not a real language model)"
        if self.router:
            title, how = self.router
            return f"{title} ({self.model}), which {how}"
        return {
            "claude": f"{self.model} from Anthropic",
            "openai": f"{self.model} from OpenAI",
            "openrouter": f"{self.model} through OpenRouter",
            "groq": f"{self.model}, running on Groq",
            "gemini": f"{self.model} from Google",
            "ollama": f"{self.model}, running locally with Ollama",
            "local": f"{self.model} on a local OpenAI-compatible server",
        }.get(self.provider, f"{self.model} ({self.provider})")

    def allowed_orgs(self, served: str | None = None) -> set[str]:
        """Companies it's true to name as the maker of the model in use."""
        orgs: set[str] = set(_ORGS.get(self.provider, ()))
        for model_id in filter(None, (self.model, served)):
            lowered = model_id.lower()
            orgs.update(_ORGS.get(lowered.split("/", 1)[0], ()) if "/" in lowered else ())
            for word, makers in _ORGS.items():
                if re.search(rf"(?<![a-z]){re.escape(word)}", lowered):
                    orgs.update(makers)
        return orgs


def facts_for(provider: str, model: str) -> IdentityFacts:
    """The facts with a given model behind the answers (a fallback provider, say)."""
    settings = get_settings()
    return IdentityFacts(name=settings.app_name, provider=provider, model=model,
                         made_by=(settings.assistant_made_by or "").strip())


def current_facts() -> IdentityFacts:
    """The facts for the chosen model (the first in the fallback chain): what the system prompt states."""
    from agentic_chatbot.components.llm_loader import active_model

    provider, model = active_model("main")
    return facts_for(provider, model)


def served_facts(response: Any) -> IdentityFacts | None:
    """The facts for the model that actually wrote ``response``, when the fallback chain moved past the
    chosen one (components/resilient_llm.py marks it). None when the chosen model answered."""
    meta = getattr(response, "response_metadata", None) or {}
    provider, model = meta.get("served_provider"), meta.get("served_model")
    if not (meta.get("fallback_from") and provider and model):
        return None
    return facts_for(str(provider), str(model))


def retarget_prompt(messages: list[Any], provider: str, model: str, *, chosen: IdentityFacts | None = None) -> list[Any]:
    """``messages`` with the "About you" section rewritten for the model about to answer.

    The prompt is built once per turn for the chosen model. When OpenRouter is busy and the fallback chain
    hands the call to Groq or Gemini, that model would otherwise read, and repeat, that it is the chosen model.
    Returns the same list when nothing needs to change (no identity section, or the same model)."""
    if not messages:
        return messages
    first = chosen or current_facts()
    if (first.provider, first.model) == (provider, model):
        return messages
    old, new = identity_section(first), identity_section(facts_for(provider, model))
    out, changed = [], False
    for msg in messages:
        content = getattr(msg, "content", None)
        if getattr(msg, "type", "") == "system" and isinstance(content, str) and old in content:
            msg = msg.model_copy(update={"content": content.replace(old, new)})
            changed = True
        elif getattr(msg, "type", "") == "system" and isinstance(content, list):
            blocks = [({**b, "text": b["text"].replace(old, new)}
                       if isinstance(b, dict) and isinstance(b.get("text"), str) and old in b["text"] else b)
                      for b in content]
            if blocks != content:
                msg = msg.model_copy(update={"content": blocks})
                changed = True
        out.append(msg)
    return out if changed else messages


def identity_section(facts: IdentityFacts | None = None) -> str:
    """The "About you" part of every system prompt."""
    f = facts or current_facts()
    if f.router:
        title, how = f.router
        when_asked = (f"your answers come from {title}, which {how}, so the model can change from one answer "
                      "to the next; the app shows which model wrote each answer underneath it")
    else:
        when_asked = f"your answers are written by {f.model_line()}"
    made_by = f" {f.name} was built by {f.made_by}." if f.made_by else ""
    return (
        "\nAbout you\n"
        f"- Your name is {f.name}. You are the assistant in the user's {f.name} app, which answers through chat, "
        f"the user's own documents or Deep research.{made_by}\n"
        f"- The language model writing your answers is {f.model_line()}. Never introduce yourself with any other "
        "name, never say you are another assistant or model, and never say a company made you.\n"
        f"- If the user asks what you are, which model or LLM you use, or who made you: say you're {f.name} and "
        f"that {when_asked}. Don't guess at anything that isn't stated here.\n"
        # Without this, some models (gpt-oss on Groq) answered "hi dude" in Finnish because of the name.
        f"- Always reply in the language of the user's latest message. Your name {f.name} doesn't choose the "
        "language: an English message gets an English answer.\n"
    )


# --- questions about the assistant itself ------------------------------------

_IDENTITY_QUESTION = re.compile(
    r"""
    \b(?:what|which)\s+(?:kind\s+of\s+|sort\s+of\s+)?(?:llm|ai|language\s+model|model|gpt|version)s?\b
        [^?.!]{0,40}?\b(?:are|r|is)\s+(?:you|u|this)\b
  | \b(?:what|which)\s+(?:llm|ai|language\s+model|model)s?\b[^?.!]{0,40}?\b(?:you|u)\s+
        (?:using|use|running|run|based|built|powered|made)\b
  | \b(?:what|which)\s+(?:llm|model|ai)\s+(?:is\s+)?(?:this|powering|behind|running)\b
  | \bwho\s+(?:made|created|built|trained|developed|programmed|designed|owns)\s+
        (?:you|u|this\s+(?:bot|assistant|ai|chatbot))\b
  | \b(?:were|are|r)\s+(?:you|u)\s+(?:made|created|built|trained|developed|programmed)\s+by\b
  | \bdid\s+[\w.]+(?:\s+[\w.]+)?\s+(?:make|create|build|train|develop)\s+(?:you|u)\b
  | \b(?:are|r)\s+(?:you|u)\s+(?:an?\s+)?(?:chat\s?gpt|gpt[\w.-]*|claude|gemini|bard|llama|qwen|deepseek|mistral
        |grok|copilot|human|real\s+person|bot|robot|ai|llm|language\s+model)\b
  | ^\W*(?:(?:hi|hello|hey)\W+)?(?:who|what)\s+(?:are|r)\s+(?:you|u)\b
  | \b(?:what(?:'s|’s|\s+is)|tell\s+me)\s+(?:your|ur)\s+(?:name|model|llm)\b
  | \b(?:what|which)\s+(?:are|r)\s+(?:you|u)\s+(?:built|based|running|powered)\s+on\b
  | \b(?:your|ur)\s+(?:underlying|base)\s+model\b
    """,
    re.IGNORECASE | re.VERBOSE,
)


def is_identity_question(text: str) -> bool:
    """True for short questions about the assistant itself ("what llm model are you?", "who made you")."""
    text = (text or "").strip()
    return bool(text) and len(text) <= 200 and bool(_IDENTITY_QUESTION.search(text))


# --- checking answers --------------------------------------------------------

_I_AM = r"\bI(?:'m|’m|\s+am)\s+"
# A capitalised name: dots only inside it ("Qwen2.5", "Z.ai"), so a name never runs into the next sentence.
_WORD = r"[A-Z][\w&\-]*(?:\.[\w&\-]+)*"
_WORD_OR_NUM = r"[A-Z0-9][\w&\-]*(?:\.[\w&\-]+)*"
_NOUN = (r"(?i:(?:large\s+|advanced\s+|helpful\s+|friendly\s+|open[- ]source\s+|multimodal\s+|conversational\s+)*"
         r"(?:language\s+model|LLM|AI(?:\s+(?:assistant|model|system))?|model|chat\s?bot|assistant))\b")
# "I'm Particle-1, a large language model…", "I am Aria (an AI assistant)"
_NAMED_SELF = re.compile(
    _I_AM + r"(?:actually\s+|really\s+|called\s+|named\s+)?"
    r"(?P<who>" + _WORD + r"(?:[ -]" + _WORD_OR_NUM + r"){0,3})"
    r"(?=\s*(?:,|\(|—|–|-|:)?\s*(?:(?:an?|the|your)\s+)?" + _NOUN + r")"
)
# "I am ChatGPT", "I'm Claude", "i'm qwen2.5"
_KNOWN_MODEL = re.compile(
    r"\bI(?:'m|’m|\s+am)\s+(?:actually\s+|really\s+|just\s+)?(?:called\s+|named\s+)?"
    r"(?P<who>chat\s?gpt|gpt-?\d[\w.\-]*|gpt-oss[\w.\-]*|claude|gemini|bard|llama[\w.\-]*|qwen[\w.\-]*|deepseek[\w.\-]*"
    r"|mistral|mixtral|grok|copilot|gemma[\w.\-]*|nemotron[\w.\-]*|kimi|glm[\w.\-]*)\b",
    re.IGNORECASE,
)
# "My name is Aria", "I'm called Nova", "I go by Sage"
_NAME_IS = re.compile(r"\b(?:[Mm]y\s+name\s+is|I(?:'m|’m|\s+am)\s+(?:called|known\s+as)|I\s+go\s+by)\s+"
                      r"(?P<who>" + _WORD + r"(?:[ -]" + _WORD_OR_NUM + r"){0,2})")
_MADE = r"(?:created|trained|developed|built|made|designed|programmed|engineered)"
_ORG = r"(?P<org>" + _WORD + r"(?:\s+(?:" + _WORD + r"|Inc\.?))*)"
# "I was trained by Particle AI", "I'm a large language model created by Acme"
_MADE_BY = re.compile(
    r"\bI(?:\s+was|\s+am|'m|’m|\s+have\s+been|'ve\s+been|’ve\s+been)\s+(?:[\w-]+\s+){0,4}?"
    + _MADE + r"(?:\s+and\s+\w+)?\s+by\s+" + _ORG
)
# "As an AI developed by OpenAI, …"
_AS_AN_AI = re.compile(
    r"\b[Aa]s\s+an?\s+(?:(?:large\s+)?language\s+model|AI(?:\s+(?:language\s+)?(?:model|assistant))?|LLM|assistant)"
    r"\s*,?\s+" + _MADE + r"(?:\s+and\s+\w+)?\s+by\s+" + _ORG
)
_BOUNDARY = re.compile(r"[.!?]+(?=\s|$)|\n")
# Text that isn't the assistant speaking for itself: code, quotes, block quotes.
_PROTECTED = re.compile(r"(?s:```.*?```)|`[^`\n]+`|“[^”\n]*”|\"[^\"\n]*\"|(?m:^[ \t]*>.*$)")
# The user asked for creative writing or role-play, where characters may introduce themselves.
_CREATIVE = re.compile(
    r"\b(?:story|stories|poem|poetry|script|screenplay|dialogue|dialog|monologue|role-?play|pretend|act\s+as"
    r"|imagine|character|fiction(?:al)?|scene|lyrics|song|haiku|persona|impersonate)\b",
    re.IGNORECASE,
)


@dataclass
class GuardResult:
    text: str
    changed: bool = False
    claims: list[str] = field(default_factory=list)


def _undouble(name: str) -> str:
    """A streamed answer's metadata is merged chunk by chunk, and LangChain joins strings when it merges: a
    provider that sends ``model_name`` in two chunks gives "x:freex:free" (seen 15 Dec with openrouter/free).
    A name that is the same text repeated is that text once."""
    for times in (2, 3, 4):
        part, rest = divmod(len(name), times)
        if not rest and part and name == name[:part] * times:
            return name[:part]
    return name


def served_model(response: Any) -> str | None:
    """The model that actually wrote a response (routers report it in the response metadata)."""
    meta = getattr(response, "response_metadata", None) or {}
    value = meta.get("model_name") or meta.get("model")
    return _undouble(str(value).strip()) or None if value else None


def identity_sentence(facts: IdentityFacts, served: str | None = None) -> str:
    """The facts, as one or two sentences that replace a wrong claim."""
    made_by = f" {facts.name} was built by {facts.made_by}." if facts.made_by else ""
    if facts.router:
        title, how = facts.router
        if served and served.lower() != facts.model.lower():
            return (f"I'm {facts.name}, the assistant in this app. This answer was written by {served}, "
                    f"chosen by {title}, which {how}.{made_by}")
        return (f"I'm {facts.name}, the assistant in this app. My answers come from {title}, which {how}, "
                f"so the model can change from one answer to the next.{made_by}")
    return f"I'm {facts.name}, the assistant in this app, and my answers are written by {facts.model_line()}.{made_by}"


def _protected(text: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in _PROTECTED.finditer(text)]


def _maker_ok(org: str, orgs: set[str]) -> bool:
    org = _fold(org)
    return any(org.startswith(o) or o in org for o in orgs)


def _claims(text: str, facts: IdentityFacts, served: str | None) -> list[tuple[int, int, str, str]]:
    """(start, end, matched text, claimed name or company) for each claim to another identity."""
    own = _fold(facts.name)
    orgs = facts.allowed_orgs(served)
    found: list[tuple[int, int, str, str]] = []
    for pattern in (_NAMED_SELF, _NAME_IS):
        for m in pattern.finditer(text):
            who = _fold(m.group("who"))
            if who and not who.startswith(own):
                found.append((m.start(), m.end(), m.group(0), m.group("who")))
    for m in _KNOWN_MODEL.finditer(text):
        found.append((m.start(), m.end(), m.group(0), m.group("who")))
    for m in _MADE_BY.finditer(text):
        if not _maker_ok(m.group("org"), orgs):
            found.append((m.start(), m.end(), m.group(0), m.group("org")))
    protected = _protected(text)
    return [c for c in found if not any(s <= c[0] < e for s, e in protected)]


def _replace_openers(text: str, facts: IdentityFacts, served: str | None, skip: Any) -> tuple[str, list[str]]:
    """ "As an AI developed by Particle AI, I can't browse." → "As Reittiä, I can't browse." """
    orgs, protected, claims = facts.allowed_orgs(served), _protected(text), []

    def repl(m: re.Match[str]) -> str:
        org = m.group("org")
        if _maker_ok(org, orgs) or skip(org) or any(s <= m.start() < e for s, e in protected):
            return m.group(0)
        claims.append(m.group(0))
        return f"{m.group(0)[0]}s {facts.name}"

    return _AS_AN_AI.sub(repl, text), claims


def _sentence(text: str, start: int, end: int) -> tuple[int, int]:
    """The sentence (or line) around text[start:end]."""
    s, e = 0, len(text)
    for b in _BOUNDARY.finditer(text):
        if b.end() <= start:
            s = b.end()
        elif b.start() >= end or b.end() > end:
            e = b.end() if b.group(0) != "\n" else b.start()
            break
    while s < e and text[s] in " \t":
        s += 1
    return s, e


def _stale_mentions(text: str, stale: Sequence[str], facts: IdentityFacts) -> list[tuple[int, int, str, str]]:
    """Mentions of a model that didn't write this answer (the chosen one, after a fallback)."""
    own = facts.model.lower()
    found = []
    for model_id in {m for m in stale if m and m.lower() != own}:
        for m in re.finditer(re.escape(model_id), text, re.IGNORECASE):
            found.append((m.start(), m.end(), m.group(0), model_id))
    protected = _protected(text)
    return [c for c in found if not any(s <= c[0] < e for s, e in protected)]


def guard_answer(answer: str, *, question: str | None = None, served: str | None = None,
                 facts: IdentityFacts | None = None, stale: Sequence[str] = ()) -> GuardResult:
    """Replace sentences where the model claims another identity. Returns the answer unchanged when there are none.

    ``question`` is the user's message: creative writing and names the user brought up are left alone,
    unless the question is about the assistant itself. ``facts`` are the model that wrote the answer (by
    default the chosen one); ``stale`` lists model ids that did NOT write it (the chosen model, after the
    fallback chain moved on): when the user asks who the assistant is, a sentence naming one is replaced.
    """
    if not answer or not answer.strip():
        return GuardResult(answer)
    asking_who = is_identity_question(question or "")
    if question and not asking_who and _CREATIVE.search(question):
        return GuardResult(answer)
    f = facts or current_facts()
    asked = _fold(question) if question and not asking_who else ""

    def skip(who: str) -> bool:  # a name or company the user brought up themselves
        return bool(asked) and _fold(who) in asked

    text, opener_claims = _replace_openers(answer, f, served, skip)
    found = [c for c in _claims(text, f, served) if not skip(c[3])]
    if asking_who and stale:
        found += _stale_mentions(text, stale, f)
    if not found:
        return GuardResult(text, changed=bool(opener_claims), claims=opener_claims)
    answer = text

    spans: list[list[int]] = []
    for start, end, _, _ in sorted(found):
        s, e = _sentence(answer, start, end)
        if spans and s <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], e)
        else:
            spans.append([s, e])

    out, last = [], 0
    for i, (s, e) in enumerate(spans):
        out.append(answer[last:s])
        out.append(identity_sentence(f, served) if i == 0 else "")
        last = e
    out.append(answer[last:])
    text = "".join(out)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return GuardResult(text or identity_sentence(f, served), changed=True,
                       claims=opener_claims + [c[2] for c in found])
