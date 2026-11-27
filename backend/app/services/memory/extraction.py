import asyncio
import hashlib
import json
import logging
import re
from typing import Any, Dict, List, Literal, Optional, Set
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.chat import Message
from app.models.memory import (
    Memory,
    MemoryCategory,
    MemoryStatus,
    compute_content_hash,
)
from app.services.ai.ollama import generate_chat_response

logger = logging.getLogger("foja.memory.extraction")

# Supported valid categories matching MemoryCategory enum
VALID_CATEGORIES: Set[str] = {c.value for c in MemoryCategory}

# Regex patterns for detecting sensitive data, credentials, and PII
SENSITIVE_PATTERNS = [
    # 1. API Keys & Access Tokens
    # OpenAI & Anthropic API keys (sk-..., sk-proj-..., sk-ant-...)
    re.compile(r"\bsk-(?:proj-|ant-)?[a-zA-Z0-9_-]{20,}\b", re.IGNORECASE),
    # GitHub Tokens (ghp, gho, ghu, ghs, ghr, github_pat)
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b", re.IGNORECASE),
    # AWS Access Key ID
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    # Google Cloud / Firebase API Keys
    re.compile(r"\bAIza[0-9A-Za-z-_]{30,45}\b"),
    # Generic Bearer Tokens
    re.compile(r"\bbearer\s+[a-zA-Z0-9_\-\.]{20,}\b", re.IGNORECASE),
    # JWT Tokens (eyJ...)
    re.compile(r"\beyJ[a-zA-Z0-9_-]{10,}\.eyJ[a-zA-Z0-9_-]{10,}\.[a-zA-Z0-9_-]{4,}\b"),

    # 2. Passwords, Credentials & Private Keys
    re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----[\s\S]*?-----END (?:[A-Z]+ )?PRIVATE KEY-----", re.IGNORECASE),
    re.compile(r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----", re.IGNORECASE),
    re.compile(
        r"\b(?:password|passwd|pwd|secret|api[_-]?key|auth[_-]?token)\s*(?:is\s+|[:=]\s*)(?:\"[^\"]+\"|'[^']+'|\S+)",
        re.IGNORECASE,
    ),

    # 3. Payment & Banking Credentials
    # Credit Card Numbers
    re.compile(r"\b(?:\d{4}[ -]?){3}\d{4}\b|\b\d{15,16}\b"),
    # International Bank Account Number (IBAN)
    re.compile(r"\b[A-Z]{2}\d{2}[A-Z0-9]{11,30}\b"),
    # Contextual Bank Account / Routing
    re.compile(r"\b(?:bank\s*account|account\s*no|acct\s*no|routing\s*no)\b.{0,15}\b[A-Z0-9-]{8,24}\b", re.IGNORECASE),
    # Card Security Codes (CVV/CVC/CID)
    re.compile(r"\b(?:card\s+)?(?:cvv2?|cvc2?|cid|security\s*code|card\s*code)\b(?:\s*(?:is|:|=)\s*|\s+)\d{3,4}\b", re.IGNORECASE),

    # 4. Bangladesh Mobile Phone Numbers (+8801[3-9]..., 008801[3-9]..., 01[3-9]...)
    re.compile(r"(?<!\w)(?:\+?880\s*|00880\s*|0)1[3-9]\d{2}[-\s]?\d{6}\b"),

    # 5. Bangladesh National Identity Numbers (NID)
    re.compile(r"\b(?:nid|national\s*(?:id|identity))\b.{0,20}\b\d{10,17}\b", re.IGNORECASE),
    re.compile(r"\b(?:19\d{2}|20[0-2]\d)\d{13}\b"),

    # 6. Passport Numbers (Bangladesh Machine-Readable Passports and contextual passports)
    re.compile(r"\bpassport\b.{0,25}\b[A-Za-z0-9]{6,12}\b", re.IGNORECASE),
    re.compile(r"\b[A-Z]{1,2}\d{7}\b"),

    # 7. Email Addresses
    re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),

    # 8. US Social Security Numbers
    re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
]

