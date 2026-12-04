from flask import request

from howler.api import bad_gateway, bad_request, make_subapi_blueprint, ok
from howler.common.exceptions import RecoverableError
from howler.common.swagger import generate_swagger_docs
from howler.config import config
from howler.security.login import api_login
from howler.services import ai_lucene_service, auth_service
from howler.services.ai_service import AITransportError

SUB_API = "ai"
ai_api = make_subapi_blueprint(SUB_API, api_version=2)
ai_api._doc = "Use the configured AI provider to assist analysts"  # type: ignore


@generate_swagger_docs()
@ai_api.route("/lucene", methods=["POST"])
@api_login(required_priv=["R"])
def generate_lucene(**kwargs):
    """Generate a validated Lucene hit query from a natural-language request.

    The AI provider's answer is validated, and any error is sent back to it for correction, up to
    core.ai.lucene.max_attempts times.

    Variables:
    None

    Arguments:
    None

    Data Block:
    {
        "prompt": "open hits escalated to alert in the last day",  # Natural-language request (required)
        "query": "howler.status:open"                           # Current query to refine (optional)
    }

    Result Example:
    {
        "query": "howler.status:open AND howler.escalation:alert AND timestamp:[now-1d TO now]",
        "explanation": "howler.escalation:alert keeps only hits escalated to alert..."
    }
    """
    if not ai_lucene_service.is_available():
        return bad_request(err="AI query generation is not enabled.")

    req_data = request.get_json(silent=True)
    if not isinstance(req_data, dict):
        return bad_request(err="Request body must be a JSON object.")

    prompt = req_data.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return bad_request(err="A natural-language prompt is required.")

    max_prompt_chars = config.core.ai.lucene.max_prompt_chars
    if len(prompt) > max_prompt_chars:
        return bad_request(err=f"The prompt cannot exceed {max_prompt_chars} characters.")

    query = req_data.get("query")
    if query is not None and not isinstance(query, str):
        return bad_request(err="The current query must be a string.")

    token = auth_service.get_token()
    if not ai_lucene_service.has_credential(token):
        return bad_request(err="AI query generation requires a Bearer authorization token.")

    try:
        return ok(ai_lucene_service.generate_query(prompt, query, kwargs["user"], token))
    except ai_lucene_service.InvalidQueryError as exc:
        return bad_request(err=str(exc))
    except AITransportError as exc:
        return bad_gateway(err=exc.reason)
    except RecoverableError as exc:
        return bad_gateway(err=exc.message)
