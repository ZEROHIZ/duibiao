"""
web/backend/routers/prompts.py
核心职责：「提示词管理」API 路由模块，支持按业务流分类查看、在线修改即时生效及一键恢复系统默认提示词。
主要接口：
1. GET  /api/prompts                  获取全部提示词分类与步骤条目（含当前生效文本、默认文本与自定义状态）
2. PUT  /api/prompts/{prompt_id}      保存单条提示词修改并立即热生效
3. POST /api/prompts/{prompt_id}/reset 恢复单条提示词为系统默认
4. POST /api/prompts/reset-all        一键恢复全部提示词为系统默认
"""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

try:
    from web.backend.services.prompt_store import (
        list_prompts,
        reset_all_prompts,
        reset_prompt,
        update_prompt,
    )
except ImportError:
    from services.prompt_store import (
        list_prompts,
        reset_all_prompts,
        reset_prompt,
        update_prompt,
    )

router = APIRouter(tags=["Prompt Management"])


class PromptUpdateBody(BaseModel):
    content: str


@router.get("/api/prompts")
def api_list_prompts():
    return {"status": "success", "data": list_prompts()}


@router.put("/api/prompts/{prompt_id}")
def api_update_prompt(prompt_id: str, body: PromptUpdateBody):
    try:
        item = update_prompt(prompt_id, body.content)
        return {"status": "success", "data": item}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/api/prompts/{prompt_id}/reset")
def api_reset_prompt(prompt_id: str):
    try:
        item = reset_prompt(prompt_id)
        return {"status": "success", "data": item}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/api/prompts/reset-all")
def api_reset_all_prompts():
    cnt = reset_all_prompts()
    return {"status": "success", "reset_count": cnt, "data": list_prompts()}

