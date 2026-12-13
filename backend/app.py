"""FastAPI 应用入口"""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from loguru import logger

from backend.utils.logger import setup_logger
from backend.utils.runtime_env import resolve_bind_host
from backend.database import get_db_session_factory
from backend.version import APP_VERSION

setup_logger()


def _create_shared_components(config, config_loader=None):
    """创建共享组件（WebSocket 和渠道处理器共用）"""
    from loguru import logger
    from backend.modules.providers import create_provider
    from backend.modules.providers.runtime import (
        find_first_selectable_provider,
        get_provider_runtime_state,
    )
    from backend.modules.agent.context import ContextBuilder
    from backend.modules.agent.memory import MemoryStore
    from backend.modules.agent.skills import SkillsLoader
    from backend.modules.agent.subagent import SubagentManager
    from backend.modules.tools.setup import register_all_tools
    from backend.modules.workspace import (
        seed_bundled_workspace_resources,
        workspace_manager,
    )

    logger.info("Getting provider metadata...")
    provider_id = config.model.provider
    runtime_state = get_provider_runtime_state(config, provider_id)
    if not runtime_state.selectable:
        fallback_state = find_first_selectable_provider(config)
        if fallback_state and fallback_state.provider_id != provider_id:
            logger.warning(
                f"共享组件默认 provider '{provider_id}' 不可用（{runtime_state.reason}），"
                f"已回退到 '{fallback_state.provider_id}'"
            )
            runtime_state = fallback_state
            provider_id = fallback_state.provider_id
        else:
            logger.warning(
                f"共享组件默认 provider '{provider_id}' 当前不可用（{runtime_state.reason}），"
                "将继续使用现有配置完成启动，实际请求阶段会再校验"
            )

    logger.info("Setting up workspace...")
    workspace, used_fallback = workspace_manager.resolve_workspace_path_or_default(
        config.workspace.path
    )
    workspace_manager.activate_workspace_path(workspace)
    if used_fallback:
        config.workspace.path = str(workspace)
        logger.warning(f"共享组件启动时已回退到默认工作空间: {workspace}")

    logger.info("Creating LLM provider...")
    from backend.modules.config.schema import resolve_stream_enabled

    provider = create_provider(
        api_key=runtime_state.api_key or None,
        api_keys=runtime_state.api_keys or None,
        api_base=runtime_state.api_base,
        default_model=config.model.model,
        api_mode=config.model.api_mode,
        timeout=120.0,
        max_retries=3,
        provider_id=provider_id,
        api_type=runtime_state.api_type,
        stream_enabled=resolve_stream_enabled(config),
    )

    logger.info("Creating memory and skills directories...")
    memory_dir = workspace / "memory"
    memory_dir.mkdir(parents=True, exist_ok=True)

    seed_bundled_workspace_resources(workspace)

    # 技能目录始终从 workspace/skills 加载，随工作区路径变化
    skills_dir = workspace / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)

    logger.info(f"Workspace: {workspace}")
    logger.info(f"Skills directory: {skills_dir}")

    logger.info("Initializing memory store...")
    memory = MemoryStore(memory_dir)
    
    logger.info("Loading skills...")
    skills = SkillsLoader(skills_dir)

    logger.info("Building context builder...")
    context_builder = ContextBuilder(
        workspace=workspace,
        memory=memory,
        skills=skills,
        persona_config=config.persona,
        injection_config=config.injection,
    )

    logger.info("Creating subagent manager...")
    subagent_manager = SubagentManager(
        provider=provider,
        workspace=workspace,
        model=config.model.model,
        temperature=config.model.temperature,
        max_tokens=config.model.max_tokens,
        db_session_factory=get_db_session_factory(),
        config_loader=config_loader,
        skills=skills,
    )

    logger.info("Preparing tool parameters...")
    tool_params = dict(
        workspace=workspace,
        command_timeout=config.security.command_timeout,
        max_output_length=config.security.max_output_length,
        allow_dangerous=not config.security.dangerous_commands_blocked,
        restrict_to_workspace=config.security.restrict_to_workspace,
        custom_deny_patterns=config.security.custom_deny_patterns,
        custom_allow_patterns=(
            config.security.custom_allow_patterns
            if config.security.command_whitelist_enabled
            else None
        ),
        audit_log_enabled=config.security.audit_log_enabled,
        subagent_manager=subagent_manager,
        skills_loader=skills,
        # 禁用工具随 tool_params 下发，WebSocket / 渠道 / cron 复用同一份参数
        disabled_tools=list(config.injection.disabled_tools),
    )

    logger.info("Registering all tools...")
    tool_registry = register_all_tools(**tool_params, memory_store=memory)
    logger.info(f"Registered {len(tool_registry)} tools")

    return dict(
        provider=provider,
        workspace=workspace,
        context_builder=context_builder,
        subagent_manager=subagent_manager,
        tool_registry=tool_registry,
        tool_params=tool_params,
        memory=memory,
        skills=skills,
    )