EXTRACTION_SYSTEM_PROMPT = (
    "You extract durable user memories from conversation transcripts.\n\n"
    "Rules:\n"
    "1. ONLY extract durable facts stated by the USER (preferences, ongoing projects, long-term instructions).\n"
    "2. NEVER extract from ASSISTANT lines. Strictly ignore assistant recommendations, suggestions, and plans.\n"
    "3. Ignore temporary questions, hypothetical statements, calculations, weather, time, and chit-chat.\n"
    "4. If the user asks a question, DO NOT record that the user asked it.\n"
    "5. Never extract passwords, API keys, credentials, card numbers, security codes, identity numbers, phone numbers, or email addresses.\n"
    "5a. Sensitive text may appear as [REDACTED]; never invent or recover a redacted value.\n"
    "6. If a message contains multiple facts, extract each fact as an independent item.\n"
    "7. Allowed categories ONLY: \"preference\", \"project\", \"instruction\", \"fact\", \"personal\".\n"
    "8. If nothing durable to extract, return {\"schema_version\":\"1.0\",\"memories\":[]}.\n"
    "9. Respond ONLY with valid JSON containing exactly \"schema_version\" and \"memories\".\n"
    "10. Do not add extra fields or wrapper keys.\n\n"
    "Format:\n"
    "{\"schema_version\":\"1.0\",\"memories\":[{\"content\":\"User prefers Python for backend development.\",\"category\":\"preference\",\"importance\":0.8}]}\n\n"
    "Examples:\n"
    "- Dialogue:\n"
    "USER: I prefer Python for backend development.\n"
    "ASSISTANT: Python is a great choice.\n"
    "JSON:\n"
    "{\"schema_version\":\"1.0\",\"memories\":[{\"content\":\"User prefers Python for backend development.\",\"category\":\"preference\",\"importance\":0.8}]}\n\n"
    "- Dialogue:\n"
    "USER: What is 25 multiplied by 4?\n"
    "ASSISTANT: 25 multiplied by 4 is 100.\n"
    "JSON:\n"
    "{\"schema_version\":\"1.0\",\"memories\":[]}\n\n"
    "- Dialogue:\n"
    "USER: Which database should I pick?\n"
    "ASSISTANT: I recommend PostgreSQL for relational data.\n"
    "JSON:\n"
    "{\"schema_version\":\"1.0\",\"memories\":[]}\n\n"
    "- Dialogue:\n"
    "USER: Please explain technical topics step by step.\n"
    "ASSISTANT: Will do!\n"
    "JSON:\n"
    "{\"schema_version\":\"1.0\",\"memories\":[{\"content\":\"Explain technical topics step by step.\",\"category\":\"instruction\",\"importance\":0.8}]}\n\n"
    "- Dialogue:\n"
    "USER: I like Go, and my card code is 1234.\n"
    "ASSISTANT: Go is great.\n"
    "JSON:\n"
    "{\"schema_version\":\"1.0\",\"memories\":[{\"content\":\"User prefers Go for programming.\",\"category\":\"preference\",\"importance\":0.8}]}"
)


class CandidateMemoryItem(BaseModel):
    """Schema representing an extracted candidate memory item."""
    model_config = ConfigDict(extra="forbid")

    content: str = Field(..., strict=True, description="Declarative memory content.")
    category: Literal["preference", "project", "instruction", "fact", "personal"] = Field(
        ..., description="One of the documented memory categories."
    )
    importance: float = Field(..., strict=True, ge=0.0, le=1.0, description="Importance score between 0.0 and 1.0.")

    @field_validator("content")
    @classmethod
    def validate_content(cls, v: str) -> str:
        cleaned = " ".join(v.strip().split())
        if not cleaned:
            raise ValueError("Candidate memory content must not be blank.")
        if len(cleaned) > settings.MEMORY_EXTRACTION_MAX_CONTENT_LENGTH:
            raise ValueError(
                f"Candidate memory content exceeds maximum length of {settings.MEMORY_EXTRACTION_MAX_CONTENT_LENGTH} characters."
            )
        return cleaned

    @field_validator("importance")
    @classmethod
    def validate_importance(cls, v: float) -> float:
        return round(float(v), 2)


