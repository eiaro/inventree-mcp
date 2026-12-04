# Security policy

## Supported versions

| Version | Supported |
|---|---|
| 1.0.x | Yes |
| < 1.0 | No |

## Reporting a vulnerability

Please do **not** report vulnerabilities through public issues.

Report them privately through GitHub's
[private vulnerability reporting](https://docs.github.com/en/code-security/security-advisories/guidance-on-reporting-and-writing-information-about-vulnerabilities/privately-reporting-a-security-vulnerability)
("Report a vulnerability" on the repository's **Security** tab).

Include the affected version, the transport (stdio or HTTP), a description of the impact
and steps to reproduce. Never include real API tokens, OAuth tokens or inventory data.

You can expect an acknowledgement within a few days. Please allow time for a fix to be
released before disclosing the issue publicly.

## Scope

In scope are weaknesses in this server, for example:

- bypassing the endpoint or method allowlists, write-mode gating or plan approval;
- credential exposure through logs, errors or responses;
- authentication or authorization flaws in the Streamable HTTP transport;
- unbounded resource use despite the documented limits.

Vulnerabilities in InvenTree itself, the MCP client or your identity provider should be
reported to those projects. InvenTree permissions are enforced by InvenTree for the
configured service account.

The security model and its documented residual risks are described in
[docs/security.md](docs/security.md).