def _build_dynamic_driver_factory(dynamic_factory, shared):
    """构造 API 使用的 async driver factory，供 lifespan 与测试共用。"""

    async def dynamic_driver_factory(**kwargs):
        # 普通用户必须使用自己的 runtime，不能回落到管理员共享 Provider。
        actual_user = kwargs.get("user")
        if actual_user is None:
            from backend.modules.multiuser.identity import anonymous_admin
            actual_user = anonymous_admin()
        actual_runtime = kwargs.get("runtime")
        if actual_runtime is None:
            if not actual_user.is_admin:
                raise PermissionError(
                    "Regular user Dynamic Workflow requires the user's runtime."
                )
            actual_runtime = shared
        return await dynamic_factory.build_dynamic_driver(
            run_id=kwargs["run_id"],
            program=kwargs["program"],
            journal=kwargs.get("journal"),
            lineage=kwargs.get("lineage", ()),
            user=actual_user,
            runtime=actual_runtime,
        )

    return dynamic_driver_factory


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理"""
    from backend.database import init_db, get_db_session_factory
    from backend.modules.config.loader import config_loader
    from backend.modules.config.schema import resolve_stream_enabled
    from backend.modules.channels.manager import ChannelManager
    from backend.modules.messaging.enterprise_queue import EnterpriseMessageQueue
    from backend.modules.messaging.rate_limiter import RateLimiter
    from backend.modules.channels.handler import ChannelMessageHandler
    from backend.modules.cron.executor import CronExecutor
    from backend.modules.cron.scheduler import CronScheduler
    from backend.modules.cron.service import CronService
    from backend.modules.agent.loop import AgentLoop
    from backend.modules.tools.setup import register_all_tools
    from backend.api.channels import set_channel_manager
    from backend.modules.auth.middleware import (
        clear_remote_setup_secret,
        ensure_remote_setup_secret,
        get_remote_setup_secret_ttl_minutes,
    )
    from backend.modules.auth.setup_notice import log_setup_entry_notice
    from backend.modules.auth.router import get_password_hash as get_auth_password_hash

    # 初始化数据库和配置
    logger.info("Starting CountBot backend...")
    app.state.background_tasks = []
    await init_db()
    logger.info("Database initialized")
    await config_loader.load()
    logger.info("Configuration loaded")
    config = config_loader.config

    if await get_auth_password_hash():
        clear_remote_setup_secret(app)
    else:
        setup_secret = ensure_remote_setup_secret(app)
        setup_secret_ttl_minutes = get_remote_setup_secret_ttl_minutes()
        log_setup_entry_notice(setup_secret, setup_secret_ttl_minutes)

    # 创建共享组件
    logger.info("Creating shared components...")
    shared = _create_shared_components(config, config_loader)
    app.state.shared = shared
    app.state.user_runtime_manager = user_runtime_manager
    app.state.skills = shared["skills"]
    app.state.memory = shared["memory"]
    logger.info("Shared components created")
    
    # 设置全局 SubagentManager
    from backend.api.chat import set_global_subagent_manager
    set_global_subagent_manager(shared["subagent_manager"])

    # Dynamic Workflow 与 Agent Team 共用子代理执行层，使用独立 JSON AST 运行时。
    from backend.api.dynamic_workflow import set_dynamic_workflow_service
    from backend.modules.workflow.factory import DynamicActorFactory
    from backend.modules.workflow.journal import WorkflowJournal
    from backend.modules.workflow.service import DynamicWorkflowService

    dynamic_journal = WorkflowJournal(get_db_session_factory())
    dynamic_factory = DynamicActorFactory(
        subagent_manager=shared["subagent_manager"],
        workspace=shared["workspace"],
        owner_id=None,
        session_id=None,
    )

    dynamic_driver_factory = _build_dynamic_driver_factory(
        dynamic_factory,
        shared,
    )

    app.state.dynamic_workflow_service = DynamicWorkflowService(
        dynamic_driver_factory,
        dynamic_journal,
    )
    set_dynamic_workflow_service(app.state.dynamic_workflow_service)

    logger.info("Creating message queue and rate limiter...")
    message_queue = EnterpriseMessageQueue(
        enable_dedup=True, 
        dedup_window=10
    )
    app.state.message_queue = message_queue
    # 让 handoff_to_bot 在任意装配路径下都能找到进程内总线
    try:
        from backend.modules.channels.bus_registry import set_message_bus

        set_message_bus(message_queue)
    except Exception as e:
        logger.warning(f"Failed to register message bus for tools: {e}")
    rate_limiter = RateLimiter(rate=10, per=60)
    logger.info("Message queue and rate limiter created")

    # 创建渠道消息处理器
    logger.info("Creating message handler...")
    message_handler = ChannelMessageHandler(
        provider=shared["provider"],
        workspace=shared["workspace"],
        model=config.model.model,
        bus=message_queue,
        context_builder=shared["context_builder"],
        tool_params=shared["tool_params"],
        subagent_manager=shared["subagent_manager"],
        max_iterations=config.model.max_iterations,
        rate_limiter=rate_limiter,
        temperature=config.model.temperature,
        max_tokens=config.model.max_tokens,
        thinking_enabled=config.model.thinking_enabled,
        stream_enabled=resolve_stream_enabled(config),
        reasoning_level=config.model.reasoning_level,
        max_history_messages=config.persona.max_history_messages,
        memory_store=shared["memory"],
    )
    logger.info("Message handler created")

    # 创建渠道管理器
    logger.info("Creating channel manager...")
    channel_manager = ChannelManager(config, message_queue)
    app.state.channel_manager = channel_manager
    set_channel_manager(channel_manager)
    message_handler.set_channel_manager(channel_manager)

    # 按机器人账号归属路由：管理员消息走全局处理器，普通用户走各自的运行时
    from backend.modules.channels.handler_router import ChannelHandlerRouter

    handler_router = ChannelHandlerRouter(message_handler)
    app.state.message_handler = handler_router
    app.state.admin_message_handler = message_handler
    shared_tool_params = shared.get("tool_params")
    if isinstance(shared_tool_params, dict):
        shared_tool_params["channel_manager"] = channel_manager
        shared["tool_registry"] = register_all_tools(
            **shared_tool_params,
            memory_store=shared["memory"],
        )
    logger.info("Channel manager created")

    # 初始化 MCP 客户端（如果已启用，非阻塞后台连接）
    if config.mcp.enabled:
        logger.info("Initializing MCP client (background)...")
        try:
            from backend.modules.mcp.client import McpClientManager
            manager = McpClientManager.get_instance()
            manager.set_registry(shared["tool_registry"])
            enabled_servers = [s for s in config.mcp.registry.servers if s.enabled]
            if enabled_servers:
                logger.info(f"Scheduling background connection to {len(enabled_servers)} MCP server(s)...")
                task = asyncio.create_task(manager.connect(enabled_servers))
                app.state.background_tasks.append(task)
            else:
                logger.info("No enabled MCP servers to connect")
        except ImportError:
            logger.info("MCP package not installed, skipping MCP initialization")
        except Exception as e:
            logger.warning(f"Failed to schedule MCP initialization: {e}")
    else:
        logger.info("MCP is disabled, skipping initialization")

    # 初始化 OSS 上传器（可选）
    logger.info("Initializing OSS uploader (optional)...")
    try:
        from backend.modules.tools.image_uploader import init_oss_uploader
        oss_config = None
        if hasattr(config.channels, "qq") and hasattr(config.channels.qq, "oss"):
            oss_config = config.channels.qq.oss.model_dump()
        init_oss_uploader(oss_config)
        logger.info("OSS uploader initialized")
    except ModuleNotFoundError as e:
        if e.name == "backend.modules.tools.image_uploader":
            logger.info("OSS uploader module not installed; skipping optional OSS uploader")
        else:
            logger.warning(f"OSS uploader init failed (optional): {e}")
    except Exception as e:
        logger.warning(f"OSS uploader init failed (optional): {e}")

    # 启动后台任务（不等待完成）
    app.state.background_tasks = []
    app.state.channel_manager_task = None
    if channel_manager.enabled_channels:
        task = asyncio.create_task(channel_manager.start_all())
        app.state.channel_manager_task = task
        app.state.background_tasks.append(task)
        logger.info(f"Started {len(channel_manager.enabled_channels)} channel(s) in background")
    
    task = asyncio.create_task(handler_router.start_processing())
    app.state.background_tasks.append(task)
    logger.info("Started message handler in background")

    # 初始化定时任务系统
    logger.info("Initializing cron system...")
    cron_tool_registry = register_all_tools(
        **shared["tool_params"],
        memory_store=shared["memory"],
    )
    cron_agent = AgentLoop(
        provider=shared["provider"],
        workspace=shared["workspace"],
        tools=cron_tool_registry,
        context_builder=shared["context_builder"],
        subagent_manager=shared["subagent_manager"],
        model=config.model.model,
        max_iterations=config.model.max_iterations,
        temperature=config.model.temperature,
        max_tokens=config.model.max_tokens,
        thinking_enabled=config.model.thinking_enabled,
        stream_enabled=resolve_stream_enabled(config),
        reasoning_level=config.model.reasoning_level,
    )
    logger.info("Cron agent created")

    # 初始化心跳服务
    logger.info("Initializing heartbeat service...")
    db_session_factory = get_db_session_factory()

    from backend.modules.agent.heartbeat import HeartbeatService, ensure_heartbeat_job
    heartbeat_config = config.persona.heartbeat
    heartbeat_service = HeartbeatService(
        provider=shared["provider"],
        model=config.model.model,
        workspace=shared["workspace"],
        db_session_factory=db_session_factory,
        ai_name=config.persona.ai_name or "小C",
        user_name=config.persona.user_name or "主人",
        user_address=config.persona.user_address or "",
        personality=config.persona.personality or "professional",
        custom_personality=config.persona.custom_personality or "",
        idle_threshold_hours=heartbeat_config.idle_threshold_hours,
        quiet_start=heartbeat_config.quiet_start,
        quiet_end=heartbeat_config.quiet_end,
        max_greets_per_day=heartbeat_config.max_greets_per_day,
    )
    logger.info("Heartbeat service created")

    logger.info("Creating cron executor...")
    cron_executor = CronExecutor(
        agent=cron_agent,
        bus=message_queue,
        channel_manager=channel_manager,
        heartbeat_service=heartbeat_service,
    )
    logger.info("Cron executor created")

    async def on_cron_execute(
        job_id: str,
        message: str,
        channel: str,
        account_id: str,
        chat_id: str,
        deliver_response: bool,
        model_provider: str = None,
        model_name: str = None,
        link_context: bool = False,
    ) -> str:
        return await cron_executor.execute(
            job_id,
            message,
            channel,
            account_id,
            chat_id,
            deliver_response,
            model_provider,
            model_name,
            link_context,
        )

    logger.info("Creating cron scheduler...")
    scheduler = CronScheduler(
        db_session_factory=db_session_factory,
        on_execute=on_cron_execute,
    )
    await scheduler.start()
    logger.info("Cron scheduler started")

    # 注册内置心跳任务
    logger.info("Ensuring heartbeat job...")
    await ensure_heartbeat_job(db_session_factory, heartbeat_config=heartbeat_config)
    await scheduler.trigger_reschedule()
    logger.info("Heartbeat job ensured")

    app.state.cron_scheduler = scheduler
    app.state.cron_executor = cron_executor

    # 注册进程退出清理处理器（备用机制）
    import atexit
    
    def cleanup_on_exit() -> None:
        """进程退出时的清理函数"""
        logger.info("atexit cleanup triggered")
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                loop.run_until_complete(channel_manager.stop_all())
            finally:
                loop.close()
        except RuntimeError as e:
            logger.debug(f"Event loop already closed: {e}")
        except Exception as e:
            logger.error(f"Error in atexit cleanup: {e}")
    
    atexit.register(cleanup_on_exit)

    logger.info("Backend started successfully")

    yield

    # 正常关闭流程
    logger.info("Initiating graceful shutdown...")
    await channel_manager.stop_all()
    await scheduler.stop()
    logger.info("Backend shutdown complete")


app = FastAPI(
    title="CountBot Desktop API",
    description="CountBot backend API",
    version=APP_VERSION,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

# 保存绑定地址用于认证判断
app.state.bind_host = resolve_bind_host()


def get_tool_registry():
    """返回全局共享工具注册表，供 XiaozhiChannel 等频道内部调用。"""
    try:
        return app.state.shared.get("tool_registry")
    except AttributeError:
        return None


def get_shared_provider():
    """返回全局共享 LLM provider，供 Wiki 的 ask/compile 调用；启动前返回 None。"""
    try:
        return app.state.shared.get("provider")
    except AttributeError:
        return None

app.add_middleware(
    CORSMiddleware,
    allow_origins=[],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization"],
)

# 远程访问认证中间件
from backend.modules.auth.middleware import (
    RemoteAuthMiddleware,
    has_valid_remote_setup_secret,
)
from backend.modules.auth.router import get_password_hash

app.add_middleware(RemoteAuthMiddleware, get_password_hash_fn=get_password_hash)

# 注册 API 路由
from backend.api.chat import router as chat_router
from backend.api.session_search import router as session_search_router
from backend.api.settings import router as settings_router
from backend.api.tools import router as tools_router
from backend.api.memory import router as memory_router
from backend.api.skills import router as skills_router
from backend.api.shared_skills import router as shared_skills_router
from backend.api.cron import router as cron_router
from backend.api.tasks import router as tasks_router
from backend.api.system import router as system_router
from backend.api.channels import router as channels_router
from backend.api.queue import router as queue_router
from backend.api.auth import router as auth_router
from backend.api.personalities import router as personalities_router
from backend.api.agent_teams import router as agent_teams_router
from backend.api.mcp import router as mcp_router
from backend.api.wiki import router as wiki_router
from backend.api.admin import router as admin_router
from backend.api.me import router as me_router
from backend.api.native_caps import router as native_caps_router
from backend.api.dynamic_workflow import router as dynamic_workflow_router
from backend.modules.multiuser.runtime import user_runtime_manager

app.include_router(auth_router)
app.include_router(chat_router)
app.include_router(session_search_router)
app.include_router(settings_router)
app.include_router(tools_router)
app.include_router(memory_router)
app.include_router(skills_router)
app.include_router(shared_skills_router)
app.include_router(cron_router)
app.include_router(tasks_router)
app.include_router(system_router)
app.include_router(channels_router)
app.include_router(queue_router)
app.include_router(personalities_router)
app.include_router(agent_teams_router)
app.include_router(mcp_router)
app.include_router(wiki_router)
# 管理员专属：用户管理与多用户策略，端点内部强制 require_admin
app.include_router(admin_router)
# 普通用户自助接口：/api/me（脱敏视图 + 通知渠道）
app.include_router(me_router)
# 普通用户自有供应商配置：/api/me/providers，与管理员 /api/settings/providers 共用清单规则
from backend.api.me_providers import router as me_providers_router

app.include_router(me_providers_router)
app.include_router(native_caps_router)
app.include_router(dynamic_workflow_router)


# WebSocket 端点
from fastapi import WebSocket
from backend.ws.connection import handle_websocket


@app.websocket("/ws/chat")
async def websocket_endpoint(websocket: WebSocket):
    """WebSocket 聊天端点，复用共享组件"""
    from backend.modules.agent.loop import AgentLoop
    from backend.modules.providers import create_provider
    from backend.modules.providers.registry import get_provider_metadata
    from backend.modules.tools.setup import register_all_tools

    from backend.modules.auth.middleware import (
        AUTH_COOKIE_NAME,
        is_direct_local_client,
        is_local_hostname,
        is_local_websocket_origin,
    )
    from backend.modules.auth.router import get_password_hash as get_ws_password_hash
    from backend.modules.multiuser.identity import anonymous_admin, resolve_session_user
    from backend.modules.multiuser.settings import load_settings

    client_ip = websocket.client.host if websocket.client and websocket.client.host else None
    # WebSocket 无 CORS 预检，Host 与 Origin 都要校验
    is_local = (
        is_direct_local_client(client_ip, websocket.headers.keys())
        and is_local_hostname(websocket.url.hostname)
        and is_local_websocket_origin(websocket.headers.get("origin"))
    )

    token = websocket.cookies.get(AUTH_COOKIE_NAME)
    if not token:
        auth_header = websocket.headers.get("authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:]

    settings = await load_settings()
    user = await resolve_session_user(token, require_active=True) if token else None
    # 显式会话优先于本机旁路：带普通用户 cookie 的连接不能被判成管理员。
    # 多用户模式下本机旁路恒定关闭，回环连接同样要带有效会话。
    if user is None and settings.allow_local_admin_bypass and not settings.enabled and is_local:
        user = anonymous_admin()

    if user is None:
        auth_enabled = bool(await get_ws_password_hash())
        if not auth_enabled:
            # 先完成握手再关闭，避免前端把未认证与网络故障混淆后反复重连
            await websocket.accept()
            await websocket.close(code=4003, reason="Authentication setup required")
            return
        await websocket.accept()
        await websocket.close(code=4001, reason="Authentication required")
        return

    # 普通用户：直接使用其独立运行时（独立模型 / 工作区 / 记忆 / 工具）
    if not user.is_admin:
        from backend.modules.multiuser.runtime import user_runtime_manager

        try:
            runtime = await user_runtime_manager.get(user)
        except Exception as exc:
            logger.warning(f"Failed to build runtime for {user.username}: {exc}")
            await websocket.accept()
            await websocket.close(code=1011, reason=str(exc)[:120])
            return

        await handle_websocket(
            websocket,
            agent_loop=runtime.agent_loop,
            loop_factory=None,
            user=user,
        )
        return

    shared = websocket.app.state.shared

    # 每个 WebSocket 连接使用独立的工具注册表（会话隔离）
    tool_registry = register_all_tools(
        **shared["tool_params"],
        memory_store=shared["memory"],
    )

    # 同步 MCP 工具到当前会话的工具注册表（同步版本）
    try:
        from backend.modules.mcp.client import McpClientManager
        manager = McpClientManager.get_instance()
        if manager.connected:
            synced = manager.sync_to_registry_sync(tool_registry)
            if synced > 0:
                logger.debug(f"Synced {synced} MCP tools to WebSocket session")
    except Exception as e:
        logger.debug(f"Failed to sync MCP tools to WebSocket: {e}")

    from backend.modules.config.loader import config_loader
    from backend.modules.config.schema import resolve_stream_enabled
    config = config_loader.config

    from backend.modules.providers.runtime import (
        build_provider_unavailable_message,
        find_first_selectable_provider,
        get_provider_runtime_state,
    )

    # 根据当前配置创建 provider（支持动态切换）
    provider_id = config.model.provider
    runtime_state = get_provider_runtime_state(config, provider_id)
    if not runtime_state.selectable:
        fallback_state = find_first_selectable_provider(config)
        if fallback_state:
            logger.warning(
                f"WebSocket 默认 provider '{provider_id}' 不可用（{runtime_state.reason}），"
                f"已回退到 '{fallback_state.provider_id}'"
            )
            runtime_state = fallback_state
            provider_id = fallback_state.provider_id
        else:
            # 同上：先握手再关闭，前端才能拿到 1011 和不可用的具体原因
            await websocket.accept()
            await websocket.close(
                code=1011,
                reason=build_provider_unavailable_message(
                    provider_id,
                    runtime_state.reason,
                    compact=True,
                ),
            )
            return

    provider = create_provider(
        api_key=runtime_state.api_key or None,
        api_keys=runtime_state.api_keys or None,
        api_base=runtime_state.api_base,
        default_model=config.model.model,
        api_mode=config.model.api_mode,
        timeout=120.0,
        max_retries=3,
        provider_id=provider_id,
        api_type=runtime_state.api_type,
        stream_enabled=resolve_stream_enabled(config),
    )

    agent_loop = AgentLoop(
        provider=provider,
        workspace=shared["workspace"],
        tools=tool_registry,
        context_builder=shared["context_builder"],
        subagent_manager=shared["subagent_manager"],
        model=config.model.model,
        max_iterations=config.model.max_iterations,
        temperature=config.model.temperature,
        max_tokens=config.model.max_tokens,
        thinking_enabled=config.model.thinking_enabled,
        stream_enabled=resolve_stream_enabled(config),
        reasoning_level=config.model.reasoning_level,
    )

    # 会话级工作空间：为指定了自定义目录的会话按需构建独立 AgentLoop
    from pathlib import Path

    from backend.api.chat.loop_factory import build_workspace_agent_loop
    from backend.modules.workspace import resolve_session_workspace

    global_workspace = Path(shared["workspace"]).resolve()
    workspace_loops: dict[str, AgentLoop] = {}

    def get_loop_for_session(session):
        workspace = resolve_session_workspace(session)
        if workspace == global_workspace:
            return agent_loop

        key = str(workspace)
        loop = workspace_loops.get(key)
        if loop is None:
            loop = build_workspace_agent_loop(websocket.app.state, workspace)
            workspace_loops[key] = loop
        return loop

    await handle_websocket(
        websocket,
        agent_loop=agent_loop,
        loop_factory=get_loop_for_session,
        user=user,
    )


@app.get("/api/health")
async def health_check():
    return {"status": "ok", "version": APP_VERSION}


# 挂载前端静态文件
from backend.utils.paths import APPLICATION_ROOT
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response
from starlette.types import Scope

frontend_dist = APPLICATION_ROOT / "frontend" / "dist"
if frontend_dist.exists():
    from fastapi.responses import FileResponse
    import mimetypes

    # 确保 Windows 上正确识别 JavaScript 模块的 MIME 类型
    mimetypes.add_type("application/javascript", ".js")
    mimetypes.add_type("text/css", ".css")
    mimetypes.add_type("image/svg+xml", ".svg")

    NO_STORE = "no-store, no-cache, must-revalidate, max-age=0"

    def spa_index() -> FileResponse:
        # index.html 引用带内容 hash 的分块；缓存旧文档会让浏览器继续加载已下线的旧分块。
        response = FileResponse(str(frontend_dist / "index.html"))
        response.headers["Cache-Control"] = NO_STORE
        return response

    def is_spa_route(path: str) -> bool:
        # 回退只覆盖前端路由；API 与带扩展名的资源请求必须保留 404，避免掩盖接口错误。
        if path.startswith(("api/", "ws/", "assets/", "docs", "openapi.json", "redoc")):
            return False
        tail = path.rsplit("/", 1)[-1]
        return bool(tail) and "." not in tail

    class SPAStaticFiles(StaticFiles):
        async def get_response(self, path: str, scope: Scope) -> Response:
            try:
                response = await super().get_response(path, scope)
            except StarletteHTTPException as exc:
                if exc.status_code != 404 or not is_spa_route(path):
                    raise
                return spa_index()
            if response.media_type == "text/html":
                response.headers["Cache-Control"] = NO_STORE
            return response

    # SPA 路由回退（必须在 StaticFiles 之前注册）
    @app.get("/login")
    async def spa_login():
        return spa_index()

    @app.get("/setup/{setup_secret}")
    async def spa_setup(setup_secret: str):
        if await get_password_hash():
            raise HTTPException(status_code=404)
        if not has_valid_remote_setup_secret(app, setup_secret):
            raise HTTPException(status_code=404)
        return spa_index()

    app.mount("/", SPAStaticFiles(directory=str(frontend_dist), html=True), name="static")