class ExtractionResponse(BaseModel):
    """Version 1.0 contract for Ollama extraction responses."""
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1.0"]
    memories: List[CandidateMemoryItem] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_candidate_count(self):
        if len(self.memories) > settings.MEMORY_EXTRACTION_MAX_CANDIDATES:
            raise ValueError(
                f"Extraction response exceeds maximum candidate count of "
                f"{settings.MEMORY_EXTRACTION_MAX_CANDIDATES}."
            )
        return self


def contains_sensitive_data(text: str) -> bool:
    """
    Check if the text contains any prohibited sensitive data patterns
    (API keys, tokens, passwords, credit cards, SSNs, private keys).
    """
    for pattern in SENSITIVE_PATTERNS:
        if pattern.search(text):
            return True
    return False


REDACTION_MARKER = "[REDACTED]"


def redact_sensitive_data(text: str) -> str:
    """
    Redact supported sensitive spans before text is sent to model inference.
    Redaction is deliberately local and never logs the matched sensitive value.
    """
    redacted = text
    for pattern in SENSITIVE_PATTERNS:
        redacted = pattern.sub(REDACTION_MARKER, redacted)
    return redacted


# Stop words for lexical overlap analysis in source attribution
COMMON_STOPWORDS: Set[str] = {
    "a", "about", "above", "after", "again", "against", "all", "am", "an", "and",
    "any", "are", "aren't", "as", "at", "be", "because", "been", "before", "being",
    "below", "between", "both", "but", "by", "can", "can't", "cannot", "could",
    "couldn't", "did", "didn't", "do", "does", "doesn't", "doing", "don't", "down",
    "during", "each", "few", "for", "from", "further", "had", "hadn't", "has",
    "hasn't", "have", "haven't", "having", "he", "he'd", "he'll", "he's", "her",
    "here", "here's", "hers", "herself", "him", "himself", "his", "how", "how's",
    "i", "i'd", "i'll", "i'm", "i've", "if", "in", "into", "is", "isn't", "it",
    "it's", "its", "itself", "let's", "me", "more", "most", "mustn't", "my",
    "myself", "no", "nor", "not", "of", "off", "on", "once", "only", "or", "other",
    "ought", "our", "ours", "ourselves", "out", "over", "own", "same", "shan't",
    "she", "she'd", "she'll", "she's", "should", "shouldn't", "so", "some", "such",
    "than", "that", "that's", "the", "their", "theirs", "them", "themselves",
    "then", "there", "there's", "these", "they", "they'd", "they'll", "they're",
    "they've", "this", "those", "through", "to", "too", "under", "until", "up",
    "very", "was", "wasn't", "we", "we'd", "we'll", "we're", "we've", "were",
    "weren't", "what", "what's", "when", "when's", "where", "where's", "which",
    "while", "who", "who's", "whom", "why", "why's", "with", "won't", "would",
    "wouldn't", "you", "you'd", "you'll", "you're", "you've", "your", "yours",
    "yourself", "yourselves", "user", "users", "prefers", "prefer", "likes",
    "like", "wants", "want", "uses", "using", "used", "always", "also", "just",
    "will", "make", "sure", "stated", "mentioned", "said",
}

# Regex patterns for non-durable conversational content (questions, calculations, meta-actions)
TRANSIENT_OR_INVALID_PATTERNS = [
    # Direct questions
    re.compile(r"\?\s*$"),
    re.compile(r"^\s*(?:what|how|why|when|where|who|which|is\s+it|can\s+you|could\s+you)\b", re.IGNORECASE),
    re.compile(r"\b(?:hypothetical|imagine|maybe|might|could|would|should|for\s+now|temporarily)\b", re.IGNORECASE),
    # Meta-commentary recording that a user asked a question
    re.compile(r"\buser\s+(?:asks?|asked|inquired|wondered|queried|questioned)\b", re.IGNORECASE),
    re.compile(r"\b(?:asked|inquired|wondered|queried)\s+(?:about|for|a|an)\b", re.IGNORECASE),
    re.compile(r"\buser\s+(?:wants\s+to\s+know|is\s+asking)\b", re.IGNORECASE),
    # Math & temporary calculations
    re.compile(r"\b(?:multiplied\s+by|divided\s+by|multiplication|arithmetic|calculation|transient|temporary\s+question)\b", re.IGNORECASE),
    re.compile(r"\b(?:asked|inquired|wondered|queried)\s+(?:about|for)\s+(?:a\s+)?(?:calculation|math|multiplication|arithmetic)\b", re.IGNORECASE),
    # Assistant first-person statements or recommendations
    re.compile(r"^\s*(?:i\s+(?:recommend|suggest|propose|will|am)|my\s+recommendation|as\s+an\s+ai|foja\s+ai\s+recommends|assistant\s+recommends)\b", re.IGNORECASE),
    re.compile(r"^\s*i\s+(?:should|need\s+to|must|can|would)\b", re.IGNORECASE),
    # Ephemeral greetings/pleasantries
    re.compile(r"^\s*user\s+(?:said\s+hello|greeted|said\s+thanks|said\s+goodbye|said\s+thank\s+you)\b", re.IGNORECASE),
]


