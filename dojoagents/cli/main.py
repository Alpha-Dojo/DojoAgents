from __future__ import annotations

from pathlib import Path
from dojoagents.logging import LOGGER

import argparse
import anyio
from types import FrameType
from typing import Callable

import uvicorn

from dojoagents.agent.models import ChatRequest
from dojoagents.agent.runtime import Runtime
from dojoagents.cli.gateway_setup import configure_gateway_adapters
from dojoagents.dashboard.server import create_app as create_dashboard_app
from dojoagents.gateway.server import create_runner_app as create_gateway_app
from dojoagents.sessions.models import SessionPrincipal


class _InterruptibleDashboardServer(uvicorn.Server):
    """Forward termination signals into an in-flight Dashboard startup."""

    def __init__(self, config: uvicorn.Config, *, cancel_startup: Callable[[], None]) -> None:
        super().__init__(config)
        self._cancel_startup = cancel_startup

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        self._cancel_startup()
        lifespan = getattr(self, "lifespan", None)
        if lifespan is not None:
            lifespan.should_exit = True
        super().handle_exit(sig, frame)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dojoagents")
    sub = parser.add_subparsers(dest="command", required=True)

    from dojoagents.cli.skill import add_skill_commands

    add_skill_commands(sub)
    chat = sub.add_parser("chat")
    chat.add_argument("message", nargs="?", default="")
    chat.add_argument("--session-id", default="cli")
    memory = sub.add_parser("memory")
    memory.add_argument("action", choices=("list", "knowledge", "consume", "correct", "forget", "configure"))
    memory.add_argument("--config", default="~/.dojo/agents.yaml")
    memory.add_argument("--purpose", default="research")
    memory.add_argument("--asset")
    memory.add_argument("--revision")
    memory.add_argument("--operation")
    memory.add_argument("--value")
    memory.add_argument("--extract", action=argparse.BooleanOptionalAction)
    memory.add_argument("--recall", action=argparse.BooleanOptionalAction)
    memory.add_argument("--auto-skill-drafts", action=argparse.BooleanOptionalAction)
    chat.add_argument("--profile", default="default")
    chat.add_argument("--market", choices=["stock", "crypto"])
    chat.add_argument("--symbols", default="")
    chat.add_argument("--timeframe", default="1d")

    dashboard = sub.add_parser("dashboard")
    dashboard.add_argument("--host", default="127.0.0.1")
    dashboard.add_argument("--port", type=int, default=8765)
    dashboard.add_argument("--config", default="~/.dojo/agents.yaml")
    dashboard.add_argument(
        "--lightweight-runtime",
        action="store_true",
        help="Skip the full SDK offline preload and background refresh for managed CLI jobs",
    )

    from dojoagents.dashboard.cli.tasks import add_tasks_parser
    from dojoagents.dashboard.cli.attribution_factor_crawl import configure_parser as configure_attribution_crawl
    from dojoagents.dashboard.cli.sector_brief_extract import configure_parser as configure_sector_brief_extract
    from dojoagents.dashboard.cli.precompute_sector import configure_parser as configure_sector_precompute
    from dojoagents.dashboard.cli.precompute_theme_state import configure_parser as configure_theme_precompute

    configure_sector_precompute(sub)
    configure_theme_precompute(sub)
    configure_attribution_crawl(sub)
    configure_sector_brief_extract(sub)
    add_tasks_parser(sub)

    sessions = sub.add_parser("sessions")
    sessions_sub = sessions.add_subparsers(dest="sessions_command", required=True)
    sessions_export = sessions_sub.add_parser("export", help="Export stored session messages")
    sessions_export.add_argument("--config", default="~/.dojo/agents.yaml")
    sessions_export.add_argument("--session-id", default=None, help="Export only one session")
    sessions_export.add_argument("--output-dir", default=None)
    sessions_export.add_argument("--format", default="jsonl")
    sessions_export.add_argument("--include-archived", action="store_true")
    sessions_export.add_argument("--no-raw-strands", action="store_true")
    sessions_export.add_argument("--no-dojo-sidecars", action="store_true")
    sessions_export.add_argument("--no-memory", action="store_true")
    sessions_export.add_argument("--no-token-usage", action="store_true")
    sessions_export.add_argument("--canonical", action="store_true", help="Use the backend-neutral Session export")
    sessions_export.add_argument("--user-id", default=None, help="Authenticated owner for canonical export")
    sessions_export.add_argument("--tenant-id", default="default")

    sessions_migrate = sessions_sub.add_parser("migrate", help="Non-destructively migrate legacy file sessions")
    sessions_migrate.add_argument("--config", default="~/.dojo/agents.yaml")
    sessions_migrate.add_argument("--source", required=True)
    sessions_migrate.add_argument("--user-id", default=None, help="Fallback owner for ownerless legacy sessions")
    sessions_migrate.add_argument("--tenant-id", default="default")
    sessions_migrate.add_argument("--dry-run", action="store_true")

    gateway = sub.add_parser("gateway")
    gateway_sub = gateway.add_subparsers(dest="gateway_command")
    gateway_setup = gateway_sub.add_parser("setup")
    gateway_setup.add_argument("adapter", help="Adapter name or 'all'")
    gateway_setup.add_argument("--config", default="~/.dojo/agents.yaml")

    gateway_pairing = gateway_sub.add_parser("pairing")
    pairing_sub = gateway_pairing.add_subparsers(dest="pairing_command", required=True)

    pairing_list = pairing_sub.add_parser("list")
    pairing_list.add_argument("--platform", default=None)
    pairing_list.add_argument("--config", default="~/.dojo/agents.yaml")

    pairing_approve = pairing_sub.add_parser("approve")
    pairing_approve.add_argument("platform")
    pairing_approve.add_argument("code")
    pairing_approve.add_argument("--config", default="~/.dojo/agents.yaml")

    pairing_deny = pairing_sub.add_parser("deny")
    pairing_deny.add_argument("platform")
    pairing_deny.add_argument("code")
    pairing_deny.add_argument("--config", default="~/.dojo/agents.yaml")

    gateway.add_argument("--host", default="127.0.0.1")
    gateway.add_argument("--port", type=int, default=8766)
    gateway.add_argument("--config", default="~/.dojo/agents.yaml")

    sub.add_parser("scheduler")

    model_parser = sub.add_parser("model")
    model_parser.add_argument("--config", default="~/.dojo/agents.yaml")

    mcp_parser = sub.add_parser("mcp")
    mcp_sub = mcp_parser.add_subparsers(dest="mcp_command", required=True)
    _ = mcp_sub.add_parser("serve")

    return parser


