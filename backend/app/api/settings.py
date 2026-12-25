from typing import Any

from fastapi import APIRouter, Depends

from app.api.schemas import (
    CameraPolicySetting,
    CameraPolicyUpdate,
    DefaultStylePromptSetting,
    DefaultStylePromptUpdate,
    ImgbbKeyStatus,
    ProjectStorageSelectionResult,
    ProjectStorageSetting,
    ProviderAllowPrivateHostsSetting,
    ProviderAllowPrivateHostsUpdate,
    ProviderPrivateAllowlistSetting,
    ProviderPrivateAllowlistUpdate,
    SetImgbbKeyRequest,
)
from app.dependencies import get_setting_service
from app.providers.base import (
    set_provider_allow_private_hosts_override,
    set_provider_private_allowlist_override,
)
from app.services.camera_library import SUPPORTED_POLICIES
from app.services.net_guard import reset_dns_cache
from app.services.setting_service import (
    SettingService,
    get_camera_policy,
    get_default_style_prompt,
    get_imgbb_api_key_override,
    get_provider_allow_private_hosts_setting,
    get_provider_private_allowlist,
    set_camera_policy,
    set_default_style_prompt,
    set_imgbb_api_key,
    set_provider_allow_private_hosts,
    set_provider_private_allowlist,
)

router = APIRouter(prefix="/settings", tags=["settings"])


@router.get("/project-storage", response_model=ProjectStorageSetting)
def get_project_storage(
    service: SettingService = Depends(get_setting_service),
) -> dict:
    return service.get_project_storage()


@router.post(
    "/project-storage/select",
    response_model=ProjectStorageSelectionResult,
)
def select_project_storage(
    service: SettingService = Depends(get_setting_service),
) -> dict:
    return service.select_project_storage()


def _build_imgbb_key_status(service: SettingService) -> dict[str, Any]:
    if get_imgbb_api_key_override(service.database):
        return {"configured": True, "source": "database"}
    if service.settings and service.settings.imgbb_api_key:
        return {"configured": True, "source": "environment"}
    return {"configured": False, "source": "default"}


@router.get("/imgbb-key", response_model=ImgbbKeyStatus)
def get_imgbb_key_status(
    service: SettingService = Depends(get_setting_service),
) -> dict:
    """查询 ImgBB Key 状态：从不返回明文，只返回是否配置与来源。"""
    return _build_imgbb_key_status(service)


@router.post("/imgbb-key", response_model=ImgbbKeyStatus)
def set_imgbb_key(
    body: SetImgbbKeyRequest,
    service: SettingService = Depends(get_setting_service),
) -> dict:
    """保存 ImgBB Key（Windows DPAPI 加密）。空字符串表示清除。"""
    set_imgbb_api_key(service.database, body.api_key.strip())
    return _build_imgbb_key_status(service)


@router.get("/camera-policy", response_model=CameraPolicySetting)
def get_camera_policy_setting(
    service: SettingService = Depends(get_setting_service),
) -> dict:
    """读取平台运镜策略（克制 / 标准 / 丰富）。"""
    return {"policy": get_camera_policy(service.database), "options": list(SUPPORTED_POLICIES)}


@router.get("/default-style-prompt", response_model=DefaultStylePromptSetting)
def get_default_style_prompt_setting(
    service: SettingService = Depends(get_setting_service),
) -> dict:
    """读取平台默认画风（新建项目未填写统一画风时回填该值）。"""
    return {"style_prompt": get_default_style_prompt(service.database)}


@router.post("/default-style-prompt", response_model=DefaultStylePromptSetting)
def set_default_style_prompt_setting(
    body: DefaultStylePromptUpdate,
    service: SettingService = Depends(get_setting_service),
) -> dict:
    """保存平台默认画风；空字符串表示清除。"""
    style_prompt = set_default_style_prompt(service.database, body.style_prompt)
    return {"style_prompt": style_prompt}


@router.post("/camera-policy", response_model=CameraPolicySetting)
def set_camera_policy_setting(
    body: CameraPolicyUpdate,
    service: SettingService = Depends(get_setting_service),
) -> dict:
    """保存平台运镜策略。"""
    policy = set_camera_policy(service.database, body.policy)
    return {"policy": policy, "options": list(SUPPORTED_POLICIES)}


@router.get(
    "/provider-allow-private-hosts",
    response_model=ProviderAllowPrivateHostsSetting,
)
def read_provider_allow_private_hosts(
    service: SettingService = Depends(get_setting_service),
) -> dict:
    """读取「允许连接本地/内网 Provider」开关及其来源。"""
    return get_provider_allow_private_hosts_setting(service.database, service.settings)


@router.post(
    "/provider-allow-private-hosts",
    response_model=ProviderAllowPrivateHostsSetting,
)
def save_provider_allow_private_hosts(
    body: ProviderAllowPrivateHostsUpdate,
    service: SettingService = Depends(get_setting_service),
) -> dict:
    """保存开关并立即刷新运行时放行覆盖，无需等待下一次 Provider 解析。"""
    set_provider_allow_private_hosts(service.database, body.enabled)
    set_provider_allow_private_hosts_override(body.enabled)
    reset_dns_cache()
    return get_provider_allow_private_hosts_setting(service.database, service.settings)


@router.get(
    "/provider-private-allowlist",
    response_model=ProviderPrivateAllowlistSetting,
)
def read_provider_private_allowlist(
    service: SettingService = Depends(get_setting_service),
) -> dict:
    """读取显式白名单及其来源（database/environment/default）。

    二次确认语义：全局开关开启后，仅清单内主机真正放行私网目标。
    """
    from app.config import get_settings as _get_settings

    stored = get_provider_private_allowlist(service.database)
    if stored is not None:
        return {"hosts": sorted(stored), "source": "database"}
    env_hosts = sorted((service.settings or _get_settings()).provider_private_allowlist_hosts)
    if env_hosts:
        return {"hosts": env_hosts, "source": "environment"}
    return {"hosts": [], "source": "default"}


@router.post(
    "/provider-private-allowlist",
    response_model=ProviderPrivateAllowlistSetting,
)
def save_provider_private_allowlist(
    body: ProviderPrivateAllowlistUpdate,
    service: SettingService = Depends(get_setting_service),
) -> dict:
    """保存显式白名单；空列表表示清空（不放行任何私网目标），并即时生效。"""
    hosts = set_provider_private_allowlist(service.database, body.hosts)
    set_provider_private_allowlist_override(hosts)
    reset_dns_cache()
    return {"hosts": hosts, "source": "database"}

