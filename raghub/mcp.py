from fastapi import Request
from pydantic import BaseModel, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response

from .db import to_json
from .models import AnswerQuery, Input, Query
from .policy import HubError
from .redaction import RedactionError

PROTOCOLS = {"2025-03-26", "2025-06-18", "2025-11-25"}
LATEST = "2025-11-25"


class DocumentInput(Input):
    document_id: str


TOOL_INPUTS: dict[str, tuple[str, type[BaseModel]]] = {
    "answer_knowledge": ("Answer a question using authorized excerpts and numbered citations.", AnswerQuery),
    "get_knowledge_document": ("Read an authorized document and its version metadata.", DocumentInput),
    "list_knowledge_sources": ("List sources the current identity can access.", Input),
    "search_knowledge": ("Search authorized knowledge using BM25 and vectors.", Query),
}


def rpc_error(uid, code, message, status=200):
    return JSONResponse({"jsonrpc": "2.0", "id": uid, "error": {"code": code, "message": message}}, status)


def call_tool(hub, session, name, model):
    if name == "answer_knowledge":
        return hub.retrieval(session, model, answer=True).model_dump()
    if name == "search_knowledge":
        return hub.retrieval(session, model).model_dump()
    if name == "get_knowledge_document":
        return hub.document(session, model.document_id)
    return {"sources": hub.sources(session)}


async def handle_mcp(request: Request, hub, session):
    version = request.headers.get("MCP-Protocol-Version")
    if version and version not in PROTOCOLS:
        return rpc_error(None, -32600, "Unsupported MCP protocol version", 400)
    try:
        message = await request.json()
    except ValueError:
        return rpc_error(None, -32700, "Parse error", 400)
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return rpc_error(None, -32600, "Invalid Request", 400)
    uid, method = message.get("id"), message.get("method")
    if type(uid) not in {str, int, type(None)} or not isinstance(method, str):
        return rpc_error(None, -32600, "Invalid Request", 400)
    if "id" not in message:
        return Response(status_code=202)
    params = message.get("params", {})
    if not isinstance(params, dict):
        return rpc_error(uid, -32602, "Invalid params")
    if method == "initialize":
        requested = params.get("protocolVersion")
        result = {
            "protocolVersion": requested if isinstance(requested, str) and requested in PROTOCOLS else LATEST,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "raghub", "version": "0.1.0"},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [
            {"name": name, "description": description, "inputSchema": schema.model_json_schema(),
             "annotations": {"readOnlyHint": True}}
            for name, (description, schema) in TOOL_INPUTS.items()
        ]}
    elif method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or name not in TOOL_INPUTS:
            return rpc_error(uid, -32602, "Unknown tool")
        try:
            arguments = params.get("arguments", {})
            if isinstance(arguments, dict):
                arguments = {key: value for key, value in arguments.items() if key != "_meta"}
            data = TOOL_INPUTS[name][1].model_validate(arguments)
        except ValidationError:
            return rpc_error(uid, -32602, "Invalid tool arguments")
        try:
            output = await run_in_threadpool(call_tool, hub, session, name, data)
            result = {"content": [{"type": "text", "text": to_json(output)}]}
            if version != "2025-03-26":
                result["structuredContent"] = output
        except (HubError, RedactionError) as error:
            result = {"content": [{"type": "text", "text": str(error)}], "isError": True}
    else:
        return rpc_error(uid, -32601, "Method not found")
    return JSONResponse({"jsonrpc": "2.0", "id": uid, "result": result})