async def _run_chat(args: argparse.Namespace) -> int:
    from dojoagents.config.loader import ConfigStore
    from dojoagents.memory.interfaces.contracts import Source
    from dojoagents.utils.async_runtime import run_sync_bounded

    store = ConfigStore()
    scoped = (await run_sync_bounded(store.snapshot)).memory.mode == "scoped"
    runtime = await Runtime.create(store, host="cli") if scoped else Runtime.from_default_config()
    request_context: dict[str, object] = {}
    if args.market and args.symbols:
        request_context["financial"] = {
            "market": args.market,
            "symbols": [symbol.strip() for symbol in args.symbols.split(",") if symbol.strip()],
            "timeframe": args.timeframe,
        }
    try:
        response = await runtime.agent.run(
            ChatRequest(
                principal=SessionPrincipal("local"),
                session_id=args.session_id,
                message=args.message or input("> "),
                context=request_context,
                memory_source=Source("local", "user") if scoped else None,
            )
        )
    finally:
        if scoped:
            await runtime.shutdown()
    LOGGER.info(response.content)
    return 0


async def _run_memory(args: argparse.Namespace) -> int:
    import json
    from dojoagents.config.loader import ConfigStore
    from dojoagents.memory.admin import PersonalMemory
    from dojoagents.memory.telemetry import memory_call
    from dojoagents.utils.async_runtime import run_sync_bounded

    store = ConfigStore(args.config)
    if args.action == "configure":
        with memory_call("command", command="configure", origin="cli", tenant_id="default", user_id="local"):
            raw = await run_sync_bounded(store.raw)
            memory = raw.setdefault("memory", {})
            memory["mode"] = "scoped"
            for name in ("extract", "recall", "auto_skill_drafts"):
                if getattr(args, name) is not None:
                    memory[name] = getattr(args, name)
            await run_sync_bounded(store.save_raw, raw)
            LOGGER.info("Scoped memory configuration saved. Restart active runtimes.")
            return 0
    if (await run_sync_bounded(store.snapshot)).memory.mode != "scoped":
        raise ValueError("enable scoped mode with memory configure first")
    runtime = await Runtime.create(store, host="cli")
    try:
        service = PersonalMemory(runtime.agent.memory_sync_worker, SessionPrincipal("local"))
        if args.action == "list":
            result = await service.list()
        elif args.action == "knowledge":
            result = await service.knowledge(args.purpose)
            if result is None:
                raise ValueError("current knowledge inspection is not configured for this harness")
        elif args.action == "consume":
            result = await service.consume()
        else:
            if args.action == "correct" and not args.value:
                raise ValueError("missing --value")
            result = await service.change(args.asset, args.revision, args.operation, args.value if args.action == "correct" else None)
        import sys

        sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        return 0
    finally:
        await runtime.shutdown()