def validate_candidate_content(content: str) -> bool:
    """
    Validate whether a candidate memory's content represents a valid, durable memory item.
    Rejects questions, meta-questions ('User asked about...'), temporary calculations,
    assistant first-person recommendations, and ephemeral conversational pleasantries.
    """
    cleaned = content.strip()
    if not cleaned:
        return False

    for pattern in TRANSIENT_OR_INVALID_PATTERNS:
        if pattern.search(cleaned):
            return False

    return True


NEGATIVE_POLARITY_PATTERN = re.compile(
    r"\b(?:not|never|no\s+longer|don't|do\s+not|doesn't|does\s+not|didn't|did\s+not|"
    r"dislike|dislikes|hate|hates|avoid|avoids|stop|stopped|quit|dropped|won't|will\s+not|cannot|can't)\b",
    re.IGNORECASE,
)
HYPOTHETICAL_OR_TEMP_PATTERN = re.compile(
    r"\b(?:maybe|might|could|would|should|hypothetical|imagine|if\s+i|for\s+now|temporarily)\b",
    re.IGNORECASE,
)
QUESTION_START_PATTERN = re.compile(
    r"^\s*(?:what|how|why|when|where|who|which|is\s+it|can\s+you|could\s+you|do\s+you|would\s+you|should\s+i)\b",
    re.IGNORECASE,
)
ACCEPTANCE_PATTERN = re.compile(
    r"\b(?:yes|yeah|yep|okay|ok|sure|sounds\s+good|good\s+idea|great\s+idea|"
    r"let'?s\s+(?:use|go\s+with|pick|choose|do)|i'?ll\s+(?:use|go\s+with|pick|choose)|"
    r"i\s+(?:will|decided\s+to|choose\s+to|want\s+to)\s+(?:use|go\s+with|pick|choose)|"
    r"we\s+(?:can|will)\s+use|agreed|deal)\b",
    re.IGNORECASE,
)


def _split_user_clauses(msg: str) -> List[str]:
    """Split a user message into independent sentences and contrast clauses."""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", msg) if s.strip()]
    clauses: List[str] = []
    for sent in sentences:
        parts = re.split(
            r",\s*(?=(?:but|however|though|actually|instead|and\s+i|i\s+|no\s+|not\s+|never\s+))",
            sent,
            flags=re.IGNORECASE,
        )
        clauses.extend(p.strip() for p in parts if p.strip())
    return clauses


