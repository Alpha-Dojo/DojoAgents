# Skill generation, versioning and access

Use scoped memory. Drafting, review, publication and binding are separate operations. Models never choose ownership, reviewers, filesystem paths or grants. Legacy generated directories are excluded.

## Responsibilities

- memory/interfaces/skill.py defines assets, versions, resources, origins, decisions and bindings.
- HarnessSkillProvider supplies generation, update, evaluation and selection. SkillEvidenceReader authorizes exact revisions. SkillDraftPlanner is optional.
- SkillReader, SkillStore and SkillJobStore are the read, mutation and optional queue ports.
- memory/skill_lifecycle.py, memory/skill_manager.py and memory/scheduler.py coordinate work. LocalSkillStore lives under memory/stores/skills.py. FinancialSkillProvider lives under harnesses/built_in/financial/memory/skills.py.

## Local owner CLI

Configure a model first. The CLI uses the local user in the default tenant. Generation sends selected evidence and, for updates, the previous instructions to the configured provider. The deadline is 90 seconds.

```sh
dojoagents memory configure --extract --recall
dojoagents chat --session-id report-a 'Always start with the conclusion and compare alternatives in a table.'
dojoagents memory list
dojoagents skill turns report-a
dojoagents skill generate compare-report --operation draft-1 --memory "$ASSET@$REVISION"
dojoagents skill list
dojoagents skill history "$SKILL_ID"
dojoagents skill show "$VERSION_ID"
dojoagents skill approve "$VERSION_ID" --hash "$CONTENT_HASH" --generation 0 --reason 'Verified instructions and sources'
dojoagents skill bind "$SKILL_ID" --harness financial
dojoagents skill resolve
dojoagents skill bindings "$SKILL_ID"
```

Select exact asset and revision from memory list. Alternatively pass --turn SESSION TURN HASH from skill turns. Repeat either flag for more sources. Review the exact package before approving or rejecting. Use enqueue for deferred work, pending to inspect it, consume to resume and cancel with an operation ID to stop it. Retries reuse the operation ID. Concurrent processes can repeat inference but commit one result.

```sh
dojoagents skill generate compare-report --operation edit-1 --skill-id "$SKILL_ID" --parent "$VERSION_ID" --generation "$GENERATION" --memory "$ASSET@$REVISION"
dojoagents skill rollback "$VERSION_ID" --generation "$CURRENT_GENERATION"
dojoagents skill unbind "$BINDING_ID"
dojoagents skill revoke "$SKILL_ID" --version-id "$VERSION_ID"
```

Carry all parent dependencies into updates. Use list for the latest generation. New drafts require review. Bindings follow the current version unless pinned with --version-id. Expiry uses Unix seconds. Rollback switches to an eligible approved version. Omit the version on revoke to disable the asset. Files remain on disk. Private grants are restricted to the owner, named Harness and private phase.

Automatic drafting is off by default. Enable with `dojoagents memory configure --extract --auto-skill-drafts`. The financial provider can suggest one private presentation draft after repeated format or ordering preferences in different sessions. Disable with --no-auto-skill-drafts. No automatic approval or activation occurs.

## Storage and use

Under `<memory.root>/skills-v1/<tenant digest>/`, catalog.json holds metadata, reviews, grants, pending jobs and receipts. Version directories contain SKILL.md and hashed text resources. Write immutable content before atomically switching the locked catalog. Never mount these directories as a skill scan root. Only published, authorized metadata enters the prompt. Static names take precedence. Ambiguous dynamic versions fail closed. skill_view checks resource IDs, phase and hashes. Revalidate before model calls and Turn commit. Turn.completion.skill_usage records pinned versions, grants, hashes and loaded resources. Withdrawn or superseded personal references invalidate use.

## Host integration

```python
def configure(builder, provider, store_factory, evidence):
    builder.set_skill_provider(provider)
    builder.set_skill_store(store_factory, evidence=evidence)

async def handle_job(runtime, trusted_context, job):
    return await runtime.skill_lifecycle.execute(trusted_context, job)
```

Use scoped + managed. A read-only adapter implements resolve, validate and read_resource. For generation provide SkillStore and SkillEvidenceReader. Factories receive HarnessRuntimeContext and may return an awaitable. The host owns scheduling and does not need SkillJobStore. Verify identity, membership, scope, purpose, dependencies, authorization epoch and lease fencing in the transaction committing a result and receipt. Resolve organization membership at the host. Never trust identity or review claims from tool arguments.

Shared sources require approved knowledge or independently licensed material. Use the ItemRef digest for knowledge and SHA-256 of UTF-8 text for licensed origins. Shared management is denied locally by default. A trusted deployment may supply authorize and verify_review to LocalSkillStore. Require independent reviewers and verified replay, benchmark and Guardian receipts bound to the package. The host owns real evaluations.
