# Security notes

OpsCopilot is a local, synthetic-data portfolio demo. It is not a hosted service and has not been hardened for direct exposure to the public internet.

## Reporting

If you find a vulnerability in the demo, please use GitHub's private vulnerability reporting for this repository instead of opening a public issue with exploit details. Do not include real credentials, production logs or customer data.

## Design boundaries worth testing

- Access is fail-closed when either allowlist is empty.
- Tool output is redacted before it reaches an agent; the final card is redacted again.
- `query_readonly` is guarded by lexical validation, a SQLite authorizer, read-only connection settings, bounded rows/parameters and a progress timeout.
- The default web demo binds to `127.0.0.1`, serves only an explicit static allowlist and sends a restrictive Content-Security-Policy.
- There is no tool for writes, shell execution, arbitrary network access or automatic remediation.
- The optional Claude Code backend disables every built-in Claude tool (`--tools ""`), loads only the local read-only MCP server (`--strict-mcp-config`), allows only `mcp__opscopilot__*`, and never enables permission-bypass flags. Claude's own login credentials are managed by its CLI and never stored by this repository.
- The MCP stdio server (`python -m opscopilot.mcp_server`) reaches the same redacted `ToolRegistry` and read-only SQL guard as the offline demo. MCP is a transport boundary, not a replacement for those controls.

Redaction is deterministic best-effort defence in depth, not a complete DLP product. Never put real secrets into prompts, synthetic fixtures, issues or commits. If adapting this code for an internal service, add real authentication, shared quota/session/audit storage, organization-approved data sources and a security review.
