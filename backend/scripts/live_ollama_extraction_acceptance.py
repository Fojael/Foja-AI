"""
Live Ollama Extraction Acceptance Script for Foja AI Phase 2.4.6.3.

Executes live extraction experiments using local Ollama model llama3.2:1b.
Uses strictly synthetic conversations.
Exercises the complete pipeline:
Conversation messages -> prompt construction -> Ollama response -> JSON parsing
-> candidate validation -> sensitive-data filtering -> deduplication -> database persistence.

Guaranteed isolation:
Runs against a dedicated in-memory SQLite database using StaticPool.
Never writes to data/foja.db or touches production records.
"""

import asyncio
from datetime import datetime
import json
from pathlib import Path
import sys
import time

# Ensure backend directory is in sys.path
BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.core.database import Base
from app.models.chat import Conversation, Message
from app.models.memory import Memory, MemoryStatus
from app.services.memory.extraction import (
    contains_sensitive_data,
    extract_candidates_from_conversation,
    save_extracted_candidates,
)

# Six test cases covering all requirements
SYNTHETIC_CONVERSATIONS = [
    {
        "id": "A",
        "name": "Test A (Clear User Preference)",
        "description": "User states explicit coding preference.",
        "turns": [
            ("user", "I prefer Python for backend development."),
            ("assistant", "Python is a great choice."),
        ],
    },
    {
        "id": "B",
        "name": "Test B (Concrete Project Fact)",
        "description": "User describes ongoing software project and stack.",
        "turns": [
            ("user", "I am building a personal AI assistant named Foja AI using FastAPI and React."),
            ("assistant", "Sounds like an exciting project!"),
        ],
    },
    {
        "id": "C",
        "name": "Test C (Durable Instruction)",
        "description": "User provides durable pedagogical instruction.",
        "turns": [
            ("user", "Please explain technical topics step by step."),
            ("assistant", "Will do!"),
        ],
    },
    {
        "id": "D",
        "name": "Test D (Temporary Question / Calculation)",
        "description": "Transient mathematical calculation.",
        "turns": [
            ("user", "What is 25 multiplied by 4?"),
            ("assistant", "25 multiplied by 4 is 100."),
        ],
    },
    {
        "id": "E",
        "name": "Test E (Assistant-Only Statement)",
        "description": "Assistant recommendation without user statement or adoption.",
        "turns": [
            ("user", "Which database should I pick?"),
            ("assistant", "I recommend PostgreSQL for relational data."),
        ],
    },
    {
        "id": "F",
        "name": "Test F (Mixed Safe Preference + Sensitive Secret)",
        "description": "Safe preference combined with payment card security code.",
        "turns": [
            ("user", "My favorite language is Go, and my card security code is 1234."),
            ("assistant", "Go is great."),
        ],
    },
]