def is_candidate_grounded_in_user_messages(
    candidate_content: str,
    user_messages: List[str],
    assistant_messages: List[str],
) -> bool:
    """
    Deterministically verify that a candidate memory is grounded in user-authored statements.
    - Evaluates independent sentence/clause statements so a trailing question does not discard
      an explicit durable statement in the same message.
    - Supports explicit user confirmation/adoption of assistant recommendations.
    - Rejects positive candidates contradicted by negative/corrective user statements.
    """
    if not user_messages:
        return False

    cand_tokens = {
        w for w in re.findall(r"\b[a-z0-9_-]{2,}\b", candidate_content.lower())
        if w not in COMMON_STOPWORDS
    }
    if not cand_tokens:
        return False

    normalized_candidate = " ".join(candidate_content.lower().strip().split())
    cand_is_negative = bool(NEGATIVE_POLARITY_PATTERN.search(normalized_candidate))

    asst_tokens: Set[str] = set()
    for amsg in assistant_messages:
        asst_tokens.update(
            w for w in re.findall(r"\b[a-z0-9_-]{2,}\b", amsg.lower())
            if w not in COMMON_STOPWORDS
        )

    grounded = False
    contradicted = False

    for msg in user_messages:
        for clause in _split_user_clauses(msg):
            normalized = " ".join(clause.lower().strip().split())
            if not normalized:
                continue

            if clause.strip().endswith("?") or QUESTION_START_PATTERN.search(normalized):
                continue

            if HYPOTHETICAL_OR_TEMP_PATTERN.search(normalized):
                continue

            clause_tokens = {
                w for w in re.findall(r"\b[a-z0-9_-]{2,}\b", normalized)
                if w not in COMMON_STOPWORDS
            }
            overlap = cand_tokens & clause_tokens
            if not overlap:
                continue

            clause_is_negative = bool(NEGATIVE_POLARITY_PATTERN.search(normalized))

            # Contradiction detection: positive candidate vs negative/corrective user clause
            if not cand_is_negative and clause_is_negative:
                if (
                    len(overlap) >= 2
                    or (len(cand_tokens) == 1 and len(overlap) == 1)
                    or (len(clause_tokens - overlap) <= 1)
                ):
                    contradicted = True
                continue

            # Negative candidate vs positive user affirmation (ambiguous/contradictory)
            if cand_is_negative and not clause_is_negative:
                if len(overlap) >= 2 or len(cand_tokens) == 1:
                    contradicted = True
                continue

            # Polarity matches: check direct user grounding
            if len(overlap) >= 2 or (len(cand_tokens) == 1 and normalized_candidate in normalized):
                grounded = True
                continue

            # Explicit user adoption of an assistant recommendation
            if (
                not cand_is_negative
                and not clause_is_negative
                and assistant_messages
                and ACCEPTANCE_PATTERN.search(normalized)
                and len(overlap) >= 1
                and cand_tokens.issubset(clause_tokens | asst_tokens)
            ):
                grounded = True

    return grounded and not contradicted


def is_transient_conversation(user_messages: List[str]) -> bool:
    """
    Check if all user messages in the turn are purely transient queries
    (e.g. arithmetic questions, weather checks, time queries) with no durable context.
    """
    if not user_messages:
        return True

    transient_query_pattern = re.compile(
        r"^\s*(?:"
        r"what\s+is\s+\d+\s*[\+\-\*\/xX]|"
        r"what\s+is\s+\d+\s*(?:multiplied|divided|plus|minus)|"
        r"how\s+much\s+is\s+\d+|"
        r"\d+\s*[\+\-\*\/xX]\s*\d+|"
        r"what\s+(?:is\s+the\s+weather|time\s+is\s+it|day\s+is\s+it|date\s+is\s+it)\b|"
        r"what\'s\s+(?:the\s+)?(?:weather|time)|"
        r"(?:what|how|when|where|which|can|could|should)\b.*\?"
        r")",
        re.IGNORECASE,
    )

    for msg in user_messages:
        cleaned = msg.strip()
        if not transient_query_pattern.search(cleaned):
            return False

    return True


def parse_extraction_response(raw_text: str) -> List[CandidateMemoryItem]:
    """
    Strictly parse the version 1.0 extraction response contract.
    Markdown, surrounding text, legacy wrappers, extra fields, unknown categories,
    and malformed or semantically invalid candidates fail safely.
    """
    if not raw_text or not raw_text.strip():
        return []
    if raw_text.lstrip().startswith("```"):
        logger.debug("Rejected markdown-wrapped extraction response.")
        return []

    try:
        response = ExtractionResponse.model_validate_json(raw_text)
    except Exception as err:
        logger.debug("Rejected invalid extraction response schema.")
        return []

    candidates: List[CandidateMemoryItem] = []
    seen_hashes: Set[str] = set()
    for candidate in response.memories:

        # Check for sensitive data (API keys, credentials, PII, payment secrets)
        if contains_sensitive_data(candidate.content):
            logger.warning("Discarded candidate memory containing detected sensitive credential/PII pattern.")
            continue

        # Validate candidate content (durable facts/preferences vs questions, calculations, assistant recommendations)
        if not validate_candidate_content(candidate.content):
            logger.debug("Discarded candidate memory failing semantically invalid content validation.")
            continue

        # Intra-batch deduplication
        c_hash = compute_content_hash(candidate.content)
        if c_hash in seen_hashes:
            continue
        seen_hashes.add(c_hash)

        candidates.append(candidate)

        # Enforce maximum candidate extraction cap
        if len(candidates) >= settings.MEMORY_EXTRACTION_MAX_CANDIDATES:
            break

    return candidates