def _run_sessions(args: argparse.Namespace) -> int:
    from dojoagents.config.loader import ConfigStore
    from dojoagents.agent.session_manager import DojoAgentSessionManager

    if args.sessions_command == "export" and not args.canonical:
        sessions_config = ConfigStore(args.config).snapshot().sessions
        manager = DojoAgentSessionManager(
            root=sessions_config.root,
            agent_id=sessions_config.agent_id,
            provider=sessions_config.provider,
            sync_memory=False,
            export_default_dir=sessions_config.export_default_dir,
            enabled=sessions_config.enabled,
        )
        result = manager.export_all_sync(
            {
                "session_id": args.session_id,
                "output_dir": args.output_dir,
                "format": args.format,
                "include_archived": args.include_archived,
                "include_raw_strands": not args.no_raw_strands,
                "include_dojo_sidecars": not args.no_dojo_sidecars,
                "include_memory": not args.no_memory,
                "include_token_usage": not args.no_token_usage,
            }
        )
        LOGGER.info("Exported %s sessions and %s messages to %s", result.session_count, result.message_count, result.export_dir)
        for file in result.files:
            LOGGER.info(" - %s", file)
        return 0
    return anyio.run(_run_canonical_sessions, args)


async def _run_canonical_sessions(args: argparse.Namespace) -> int:
    from dojoagents.config.loader import ConfigStore
    from dojoagents.sessions.export import SessionExporter
    from dojoagents.sessions.factory import create_blob_store, create_session_store, shutdown_stores
    from dojoagents.sessions.migration import SessionMigrator
    from dojoagents.sessions.models import SessionPrincipal
    from dojoagents.sessions.service import SessionService

    sessions_config = ConfigStore(args.config).snapshot().sessions
    store = await create_session_store(sessions_config.store)
    blob_store = await create_blob_store(sessions_config.blob_store)
    service = SessionService(store=store, blob_store=blob_store, config=sessions_config)
    try:
        if args.sessions_command == "migrate":
            fallback = SessionPrincipal(args.user_id, args.tenant_id) if args.user_id else None
            result = await SessionMigrator(service).migrate(
                args.source,
                fallback_principal=fallback,
                dry_run=args.dry_run,
            )
            LOGGER.info(
                "Session migration%s: sessions=%s messages=%s objects=%s fingerprint=%s already_migrated=%s",
                " dry-run" if result.dry_run else "",
                result.session_count,
                result.message_count,
                result.object_count,
                result.fingerprint,
                result.already_migrated,
            )
            return 0
        if args.sessions_command == "export":
            if not args.user_id or not args.session_id:
                raise ValueError("canonical export requires --user-id and --session-id")
            principal = SessionPrincipal(args.user_id, args.tenant_id)
            bundle = await SessionExporter(service).export(principal, args.session_id)
            output = args.output_dir or sessions_config.export_default_dir
            result = await bundle.write_to(Path(output) / args.session_id)
            LOGGER.info("Exported canonical session %s to %s", args.session_id, result)
            return 0
        return 2
    finally:
        await shutdown_stores(blob_store, store)