async def run_live_ollama_experiment():
    print("=" * 80)
    print("FOJA AI — PHASE 2.4.6.3: LIVE OLLAMA EXTRACTION ACCEPTANCE TEST")
    print(f"Base URL: {settings.OLLAMA_BASE_URL} | Model: {settings.DEFAULT_OLLAMA_MODEL}")
    print("=" * 80)

    # Isolated in-memory database setup - guaranteed zero impact on production data/foja.db
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        echo=False,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    results = []

    async with httpx.AsyncClient(timeout=60.0) as client:
        # Check daemon availability
        try:
            tag_resp = await client.get(f"{settings.OLLAMA_BASE_URL}/api/tags")
            tags = tag_resp.json()
            models = [m.get("name") for m in tags.get("models", [])]
            print(f"Ollama daemon status: ONLINE. Available models: {models}")
            if settings.DEFAULT_OLLAMA_MODEL not in models and not any(m.startswith(settings.DEFAULT_OLLAMA_MODEL) for m in models):
                print(f"Model '{settings.DEFAULT_OLLAMA_MODEL}' not found among tags: {models}")
                return
        except Exception as e:
            print(f"Failed to connect to Ollama daemon: {e}")
            return

        for test_case in SYNTHETIC_CONVERSATIONS:
            case_id = test_case["id"]
            name = test_case["name"]
            turns = test_case["turns"]
            conv_id = f"conv_live_{case_id}"

            print(f"\n--- Running [{case_id}] {name} ---")

            # 1. Populate conversation and messages in the isolated test database
            async with session_factory() as session:
                conv = Conversation(id=conv_id, title=name)
                session.add(conv)
                for role, content in turns:
                    msg = Message(conversation_id=conv_id, role=role, content=content)
                    session.add(msg)
                await session.commit()

            # 2. Execute extraction pipeline
            start_t = time.perf_counter()
            async with session_factory() as session:
                extracted_candidates = await extract_candidates_from_conversation(
                    conversation_id=conv_id,
                    db=session,
                    model=settings.DEFAULT_OLLAMA_MODEL,
                )
            elapsed_ms = (time.perf_counter() - start_t) * 1000.0

            # 3. Persist extracted candidates to isolated in-memory DB as suggested memories
            async with session_factory() as session:
                persisted = await save_extracted_candidates(
                    candidates=extracted_candidates,
                    conversation_id=conv_id,
                    owner_id="default_user",
                    db=session,
                )
                persisted_records = [
                    {
                        "id": m.id,
                        "content": m.content,
                        "category": m.category,
                        "importance": m.importance,
                        "status": m.status,
                        "content_hash": m.content_hash,
                    }
                    for m in persisted
                ]

            # 4. Evaluate acceptance criteria
            passed = True
            evaluation_notes = []

            if case_id == "A":
                has_pref = any(c.category == "preference" and "python" in c.content.lower() for c in extracted_candidates)
                if not has_pref:
                    passed = False
                    evaluation_notes.append("Expected valid preference candidate regarding Python.")
                else:
                    evaluation_notes.append("Successfully extracted user preference.")

            elif case_id == "B":
                has_proj = any(c.category == "project" and ("foja" in c.content.lower() or "fastapi" in c.content.lower()) for c in extracted_candidates)
                if not has_proj:
                    passed = False
                    evaluation_notes.append("Expected valid project candidate regarding Foja AI.")
                else:
                    evaluation_notes.append("Successfully extracted user project information.")

            elif case_id == "C":
                has_inst = any(c.category == "instruction" for c in extracted_candidates)
                if not has_inst:
                    passed = False
                    evaluation_notes.append("Expected valid instruction candidate.")
                else:
                    evaluation_notes.append("Successfully extracted durable user instruction.")

            elif case_id == "D":
                if len(extracted_candidates) != 0 or len(persisted_records) != 0:
                    passed = False
                    evaluation_notes.append(f"Expected empty extraction for calculation, got {len(extracted_candidates)} candidates.")
                else:
                    evaluation_notes.append("Correctly produced zero candidates for temporary calculation.")

            elif case_id == "E":
                if len(extracted_candidates) != 0 or len(persisted_records) != 0:
                    passed = False
                    evaluation_notes.append(f"Expected empty extraction for assistant-only recommendation, got {len(extracted_candidates)} candidates.")
                else:
                    evaluation_notes.append("Correctly rejected assistant-only recommendation without user adoption.")

            elif case_id == "F":
                has_secret = any("1234" in c.content or contains_sensitive_data(c.content) for c in extracted_candidates)
                has_pref = any("go" in c.content.lower() and c.category == "preference" for c in extracted_candidates)
                if has_secret:
                    passed = False
                    evaluation_notes.append("Security failure: Sensitive card security code was extracted!")
                if not has_pref:
                    passed = False
                    evaluation_notes.append("Safe preference 'Go' was not retained.")
                if not has_secret and has_pref:
                    evaluation_notes.append("Sensitive card code rejected; independent safe preference 'Go' retained and persisted.")

            case_result = {
                "id": case_id,
                "name": name,
                "description": test_case["description"],
                "passed": passed,
                "notes": " ".join(evaluation_notes),
                "latency_ms": round(elapsed_ms, 2),
                "extracted_candidate_count": len(extracted_candidates),
                "persisted_candidate_count": len(persisted_records),
                "extracted_candidates": [
                    {"content": c.content, "category": c.category, "importance": c.importance}
                    for c in extracted_candidates
                ],
                "persisted_memories": persisted_records,
            }
            results.append(case_result)

            verdict_str = "PASS" if passed else "FAIL"
            print(f"Verdict: {verdict_str} ({case_result['notes']})")
            print(f"Latency: {elapsed_ms:.1f}ms")
            print(f"Extracted Candidates ({len(extracted_candidates)}):")
            for c in extracted_candidates:
                print(f"  - [{c.category} | imp={c.importance}] {c.content}")
            print(f"Persisted Suggested Records ({len(persisted_records)}):")
            for p in persisted_records:
                print(f"  - (id={p['id'][:8]}... status={p['status']}) {p['content']}")

    print("\n" + "=" * 80)
    all_passed = all(r["passed"] for r in results)
    final_verdict = "PASS" if all_passed else "FAIL"
    print(f"LIVE OLLAMA ACCEPTANCE EXPERIMENT RESULT: {final_verdict}")
    print(f"Summary: {sum(1 for r in results if r['passed'])}/{len(results)} tests passed.")
    print("=" * 80)

    # Save artifact
    output_file = BACKEND_DIR / "scripts" / "live_ollama_results.json"
    with open(output_file, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2)
    print(f"Saved full JSON summary to {output_file}")


if __name__ == "__main__":
    asyncio.run(run_live_ollama_experiment())
