"""模型服务配置接口：读取状态、验证保存个人密钥、切换模式与删除密钥。"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict

from app.auth.dependencies import require_user
from app.auth.models import User
from app.model_settings.service import ModelSettingsService

router = APIRouter(prefix="/model-settings", tags=["model-settings"])


class SavePersonalKeyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_key: str


class SetBillingModeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["platform", "personal"]


def get_model_settings_service(request: Request) -> ModelSettingsService:
    service = getattr(request.app.state, "model_settings_service", None)
    if service is None:
        store = getattr(request.app.state, "conversation_store", None)
        detail = getattr(store, "error", None) or "模型服务配置暂不可用，请稍后再试。"
        raise HTTPException(status_code=503, detail=detail)
    return service


ServiceDep = Annotated[ModelSettingsService, Depends(get_model_settings_service)]


@router.get("", summary="读取当前账号的模型服务模式与脱敏密钥状态")
def read_model_settings(
    user: Annotated[User, Depends(require_user)],
    service: ServiceDep,
) -> dict[str, object]:
    return service.get_settings(user.id).to_dict()


@router.put("/personal-key", summary="验证并加密保存个人 DeepSeek API Key")
async def save_personal_key(
    payload: SavePersonalKeyRequest,
    user: Annotated[User, Depends(require_user)],
    service: ServiceDep,
) -> dict[str, object]:
    view = await service.save_personal_key(user.id, payload.api_key)
    return view.to_dict()


@router.patch("/mode", summary="切换平台体验额度或个人 API 模式")
async def update_billing_mode(
    payload: SetBillingModeRequest,
    user: Annotated[User, Depends(require_user)],
    service: ServiceDep,
) -> dict[str, object]:
    view = service.set_billing_mode(user.id, payload.mode)
    return view.to_dict()


@router.delete("/personal-key", summary="删除已保存的个人 DeepSeek API Key")
async def delete_personal_key(
    user: Annotated[User, Depends(require_user)],
    service: ServiceDep,
) -> dict[str, object]:
    view = service.delete_personal_key(user.id)
    return view.to_dict()
