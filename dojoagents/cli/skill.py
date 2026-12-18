"""Local owner commands. No policy, role or user ID comes from CLI options."""

from dataclasses import asdict
import json
import sys

from dojoagents.agent.runtime import Runtime
from dojoagents.config.loader import ConfigStore
from dojoagents.memory import SkillContext, SkillOwner, SkillJob, SkillOrigin, SkillBinding, SkillReview
from dojoagents.utils.async_runtime import run_sync_bounded


def add_skill_commands(sub):
    parser = sub.add_parser("skill", help="Manage private scoped skills")
    parser.add_argument("--config", default="~/.dojo/agents.yaml")
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("list", "pending", "consume", "resolve"):
        commands.add_parser(action)
    commands.add_parser("turns").add_argument("session")
    for action in ("generate", "enqueue"):
        cmd = commands.add_parser(action)
        cmd.add_argument("name")
        cmd.add_argument("--operation", required=True)
        cmd.add_argument("--memory", action="append", default=[], metavar="ASSET@REVISION")
        cmd.add_argument("--turn", action="append", nargs=3, default=[], metavar=("SESSION", "TURN", "HASH"))
        cmd.add_argument("--skill-id")
        cmd.add_argument("--parent")
        cmd.add_argument("--generation", type=int, default=0)
    commands.add_parser("cancel").add_argument("operation")
    for action in ("history", "bindings", "bind", "revoke"):
        cmd = commands.add_parser(action)
        cmd.add_argument("skill_id")
        if action in ("bind", "revoke"):
            cmd.add_argument("--version-id")
        if action == "bind":
            cmd.add_argument("--expires-at", type=float)
            cmd.add_argument("--harness", help="Restrict this private binding to a consuming harness")
    commands.add_parser("unbind").add_argument("binding_id")
    for action in ("show", "approve", "reject", "rollback"):
        cmd = commands.add_parser(action)
        cmd.add_argument("version_id")
        if action != "show":
            cmd.add_argument("--generation", required=True, type=int)
        if action in ("approve", "reject"):
            cmd.add_argument("--hash", required=True)
            cmd.add_argument("--reason", required=True)


async def execute(runtime, args):
    service = runtime.skill_lifecycle
    ctx = SkillContext("default", "local", runtime.capabilities.descriptor.id)
    store = service.store
    from dojoagents.memory.telemetry import skill_call, context_fields

    with skill_call("command", command=args.action, origin="cli", **context_fields(ctx)):
        return await _execute(service, ctx, store, args)


async def _execute(service, ctx, store, args):
    action = args.action
    if action == "list":
        return await store.list_assets(ctx)
    if action == "turns":
        return await service.evidence.turn_refs(ctx, args.session)
    if action == "resolve":
        return await service.resolve(ctx)
    if action == "history":
        return await store.versions(ctx, args.skill_id)
    if action == "show":
        return await service.get_version(ctx, args.version_id)
    if action == "pending":
        return await store.pending_jobs(ctx)
    if action == "consume":
        return {"completed": await service.consume(ctx), "pending": len(await store.pending_jobs(ctx))}
    if action == "cancel":
        await store.cancel_job(ctx, args.operation)
    elif action in ("generate", "enqueue"):
        refs = [SkillOrigin("memory", *pair.split("@", 1)) for pair in args.memory if "@" in pair]
        if len(refs) != len(args.memory):
            raise ValueError("expected ASSET@REVISION")
        refs.extend(SkillOrigin("turn", turn, checksum, session) for session, turn, checksum in args.turn)
        job = SkillJob(args.operation, SkillOwner("user", ctx.actor), args.name, tuple(refs), args.skill_id, args.parent, args.generation)
        if action == "generate":
            return await service.generate(ctx, job)
        await service.enqueue(ctx, job)
        return job
    elif action in ("approve", "reject"):
        return await service.publish(ctx, args.version_id, SkillReview(args.hash, action == "approve", args.reason), args.generation)
    elif action == "rollback":
        return await service.rollback(ctx, args.version_id, args.generation)
    elif action == "bind":
        return await store.bind(ctx, args.skill_id, SkillBinding("user", ctx.actor, args.harness or ctx.harness, ("private",), args.version_id, args.expires_at))
    elif action == "bindings":
        return await store.bindings(ctx, args.skill_id)
    elif action == "unbind":
        await store.unbind(ctx, args.binding_id)
    elif action == "revoke":
        await store.revoke(ctx, args.skill_id, args.version_id)
    else:
        raise ValueError("unknown action")
    return {"completed": action}


async def run_skill(args):
    config = ConfigStore(args.config)
    settings = (await run_sync_bounded(config.snapshot)).memory
    if settings.mode != "scoped" or settings.dispatch != "local":
        raise ValueError("local scoped memory required")
    runtime = await Runtime.create(config, host="cli")
    try:
        value = await execute(runtime, args)
        sys.stdout.write(json.dumps(value, ensure_ascii=False, indent=2, default=asdict) + "\n")
        return 0
    finally:
        await runtime.shutdown()
