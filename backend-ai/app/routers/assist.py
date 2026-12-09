from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.ai.rag import answer, lazy_answer
from app.config import settings
from app.database import get_db
from app.oauth2 import PatientAccess, require_patient_link
from app.schemas.activity import AssistOut, AssistRequest

router = APIRouter(prefix="/patients/{patient_id}", tags=["Assist"])


@router.post("/assist", response_model=AssistOut)
def assist(
    data: AssistRequest,
    db: Session = Depends(get_db),
    access: PatientAccess = Depends(require_patient_link),
):
    """Free-form question about the patient's memories, answered in the question's language
    with the events it used: by the lazy reply (spec D45, the default), or by the /assist agent
    (D39) with ANSWER_MODE=agent."""
    if settings.answer_mode == "agent":
        return answer.answer(db, access.patient_id, data.question)
    return lazy_answer.answer(db, access.patient_id, data.question)