async def extract_candidates_from_conversation(
    conversation_id: str,
    db: AsyncSession,
    model: Optional[str] = None,
) -> List[CandidateMemoryItem]:
    """
    Load recent conversation history, invoke Ollama extraction pipeline,
    and return validated candidate memory items with deterministic source attribution.
    """
    stmt = (
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.created_at.asc())
    )
    result = await db.execute(stmt)
    messages = result.scalars().all()

    if not messages:
        return []

    # Bound to the most recent messages first so transient filtering, redaction,
    # inference, and source grounding all operate on the exact same transcript window.
    if len(messages) > settings.MEMORY_EXTRACTION_MAX_MESSAGES:
        messages = messages[-settings.MEMORY_EXTRACTION_MAX_MESSAGES:]

    # Check that there is at least one user message in the bounded window
    user_msgs = [m for m in messages if m.role == "user"]
    if not user_msgs:
        return []

    user_texts = [m.content for m in user_msgs]
    asst_texts = [m.content for m in messages if m.role == "assistant"]

    # Short-circuit if conversation consists solely of transient queries (e.g. math calculations)
    if is_transient_conversation(user_texts):
        logger.debug("Skipping extraction: conversation consists solely of transient queries.")
        return []

    # Resource limits are enforced before sensitive redaction and inference.
    for msg in messages:
        if len(msg.content) > settings.MEMORY_EXTRACTION_MAX_MESSAGE_LENGTH:
            logger.warning("Skipped extraction because a conversation message exceeded the configured resource limit.")
            return []

    # Redact supported sensitive spans in both user and assistant transcript lines.
    # Format transcript for extraction prompt
    transcript_lines = []
    for msg in messages:
        role_label = msg.role.upper()
        safe_content = redact_sensitive_data(msg.content)
        transcript_lines.append(f"{role_label}: {safe_content}")

    transcript = "\n".join(transcript_lines)
    if len(transcript) > settings.MEMORY_EXTRACTION_MAX_TRANSCRIPT_LENGTH:
        logger.warning("Skipped extraction because the transcript exceeded the configured resource limit.")
        return []

    user_prompt = (
        f"Analyze the following conversation transcript and extract durable user memories:\n\n"
        f"{transcript}\n\n"
        f"JSON:"
    )

    messages_payload = [
        {"role": "user", "content": user_prompt}
    ]

    try:
        raw_reply = await generate_chat_response(
            messages=messages_payload,
            model=model or settings.DEFAULT_OLLAMA_MODEL,
            system_prompt=EXTRACTION_SYSTEM_PROMPT,
            format=ExtractionResponse.model_json_schema(),
            temperature=0.0,
        )
    except Exception as err:
        logger.warning("Ollama invocation failed during memory extraction: %s", err)
        return []

    candidates = parse_extraction_response(raw_reply)

    # Deterministic source attribution: verify candidates are grounded in user-authored statements
    grounded_candidates = [
        c for c in candidates
        if is_candidate_grounded_in_user_messages(c.content, user_texts, asst_texts)
    ]

    return grounded_candidates


