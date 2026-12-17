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


class SimulateRequest(BaseModel):
    name: str = "ad-hoc"
    contact_name: str = "Synthetic Customer"
    turns: List[SimulatedTurn] = Field(default_factory=list)
    stub_vision: bool = False


@router.post("/simulate/turns")
def simulate_turns(body: SimulateRequest, _admin: User = Depends(require_admin)):
    """
    Play scripted turns through the real webhook and processor.

    Refuses unless ENVIRONMENT=staging and SIMULATOR_ENABLED is on.
    Admin JWT is required. Sends are captured, not delivered.
    """
    from app.services.conversation_simulator import SimulatorRefused, run_scenario

    try:
        return run_scenario(body.model_dump(), stub_vision=body.stub_vision)
    except SimulatorRefused as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
