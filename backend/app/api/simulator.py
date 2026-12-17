"""Admin endpoint that runs one scripted conversation on staging."""

from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.core.auth import require_admin
from app.db.models import User

router = APIRouter()


class SimulatedTurn(BaseModel):
    role: str
    text: str = ""
    name: Optional[str] = None
    images: int = 0
    vision_text: str = ""
    minutes: Optional[float] = None


class SimulateRequest(BaseModel):
    name: str = "ad-hoc"
    contact_name: str = "Synthetic Customer"
    conv_id: Optional[int] = None
    turns: List[SimulatedTurn] = Field(default_factory=list)
    stub_vision: bool = False


@router.post("/simulate/turns")
def simulate_turns(body: SimulateRequest, _admin: User = Depends(require_admin)):
    """
    Play scripted turns through the real webhook and processor.

    Refuses unless ENVIRONMENT=staging and SIMULATOR_ENABLED is on.
    Admin JWT is required. A conv_id must already be a simulator conversation.
    Sends are captured, not delivered.
    """
    from app.services.conversation_simulator import SimulatorInputError, SimulatorRefused, run_scenario

    payload = body.model_dump()
    if body.conv_id is not None:
        payload["conversation_id"] = body.conv_id
    try:
        return run_scenario(payload, stub_vision=body.stub_vision)
    except SimulatorInputError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SimulatorRefused as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