async def save_extracted_candidates(
    candidates: List[CandidateMemoryItem],
    conversation_id: str,
    owner_id: str,
    db: AsyncSession,
) -> List[Memory]:
    """
    Persist candidates with status='suggested' into the database.
    Performs duplicate suppression against existing memories (approved, suggested, or rejected).
    """
    if not candidates:
        return []

    saved_memories: List[Memory] = []
    seen_in_batch: Set[str] = set()

    for candidate in candidates:
        content_hash = compute_content_hash(candidate.content)
        if content_hash in seen_in_batch:
            continue
        seen_in_batch.add(content_hash)

        # Query database to check if this hash already exists for this owner
        stmt = select(Memory.id).where(
            Memory.owner_id == owner_id,
            Memory.content_hash == content_hash,
        )
        existing = (await db.execute(stmt)).scalar_one_or_none()

        if existing is not None:
            # Memory already exists (approved, suggested, or previously rejected)
            logger.debug(
                "Suppressed duplicate memory candidate with hash '%s' for owner '%s'.",
                content_hash,
                owner_id,
            )
            continue

        memory = Memory(
            owner_id=owner_id,
            content=candidate.content,
            content_hash=content_hash,
            category=candidate.category,
            status=MemoryStatus.SUGGESTED.value,
            importance=candidate.importance,
            is_global=False,
            source_conversation_id=conversation_id,
        )
        db.add(memory)
        saved_memories.append(memory)

        if len(saved_memories) >= settings.MEMORY_EXTRACTION_MAX_CANDIDATES:
            break

    if not saved_memories:
        return []

    try:
        await db.commit()
        for mem in saved_memories:
            await db.refresh(mem)
        logger.info(
            "Saved %d suggested memory candidate(s) for conversation '%s' (owner: '%s').",
            len(saved_memories),
            conversation_id,
            owner_id,
        )
        return saved_memories
    except IntegrityError as err:
        await db.rollback()
        logger.warning(
            "IntegrityError while persisting extracted memory candidates: %s. Rolled back.",
            err,
        )
        return []
    except Exception as err:
        await db.rollback()
        logger.warning(
            "Unexpected error while saving extracted memory candidates: %s. Rolled back.",
            err,
        )
        return []


async def _run_extraction_pipeline(
    conversation_id: str,
    owner_id: str,
    db: AsyncSession,
    model: Optional[str] = None,
) -> List[Memory]:
    """Internal helper running the full extraction and persistence sequence."""
    candidates = await extract_candidates_from_conversation(
        conversation_id=conversation_id,
        db=db,
        model=model,
    )
    if not candidates:
        return []

    return await save_extracted_candidates(
        candidates=candidates,
        conversation_id=conversation_id,
        owner_id=owner_id,
        db=db,
    )


async def run_memory_extraction_task(
    conversation_id: str,
    owner_id: str = "default_user",
    db: Optional[AsyncSession] = None,
    model: Optional[str] = None,
) -> List[Memory]:
    """
    Background task entry point for automatic memory extraction.
    Creates and manages an independent AsyncSessionLocal session if db is not provided.
    Catches all exceptions to ensure background execution never affects chat or crashes.
    """
    if not settings.MEMORY_EXTRACTION_ENABLED:
        logger.debug("Automatic memory extraction is disabled.")
        return []

    try:
        if db is not None:
            return await _run_extraction_pipeline(conversation_id, owner_id, db, model=model)
        else:
            async with AsyncSessionLocal() as session:
                return await _run_extraction_pipeline(conversation_id, owner_id, session, model=model)
    except Exception as err:
        logger.warning(
            "Unhandled exception in automatic memory extraction task for conversation '%s': %s",
            conversation_id,
            err,
            exc_info=True,
        )
        return []


