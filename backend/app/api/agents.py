from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents import assistant, graphs, kb, runner
from app.agents.llm import llm_available
from app.api.common import row
from app.db import get_session
from app.models import AgentWorkflow
from app.security import Principal, require

router = APIRouter(tags=["agents"])


@router.get("/agents")
def list_agents(_: Principal = Depends(require("agents:use"))):
    return {"agents": graphs.AGENT_NAMES + ["ops_assistant"], "llm_configured": llm_available(),
            "mode": "llm" if llm_available() else "fallback (deterministic rules; set ANTHROPIC_API_KEY and ANTHROPIC_MODEL to enable Claude)",
            "guarantee": "Agents cannot approve, execute or settle payments or refunds. They explain, recommend and create requests that a human must approve."}


class RunIn(BaseModel):
    params: dict = Field(default_factory=dict)


def _wrap(fn, *a):
    try:
        return fn(*a)
    except runner.AgentForbidden as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except runner.AgentNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except runner.AgentError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.post("/agents/{name}/run")
def run(name: str, body: RunIn, p: Principal = Depends(require("agents:use"))):
    return _wrap(runner.run_agent, name, body.params, p)


@router.post("/agents/refund/{thread_id}/resume")
def resume(thread_id: str, p: Principal = Depends(require("agents:use"))):
    """Wake a paused refund workflow after a human has decided. The request body carries no decision on purpose."""
    return _wrap(runner.resume_refund, thread_id, p)


@router.get("/agents/executions")
def executions(limit: int = 50, _: Principal = Depends(require("agents:use"))):
    return runner.list_executions(max(1, min(limit, 200)))


@router.get("/agents/workflows")
def workflows(session: Session = Depends(get_session), _: Principal = Depends(require("agents:use"))):
    return [row(w) for w in session.scalars(select(AgentWorkflow).order_by(AgentWorkflow.created_at.desc()).limit(100))]


class AskIn(BaseModel):
    question: str = Field(min_length=2, max_length=1000)


@router.post("/assistant/ask")
def ask(body: AskIn, p: Principal = Depends(require("agents:use"))):
    return assistant.ask(body.question, p)


@router.get("/assistant/ask")
def ask_get(q: str, p: Principal = Depends(require("agents:use"))):
    """v1 compatibility (GET ?q=...)."""
    if not (2 <= len(q) <= 1000):
        raise HTTPException(status_code=422, detail="question must be 2-1000 characters")
    return assistant.ask(q, p)


@router.post("/knowledge/reindex")
def reindex(session: Session = Depends(get_session), _: Principal = Depends(require("admin"))):
    return kb.ingest(session)


@router.get("/knowledge/search")
def kb_search(q: str, limit: int = 5, session: Session = Depends(get_session), _: Principal = Depends(require("agents:use"))):
    if not (2 <= len(q) <= 300):
        raise HTTPException(status_code=422, detail="query must be 2-300 characters")
    return {"results": kb.search(session, q, k=max(1, min(limit, 10)))}