def main(argv: list[str] | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        if argv is not None:
            return int(exc.code)
        raise
    if args.command == "skill":
        from dojoagents.cli.skill import run_skill

        return anyio.run(run_skill, args)
    if args.command == "memory":
        return anyio.run(_run_memory, args)
    if args.command == "chat":
        return anyio.run(_run_chat, args)
    if args.command == "dashboard":
        from dataclasses import replace

        from dojoagents.config.loader import ConfigStore
        from dojoagents.dashboard.services.app_container import (
            DashboardAppServices,
            DashboardAppServicesConfig,
        )

        config_store = ConfigStore(args.config)
        services_config = DashboardAppServicesConfig.from_agents_config(config_store.snapshot())
        if args.lightweight_runtime:
            services_config = replace(
                services_config,
                ensure_offline_snapshots=False,
                refresh_enabled=False,
            )
        services = DashboardAppServices(services_config)
        app = create_dashboard_app(
            app_services=services,
            app_services_owned=True,
            config_store=config_store,
        )
        server = _InterruptibleDashboardServer(
            uvicorn.Config(
                app,
                host=args.host,
                port=args.port,
            ),
            cancel_startup=services.cancel_startup,
        )
        server.run()
        return 0
    if args.command == "sessions":
        return _run_sessions(args)
    if args.command == "gateway":
        if args.gateway_command == "setup":
            return configure_gateway_adapters(args.adapter, config_path=args.config)
        if args.gateway_command == "pairing":
            from dojoagents.gateway.pairing import PairingStore
            from dojoagents.config.loader import ConfigStore

            raw_config = ConfigStore(args.config).raw()
            gateway_config = raw_config.get("gateway") or {}
            pairing_store_path = gateway_config.get("pairing_store", "~/.dojo/gateway/pairing.json")
            store = PairingStore(filepath=pairing_store_path)

            if args.pairing_command == "list":
                pending = store.list_pending(platform=args.platform)
                if not pending:
                    LOGGER.info("No pending pairing requests found.")
                else:
                    LOGGER.info(f"{'Platform':<15} {'User ID':<20} {'User Name':<20} {'Pairing Code':<15}")
                    LOGGER.info("-" * 75)
                    for p in pending:
                        LOGGER.info(f"{p['platform']:<15} {p['user_id']:<20} {p['user_name']:<20} {p['code']:<15}")
                return 0

            elif args.pairing_command == "approve":
                try:
                    success = store.approve_code(args.platform, args.code)
                    if success:
                        LOGGER.info(f"Successfully approved pairing code '{args.code}' for platform '{args.platform}'.")
                        return 0
                    else:
                        LOGGER.info(f"Failed to approve pairing code '{args.code}' on platform '{args.platform}': code not found or invalid.")
                        return 1
                except Exception as e:
                    LOGGER.info(f"Error: {str(e)}")
                    return 1

            elif args.pairing_command == "deny":
                success = store.deny_code(args.platform, args.code)
                if success:
                    LOGGER.info(f"Successfully denied pairing code '{args.code}' for platform '{args.platform}'.")
                    return 0
                else:
                    LOGGER.info(f"Failed to deny pairing code '{args.code}' on platform '{args.platform}': code not found.")
                    return 1

        uvicorn.run(create_gateway_app(config_path=args.config), host=args.host, port=args.port)
        return 0
    if args.command == "scheduler":
        runtime = Runtime.from_default_config()
        LOGGER.info(f"Loaded {len(runtime.scheduler.list_jobs())} scheduled jobs")
        return 0
    if args.command == "model":
        from dojoagents.cli.model_setup import configure_model_connection

        return configure_model_connection(config_path=args.config)
    if args.command == "mcp":
        if args.mcp_command == "serve":
            from dojoagents.cli.mcp_serve import run_server

            run_server()
            return 0
    if args.command == "precompute-sector":
        from dojoagents.dashboard.cli.precompute_sector import run_precompute_sector

        return anyio.run(run_precompute_sector, args)
    if args.command == "precompute-sector-theme-state":
        from dojoagents.dashboard.cli.precompute_theme_state import (
            run_precompute_sector_theme_state,
        )

        return anyio.run(run_precompute_sector_theme_state, args)
    if args.command == "attribution-factor-crawl":
        from dojoagents.dashboard.cli.attribution_factor_crawl import run_attribution_factor_crawl

        try:
            return anyio.run(run_attribution_factor_crawl, args)
        except Exception as exc:
            LOGGER.exception("attribution-factor-crawl failed: %s", exc)
            return 1
    if args.command == "sector-brief-extract":
        from dojoagents.dashboard.cli.sector_brief_extract import run_sector_brief_extract

        try:
            return anyio.run(run_sector_brief_extract, args)
        except Exception as exc:
            LOGGER.exception("sector-brief-extract failed: %s", exc)
            return 1
    if args.command == "tasks":
        from dojoagents.dashboard.cli.tasks import run_tasks_command

        return anyio.run(run_tasks_command, args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
