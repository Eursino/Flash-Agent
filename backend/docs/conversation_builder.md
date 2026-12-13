# Conversation builder boundary (FA-02 / FA-03)

`runtime.conversation_builder.build_conversation()` is a **pure equivalent-test assembly
function**. It accepts validated identity/runtime/session values and an isolated,
optionally synthetic history. It never reads a session store and never performs channel
side effects.

It is **not** the production high-level entrypoint. Production `runtime.service._prepare`
continues to own identity and server-derived authorization, attachments/media planning,
Profile assembly and production executor wiring.

FA-03 now wires the equivalent L4 path through this builder:
`console → control plane → RuntimeTestExecutor → runtime.equivalent_l4 → build_conversation`.
The caller supplies the applied configuration snapshot, native `ToolSpec` catalog,
synthetic history and Provider adaptation. Tool execution is replay-only; production
sessions are never read or written. Explicit L4 keeps its original request-tools path.
Dry Run semantics are unchanged and may still execute verified read tools outside the
runtime-equivalent replay path.

## Tool inputs

`ConversationBuildInput.tool_specs` accepts either native `ToolSpec` objects or tool
dictionaries. Native objects are retained unchanged, including `read_only_evidence`,
`idempotency_fields`, `dedupe`, `server` and `risk_level`. Flat dictionaries and OpenAI
nested `{ "type": "function", "function": { ... } }` dictionaries are normalized before
Schema fitting. A bare `ToolSpec.to_openai()` dictionary cannot carry safety metadata;
missing read/write evidence therefore remains fail-closed.

## Evidence

Configuration snapshots and per-round records contain summaries only: no message bodies,
credentials or real call ids. `ChannelRunResult.as_dict()` adds `conversation` only when
the production entrypoint supplied it, preserving the legacy result shape for string
runners and older adapters.
