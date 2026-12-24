# Security Policy

## Supported Versions

| Version | Supported          |
| ------- | ------------------ |
| latest  | Yes                |

## Reporting a Vulnerability

If you discover a security vulnerability in Recotem, please report it responsibly.

**Do NOT open a public GitHub issue for security vulnerabilities.**

Instead, create a private security advisory through GitHub:

1. Go to the repository's **Security** tab
2. Click **Report a vulnerability**
3. Fill in the details of the vulnerability

### What to include

- Description of the vulnerability
- Steps to reproduce
- Potential impact
- Suggested fix (if any)

### Response timeline

- **Acknowledgment**: Within 48 hours
- **Initial assessment**: Within 1 week
- **Fix release**: Depends on severity, typically within 2 weeks for critical issues

### Scope

The following are in scope:
- API-key authentication bypasses on the serving API
- Artifact signature bypasses and insecure deserialization of artifacts
- SQL injection or environment-variable injection through recipes or requests
- SSRF or path traversal through recipe or artifact paths
- Secrets or credentials exposed in logs or responses
- Docker container escape vectors

The following are out of scope:
- Vulnerabilities in dependencies (please report to the upstream project)
- Social engineering attacks
- Denial of service attacks