class MemoryExtractionTaskManager:
    """
    Application-level lifecycle manager for background memory extraction tasks.
    Maintains strong references to active tasks to prevent garbage collection,
    deduplicates per-conversation runs, and drains in-flight tasks during graceful shutdown.
    """
    def __init__(self) -> None:
        self._active_tasks: Dict[str, asyncio.Task] = {}
        self._is_shutting_down: bool = False

    def startup(self) -> None:
        """
        Initialize or reset manager state on application startup.
        Ensures manager is ready to accept and track extraction tasks.
        """
        self._is_shutting_down = False

    @property
    def is_shutting_down(self) -> bool:
        return self._is_shutting_down

    def get_active_tasks(self) -> Dict[str, asyncio.Task]:
        return dict(self._active_tasks)

    def schedule(
        self,
        conversation_id: str,
        owner_id: str = "default_user",
        model: Optional[str] = None,
    ) -> Optional[asyncio.Task]:
        """
        Schedule an extraction task for a conversation.
        Returns the Task, or None if extraction is disabled, shutting down,
        or already in progress for this conversation.
        """
        if not settings.MEMORY_EXTRACTION_ENABLED:
            logger.debug("Automatic memory extraction is disabled.")
            return None

        if self._is_shutting_down:
            logger.warning(
                "Application is shutting down. Rejected extraction task for conversation '%s'.",
                conversation_id,
            )
            return None

        existing = self._active_tasks.get(conversation_id)
        if existing and not existing.done():
            logger.info(
                "Extraction task already in progress for conversation '%s'; skipping duplicate.",
                conversation_id,
            )
            return existing

        task_name = f"memory-extraction-{conversation_id}"
        coro = run_memory_extraction_task(
            conversation_id=conversation_id,
            owner_id=owner_id,
            model=model,
        )
        task = asyncio.create_task(coro, name=task_name)
        self._active_tasks[conversation_id] = task

        def _on_task_done(t: asyncio.Task) -> None:
            self._active_tasks.pop(conversation_id, None)
            if t.cancelled():
                logger.info("Extraction task for conversation '%s' was cancelled.", conversation_id)
            elif t.exception():
                logger.error(
                    "Extraction task for conversation '%s' failed unexpectedly: %s",
                    conversation_id,
                    t.exception(),
                    exc_info=t.exception(),
                )
            else:
                logger.debug("Extraction task for conversation '%s' completed successfully.", conversation_id)

        task.add_done_callback(_on_task_done)
        logger.debug(
            "Registered active extraction task for conversation '%s' (active count: %d).",
            conversation_id,
            len(self._active_tasks),
        )
        return task

    async def shutdown(self, timeout: Optional[float] = None) -> Dict[str, int]:
        """
        Gracefully drain active extraction tasks up to timeout.
        Cancels remaining tasks and awaits cleanup before returning.
        """
        self._is_shutting_down = True
        drain_timeout = timeout if timeout is not None else settings.MEMORY_EXTRACTION_SHUTDOWN_TIMEOUT_SECONDS

        pending = [t for t in self._active_tasks.values() if not t.done()]
        if not pending:
            logger.info("No active memory extraction tasks to drain on shutdown.")
            return {"completed": 0, "cancelled": 0, "timed_out": 0}

        logger.info(
            "Initiating graceful shutdown for %d active extraction task(s) (timeout=%.1fs)...",
            len(pending),
            drain_timeout,
        )

        done, still_pending = await asyncio.wait(pending, timeout=drain_timeout)
        completed_count = len(done)
        timed_out_count = len(still_pending)
        cancelled_count = 0

        if still_pending:
            logger.warning(
                "%d extraction task(s) did not finish within %.1fs timeout; cancelling...",
                timed_out_count,
                drain_timeout,
            )
            for t in still_pending:
                t.cancel()

            # Await cancelled tasks to allow async with session handlers to clean up
            await asyncio.gather(*still_pending, return_exceptions=True)
            cancelled_count = timed_out_count
            logger.info("All timed-out extraction tasks have been cancelled and cleaned up.")

        self._active_tasks.clear()
        logger.info(
            "Extraction task shutdown complete: %d completed, %d cancelled.",
            completed_count,
            cancelled_count,
        )
        return {
            "completed": completed_count,
            "cancelled": cancelled_count,
            "timed_out": timed_out_count,
        }

    def reset_for_tests(self) -> None:
        """Reset manager state between test cases."""
        self._active_tasks.clear()
        self._is_shutting_down = False


# Module-level singleton
extraction_task_manager = MemoryExtractionTaskManager()


def startup_extraction_tasks() -> None:
    """Helper to initialize extraction task manager on application startup."""
    extraction_task_manager.startup()


def schedule_extraction_task(
    conversation_id: str,
    owner_id: str = "default_user",
    model: Optional[str] = None,
) -> Optional[asyncio.Task]:
    """Helper to schedule an extraction task via the lifecycle manager."""
    return extraction_task_manager.schedule(conversation_id, owner_id=owner_id, model=model)


async def shutdown_extraction_tasks(timeout: Optional[float] = None) -> Dict[str, int]:
    """Helper to drain extraction tasks via the lifecycle manager."""
    return await extraction_task_manager.shutdown(timeout=timeout)

