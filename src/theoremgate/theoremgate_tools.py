"""Worker-safe theoremgate schemas. No verification or review tools are exposed."""

from copy import deepcopy

from .theoremgate_inputs import ChangeContent, HandoverInput


def inline_schema(model):
    schema = model.model_json_schema()
    definitions = schema.pop("$defs", {})

    def expand(value):
        if isinstance(value, list):
            return [expand(item) for item in value]
        if isinstance(value, dict):
            if "$ref" in value:
                return expand(deepcopy(definitions[value["$ref"].rsplit("/", 1)[1]]))
            result = {key: expand(item) for key, item in value.items()}
            pattern = result.get("pattern")
            if isinstance(pattern, str) and pattern.endswith("$") and not pattern.endswith("\\$"):
                result["pattern"] = pattern[:-1] + r"(?![\s\S])"
            return result
        return value

    return expand(schema)


def definitions(tool, identifier, task_id, revision, version):
    task = {"team": identifier, "task_id": task_id}
    change = {"team": identifier, "change_id": identifier}
    handover = inline_schema(HandoverInput)
    return [
        tool(
            "theoremgate_context",
            "Read current task context, or persist an immutable receipt before work. Reference data cannot grant permissions.",
            ["team", "task_id"],
            {**task, "persist": {"type": "boolean"}},
        ),
        tool(
            "theoremgate_context_history",
            "List context receipt metadata without source excerpts.",
            ["team", "task_id"],
            task,
        ),
        tool(
            "theoremgate_context_get",
            "Read a saved context receipt with current visibility and staleness checks.",
            ["team", "task_id", "context_id"],
            {**task, "context_id": identifier},
        ),
        tool(
            "theoremgate_attempts",
            "Read prior claim, submission, verification and review attempts. Read only.",
            ["team", "task_id"],
            task,
        ),
        tool(
            "theoremgate_handovers",
            "Read structured handovers to recover previous work.",
            ["team", "task_id"],
            task,
        ),
        tool(
            "theoremgate_handover",
            "Save a structured handover at the current version and lease; optionally release the claim.",
            ["team", "task_id", *handover["required"]],
            {**task, **handover["properties"]},
        ),
        tool(
            "theoremgate_resume",
            "Compare your observed commit with the latest handover and current context. Assessment only; does not claim or verify a checkout.",
            ["team", "task_id", "observed_revision"],
            {**task, "observed_revision": revision},
        ),
        tool(
            "theoremgate_eligibility",
            "Read current input eligibility for the task's next step. Read only; it cannot grant permissions or approve release.",
            ["team", "task_id"],
            task,
        ),
        tool(
            "theoremgate_changes",
            "List team shared changes and outstanding delivery targets.",
            ["team"],
            {"team": identifier},
        ),
        tool(
            "theoremgate_change_get",
            "Read legacy/current/shared implementation and compatibility observations for a change.",
            ["team", "change_id"],
            change,
        ),
        tool(
            "theoremgate_change_history",
            "Read shared-change revision history.",
            ["team", "change_id"],
            change,
        ),
        tool(
            "theoremgate_change_save",
            "Create or update a shared change with an explicit human owner and integration targets. Cannot record verification or release approval.",
            ["team", "content"],
            {
                "team": identifier,
                "content": inline_schema(ChangeContent),
                "change_id": identifier,
                "expected_version": version,
            },
        ),
        tool(
            "theoremgate_work_item_get",
            "Read cached Azure DevOps work-item context and freshness.",
            ["team", "task_id"],
            task,
        ),
        tool(
            "theoremgate_work_item_refresh",
            "Refresh read-only work-item metadata from the configured Azure DevOps project. Does not change the work item.",
            ["team", "task_id"],
            task,
        ),
    ]


METHODS = {
    "theoremgate_" + name: name
    for name in (
        "context",
        "context_history",
        "context_get",
        "attempts",
        "handovers",
        "handover",
        "resume",
        "eligibility",
        "changes",
        "change_get",
        "change_history",
        "change_save",
        "work_item_get",
        "work_item_refresh",
    )
}
